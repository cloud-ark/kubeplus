package nodeisolation

import (
	"encoding/json"
	"reflect"
	"testing"

	corev1 "k8s.io/api/core/v1"
)

// Stands in for NamespaceCache so tests don't need an informer or a cluster.
type fakeCache map[string]*NodeIsolationSpec

func (f fakeCache) Get(namespace string) (*NodeIsolationSpec, bool) {
	spec, ok := f[namespace]
	return spec, ok
}

// Compares JSON by content, so key order and whitespace don't matter.
func assertJSONEqual(t *testing.T, got []byte, want string) {
	t.Helper()
	var g, w interface{}
	if err := json.Unmarshal(got, &g); err != nil {
		t.Fatalf("got invalid JSON %s: %v", got, err)
	}
	if err := json.Unmarshal([]byte(want), &w); err != nil {
		t.Fatalf("invalid want JSON %s: %v", want, err)
	}
	if !reflect.DeepEqual(g, w) {
		t.Errorf("JSON mismatch\n got: %s\nwant: %s", got, want)
	}
}

var (
	tenantToleration = corev1.Toleration{
		Key: "dedicated", Operator: corev1.TolerationOpEqual, Value: "tenant1", Effect: corev1.TaintEffectNoSchedule,
	}
	gpuToleration = corev1.Toleration{
		Key: "nvidia.com/gpu", Operator: corev1.TolerationOpExists, Effect: corev1.TaintEffectNoSchedule,
	}
)

func TestBuildNodeIsolationPatch(t *testing.T) {
	notReadySeconds := int64(300)
	// Added to most Pods by the DefaultTolerationSeconds admission plugin before webhooks run
	notReady := corev1.Toleration{
		Key: "node.kubernetes.io/not-ready", Operator: corev1.TolerationOpExists,
		Effect: corev1.TaintEffectNoExecute, TolerationSeconds: &notReadySeconds,
	}

	tests := []struct {
		name string
		pod  corev1.PodSpec
		iso  NodeIsolationSpec
		want string // expected JSON Patch, "" means no patch
	}{
		{
			name: "pod without nodeSelector gets an add",
			pod:  corev1.PodSpec{},
			iso:  NodeIsolationSpec{NodeSelector: map[string]string{"pool": "tenant1"}},
			want: `[{"op":"add","path":"/spec/nodeSelector","value":{"pool":"tenant1"}}]`,
		},
		{
			name: "chart nodeSelector is merged and isolation key wins",
			pod:  corev1.PodSpec{NodeSelector: map[string]string{"disk": "ssd", "pool": "shared"}},
			iso:  NodeIsolationSpec{NodeSelector: map[string]string{"pool": "tenant1"}},
			want: `[{"op":"replace","path":"/spec/nodeSelector","value":{"disk":"ssd","pool":"tenant1"}}]`,
		},
		{
			name: "pod without tolerations gets the whole list",
			pod:  corev1.PodSpec{},
			iso:  NodeIsolationSpec{Tolerations: []corev1.Toleration{tenantToleration}},
			want: `[{"op":"add","path":"/spec/tolerations","value":[
				{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}]`,
		},
		{
			name: "existing tolerations are appended to, one op each",
			pod:  corev1.PodSpec{Tolerations: []corev1.Toleration{notReady}},
			iso:  NodeIsolationSpec{Tolerations: []corev1.Toleration{tenantToleration, gpuToleration}},
			want: `[
				{"op":"add","path":"/spec/tolerations/-","value":{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}},
				{"op":"add","path":"/spec/tolerations/-","value":{"key":"nvidia.com/gpu","operator":"Exists","effect":"NoSchedule"}}]`,
		},
		{
			name: "nodeSelector and tolerations together",
			pod:  corev1.PodSpec{},
			iso: NodeIsolationSpec{
				NodeSelector: map[string]string{"pool": "tenant1"},
				Tolerations:  []corev1.Toleration{tenantToleration},
			},
			want: `[
				{"op":"add","path":"/spec/nodeSelector","value":{"pool":"tenant1"}},
				{"op":"add","path":"/spec/tolerations","value":[{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}]`,
		},
		{
			name: "tolerations only leaves the chart nodeSelector alone",
			pod:  corev1.PodSpec{NodeSelector: map[string]string{"disk": "ssd"}},
			iso:  NodeIsolationSpec{Tolerations: []corev1.Toleration{tenantToleration}},
			want: `[{"op":"add","path":"/spec/tolerations","value":[
				{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}]`,
		},
		{
			name: "empty spec produces no patch",
			pod:  corev1.PodSpec{NodeSelector: map[string]string{"disk": "ssd"}},
			iso:  NodeIsolationSpec{},
			want: "",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			patch, err := BuildNodeIsolationPatch(&corev1.Pod{Spec: tt.pod}, &tt.iso)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if tt.want == "" {
				if patch != nil {
					t.Fatalf("expected no patch, got %s", patch)
				}
				return
			}
			assertJSONEqual(t, patch, tt.want)
		})
	}
}

func TestParseSpec(t *testing.T) {
	tests := []struct {
		name    string
		raw     string
		wantErr bool
	}{
		{
			name: "nodeSelector and toleration",
			raw:  `{"nodeSelector":{"pool":"tenant1"},"tolerations":[{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}`,
		},
		{name: "nodeSelector only", raw: `{"nodeSelector":{"pool":"tenant1"}}`},
		{name: "tolerations only", raw: `{"tolerations":[{"key":"dedicated","operator":"Exists","effect":"NoSchedule"}]}`},
		{name: "empty key with Exists tolerates every taint", raw: `{"tolerations":[{"operator":"Exists"}]}`},
		{name: "tolerationSeconds with NoExecute", raw: `{"tolerations":[{"key":"k","operator":"Exists","effect":"NoExecute","tolerationSeconds":60}]}`},

		{name: "not JSON", raw: `pool=tenant1`, wantErr: true},
		// Go matches JSON keys case-insensitively, so "nodeselector" would still be accepted
		{name: "unknown field", raw: `{"mode":"dedicated","nodeSelector":{"pool":"tenant1"}}`, wantErr: true},
		{name: "empty object", raw: `{}`, wantErr: true},
		{name: "empty nodeSelector and no tolerations", raw: `{"nodeSelector":{}}`, wantErr: true},
		{name: "unsupported operator", raw: `{"tolerations":[{"key":"dedicated","operator":"In","value":"tenant1"}]}`, wantErr: true},
		{name: "Exists with a value", raw: `{"tolerations":[{"key":"dedicated","operator":"Exists","value":"tenant1"}]}`, wantErr: true},
		{name: "empty key with Equal", raw: `{"tolerations":[{"operator":"Equal","value":"tenant1"}]}`, wantErr: true},
		{name: "empty key with default operator", raw: `{"tolerations":[{"value":"tenant1"}]}`, wantErr: true},
		{name: "unknown effect", raw: `{"tolerations":[{"key":"dedicated","effect":"NoRun"}]}`, wantErr: true},
		{name: "tolerationSeconds without NoExecute", raw: `{"tolerations":[{"key":"k","effect":"NoSchedule","tolerationSeconds":60}]}`, wantErr: true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			_, err := ParseSpec(tt.raw)
			if (err != nil) != tt.wantErr {
				t.Fatalf("ParseSpec() error = %v, wantErr %v", err, tt.wantErr)
			}
		})
	}
}

func TestParseSpecDecodesValues(t *testing.T) {
	spec, err := ParseSpec(`{"nodeSelector":{"pool":"tenant1"},"tolerations":[{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}`)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := &NodeIsolationSpec{
		NodeSelector: map[string]string{"pool": "tenant1"},
		Tolerations:  []corev1.Toleration{tenantToleration},
	}
	if !reflect.DeepEqual(spec, want) {
		t.Errorf("ParseSpec() = %+v, want %+v", spec, want)
	}
}

func TestHandleAdmission(t *testing.T) {
	cache := fakeCache{"wp-tenant1": {NodeSelector: map[string]string{"pool": "tenant1"}}}

	t.Run("namespace not in cache fails open", func(t *testing.T) {
		patch, err := HandleAdmission("default", &corev1.Pod{}, cache)
		if patch != nil || err != nil {
			t.Fatalf("expected no patch and no error, got patch=%s err=%v", patch, err)
		}
	})

	t.Run("namespace in cache gets a patch", func(t *testing.T) {
		patch, err := HandleAdmission("wp-tenant1", &corev1.Pod{}, cache)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		assertJSONEqual(t, patch, `[{"op":"add","path":"/spec/nodeSelector","value":{"pool":"tenant1"}}]`)
	})
}
