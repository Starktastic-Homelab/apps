# Jellyfin retained block storage

Since 2026-12-03 Jellyfin's `/config` is the retained claim `media/jellyfin-iscsi`, a
64Gi volume on the storage VM (VM 101, LVM + LIO) mounted through democratic-csi
`node-manual` ([ADR 0017](../adr/0017-retained-block-storage-vm-iscsi.md)). Its PV and
PVC come from the `jellyfin` entry in
[`retained-volumes.json`](../../infrastructure/base-configs/files/retained-volumes.json),
rendered by
[`retained-volumes.yaml`](../../infrastructure/base-configs/templates/retained-volumes.yaml).
The former Proxmox CSI claim `media/jellyfin-config-block` and its image
`homelab//k3s-block/9999/vm-9999-jellyfin.raw` are gone: the claim was removed in
#1809 and the image deleted on 2026-12-10. Everything under "History" describes
retired storage; do not follow it as a procedure.

## Normal operation and rebuilds

Use the normal Packer, Terraform and Ansible PR flow. Git reconstructs the binding.
Do not remove the PV/PVC's Retain, RWOP or Argo prune/delete protections to resolve
an attachment problem.

The volume root carries the marker `.homelab-jellyfin-data` holding exactly
`homelab/jellyfin/data/v1` and a newline. The
[generic marker guard](retained-startup-guard.md) checks it before Jellyfin
starts. Never write or rewrite the marker by hand.

Current procedures are the storage VM runbooks:

- Growth: [storage-vm-growth.md](storage-vm-growth.md).
- Backup and restore: [storage-vm-restore.md](storage-vm-restore.md). For
  Jellyfin, also suspend the LDAP jobs while Jellyfin is stopped, copy each SQLite database
  with its WAL file and keep plugin state, and protect the private API/LDAP
  credentials in any copy. Restoring older data discards later writes: never use
  it as an ordinary rollback.
- Fencing a worker: [storage-vm-fencing.md](storage-vm-fencing.md).
- Read-only filesystem: [storage-vm-readonly-fs.md](storage-vm-readonly-fs.md).
- Storage VM rebuild: [storage-vm-rebuild.md](storage-vm-rebuild.md).

## History

`/config` moved from the NFS claim `jellyfin-config`, to an iSCSI volume on the
TrueNAS ZVOL `apps/iscsi`, to Proxmox CSI on 2026-10-06, and to the storage VM on
2026-12-03. The move to the storage VM is described in the
[storage VM cutover runbook](storage-vm-cutover.md).

From 2026-10-06 until 2026-12-03, Jellyfin consumed `media/jellyfin-config-block`,
attached by stock Proxmox CSI from the ext4 raw image above under the reserved
owner9999. Its backup policy then: the dataset had six-hour snapshots with one-week
retention; a cold backup needed a Git writer hold, stopped Jellyfin,
suspended/completed LDAP jobs, clean unmount and no writers; a backup was accepted
only after off-NAS transfer, full hashing, independent restore and application
acceptance on a disposable isolated guest.

The [October6 cutover report](../superpowers/reports/2026-10-06-proxmox-csi-jellyfin-cutover.md)
records the verified encrypted off-NAS backup and original ext4 UUID taken at cutover.
The TrueNAS iSCSI setup is unrelated to today's storage VM. The [iSCSI cleanup plan](../superpowers/plans/2026-10-06-retire-jellyfin-iscsi.md)
removed unused export metadata, driver, old bindings and guards. The ZVOL
`apps/iscsi` and TrueNAS snapshot task 2 were deleted on 2026-11-15. The October
backup of the pre-cutover iSCSI source was most likely among the
[recovery copies deleted on 2026-11-16](../proxmox-csi.md#retired-migration-sources-2026-11-16); treat it as gone.

### Retired tools

The old service-specific iSCSI/NFS migration and status/preflight scripts are
retired, along with their manual workflows and Ansible enrollment/fencing roles.
Use Git history and dated operational receipts for incident analysis; do not
reapply historical manifests or use old release records to authorize writers.

The original NFS claim `jellyfin-config`, its PV and the `jellyfin-storage-hold`
admission policy were retired on 2026-11-16. The archive under
`/mnt/apps/pv/media/jellyfin-config` (unchanged since June 2026) is deleted on
TrueNAS after the retirement. Until they age out, copies remain in the `apps/pv`
snapshots, the `usbbk` replica and the off-site restic `daily` snapshots under
`/srv/backup-src/pv/media/jellyfin-config`; the longest-lived is the 2026-11-15 weekly.
The [CSI README](../proxmox-csi.md#retired-migration-sources-2026-11-16)
states when the restic copies age out (about 2027-01-10, not pinned).
