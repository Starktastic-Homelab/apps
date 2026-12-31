# ADR 0026: A nightly descheduler rebalances the two workers

- **Status:** Proposed
- **Date:** 2026-12-20

## Context

The scheduler only places new pods; it never moves a running one. After a drain, the worker drained last comes
back nearly empty and stays that way until something restarts its pods. The in-place k3s v1.37.4 upgrade on
2026-12-20 drained worker-01, then worker-02, and left 72 pods on worker-01 and 4 on worker-02. A hand rebalance
(deleting pods one app at a time) brought it to 40 vs 39.

The cluster has one master and two workers, no PodDisruptionBudgets and no priority classes. Several workloads must
not be restarted casually: the shared Postgres and Redis, the monitoring stack (Prometheus, Loki, Tempo,
Alertmanager), house automation, Authentik, Argo CD, the GPU pair (Jellyfin and Immich, kept on different workers to
split the i915 load), Vaultwarden and the public wedding RSVP site.

## Decision

Run the upstream descheduler chart (`infrastructure/system/descheduler`, kube-system) as a CronJob at 05:15
Asia/Jerusalem with only the LowNodeUtilization plugin:

- Deviation thresholds around the mean of the two workers (cpu 10, memory 10, pods 5 points), so only a clear
  imbalance acts.
- Only the workers (`node-role.kubernetes.io/worker=true`), at most 15 evictions a night, `nodeFit`, pods older
  than 2 h.
- An allow-list of namespaces (media, operations, health) by `kubernetes.io/metadata.name`, and an exclusion list
  by `app.kubernetes.io/instance` for jellyfin, immich, vaultwarden and wedding-rsvp.
- The default protections stay on (emptyDir, DaemonSet, system-critical and bare pods). Pods with PVCs stay
  evictable.
- The first rollout runs with `--dry-run`; a follow-up PR turns evictions on after the logs are read.

## Rationale

- **CronJob, not Deployment:** imbalance comes from drains, which are rare. A nightly run keeps evictions out of
  the day and away from maintenance work, and leaves no pod running between runs.
- **Deviation thresholds:** absolute thresholds (the chart's 20/50 %) don't fit two nodes with very different
  loads over time; a window around the mean says "rebalance only when one worker is clearly busier".
- **Allow-list by namespace:** a namespace added later is never evicted until someone chooses to add it.
- **Exclusion by an existing label:** app-template already sets `app.kubernetes.io/instance` to the Argo CD app
  name, so excluding an app needs no pod template change and restarts nothing. The descheduler's opt-out
  annotation would restart each opted-out app once.
- **PVC pods evictable:** almost every media app mounts the NFS media PVC, and the retained iSCSI PVCs and that
  PVC both have an empty storage class, so the storage-class filter can't tell them apart. A graceful eviction
  unstages a retained volume the same way a drain does, and the hand rebalance moved such pods without trouble.
- **Not chosen:** RemoveDuplicates and topology spread (almost everything is one replica, and nothing declares
  spread constraints); metrics-based utilization (live usage swings with transcodes and ML jobs, which would make
  the descheduler chase noise).

## Consequences

- After a drain, the cluster evens out over one to three nights, up to 15 pod restarts a night, at 05:15.
- Each evicted app restarts once; apps with a retained iSCSI volume detach and reattach it. The controller manager
  runs with `disable-force-detach-on-timeout`, so a stuck unstage leaves the new pod waiting instead of forcing it.
- The descheduler doesn't read the maintenance lock. It skips cordoned workers as destinations, and at 05:15 no
  maintenance normally runs.
- A new app that must never move goes in the `labelSelector` list in `values.yaml`, or in a namespace outside the
  allow-list.
- cluster-apps uses RollingSync with autosync off, so the new Application needs one manual sync after merge.
- Renovate treats the chart as platform (infrastructure/**), so bumps wait for a person like every other PR.

## Update 2026-12-21: dry-run phase as a Deployment

The first dry run did not count. The 05:15 run never started; the CronJob controller fired it at 14:48 when Argo CD
re-applied the CronJob for #2052, and Reloader (autoReloadAll) started a second Job because the policy ConfigMap
changed. Both runs saw nearly empty workers: in dry-run mode v0.37.0 can run its first cycle before its in-memory
copy of the cluster holds the pods (kubernetes-sigs/descheduler#1943; the fix, #1949, is open and v0.37.0 is the
newest release). A CronJob runs one cycle per Job, so it can never produce a valid dry run on v0.37.0.

- The dry-run phase runs as a Deployment with a 30-minute interval. Cycles after the first see every pod.
- The CronJob settings stay in `values.yaml` for the evictions PR, which switches back to `kind: CronJob`, with
  `startingDeadlineSeconds: 3600` so a missed 05:15 slot is skipped instead of run in the day.
- `reloader.stakater.com/auto: "false"` on the CronJob and the Deployment: the chart's checksum/config annotation
  already picks up policy changes, and Reloader's extra Jobs are daytime runs.
- Why 05:15 was missed is not known. Watch the first nights after the switch back.

## Update 2026-12-22: evictions on

The dry run gave valid cycles from 2026-12-21 on. With the workers uneven it picked up to 8 pods, none of them
protected; with the workers balanced it picked none. Evictions go on, with these changes to the decision above:

- Back to `kind: CronJob` at 05:15, without `--dry-run`.
- Thresholds are cpu 5, memory 5, pods 3 points around the mean. At 10/10/5 the uneven split of 2026-12-21 (12 % vs
  24 % cpu, 15 % vs 32 % memory, 40 % vs 52 % pods) found no destination and would have been left alone.
- qbittorrent and qbittorrent-ru join the exclusion list: a restart can use their whole 600 s grace period.
  wedding-rsvp left it when the app was removed (#2052).
- An evicted single-replica app is down while it stops and starts on the other worker. A PodDisruptionBudget on one
  replica would block the eviction and also node drains, so an app that must not be interrupted is excluded instead.

## Second update 2026-12-22: dry run during the combined rebuild (ended 2026-12-31)

Evictions pause until the combined rebuild of the storage VM and the k3s VMs, and the host reboots that prove it, are
done (Ben, 2026-12-22). Its checks compare pods and volume attachments before and after a step, and the descheduler
does not read the maintenance lock. `values.yaml` is a dry-run Deployment again; the thresholds and the exclusion list
of the update above stay. Until then the workers stay as uneven as the scheduler leaves them.

## Update 2026-12-31: evictions on again

The combined rebuild and its tests are done, and the first joint rebuild of all four VMs passed on 2026-12-31, so the
reason for the pause is gone. `values.yaml` is the 05:15 CronJob again, with the thresholds, the cap of 15 and the
exclusions of the 2026-12-22 update unchanged.

Evictions were also on from 2026-12-27 to 2026-12-28 (#2121, paused again by #2129 for the last tests). Both real runs,
one started by hand and the first one at 05:15, evicted 15 pods, left the excluded apps alone, and every app came back
healthy.
