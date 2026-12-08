package nodeisolation

import (
	"encoding/json"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
)

// Users set InstanceAnnotation on a Kind instance. Helmer copies it onto the
// instance's Namespace as ResolvedAnnotation and adds EnabledLabel, which the
// webhook's namespaceSelector matches.
const (
	InstanceAnnotation = "kubeplus.io/node-isolation"
	ResolvedAnnotation = "kubeplus.io/node-isolation-resolved"
	EnabledLabel       = "kubeplus.io/node-isolation-enabled"
)

type NodeIsolationSpec struct {
	NodeSelector map[string]string   `json:"nodeSelector"`
	Tolerations  []corev1.Toleration `json:"tolerations"`
}

func ParseSpec(raw string) (*NodeIsolationSpec, error) {
	var spec NodeIsolationSpec
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&spec); err != nil {
		return nil, fmt.Errorf("not valid node-isolation JSON: %v", err)
	}
	if len(spec.NodeSelector) == 0 && len(spec.Tolerations) == 0 {
		return nil, fmt.Errorf("at least one of nodeSelector or tolerations must be set")
	}
	for i := range spec.Tolerations {
		if err := validateToleration(&spec.Tolerations[i]); err != nil {
			return nil, fmt.Errorf("tolerations[%d]: %v", i, err)
		}
	}
	return &spec, nil
}

// Same checks the API server runs on Pod tolerations. The webhook patches Pods
// before validation, so a bad toleration would fail every Pod in the Namespace.
func validateToleration(t *corev1.Toleration) error {
	switch t.Operator {
	case "", corev1.TolerationOpEqual:
	case corev1.TolerationOpExists:
		if t.Value != "" {
			return fmt.Errorf("value must be empty when operator is Exists")
		}
	default:
		return fmt.Errorf("operator must be Equal or Exists, got %q", t.Operator)
	}
	if t.Key == "" && t.Operator != corev1.TolerationOpExists {
		return fmt.Errorf("operator must be Exists when key is empty")
	}
	switch t.Effect {
	case "", corev1.TaintEffectNoSchedule, corev1.TaintEffectPreferNoSchedule, corev1.TaintEffectNoExecute:
	default:
		return fmt.Errorf("unknown effect %q", t.Effect)
	}
	if t.TolerationSeconds != nil && t.Effect != corev1.TaintEffectNoExecute {
		return fmt.Errorf("tolerationSeconds is only allowed with effect NoExecute")
	}
	return nil
}

// Implemented by NamespaceCache. An interface so tests can pass a fake.
type namespaceCache interface {
	Get(namespace string) (*NodeIsolationSpec, bool)
}

// Isolation nodeSelector keys override the chart's. The chart's other keys and
// tolerations are kept.
func BuildNodeIsolationPatch(pod *corev1.Pod, iso *NodeIsolationSpec) ([]byte, error) {
	var patches []map[string]interface{}

	if len(iso.NodeSelector) > 0 {
		merged := make(map[string]string, len(pod.Spec.NodeSelector)+len(iso.NodeSelector))
		for k, v := range pod.Spec.NodeSelector {
			merged[k] = v
		}
		for k, v := range iso.NodeSelector {
			merged[k] = v
		}

		op := "add"
		if len(pod.Spec.NodeSelector) > 0 {
			op = "replace"
		}
		patches = append(patches, map[string]interface{}{
			"op":    op,
			"path":  "/spec/nodeSelector",
			"value": merged,
		})
	}

	if len(iso.Tolerations) > 0 {
		// Appending with "/-" only works if the array already exists.
		if len(pod.Spec.Tolerations) == 0 {
			patches = append(patches, map[string]interface{}{
				"op":    "add",
				"path":  "/spec/tolerations",
				"value": iso.Tolerations,
			})
		} else {
			for _, t := range iso.Tolerations {
				patches = append(patches, map[string]interface{}{
					"op":    "add",
					"path":  "/spec/tolerations/-",
					"value": t,
				})
			}
		}
	}

	if len(patches) == 0 {
		return nil, nil
	}
	return json.Marshal(patches)
}

func HandleAdmission(namespace string, pod *corev1.Pod, cache namespaceCache) ([]byte, error) {
	iso, ok := cache.Get(namespace)
	if !ok {
		// Labeled but no valid annotation. Fail open, like failurePolicy: Ignore.
		return nil, nil
	}
	return BuildNodeIsolationPatch(pod, iso)
}
