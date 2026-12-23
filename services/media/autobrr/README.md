# Autobrr retained configuration

Autobrr keeps SQLite and its private `config.toml` together on a retained iSCSI
volume served by the storage VM ([ADR 0017](../../../docs/adr/0017-retained-block-storage-vm-iscsi.md)).
The image, Authentik/OIDC settings and session secret remain unchanged. Shared
media and downloads remain on NFS.

| Resource | Binding |
| --- | --- |
| Claim | `media/autobrr-iscsi`, 1Gi, ReadWriteOncePod |
| Volume | PV `autobrr`, `org.democratic-csi.node-manual`, ext4, Retain |
| Backing | LV `autobrr` on the storage VM, target `iqn.2026-11.net.starktastic.storage:autobrr` |
| Declared by | entry `autobrr` in `infrastructure/base-configs/files/retained-volumes.json` |
| Placement | One replica, Recreate, healthy k3s worker |

The data moved from Proxmox CSI to the storage VM on 2026-12-01 (#1774). The PV and
PVC are rendered from the retained inventory, so they survive a cluster rebuild through
Git. The old Proxmox CSI binding `autobrr-config-block` was removed (#1780); its image
`k3s-block:9999/vm-9999-autobrr.raw` is kept unchanged as a rollback copy.

The read-only startup init container runs the generic marker guard (`infrastructure/base-configs/files/retained-startup/guard.py`, ConfigMap `retained-startup-guard`) for
app `autobrr`, kind `config`: `.homelab-autobrr-config` in the volume's root must be a
regular file holding exactly `homelab/autobrr/config/v1` and a newline. The marker's
name differs from the id's default (`.homelab-autobrr-data`), so
`infrastructure/base-configs/files/retained-guard-overrides.json` pins it. It checks no config,
SQLite header or schema, and it does not create files or replace the stock
application's WAL recovery. A missing or wrong marker blocks startup pending
verified recovery.
Pod security overrides suppress a kubelet fsGroup rewrite, preserving numeric
ownership from the old directory; the application's existing root execution is
unchanged.

The stopped-writer cutover kept a cold backup outside the NAS and checked
restored bytes, metadata and SQLite integrity before opening the CSI writer.
Filebrowser's writable parent-directory access and the NFS provisioner were
stopped during the cold copy. The old `media/autobrr` NFS source, its Pod
admission hold and the cold backup were
[retired on 2026-11-16](../../../docs/proxmox-csi.md#retired-migration-sources-2026-11-16);
recover from the retained volume and its backups, never from an old SQLite copy.

PostgreSQL enrollment remains available but unused by Autobrr. The pinned stock
release path saves each matching release before running actions; a database
write failure aborts that path. The February source history contains eight rows
with invalid UTF-8 that PostgreSQL rejects. Keeping SQLite avoids introducing
that backend-specific announcement failure while eliminating SQLite over NFS.
See the pinned [release processing](https://github.com/autobrr/autobrr/blob/v1.86.0/internal/release/service.go#L523)
and [release insert](https://github.com/autobrr/autobrr/blob/v1.86.0/internal/database/release.go#L49).

Qualification and live acceptance are separate: local guard tests and an isolated
stock application restore do not prove that production has moved. The cutover
receipt must identify the live target before final reconciliation and hold release.
