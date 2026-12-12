#!/usr/bin/env bash
# Usage: bash tests/test_audit.sh /path/to/kubeplus-saas-provider.json
# This integration test uses the minikube context, the HelloWorldService CRD, and
# API server stdout. On other clusters, adapt the log collection command below.

set -euo pipefail

provider=${1:?Pass the provider kubeconfig for the minikube cluster.}
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export PATH="$root/plugins:$PATH"
[[ -x "$root/plugins/kubectl-audit" ]] || { echo "Missing executable plugins/kubectl-audit" >&2; exit 1; }

name=$(printf 'a%04x%04x' "$RANDOM" "$RANDOM")  # Fits KubePlus's 12-character limit.
log=$(mktemp)
created=false
cleanup() {
    rm -f -- "$log"
    if [[ $created == true ]]; then
        kubectl --kubeconfig="$provider" -n default delete helloworldservices "$name" --ignore-not-found --wait=false
    fi
}
trap cleanup EXIT

kubectl --kubeconfig="$provider" -n default create -f - <<EOF
apiVersion: platformapi.kubeplus/v1alpha1
kind: HelloWorldService
metadata:
  name: $name
spec:
  greeting: "Hello"
EOF
created=true

kubectl --kubeconfig="$provider" -n default patch helloworldservices "$name" \
    --type=merge -p '{"spec":{"greeting":"Hello again"}}'
kubectl --kubeconfig="$provider" -n default delete helloworldservices "$name" --timeout=2m
created=false

kubectl --context=minikube -n kube-system logs kube-apiserver-minikube -c kube-apiserver --tail=-1 |
    jq -Rc 'fromjson? | select(.objectRef.apiGroup == "platformapi.kubeplus")' > "$log"

history=$(KUBECONFIG="$provider" kubectl audit HelloWorldService "$name" -n default -l "$log")
printf '%s\n' "$history"

# Other controllers may also write rows. Look for our three successful requests in order.
if ! awk '
    $4 != "default" || $5 != "helloworldservices" { next }
    $2 == "create" && $3 == 201 && !actor { actor = $6 }
    actor && $6 == actor && $2 == "patch" && $3 == 200 { patched = 1 }
    patched && $6 == actor && $2 == "delete" && ($3 == 200 || $3 == 202) { deleted = 1 }
    END { exit !deleted }
' <<< "$history"; then
    echo "FAIL: expected a successful create, patch, and delete by the same actor, in order." >&2
    exit 1
fi
echo "PASS: kubectl audit showed the instance's create, patch, and delete history."
