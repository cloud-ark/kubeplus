# VM-based applications as KubePlus managed services (KubeVirt)
 
Two sample Helm charts that run a virtual machine through KubeVirt, plus notes for delivering them with KubePlus. This is the output of the investigation in issue #1522. The findings, with evidence, are in [the gap report](../../docs/Investigate-VM-based-applications-as-services.md).
 
| Path | What it is |
|---|---|
| `postgres-vm/` | Ubuntu VM running PostgreSQL. Root disk is a DataVolume created with `dataVolumeTemplates`. Masquerade networking |
| `datadisk-vm/` | Cirros VM with an ephemeral root disk and a separate data disk from a standalone `DataVolume` |
| `rbac/` | ClusterRole and binding that let the KubePlus provider ServiceAccount create VMs and DataVolumes |
| `*-composition.yaml` | `ResourceComposition` files that register each chart (set `chartURL` first, see section 4) |
 
## 1. What this was tested on
 
| Item | Value |
|---|---|
| Host | AWS EC2, Ubuntu 26.04.1 LTS, 2 vCPU, about 7.6 GiB RAM, 4 GiB swap, no KVM |
| minikube | v1.39.0, docker driver, one node |
| Kubernetes | v1.37.3 |
| KubeVirt | v1.10.0, software emulation |
| CDI | v1.67.0 |
| Helm | v4.3.2 |
| KubePlus | chart `kubeplus-chart-4.2.2` |
 
Everything ran under **software emulation**, so boot times are long (about 11 minutes from creating the PostgreSQL instance to a reachable database). On a host with KVM, skip the emulation patch.
 
## 2. Cluster setup
 
### 2.1 minikube
 
```bash
minikube start --cpus=2 --memory=5g --driver=docker
```
 
minikube's default container memory limit is 3 GiB. That was too small here: the API server timed out and the node showed 80% iowait. 5 GiB was stable on a 7.6 GiB host with a 4 GiB swapfile. On an existing cluster:
 
```bash
docker update --memory=5g --memory-swap=6g minikube
```
 
Give the host plenty of disk (the test host had 48 GB). Pulling the Ubuntu image once failed with `no space left on device`.
 
### 2.2 KubeVirt
 
```bash
export KV_VERSION=v1.10.0     # the tested version; the latest is in
                              # https://storage.googleapis.com/kubevirt-prow/release/kubevirt/kubevirt/stable.txt
kubectl apply --server-side --force-conflicts \
  -f https://github.com/kubevirt/kubevirt/releases/download/${KV_VERSION}/kubevirt-operator.yaml
kubectl apply -f https://github.com/kubevirt/kubevirt/releases/download/${KV_VERSION}/kubevirt-cr.yaml
```
 
`--server-side` is needed because the KubeVirt CRD is too large for client-side apply (`metadata.annotations: Too long`). If KubePlus is already installed, creating CRDs goes through its webhook, which fails with `connection refused` while the webhook pod is not ready. Wait until it is, or install KubeVirt first.
 
Software emulation (no KVM), and one replica of each control-plane component to save memory:
 
```bash
kubectl -n kubevirt patch kubevirt kubevirt --type merge \
  -p '{"spec":{"configuration":{"developerConfiguration":{"useEmulation":true}}}}'
kubectl -n kubevirt patch kubevirt kubevirt --type merge -p '{"spec":{"infra":{"replicas":1}}}'
kubectl -n kubevirt wait kv kubevirt --for=condition=Available --timeout=15m
kubectl get pods -n kubevirt
```
 
### 2.3 CDI
 
```bash
export CDI_VERSION=$(basename $(curl -s -w %{redirect_url} https://github.com/kubevirt/containerized-data-importer/releases/latest))
echo $CDI_VERSION     # should print a version, not an empty line
kubectl apply --server-side --force-conflicts \
  -f https://github.com/kubevirt/containerized-data-importer/releases/download/${CDI_VERSION}/cdi-operator.yaml
kubectl apply -f https://github.com/kubevirt/containerized-data-importer/releases/download/${CDI_VERSION}/cdi-cr.yaml
kubectl wait cdi cdi --for=condition=Available --timeout=10m
kubectl get pods -n cdi
```
 
### 2.4 minikube hostpath permissions (DataVolume imports)
 
On a fresh minikube cluster the CDI importer pod can crash with `Could not create '/data/disk.img': Permission denied`. For a throwaway cluster:
 
```bash
minikube ssh -- sudo chmod -R 777 /tmp/hostpath-provisioner
kubectl delete pod <importer-pod-name> -n <namespace>      # let CDI recreate it
```
 
Run this after the volume's directory exists (a few seconds after creating the DataVolume). It was needed on early imports but not every time. Do not use `777` on a real cluster.
 
### 2.5 Smoke test
 
```bash
cat <<'EOF' | kubectl apply -f -
apiVersion: kubevirt.io/v1
kind: VirtualMachine
metadata:
  name: smoke-test
spec:
  runStrategy: Always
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
kubectl get vmi smoke-test      # right after apply this may say NotFound; retry after a few seconds
kubectl delete vm smoke-test
```
 
## 3. Try the charts without KubePlus
 
Install `virtctl` (for `virtctl console` and `virtctl restart`):
 
```bash
VERSION=$(kubectl get kubevirt.kubevirt.io/kubevirt -n kubevirt -o jsonpath='{.status.observedKubeVirtVersion}')
ARCH=$(uname -s | tr A-Z a-z)-$(uname -m | sed 's/x86_64/amd64/' | sed 's/aarch64/arm64/')
curl -L -o virtctl https://github.com/kubevirt/kubevirt/releases/download/${VERSION}/virtctl-${VERSION}-${ARCH}
chmod +x virtctl && sudo install virtctl /usr/local/bin/
```
 
### 3.1 postgres-vm
 
```bash
helm lint postgres-vm
helm install pg1 postgres-vm -n test --create-namespace
kubectl get dv,vm,vmi -n test
```
 
The DataVolume imports first, then the VM boots, then cloud-init installs PostgreSQL (about 10 minutes under emulation). Until then, connections are refused. Test through the Service:
 
```bash
kubectl run psql-client -n test --rm -i --restart=Never --image=postgres:16-alpine \
  --env=PGPASSWORD=changeme --env=PGCONNECT_TIMEOUT=5 -- \
  psql -h pg1-pg -U postgres -tAc "select 1;"
```
 
To watch the guest: `virtctl console pg1-pg -n test` (user `ubuntu`, password `changeme`, exit with Ctrl+]), then `cloud-init status --long`. Clean up with `helm uninstall pg1 -n test`.
 
### 3.2 datadisk-vm
 
```bash
helm install d1 datadisk-vm -n test
virtctl console d1-vm -n test          # user cirros, password gocubsgo
cat /mnt/data/boots.txt                # one line per boot
virtctl restart d1-vm -n test          # then check boots.txt again: a second line proves the data disk persisted
helm uninstall d1 -n test
```
 
## 4. Deliver the charts through KubePlus
 
Install KubePlus following its own documentation. You need the provider kubeconfig (`kubeplus-saas-provider.json`) and the KubePlus kubectl plugins.
 
The plugins are Python scripts. They need `KUBEPLUS_HOME` set to the directory that contains `plugins/`, and a `python` command on PATH (Ubuntu only ships `python3`):
 
```bash
export KUBEPLUS_NS=default
export PROVIDER=/path/to/kubeplus-saas-provider.json
export KUBEPLUS_HOME=/path/to/dir-containing-plugins
mkdir -p ~/bin && ln -sf /usr/bin/python3 ~/bin/python
export PATH=$HOME/bin:$KUBEPLUS_HOME/plugins:$PATH
kubectl kubeplus commands
```
 
### 4.1 Permissions
 
The provider ServiceAccount cannot create `VirtualMachine` or `DataVolume` objects by default, so every instance fails at `helm install`. Apply the RBAC in this directory (the ClusterRole grants `virtualmachines` in `kubevirt.io` and `datavolumes` in `cdi.kubevirt.io`):
 
```bash
kubectl apply -f rbac/
```
 
### 4.2 Host the chart
 
```bash
helm package postgres-vm        # postgres-vm-0.1.0.tgz
```
 
Put the `.tgz` in a **public** GitHub repository and use a `?raw=true` link:
 
```
https://github.com/<user>/<repo>/blob/<branch>/<path>/postgres-vm-0.1.0.tgz?raw=true
```
 
Registration with a plain `http://` URL served from the host failed with an opaque HTTP 500 from the registration helper (the reason was not identified), while the GitHub form worked. Check the link first:
 
```bash
curl -sIL "<url>" | grep ^HTTP        # final line should be 200
```
 
Put the URL in `chartURL` in `postgres-vm-composition.yaml` (and in `datadisk-vm-composition.yaml` for the second chart). Bump `version:` in `Chart.yaml` and repackage whenever a chart changes.
 
### 4.3 Register and use
 
```bash
kubectl create -f postgres-vm-composition.yaml -n $KUBEPLUS_NS --kubeconfig=$PROVIDER
for i in $(seq 1 20); do kubectl get crds --kubeconfig=$PROVIDER | grep -qi postgresvm && break; sleep 3; done
kubectl grantpermission consumer postgresvmservices "$PROVIDER" "$KUBEPLUS_NS"
kubectl retrieve kubeconfig consumer "$KUBEPLUS_NS" > consumer.conf
kubectl man PostgresVMService -k consumer.conf
```
 
If the CRD never appears, read the composition's `status` and the helper logs (`kubectl logs <kubeplus-pod> -c platform-operator`).
 
Create an instance as the consumer:
 
```bash
cat <<'EOF' | kubectl create -f - --kubeconfig=consumer.conf
apiVersion: platformapi.kubeplus/v1alpha1
kind: PostgresVMService
metadata:
  name: pgtenant1
spec:
  cpu: 1
  memory: 1536Mi
  image: quay.io/containerdisks/ubuntu:22.04
  password: changeme
  diskSize: 4Gi
EOF
kubectl get postgresvmservices pgtenant1 --kubeconfig=consumer.conf -o jsonpath='{.status}{"\n"}'
```
 
KubePlus creates a namespace named after the instance (`pgtenant1`), and the Helm release is `<kind lowercase>-<instance>`, so the VM and Service are named `postgresvmservice-pgtenant1-pg`. Test from inside that namespace:
 
```bash
kubectl run psql-client -n pgtenant1 --rm -i --restart=Never --image=postgres:16-alpine \
  --env=PGPASSWORD=changeme --env=PGCONNECT_TIMEOUT=5 -- \
  psql -h postgresvmservice-pgtenant1-pg -U postgres -tAc "select 1;"
```
 
An error from the Helm install (for example a missing RBAC rule) appears in `status.helmrelease`. A VM that cannot start (for example a quota rejecting the pod) does **not** show in `status`: check `kubectl get events -n <instance>` and `kubectl get vmi -n <instance>`.
 
### 4.4 Clean up
 
Delete the instances first, then the compositions, then the RBAC:
 
```bash
kubectl delete postgresvmservices pgtenant1 --kubeconfig=consumer.conf
kubectl delete resourcecomposition postgres-vm-composition -n $KUBEPLUS_NS --kubeconfig=$PROVIDER
```
 
Deleting a composition removes its instances and (after a short delay) its CRD, but leaves any `ResourcePolicy` and `ResourceMonitor` objects behind. See the gap report.
 
## 5. Troubleshooting
 
| Symptom | Cause | Fix |
|---|---|---|
| `connection refused` on a webhook while installing KubeVirt | KubePlus's webhook backend not ready | Wait for the pod, retry |
| `metadata.annotations: Too long` | KubeVirt CRD too large for client-side apply | `kubectl apply --server-side --force-conflicts` |
| API server timeouts, high load, 80% iowait | minikube container capped at 3 GiB | `docker update --memory=5g --memory-swap=6g minikube` |
| `no space left on device` pulling images | node disk full | free space, `docker system prune` |
| Importer pod `Permission denied` on `/data/disk.img` | minikube hostpath volume ownership | section 2.4 |
| VM Running but unreachable through the Service | default bridge binding on this cluster | the charts use `masquerade` |
| `virtualmachines.kubevirt.io is forbidden` in `status.helmrelease` | provider ServiceAccount has no VM rules | `kubectl apply -f rbac/` |
| `exceeded quota ... limits.cpu` events, VMI stuck `Pending` | quota smaller than the launcher pod's limits | raise the quota, then delete the VMI |
| `kubectl grantpermission`: unknown command | plugins not on PATH | section 4 |
| Plugin: `python: command not found` | Ubuntu has only `python3` | symlink in `~/bin` |
 
## 6. Known limitations
 
- Resource policy (`podconfig`) is not applied to any pod in the tested KubePlus build, VM or not.
- Editing an instance's `spec` is accepted but no Helm upgrade ran in testing.
- A DataVolume's size cannot be changed after creation.
- Metrics are pod-level only.
- Not tested: Multus, multi-node placement, KVM hardware.
 
Details and evidence are in [the gap report](../../docs/Investigate-VM-based-applications-as-services.md).
 
