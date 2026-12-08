package nodeisolation

import (
	"context"
	"fmt"
	"log"
	"sync"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/informers"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/cache"
)

const (
	// Only a safety net. The event handlers keep the cache current.
	resyncPeriod = 10 * time.Minute
	// Kept well under the webhook's timeout.
	fallbackTimeout = 2 * time.Second
)

// Parsed specs of labeled Namespaces, keyed by name. Admission requests read
// it concurrently; only the informer writes to it.
type NamespaceCache struct {
	client kubernetes.Interface

	mu    sync.RWMutex
	specs map[string]*NodeIsolationSpec
}

func NewNamespaceCache(client kubernetes.Interface) *NamespaceCache {
	return &NamespaceCache{
		client: client,
		specs:  make(map[string]*NodeIsolationSpec),
	}
}

// Doesn't block on the initial sync, so an informer failure (e.g. missing RBAC)
// can't stop /mutate from serving. Until it syncs, Get falls back to live lookups.
func (c *NamespaceCache) Start(stopCh <-chan struct{}) {
	factory := informers.NewSharedInformerFactoryWithOptions(c.client, resyncPeriod,
		informers.WithTweakListOptions(func(opts *metav1.ListOptions) {
			opts.LabelSelector = EnabledLabel + "=true"
		}))
	informer := factory.Core().V1().Namespaces().Informer()

	// A Namespace that loses the label arrives as a delete.
	informer.AddEventHandler(cache.ResourceEventHandlerFuncs{
		AddFunc:    func(obj interface{}) { c.upsert(obj) },
		UpdateFunc: func(_, newObj interface{}) { c.upsert(newObj) },
		DeleteFunc: func(obj interface{}) { c.remove(obj) },
	})

	factory.Start(stopCh)
	go func() {
		if cache.WaitForCacheSync(stopCh, informer.HasSynced) {
			log.Printf("node-isolation: namespace cache synced")
		}
	}()
}

// Only labeled Namespaces reach the webhook, so a miss means the informer
// hasn't caught up yet. Do one live GET instead of skipping isolation.
func (c *NamespaceCache) Get(namespace string) (*NodeIsolationSpec, bool) {
	c.mu.RLock()
	spec, ok := c.specs[namespace]
	c.mu.RUnlock()
	if ok {
		return spec, true
	}

	ctx, cancel := context.WithTimeout(context.Background(), fallbackTimeout)
	defer cancel()
	ns, err := c.client.CoreV1().Namespaces().Get(ctx, namespace, metav1.GetOptions{})
	if err != nil {
		log.Printf("node-isolation: cache miss for %s and live lookup failed: %v", namespace, err)
		return nil, false
	}
	spec, err = specFromNamespace(ns)
	if err != nil {
		log.Printf("node-isolation: cache miss for %s: %v", namespace, err)
		return nil, false
	}
	log.Printf("node-isolation: cache miss for %s resolved by live lookup", namespace)
	// Not stored. The informer will deliver it shortly.
	return spec, true
}

func (c *NamespaceCache) upsert(obj interface{}) {
	ns, ok := obj.(*corev1.Namespace)
	if !ok {
		return
	}
	spec, err := specFromNamespace(ns)

	c.mu.Lock()
	defer c.mu.Unlock()
	if err != nil {
		// Don't keep enforcing a stale value.
		log.Printf("node-isolation: ignoring namespace %s: %v", ns.Name, err)
		delete(c.specs, ns.Name)
		return
	}
	c.specs[ns.Name] = spec
}

func (c *NamespaceCache) remove(obj interface{}) {
	ns, ok := obj.(*corev1.Namespace)
	if !ok {
		// A missed delete arrives as a tombstone wrapping the last known object.
		tombstone, ok := obj.(cache.DeletedFinalStateUnknown)
		if !ok {
			return
		}
		if ns, ok = tombstone.Obj.(*corev1.Namespace); !ok {
			return
		}
	}
	c.mu.Lock()
	delete(c.specs, ns.Name)
	c.mu.Unlock()
}

func specFromNamespace(ns *corev1.Namespace) (*NodeIsolationSpec, error) {
	if ns.Labels[EnabledLabel] != "true" {
		return nil, fmt.Errorf("label %s=true not present", EnabledLabel)
	}
	raw, ok := ns.Annotations[ResolvedAnnotation]
	if !ok {
		return nil, fmt.Errorf("annotation %s missing", ResolvedAnnotation)
	}
	return ParseSpec(raw)
}
