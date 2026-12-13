# KubeVirt VM workloads on KubePlus: gap report (issue #1522)

Tested 2026-12-11 to 2026-12-13 on a single-node minikube cluster under **software emulation** (no KVM).

How to read this report:

- **Observed**: seen directly in command output during testing.
- **Inferred**: reasoned from observed output or from the source code, not confirmed by a direct test.
- **Not tested**: could not be tested in this environment, or was skipped.

## Summary

KubePlus can deliver both VM-based sample charts as per-tenant managed services. For each instance it created a namespace, installed the Helm release, discovered the VM resource chain, created NetworkPolicies that blocked cross-namespace traffic, and cleaned everything up on delete. None of that needed KubePlus code changes.

It does not work as-is, for four reasons:

1. **Permissions (VM-specific).** The provider ServiceAccount has no rules for `kubevirt.io` or `cdi.kubevirt.io`, so every VM instance failed at `helm install` until a ClusterRole was added.
2. **Documented controls that do nothing (general, not VM-specific).** Pod-level `ResourcePolicy` (`podconfig`) is not applied to any pod, and the `allow-external-traffic` NetworkPolicy selects a label that nothing adds anymore. The source comments say pod-level policy was deprecated; the docs still describe it.
3. **Silent failures (partly VM-specific).** A ResourceQuota that rejects the `virt-launcher` pod leaves the instance `status` looking healthy. Edits to an instance (`memory`, `dataDiskSize`) are accepted but no Helm upgrade ran, and nothing tells the consumer.
4. **Quota sizing and metrics need VM awareness (VM-specific).** KubeVirt's launcher pod adds memory overhead and, in a namespace with a limits quota, CPU and memory limits. KubePlus metrics are pod-level only, and the storage metric was exactly 2x the PVC size.

## Checklist verdicts

| Area | Verdict | One-line reason |
|---|---|---|
| Permissions | **Broken as-is**, works with added RBAC | Provider SA lacks `kubevirt.io` and `cdi.kubevirt.io` rules |
| Resource policies | **Not applied** (any workload, not VM-specific) | `podconfig` stored but never applied; docs outdated |
| Resource quota (the working control) | **Works with caveats** | Needs all four keys; VM launcher cost far above guest size; failure invisible to consumer |
| Discovery | **Works** | Graph follows VM, VMI, launcher pod and DataVolume, PVC, PV |
| Monitoring | **Works with caveats** | Pod-level only; storage metric 2x; one plugin crash |
| Network isolation | **Works** on the pod network | Cross-namespace blocked; external-access policy inert; Multus not tested |
| Storage | **Works with caveats** | ~6% PVC overhead charged to quota; import fails on minikube hostpath without a permission fix |
| Node placement | **Not tested** (single node) | Node selection lived in the deprecated pod-policy code |
| Instance lifecycle | **Mixed** | Create, restart, delete work; instance edits silently ignored; orphaned policy objects |

## Environment

| Item | Value |
|---|---|
| Host | AWS EC2, Ubuntu, 2 vCPU, 7.6 GiB RAM (`free -h`), 4 GiB swapfile added, 48 GB root volume |
| Cluster | minikube (docker driver), 1 node, Kubernetes v1.37.3 |
| Minikube container memory | Raised from the 3 GiB default to 5 GiB with `docker update` |
| KubeVirt | v1.10.0, `useEmulation: true`, `infra.replicas: 1` |
| CDI |  v1.67.0|
| Helm | v4.3.2 |
| KubePlus | chart `kubeplus-chart-4.2.2`; images `crd-registration-helper:3.2.0`, `platform-operator:3.0.7`, `helmer:3.1.1`, `consumerui:0.0.8`, `crd-hook:latest` |
| Source reviewed | cloud-ark/kubeplus commit `9be470e` (2026-11-16). The deployed chart's app version (`4e45f37...`) was **not** in the clone, so code findings are against `9be470e` |
| StorageClass | `standard` (`k8s.io/minikube-hostpath`), `ALLOWVOLUMEEXPANSION: false` |

All timings below are from software emulation on this host. They are not representative of KVM hardware.

### Setup problems worth knowing about (observed)

| Problem | Symptom | Fix |
|---|---|---|
| KubePlus webhook backend not ready | First `kubectl create` of the KubeVirt operator failed: `failed calling webhook "platform-as-code.crd-binding.v1" ... connection refused` | Wait for the webhook pod; re-apply |
| KubeVirt CRD too large for client-side apply | `metadata.annotations: Too long` | `kubectl apply --server-side --force-conflicts` |
| `spec.running` deprecated | Warning on VM create | Use `runStrategy: Always` |
| minikube default 3 GiB memory | API server TLS timeouts, 82% iowait, load average 48 | `docker update --memory=5g --memory-swap=6g minikube` |
| Node out of disk during Ubuntu image pull | `no space left on device` in containerd; VMI flapped Pending/gone | Freed space (exact cause not recorded) |
| CDI importer cannot write to hostpath volumes | Importer `CrashLoopBackOff`: `Could not create '/data/disk.img': Permission denied` | `minikube ssh -- sudo chmod -R 777 /tmp/hostpath-provisioner`, then delete the importer pod. Needed on a fresh cluster; not needed on every later import |

## Charts tested

| Chart | What it does |
|---|---|
| `postgres-vm` | Ubuntu 22.04 VM. Root disk is a DataVolume created through `dataVolumeTemplates`. Cloud-init installs PostgreSQL. Service on 5432. Masquerade networking |
| `datadisk-vm` | Cirros VM with an ephemeral `containerDisk` root and a **separate data disk from a standalone DataVolume** (registry import). A boot script appends a line to `/mnt/data/boots.txt` |
| Mixed VM + container chart | **Not done** (stretch goal) |

Issues found while developing `postgres-vm` (observed):

- **Default bridge binding left the VM unreachable** through the Service on this cluster (connections timed out; the guest NIC was down). Masquerade fixed it. Changing the binding on an existing VM left the guest NIC down after restart.
- **`containerDisk` root was too small** for `apt install postgresql` (`no space left on device` inside the guest). A DataVolume root disk with an explicit size fixed it.
- **A glob in a shell redirect failed silently in `runcmd`:** `echo ... >> /etc/postgresql/*/main/pg_hba.conf` did not expand. `echo ... | tee -a ...` works.

## Findings by checklist item

### 1. Permissions: broken as-is

**Observed.** The first instance failed immediately with this error in `status.helmrelease`:

```
virtualmachines.kubevirt.io is forbidden: User "system:serviceaccount:default:kubeplus-saas-provider"
cannot create resource "virtualmachines" in API group "kubevirt.io" in the namespace "pgtenant1"
```

After adding a ClusterRole, `postgres-vm` installed. `datadisk-vm` then failed with the same kind of error for `datavolumes.cdi.kubevirt.io` and worked once that rule was added.

**Minimal resources found:**

| Rule | Needed for |
|---|---|
| `kubevirt.io` / `virtualmachines` | Any VM chart (a root DataVolume from `dataVolumeTemplates` is created by KubeVirt, not Helm) |
| `cdi.kubevirt.io` / `datavolumes` | Charts that declare a `DataVolume` directly |

`virtualmachineinstances` and `persistentvolumeclaims` were not needed. A ClusterRole and ClusterRoleBinding are required because instance namespaces are created dynamically. The YAML is in the appendix.

**Not verified.** The verbs were not minimized (the role grants `get, list, watch, create, update, patch, delete`). The existing `kubeplus-saas-provider` ClusterRole was not inspected.

**Also observed.** The raw Helm error reaches the consumer in `status.helmrelease`, including the provider's ServiceAccount name.

### 2. Resource policies: not applied (any workload)

**Observed.**

- `ResourcePolicy` objects held the requested values (limits `2000m`/`3Gi`, requests `100m`/`1Gi`) and were created before the instances.
- `virt-launcher` `compute` containers in all of `pgtenant1` (before and after a VM restart), `pgtenant2` (created after the policy) and `dd1` showed **no** CPU or memory limits and KubeVirt's own requests.
- A control with an ordinary container service (`PolicyHelloService`, the public hello-world chart, policy limits `200m`/`128Mi`) also got `resources: {}` on the pod (recreated once), on the Deployment, and in the rendered Helm manifest.
- The live `platform-as-code.crd-binding` webhook covers CRDs, namespaces and KubePlus's own API groups only. It has no pod rule.
- Editing a `ResourceComposition` did not update the existing `ResourcePolicy`: the composition said `1Gi` while the policy object still said `3Gi`.

**Source (commit `9be470e`).**

- `mutating-webhook/webhook.go:275`: `// Deprecating support for Pod-level policies.` The pod-handling block below it is commented out.
- `deploy/crd_registration_helper.py:666`: `# We are no longer supporting Pod level policies`.
- `platform-operator/.../types.go:119` defines the `podconfig` field, and nothing else reads it.
- `docs/kubeplus-components.rst:138` and the sample example still describe "Pod-level mutations".

**Conclusion.** The VM-specific question (does pod-level policy break `virt-launcher` pods?) could not be tested, because policy has no effect on any pod in this deployment. **Not verified:** the deployed build's source.

**Measured launcher sizing (useful for any future VM-aware policy):**

| Guest memory | Launcher memory request | Overhead |
|---|---|---|
| 1536Mi (postgres-vm) | 1804Mi | 268Mi (also in the pod annotation `kubevirt.io/memory-overhead-bytes: 281018368`) |
| 512Mi (datadisk-vm) | 778Mi | 266Mi |

The CPU request was `100m` for a 1-core guest. Actual memory use of the Postgres launcher reached about 2.2 GiB (metrics output), above its 1804Mi request.

### 3. Resource quota: works with caveats

**Observed.**

- The admission webhook rejects a quota unless all four keys are present: `requests.cpu`, `requests.memory`, `limits.cpu`, `limits.memory`.
- KubePlus created a `ResourceQuota` per instance with those values and no `LimitRange`.
- With `limits.cpu: 1`, a 1-core VM could not start: `exceeded quota ... requested: limits.cpu=1015m ... limited: limits.cpu=1`, repeated on every retry. The VMI stayed `Pending` and the VM `Starting`.
- **The instance `status` showed only the Helm release name.** The failure was visible only in namespace events.
- After the quota was raised to `limits.cpu: 2`, the VMI did not recover within the 1 to 2 minutes watched. Deleting the VMI started it in 20 seconds.
- Cost of one 512Mi, 1-core VM in quota (`kubectl describe resourcequota`): `limits.cpu` 1015m, `limits.memory` 1,691,584,256 B, `requests.cpu` 105m, `requests.memory` 850,792,128 B. The `compute` container alone had CPU limit `1`, memory limit `1556Mi` (exactly 2x its `778Mi` request), requests `100m`/`778Mi`.

**Inferred.** The launcher pod in a namespace without a quota had no limits. With a limits quota it had CPU and memory limits, even though the VM spec contains none. KubeVirt probably adds them when the namespace has a limits quota. This was not confirmed in KubeVirt's code or docs. The extra ~15m CPU and ~60 MB memory on top of `compute` are probably the other containers in the pod; this was not matched to specific containers.

**Storage quota (partly tested).** A manually added `requests.storage: 2Gi` quota refused a second 1Gi DataVolume. The message showed `requested: requests.storage=1138166334, used: requests.storage=1138166334`, so quota is charged on the **provisioned** size (about 6% above the request). The DataVolume sat `Pending` with `ErrExceededQuota`. **Not tested:** whether KubePlus's own `quota:` section accepts storage keys, and the effect of the import's scratch PVC on quota.

### 4. Discovery: works

**Observed.** `kubectl connections` for `PostgresVMService/pgtenant1` listed the Namespace, launcher Pod, PVC, PV, DataVolume, ServiceAccount, Service, VirtualMachineInstance and VirtualMachine. For `datadisk-vm` it also reached the standalone DataVolume through the PVC's owner reference. The VM appears under the VMI (and the DataVolume), not directly under the instance.

### 5. Monitoring: works with caveats

**Observed.** `kubectl metrics ... -o prometheus` returned launcher-pod CPU, memory, network, `pods`, `containers` and `oom_events`. Nothing comes from inside the guest.

- **Storage metric is 2x the PVC size.** `pgtenant2`: metric 9,105,330,668 vs PVC 4,552,665,334. `dd1`: 2,276,332,668 vs 1,138,166,334. **Inferred:** the PVC and its PV are counted separately.
- **`containers` counts init containers.** `dd1`'s launcher pod has 1 regular container (`compute`) and 3 init containers, and the metric reported 4.
- **One plugin crash.** `kubectl metrics` failed with `TypeError: string indices must be integers` in `_get_cpu_memory_usage_kubelet` while the old launcher pod was still terminating after a VM restart. The same command worked on a stable pod. **Inferred:** a race on a terminating pod; not reproduced on purpose.

### 6. Network isolation: works on the pod network

**Observed.**

- Each instance namespace gets two NetworkPolicies: `restrict-cross-ns-traffic` (all pods; ingress only from the same namespace) and `allow-external-traffic` (selector `partof=<kind>-<instance>`).
- A pod in `default` timed out connecting to the VM's Service in `pgtenant2`; a pod inside `pgtenant2` connected.
- `allow-external-traffic` is **inert**: neither the `virt-launcher` pod nor a hello-world pod carries `partof=...`. The label was added by the pod-mutation code that is now commented out (`webhook.go`), so this affects every workload, not only VMs.

**Not tested.** Multus secondary interfaces (not installed). The test used masquerade networking only.

### 7. Storage: works with caveats

**Observed.**

- DataVolume imports work. Cirros imported in about a minute. The 8Gi Ubuntu root disk imported in about a minute with the image cached.
- Each volume is provisioned about 6% above the request (`1Gi` -> 1,138,166,334 B; `4Gi` -> 4,552,665,334 B; `8Gi` -> 9,105,330,668 B). This is probably CDI's default filesystem overhead (not checked in the CDI config).
- A registry import creates a `-scratch` PVC of the same size for the duration of the import.
- On minikube's hostpath provisioner the CDI importer failed with `Permission denied` until the directory permissions were opened (see Environment).
- **Resize is not possible.** Through Helm, changing a standalone DataVolume's size fails: `admission webhook "datavolume-validate.cdi.kubevirt.io" denied the request: Cannot update DataVolume Spec`. Patching the PVC directly is refused because the StorageClass has `ALLOWVOLUMEEXPANSION: false`.
- Through KubePlus, the same `dataDiskSize` edit produced no error at all (see Lifecycle).

**Not tested.** A StorageClass that supports expansion. Provisioning time for a large image on KVM hardware.

### 8. Node placement: not tested

The cluster has one node. The `nodeSelector` field in the sample policy was part of the deprecated pod-policy code, so KubePlus no longer applies it. Node selection for KVM-capable nodes would have to be set in the chart (not tested).

### 9. Instance lifecycle: mixed

**Works (observed).**

- Create: namespace, Helm release, VM, DataVolume and Service were created for every instance.
- Restart preserved data. The `datadisk-vm` data disk kept `/mnt/data/boots.txt` across a `virtctl restart` (two lines, 16:54:48 and 17:06:39), and PostgreSQL survived a restart on the DataVolume root disk.
- Delete through KubePlus left nothing behind: `ddq1` went from 6 remaining objects to 0 in about 11 seconds (two 10-second polls). `kubectl get pv` showed no leftover PVs, and the hostpath directory held no tenant volumes afterwards. Deletion time for the Postgres instance was not measured.
- A failed Helm upgrade did not block the next one (standalone `helm upgrade` test: failed revision 2, then successful revision 3).

**Broken (observed).**

- **Instance edits are accepted but not applied.** Patching `spec.memory` on `pgtenant2` (1536Mi to 1792Mi) updated the instance spec, but `helm history` stayed at revision 1 and the VM kept `1536Mi`. On `dd1`, patching `memory` (512Mi to 640Mi) and `dataDiskSize` (1Gi to 2Gi) left the VM at 512Mi and the DataVolume at 1Gi, and the status showed no error. The consumer's spec and the real resources disagree. **Not verified:** what actually triggers a KubePlus Helm upgrade (earlier logs did show "Performing Helm upgrade" during resync of an existing namespace).
- **Deleting a `ResourceComposition` leaves orphans.** It did remove the instance namespace (`phs1` was gone) and three of the four generated CRDs within about 30 seconds. `postgresvmservices` was still present and had to be deleted by hand. The `ResourcePolicy` and `ResourceMonitor` objects remained, and deleting them was refused by KubePlus's webhook: `Custom Resource instance cannot be deleted. It is not ready yet.`

**Standalone Helm behavior for comparison (observed).** Changing a VM spec field such as memory succeeded at the Helm level but set `RestartRequired` ("a non-live-updatable field was changed"). The VM kept the old value until restarted. Live migration was unavailable (`LiveMigratable: False`, RWO storage).

### 10. Measurements (software emulation only)

| Measurement | Result |
|---|---|
| `postgres-vm` instance created to PostgreSQL reachable (`pgtenant2`) | about 11 minutes (06:26:39Z to 06:37:34Z), image cache warm |
| `datadisk-vm` instance created to VM Running (`dd1`) | about 69 seconds |
| Launcher memory overhead | 266 to 268Mi per VM |
| Comparison with an equivalent container chart | **Not done** |

## Other observations

- **Chart registration with a non-GitHub URL failed.** A `ResourceComposition` whose `chartURL` was `http://<host>:8000/postgres-vm-0.1.0.tgz` (with and without `?raw=true`) made the helper's `/registercrd` return a raw HTML `500 Internal Server Error`, which KubePlus stored in the composition's `status`. The same chart from a GitHub `...tgz?raw=true` URL registered immediately. Pods could fetch the plain-HTTP URL (curl returned 200). The cause was not identified (the handler's `get_chart_yaml` was not read). Integer values in `values.yaml` (`cpu: 1`) were not a problem.
- **A credential appears in logs.** The `crd-registration-helper` container logged the full token of the `kubeplus-saas-consumer` ServiceAccount at startup.
- **`crd-hook` uses the `latest` tag** while the other containers are pinned.
- **Webhook dependency.** The webhook has `failurePolicy: Fail`, so CRD and namespace creation is blocked while its backend is down (observed on the first KubeVirt install).
- **Plugin setup.** The kubectl plugins need `KUBEPLUS_HOME` set and a `python` binary on PATH (Ubuntu ships only `python3`).

## Proposed follow-up issues

Each of these needs a KubePlus change. Issues 1 to 3 are not VM-specific, but VM testing exposed them.

1. **Docs: ResourcePolicy pod-level `podconfig` is documented but not applied.**
   *Evidence:* sections 2 and 6 above. *Proposed fix:* remove pod-level policy from the docs and samples, or restore it. Decide whether `quota:` is the supported mechanism, and say so.
2. **`allow-external-traffic` NetworkPolicy matches no pods.**
   *Evidence:* it selects `partof=<kind>-<name>`, which only the commented-out pod mutation added. *Proposed fix:* select on a label that is still applied (for example a label from the Helm release), or have KubePlus label the pods of a release another way.
3. **Instance edits are accepted without any Helm upgrade or error.**
   *Evidence:* section 9. *Proposed fix:* run a Helm upgrade when `spec` changes, or reject updates with a clear message. Surface the result in `status`.
4. **Pod-creation failures are not reflected in the instance status.**
   *Evidence:* the quota rejection loop left `status` unchanged. *Proposed fix:* report the VMI/Deployment readiness or the latest `FailedCreate` event in `status.error` (the CRD already defines that field).
5. **Provider RBAC for custom resource kinds in charts.**
   *Evidence:* section 1. *Proposed fix:* document the extra rules needed for VM charts (appendix) and add a documented mechanism for providers to extend the provider ServiceAccount's permissions per service. Consider not echoing the ServiceAccount name to consumers.
6. **Chart registration fails with an opaque 500 for non-GitHub chart URLs.**
   *Evidence:* "Other observations". *Proposed fix:* document supported URL forms, return a readable error in the composition status instead of HTML, and test plain-HTTP and non-GitHub hosts.
7. **Metrics: storage double-counted, init containers counted as containers, crash on terminating pods.**
   *Evidence:* section 5. *Proposed fix:* count each volume once, count only regular containers (or label them), and handle a pod that disappears mid-query.
8. **VM-aware quota and resource sizing.**
   *Evidence:* section 3. *Proposed fix:* document or compute quota for VM workloads from guest memory plus launcher overhead (about 266 to 268Mi) and the limits KubeVirt adds under a limits quota. Consider requiring only the keys a provider actually wants, since forcing `limits.*` blocks VMs unless generously sized.
9. **Deleting a `ResourceComposition` leaves `ResourcePolicy`/`ResourceMonitor` objects that cannot be deleted.**
   *Evidence:* section 9. *Proposed fix:* garbage-collect them with the composition (owner references) and relax the "not ready yet" webhook check for cleanup.
10. **The registration helper logs a ServiceAccount token.**
    *Evidence:* "Other observations". *Proposed fix:* stop printing secret material.
11. **Docs: values that cannot change after creation (for example DataVolume size).**
    *Evidence:* section 7. *Proposed fix:* document immutable VM-chart values, and make the consumer see the error when an edit hits one.

## Not tested

- Multus secondary interfaces
- Node isolation and KVM-capable node placement (single-node cluster)
- KubePlus's `quota:` section with storage keys; scratch PVC effect on quota
- A mixed VM + container chart
- Container-chart comparison for creation time and overhead
- The deployed KubePlus build's source (only commit `9be470e` was read)
- What triggers a KubePlus Helm upgrade
- Whether the root `containerDisk` resets across restarts (only data-disk persistence was verified)
- Behavior on KVM hardware and on a StorageClass that supports expansion

