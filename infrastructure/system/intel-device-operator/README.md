# intel-device-operator

The Intel device plugins operator (Helm chart, `app.yaml`) and one `GpuDevicePlugin` CR
(`manifests/gpu-device-plugin.yaml`). The operator builds the `intel-gpu-plugin-intel-gpu` DaemonSet at
runtime, so the ArgoCD diff preview never shows its args or mounts. Renovate never automerges either package.

## Bumping

- Bump the chart and the plugin image to the same version in one PR. The operator's webhook rejects a plugin
  image older than itself, and the plugin's flags must match the mounts the operator gives it.
- Before merging, read the release notes and `pkg/controllers/gpu/controller.go` (`getPodArgs`,
  `UpdateDaemonSet`) plus `deployments/gpu_plugin/base/intel-gpu-plugin.yaml` at the target tag in
  intel/intel-device-plugins-for-kubernetes. An existing DaemonSet is updated in place, not recreated, so
  anything `UpdateDaemonSet` doesn't sync stays as an older operator left it.
- Expect a short window of 0 capacity between the operator rollout and the CR's image change (sync wave 5).
  Running GPU pods keep their devices; only new GPU pods wait.

## Checking after the sync

Run from VM300, once the operator Deployment and the plugin DaemonSet have both finished rolling out:

```sh
kubectl -n kube-system rollout status deploy/inteldeviceplugins-controller-manager
kubectl -n kube-system rollout status ds/intel-gpu-plugin-intel-gpu
# args vs mounts: -prefix=/host needs host /dev mounted at /host/dev (0.37.3 template)
kubectl -n kube-system get ds intel-gpu-plugin-intel-gpu -o jsonpath='{.spec.template.spec.containers[0].args}{"\n"}{range .spec.template.spec.containers[0].volumeMounts[*]}{.name}={.mountPath}{"\n"}{end}{range .spec.template.spec.volumes[*]}{.name}<-{.hostPath.path}{"\n"}{end}'
# both workers must report 20
kubectl get nodes -l intel.feature.node.kubernetes.io/gpu=true -o custom-columns='NODE:.metadata.name,CAP:.status.capacity.gpu\.intel\.com/i915,ALLOC:.status.allocatable.gpu\.intel\.com/i915'
kubectl -n kube-system logs ds/intel-gpu-plugin-intel-gpu --tail=50   # must go past "resource share count"
```

If capacity stays 0, revert the chart and image in one PR. In 2026-12 operator 0.37.2 added `-prefix=/host`
but kept the old `/dev/dri` and `/sys/class/drm` mounts on upgrade (issue #2416, fixed in 0.37.3): the plugin
started, logged only "resource share count = 20", and both workers advertised 0 for 44 h.
