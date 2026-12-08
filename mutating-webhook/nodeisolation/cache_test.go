package nodeisolation

import (
	"context"
	"sync"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/kubernetes/fake"
	clienttesting "k8s.io/client-go/testing"
	"k8s.io/client-go/tools/cache"
)

// A Namespace the way helmer leaves it: the label plus the resolved annotation.
func isolatedNS(name, resolved string) *corev1.Namespace {
	return &corev1.Namespace{
		ObjectMeta: metav1.ObjectMeta{
			Name:        name,
			Labels:      map[string]string{EnabledLabel: "true"},
			Annotations: map[string]string{ResolvedAnnotation: resolved},
		},
	}
}

const validResolved = `{"nodeSelector":{"pool":"tenant1"}}`

// Reads the map directly. Get can't be used to check for a miss, since a miss
// makes a live call.
func cachedPool(c *NamespaceCache, name string) (string, bool) {
	c.mu.RLock()
	defer c.mu.RUnlock()
	spec, ok := c.specs[name]
	if !ok {
		return "", false
	}
	return spec.NodeSelector["pool"], true
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// The tests below call upsert/remove directly in place of the informer, with
// no client.
func TestUpsertStoresParsedSpec(t *testing.T) {
	c := NewNamespaceCache(nil)
	c.upsert(isolatedNS("wp-tenant1", validResolved))

	if pool, ok := cachedPool(c, "wp-tenant1"); !ok || pool != "tenant1" {
		t.Fatalf("cached pool = %q, %v; want tenant1", pool, ok)
	}
}

func TestUpsertReplacesUpdatedSpec(t *testing.T) {
	c := NewNamespaceCache(nil)
	c.upsert(isolatedNS("wp-tenant1", validResolved))
	c.upsert(isolatedNS("wp-tenant1", `{"nodeSelector":{"pool":"tenant1-v2"}}`))

	if pool, ok := cachedPool(c, "wp-tenant1"); !ok || pool != "tenant1-v2" {
		t.Fatalf("cached pool = %q, %v; want tenant1-v2", pool, ok)
	}
}

func TestUpsertDropsUnusableNamespace(t *testing.T) {
	noAnnotation := isolatedNS("wp-tenant1", "")
	delete(noAnnotation.Annotations, ResolvedAnnotation)

	labelNotTrue := isolatedNS("wp-tenant1", validResolved)
	labelNotTrue.Labels[EnabledLabel] = "false"

	tests := []struct {
		name string
		ns   *corev1.Namespace
	}{
		{name: "invalid annotation", ns: isolatedNS("wp-tenant1", "not json")},
		{name: "missing annotation", ns: noAnnotation},
		{name: "label not true", ns: labelNotTrue},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			// Start from a valid entry so this also checks that a stale value is removed
			c := NewNamespaceCache(nil)
			c.upsert(isolatedNS("wp-tenant1", validResolved))
			c.upsert(tt.ns)

			if pool, ok := cachedPool(c, "wp-tenant1"); ok {
				t.Fatalf("expected no entry, got pool %q", pool)
			}
		})
	}
}

func TestUpsertIgnoresNonNamespace(t *testing.T) {
	c := NewNamespaceCache(nil)
	c.upsert("not a namespace")
	if len(c.specs) != 0 {
		t.Fatalf("expected empty cache, got %v", c.specs)
	}
}

func TestRemove(t *testing.T) {
	ns := isolatedNS("wp-tenant1", validResolved)

	tests := []struct {
		name string
		obj  interface{}
	}{
		{name: "namespace", obj: ns},
		{name: "tombstone", obj: cache.DeletedFinalStateUnknown{Key: ns.Name, Obj: ns}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			c := NewNamespaceCache(nil)
			c.upsert(ns)
			c.remove(tt.obj)

			if pool, ok := cachedPool(c, "wp-tenant1"); ok {
				t.Fatalf("expected no entry, got pool %q", pool)
			}
		})
	}
}

// Start is never called here, so every Get is a miss that goes to the client.
func TestGetFallsBackToLiveLookup(t *testing.T) {
	client := fake.NewSimpleClientset(
		isolatedNS("wp-tenant1", validResolved),
		&corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: "unlabeled"}},
	)
	c := NewNamespaceCache(client)

	t.Run("isolated namespace is resolved", func(t *testing.T) {
		spec, ok := c.Get("wp-tenant1")
		if !ok || spec.NodeSelector["pool"] != "tenant1" {
			t.Fatalf("Get() = %+v, %v; want pool=tenant1", spec, ok)
		}
		if _, stored := cachedPool(c, "wp-tenant1"); stored {
			t.Errorf("live lookup result was stored; only the informer should write")
		}
	})

	t.Run("unlabeled namespace is a miss", func(t *testing.T) {
		if spec, ok := c.Get("unlabeled"); ok {
			t.Fatalf("Get() = %+v, want a miss", spec)
		}
	})

	t.Run("missing namespace is a miss", func(t *testing.T) {
		if spec, ok := c.Get("does-not-exist"); ok {
			t.Fatalf("Get() = %+v, want a miss", spec)
		}
	})
}

func TestStartKeepsCacheInSync(t *testing.T) {
	client := fake.NewSimpleClientset(isolatedNS("wp-tenant1", validResolved))

	// The fake drops events sent before the informer starts watching. This
	// reactor (from client-go's fake-client example) lets the test wait for it.
	watching := make(chan struct{})
	var once sync.Once
	client.PrependWatchReactor("*", func(action clienttesting.Action) (bool, watch.Interface, error) {
		w, err := client.Tracker().Watch(action.GetResource(), action.GetNamespace())
		if err != nil {
			return false, nil, err
		}
		once.Do(func() { close(watching) })
		return true, w, nil
	})

	c := NewNamespaceCache(client)
	stopCh := make(chan struct{})
	defer close(stopCh)
	c.Start(stopCh)

	waitFor(t, "initial list", func() bool { _, ok := cachedPool(c, "wp-tenant1"); return ok })
	select {
	case <-watching:
	case <-time.After(5 * time.Second):
		t.Fatal("informer never started watching")
	}

	ctx := context.Background()
	namespaces := client.CoreV1().Namespaces()

	if _, err := namespaces.Create(ctx, isolatedNS("wp-tenant2", validResolved), metav1.CreateOptions{}); err != nil {
		t.Fatalf("create: %v", err)
	}
	waitFor(t, "add event", func() bool { _, ok := cachedPool(c, "wp-tenant2"); return ok })

	if _, err := namespaces.Update(ctx, isolatedNS("wp-tenant2", `{"nodeSelector":{"pool":"tenant2"}}`), metav1.UpdateOptions{}); err != nil {
		t.Fatalf("update: %v", err)
	}
	waitFor(t, "update event", func() bool { pool, _ := cachedPool(c, "wp-tenant2"); return pool == "tenant2" })

	if err := namespaces.Delete(ctx, "wp-tenant1", metav1.DeleteOptions{}); err != nil {
		t.Fatalf("delete: %v", err)
	}
	waitFor(t, "delete event", func() bool { _, ok := cachedPool(c, "wp-tenant1"); return !ok })
}
