# After an unclean host reset

What to read, and in which order, after pve went down without a clean shutdown: a power cut the UPS did not bridge,
a panic reboot, a hard reset. Every guest died with it, the storage VM and TrueNAS too, with every retained volume
attached. Each step points at the runbook that owns the fix; nothing here is new procedure. The order as a whole is
`(not rehearsed)`: a reset of pve itself, where QEMU, the NFS client, ZFS, the storage VM, etcd and TrueNAS all die
together, has never been run on purpose. For a planned, clean reboot use `pve-planned-reboot.md`.

Where commands run:
- `[P]`: root on pve, `ssh pve` from the workstation `homelab-ws`.
- `[S]`: root on the storage VM, `qm guest exec <D1:storage_vmid>` on pve. `[R]`: root on VM300 (the runner),
  `qm guest exec 300`. `[K]`: `k3s kubectl` on the master, `qm guest exec <master vmid>`. `[W]`: the workstation.

## Before you start

- Read first and change nothing. Start nothing by hand until step 2 says so.
- **Ben OK** for every `qm start`, `qm reboot`, pod delete, lock release and restore.
- Nothing merges in any repo until step 9 is clean.

## The order

1. **What happened.** `[P]` `uptime -s`: pve's boot time, the reference for every later step. Then read pstore
   first: ansible `docs/backup-and-restore.md`, "After a kernel crash" (`ls -l /var/lib/systemd/pstore/`, a record's
   `dmesg.txt`, `journalctl -k -b -1 | tail -100`). A record there holds the host backup until it is cleared; copy it
   off before removing it.
2. **Guests.** `[P]` `qm list`; `journalctl -b -u pve-guests --no-pager | tail -40`;
   `journalctl -b -u homelab-guest-autostart --no-pager`. pve itself starts a guest that was refused for a late NFS
   (`homelab-guest-autostart.service`, 30 min limit). A guest still stopped after that unit has ended:
   `storage-vm-rebuild.md` "VM down" (storage `k3s-block` active first, then `qm start`). A storage VM that runs but
   does not answer may be held in its initramfs by a stalled data disk (F24): the same section.
3. **The lock.** `[R]` read the holder without the nonce: the row of `storage-vm-cutover.md` "Stale lock" step 1,
   with `created_at owner` as its last two words. A record older than pve's boot time belongs to a job the reset
   killed: ansible `docs/maintenance-lock-release.md`, section 2.3 (no process of the owner is left; it reads both
   boot times), then section 3.8 "Killed by a host reboot". A `claude-code/` owner is released by whoever took it
   ("Stale lock" step 2).
4. **Storage VM.** `[S]` `cat /var/lib/prometheus/node-exporter/storage-boot-check.prom`. Expected:
   `storage_boot_check_ok 1`, with a timestamp later than the VM's `uptime -s`. Failed or missing:
   `storage-vm-restore.md` "Boot check failed".
5. **Fencer.** `[S]` `storage-fencer status`. Expected: `"fenced": {}` (F18: by design a cold boot by itself
   fences nothing). A worker that is fenced after the boot: `storage-vm-fencing.md` "Unfence after a host cold
   boot". Never `qm resume` a worker, and never unfence one by hand while it runs.
6. **Filesystems.** A reset leaves no clean unmount. For each retained LV, `[S]` the `dumpe2fs -h` read of
   `storage-vm-readonly-fs.md` "Offline e2fsck of an error-flagged filesystem" step 1. A volume that is read-only in
   its pod: `storage-vm-readonly-fs.md` "Restage" (a pod delete on the same node does not restage). A flagged
   filesystem waits for the offline `e2fsck` of that runbook.
7. **A login loop on a late target.** A worker that came up before the storage VM retries each login for up to about
   30 min: `storage-vm-cutover.md` "NodeStage login retry". Wait it out before deleting a pod.
8. **Apps.** `[K]` the Argo apps by sync and health, and each database's log for its crash-recovery lines. A database
   that does not start is a stop for Ben. If a restore is needed, the order is: the dumps first (ansible
   `docs/backup-and-restore.md`, "Restore paths"), then `storage-vm-restore.md` "Local restic repo" (every step there
   is still `(not rehearsed)` on the production storage VM).
9. **Alerts.** `pve-planned-reboot.md` "After boot" step 7 names the alerts that must not fire and what a cold start
   is expected to show.
10. **Record.** Write `facts.md` under `~/.cache/claude-homelab-live/storage-migration/evidence/<date>-unclean-reset/`:
    the cause, pve's boot time, each step's read, what was lost (writes that were not fsynced, a flagged filesystem, a
    restored database), and whether the UPS played a part.

## Undo

There is none. Every step above is a read, or sends you to a runbook that has its own undo.
