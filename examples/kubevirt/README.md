## Setting up KubeVirt and CDI
---

## 1 Prerequisites

| Item | Minimum version | Why |
|------|-----------------|-----|
| **Ubuntu** | 20.04+ (tested on 26.04) | The base OS that ships with `apt` packages we use. |
| **Docker** | 24.x or later | Minikube’s Docker driver relies on it. |
| **Minikube** | v1.39.0 | The version used in the logs; newer releases are fine but may change flags. |
| **kubectl** | 1.27+ (matching minikube K8s) | Needed for all subsequent `kubectl` commands. |
| **curl** | – | Used to fetch latest release tags. |

> ⚠ **No KVM required** – the setup below explicitly enables *useEmulation*: true, which makes Virt‑Launcher run as a simple container.

---

## 2 Spin up Minikube

> This example is using 2 CPUs and 6 GB of memory for the MiniKube VM
```bash
# Start minikube with enough CPU / RAM for a single VM
minikube start \
  --cpus=2 \
  --memory=6g \
  --driver=docker
```

> *Tip:* If you hit the “Docker is nearly out of disk space” warning, run `docker system prune -a` or increase Docker’s image size in Desktop settings.

---

## 3 Install KubeVirt

### 3.1 Grab the latest release tag

```bash
export KV_VERSION=$(curl -s https://storage.googleapis.com/kubevirt-prow/release/kubevirt/kubevirt/stable.txt)
echo "KubeVirt version: $KV_VERSION"
```

### 3.2 Apply CRDs & Operator (server‑side)

The first attempt (`kubectl create`) fails because the webhook service isn’t ready yet.  
Using `--server-side --force-conflicts` works reliably:

```bash
# CRDs, RBAC, and the operator deployment
kubectl apply --server-side --force-conflicts \
  -f https://github.com/kubevirt/kubevirt/releases/download/${KV_VERSION}/kubevirt-operator.yaml

kubectl apply -f https://github.com/kubevirt/kubevirt/releases/download/${KV_VERSION}/kubevirt-cr.yaml
```

### 3.3 Patch the `KubeVirt` CR for emulation

```bash
# Enable software‑emulation (no KVM)
kubectl patch kubevirt kubevirt \
  -n kubevirt --type merge \
  -p '{"spec":{"configuration":{"developerConfiguration":{"useEmulation":true}}}}'

# Optional: keep only one replica of the infra components to save memory
kubectl patch kubevirt kubevirt \
  -n kubevirt --type merge \
  -p '{"spec":{"infra":{"replicas":1}}}'
```

### 3.4 Wait for all KubeVirt pods to be ready

```bash
kubectl wait kv kubevirt --for=condition=Available --timeout=15m
kubectl get pods -n kubevirt -w   # watch until all are Running
```

> **Common issue** – If you see `Connection refused` on the webhook service, simply retry the apply after a minute; the operator pod starts up slowly.

---

## 4 Install CDI (Containerized Data Importer)

```bash
# Grab latest CDI release tag
export CDI_VERSION=$(basename $(curl -s -w %{redirect_url} https://github.com/kubevirt/containerized-data-importer/releases/latest))
echo "CDI version: $CDI_VERSION"

# Apply operator & CR (server‑side)
kubectl apply --server-side --force-conflicts \
  -f https://github.com/kubevirt/containerized-data-importer/releases/download/${CDI_VERSION}/cdi-operator.yaml

kubectl apply \
  -f https://github.com/kubevirt/containerized-data-importer/releases/download/${CDI_VERSION}/cdi-cr.yaml
```

Wait for CDI to be ready:

```bash
kubectl wait cdi cdi --for=condition=Available --timeout=10m
kubectl get pods -n cdi
```

---

## 5 Create a “smoke‑test” VM

```bash
cat <<'EOF' | kubectl apply -f -
apiVersion: kubevirt.io/v1
kind: VirtualMachine
metadata:
  name: smoke-test
spec:
  running: true   # deprecated – ok for quick test; use runStrategy in prod
  template:
    spec:
      domain:
        resources:
          requests:
            memory: 256Mi
        devices:
          disks:
            - name: root
              disk: { bus: virtio }
      volumes:
        - name: root
          containerDisk:
            image: quay.io/kubevirt/cirros-container-disk-demo
EOF
```

Check status:

```bash
kubectl get vmi smoke-test   # Phase should go to Running after a few seconds
kubectl get pods             # virt-launcher‑smoke-test-* should be Running
```

How to delete smoke-test (after setup is finished):

```bash
kubectl delete vm smoke-test
```

---


## 6 Summary

*We now have a fully‑functional, single‑node Kubernetes cluster running KubeVirt (software‑emulation) and CDI, capable of launching VMs from container disks.*  

|      | Things to look out for | What they mean |
|------|------|------------------------------|
| **Minikube resources** | `--cpus=2 --memory=6g` (or more) | KubeVirt VM + CDI pods consume memory; on a small EC2 instance you’ll hit OOM. Increase Docker’s image size if you see “Docker is nearly out of disk space.” |
| **KVM not present** | `useEmulation: true` | Virt‑Launcher runs in user‑mode QEMU – slower than native KVM but works without host virtualization support. |
| **Webhook timing** | First `kubectl create` may fail (`connection refused`). | Use server‑side apply (`--server-side --force-conflicts`) or retry after the operator pod is up. |
| **Deprecated spec field** | `spec.running: true` | Works for quick tests but will disappear; switch to `runStrategy: Always/Once` in production YAMLs. |
| **Pod restarts** | All KubeVirt/CDI pods should stay at 0 restarts. | Any CrashLoopBackOff or OOMKilled indicates memory pressure – check node status with `kubectl get nodes -o wide`. |
| **Disk usage** | Docker container shares host disk; minikube pulls large images. | Run `docker system prune` before starting if you’re running low on space. |
| **Version pinning** | Use the latest stable tags (`stable.txt` / releases/latest). | Keeps your cluster in sync with upstream KubeVirt/CDI features and bug‑fixes. |

---

### Bottom line

- Spin up a reasonably sized Minikube instance.
- Install KubeVirt and CDI via server‑side `kubectl apply`.
- Enable emulation (`useEmulation: true`) if you don’t have KVM.
- Verify all pods are Running; watch the VM lifecycle with `kubectl get vmi smoke-test`.
- Keep an eye on memory/CPU, Docker disk space, and webhook timing – those are the common stumbling blocks.

With these checkpoints in place, you’ll be able to reproduce a functional KubeVirt + CDI environment quickly and reliably.

Feel free to copy/paste the commands above into your own scripts or CI jobs. If you run into any of the common pitfalls listed here, you’re not alone – just follow the suggested fixes or open an issue in the repo. Happy virtualizing!
