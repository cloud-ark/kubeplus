package nodeisolation

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	admissionv1 "k8s.io/api/admission/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
)

// Builds the AdmissionReview body the API server would send for a Pod.
func podReview(t *testing.T, namespace string, op admissionv1.Operation, pod *corev1.Pod) []byte {
	t.Helper()
	raw, err := json.Marshal(pod)
	if err != nil {
		t.Fatalf("marshal pod: %v", err)
	}
	body, err := json.Marshal(admissionv1.AdmissionReview{
		TypeMeta: metav1.TypeMeta{APIVersion: "admission.k8s.io/v1", Kind: "AdmissionReview"},
		Request: &admissionv1.AdmissionRequest{
			UID:       types.UID("test-uid"),
			Kind:      metav1.GroupVersionKind{Version: "v1", Kind: "Pod"},
			Namespace: namespace,
			Operation: op,
			Object:    runtime.RawExtension{Raw: raw},
		},
	})
	if err != nil {
		t.Fatalf("marshal review: %v", err)
	}
	return body
}

func post(h http.HandlerFunc, contentType string, body []byte) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, Path, bytes.NewReader(body))
	req.Header.Set("Content-Type", contentType)
	rec := httptest.NewRecorder()
	h(rec, req)
	return rec
}

// Decodes the AdmissionReview the handler wrote back.
func decodeResponse(t *testing.T, rec *httptest.ResponseRecorder) *admissionv1.AdmissionResponse {
	t.Helper()
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 (body: %s)", rec.Code, rec.Body.String())
	}
	var review admissionv1.AdmissionReview
	if err := json.Unmarshal(rec.Body.Bytes(), &review); err != nil {
		t.Fatalf("decode response: %v (body: %s)", err, rec.Body.String())
	}
	if review.Response == nil {
		t.Fatalf("response has no Response field: %s", rec.Body.String())
	}
	return review.Response
}

var isolatedCache = fakeCache{"wp-tenant1": {
	NodeSelector: map[string]string{"pool": "tenant1"},
	Tolerations:  []corev1.Toleration{tenantToleration},
}}

func TestHandlerRejectsWrongContentType(t *testing.T) {
	h := NewHandler(fakeCache{})
	rec := post(h, "text/plain", podReview(t, "default", admissionv1.Create, &corev1.Pod{}))
	if rec.Code != http.StatusUnsupportedMediaType {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusUnsupportedMediaType)
	}
}

// With failurePolicy: Ignore, the API server admits the Pod after any of these
func TestHandlerRejectsBadBodies(t *testing.T) {
	tests := []struct {
		name string
		body string
	}{
		{name: "empty body", body: ""},
		{name: "not JSON", body: "not json"},
		{name: "review without a request", body: `{"apiVersion":"admission.k8s.io/v1","kind":"AdmissionReview"}`},
	}

	h := NewHandler(isolatedCache)
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			rec := post(h, "application/json", []byte(tt.body))
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("status = %d, want %d", rec.Code, http.StatusBadRequest)
			}
		})
	}
}

func TestHandlerPatchesPodInIsolatedNamespace(t *testing.T) {
	h := NewHandler(isolatedCache)
	rec := post(h, "application/json", podReview(t, "wp-tenant1", admissionv1.Create, &corev1.Pod{}))
	resp := decodeResponse(t, rec)

	if got := rec.Header().Get("Content-Type"); got != "application/json" {
		t.Errorf("Content-Type = %q, want application/json", got)
	}
	if resp.UID != "test-uid" {
		t.Errorf("UID = %q, want the request's UID", resp.UID)
	}
	if !resp.Allowed {
		t.Errorf("Allowed = false, want true")
	}
	if resp.PatchType == nil || *resp.PatchType != admissionv1.PatchTypeJSONPatch {
		t.Fatalf("PatchType = %v, want JSONPatch", resp.PatchType)
	}
	assertJSONEqual(t, resp.Patch, `[
		{"op":"add","path":"/spec/nodeSelector","value":{"pool":"tenant1"}},
		{"op":"add","path":"/spec/tolerations","value":[{"key":"dedicated","operator":"Equal","value":"tenant1","effect":"NoSchedule"}]}]`)
}

func TestHandlerAllowsWithoutPatch(t *testing.T) {
	tests := []struct {
		name      string
		namespace string
		op        admissionv1.Operation
	}{
		{name: "update is not patched", namespace: "wp-tenant1", op: admissionv1.Update},
		{name: "namespace missing from cache fails open", namespace: "default", op: admissionv1.Create},
	}

	h := NewHandler(isolatedCache)
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			resp := decodeResponse(t, post(h, "application/json", podReview(t, tt.namespace, tt.op, &corev1.Pod{})))
			if !resp.Allowed {
				t.Errorf("Allowed = false, want true")
			}
			if resp.UID != "test-uid" {
				t.Errorf("UID = %q, want the request's UID", resp.UID)
			}
			if len(resp.Patch) != 0 || resp.PatchType != nil {
				t.Errorf("expected no patch, got %s (type %v)", resp.Patch, resp.PatchType)
			}
		})
	}
}
