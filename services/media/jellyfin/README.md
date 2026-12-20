# Jellyfin 12 upgrade

Jellyfin consumes the retained `jellyfin-iscsi` claim, a volume on the storage VM
([ADR 0017](../../../docs/adr/0017-retained-block-storage-vm-iscsi.md)). Its PV and PVC
come from the `jellyfin` entry in
[`retained-volumes.json`](../../../infrastructure/base-configs/files/retained-volumes.json),
rendered by
[`retained-volumes.yaml`](../../../infrastructure/base-configs/templates/retained-volumes.yaml).
Git restores the binding after a cluster rebuild; routine Terraform
replacement does not require a Velero checkpoint or manual backup verification.

History: `/config` moved from the NFS claim `jellyfin-config`, to an iSCSI volume
served by TrueNAS, to the Proxmox CSI claim `jellyfin-config-block` (October 2026;
its image was deleted on 2026-12-10), to the storage VM on 2026-12-03. That TrueNAS
iSCSI driver, its bindings, credentials and
generation guards are retired through the [cleanup plan](../../../docs/superpowers/plans/2026-10-06-retire-jellyfin-iscsi.md).
The ZVOL `apps/iscsi` and TrueNAS snapshot task 2 were deleted on 2026-11-15.
The verified October off-NAS backup of the pre-cutover iSCSI source was most
likely among the [recovery copies deleted on 2026-11-16](../../../docs/proxmox-csi.md#retired-migration-sources-2026-11-16); treat it as gone. There is no
rollback path to the TrueNAS iSCSI source. LDAP scheduling resumed and its first run completed successfully
after [production acceptance](../../../docs/superpowers/reports/2026-10-06-proxmox-csi-jellyfin-cutover.md).

Production was upgraded from **10.11.11 to 12.1** on September 17, 2026.
The canonical `Authorization: MediaBrowser Token="..."` headers, Homepage widget
`version: 2`, and body-aware readiness probe remain in place and work with both
versions. This runbook retains the upgrade safeguards and rollback checkpoint.

## Cache and transcodes

`/config/cache` is the 10Gi `disposable` emptyDir, so it is wiped on every pod restart.
Jellyfin writes transcodes to its default `/config/cache/transcodes`, because
`encoding.xml` sets no `TranscodingTempPath`. 10Gi is enough only because two settings
are on in the transcoding settings: **Throttle transcodes** (180 s) and **Delete
segments** (keep 720 s). Each stream then holds about 15 minutes of output,
roughly 1 GB at 8 Mbps. Both are off by default, and a past Jellyfin migration switched
throttling off. With them off, the GPU writes a whole film ahead and keeps it until
playback stops. Going over 10Gi does not return a disk-full error: the kubelet evicts
the pod, every stream drops, and `PodEvicted` fires. After each upgrade, check that both
settings are still on. On November 7, 2026, two hardware HEVC transcodes held 0.65 GB.

## Why this needs a maintenance window

Jellyfin removed the constant `10.` version prefix: 12.0 is what would previously
have been called 10.12.0. It still introduces database migrations, .NET 10/plugin
changes, removal of `/emby` routes, disabled legacy authentication, and FFmpeg 8.
The LinuxServer image's Ubuntu 26.04 base is unchanged.
After migration, a full library scan is required to rebuild alternate versions.

At the September 16, 2026 review, 12.1 had open, data-dependent reports involving
[migration stalls](https://github.com/jellyfin/jellyfin/issues/18066),
[malformed-GUID migration failures](https://github.com/jellyfin/jellyfin/issues/18050),
and [scan memory growth](https://github.com/jellyfin/jellyfin/issues/18086).
These do not prove this installation will fail; they do make a rehearsal important.

## Preflight

1. Deploy the compatibility preparation on 10.11.11 first. Verify both Homepage
   widgets, LDAP library-policy synchronization, and Bazarr subtitle refreshes.
2. Verify a working **built-in administrator login**, independent of LDAP.
   Inventory installed plugins and confirm 12-compatible replacements. Official
   LDAP Authentication **v24** targets Jellyfin 12; test it against Authentik rather
   than assuming the current plugin binary is compatible.
3. Resolve usernames that differ only by capitalization before migration. Record
   library/collection counts, user access, GPU/transcoding settings, database size,
   available disk space and worker memory headroom.
4. Confirm the actual backup and restore destination. This repository's PostgreSQL
   and certificate backup jobs **do not back up Jellyfin**.

At the September image-upgrade preflight, `/config` was the NFS claim
`jellyfin-config` (retired 2026-11-16). It is now the retained block claim
`jellyfin-iscsi`; see the [storage runbook](../../../docs/runbooks/jellyfin-storage.md).
The database is no longer on NFS, which Jellyfin advised against; `/config/cache`
is now a disposable emptyDir.

### Preserve transcoding settings

Jellyfin 12 changed `EncoderPreset` from nullable to non-nullable. An old
`<EncoderPreset xsi:nil="true" />` or empty preset can make it reject and overwrite
the **entire `encoding.xml` with defaults**
([jellyfin/jellyfin#17861](https://github.com/jellyfin/jellyfin/issues/17861)).
The server can still report `Healthy` while VA-API, tone mapping, HEVC, and
low-power hardware encoders have been disabled.

Before the production upgrade, explicitly save the encoder preset as **Auto**
while still on 10.11.11. Use the dashboard or retrieve the complete
`GET /System/Configuration/encoding` object, set only `EncoderPreset` to `"auto"`,
and send it back with `POST /System/Configuration/encoding`. Never POST only the
single field: omitted options can reset other settings. Verify the saved XML
contains `<EncoderPreset>auto</EncoderPreset>` without `xsi:nil`, preserve all
other encoding options, and include that configuration in the cold backup.

If the maintenance hold has already stopped Jellyfin, take the untouched cold
backup first, then normalize the nil/empty preset in production's **working
volume**, not in the backup, before starting 12. Keep the backup unchanged.
Do not restart against a nil preset or try to recover lost settings from defaults.

If 12 has already reset a configuration, changing its preset alone cannot recover
lost settings. Restore the complete original encoding options from the pre-upgrade
copy through the supported API, normalize the preset, retain new 12-specific
defaults, and verify persistence after restart.

## Completed rehearsal and retirement

The isolated 12.1 rehearsal used a private configuration copy on worker-02,
read-only media, disposable cache, and bounded resources without production
ingress, discovery, or LDAP policy synchronization. Migration, compatible
add-ons, user access, the full scan, and hardware playback were verified before
the production cutover.

The temporary GitOps app, snapshot-specific restore helper, and rehearsal-only
CI check are retired after production acceptance. Their implementation remains
in Git history; do not blindly reuse its old fixed snapshot and destination.
The permanent compatibility checks remain enabled.

Removing the app let ArgoCD delete its owned runtime resources and PVC. The
retained leftovers were deleted on 2026-11-16 (Ben's approval): the PV
`pvc-b26fa377-ee5f-441c-827e-882fbccfd445` was already gone, then the directory
`/mnt/apps/pv/media/jellyfin-rehearsal` and the snapshot
`apps/pv@jellyfin-rehearsal-20260916-359cdcb9` were removed on TrueNAS.

NFS snapshot exposure is unavailable on this TrueNAS installation: the `.zfs`
snapshot directories appear empty to NFS clients. Restore **on the NAS itself**,
not through an NFS snapshot mount. Future rehearsals must use an empty private
destination, preserve ownership and permissions, validate the restored databases
including WAL state, and refuse to start from an incomplete copy.

Kodi Sync Queue's `kodisyncqueue.db` and `kodisyncqueue-log.db` use
[LiteDB, not SQLite](https://github.com/jellyfin/jellyfin-plugin-kodisyncqueue/blob/v15/Jellyfin.Plugin.KodiSyncQueue/Data/DbRepo.cs).
Preserve both files; SQLite checks cannot validate them. Require successful
plugin startup and a real Kodi sync request after installing a compatible build.
A live snapshot remains crash-consistent and does not replace the fresh cold
checkpoint required before production migration.

## Compatible add-ons

These stable 12.1 builds were verified in the rehearsal and installed in
production. Do not install them into 10.11.11:

| Add-on | Installed on 10.11.11 | Replacement for 12.1 |
|---|---|---|
| AniDB | 11 | [13](https://github.com/jellyfin/jellyfin-plugin-anidb/releases/tag/v13) |
| AniList | 13 | [15](https://github.com/jellyfin/jellyfin-plugin-anilist/releases/tag/v15) |
| Fanart | 14 | [15](https://github.com/jellyfin/jellyfin-plugin-fanart/releases/tag/v15) |
| File Transformation | 3.0.1.0 | [3.0.1.0, `Release-12.1.0.zip`](https://github.com/IAmParadox27/jellyfin-plugin-file-transformation/releases/download/3.0.1.0/Release-12.1.0.zip) |
| Intro Skipper | 1.10.11.24 | [12.0.4.0](https://github.com/intro-skipper/intro-skipper/releases/tag/12.0/v12.0.4.0) |
| Kodi Sync Queue | 15 | [16](https://github.com/jellyfin/jellyfin-plugin-kodisyncqueue/releases/tag/v16) |
| LDAP-Auth | 23 | [24](https://github.com/jellyfin/jellyfin-plugin-ldapauth/releases/tag/v24) |
| Playback Reporting | 17 | [19](https://github.com/jellyfin/jellyfin-plugin-playbackreporting/releases/tag/v19) |

File Transformation needs a different binary despite the unchanged version
number; load it before enabling Intro Skipper's optional web enhancements.
The Intro Skipper feed selects its manifest using Jellyfin's server version.

Production has moved on since: Jellyfin's daily plugin updater installed File
Transformation 3.0.3.0 on 2026-10-29 and Intro Skipper 12.0.8.0 on 2026-11-23.
Since 2026-12-19, automatic updates are off for these two third-party plugins
(Ben's decision), and since 2026-12-20 for Jellyfin Enhanced too, so check a
release before installing it by hand. The official
plugins still update themselves from the Jellyfin repository. Jellyfin 12.4 has
no dashboard or API switch for this: it is `"autoUpdate"` in each plugin's
`meta.json` under `/config/data/plugins/` on `jellyfin-iscsi`, read at startup.
A new version gets a new folder, so set the flag again after an upgrade.

`plugins.yaml` lists the plugins production runs (not the ones bundled with the
image). `.github/workflows/jellyfin-plugins.yaml` regenerates it every day and
after each push to main: a job on the runner reads each plugin's `meta.json` and
the catalogue list in `system.xml`, and when the result differs from main it
opens or updates the PR "chore(jellyfin): sync plugins.yaml from production".
Merging it records what already runs and deploys nothing, so merge it after
installing or updating a plugin by hand (and set `autoUpdate` to false again in
the new version's folder). The same run keeps one issue labelled
`jellyfin-plugin-update` open while a plugin with auto-update off has a newer
build for the running Jellyfin, and closes it when none is left.

A PR that changes Jellyfin's version (not a rebuild-only tag change such as
`-ls63` to `-ls64`) makes `scripts/check-jellyfin-compat.py` read each plugin's
catalogue as the new version would, and fails when a plugin has no build for it.
Catalogues answer by the server's version: IAmParadox27 has one File
Transformation build per Jellyfin minor release (none for 12.5 on 2026-12-20),
intro-skipper one manifest per major release. Wait for the build, or remove the
plugin from production first so the next sync drops it from `plugins.yaml`;
admin bypass is the emergency route. The check also prints which hand-updated
plugins to update with the bump.

Check local and LDAP administrator access, ordinary-user library restrictions,
full-scan results, direct play, forced VA-API transcoding, HDR tone mapping,
subtitles, seeking, and the clients actually used. Record peak memory, not just
idle usage; Jellyfin can run on either worker, so check both workers' headroom
rather than extrapolating from a rehearsal worker.

## Jellyfin Enhanced

[Jellyfin Enhanced](https://github.com/n00bcodr/Jellyfin-Enhanced) 12.19.0.0
was installed on 2026-12-20 from the plugin repository
`https://raw.githubusercontent.com/n00bcodr/jellyfin-plugins/main/manifest.json`.
It does not need File Transformation. In a rehearsal on the production image at
4x CPU slowdown, posters on a 300-film grid appeared 0.13-0.37 s later than
without it in back-to-back batches (0.23-0.37 s with the final settings); an
interleaved comparison was too noisy to resolve this. Poster tags follow about a
second after the posters.

Everything not listed keeps the plugin's default. Most settings are server-wide
and apply when saved. The playback and poster-tag rows (and
`RemoveContinueWatchingEnabled`) are per-user: each user copies the admin value
on first visit. To push a later change of one of those, use **Apply the above**
in the card's banner, which copies only that setting. **Apply all plugin
settings to every user** resets every personal JE preference except shortcuts,
bookmarks and hidden items; it was pressed once, right after setup on
2026-12-20.

| Area | Setting | Value |
|---|---|---|
| Playback | `AutoResumeEnabled`, `SubtitleSyncButtonEnabled`, `JumpBackButtonEnabled`, `RandomUnwatchedOnly` | on |
| Title page | `DEFAULT_REGION` | `IL` |
| Title page | `RemoveContinueWatchingEnabled`, `ShowAwards` | on |
| Title page | `TMDB_API_KEY` | Ben's TMDB key (typed in the admin page) |
| Poster tags | `QualityTagsEnabled`, `LanguageTagsEnabled`, `RatingTagsEnabled` | on |
| Pages | `CalendarPageEnabled`, `CalendarUseNativeTab`, `CalendarHighlightWatchedSeries`, `DownloadsPageEnabled`, `DownloadsUseNativeTab` | on |
| Pages | `CalendarTimeFormat` | `17:00/17:30` |
| Seerr | `JellyseerrEnabled`, `JellyseerrSearchExcludeLibraryItems`, `JellyseerrAvailablePosterLinksToJellyfin`, `ShowElsewhereOnJellyseerr`, `JellyseerrExcludeBlocklistedItems`, `JellyseerrShowReportButton`, `JellyseerrShowIssueIndicator` | on |
| Seerr | `JellyseerrUrls` | `http://seerr.media:5055` (the English Seerr only) |
| Seerr | `JellyseerrUrlMappings` | `https://benplus.app\|https://request.benplus.app` |
| Seerr | `JellyseerrApiKey` | the English Seerr's key (typed in the admin page) |
| Seerr | `JellyseerrImportBlockedUsers` | Jellyfin IDs of the Russian-only users (no access to Movies, TV Shows or Anime) |
| \*arr | `ArrLinksEnabled`, `ArrSearchEnabled` | on (links and search are admin-only) |
| \*arr | Sonarr and Radarr instances | `sonarr`, `radarr`, `sonarr-ru`, `radarr-ru` at `http://<name>.media:8989` or `:7878`, each with its key and the URL mapping `https://benplus.app\|https://<name>.internal.starktastic.net`; no path mappings (all mount media at `/data`) |

Deliberately left off: automatic user import, automatic season and movie
requests, removing requests after watching, 4K and advanced request options,
Seerr watchlist sync, Catch Up, Activity, Hidden content, Recommendations,
Leaving soon, Spoiler Guard, maintenance mode, analytics, tag sync, \*arr
manage, MDBList, reviews, native poster tags and the plugin's auto-skip
(Jellyfin's own media-segment settings cover that). JE's watchlist sync stays
off: its Jellyfin side is the Likes mark, which no Jellyfin client sets or shows
without KefinTweaks. The household watchlist is a private "Watch later"
playlist each user makes with **Add to playlist → New playlist** (Ben,
2026-12-20); nothing is configured for it. The
calendar hides titles that are in Jellyfin libraries the user
cannot open; an upcoming title not yet in Jellyfin is judged by its Sonarr or
Radarr folder, and shown to everyone when nothing else from that folder in the
range is in Jellyfin. Its Agenda view has no pictures by design (Day, Week or
Month with Cards or Backdrop has them).

Automatic user import stays off because the blocked list does not update
itself: a new Russian-only user would get an English Seerr account the first
time they opened Jellyfin. When adding a user:

1. Russian-only: open **Dashboard → Plugins → Jellyfin Enhanced → Seerr**,
   select them under **Blocked Users** and save. Do this before any import.
2. English: press **Import Users Now** on the same tab.

The Seerr permission audit (same tab, **Run Audit**) should flag only "can only
see own requests" for ordinary users, and "not linked" for the blocked ones.

JE adds its script to the start page as Jellyfin sends it, while `index.html` on
disk keeps its old date. A browser that had saved the start page before JE asked
whether it had changed, got 304 and kept the page without JE, even after a hard
reload (seen 2026-12-20). `manifests/start-page-route.yaml` deletes those
request headers (`If-Modified-Since`, `If-None-Match`) on `/web/` and
`/web/index.html` only, so the start page always arrives whole. It copies the
ingress-chart route's middlewares; change both together, and remove it with JE.

Rollback: disable the plugin in **Dashboard → Plugins** and restart Jellyfin.
Its settings stay in `/config/data/plugins/configurations/` for a re-enable.

## Controlled production upgrade

The temporary maintenance state retains the 10.11.11 image and all storage,
but sets production to zero replicas and suspends LDAP policy synchronization.
Merging that maintenance change starts the outage; simply preparing the PR does
not change the running service.

1. Through GitOps, suspend `jellyfin-ldap-library-sync` with `spec.suspend: true`
   and stop Jellyfin with `controllers.main.replicas: 0`. Wait for existing
   writers and the pod to terminate: suspending a CronJob does not cancel an
   already-running Job. Confirm no active LDAP-sync Job remains. Do not rely on
   live scaling that reconciliation can undo.
2. With Jellyfin stopped, back up the **complete `/config` volume**, including
   configuration, databases, metadata, plugin binaries and plugin configuration.
   Preserve ownership/permissions and keep an untouched copy outside that PVC.
   The separate disposable cache need not be copied. If using a snapshot of a
   shared NAS dataset, restore/clone only Jellyfin's directory, not every app.
3. Only after the isolated rehearsal succeeds and the fresh cold backup is
   secured, normalize the encoder preset if needed and remove installed add-on
   binaries before starting the pinned 12.1 image. Keep the complete original
   plugin state in the backup, retain plugin configurations, and reinstall the
   matching 12.1 builds afterward. An image-only dependency PR does **not** release
   the zero-replica hold. Once backup and configuration/plugin preparation are
   verified, remove `replicas: 0` (or set it to `1`) through a separate GitOps
   change to start the reviewed image. Keep the LDAP CronJob suspended.
4. Require completed migration logs and `/health` body **`Healthy`**, not merely
   HTTP 200 or a new `/System/Info/Public` version. The temporary startup server
   can report `Degraded` with HTTP 200. Readiness checks the body; startup and
   liveness intentionally remain HTTP checks so a responsive migration can continue.
5. Reinstall compatible plugins, then run a full library scan. Allow additional
   time and monitor memory/disk use. Check library access for a local administrator,
   an LDAP administrator and a normal LDAP user; verify both dashboards, Bazarr
   refreshes, direct play, forced Intel QSV/VA-API transcoding, HDR tone mapping,
   subtitles, seeking and the clients actually used.
6. Keep policy synchronization suspended until authentication and library access
   are verified, then remove the maintenance overrides through GitOps. Do not
   replace production's data volume with the disposable rehearsal copy.

### Verified checkpoint for the 12.1 cutover

The cold rollback snapshot was
`apps/pv@jellyfin-pre12-cold-20260917T061613Z-359cdcb9`. It preserved the complete
production configuration and original 10.11.11 plugin state; its SQLite databases
and WAL were checked on independent temporary restores. It was
[deleted on 2026-11-16](../../../docs/proxmox-csi.md#retired-migration-sources-2026-11-16).

Before migration, production's working copy received an explicit `auto` encoder
preset and its old add-ons were archived at `/config/data/plugins-before-12`,
retaining plugin configurations without changing the database files.
Production now runs the reviewed 12.1 image with all compatible add-ons active.
Local/LDAP administrator access, ordinary-user library restrictions, and playback
were verified before LDAP synchronization resumed. Keep the old plugin archive.

During the first production full scan, a SQLite `database is locked` timeout
interrupted a playback-progress write. Library requests returned to normal after the scan.
The database was on NFS during that upgrade. It is now on the retained
`jellyfin-iscsi` volume on the storage VM (see the
[storage runbook](../../../docs/runbooks/jellyfin-storage.md)).

## Rollback

The 10.11.11 rollback source (the cold snapshot above) was
[deleted on 2026-11-16](../../../docs/proxmox-csi.md#retired-migration-sources-2026-11-16), so there is no 12.1 rollback path any more. The
procedure below is kept for a future upgrade that takes a new cold copy first.

Stop Jellyfin and keep writers suspended. Restore the **complete pre-upgrade
configuration/data/plugin state into a clean destination**, then restore the
matching old image pin through Git. Do not overlay old files onto migrated data,
or start 10.11.11 against a database already migrated by 12.

Reverting only the image is **not** rollback. The compatibility preparation can
remain in place because it also supports 10.11.11. Resume writers only after the
restored instance and authentication are verified.

## Checks and upstream guidance

Run `python3 scripts/check-jellyfin-compat.py` and
`python3 scripts/check-homepage-coverage.py` from the repository root with the
existing Helm/PyYAML tooling and `curl`. These checks protect the repository
configuration; they do not replace a database restore/migration rehearsal.

- [Jellyfin 12 announcement and updating instructions](https://jellyfin.org/posts/jellyfin-release-12.0/)
- [Jellyfin backup and restore](https://jellyfin.org/docs/general/administration/backup-and-restore/)
- [Jellyfin storage guidance](https://jellyfin.org/docs/general/administration/storage/)
- [LDAP Authentication v24](https://github.com/jellyfin/jellyfin-plugin-ldapauth/releases/tag/v24)
- [Homepage Jellyfin widget](https://gethomepage.dev/widgets/services/jellyfin/)
