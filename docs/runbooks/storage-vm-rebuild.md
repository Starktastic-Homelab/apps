# Storage VM rebuild

A deliberate rebuild of the storage VM from its packer template (ADR 0017, Storage VM "A deliberate rebuild is its
own PR" and Disposable). The data disks are owned by a placeholder VMID, so they survive. The rebuild is one
terraform PR on the storage root alone (until 2026-12-27 a lift and restore pair), or part of a joint rebuild:
"Together with the k3s VMs". It may follow a k3s rebuild on the same night, once the new cluster is
healthy, or run on its own on the template that terraform `main`'s manifest names. Gate F1 (migration plan Task 3.7)
ran the first form of this runbook on 2026-11-25 (terraform#252 and #253, F1 PASS) with one writer scaled to 0. This
form drains the nodes instead. It ran on 2026-12-27 with one-off scripts (24 min of storage outage) and on
2026-12-29 with `storage-day.py`, which replaces them (22 min). Also here: what to do when the storage VM is down.

Where commands run:
- `[P]`: root on pve, `ssh pve` from the workstation `homelab-ws`.
- `[S]`: root on the storage VM, `qm guest exec <D1:storage_vmid>` on pve. ASCII only, no single quotes in the row.
- `[K]`: `k3s kubectl` on the master, `qm guest exec <master vmid>` on pve. `[N]`: root on a worker,
  `qm guest exec <worker vmid>`.
- `[W]`: the workstation (`gh`, `git`).
- `[D]`: `scripts/storage/storage-day.py` of this repo, on the workstation, from a checkout of `main`. `read` and `gate`
  are read-only; `drain` and `uncordon` change nothing but the k3s nodes.

`R` = `/dev/disk/by-id/virtio-retained`, `G` = `/dev/disk/by-id/virtio-regen`, written out in `[S]` rows. `N` = the
number of entries in `retained-volumes.json` on apps `main` on the day.

k3s-block registration: the data disks live on Proxmox storage id `k3s-block` (NFS server `10.9.9.30`, export
`/mnt/apps/k3s-block`, node `pve`). This is the one apps record of it since `shared-storage-settings.json` went
with the Proxmox CSI retirement (ADR 0017 Migration 4).

## When a rebuild is due

The storage VM gets OS updates only by a rebuild on a new image (Ben, 2026-12-27). Nothing upgrades it while it runs.

- With a planned k3s rebuild: consider it, if the storage image is newer than the one that runs.
- At the latest when the image is 180 days old: `StorageImageOld` fires. `[S]` `stat -c %w /` shows the build date.
- Without waiting: a published flaw that a worker or an allowed SSH source can use (the kernel's iSCSI target or
  network code, OpenSSH, nftables). No alert watches for these.

## Before you start

- **Ben OK** for each merge and for each block of live steps: the drain, the two dispatches, the uncordon.
- Maintenance lock `FREE` before the drain and before each merge. The apply's storage step takes it itself.
- `[W]` `kubectl get nodes` answers with the nodes of today. After a k3s rebuild on the same night, first run ansible
  `scripts/get-kubeconfig.sh`: the old file is for the old cluster. It stops on the master's new SSH host key: compare
  `ssh-keyscan -t ed25519 <master ip>` with `/etc/ssh/ssh_host_ed25519_key.pub` read through `qm guest exec`, and only
  if they are equal run `ssh-keygen -R <master ip>`.
- `[D]` `read` and `gate` work: `read` ends with exit 0, `gate` prints `PASS`. This is the test of the script while the
  house still runs. No volume is due for deletion that day (`storage_pending_delete`): it would show in the compare.
- Outside every backup window. The hourly `storage.yml` runs are not held: merge the rebuild PR after that hour's
  `:05` UTC run (the pve backstop) has ended and before `:40` UTC. GitHub's own cron may fire at any minute; if a
  scheduled run reaches the fresh root first, the export gate reads that run.
- Pre-checks (read-only): `[P]` `ha-manager status` lists no HA resource for the VM; `pvesr list` has no job for it;
  `qm config <D1:storage_vmid> | grep -E "^(protection|lock|hookscript):"` prints nothing; no ACL on
  `/vms/<D1:storage_vmid>` (a destroy drops it, memory `pve-destroy-drops-vm-acl`).
- `[S]` `storage-fencer status`: `"fenced": {}`. Any fenced worker is a stop. Record `holds`: the same holds must be
  there after the rebuild. With automatic fencing on, add `hold_fence` before the rebuild PR merges and remove it
  last: `storage-vm-fencing.md` "Planned replace: hold the fencer".
- No packer `build.yml` run queued or in progress, and no packer push while the rebuild PR is open: every build
  replaces the template at its fixed VMID (ADR, "A deliberate rebuild is its own PR").
- The template. Without a build, the rebuild runs on the template that `packer-manifest.json` on terraform `main`
  names (its `storage` entry): `[P]` `qm config 902 | grep -E "^(name|template):"` shows that name and `template: 1`.
  The packer `build.yml` run that built this template has a green job `Packer build (storage)`: that job boots the
  template once and checks it, and a red one leaves the old name in the manifest. On a night that starts with a fresh
  build, the rebuild PR is planned and labelled only after the build's manifest PR merged, so its plan and its clone
  check name the new template.
- Nothing else merges in terraform between the rebuild PR and the end of the watch after the uncordon.
- Not during a cutover: the freeze rule holds from a cutover's inventory PR to its reconciliation PR.
- No volume is staged when the rebuild PR merges ("Writer drain").

## Why drain first

- The storage root gets no graceful shutdown: `stop_on_destroy = true` (terraform `storage/main.tf`) makes bpg
  hard-stop the storage VM and then delete it.
- A rebuild cut I/O for about 2 min 23 s in the lab (F9). The initiator's `replacement_timeout` is 120 s.
- After 120 s every mounted filesystem gets I/O errors and goes read-only. Each pod then needs a restage, which waits
  about 44 s for MMP and leaves the ext4 error flag set.
- Raising `replacement_timeout` would not cover a full rebuild.
- So no volume may be staged: cordon every node and drain both workers first. A cleanly unstaged volume remounts
  with no MMP wait and no error flag.
- If a volume was left staged, follow `storage-vm-readonly-fs.md` "Restage" afterwards, and the flagged filesystem
  waits for "Offline e2fsck of an error-flagged filesystem".

## Writer drain

The whole house stops: the drain evicts every pod on the workers, the NFS-only apps too. `(not rehearsed)` by hand;
the same cordon and drain ran from terraform `scripts/maintenance_apply.py` in every k3s rebuild.

`[D]` `drain` does steps 2 to 4 and prints `DRAINED`. It refuses, before any change, on a held lock, a node that is not
Ready or a fenced worker. It can take 15 minutes: run it in the background, not under a shorter timeout. If it was cut
off, run it again. `STOP` is the 10-minute stop of step 4. The commands below are for when the script itself is broken.

1. Record the baseline for the watch after the uncordon: `[K]` `get nodes` (three `Ready`, none cordoned); the
   count of VolumeAttachments (the read of step 4); `[S]` `targetcli sessions`; `[K]` the Argo apps by sync and
   health (every app `Synced Healthy`).
2. **Ben OK.** `[K]` `cordon <node>` for all three nodes, the master too.
3. `[K]` for each worker:
   `drain <worker> --ignore-daemonsets --delete-emptydir-data --disable-eviction --timeout=120s` (the D41 flags). Give
   the `qm guest exec` more than 120 s. A drain that times out is not the gate; step 4 is.
4. **The gate.** Both must hold:
   - `[K]` `get volumeattachments -o jsonpath='{range .items[*]}{.spec.attacher} {.spec.nodeName}
     {.spec.source.persistentVolumeName}{"\n"}{end}'` (one row) shows no `org.democratic-csi.node-manual` line;
   - `[S]` `targetcli sessions` prints `(no open sessions)`.

   Also read `[N]` `iscsiadm -m session` on every worker: exit 21 with `No active sessions` is the clean answer.
   After 10 minutes without both: stop. Nothing has changed on the storage VM. Uncordon only if Ben says so.
5. The nodes stay cordoned until "After the rebuild" step 5.

Without a cordon (a restore: one app, or every writer scaled to 0): hold each app so Argo does not undo the scale,
with a deny syncWindow on the `default` AppProject as in `storage-vm-cutover.md` "Hold", then scale it to 0. **Ben
OK** for each. Wait until the step 4 read shows no line for its PV and the app is `Synced Healthy` with no pod; for
every writer, until the step 4 gate holds.

## Rebuild PR

One terraform PR on the storage root alone (for both roots: "Together with the k3s VMs"). It changes `generation`, and the PR's plan job
lifts `prevent_destroy` for that one plan. `prevent_destroy = true` stays on `main` and is never edited by hand (terraform `docs/storage-safe-maintenance.md`, "Storage VM rebuild: the lift
at plan time"). At apply time the delete guard refuses to delete the storage VM unless its data disks stay, every node is
cordoned and `Ready`, and no node-manual VolumeAttachment exists (same file, "Storage VM delete guard"). It does not
count iSCSI sessions; the "Writer drain" gate does.

1. **The rebuild PR** (terraform, `feat/storage-vm-rebuild`), open and green before the drain: in
   `storage/terraform.tfvars`, bump `generation` by one. No other line changes.

   The title, body and commit messages name no skip pattern. The body leaves the template's boxes unticked: a ticked
   destroy box selects destroy mode.
2. **The provider gate**, before any plan is read. `[W]`
   `git -C terraform fetch -q origin && git -C terraform show origin/main:providers.tf
   origin/main:storage/providers.tf | grep -c 'version = "0.127.0"'` (one row) prints `2`. The same with
   `origin/<branch>` in place of `origin/main` prints `2` for the PR head. Anything else is a stop: the rebuild was
   read on bpg 0.127.0, the first version whose `path_in_datastore` handling differs (bpg#3441, marked breaking),
   and that is how the retained data disks attach. Moving to a newer provider is its own decision, with its own
   read of the diff, and never part of a rebuild.
3. **Update the branch and read the plan.** Right before the drain, update the branch onto `main` (strict
   protection needs it). That is a new head, and `main` may have moved to another provider: run the gate of step 2
   again, on both. Then wait for the plan comment that names the new head. Expected:
   - every check green, `Offline cluster rebuild policy` too; `Apply gate` waits for the label;
   - k3s plan `No changes.`; storage plan `Plan: 1 to add, 1 to change, 1 to destroy.`,
     with the lines `LIFTED: generation <old> -> <new>` before it and `NOTICE: this plan deletes the storage VM`
     after it. `REFUSED:` there is a stop. It has two meanings, and its text says which: a data disk would change, or
     the plan would destroy the VM in a PR that does not change `generation`;
   - the disk blocks before and after are identical: `virtio1` and `virtio2` keep their volids,
     `delete_unreferenced_disks_on_destroy = false`, `purge_on_destroy = false`.

   A push after the plan was read is again a new head: a new plan, a new read, a new label. No job of a plan run is
   re-run once its plan was read.
4. With `hold_fence` already set, if it is used: `[D]` `read --disks > before-disks.txt`. Drain ("Writer
   drain"). Then the **baseline** (read-only):
   - `[D]` `read > before.txt`, exit 0: the volume groups (their tags hold the holds, the ledgers and the tombstones),
     the volumes, the data disks, the filesystem UUIDs, the targets with LUN 0 and the allowed workers. Its first
     line is not `INCOMPLETE`, and no tag starts with `fenced:`;
   - `[P]` `qm config <D1:storage_vmid> | grep -E "^(virtio0|net[01]|onboot|startup):"`, saved as `before-vm.txt`: never
     in `before.txt`, because these change with the rebuild.
5. Check again: lock `FREE`, packer idle, the template name matches the manifest, that hour's `:05` run has ended and
   it is not yet `:40` UTC. Past `:40` UTC with no `before.txt`: Ben picks the next hour's slot (stay drained) or the
   uncordon.
6. **Merge. Ben OK** (it destroys and recreates the storage VM). Inside the OK, and last: the label `apply-approved`
   on the head whose plan was read, then `Apply gate` green. A plain squash, no `--admin`:
   `[W]` `gh pr merge <n> -R Starktastic-Homelab/terraform --squash --match-head-commit <sha>`.
   Expected: `apply.yml` green. The storage step prints `clone source <template vmid> is a template named <name>`,
   then `1 added, 1 changed, 1 destroyed`. 2026-11-25: destroy 3 s, create 22 s (the lab took 55 s). The job
   `Trigger Ansible after successful lock release` is skipped. A red run with `Refusing apply: storage guard: <reason>`
   changed nothing: "Undo". Lock `FREE` after. `StorageVMDown` cannot fire here:
   Prometheus is drained. **Limit 1 starts when the apply ends.**

## After the rebuild

Two limits (D10). Both are stops, never fallbacks:

- **Limit 1:** 30 min after the storage apply ended without a passed export gate (step 4). The nodes stay cordoned
  and the whole house is down. Stop. Ben picks the way forward and gives a new OK.
- **Limit 2:** 15 min after the first uncordon a pod with a retained claim is still pending, or a count is short.
  Stop. No re-cordon. Narrow it per pod: `storage-vm-cutover.md` "NodeStage login retry" and
  `storage-vm-readonly-fs.md` "Restage".

**Never, from the drain until the export gate has passed:** re-run an ansible `deploy.yml` run as a whole, or send
`infrastructure-changed`. Both replay that run's drained-node list and uncordon those nodes (ansible `k3s.yml`).

There is no way back to the old root once the apply has destroyed it. Every step from here is forward.

1. **Read before any export** (read-only). First `[W]` `gh run list -R Starktastic-Homelab/ansible --workflow
   storage.yml --limit 5 --json databaseId,event,status,createdAt` (one row): the `storage.yml` runs created since
   the apply ended.
   - None: `[P]` `qm agent <D1:storage_vmid> ping` answers; `[D]` `read --disks > after-disks.txt` ends with exit 0 and
     `diff before-disks.txt after-disks.txt` prints nothing: LV and VG UUIDs, tags, holds and both data disks are as
     before. A difference is a hard stop: nothing has written yet. Bring it to Ben. The hourly
     `storage.yml` runs are not held meanwhile; no node is uncordoned. No agent after 10 min is a stop too: read the
     console; the way forward is a new image and a PR that changes `generation` again, or
     `storage-vm-restore.md`.
   - A run did start: this read is void, and the export gate (step 4) reads that run. The role's own dry run refuses
     a missing VG or a missing ledgered LV before it takes the lock.
2. **Startup and onboot.** The recreate drops `startup` (lab: `onboot 1`, `cpuunits` null after the recreate).
   **Ben OK.** `[W]` `gh workflow run proxmox-guest-startup.yml -R Starktastic-Homelab/ansible --ref main`.
   The gate is the config, not the run's colour:
   `[P]` `qm config <D1:storage_vmid> | grep -E "^(startup|onboot|ciupgrade):"` reads `onboot: 1`,
   `startup: order=2,up=30` and `ciupgrade: 0` (from the template: the first boot upgrades no package).
   The `startup` line is missing after a red run: `[P]` `qm set <D1:storage_vmid> --startup order=2,up=30` (the role's own
   argv), **Ben OK**.
3. **Reconfigure.** **Ben OK.** `[W]` `gh workflow run storage.yml -R Starktastic-Homelab/ansible --ref main`.
   If a scheduled run got there first, use that run (2026-11-25: GitHub's late cron did, at 12:30 UTC). A hand
   dispatch is not window-checked. A dispatch that meets a held lock ends green and skipped: that is not a pass.
   Gate on the run that holds the lock, or dispatch again when it is `FREE`.
   The role installs on the fresh root: the packages (restic too, when the image does not carry it), the backup
   units, the backup secrets from pve and the fencer token. It re-exports every target from the ledger. No create
   runs: each LV exists and its ledger says `created`. The worker check passes, because the fresh root has no
   installed `config.json`. The fresh root has no boot-check textfile either, so the run runs the boot check once
   after the re-export (`Run the boot check once on a root that never ran it`); a non-zero exit fails the run in
   its last play and keeps the lock (D31): then `storage-vm-restore.md` "Boot check failed".
   `Reconcile volumes and targets` reports `changed` on every run and does not print its actions, so the compare
   in step 4 is the proof that nothing was created. On a fresh root the host-gauges sub-step fails with
   `ModuleNotFoundError: homelab_storage`; that is harmless.
   - Red before the lock (a dry-run refusal, the LVM assert): the lock is `FREE` and nothing is exported. Stop and
     read the refusal.
   - Red under the lock: the run keeps the lock (D31). Stop. Fix the cause, release as in ansible
     `docs/maintenance-lock-release.md`, then dispatch again.
4. **The export gate. All four, or no uncordon:**
   1. `[W]` the run that reconciled, `gh run view <id> -R Starktastic-Homelab/ansible --json conclusion,jobs`: the
      steps `Try the maintenance lock once`, `Reconcile under the lock` and `Release the lock after success` are
      `success`, not `skipped`, and the log has `failed=0`.
   2. `[D]` `gate` prints `PASS`: every volume of the inventory has its target, the last good reconcile is newer than
      the boot, the target, firewall and fencer services have been active for a minute, and no
      worker is fenced. `FAIL` lines name what
      is wrong.
   3. The same `PASS` covers the boot check: ok, and newer than the boot.
   4. The compare (read-only): `[D]` `read > after.txt` ends with exit 0 and `diff before.txt after.txt` prints nothing.
      A person reads this; the script does not. Equal filesystem UUIDs mean that no `mkfs` ran. If only allowed
      workers are missing, a worker fell out of the inventory: stop, fix the inventory cause, dispatch again.

   Any difference in a UUID, a tag, an IQN or a filesystem UUID is a hard stop: the targets are exported and no
   writer runs. Bring it to Ben; the way forward is `storage-vm-restore.md`.
   The gauges are read on the storage VM, not in Prometheus: its pod is pending while the workers are drained.
   Also read, not gating: the tasks `Find restic` and `Install restic` in the run's log. `ok` means the image
   carried restic; `changed` means the role installed it.
5. **Uncordon. Ben OK.** Only after the gate. `[D]` `uncordon` runs `gate` once more, then uncordons the workers and the
   master last. By hand, if the script itself is broken: `[K]` `uncordon <worker>` for each worker, then the master.
   Limit 2 starts at the first uncordon. Read each minute: the pods that are pending, the VolumeAttachment count,
   `[S]` `targetcli sessions`, the Argo apps. Pass: no pod with a retained claim is pending and the counts equal the
   "Writer drain" step 1 baseline. A cleanly unstaged volume mounts with no MMP wait and no error flag.
6. **The end.** The rebuild is done when the watch of step 5 has passed and `[W]`
   `git -C terraform fetch -q origin && git -C terraform show origin/main:storage/main.tf | grep prevent_destroy` prints
   `prevent_destroy = true` (a read; no second PR).
7. No `known_hosts` refresh: ansible runs with `StrictHostKeyChecking=no` (ansible `group_vars/all/vars.yml`).

## Together with the k3s VMs

All four VMs in one outage. The first real run, on 2026-12-31 (terraform#300), took 29 minutes from the cordon to every app
`Synced Healthy`, with no step by hand: volumes detached after 1 min, all VMs replaced after 5, deploy green after 14. It
bumped `rebuild_nonce` on the images that already ran, so step 2 on a `packer-build-<run>` PR is `(not rehearsed)`, and
neither is any stop below but the failed download. No drain by hand, no `hold_fence`, no uncordon: terraform `docs/storage-safe-maintenance.md` "Joint rebuild" and the ansible deploy do it. The two separate
rebuilds stay, and are the way back.

1. **Before**, on top of "Before you start". Of that list these do not apply: the `hold_fence` line, the `:05` to `:40`
   window, the planning after the manifest PR merged, and "No volume is staged". **Do not drain by hand**: the run
   uncordons only the nodes that it cordoned itself, so after a stop the house would stay down.
   - the last `storage.yml` run is green, and no open or just merged change of `retained-volumes.json`: a volume that the
     disks do not have yet stops the deploy with `new-root-create`;
   - `[D]` `read > before.txt` and `read --disks > before-disks.txt`, both exit 0, and `before-vm.txt` as in "Rebuild PR"
     step 4. A record: nothing waits for the compare, but the ways out below need these files.
2. **The PR.** On the open `packer-build-<run>` PR of the build, add one commit: `generation` + 1 in
   `storage/terraform.tfvars`, and no other line. The plan comment must show both roots: every k3s VM replaced, and
   `LIFTED:` and `NOTICE: this plan deletes the storage VM` for the storage VM, with the disk blocks as in "Rebuild PR"
   step 3. The provider gate of its step 2 holds too. No `REFUSED:`, every check green.
3. **Merge. Ben OK**: label `apply-approved` last, then the squash of "Rebuild PR" step 6. This starts the outage, and
   everything after it runs by itself.
4. **Watch.** terraform `apply.yml`, step `Rebuild the storage VM and the cluster`: drain, `Waiting for the drain`,
   storage, k3s. Then ansible `deploy.yml`: `Prepare a new storage VM before any app starts` must run, not be skipped,
   and only then `Bootstrap the cluster`. If it was skipped, the storage VM did not answer (a warning in the step before
   it): the apps wait and the data is safe; dispatch `storage.yml`, **Ben OK**.
5. **After.** The deploy is green and every app is `Synced Healthy`. `[W]` refresh the kubeconfig ("Before you start"). `[D]`
   `gate` prints `PASS`. `[D]` `read > after.txt`, and compare it with `before.txt` for the record: a difference in a UUID, a
   tag or a filesystem UUID goes to Ben. `[P]` the `startup` line as in "After the rebuild" step 2.

Where it can stop. "Held" is the maintenance lock: nothing else runs, and a release needs **Ben OK** (ansible
`docs/maintenance-lock-release.md` 3.11 and 3.6).

| Stop | State | Way out |
| --- | --- | --- |
| Refused before the drain | House up, lock free | Fix; a new PR if a plan was wrong or stale. A failed download (2026-12-30: HTTP 502 from `releases.hashicorp.com`): re-run the failed job, it uses the same saved plan |
| A volume still attached after 10 min | Nothing replaced, nodes uncordoned, lock free | Find the volume, then re-run the failed job |
| The storage apply failed, VM 101 still in the state | House down, old cluster cordoned, lock held in `applying` | Release, then a new PR with `generation` + 1 again: it is a joint rebuild once more |
| The storage apply failed, VM 101 gone from Proxmox and the state | The same | Release, then a PR that puts the old `k3s` entry back in `packer-manifest.json`: it creates the storage VM alone (terraform `docs/storage-safe-maintenance.md`, "Merged, but not rebuilt"). Then "After the rebuild" |
| Storage VM new, no k3s VM replaced | The same, lock held in `applying-k3s` | Release, then "After the rebuild" from step 1: the house comes back on the old cluster |
| Storage VM new, k3s half replaced | No cluster, lock held in `applying-k3s` | A new PR for the k3s root alone; its deploy prepares the storage VM |
| The storage run in the deploy failed | New cluster without apps, no volume exported, lock held | Read the refusal, fix, release, re-run that deploy |

- While the storage VM is new and the k3s VMs are not, **merge nothing in terraform**: `main` already names the new image,
  so every next plan replaces the k3s VMs. The two PRs of the rows above are the exception.
- A warning about the startup order in the deploy: step 5 checks that line.
- Never re-run an older `deploy.yml` run: it carries an old list of nodes to uncordon.
- `new-root-create`: a volume of the inventory is not on the disks. Was it added after the last green storage run? Then it
  is really new: `storage-vm-bootstrap.md` "A refused create on a new root". Otherwise the disk is wrong or old: stop and
  bring it to Ben (`storage-vm-restore.md`).

## VM down

`StorageVMDown` fires when `up{job="storage-vm"}` has been 0 for its `for:` time.

- pve retries the start itself. After a boot, `homelab-guest-autostart.service` waits up to 30 min for storage
  `k3s-block` and then starts each onboot guest that is still stopped. Its journal says
  `autostart: nothing to start`, `autostart: waiting for storage k3s-block, guests <ids>`,
  `autostart: started <vmid>` or `autostart: gave up after 1800 s, storage k3s-block not active, guests <ids>`.
  After that the hourly health check reports a guest that is still stopped. This reverses the no-retry half of D9
  (Ben, 2026-12-11). Act by hand only after the unit has ended.
- `StorageVMDown` cannot fire while Prometheus is down. Prometheus and Alertmanager live on `regen`, so a storage
  VM that is down takes them with it (D7). Then the healthchecks.io Watchdog dead-man check pages, after about
  10 minutes (ADR, Consequences, "Silent storage-VM failure").
- Every retained app waits meanwhile: its pods stay in ContainerCreating and the workers keep retrying the login.

1. `[P]` `qm status <D1:storage_vmid> --verbose` `(not rehearsed)`. Note `status` and `qmpstatus`.
2. `[P]` `journalctl -b -u homelab-guest-autostart --no-pager | tail -20`. A `waiting` line with no later line: the
   unit is still at work. Let it run.
3. `[P]` `pvesm status --storage k3s-block` `(not rehearsed)`. Expected: `active`.
   - Not active: the NFS from TrueNAS is late or down. pve refuses to start the VM (`storage 'k3s-block' is not
     online`; lab B10 Step 4). Fix TrueNAS first.
4. Stopped, `k3s-block` active, and the unit has ended (`gave up`, or it never ran): `[P]`
   `qm start <D1:storage_vmid>`. **Ben OK.** `(not rehearsed)`
   Expected: in the lab, starting the NFS VM and then the storage VM brought every target back within 45 s.
5. Running but not answering: read `[S]` `journalctl -b -u rtslib-fb-targetctl --no-pager | tail -40`
   `(not rehearsed)`. If the boot check failed, follow `storage-vm-restore.md` "Boot check failed". A stalled data
   disk holds the whole boot in the initramfs for as long as the stall lasts (F24, accepted). Do not reset it with
   `module.async_probe=1`.
6. After the targets are back: pods restage on their own. A pod that went read-only follows
   `storage-vm-readonly-fs.md` "Restage".

## Undo

- Before the rebuild PR merges: close it. If the nodes are drained, uncordon them (**Ben OK**).
- After the apply: there is no undo and no way back to the old root. The VM is new, and a build may have replaced
  the old template; the data disks are the same. Go forward through "After the rebuild".
- The clone check refuses (a missing clone source, or a build changed the template's name): it fails before the
  destroy, `check_clone_source` exits 1, no plan file is applied and the lock is released. Stop and read the lock.
  The nodes stay cordoned. Uncordon only with **Ben OK**, and only if a fresh read of the `before.txt` rows equals
  `before.txt` and the VM is still the old root (its `virtio0` as in `before-vm.txt`); else no uncordon.
  `main` is now ahead of the real state. The fix is a new terraform PR that changes `generation` again; a PR that
  changes only other files is `REFUSED`. If a build changed the template's name, that is not enough: the plan still
  takes the old name from `main`'s manifest. Bring that case to Ben (terraform `docs/storage-safe-maintenance.md`,
  "Merged, but not rebuilt").
- The delete guard refuses (`Refusing apply: storage guard: <reason>`): nothing has changed, the storage VM is untouched
  and the lock is released. Read the lock, then act on the reason:
  - a node is not cordoned, or a volume is attached: finish "Writer drain" up to its gate and take a fresh `before.txt`;
  - a data disk changes: the plan is wrong. The fix is a new terraform PR that corrects it and changes `generation`
    again, no re-run;
  - the cluster does not answer, a node is not `Ready`, or volumes hang on the workers behind a dead storage VM: shut the
    three k3s VMs down on pve, `[P]` `qm shutdown <vmid>`, and `qm stop <vmid>` for one that hangs. **Ben OK.**
    `(not rehearsed)` The PR must be planned and green before that, and nothing is pushed after it: with the VMs off the
    k3s root plans to start them, and the PR is refused for that mix of both roots. After the apply start the master alone
    (`storage.yml` skips until k3s answers there) and the workers only after the export gate: they may come back
    uncordoned. If k3s does not come up on the master, stop and bring it to Ben.
  - `Proxmox lists no k3s VM`: they were destroyed, or the token cannot read them. Stop and bring it to Ben.

  After the first and the third: **Ben OK**, `[W]` `gh run rerun <run id> --failed -R Starktastic-Homelab/terraform`. It
  uses the same saved plan. `(not rehearsed)`
- The apply fails after it took the lock (any other error): the lock stays held in `applying` on purpose. Read the apply log first.
  Release the lock only with **Ben OK**. `repository_dispatch` skips the storage root, so the fix is a new terraform
  PR that changes `generation` again: that lifts `prevent_destroy` for a tainted or half-created VM too. It helps only
  if the VM is in Terraform's state. If VM 101 exists on Proxmox but not in the state, stop and bring it to Ben.
- A new PR has settled the rebuild: never re-run the old failed job. Delete its `pr-<n>/` prefix in S3 (**Ben OK**).
- The delete failed and left the old VM stopped: `[P]` `qm start <D1:storage_vmid>`. **Ben OK.** Then follow "VM down".
  The nodes stay cordoned: the uncordon rule of the clone-check row holds here too.
- The host reset during the rebuild: the storage VM has `onboot 1` and, before "After the rebuild" step 2, no
  `startup` line; the nodes come back cordoned; a dead job may leave the lock. Read the lock and
  `qm status <D1:storage_vmid>`, then go on from the first step whose expected output is not met
  (`host-unclean-reset.md`).

## Evidence

- Write to `~/.cache/claude-homelab-live/storage-migration/evidence/<task>/`: `before.txt`, `after.txt`, plan
  excerpts, run URLs and `facts.md`.
- Gate F1, 2026-11-25: `evidence/3.7/` (terraform#252 rebuild, #253 restore; apps#1723 and #1724 drain and start).
- Sources: ADR 0017, Storage VM, Disposable, Consequences; migration plan Task 3.7, D7, D9, D10, D41.
- Lab: report `:573-640` (B7 Check 3, F9, F10); `storage-lab/b7/notes.md:13-33`.
- Lab: baselines `storage-lab/b7/base-971.txt`, `b7/after2-971.txt`, `b7/after3-971.txt`.
- Lab: `storage-lab/b7/qm971-before.txt`, `b7/qm971-after.txt`.
- Lab: `storage-lab/b7c3-storage.txt`, `storage-lab/tf-storage/`.
