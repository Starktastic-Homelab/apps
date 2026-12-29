# Storage-side fencing

How to read `storage-fencer`, and how to fence and unfence a worker by hand (ADR 0017, Hang policy and old-writer
exclusion). Automatic fencing is on since 2026-12-28: `retained` carries no `hold_fence` tag, and the fencer by
itself fences a worker that has been NotReady for 5 minutes. The manual fence is for the cases where the fencer is
held, refuses or is down. A planned replace of a k3s VM or of the storage VM holds the fencer while it runs
("Planned replace: hold the fencer"). The rule never changes: **never move a volume without proof that the old
writer is cut off.**

Where commands run:
- `[S]`: root on the storage VM, `qm guest exec <D1:storage_vmid>` from pve through the helper. ASCII only, no `$`,
  no single quotes in the row.
- `[P]`: root on pve. `[K]`: `k3s kubectl` on the master. `[W]`: the workstation (`gh`).

Names: `<node>` is the worker's node name, `<vmid>` its VMID, `<bridge address>` its address on the storage bridge.
The taint is exactly `node.kubernetes.io/out-of-service=nodeshutdown:NoExecute` (ansible
`roles/storage_vm/files/homelab_storage/kube.py:11`).

## Before you start

- **Ben OK** for every fence, unfence, taint, `qm stop` and `qm start`.
- One worker fenced at a time.
- No lock is needed: the fencer works under the storage VM's own LIO lock. Do not run a fence while a cutover holds the
  maintenance lock unless the cutover is what needs it; tell the cutover's owner.
- The fencer token is fresh (D28): the job `fencer-token` of the last ansible `deploy.yml` run is green (it copies
  the token and the CA; every `storage.yml` run copies them too), and `StorageFencerBlind` is quiet. A manual fence
  needs no API; a manual unfence does.
- Outside every backup window (ansible `docs/backup-and-restore.md`, "Schedules") for a planned fence, unfence or `qm
  stop`. A fence for a hung worker does not wait for one; note the window in the evidence.
- Retained writers are not touched here, so no deny syncWindow. The taint evicts the worker's pods.

## Reading the fencer

1. `[S]` `storage-fencer status`. Prints the fence tags, the holds and the bootID history as JSON. Exit 1 when a fence
   tag is malformed or conflicting. Normal: `"fenced": {}` and `"holds": []`. During a planned replace:
   `"holds": ["hold_fence"]` ("Planned replace: hold the fencer").
2. `[S]` `storage-fencer prove <node>`. A read-only proof as JSON: `acl_present` per target, `addr_in_set`,
   `established`. Exit 0 only when every leg passes (no ACL, address in the set, no socket).
3. `[S]` `journalctl -u storage-fencer -o short-iso --since "<UTC time>" --no-pager | tail -200`. Use an absolute
   `--since`: a relative one moves between reads. Lines that start with the dollar sign are the command trace. The loop
   runs every 15 s and logs one reason line per worker that is not Ready:
   - `<node>: not-ready-too-short` or `<node>: watch-too-short`: NotReady for less than 300 s, counted from the later
     of the NotReady time and the fencer's watch start (F18);
   - `<node>: foreign-va`: the worker still holds a VolumeAttachment of another driver (none since
     Retirement removed Proxmox CSI). The fencer never taints it;
   - `<node>: hold_fence` (or `hold_create`): the hold blocks the new fence. Task 3.10 (2026-11-26): the worker was
     NotReady 52 s after `qm stop`, `not-ready-too-short` until NotReady plus 300 s, then `hold_fence` from about
     6 min after the stop;
   - `<node>: cordoned`: the fencer never starts a fence of a cordoned worker, because a planned replace cordons every
     node first. If it really hangs: "Manual fence";
   - `<node>: no-peer`: the other worker is not Ready, has the out-of-service taint, or is cordoned;
   - `<node>: one-at-a-time`, `<node>: no-ready-condition`.

   Fence lines: `fence <node>: NotReady past 300 s`, `fence <node>: tagged, bootID not settled yet`,
   `fence <node>: deleted ACL <target>: <info>`, `fence <node>: proven`, `tainted <node>`,
   `fence <node>: settled on bootID <id>`, then each loop `<node>: seen-bootid` or `<node>: not-ready`.
   Unfence lines: `untainted <node>`, then `unfenced <node>`.
4. Alerts:
   - **`StorageWorkerFenced`**: a fenced worker needs a reboot. It fires while `storage_fence_active` is 1, so for a
     manual fence too, until the loop after the unfence. A worker that is Ready on its fenced bootID, or on one
     already seen, may be a resumed or rolled-back hung boot: reboot it (`qm reboot <vmid>`, **Ben OK**). Never
     unfence it by hand while it runs (F8).
   - **`StorageFenceFailed`**: a proof failed (no taint), or the loop could not get the LIO lock. It retries every
     loop. Read the `error: fence <node>: proof failed, no taint: {...}` line.
   - **`StorageFenceDraining`**: a fence's ACL deletes started over 2 minutes ago. LIO is waiting for the worker's
     queued commands, which a stalled disk holds (F23). That wait is the safety barrier: do not restart the fencer.
     If the fencer is not running, the gauge is stale, not a live drain.
   - **`StorageFencerBlind`**: no API success for 10 minutes, or a stale textfile. If `StorageFenceDraining` also
     fires, it is the same wait. A 401 after a k3s rebuild or a token rotation: read the job `fencer-token` of that
     deploy run first; it copies the new token and CA. If it failed or only warned, dispatch `storage.yml` (**Ben
     OK**), which copies them too. Neither restarts the fencer: it reads the files on its next loop.
   - **`StorageFencerRefusing`**: a worker has been NotReady for over 5 minutes and the fencer does not fence it. The
     `reason` label is the reason word of the journal line in step 3; the two waiting reasons never fire it. Under
     `hold_fence` or `hold_create` nothing fences the worker until someone acts: "Manual fence".
   - **`StorageHoldFence`** (warning): `hold_fence` has been set for over 2 hours, so no worker is fenced
     automatically. A planned replace removes its hold at its end; a hold older than that was forgotten: "Planned
     replace: hold the fencer", steps 4 and 5.
   - **`NodeCordoned`** (warning): a node has been cordoned for over 2 hours. While a worker is cordoned, no hung worker
     is fenced automatically. Uncordon it once its maintenance has ended (**Ben OK**).
   - **`NodeOutOfServiceTaintStuck`**: an out-of-service taint present for over 15 minutes. Check `status`: a taint
     with no `fenced:` tag is a leftover; one with a tag waits for the worker's reboot.

## Manual fence

For a worker that is lost or hung while `hold_fence` is set, or when the fencer refuses (for example with both
workers NotReady).

1. `[P]` `qm status <vmid> --verbose`. Note `status` and `qmpstatus`. A paused VM shows `running` with
   `qmpstatus: paused`.
2. `[S]` `storage-fencer fence <node>`. **Ben OK.**
   Expected (lab B6 Step 5 and Step 10; Task 3.10 took 3 s): exit 0 and a proof that passes,
   `{"acl_present": {...all false}, "addr_in_set": true, "established": []}`. Stderr shows
   `fence <node>: tagged, bootID not settled yet`, the `nft add element` and ACL deletes (`No active iSCSI Session`
   when the worker is off), then `fence <node>: proven`. The VG `retained` gets `fenced:<node>:unknown`. The CLI never
   taints. Then `[S]` `storage-fencer prove <node>` exits 0 with the same proof, and `status` lists the node.
   - It needs no API and takes no bootID. A running fencer settles the tag on its next loop
     (`fence <node>: settled on bootID ...`). While the fencer is down the tag stays `unknown`.
   - An unknown name fails with `error: <name> is not a configured worker`, exit 1.
   - On a stalled backend the command waits, unkillable, until the disk answers (F23). It never sets the drain gauge,
     so `StorageFenceDraining` does not fire; a running loop shows the wait as `StorageFenceFailed`.
3. Taint, only after step 2 printed a passing proof. A taint before that lets a new writer mount while the old
   worker's queued writes can still land.
   - `[K]` `get node <node> -o jsonpath='{.spec.taints}'`. A running fencer finishes a manual fence, taint included,
     even under the hold, unless a foreign VolumeAttachment blocks it (ansible `fencer.py:4-5`): on its next loop it
     logs `settled on bootID <id>`, `proven` and `tainted <node>` (Task 3.10: 7 s after the CLI returned). If the
     taint is already there, skip the next line. No `tainted <node>` within about 1 min: read the journal for the
     reason (`error: API:`, `held for over 120 s`, `error: loop:`) and bring it to Ben before any hand taint.
   - `[K]` `taint node <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute`. **Ben OK.**
     `(not rehearsed)`
4. Expected after the taint: the worker's pods are evicted and force-detached, and they start on the other worker.
   The first mount waits for MMP (about 42 s, up to about 720 s on slow storage): the new worker's kernel logs
   `ext4_multi_mount_protect: MMP interval 42 higher than expected, please wait`, then `recovery complete` after a
   crash. Each app starts with its data at the last write it fsynced (lab: every move `contiguous=True` at the old
   pod's last ack; Task 3.10 after a `qm stop` of the live writer: attach 5 s after the taint, MMP wait 44 s,
   `count=` equal to the last streamed ack).

## Planned replace: hold the fencer

With automatic fencing on, the person who merges a planned replace of a k3s VM or of the storage VM adds `hold_fence`
first and removes it last (Ben, 2026-12-10). During a replace a worker can be NotReady for longer than 5 minutes
while its peer is Ready, and that is what the fencer acts on. No code checks this rule: a packer manifest PR passes
terraform's `Apply gate` with no label. A planned reboot takes no hold (`pve-planned-reboot.md`), and neither does a joint
rebuild of the storage VM and the k3s VMs (Ben, 2026-12-29; `storage-vm-rebuild.md` "Together with the k3s VMs").

1. Before the replace PR is merged: `[S]` `storage-fencer status`. Expected: exit 0 and `"fenced": {}`. A `fenced:`
   tag is a stop: a leftover tag would cut a rebuilt worker of the same name off again, even under the hold.
2. If `"holds"` already has `hold_fence`: write that down and do not add it. Else, **Ben OK**: `[S]`
   `vgchange --devices /dev/disk/by-id/virtio-retained --addtag hold_fence retained`
   Then `[S]` `storage-fencer status`. Expected: `"holds": ["hold_fence"]`.
3. Merge and run the replace (the k3s VMs: the terraform PR and the deploy it dispatches; the storage VM:
   `storage-vm-rebuild.md`). Expected while it runs: `StorageFencerRefusing` if one worker stays NotReady for over
   about 7 minutes while the master is up.
4. The end of the replace. All of these hold: after a k3s replace the deploy run is green, its job `fencer-token`
   included; after a storage VM rebuild `storage-vm-rebuild.md` "After the rebuild" is done to its last step; every
   node is Ready and not cordoned; `StorageFencerBlind` is quiet; `[S]` `storage-fencer status` shows
   `"fenced": {}`; and `[S]`
   `grep -c "^storage_fencer_refusing" /var/lib/prometheus/node-exporter/storage-fencer.prom` prints `0`. A miss is a
   stop: the hold stays, because the first loop after its removal may fence.
5. Only if step 2 added the hold, **Ben OK**: `[S]`
   `vgchange --devices /dev/disk/by-id/virtio-retained --deltag hold_fence retained`
   Then `[S]` `storage-fencer status`. Expected: `"holds": []`, and within 15 s
   `grep "^storage_hold_fence" /var/lib/prometheus/node-exporter/storage-fencer.prom` prints `storage_hold_fence 0`.
   The fencer needs no restart and logs nothing for the change.

`StorageHoldFence` (warning, after 2 hours) means the hold was left set: check step 4, then run step 5.

## Manual unfence

Every manual unfence, of an `unknown` or a settled tag, needs the VM proven off (F8). While the fencer runs, a worker
that really rebooted needs no manual unfence: the loop does it when the worker is Ready on a new bootID.

1. D28: `unfence` removes the taint through the API first, so with a stale token it fails with nothing changed.
   After a k3s rebuild the deploy's job `fencer-token` copies the new token and CA: `[W]` read that job of the last
   ansible `deploy.yml` run. Green: the token is fresh. Not green: dispatch `storage.yml` first.
   **Ben OK.** `[W]` `gh workflow run storage.yml -R Starktastic-Homelab/ansible --ref main` `(not rehearsed)`.
   Expected: green, `Copy the storage-fencer token and CA` changed. The fencer is not restarted: it reads the files
   on its next loop.
2. `[P]` `qm status <vmid> --verbose`. Expected: `status: stopped`.
3. `[S]` `storage-fencer unfence <node> --confirm-stopped`. **Ben OK.**
   Expected (lab B6 Step 10b; Task 3.10 took 3 s): exit 0; the taint removed first, the worker's ACLs back on every
   target, the `fenced` set empty, and the tag gone last. Its log shows `untainted <node>` (when a taint was there)
   and `unfenced <node>`. `storage_fence_active` for the node can read 1 until the next loop rewrites the metrics
   file.
   - A bare `storage-fencer unfence <node>` exits 1 and changes nothing; it prints the `qm status` and
     `--confirm-stopped` hint.
   - `<node> is not fenced` with exit 0: nothing to do.
4. `[K]` `get node <node> -o jsonpath='{.spec.taints}'`: no out-of-service taint. Only if one is left, and `status`
   shows no tag for the node: `[K]` `taint node <node> node.kubernetes.io/out-of-service=nodeshutdown:NoExecute-`.
   **Ben OK.** `(not rehearsed)`
5. `[P]` `qm start <vmid>`. **Ben OK.**
   Expected: the worker Ready on a new bootID (Task 3.10: 11 s after `qm start` returned); `[S]`
   `storage-fencer status` shows `"fenced": {}` and the new bootID in the history. Pods do not move back on their
   own. Delete `UnexpectedAdmissionError` GPU pods by name (memory `gpu-admission-race`), **Ben OK**.

## Unfence after a host cold boot

F18: after a host cold boot the API still shows each worker's NotReady from before the shutdown. The fencer counts
NotReady from its own watch start, so a normal cold boot fences nothing. Under a hold it cannot fence at all.

If a worker is fenced after a boot anyway (a tag settled on its current bootID, or a fence that started on a boot that
was Ready only between two reads), it stays fenced while Ready: the fencer cannot tell it from a boot that mounted
before the cut.

1. `[S]` `storage-fencer status`. Note the tag and its bootID.
2. `[K]` the worker's pods are gone from it or Pending, and it has no retained VolumeAttachment, no pods using retained
   claims, and no iSCSI session.
3. Reboot it once more. **Ben OK.** `[P]` `qm reboot <vmid>`.
   Expected (lab B10): `untainted <node>`, the tag removed and `unfenced <node>` within about 16 s of the new boot
   turning Ready; the `fenced` set empty and the ACLs back.
4. With the fencer stopped, use "Manual unfence" instead.

## Before renumbering a worker bridge address

F7, accepted: changing a fenced worker's `bridge_address` makes `storage-fencer restore-set` drop the old address from
the `fenced` set. Established flows could then pass the nft rule again, and only the deleted ACLs still block them.

1. `[S]` `storage-fencer status`. Expected: the worker has no `fenced:` tag.
2. If it is fenced, unfence it first ("Manual unfence", or a reboot while the fencer runs).
3. Then change `bridge_address` (terraform `storage_nic` and the ansible worker list), one worker per PR, the worker
   drained first, as for adding a NIC. The worker keeps its name, so the run's worker check needs no `remove_workers`
   ("A worker missing from the inventory" below).

## A worker missing from the inventory

Every `storage.yml` run compares the installed `/etc/homelab-storage/config.json` with the rendered worker list before
it writes any config, nftables rule or ACL. A worker in the installed config but not in the list is refused:
`<worker> is in the installed config.json but not in the inventory (a Proxmox inventory drop-out?). Nothing was
changed.` Without this, its ACLs would go and its sessions with them. An unreadable installed config fails the same
way.

- **A drop-out** (the Proxmox API missed the guest; `inventory/proxmox.yml` lists it with only a warning). Refused in
  the dry run: no lock, nothing changed, and the next run retries. Refused under the lock (it dropped out after the
  dry run): the run keeps the lock (D31). Read the log, check that the guest is running and still carries its tags
  (`[P]` `qm config <vmid> | grep -E "^tags:"`), then release the lock as in ansible
  `docs/maintenance-lock-release.md`, **Ben OK**. The next run's dry run passing the worker check is the proof that
  the inventory sees it again; the inventory itself needs the Proxmox token, which only the workflow has (D51).
- **A deliberate removal** (a worker that leaves for good). **Ben OK** for each step `(not rehearsed)`:
  1. Drain it: no Pod of a retained app on it, `[N]` `iscsiadm -m session` on it lists no session to the storage VM,
     and `[S]` `storage-fencer status` shows no `fenced:` tag for it (unfence first, as above).
  2. Remove it from the inventory (its PR), then dispatch one run that names it, `[W]`
     `gh workflow run storage.yml -R Starktastic-Homelab/ansible --ref main -f remove_workers=<name>`. The input takes
     names separated by commas or spaces, for that run only.
  3. Expected: green; its ACLs are gone from every target and its address from the nft allow. A worker named there
     that still has a session is not cut off: the reconcile refuses that target (`not removing the ACL of <iqn>: it
     has an iSCSI session`), the run fails and keeps the lock (D31). Go back to step 1, then release the lock.

## Undo

- A manual fence: "Manual unfence" once the VM is proven stopped, or a reboot while the fencer runs.
- A taint applied too early (before a passing proof): remove it at once with the `taint ... NoExecute-` line, then
  bring it to Ben. Do not let a pod mount on the other worker meanwhile.
- An unfence cannot be undone except by a new fence.

## Evidence

- Write to `~/.cache/claude-homelab-live/storage-migration/evidence/<task>/`: every command's output, the `status`
  JSON before and after, and the fencer journal lines. Task 3.10: `facts.md`, `stop.txt`, `watch-*.txt`,
  `fence.txt`, `prove.txt`, `restage.txt`, `unfence.txt`, `unfence-check.txt`, `start.txt`, `post.txt`,
  `progress-*.txt`, `alerts-45m.txt`.
- Sources: ADR 0017, Hang policy (Manual fallback, Visibility, Fences survive restarts and reloads); migration plan
  Task 3.10, D28; ansible `roles/storage_vm/files/homelab_storage/fencer.py`, `fence_policy.py:105-126`.
- Lab: report `:399-572` (B6, F7 and F8 fixes); `storage-lab/b6/notes.md` Steps 5, 9, 10 and the F7/F8 re-run.
- Lab: `storage-lab/b6/runbook.md` (written from code before the run), `b6-s7-reconcile.txt`, `b6-s7a-undo.txt`.
- Lab: `storage-lab/f7f8-install.txt`, `f7f8-render.txt`, `f7f8-undo.txt`.
- Lab: `storage-lab/b10/notes.md:32-38` (F18, the unfence by reboot).
