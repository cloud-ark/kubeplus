package nodeisolation

import (
	"encoding/json"
	"io"
	"log"
	"net/http"
	"time"

	admissionv1 "k8s.io/api/admission/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// Must match clientConfig.service.path in deploy/mutatingwebhook.yaml.
const Path = "/mutate-node-isolation"

func NewHandler(c namespaceCache) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Content-Type") != "application/json" {
			http.Error(w, "expected Content-Type application/json", http.StatusUnsupportedMediaType)
			return
		}
		body, err := io.ReadAll(r.Body)
		if err != nil || len(body) == 0 {
			http.Error(w, "could not read request body", http.StatusBadRequest)
			return
		}
		var review admissionv1.AdmissionReview
		if err := json.Unmarshal(body, &review); err != nil || review.Request == nil {
			// With failurePolicy: Ignore, an HTTP error still admits the Pod.
			http.Error(w, "could not decode AdmissionReview", http.StatusBadRequest)
			return
		}

		resp := admit(review.Request, c)
		resp.UID = review.Request.UID
		out, err := json.Marshal(admissionv1.AdmissionReview{
			TypeMeta: metav1.TypeMeta{APIVersion: "admission.k8s.io/v1", Kind: "AdmissionReview"},
			Response: resp,
		})
		if err != nil {
			http.Error(w, "could not encode response", http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if _, err := w.Write(out); err != nil {
			log.Printf("node-isolation: could not write response: %v", err)
		}
	}
}

// Always allows the Pod. Errors only mean it doesn't get a patch.
func admit(req *admissionv1.AdmissionRequest, c namespaceCache) *admissionv1.AdmissionResponse {
	start := time.Now()
	resp := &admissionv1.AdmissionResponse{Allowed: true}

	// The webhook rule already limits this to Pod CREATE.
	if req.Kind.Kind != "Pod" || req.Operation != admissionv1.Create {
		return resp
	}

	var pod corev1.Pod
	if err := json.Unmarshal(req.Object.Raw, &pod); err != nil {
		log.Printf("node-isolation: ns=%s could not decode pod: %v", req.Namespace, err)
		return resp
	}

	patch, err := HandleAdmission(req.Namespace, &pod, c)
	if err != nil {
		log.Printf("node-isolation: ns=%s pod=%s could not build patch: %v", req.Namespace, podName(&pod), err)
		return resp
	}
	if patch != nil {
		patchType := admissionv1.PatchTypeJSONPatch
		resp.Patch = patch
		resp.PatchType = &patchType
	}

	log.Printf("node-isolation: ns=%s pod=%s patched=%t took=%s",
		req.Namespace, podName(&pod), patch != nil, time.Since(start))
	return resp
}

// Controller-created Pods usually only have generateName at admission.
func podName(pod *corev1.Pod) string {
	if pod.Name != "" {
		return pod.Name
	}
	return pod.GenerateName
}
