# Notes

Working notes for this repo: status, decisions, and the traps that have actually bitten.
Migrated out of Claude Code's memory on 2026-08-24, so they are written in the first
person and dated by when each thing was learned — that date is usually the useful part.

Cross-cutting notes that are not specific to this repo live in
[fleet-notes](https://github.com/stoatworks-labs/fleet-notes).

*unfuckarr — PUBLIC Sonarr/Radarr library validator + auto-repair service, LIVE tailnet-only at unfk:6969 against a real 17k-file library. 2026-08-19: gained VMAF-targeted shrinking + disc-image (ISO) support on PR #3 (pushed, NOT merged/deployed); recycle bin moved off the cache; 338 GB of leaked temp files and untracked bin files cleaned up. Scans STILL disabled until PR #3 is deployed.*

`~/Projects/unfuckarr` — **github.com/stoatworks-labs/unfuckarr, PUBLIC, MIT, on `main`**,
created 2026-08-08. Scans a Sonarr/Radarr library, decides whether each file is intact and
whether Emby will direct play it, then transcodes / remuxes / deletes-and-re-searches
**fully automatically** (Allan's explicit choice when asked). Python 3.12 + FastAPI + SQLite,
vanilla-JS web UI with **no build step**, ffmpeg via subprocess. Host port **6969** (checked
clear of the 13 ports in `stoatworks-unraid/templates`).

**It was private for a few hours on 2026-08-08 and that is worth remembering, because
`docker login ghcr.io` on Unraid is NOT a workable answer:** Unraid's `/root` is a RAM disk,
so the login is lost on every reboot and the next pull 403s. There is also no registry
credential UI. Allan made the repo public instead.

**Repo visibility and PACKAGE visibility are independent.** Going public did NOT make the
GHCR package public — an anonymous manifest GET still returned 403, and there is **no REST
endpoint** for container package visibility, so it is a manual flip in the GHCR web UI.
Probe recipe in [stoatworks unraid](https://github.com/stoatworks-labs/stoatworks-unraid/blob/main/docs/NOTES.md) (`stoatworks-unraid`).

**`latest` must never be set by a main build.** `docker/metadata-action`'s default
`latest=auto` already applies it to semver tags; a raw `latest` rule on main *also* did, and
main is amd64-only — so `latest` flipped between multi-arch and amd64-only depending on which
job ran last. `latest` = newest release, **`edge`** = rolling main. arm64 (QEMU, ~10x slower)
is built **only on a `v*` tag**.

**It is in the CA repo, and it sets all THREE opt-out flags** — `hasOwnDocker`,
`hasOwnWorkflow`, `hasOwnTemplate`. The latter two were **added to the generator for this app**
(2026-08-08). `hasOwnTemplate` copies `unfuckarr/unraid/unfuckarr.xml` verbatim into
`stoatworks-unraid/templates/` and **rewrites `<TemplateURL>`** to the copy CA serves — so the
app repo's copy leaves that element EMPTY. `hasOwnWorkflow` stops the generated `docker.yml`
racing unfuckarr's own CI to push the same tags. hostPort **6969**. See
[stoatworks unraid](https://github.com/stoatworks-labs/stoatworks-unraid/blob/main/docs/NOTES.md) (`stoatworks-unraid`).

## The design decisions worth not re-litigating

- **Emby is asked, not modelled.** `POST /Items/{id}/PlaybackInfo` with a device profile
  returns Emby's own `TranscodeReasons`. When Emby answers, the local codec table is skipped
  entirely so the two cannot contradict each other in the UI.
- **Deletes go through the *arr API, then `POST /history/failed/{id}`** — that blocklists the
  release *and* searches. A plain search re-grabs the same broken file. `os.unlink` leaves
  Sonarr believing the episode is present until its next rescan.
- **Three brakes**, because unattended deletion has to be wrong safely: recycle bin with
  retention + restore, `max_actions_per_scan`, and an abort that changes **nothing** when >50%
  of a library fails at once (that is an unmounted array, not broken media).
- **A transcode is re-checked afterwards** (`_confirm_fixed`) and `files.fix_attempts` caps
  retries at 2. Without it a transcode that does not clear the finding is redone on every scan
  for ever, burning a CPU on one file with nothing in the log.

## Verified vs assumed — the gap is the whole point

**Verified:** 78 tests green in CI against files ffmpeg actually renders; a full local run
(MPEG-2 AVI → transcoded → verified → original recycled → re-check passes); both brakes; the
watch-folder settle timer ignoring `.part` then firing after the rename; the web UI driven in
a browser including a settings round-trip persisted to disk. **The Docker image is built and
smoke-tested in CI** — it boots, drops to PUID/PGID, serves the UI, has ffmpeg. That is the
only container proof available, per [no container runtime](https://github.com/stoatworks-labs/fleet-notes/blob/main/notes/reference_no_container_runtime.md). Screenshots are
regenerated from committed `scripts/seed_demo.py` + `scripts/demo_services.py` (a real HTTP
stub of the three services, so a green connection panel means the client code actually ran) via
`cdpshot` — see [cdpshot tool](https://github.com/stoatworks-labs/fleet-notes/blob/main/notes/reference_cdpshot_tool.md).

**Two real bugs were found by making things presentable, not by testing.** Writing the
"transcode did not fix it" log line exposed that nothing stopped an infinite re-transcode loop
(`fix_attempts`, cap 2). Setting up an honest screenshot exposed that `last_scan_finished` only
lived in memory — a restart reported "No scan yet" AND `_recompute_next_scan` fell back to
`time.time()`, so a nightly restart meant the schedule never fired at all.

## VAAPI — tested on real hardware 2026-08-09 (lilnasx is **AMD**, not Intel)

lilnasx's GPU is a **Radeon 880M / Strix, gfx1150** — so `qsv` can NEVER work there; vaapi via
Mesa radeonsi is the only path. Verified end-to-end through unfuckarr's own
`plan`→`build_command`→`run`: 1080p MPEG-2 → HEVC at ~12x realtime. Three separate things were
broken and each hid the next:

1. **`/dev/dri` was never passed into the container** (the original included) — vaapi was
   selected in settings but the render node wasn't there, so it had never run once. Needs
   `--device /dev/dri`; the entrypoint then makes a `render<GID>` group and adds the user (works).
2. **Debian bookworm's Mesa 22.3 cannot init any AMD GPU newer than RDNA2** —
   `amdgpu: unknown (family_id, chip_external_rev): (150, 20)`, vaInitialize error 2. Fixed by
   installing `mesa-va-drivers` from **bookworm-backports** (25.0.7) in the Dockerfile.
3. **unfuckarr's own command was wrong**: `-hwaccel vaapi -hwaccel_output_format vaapi` +
   `scale_vaapi` asks the GPU to filter frames it never decoded. Hardware decode is per-codec and
   **no recent AMD part decodes MPEG-2** — the canonical file this tool fixes — so decode fell
   back to software and the filter died PARTWAY THROUGH with "Failed to inject frame into filter
   network: Function not implemented" (reads like a driver fault, isn't). Now `-vaapi_device` +
   `-vf format=nv12,hwupload`: software decode, GPU encode, works whatever the decoder did.
   Regression test asserts no `hwaccel_output_format`/`scale_vaapi` in the built command.

`qsv`/`nvenc`/`videotoolbox` remain command-line construction only.

## Live use — and the 2026-08-15 audit that corrected it

**It runs LIVE** against real Sonarr + Radarr + Emby and a ~17,000-file library. But the
earlier reading of `/api/activity` ("127 remuxes across 22 files") was **the loop, misread as
success**. Audited 2026-08-15 (`/api/scans` + the SQLite DB direct over ssh):

**No scan has EVER applied an action** — 8 scans, `actions=0` on every row. Every repair in the
log came from the **watch folder**, and 415 of 505 action rows were one film (21 Jump Street)
ping-ponging with its own temp file. Two independent causes, both fixed on branch
`fix/abort-ratio-and-nominal-runtime` (commit 478c90f, pushed, **PR not yet opened**):

1. **The abort brake was self-locking.** `_remediate` divided by the *worklist*, but
   `needs_check` re-queues every known-bad file — so the pass after a scan that finds problems
   is made of nothing else, reads 100%, and aborts for ever. Live it escalated **62% → 100%**
   as the worklist shrank to exactly the files already flagged. Fix: denominator is now the
   population of files whose state the pass knows (skipped-because-fine included). The brake
   itself is unchanged — invariant 4 still holds.
2. **`duration_mismatch` treated the *arr runtime as measured.** It is **nominal** — for TV the
   broadcast slot, ad breaks included. A 22 min sitcom vs a 25 min slot = 12% short; a 44 min
   US drama vs 60 min = 27%. That condemned **2,924 of 3,153** TV files (Blu-ray remuxes
   included) as corrupt → delete-and-re-search. Fix: new `duration_truncated_pct` (50%) raises
   the error; the gap below it is an info-level `duration_below_expected` that no policy acts
   on. Movies had only 22 such findings total, so no per-library split was worth the plumbing.

Merged as **PR #2 → `025bd4c`, built as `:edge` and DEPLOYED to `unfk` 2026-08-15**. Verified
live: a Parks and Rec Bluray remux went `corrupt` → `hygiene`, `duration_mismatch` (error) →
`duration_below_expected` (info).

**Scans are STILL DISABLED on the live instance** (`schedule.scan_enabled=false`). The ISO
blocker is fixed in code but **the running container is still the old 1.0.0-era `:edge` image**,
so re-enabling scans before deploying PR #3 would resume deleting BR-DISKs. Deploy first. The
watcher is live and unaffected.

**★ 2026-08-19 — disabling scans did NOT contain the ISO risk, and the recycle bin took the
NAS down.** Both facts found while diagnosing a failed `git push` to lilnasx.

*The watcher does the same destructive actions the scanner would.* `scan_enabled=false` but
both `watch_folders` (`/media/tv`, `/media/movies`, recursive, 60 s settle) are **enabled**,
and that path fires independently of the schedule. It had recycled BR-DISK `.iso` and
Remux-2160p files that same day (14:27 and 17:14). **The 126-ISO false positive below is
live, not parked** — "scans are off" only covers the scheduled sweep. To actually contain it,
disable the watch folders too, or fix the ISO path first.

*`policy.recycle_bin_path` is `""`, so the bin defaults into appdata — which is on the NVMe
cache pool.* Full-size media (48 GB ISOs) parked on a 7.3 TB SSD pool at `recycle_bin_days:
14` filled it to **100%, 128K free**, which fails every appdata write on the box — the git
push was just the symptom that surfaced it. The array had 25 TB free the whole time.
**Point `recycle_bin_path` at an array path.** Emptying the bin is a temporary fix: daily
volumes were 2.7 TB / 2.6 TB / 1.5 TB, so at 14-day retention it refills within days.

### The ISO false positive — FIXED on `feat/quality-targeted-shrink` (PR #3, 2026-08-19)

It had already fired before the fix: **21 Jump Street's 42 GB BR-DISK was deleted and
re-searched** (replaced by a 54 GB mkv on 08-16), and three identical copies of it sat in the
recycle bin. `unfuckarr/disc.py` now opens disc images without mounting — Blu-ray through
ffmpeg's `bluray:` protocol, DVD by parsing ISO9660 and using `subfile` byte ranges. An image
nothing can open raises an **info** `disc_not_inspectable` and no action, because "I cannot read
this" and "this is broken" are different sentences. Full technical detail is in the repo's
AGENTS.md; don't duplicate it here.

Measured against the real library: **104 disc images, 99 readable, 5 refused by libudfread**
(UDF 2.50 metadata partitions). One is an 88 GiB 4K HDR disc at 89 Mbps — the best shrink
candidate in the collection. Most 4K discs are HDR, and `allow_hdr` is off by default, so out of
the box they report `hdr_not_shrunk` and are left alone.
- **`emby/not_in_emby` covers 17,569 of 17,715 files** — the Emby path mapping does not resolve,
  so invariant 7 (Emby's verdict wins) almost never fires and compat comes from the local codec
  table. The *connection* is fine (version reports); the lookup isn't. That makes the projected
  **3,860 compat transcodes unvalidated by Emby**.
- **Post-fix projection: 7,943 destructive of 17,715 = 44.8%** — under the 0.5 abort threshold,
  so scans will now proceed. But it is *close*, so a drift upward re-trips the brake. Split:
  466 redownload, 3,860 compat transcode, 3,617 hygiene transcode. At 50 actions/scan and 24h
  that is ~159 days to work through.

### Operating traps found while deploying

- **`/api/scan/stop` does not stop the work.** It sets `aborted`, which *is* enough to guarantee
  no remediation (`_run_inner` returns before `_remediate`) — but `pool.map` submits all futures
  up front and `ThreadPoolExecutor.__exit__` waits for every one, so the probes keep running for
  hours. **Only a container restart actually stops it.** *(Corrected 2026-09-14 — the symptom
  was real, the explanation was not; see "2026-09-14: the scan that read 100% for six days".)*
- **`state.paused` is IN-MEMORY only** — it does NOT survive a restart, and on restart an
  overdue `next_scan_at` starts a scan immediately. To durably hold scans use
  `schedule.scan_enabled` (persisted to `/mnt/user/appdata/unfuckarr/config.json`).
- **Recreate recipe is saved on lilnasx at `/root/recreate-unfk.sh`**, with the pre-deploy
  container config at `/root/unfk-inspect-pre-025bd4c.json` and a full DB backup (db + **-wal**
  + -shm; the WAL held newer data than the .db) at `/root/unfk-backup-pre-025bd4c/`. Derive the
  env to re-pass by diffing the container's env against the *new image's* baked env — otherwise
  you pin stale `PYTHON_VERSION`/`PYTHON_SHA256` from the old image.

**The 86x remux loop is FIXED and deployed** (commit 5427095, in the running `:edge` image;
last temp-file event 08-09 11:50, image built 15:11). Don't re-report it as live.

Still untested: hardware *encode* (all observed repairs were stream-copy remuxes), the CA
template install path, huge-library perf.

**Lesson worth keeping:** "it is running in production" is not "the code path has run". The
activity log looked like healthy repair activity and was one file in a loop plus a brake that
had silently disabled the whole scanner.

**The live container (unraid name `unfk`, NOT "unfuckarr") is TAILNET-ONLY since 2026-08-09:**
reachable at `http://unfk:6969` only; `lilnasx:6969` refuses. Runs `:edge` (template
`my-unfk.xml` now says edge — `latest` would roll it back to 1.0.0 without the bind feature).
dockerman-managed but recreated by hand: the recreate needs `--cap-add NET_ADMIN` (tailscale
hook silently fails without it), `--device /dev/net/tun`, entrypoint `/opt/unraid/tailscale`
+ `ORG_ENTRYPOINT`/`ORG_CMD` env, and the labels `net.unraid.docker.managed=dockerman` +
`net.unraid.docker.tailscale.hostname=unfk`. Tailscale state persists in
`/config/.tailscale_state` (appdata bind) so recreates keep the node identity. **The image
healthcheck had to learn about interface binding** — a hard-coded 127.0.0.1 probe marks a
tailnet-bound server unhealthy; `unfuckarr/healthcheck.py` (commit 5511c1d) probes
`resolve_host()`'s address instead. Bind option is deliberately env/template-only, NOT on the
settings page (a wrong bind saved via the UI would take down the UI that fixes it).

**Tailnet-only policy + `UNFUCKARR_BIND_INTERFACE` (2026-08-09):** README leads with a warning —
tailnet/private network only, no independent human security review, never the public internet —
also in the CA template Overview (stoatworks-unraid copy regenerated + pushed).
`__main__.resolve_host` resolves an interface name (e.g. `tailscale0`) to its IPv4 via
SIOCGIFADDR ioctl (Linux + Darwin, same ifreq offset 20:24), **waits** up to
`UNFUCKARR_BIND_WAIT` (60s) for the interface, and **fails the start rather than falling back to
0.0.0.0** — that fail-closed behaviour is deliberate (AGENTS.md invariant 10), don't "fix" it.
Beats `UNFUCKARR_HOST`; both env-only. Binding an interface needs it in the container's netns
(host network / tailscale sidecar / Unraid's per-container Tailscale toggle) — on bridge,
publish on the tailscale IP instead. Tests in `tests/test_main.py` (loopback + fail-closed).

**README screenshots are now from the live instance** (cdpshot against lilnasx:6969, media
names blurred at capture: CSS on `.what`/`.path`/`#drawerTitle`/`td:has(>.path)>div` + a
regex sweep incl. `/media|tv|movies|downloads/` path prefixes re-applied via MutationObserver —
finding messages QUOTE full paths, plain extension/SxxExx regexes miss truncated ones). The
demo pipeline (seed_demo/demo_services) remains for UI dev.

Related: [stoatworks unraid](https://github.com/stoatworks-labs/stoatworks-unraid/blob/main/docs/NOTES.md) (`stoatworks-unraid`), [video toolkit ffmpeg nostdin](https://github.com/stoatworks-labs/fleet-notes/blob/main/notes/reference_video_toolkit_ffmpeg_nostdin.md) (`-nostdin`
is on every ffmpeg call here too), [agents md convention](https://github.com/stoatworks-labs/fleet-notes/blob/main/notes/reference_agents_md_convention.md).

## 2026-08-19: space saving, the recycle bin, and 338 GB of leaked files

**`feat/quality-targeted-shrink` → PR #3, pushed, NOT merged, NOT deployed.** Adds
shrinkray-style VMAF-targeted transcoding (`quality.py` bisects CRF against a measured quality
target), the `efficiency` check and `shrink` action, disc-image support, and the recycle-bin
work below. 173 tests. The whole design and every trap is written up in the repo's AGENTS.md —
read that, not this.

**The recycle bin was quietly filling the cache.** `/config` is appdata, which on lilnasx is
`shareUseCache="only"`, so every recycled file was *physically copied* onto the NVMe — 139 GB of
it. Fixed by pointing it at **`/media/.recycle`**, inside the existing media bind mount: measured
on the box, 200 MB moved in **50 ms** and stayed on disk3, because within one shfs share a move
is a same-disk rename. Set live in `config.json` (works on the old image too) and added to
`/root/recreate-unfk.sh` as `UNFUCKARR_RECYCLE_BIN_PATH`. Note `media` is `shareUseCache="yes"`,
so a *newly created* directory lands on the cache — but a renamed file follows its source disk,
which is what actually matters.

**Two leaks, both invisible by design, both found only by looking at the live box:**

- **199 GB of abandoned transcode outputs sat inside the library** (4 files: Batman 1989 74 GB,
  Ex Machina 68 GB, 2 Fast 2 Furious 57 GB, BTTF II 14.5 GB), plus **507 metadata files Emby had
  written treating each as a separate film**. `is_temp_output` makes the scanner and watcher
  ignore `*.unfuckarr.*` — which also stopped anyone noticing. Now cleared at startup, where
  nothing can be in flight by definition.
- **139 GB of recycle-bin files the database had no row for.** `sweep()` walked the *database*,
  so an untracked file was never looked at again. 126 GB of it was three byte-identical copies of
  one 42 GB ISO. Now swept.

**All 338 GB was deleted 2026-08-19** after checking every leftover had a surviving source;
manifest at `/root/unfk-cleanup-2026-08-19.json`. Cache went 689 G → 554 G. Emby still shows
phantom entries for the four temp files until its next library scan.

**A transcode job had been stuck at `running` for four hours** (Ex Machina, job 547 — ffmpeg
finished writing at 17:12, job never completed) and was ended by the container restart.

**ssh to lilnasx is `root@lilnasx`**, not `allansargeant@`.

**Do not put a `#` comment inside a `docker run \` continuation** in `/root/recreate-unfk.sh`:
it comments out the rest of the logical line and `sh -n` still passes. Same trap as a Dockerfile
`RUN`, except Docker's parser strips those and the shell's does not.

**CORRECTION 2026-08-20: PR #3 IS MERGED.** `git log` on `main` shows
`207fbe4 Measured space saving, readable disc images, and a recycle bin that
stays put (#3)`, and the local checkout matches `origin/main`. Any statement
above that the VMAF shrinking work is "pushed, NOT merged" is stale — re-check
the branch before acting on the scans-must-stay-disabled caveat.

Knock-on: `unfuckarr/unraid/unfuckarr.xml` gained the space-saving prose and the
`UNFUCKARR_RECYCLE_BIN_PATH` / `_DAYS` Config blocks in that merge, but
stoatworks-unraid's verbatim copy could not pick them up while its generator's
repo resolution was broken, so the CA store served the old template until
2026-08-20. See [stoatworks unraid](https://github.com/stoatworks-labs/stoatworks-unraid/blob/main/docs/NOTES.md) (`stoatworks-unraid`).


## 2026-08-23: disc → MKV conversion (PR #4, open, NOT merged)

`feat/disc-image-conversion` adds a **`convert`** action: MakeMKV stream-copies the feature out
of an `.iso` to Matroska, bonus features to `extras/`, image recycled. Nothing re-encoded — the
existing shrink path takes the MKV to HEVC afterwards. **Menus cannot come across** (no Matroska
holds a DVD VM program or BD-J title; Emby never rendered one) — don't re-litigate that. Off by
default at both switches. Design and traps are in the repo's AGENTS.md; don't duplicate here.

**The lilnasx MakeMKV wiring is NOT usable as it stands, and each fact hides the next:**

- The `MakeMKV` container (`jlesage/makemkv`) exists but has **never run** — state `Created`.
- **Its beta key is EXPIRED.** A real run against a library Blu-ray gave `MSG:5073` "Your
  temporary key has expired and was removed" + `MSG:5021` "application version is too old" and
  **zero TINFO records** — which reads exactly like an unreadable disc. That is why
  `makemkv.KeyExpired` exists; without it the first disc converted would have been written off
  permanently.
- **`makemkv.com` was returning Cloudflare 525 to everyone on 2026-08-23**, so neither the key
  nor the source tarballs could be fetched. Re-check before assuming a build failure is ours.
- **Mount paths do not line up:** MakeMKV maps `/mnt/user`→`/storage`, `unfk` maps
  `/mnt/user/media`→`/media`. Same file, two paths — and MakeMKV's error for a path that does
  not exist is only "cannot open disc".
- **`unfk` has no Docker socket** (and no docker CLI), so it cannot drive that container at all.
- **The binaries cannot be borrowed:** `jlesage/makemkv` is Alpine/musl, unfuckarr's image is
  Ubuntu 24.04/glibc.

Chosen route (Allan, asked): **`docker/makemkv/Dockerfile`** — a *local-only* derived image,
`FROM` the published one, MakeMKV built from source. **Never push it** (not redistributable).
`makemkvcon` on the PATH is a wrapper that refreshes the beta key into
`/config/.home/.MakeMKV/settings.conf`; deliberately **not** an entrypoint change, because the
live deploy replaces the entrypoint with the tailscale hook via `ORG_ENTRYPOINT`.
**The build is unverified past the source download** — see the 525 above.

**No disc has ever actually been converted**, and "the longest title is the feature" is a
heuristic that anthologies, one-disc TV seasons and concert films will break.

### What the real discs proved (2026-08-23, key fetched from the forum)

⚠️ **`forum.makemkv.com` stays UP while `www.makemkv.com` is 525** — so a beta key is
fetchable even when the source tarballs are not. Do not conclude MakeMKV is unusable from a
`www` outage.

The READ path is verified against real Blu-rays; the WRITE path still is not.
- *Mortal Kombat: Annihilation* — 3 titles, picked the 94.8 min / 17-chapter feature.
- *No Time to Die* — **54 titles**, picked the 163.6 min / 20-chapter / 83.8 GB feature,
  6 extras, 43 under the floor, **4 duplicates**. Titles 1 and 52 are the SAME 83.77 GB under
  two playlists — without the segment-map dedupe a conversion writes **167 GB for one film**.
- **Bug found: only one of that pair carries the chapter marks**, and the dedupe kept the right
  one purely by index order. `select` now breaks a tie on chapter count first.
- **Neither disc proves the case for MakeMKV** — both features are a single segment, so the old
  largest-`.m2ts` heuristic would have found them too. Seamless branching is still untested.

### The image is BUILT and the rip path WORKS (2026-08-23)

**MakeMKV comes from the `~heyarje/makemkv-beta` PPA, not makemkv.com** (Allan's call, after the
525 outage). Same **1.18.4** for **noble** = the base image's Ubuntu 24.04, on amd64 AND arm64.
Added as a **signed apt source** (fingerprint `94B56C64CA7278ECFC34E8808540356019F7E55B`), so apt
verifies it; `gnupg` purged after. `MAKEMKV_VERSION` is the **PPA** version string
(`1.18.4-1~noble`), not MakeMKV's, and `UBUNTU_SERIES` must match the base.

Built on lilnasx and driven by unfuckarr's OWN code against real library Blu-rays:
`titles` → 51 titles off the No Time to Die UHD, `select` → the 163.6 min / 20-chapter feature +
6 extras, `rip` → a 4.2 min extra in **5 seconds**, output **HEVC 3840x2160 10-bit + AC3 5.1**,
**251.8s vs the 251s promised = 0.32% drift** (that IS `_verify_conversion`'s primary check).

⚠️ **Decides what the feature is FOR: a UHD disc is ALREADY HEVC**, so a conversion is a stream
copy giving HEVC-in-MKV with **no encode**, and the **HDR survives because nothing decodes it**.
`allow_hdr` gates the SHRINK, never the conversion. Don't conflate them.

The built image is left on lilnasx as `unfuckarr-makemkv:edge` (1.16 GB) but its base is `main`'s
`:edge`, which has **no `makemkv.py`** — rebuild after #4 merges and `:edge` is republished.

Still untested: a conversion END TO END, and **any seamless-branching disc** — every feature
measured so far is a single segment, which the old largest-`.m2ts` heuristic would also have found.

⚠️ **The unfuckarr image has NO `curl`.** Found by building `docker/makemkv/Dockerfile` with the
downloads stubbed. The key wrapper would have taken its (deliberately quiet) "could not fetch"
path on every call, with nothing to fall back to, and read as MakeMKV being broken. `curl` added
to the runtime install; `ca-certificates` was already there. Everything after the download step
is now verified: runtime libs resolve on Ubuntu 24.04, PATH puts the wrapper ahead of the binary,
and the wrapper's fetch / fresh / purchased-key / stale / offline paths all behave.

**PR #5** (`feat/header-totals-and-footer`) is STACKED on #4, not on `main`: the header counters
include `discs_converted` and the tests reuse #4's MakeMKV stand-in. Adds the `totals` table
(counters, NOT sums over `jobs`/`activity`/`recycle` — all three are pruned or swept) and the
vendored Stoatworks support footer. A companion branch `chore/sync-footer-unfuckarr` in
stoatworks-backend adds `unfuckarr:web` to the sync table.


## 2026-08-24: DISC CONVERSION IS LIVE

PRs **#4 and #5 MERGED** to `main`. `unfk` recreated from **`unfuckarr-makemkv:edge`** — a
**LOCAL** image (published `:edge` + MakeMKV from the PPA), so **dockerman cannot pull it** and it
must be **rebuilt by hand after every unfuckarr update**; `/root/recreate-unfk.sh` now names it and
carries the recipe in a comment. Backup at `/root/unfk-backup-pre-convert-2026-08-24/`
(config + db + **-wal** + -shm + inspect).

Live settings: `disc_action=convert`, `makemkv.enabled=true`, **`keep_disc_image=false`** (Allan's
call — the recycle bin at `/media/.recycle`, 14 days, is the safety net), `max_conversions_per_scan=2`.
**102 disc images, 6.1 TB — about 51 days to work through at 2 a scan.** Three sampled discs all
decide `convert`. The beta key persists at `/mnt/user/appdata/unfuckarr/.home/.MakeMKV/settings.conf`
owned `nobody:users` — ⚠️ **`docker exec` without `-u 99:100` writes it to /root instead** and it
is lost on recreate.

⚠️ **Memory was STALE and cost a wrong risk assessment: scans are ENABLED, and `corrupt_action` is
`flag`** — so nothing has been deleting anything. Re-read `config.json` before trusting any claim
about the live posture.

⚠️ **The first end-to-end conversion found the feature could not fire.** A good 17 GB Blu-ray read
as **`corrupt`** from **207 decode errors that were pure read artefacts** (DTS `Error submitting
packet to decoder`, h264 `error while decoding MB` at seek points) — and `corrupt` decides first,
so it went to `repair` (a remux a disc cannot have) and then a **redownload that deletes the disc**.
MakeMKV's stream copy of the same disc probes with **zero**. Fixed two ways: `is_noise(line,
on_disc=True)` filters those artefacts **only for discs** (they are the primary damage signal in an
ordinary file), and `decide` now sends a disc with integrity findings to `convert`. 2 of 15 sampled
discs hit this — it depends on the disc's audio layout.

⚠️ **The counters started at zero on an install that had reclaimed 2.27 TB across 386 files** — a
header reading "0 saved" is the exact lie they exist to prevent. **PR #6** backfills `files_shrunk`
and `bytes_saved` once from `files.shrunk`/`shrunk_from` (the only two recoverable — jobs/activity
are pruned); already applied by hand to the live DB, so the code's guard will skip it there.

Conversion timing measured: **17 GB Blu-ray in 121 seconds**. A converted MKV correctly falls
through to `shrink` afterwards.

## 2026-08-26: it logged problems and fixed nothing — the hygiene path

Reported as "logging issues but not actually doing fixes", and it was true for one whole
category. Diagnosed against the live instance (`/api/activity`, `/api/settings`, and the DB
over ssh), fixed on `fix/hygiene-actions-that-cannot-fix`.

**Only 3 of the 8 hygiene codes had a fix behind them.** `checks/hygiene.py` raises
`audio_missing_language`, `subtitle_missing_language`, `no_default_audio`,
`multiple_default_audio`, `image_subtitles_only`, `all_subtitles_forced`, `unusual_frame_rate`
and `very_low_bitrate`. `transcode.plan` acted on the first three. `decide` did not care — any
hygiene warning returned `transcode` — so the other five built a plan with no work in it, which
falls through to `is_remux = True` and a **pure stream copy**: every byte rewritten, the original
recycled to `/media/.recycle`, and the same finding on the far side. Invariant 9 counts that as a
failed attempt, so it happened **twice per file** before `MAX_FIX_ATTEMPTS` gave up.

Measured live before the fix:
- **269 files parked at `fix_attempts` 2** — 240 `image_subtitles_only`, 26
  `multiple_default_audio`, plus a few `very_low_bitrate` / `all_subtitles_forced`.
- **2,733 of the 3,749 hygiene files** had *no* code the planner could act on, i.e. were queued
  to join them.
- **39 `transcode_did_not_fix` events in nine hours**, 33 of them `multiple_default_audio`.
- Compat transcodes were fine throughout (only 3 `incompatible` files at the cap), which is why
  the header still looked healthy — 3.46 TB reclaimed, shrink working. The failure was confined
  to hygiene, and hygiene is most of what the UI lists.

Three separate defects, and the middle one is the embarrassing one:

1. **`multiple_default_audio` was simply omitted.** It sits directly below `no_default_audio` in
   the check and appeared nowhere in the planner, so the remux copied both `default` flags
   through unchanged. Now fixed, choosing **among the tracks already flagged default** (highest
   channel count) rather than promoting one the file never marked — only the ambiguity needs
   settling. Verified end to end against real ffmpeg: finding raised → plan says "set default
   audio" → `-disposition:a:0 default -disposition:a:1 0` → re-check clean.
2. **`all_subtitles_forced` had no fix either**, though it is the same one-line disposition
   mechanism. Now clears the forced flag on every kept subtitle track (skipping dropped ones by
   output index, as the language tagging already did). Also verified end to end.
3. **`image_subtitles_only`, `very_low_bitrate` and `unusual_frame_rate` have no fix and cannot
   have one** — burning in PGS means re-encoding the video *and* permanently removing the
   viewer's ability to switch subtitles off, and the other two are statements about how the
   source was made. `decide` now returns **`flag`** for a warning set containing none of
   `transcode.HYGIENE_FIXABLE`, with the reason "nothing a rewrite can change". One fixable code
   in the set still earns the transcode and the rest ride along — the rewrite is already paid for.

Now **invariant 22**: an action is only offered when there is a fix behind it, and
`test_every_fixable_code_is_one_the_planner_acts_on` asserts `HYGIENE_FIXABLE` and
`apply_hygiene_fixes` cannot drift apart. The shrink ride-along in `remediation.py` had its own
partial copy of the default-audio logic (also missing `multiple_default_audio`); it now calls the
shared helper. 265 tests green.

**Still open, found while diagnosing and NOT fixed here:**

- ⚠️ **The Emby path mapping is malformed in the live settings** and has been all along. The
  single row reads `from: /mnt/user/media/movies`, `to: "/media/movies, /mnt/user/media/tv =
  /media/tv"` — two mappings typed into one `to` field. `not_in_emby` covers **18,338 of 18,405
  files**, so invariant 7 almost never fires and every compat verdict comes from the local codec
  table. This is the same symptom NOTES recorded in August as "the path mapping does not
  resolve"; the cause is now known and it is **data, not code**. Fixing it needs a second mapping
  row for tv, not an edit to the `to` value.
- **`max_actions_per_scan` is now 100000** (was the 50 default) but scans 20–22 each stopped at
  exactly 50, so the raise post-dates them. Expect the next scan to do far more work — worth
  watching rather than assuming.
- The 269 files already at `fix_attempts` 2 will **stay** given up on: nothing resets the counter
  short of a redownload. **28 of them are now genuinely fixable** (`multiple_default_audio` /
  `all_subtitles_forced`) and want their counter cleared by hand before they will be retried.

Measured on the live DB, what the fix changes: **238 hygiene files become genuinely fixable**
(they carry `multiple_default_audio` or `all_subtitles_forced` and nothing the planner already
handled), and **2,495 stop being rewritten twice for nothing** and are flagged honestly instead.
Neither number includes the files that were already being fixed correctly.

## 2026-08-27: Emby answers, but this build never says why

Found while preparing to fix the malformed Emby path mapping recorded above — and it is the
reason that mapping must **not** be corrected as a config-only change.

**The mapping is wrong in a knowable way.** Emby reports every item under `/mnt/user/media/...`
(measured: **19,774 of 19,774**, 19,429 tv + 345 movies, nothing outside it), unfuckarr sees
`/media/...`. The live settings hold one row, `from: /mnt/user/media/movies`,
`to: "/media/movies, /mnt/user/media/tv = /media/tv"` — two mappings typed into a single `to`
field, so movies map to a nonsense prefix and tv does not match at all. The correct answer is a
single row **`/mnt/user/media` → `/media`**, which resolves **160 of 160** sampled library paths
against the live index. Two rows would also work; one is the actual bind mount and cannot drift.

**⚠️ But Emby 4.9.5.0 returns `TranscodeReasons: None` on every refusal.** Measured across a
160-file sample: Emby answered all 160, refused 63, and gave reasons for **zero** of them. Example
— an AVI carrying mpeg4 ASP + mp3, which is genuinely undirectplayable:
`{'SupportsDirectPlay': False, 'SupportsDirectStream': False, 'TranscodeReasons': None}`.

That matters because **invariant 7 skips the local codec table entirely when Emby answers**, and
`transcode.plan` derives `needs_video` / `bad_audio_codec` / `bad_container` from the reasons and
nothing else. No reasons → no codes → `video copy + audio copy` → `is_remux = True` → a stream
copy that cannot clear the verdict, counted as a failed attempt by invariant 9, run twice, then
given up on. **For every incompatible file in the library.** Compat repair works *today* only
because the mapping is broken and Emby never answers at all.

Fixed before touching the mapping: `scanner.check_file` now also runs the local codec table when
Emby refused without reasons (`_verdict_without_reasons`). Invariant 7 is intact — the two only
ever run together when they already agree the file is bad, so they cannot contradict each other.
And `decide` flags rather than transcodes when the *only* compat evidence is a reasonless refusal
the local table could not corroborate: no named defect, no plan, invariant 22.

What the sample says the corrected mapping will do, once this is deployed:

| Emby says | currently `incompatible` (60) | currently `ok` (60) | currently `hygiene` (40) |
|---|---|---|---|
| needs transcode | 53 | 5 | 5 |
| direct play | 7 | 55 | 35 |

So roughly **12% of the incompatible backlog gets cleared** (Emby direct-plays them; ~480 files
stop being transcoded), and **~1,300 files move the other way** — but the ones the local table
cannot corroborate are *flagged*, not rewritten. Expect the `incompatible` count to rise while the
amount of actual transcoding falls.

⚠️ Watch the abort brake on the first scan after the mapping change: files Emby refuses carry an
**error**-severity finding, so they count as failures in the ratio, and `abort_if_failure_ratio_over`
is 0.5.

### Same day, caught on the live box: the guard was reading the wrong list

The first cut of the invariant-22 guards asked whether the *errors* contained anything
actionable. `plan` builds its `codes` from **`result.findings`** — every finding, whatever the
severity — so the guards and the planner were reading two different lists.

Found by rechecking a real file rather than trusting the unit tests: an X-Files Blu-ray remux
that Emby refused without reasons, whose only actionable code was **`mixed_audio_support`** — a
*warning*. The guard saw compat errors of `[no_direct_play]` alone and flagged it, while `plan`
would have re-encoded the audio and fixed it. Under-acting instead of over-acting, but wrong the
same way.

Both guards now call `transcode.plan_has_work(result.findings)`, which is the single answer to
"would a plan built from this do anything" — `COMPAT_ACTIONABLE`, `HYGIENE_FIXABLE`, or a
`no_direct_play` that actually named its reasons. `decide` cannot simply build the plan and look:
it is deliberately a pure function of the result and the policy, with no `MediaInfo` to hand.

**Worth keeping:** the unit tests all passed on the broken version, because every one of them used
an *error*-severity finding. The live recheck is what found it.

## 2026-08-27: deployed — hygiene fix, Emby mapping, counters reset

PRs **#7, #8, #9, #10 merged**; `unfk` rebuilt from `:edge` (`52472a0`) and recreated twice — once
for #7/#9 and again for #10, which the first deploy is what found. Backup at
`/root/unfk-backup-pre-hygiene-2026-08-27/` (config + db + **-wal** + -shm + inspect).

**A shallow clone now lives at `/mnt/user/appdata/.unfk-build`** and `/root/recreate-unfk.sh` names
it in the rebuild recipe. It is on the cache pool deliberately: `/root` is a RAM disk and does not
survive a reboot. Rebuild is `git fetch --depth 1 origin main && git reset --hard origin/main`,
then the usual `docker build -f docker/makemkv/Dockerfile -t unfuckarr-makemkv:edge .`. The
makemkv image's only build-context dependency is `docker/makemkv/makemkvcon-wrapper.sh`.

**Counters:** 28 files at `fix_attempts` 2 whose open findings are now fixable
(`multiple_default_audio` / `all_subtitles_forced`) were reset to 0 with the container **stopped**
— hygiene-at-cap went 269 → 241. Do it stopped: `sqlite3` as root on a live DB leaves `-wal` /
`-shm` owned by root and the app then cannot write. `PRAGMA wal_checkpoint(TRUNCATE)` first, and
`chown nobody:users` after if root touched anything. The remaining 241 are genuinely unfixable and
are now *flagged*, so the counter no longer matters for them.

**Emby mapping corrected** to the single row `/mnt/user/media` → `/media`. `not_in_emby` is gone.

Verified on the live instance after deploy, by rechecking real files with `act=false`:

| file | codes | decision |
|---|---|---|
| AVI / mpeg4 ASP | `no_direct_play`, `bad_container`, `bad_video_codec` | transcode |
| X-Files remux | `no_direct_play`, `mixed_audio_support`, `image_subtitles_only` | transcode |
| The Night Manager 2160p | `multiple_default_audio`, `hdr_not_shrunk` | transcode — "stream metadata needs tidying" |
| 8 Mile Remux-2160p | `image_subtitles_only`, `hdr_not_shrunk` | **flag** — "nothing a rewrite can change" |

Both directions, on real media: what can be fixed is fixed, what cannot is said plainly once.

⚠️ **`policy.max_actions_per_scan` is 100000** — effectively unlimited, and it was 50 until
recently. The next scheduled scan is the first to run under both that and the corrected Emby
mapping, so it is also the first that could act on the ~1,300 files whose compat verdict just
changed. `abort_if_failure_ratio_over` (0.5) is the only remaining brake, and Emby's refusals are
**error**-severity, so they count as failures in that ratio. Watch scan 23.

## 2026-08-27: scan 23, and the bug the hygiene fix uncovered

First scan under the new code and the corrected Emby mapping, fired manually with
`max_actions_per_scan` **temporarily capped at 300** (it is otherwise 100000, and this was the one
run that could not be called back — `/api/scan/stop` does not stop work in flight).

**It behaved.** 8,088 files checked, **the abort brake held** at 8,040 findings — which is invariant
4 earning its keep: a worklist denominator would have read 99% and aborted. The library moved the
way the sample predicted: hygiene **3,750 → 3,296**, incompatible **4,116 → 4,489**, as Emby's
error-severity refusals reached files the local table had called untidy.

The fix visible in production, in a plan string and a flag reason:

```
transcoding  38%  remux, tag languages, set default audio   (Knives Out)
FLAG  Austin Powers (1997) / 8 Mile (2002) Remux-2160p
      nothing a rewrite can change — these describe how the file was made, not how it was muxed
```

**`transcode_did_not_fix`: 0 of the first 11 transcodes, against 44% (39 of 88) before.**

### ⚠️ And then one fired — with an EMPTY findings list

`Licence to Kill (1989) WEBDL-2160p.mkv`, `status: unmeasured`, `findings: []`. The transcode had
cleared everything and was recorded as having fixed nothing.

`_confirm_fixed` tested `result.status in ("ok", "hygiene")`. A transcode output is a **brand new
file**, so `checks/efficiency` has not priced it and the re-check comes back **`unmeasured`** —
which is a state, not a claim (invariant 14). So a successful repair incremented `fix_attempts`,
and two of those write off a file that was never broken.

**It stayed invisible because the hygiene bug was masking it.** `hygiene` was in that allowlist, so
while hygiene-triggered remuxes were failing to clear their findings, their outputs came back
`hygiene` and counted as *success*. Two bugs, each hiding the other, in the same four lines.

Success is now asked of the findings, not of `result.status`: `not result.errors and not
still_open`. `result.errors` still decides the negative, so a genuinely broken replacement fails
whatever its status is called — and a status added later cannot silently reopen this.

**Lesson worth keeping, and it is the same one as August:** the unit tests passed on the broken
version *and* on the version before it. Both of these were found by watching real work on real
media — the first by rechecking a file by hand, this one by watching a scan actually run. The
regression test was checked against the old logic (`assert 1 == 0`) before being trusted.

### Scan 23's final tally, and the deploy that ended it

Cut short at 59 actions by the recreate that deployed PR #12 — the restart is the only thing that
stops a scan (`/api/scan/stop` sets `aborted` but `pool.map` has already submitted every future).
What it managed first:

| | |
|---|---|
| checked | 8,088 / 8,088 |
| transcode_done | **29** |
| transcode_did_not_fix | **1** — and that one was the `unmeasured` false negative, now fixed |
| transcode_failed | 1 — `pcm_bluray` into Matroska, pre-existing, see below |
| shrink_done | 13 (shrink total now 700 files / 3.56 TB) |
| shrink_failed | 1 — the VAAPI `-38` again, source untouched |
| destructive actions | **none** |
| abort brake | held |

So **effectively 0 real did-not-fix out of 29**, against 44% (39 of 88) before the work.

`de18d2d` is live and all four fixes verified inside the running container (`_confirm_fixed`'s
status allowlist gone, `apply_hygiene_fixes`, `plan_has_work`, `_verdict_without_reasons`).

**`Licence to Kill` needs no counter repair** — it sits at `fix_attempts` 1, which still has an
attempt left, and the next scan's re-check will now pass. It was the only file that hit the
`unmeasured` false negative.

⚠️ **`max_actions_per_scan` is still 300**, set by hand for the manual run and NOT put back to
100000. Scan 23's remediation was killed at 59, so a full 300-action pass under the corrected Emby
mapping has still never been observed — and that mapping moved ~1,300 files into `incompatible`,
all of which now queue transcodes. Leave it at 300 for at least one scheduled scan.

### Two pre-existing failures, both chipped rather than fixed here

- **VAAPI `Function not implemented` (-38)** on shrink, ~1/day since at least 08-24, on an entirely
  ordinary file (1080p yuv420p 8-bit H.264 High, 25 fps, stereo) — so not a format edge case.
  ⚠️ NOTES records that same string as the signature of a *different*, already-fixed bug; check the
  built command carries neither `hwaccel_output_format` nor `scale_vaapi` before calling it a
  regression. Leading hypothesis: two VAAPI sessions colliding on `/dev/dri/renderD128` — the
  continuous shrink worker and scan-triggered transcodes both encode, and `transcode.max_concurrent`
  is 1 but may not cover the shrink worker.
- **`pcm_bluray` cannot go into Matroska.** `plan` has `_subtitles_to_drop`/`CONTAINER_SUBTITLES` to
  stop it copying an unmuxable *subtitle* codec, and **no equivalent for audio** — so the remux
  copies it through and ffmpeg refuses to write the header. Measured: **11 files** carry
  `pcm_bluray`. 77 carry some `pcm*`, but `pcm_s16le` (31) and `pcm_s24le` (36) are legal in
  Matroska — do not "fix" those. Audio is not optional the way a subtitle track is, so the answer is
  to force `audio_action="encode"`, not to drop the track.

## 2026-08-27: subtitles — Bazarr, and teaching the check to see sidecars

`image_subtitles_only` was written off as unfixable (invariant 22 flags it rather than remuxing).
That was right about *rewriting* and wrong about the problem: the fix is to **get a text subtitle**,
which is Bazarr's job, not unfuckarr's. Measured across the 2,611 flagged files: **2,564 PGS, 23
VOBSUB, 24 DVB**, and **zero** had a sidecar of any kind.

**unfuckarr's half:** `image_subtitles_only` no longer fires when a text sidecar sits beside the
media. Without this the finding would survive every subtitle Bazarr ever downloads — Emby happily
serves an external `.srt` and never burns in the PGS, so the finding simply is not true any more.
Stem-matched, so one subtitled episode does not clear a season; `.sup` correctly does not count.
Verified against Bazarr's real output names (`.en.srt`, `.en.hi.srt`, `.en.forced.srt`, `.srt`)
with `subfolder: current`, which writes beside the media.

The directory listing is cached **thread-locally** — for throughput, not correctness. A global
cache would answer correctly (the `cached[0] != parent` guard rebuilds on a miss) but two pool
threads in different directories would evict each other on every call. ⚠️ Deliberately **not** an
`lru_cache`: a scan runs for hours and Bazarr writes sidecars while it does, so an entry that
outlived its directory would hide a subtitle that had just arrived.

### ⚠️ Bazarr's config file is NOT the place to change Bazarr's config

`bazarr` (lscr.io/linuxserver/bazarr, host port 6767, appdata `/mnt/user/appdata/bazarr`).
Editing `config/config.yaml` **does not work** — Bazarr rewrites it from its own state on startup,
so a stopped-container edit is silently discarded. Use `POST /api/system/settings` with
form keys like `settings-sonarr-ip`; those persist. The API key is under `auth:` in that file.

**And do not read that file with a regex either.** Keys like `ip`, `port` and `ssl` appear in
several sections, so a first-match regex reports another section's values — that is how these
notes nearly recorded "no providers configured" when four were, and `use_sonarr: false` when it
was true. `GET /api/system/settings` is authoritative.

**What was actually broken:** `radarr.ip` was `https://radarr.<tailnet>.ts.net` — the Address
field takes a **hostname**, and Bazarr builds `{scheme}://{ip}:{port}`, so it dialled
`https://https://radarr...:7878`. Both services were also pointed at tailnet hostnames with the
app's own port, and those names are fronted by `tailscale serve` on **443** —
`https://sonarr.<tailnet>.ts.net:8989` answers nothing. Bazarr is on the same Docker host, so it
now uses `sonarr:8989` / `radarr:7878`, ssl off. (Unraid's default bridge *does* resolve container
names — worth knowing, it is not true of a stock Docker bridge.)

**Two API traps, both of which return success while doing nothing:**
- A language profile injected after startup must carry **`audio_only_include`**. `database.py`'s
  migration adds it at boot, so a profile created through the API never gets it, and the subtitle
  indexer then throws `'audio_only_include'` on every assignment — HTTP 500.
- `POST /api/series` takes **`seriesid` and `profileid` as parallel lists**, one profile id per
  series id (movies: `radarrid`). Sending `id=` plus a single `profileid` parses to two empty
  lists, and the loop does nothing — **HTTP 204, zero rows changed**.

Live config: English profile on all 660 items, `ignore_pgs_subs` and `ignore_vobsub_subs` true
(this is what stops Bazarr counting the PGS track as "has subtitles" and skipping the file).
⚠️ There is **no `ignore_dvb_subs`**, so the 24 DVB files stay flagged whatever Bazarr does.

### CORRECTION, same day: both of my cautions above were wrong

**"Wanted is 692 and the gap is unexplained"** — it was simply a partially-completed index. Once
`series_full_scan_subtitles` finished, episodes wanted went to **5,759**. Nothing was suppressing
anything. Do not read a wanted count while an index task is still running.

**"OpenSubtitles' free tier means this drips over weeks"** — wrong, and wrong because I reasoned
from one provider instead of looking at which one was actually serving. Measured over one
afternoon: **2,365 episode subtitles downloaded, and 500 of 500 sampled came from `gestdown`**.

⚠️ **The TV/film asymmetry is structural, not a fault, and it is the thing to understand here:**

| provider | covers | practical yield on this library |
|---|---|---|
| `gestdown` (Addic7ed) | **TV only** | effectively unlimited — 2,365 in an afternoon |
| `yifysubtitles` | **films only** | indexed by *YIFY releases*; this library is Bluray Remux / WEBDL, so it rarely matches |
| `opensubtitlescom` | both | the rate-limited one |
| `subsource` | both | matched little |

So TV clears fast and films crawl: **2,365 episodes against 19 films**. Not fixable by
configuration. Films need either an OpenSubtitles.com VIP account (~1,000/day instead of a
handful) or another film-capable provider. Keep it in proportion — films are 343 files of 18,400
and only 174 still want subtitles.

### What it actually achieved, measured

**706 files cleared in a single scan** — `image_subtitles_only` went **2,611 → 1,905** with
nothing rewritten, nothing transcoded and nothing recycled. The finding stopped being true.

⚠️ **A finding only re-evaluates when the file is re-checked.** Subtitles that land *during* a
scan clear on the **next** one, not the running one — so `image_subtitles_only` sitting still
mid-scan is expected, not stalled. At the time of writing **245 of the 1,905 still-open ones
already have a sidecar on disk** and are waiting for the next pass.

## 2026-09-03: the download queue, and the three good files Cleanuparr was about to bin

**New: `unfuckarr/intake.py`.** Watches the Sonarr/Radarr *queue* for downloads that finished and
that the *arr will not import. Deliberately narrow — no stalled, slow or metadata-stuck handling.

**Why narrow.** Cleanuparr is already running on lilnasx (container up 7 days, queue cleaner
enabled on a 30-minute cron, pointed at Sonarr 4.0 / Radarr / Lidarr and qbt), with stall (3
strikes, reset-on-progress), slow (3 strikes, 500 KB floor) and downloading-metadata (3 strikes)
rules all on. Duplicating those would put two tools on one queue, and the race is not theoretical:
the loser's `DELETE` hits a queue id that no longer exists, or it blocklists the *replacement* the
winner's re-search just grabbed. Allan chose "only what Cleanuparr misses" when asked.

**What it misses, and why it misses it.** `failed_import_max_strikes` is 0 in
`queue_cleaner_configs` and `-1` in `arr_configs` — but Cleanuparr is *still recording*
`failedimport` strikes. At 17:30 and 18:00 that day it struck three items that were
**complete, healthy 41-minute episodes**: `Trains.That.Changed.The.World` S01E01/E02/E04,
1.34–2.00 GB, h264 in mkv, 2437–2526 s, all opening cleanly. Their block was Sonarr saying

> Found matching series via grab history, but release was matched to series by ID. Automatic
> import is not possible. See the FAQ for details.

which is a request for a *manual import*, not a complaint about the file. A third strike would
have deleted ~5 GB of good media and blocklisted three clean releases. **That is the gap**: every
tool in this space tells "bad release" from "the *arr cannot place a good release" by matching the
status message, and that is a guess that is wrong in the expensive direction.

**So: only the files can condemn a release** (now invariant 23). `triage` is pure and has no route
to `bad_release` at all — it decides only whether the files are worth opening. `inspect` opens
them, and it is the only thing that can condemn one. Every path that cannot see the files ends in
`unrecognised`: flag, act on nothing. Verified twice against the live queue from a throwaway
container (`docker run --rm -v /mnt/user/media:/media:ro -v /tmp/uf-new:/app-new:ro --entrypoint
python unfuckarr-makemkv:edge`): once through the normal path, and once with the message table
bypassed so **only** file evidence decided. All three came back `manual` both ways.

### Traps found writing it

- **A metadata-stuck torrent reports `size: 0` AND `sizeleft: 0`.** Any `1 - sizeleft/size`
  progress figure divides by zero or reads as 100% complete. Seen live on three qbt torrents.
- **Sonarr puts a season pack's *total* size on every episode's queue record.** So judging
  completeness by the largest single file makes every episode of a twenty-part pack 5% of "its"
  release — the first version of `looks_like_sample` condemned all twenty. Fixed by measuring
  every video in the directory, and leaving `looks_like_sample` to do names only.
- **An empty directory where the *arr recorded gigabytes is a path problem, not a bad release.**
  Between "the release evaporated" and "the mapping lands somewhere that merely exists", the
  second is far likelier — and this instance already has form (the Emby mapping hid 17,569 of
  17,715 files). It returns `unrecognised`.
- **An unreachable *arr must not read as an empty *arr.** `_mark_gone` only retires items from
  sources that actually answered; otherwise an outage loses `blocked_since` on every item and
  restarts every timer on reconnection.
- **`blocked_since` is keyed on the download client's id, not the queue row's.** The *arr
  renumbers its queue on restart.

### What is NOT verified

**No removal has ever run against a real queue.** `remove_from_queue` is exercised only against an
httpx mock; the `fix` action is assumed. No `bad_release` has been produced from live data either
— the queue held none that day. Every `ARR_SIDE_MARKERS` entry except the by-ID match is from
documentation rather than the wire.

### Deploy note

`intake` needs a **path mapping** on the *arr: it reports `outputPath` as SABnzbd/qbt see it
(`/downloads/...`). On lilnasx the downloads are at `/mnt/user/media/downloads/complete`, already
inside the `/mnt/user/media → /media` bind, so the mapping is
`/downloads` → `/media/downloads/complete` and **no new volume is needed**. Without it every
blocked download reads as `unrecognised`.

Ships `enabled: true, action: "flag"` — it classifies and touches nothing until told otherwise.

### Incidental, worth fixing

`/mnt/user/appdata/Cleanuparr/cleanuparr.db` holds the qBittorrent **username and password in
plaintext** in `download_clients`, and appdata is world-readable (`drwxrwxrwx` on the parent).

## 2026-09-03: intake DEPLOYED, and the lock bug the deploy found

**PRs #16 and #17 merged; `unfk` rebuilt from `:edge` (`3e8930b`) and recreated twice.** Backup at
`/root/unfk-backup-pre-intake-2026-09-03/` (config + db + **-wal** + -shm + inspect), plus
`unfuckarr.db.pre-3e8930b` before the second recreate. Previous image kept as
**`unfuckarr-makemkv:rollback-2026-08-27`** — rollback is `docker tag` it back to
`unfuckarr-makemkv:edge` and re-run `/root/recreate-unfk.sh`.

**Live settings:** `intake.enabled=true`, **`action="flag"`** (classifies, removes nothing),
`poll_minutes=10`, `min_blocked_minutes=30`. Path mappings added to **both** *arrs:
`/downloads` → `/media/downloads/complete`. That works because the downloads already live inside
the existing `/mnt/user/media → /media` bind — no new volume. Container confirmed to see 2,413
entries there.

**The deploy found a real bug, and it was not in the new code.** The first live `intake` pass
fetched the queue, classified it, wrote its verdicts — then died on the *last* statement of the
pass, the activity-log line describing what it had just done: `database is locked`, HTTP 500,
result discarded. Cause: a scan starting up holds the write lock while `sync_inventory` rewrites
the whole library (18,440 rows), so a write arriving in that window waits out `busy_timeout` and
raises. Two fixes in #17 — `db.ex` now **rolls back** (a failed statement was leaving Python's
implicit transaction open on that thread's connection, and FastAPI reuses worker threads, so one
transient lock error poisoned every later request landing on it), and `run_pass` no longer throws
away a completed pass because its summary line could not be written.

**Diagnostic lesson, worth more than the fix.** The first theory was a dangling `q1` cursor
holding a read transaction — which *does* produce an instant `database is locked` with the busy
handler bypassed, and I "confirmed" it with a repro that held the cursor in a variable.
`db.q1` is `connect().execute(...).fetchone()`, whose cursor is a temporary CPython frees at
once, so it was never exposed. What caught it: the regression tests written for that theory
**passed on the unfixed code**. A regression test that does not fail without the fix has not
reproduced anything. Reproduce against the actual helper, not a paraphrase of it.

Measured while chasing it: `busy_timeout` **is** honoured — against a held `BEGIN EXCLUSIVE` a
write fails after exactly the timeout. So a *fast* `database is locked` is not plain contention.

**Still not fixed:** `sync_inventory` should commit in batches instead of holding the write lock
across the whole library. That window is the root cause and it recurs on every scan start.

**Interrupting scans is cheap and the reconciler earns its keep.** Two restarts killed two
in-flight transcodes; startup removed **28 abandoned outputs totalling 9.26 GB** and marked 2
interrupted jobs failed.

**Not yet exercised live:** the queue was empty by the time everything was deployed (the three
`importBlocked` Trains episodes imported on their own), so no `bad_release` and no removal has
run against a real queue. `action` stays `flag` until a week of verdicts has been read.

## 2026-09-07: the 18-hour Xena shrink — Mesa spins on closed-caption SEIs

Xena S06E19 (1080p WEB-DL, 44 min, 1.37 GB) sat at 22% after 4.7 h with an ETA of 16 h. The
ETA was honest: the encode ran at **0.7 fps**. Not the box (load 9 on 24 cores, Emby idle), not
the GPU (VCN engine at 0.1% via `drm-engine-enc`, fence ring advancing twice a second), not the
governor (inert, correctly). The `enc0:0:hevc_vaapi` thread was at 100% of one core inside
`libgallium-25.3.3.so`; `eu-stack` on lilnasx plus `llvm-nm` on the library put every sample in
`vlVaHandleVAEncPackedHeaderDataBufferTypeHEVC`, Mesa's parser for the packed headers ffmpeg
hands the driver each frame.

**Cause.** The Xena WEB-DLs carry EIA-608 captions in an SEI on every frame. ffmpeg's h264
decoder lifts that onto each frame as A/53 side data and `hevc_vaapi` (default
`-sei hdr+a53_cc`) re-emits it as an 80-byte packed SEI per frame — visible in `-v trace` as a
"Packed header buffer (4)" the caption-free files never show. Mesa's `parseEncSeiH265` then
spins ~0.7 s on each one.

| test on lilnasx, unfuckarr's exact command | speed |
|---|---|
| Young Sheldon S06E22 remux | 15.3x |
| Xena S06E19 | 0.028x |
| Xena S06E18 | 0.026x |
| Xena S06E19 with `-hwaccel vaapi` decode | 0.023x |
| Xena S06E19, software x265 ultrafast | 5.8x |
| **Xena S06E19 with `-sei hdr`** | **19.1x** |

**Fix.** `video_encode_args` now passes `-sei hdr` to `hevc_vaapi` and `-sei -a53_cc` to
`h264_vaapi`. The embedded captions are the only loss; the files this bites have a text subtitle
track beside them. Software encoders are untouched. Regression test
`test_vaapi_never_reemits_closed_captions`. No upstream Mesa report found. Shrinkray runs the
same ffmpeg build on the same GPU and is exposed to the same thing.

**Why nothing caught it.** The stall detector keys off *any* progress line and `out_time` kept
advancing, so a crawl is not a stall. The quality search before the encode took 1.5 h for the
same reason (15 sample encodes at 0.7 fps) and nothing times a search. Worth a ceiling on
sample-encode speed one day: a 15 s sample that takes over a minute on a GPU is a symptom.

## 2026-09-08: progress froze at 1.5%, and the stall detector had never been able to fire

"Pirates of the Caribbean - On Stranger Tides (2011)" (20 streams, a UHD remux) sat at **1.5%
with a 47,000 s ETA** while ffmpeg was 86% through the file. `out_time_ms` in the `-progress`
output was stuck at 121,997,000. **ffmpeg 8's `out_time` is the *minimum* last-muxed timestamp
across all output streams** (7.x reported the maximum); PGS stream 18 has 2 packets in the first
300 s, so the counter stops at the last forced subtitle and stays there. `-sn` makes it advance;
the `-fflags` are irrelevant. Every BD/UHD remux with a sparse forced-subtitle track does this.

**Fix.** `transcode.run` no longer derives progress from `out_time`. It reads the kernel's read
position on the source — `/proc/<pid>/fdinfo/<fd>` for the fd whose `readlink` is the source
path — over the source size. Works for a remux and an encode alike, costs one small file read a
second, needs nothing from ffmpeg. `out_time` is only the fallback where `/proc` is absent (a
Mac). `SourcePosition` in `transcode.py`; the two call sites pass `source=path`, and the default
is the argument after `-i`, which for a disc image is a `bluray:` URL and so would not match.

**The second bug was worse and older.** The stall check sat inside `if not line:` after a
blocking `readline()`, which returns `''` only at EOF. A hung ffmpeg never trips it; a live one
printing a frozen counter every `-stats_period` looked healthy. `cancel` had the same blind
spot. The loop now ticks on a timer (stdout through a reader thread and a queue with a
`poll_interval`) and **the stall clock resets only when the read position moves** — or, without
`/proc`, when `out_time` moves. Lines arriving is not progress. The 2026-09-07 note that "the
stall detector keys off any progress line" described what was intended, not what ran.

Tests in `tests/test_transcode_run.py`, none needing ffmpeg: a Python child prints the stuck
counter and writes its own fake `/proc/<pid>/{fd,fdinfo}` tree, standing in for the kernel.

## 2026-09-14: the scan that read 100% for six days, and a stop that now stops

Reported as "scan progress gets stuck on completion and does not release, so a new scan cannot
be triggered, and there is no way to stop/cancel/restart one". All three were true, and none of
them was a hang.

**What the live instance was doing.** Scan 30 (`scheduled`, started 2026-09-07 14:51, thirty
seconds after a recreate) read `7,533 of 7,533 checked` with the bar full — and was still
running on the 13th, at **495 actions**, applying a transcode every 5–15 minutes and sharing
the single transcode slot with the continuous shrink worker (its next job sat `queued` behind a
shrink). The probes had finished on day one; everything since was the *repairing* pass, which
runs on the scan thread, one job at a time, for as long as the pending list takes —
`max_actions_per_scan` is 10,000 and the pending list was thousands long, so weeks. Nothing on
the dashboard described that pass: `checked/total` was the only figure, `current` was the last
file *probed*, and the `scan` task still said `probing 7530/7533`. The scan lock is held for the
whole of it, so `Scan now` was refused and the 24-hour schedule was skipped every tick. Every
scan since Aug 26 (23–30) had `finished NULL` and zeroed counters — each killed by a deploy
restart before its repairs ended — so `last_scan_finished` read Aug 26, every restart found the
schedule overdue, and started a new week-long scan thirty seconds in. Pausing (tried at 15:07)
does not touch a running scan either.

**The August note blaming `pool.map` was wrong.** Measured on CPython 3.14: breaking out of
`for … in pool.map(…)` cancels the queued futures (6 of 50 ran, `with` exited in 0.6 s) — the
map generator's `finally` does it when the iterator is dropped. The stop check has been in the
probe loop since 1.0.0. What actually happened on Aug 27 was a stop *during repairing*: the
loop checks `_stop` only between jobs, never reaches the job under way, and a job waiting for
the transcode slot behind the shrink worker's encode blocks on the semaphore for the length of
that encode before it can even look at a cancel event. So a stop appeared to do nothing, and a
restart really was the only thing that ended it. Reproduce against the actual helper — the same
lesson as the `q1` cursor theory.

**Found while wiring the stop in, and worse than the complaint:** `_transcode`'s failure path
falls through to `_redownload_row` when a *repair* fails and `corrupt_action` is `redownload`,
and a cancelled run took that path too. A scan stopped mid-remux would have deleted and
re-searched the file being repaired. `test_a_cancelled_repair_is_not_a_failed_repair` pins it;
it fails on the old code with the file gone and a recycle row.

**What changed** (`claude/scan-stop-and-phases`):

- `ScanProgress` gained `phase` (`enumerating | checking | repairing | finishing`), `pending`,
  `position`, `phase_started` and `stopping`. The dashboard draws the two passes as two
  different things — *Repairing — 1,204 of 3,812 files with something to do · about 3 weeks
  left at this rate* — with the job in flight beneath, and the `scan` task is cleared when the
  checking pass ends.
- `Scanner.request_stop` sets the in-flight job's cancel event (the scanner makes one per
  repair and hands it to `Remediator.apply(…, cancel=)`), and the loop re-checks `_stop` after
  the event is in place so a stop cannot land in the gap. `Remediator._slot` polls the
  semaphore against the event instead of blocking on it. The probe pool is explicit
  `submit` + `shutdown(cancel_futures=True)` rather than a contract inferred from garbage
  collection. A stop in either pass records `stopped by user` and logs `scan_stopped` with
  where it got to; the old repairing-pass stop logged `scan_finished`.
- A cancelled transcode is `cancelled`, not `failed`: no attempt counted, no redownload.
- **Stop scan** / **Restart** on the dashboard, and the header button reads *Stop scan* while
  a scan runs and *Stopping…* while it stops. `POST /api/scan/restart` stops and starts the
  moment the lock is free; a plain stop arriving in between withdraws the restart.
- Scans with `finished NULL` are closed at startup as `interrupted by a restart`, before the
  schedule is restored — so **the next scheduled scan after a restart that killed one is a
  full interval later, not thirty seconds in**. `scan_at_startup` is the switch for that.

**Verified on the running app** (a scratch library of ffmpeg-rendered AVIs, an `ffmpeg` shim
that sleeps 25 s on transcode outputs only): the repairing panel and the job beneath it agree;
Stop shows *Stopping* at once and lets go in ~4 s with the job `cancelled`, the source intact,
no temp output and nothing recycled; Restart cancels and has a fresh scan repairing six seconds
later; a restart of the server mid-repair closes the scan as interrupted; a scan left alone
finishes with `aborted NULL`. First attempt tripped the abort brake — five of six demo files are
"broken", which is exactly what an unmounted array looks like — and that is invariant 4 doing
its job, not a bug in the demo.

**Still structural, not done here:** the repairs are a *phase of the scan*, so a scan holds the
library for as long as its backlog takes and the schedule means nothing while it does. The real
shape is the shrink worker's — a persisted queue of decisions drained by a worker, with the scan
reduced to the checking pass and the brakes evaluated when the queue is built. Until then, the
figures are honest and the stop works; the lock is still held for the duration.

**Deploy note:** the live scan 30 will be closed as `interrupted by a restart` by the recreate,
`last_scan_finished` becomes the recreate time, and the next scheduled scan is 24 h later. Press
*Scan now* to start the first one under the new code and watch the repairing figures — the
pending count is the number nobody has seen yet.

## 2026-09-14: deployed — scan phases and stop, and the image that was never recreated

PR **#23 merged** (`de62cad`), `:edge` published; `unfk` rebuilt from it and recreated at 17:36.
Backup at **`/mnt/user/appdata/.unfk-backups/pre-scanstop-2026-09-14/`** — on the cache pool this
time, not `/root`, which is a RAM disk and has quietly held every previous backup. It is an
online `sqlite3` `.backup()` taken from inside the container as uid 99 rather than a copy of the
live db + wal + shm, so it is consistent by construction (`integrity_check ok`, 18,547 files).
Rollback tag **`unfuckarr-makemkv:rollback-2026-09-14`** = the image that was actually running.

**⚠️ The 2026-09-08 image was built and never deployed.** `unfk` had been running the image
started 09-07 13:50Z (`be584e4c92f5`, since re-tagged `rollback-2026-09-08`) while
`unfuckarr-makemkv:edge` pointed at the 09-08 build (`0a0dcca3f82b`, PR #22's read-position
progress and the stall detector that can fire). Checked with
`docker exec unfk python -c "import unfuckarr.transcode as t; print(hasattr(t, 'SourcePosition'))"`
→ `False`. So the 09-08 notes above describe code that reached the box today, not on the 8th.
`docker ps` shows an image *ID* rather than a tag when the tag has moved on; that is the tell.
Check the running container's code, not the tag, before believing a deploy happened.

**What the first start under the new code did:** `scans_reconciled` closed **19** open scan rows
(1–7, 10, 11, 13, 14, 23–30 — it was never eight), `jobs_reconciled` failed 4 interrupted jobs,
and the leftover sweep removed 190 `*.unfuckarr*` files totalling 1.47 GB — all Emby artwork
and `.nfo` sidecars written against earlier temp outputs, not media. One survivor:
`The Hunger Games (2012)/…BR-DISK.unfuckarr.convert/` is an **empty, root-owned** directory from
the 08-24 hand-run conversion; harmless. `last_scan_finished` is now 17:36 on the 14th and the
next scheduled scan is 17:36 on the 15th — the schedule change from #23, working as intended.
The shrink worker resumed within the minute. Services green; recycle bin on `/media/.recycle`,
writable.

**Nothing has been scanned under the new code yet.** The first scan — manual, or the scheduled
one tomorrow — is the one to watch: `max_actions_per_scan` is still 10,000, so the repairing
pass will again run for weeks, but this time it will say so, and it can be stopped.

## 2026-10-12: "Emby did not say why" on 3,348 files, and three reasons none of them moved

Reported as files sitting at *Emby would transcode this: Emby did not say why* and never being
resolved. The tag itself is innocent — Emby 4.9.5 gives no `TranscodeReasons` on any refusal
(2026-08-27), so it is on **every** incompatible file, 3,348 of 3,348. What kept them there was
three separate things, all measured on the live box (read-only: the API, the DB opened
`mode=ro` as the app user, and the two September backups through a throwaway container).

**1. A full disk wrote off 3,815 files in a day.** 3,254 of the incompatible files sat at
`fix_attempts` 2, and their mtimes were months or years old — nothing had ever replaced them. The
22 September backup's activity log holds 2,403 `transcode_failed` events between 09-21 18:07 and
09-22 18:23, every one `Error opening output …: No space left on device`. Scan 32 started 4,059
repairs and finished in **20 minutes**; scan 33 did the same in **8**. Each instant failure
counted, so two scans took everything from 0 to 2. Comparing against the 09-14 backup: **3,032
incompatible and 783 hygiene files had 0 attempts on 09-14, are byte-identical today, and are at
2.** Every scan since refused them — the ~4,040 nightly "actions" were all flags.
`free_space_ok` could not have caught it: `disk_usage` on `/media` (shfs) reports 32 TB free across
the array, but the `media` share is `shareUseCache="yes"` and new files land on the 7.3 TB NVMe
pool first. Re-running a capped file's exact ffmpeg command on 10-12 worked (DTS → 6-channel AAC,
video copied), so nothing about the files was wrong.

**2. Emby opens a file on its default audio track.** 480 more files carried only
`mixed_audio_support` — a DTS or PCM default with a playable AC3 track beside it — and the local
check's comment said "one playable track is enough: Emby picks it". It does not. Battlestar
Galactica S01E01 (DTS 5.1 default, AC3 2.0): `PlaybackInfo` refuses; the same call with
`AudioStreamIndex` on the AC3 says `SupportsDirectPlay: True`. Con Air (PCM default, five AC3)
the same. `plan` only re-encoded audio when *nothing* was playable, so the plan for every one of
these was a stream copy.

**3. That stream copy looped through the watch folder.** `_confirm_fixed` re-checks without
Emby, so the unchanged copy read as a fix (no counter, `files_fixed` bumped). The swap looks like
an arrival; the arrival check asks Emby, gets the same *no*, and goes again. Since 10-07 (as far
back as the 5,000-row activity log reaches): **~15 TB rewritten across 20 films** — Blade II
162 times, a 53 GB Starship Troopers 84, a 58 GB Fast & Furious 68 — each pass recycling the
original, all of it written to the cache SSD. Whether this is what filled the pool on 09-21 is
not proven; it is the obvious suspect.

A tail of 8 Dark Angel episodes is refused for a default+forced DVDSUB subtitle (direct play with
subtitles off) — not handled here. 84 uncapped files are disc images waiting for the 2-a-night
conversion cap.

### What changed (`claude/default-audio`)

- `transcode.out_of_space` + `Remediator._out_of_space`: ENOSPC/EDQUOT is logged `no_space`,
  counted against nothing (transcode, shrink or convert), and returns `halt`;
  `Scanner._remediate` stops the pass (`repairs_halted`) and the shrink worker backs off 30 min.
  Invariant 26.
- `compat.default_audio_unplayable` (error) replaces the bad half of `mixed_audio_support`, which
  is now information only and out of `COMPAT_ACTIONABLE`. `_fix_default_audio` promotes a
  stand-in (same language, not commentary/description, channels ≥ min(default, 6)) or adds an AC3
  5.1 copy of the default at 640k as output audio 0 and keeps the original — Allan chose this
  hybrid over always-promote (Battlestar would go stereo) and always-add. Invariant 27.
- **A file with no playable audio takes the same path.** About 1,900 of the files the reset
  releases are DTS-only, and `bad_audio_codec` used to re-encode every track to the configured
  AAC at **192k** — six channels at a stereo bitrate, with the DTS discarded. Asked before the
  reset, Allan chose the hybrid here too: an AC3 5.1 640k default in front, originals kept. Only
  an MP4 target (which cannot carry DTS/TrueHD) still re-encodes everything.
- `transcode.changes_nothing`: `_transcode` refuses a non-repair plan that would write the file
  back unchanged and logs `transcode_no_op` as a **warning**. Seeing one means `decide` and `plan`
  disagree again.
- 17 new tests, each confirmed to fail on the old source first. One existing test pinned the bug
  (`mixed_audio_support` earning a transcode) and now uses `unusual_pixel_format` for the same
  point — a warning-severity code that `plan` really does act on.

### Deployed 2026-10-13, and the counters put back

`unfk` runs **`5a935be`** (v1.3.0) since 00:46. Backup at
`/mnt/user/appdata/.unfk-backups/pre-default-audio-2026-10-12/` (online `.backup()` as uid 99,
`integrity_check ok`, 18,789 files, + config + inspect). Rollback tag
**`unfuckarr-makemkv:rollback-2026-10-12`** = the image that was running (`7a88cdfdad7c`).

**⚠️ The rebuild recipe is broken: the MakeMKV PPA has moved to 2.0.0.** `docker build -f
docker/makemkv/Dockerfile` fails with `Version '1.18.4-1~noble' for 'makemkv-bin' was not found`
— `~heyarje/makemkv-beta` carries only `2.0.0-1~noble` now and keeps no old versions. A major
version under disc conversion is not something to slip in with an unrelated fix, so the deployed
`unfuckarr-makemkv:edge` (`1a04e237107b`) is an **overlay**: `FROM rollback-2026-10-12`,
`COPY unfuckarr/ /app/unfuckarr/`, plus the `import unfuckarr.api` check. That is exact for this
change — between `61b00de` and `5a935be` only the Python package changed (no `web/`,
requirements, entrypoint or base-image change) — and it keeps MakeMKV 1.18.4. Labelled
`com.stoatworks.overlay-of=rollback-2026-10-12`. **The next real rebuild has to bump
`MAKEMKV_VERSION` and verify a conversion first.** → **It cannot: 2.0.0 segfaults on every
Blu-ray image.** See the next section; the overlay is now `docker/makemkv/Dockerfile.overlay`.

**Counters.** With the container stopped, as uid 99 from a throwaway container:

- **3,816** reset (3,032 incompatible, 783 hygiene, 1 ok): 0 attempts in the 09-14 backup and
  byte-identical (size + mtime) since. List in `/config/reset-2026-10-12.json`.
- **210** more (`/config/reset-2026-10-13.json`), found when Battlestar S01E01 was still refused
  at the cap: 0 on 09-14, 2 on 09-22, unchanged since — they *had* changed in between (shrunk, or
  no-op-remuxed in scan 31), which the first rule excluded. 206 of them are DTS/TrueHD defaults
  beside AC3, the very files the old planner could only copy, and that copy never counted an
  attempt — so the two attempts can only be the full-disk scans.
- Left capped on purpose: 12 incompatible (10 `.ts` capped since August, 2 changed since 09-22),
  64 hygiene (most capped since August), 102 ok.

Both resets logged as `fix_attempts_reset` in the activity log.

**Startup** removed **230 abandoned outputs, 94.8 GB** — the loop's half-written copies — and
failed 13 interrupted jobs.

**Verified on real media, through the app.** Before the swap, from a throwaway container on the
new image with `/media` read-only, 30 s of each real plan into `/tmp`: Battlestar S01E01 → AC3 5.1
added as default, DTS-HD MA and the director's commentary kept (the AC3 2.0 *was* the
commentary); Con Air → English AC3 5.1 promoted, PCM kept; X-Files S09E01 (DTS only) → AC3 5.1
added, DTS kept; Blade II → English AC3 5.1 promoted. No compat errors left on any output. After
the swap, `POST /api/files/recheck?act=true` on Battlestar S01E01: `add ac3 5.1 as the default
audio`, confirmed fixed, `fix_attempts` 0 — and after an item refresh **Emby's `PlaybackInfo`
says `SupportsDirectPlay: True`** with the unfuckarr profile, on the file it refused an hour
earlier.

Not yet seen: the watcher's arrival check on that swapped file. It was queued behind a Scott
Pilgrim shrink search holding the arrival pool (`_watch_pool` is a semaphore of 2 shared with
whatever the arrivals go on to do), which is old behaviour. Expect `arrival_checked … "action":
"none"`; a `transcode_no_op` warning anywhere means `decide` and `plan` disagree again. The
first scheduled scan under all of this is **18:01 on 10-13**, with ~4,000 released files — about
1,900 of them audio-only adds, 667 of them AVI → HEVC VAAPI encodes. It will run for days.

## 2026-10-13: MakeMKV 2.0.0 cannot open a Blu-ray image — the bump that was not made

The job was "bump `MAKEMKV_VERSION` to whatever the PPA has, check the parser against it, verify
a conversion, merge". The verification failed at the first disc, so **the pin was not bumped**.
What was found instead, all measured on lilnasx from throwaway containers with `/media`
mounted read-only (`unfk`, its config and the library were not touched):

**The PPA.** `~heyarje/makemkv-beta` carries only `2.0.0-1~noble` (amd64 + arm64, published
09-26). The 1.18.4 noble publications were superseded on 09-27 and Launchpad has **already
purged their files** (`binaryFileUrls` is empty) — so there is no 1.18.4 for noble anywhere
except the local images on lilnasx. **Keep `unfuckarr-makemkv:rollback-2026-10-12`** (and the
older rollback tags): they are now the only copies. www.makemkv.com is up again and lists
2.0.0 (20.9.2026) as current, with 1.18.4 still under `/download/old/`.

**2.0.0 builds, and segfaults on every image.** `docker build --build-arg
MAKEMKV_VERSION=2.0.0-1~noble` → `unfuckarr-makemkv:makemkv2-test` (`c3505691f10b`) is clean,
and `info disc:9999` is line-for-line the shape 1.18.4 prints (`MSG:1005` banner,
`MakeMKV v2.0.0 linux(x64-release)`, 5074, 5042, 16× `DRV`, 5010, `TCOUNT:0`). But
`info iso:` on Mortal Kombat: Annihilation and Jurassic World Rebirth exits **139** after
`MSG:3007 Using direct disc access mode` and `MSG:3305 AACS directory not present, assuming
unencrypted disc`; the kernel logs `segfault at 0 … error 4 in makemkvcon[5a6422,…]` — a NULL
read in makemkvcon itself, same offset every run. Same through the real entrypoint (uid 99
*with* a passwd entry), as root, with `LD_LIBRARY_PATH` cleared, with 1.18.4's downloaded SDF
copied in, and in a **bare `ubuntu:24.04`** with only the PPA — so it is not this image.
1.18.4 with the same key reads both in 3–5 s (`TCOUNT:3`, 436 lines; 6,357 lines). Upstream
has the identical report, same last two messages:
[flathub/com.makemkv.MakeMKV#123](https://github.com/flathub/com.makemkv.MakeMKV/issues/123),
open since 10-04, no response.

So the parser check could only cover what 2.0.0 emits before it dies — the banner, the `MSG`
record shape and `DRV` — and those are unchanged. **No CINFO/TINFO has ever been seen from
2.0**; the attribute ids remain verified on 1.18.4 only. Re-check them the day a 2.0.x opens an
image.

**What deploying 2.0.0 would have done**, which is the part worth fixing regardless: a crash
printed no TINFO, `titles` raised "no titles reported", and `_convert` wrote **`convert_skipped`
permanently** — two discs a scan, for a bug in the tool. `makemkv.available` would not have
caught it (2.0.0 answers `disc:9999` normally). Fixed: `makemkv.Crashed` (an `Unavailable`)
for a signal death, negative or 128+N through a shim, from `available`, `titles` and `rip`;
the rip handler now lets an `Unavailable` through before it counts the disc's one attempt —
which also means a key lapsing mid-copy no longer spends it. Verified against the real crash:
unfuckarr's own `check_file` → `decide` → `apply` in the 2.0.0 container gave `makemkv_unavailable:
makemkvcon crashed (SIGSEGV) after: AACS directory not present…`, `convert_skipped` NULL,
`convert_attempts` 0.

**Live conversions were already stopped, by the key — and the wrapper could not see it.** The
live `settings.conf` has had **no `app_Key` line since 10-05 13:05**: MakeMKV removed the expired
key itself and rewrote the file — which made it look *freshly written* to the wrapper's
`find -mtime +7`, so nothing would refetch until the file was 8 days old (~10-13 13:05). 1.18.4
still converted Fast & Furious keyless on 10-08; by today `docker exec … /usr/bin/makemkvcon`
answers `MSG:5021 This application version is too old`. With the forum's key the same 1.18.4
reads discs normally. Reproduced from a copy of the live file: old wrapper → no fetch → 5021.
Fixed: the wrapper refetches whenever the file has no `app_Key`. The **unfixed live wrapper
should heal itself at ~13:05 today**, before the 18:01 scan, if the forum fetch works.

**Then something else stops them anyway** — fixed since, in "two refused discs had been spending
the whole conversion cap" below: the two conversion slots per scan have gone to **F9 and The Blues Brothers** every night since 10-09.
Both carry `convert_attempts=1` and `_convert` refuses them, but the scanner spends the slot
before it asks (`convert_cap_reached` against Jurassic World Rebirth on 10-08…10-12). Same
trap invariant 25 fixed for `research`. And the Fast & Furious `convert_done` logged
`"saved": -58232878315`: the image's row had no size, so the conversion took 58 GB *off*
`bytes_saved` — fixed in "every disc that arrived was counted as minus the whole film" below.

**What did pass: a full conversion on 1.18.4, from the live key state.** What an overlay rebuild
would ship (rollback-2026-10-12's MakeMKV + this branch's code and wrapper), started
from a copy of the live keyless `settings.conf`, ran unfuckarr's own `check_file` → `decide` →
`Remediator.apply` on **Jurassic World Rebirth** — the disc the live scanner reaches next —
bind-mounted read-only into a scratch folder, `keep_disc_image` on. The wrapper fetched a key on
the first call; MakeMKV listed **77 titles**; `select` took title 0, **8020 s, 20 chapters**;
the whole apply, feature and extras, took **1,307 s** (≈ 80 MB/s off the array, sharing it
with the live shrink worker).
Output **76.3 GB HEVC 3840x2160 10-bit, `smpte2084`** — HDR untouched — TrueHD 7.1 and seven
more audio tracks with their languages, five PGS tracks, 20 chapters, **8020.01 s against the
8020 s promised** and 8019.97 s measured off the disc by `disc.py`. `_verify_conversion`
passed, the row moved to the `.mkv` with `converted_from` set, 24 extras placed.

**And it found the extras heuristic's real failure** — fixed since in `select`, see "Jurassic World
Rebirth — extras that repeat one another" below: those 24 extras are
**31.6 GB**, so feature + extras = **107.9 GB from a 94.5 GB image**. The playlists are
*nested*: title 7 (56 min, "play all") is segments 482–499, title 19 is 497–499, 13 is 498–499,
71 is 498 alone — `select` dedupes only an *identical* map, so segment 498 was written four
times, and 24 is `max_extras` (6 more were turned away). On the live box (`keep_disc_image`
off) converting this disc would grow the library by 13 GB.

**The rebuild recipe, until a 2.0.x is verified:** `docker/makemkv/Dockerfile.overlay`
(new) — `FROM` a local image whose MakeMKV works, `COPY` `unfuckarr/`, `web/` and the key
wrapper, `import unfuckarr.api`. Built on lilnasx from this branch as
`unfuckarr-makemkv:overlay-test` (`e53ca6cd27a0`): 1.18.4 kept, fixed wrapper at mode 755,
`Crashed` present. Exact only while `requirements.txt`, `docker/entrypoint.sh` and the
`Dockerfile` are what they were for the image it sits on — none has changed since `61b00de`,
which `rollback-2026-10-12` was built from. `docker/makemkv/Dockerfile` stays pinned to
1.18.4 and fails at `apt-get install` on purpose: a build that fails is better than one that
produces an image converting nothing.

Options for later, none taken: wait for a 2.0.x; or build 1.18.4 from makemkv.com's
`/download/old/` tarballs (sha256-pinned), which would make the recipe reproducible again —
but 1.18.4 now depends on the beta key alone, and how long the forum's keys keep accepting an
old version is unknown.

Left on lilnasx for inspection, safe to delete: images `unfuckarr-makemkv:makemkv2-test` and
`unfuckarr-makemkv:overlay-test`; scratch at `/mnt/user/appdata/.makemkv2-test/` (the raw
`info` captures for both versions are in `out/`; the 108 GB of conversion output is deleted).

## 2026-10-13: two refused discs had been spending the whole conversion cap

The last real conversion was Fast & Furious on 10-08. Every scan since logged
`convert_cap_reached` against Jurassic World Rebirth, the next disc in line, and the only two
`convert` jobs in the 10-12 17:01 scan were `F9 (2021) BR-DISK.iso` and `The Blues Brothers (1980)
BR-DISK.iso` — both `convert_attempts` 1, both refused inside `apply` with *a previous conversion
of this disc failed — not trying again*. (Read-only queries against the live DB.)

Why: `decide` cannot see the file row, so it keeps deciding `convert` for a disc `_convert` will
refuse (converted, `convert_skipped`, or attempts ≥ `MAX_CONVERT_ATTEMPTS`). The scanner counted
the slot whatever `apply` returned, and its biggest-first order put the same two written-off discs
at the head of every pass, so with `max_conversions_per_scan` 2 nothing behind them could ever be
reached. It is exactly the trap invariant 25 had already fixed for `research`'s cooldown, one
branch further down the same loop.

Fix: `Remediator.convert_refused(row, force=)` holds the three refusals; `Scanner._remediate`
asks it before the cap and `continue`s without spending a slot, and `_convert` asks it again as
the backstop (the watch folder and the UI go straight to `apply`). `force` reopens a skipped or
failed disc and never a converted one, as before. Three tests beside the cap tests; the two
scanner ones were run against the old `scanner.py` first and failed there — the first with
`applied == [F9, Blues Brothers]`, i.e. the live shape. AGENTS.md invariant 20.

**Not deployed.** The live box is still on `5a935be`. The 84 discs waiting on the cap stay
waiting until it is — and the overlay recipe from the entry above (the PPA has moved to MakeMKV
2.0.0) is still the only way to ship it without a MakeMKV version change.

## 2026-10-13: every disc that arrived was counted as minus the whole film

The header's `bytes_saved` went **down** by the size of a film each time a disc image arriving
through the watch folder was converted. `Remediator._convert_inner` reckoned the saving as
`file_row["size"] - (feature + extras)`, and the row a watch-folder arrival inserts has no size —
`_check_arrival` builds `record` from the `INSERT OR IGNORE` before `persist_result` writes one.
Fast & Furious (2009) logged `"saved": -58232878315` on 10-08: exactly minus its feature and three
extras.

**Fixed:** `_convert` measures the image with `os.stat` before anything moves it (row and
`MediaInfo` only as fallbacks) and the saving uses that. A conversion also never debits the total
now: a negative figure logs `convert_output_larger` (warn, with `image` and `replaced`) and counts
nothing. `convert_done` carries `image` and `replaced` too, so the next audit does not need
Radarr to reconstruct them.

**Why "never negative" and not just "measure properly"** — four live discs genuinely came out
*larger* than their image, with correct sizes on the row: The Hunger Games (+21.9 GB), Once Upon
a Time in Hollywood (+12.8), Dragonslayer (+13.9), Ratatouille (+7.7). Their `extras/` folders
repeat themselves: near-identical pairs (2,483,713,036 vs 2,483,378,542 bytes) and a long
"play all" title beside its parts (Hunger Games' "Extra 01 (122 min)", 28 GB). `select` drops
exact segment-map duplicates and other cuts of the feature, but not those. That is a selection
fault to fix in `makemkv.select`, not a saving to subtract — and the warning is where it now shows.

**Audit of the live counter** (read-only: live DB as uid 99 with `mode=ro`, the three backups
`immutable=1` from a throwaway container, Radarr's history API). `discs_converted` = 22, all
identified: 6 by 09-14, 16 between 09-22 and 10-12. (Mortal Kombat, the 08-23 kept-image test, is
the one before the counter existed; it changed nothing either way.)

- **Image sizes come from Radarr**, not from us: every `.iso` has a `downloadFolderImported` and a
  `movieFileDeleted … MissingFromDisk` carrying its exact bytes. The recycle bin had already been
  swept and the rows moved to the `.mkv`.
- **Arrival vs scan** from timing: a conversion with no scan started between Radarr's import and
  the conversion ran on a row the arrival created, so with no size. That is 14 of 22, and the
  pre-09-14 backup's activity confirms 5 of them as `arrival_checked → convert` with the
  `-replaced` figure.
- 4 conversions have lost their `converted` marker (Fast & Furious, Fantastic Beasts, The Hunger
  Games, Mad God); placed in time by their extras' mtimes. Radarr's history shows it picking up a
  `*.unfuckarr.mkv` temp output as the movie file mid-remux — the likeliest way the row was dropped
  and re-created.

Counted so far for conversions: **−583.4 GB**. The fixed code would have counted **+97.4 GB**.
One-off correction: **+680,813,383,056 bytes** — +646.1 GB for the 14 arrivals (each exactly the
image's size wherever the image outweighed the output) and +34.7 GB for the two scan-driven
negatives. Three figures (Hunger Games, Once Upon a Time, Dragonslayer) are reconstructed from
`shrunk_from`/current size + extras on disk rather than read from a log, so they could be off by
the few MB a no-op remux changes a file by. Not applied yet: waiting on Allan.

⚠️ **The counter is wrong in the other direction too.** Since 10-07, 25 files that arrived
through the watch folder were **shrunk twice within minutes**: the arrival path and a second
worker both searched the same original, the first swapped its output in, and the second then
encoded *that* output (generation loss — invariant 11) and counted a saving against the
original's stale size. Red Dwarf S03E01: 1.75 GB file, `saved` 1.16 GB then 1.26 GB. Not fixed
here, and the conversion correction alone does not make `bytes_saved` right. (Fixed and measured
in "two jobs shrank the same file" below: it is 48 files back to 08-26, not 25.)

## 2026-10-13: Jurassic World Rebirth — extras that repeat one another, fixed in `select`

Measured on lilnasx in a throwaway container (not the live `unfk`): the real `_convert` path with
MakeMKV 1.18.4 on `Jurassic World Rebirth (2025) BR-DISK.iso` (94,465,884,160 bytes, 77 titles)
chose the right feature — title 0, 8020 s, 20 chapters, 76.3 GB written — and then **24 extras,
31.6 GB**, hitting `max_extras` with 6 more turned away. Feature + extras = 107.9 GB, 13 GB more
than the image. On the live setting (`keep_disc_image` off) that conversion grows the library.

The disc offers each of six featurettes four ways. From the robot output
(`/mnt/user/appdata/.makemkv2-test/out/jw-1184.txt` on lilnasx, `--minlength=60`):

| title | length | segments | what it is |
|---|---|---|---|
| 7 | 56:20 | 482,483,485,…,497,498,499 | "play all" of the six |
| 19 | 11:56 | 497,498,499 | title card + featurette + tail |
| 13 | 11:53 | 498,499 | featurette + tail |
| 71 | 11:49 | 498 | the raw clip, added by MakeMKV |

Segments 482, 485 … 497 and 484, 487 … 499 are 3–4 s cards — MakeMKV logs each one as under the
minimum (`MSG:3025 … has length of 3 seconds`). `select` deduped only on an *identical* map, so 498
was ripped four times; the extras came out in near-identical groups (1,457,198,695 /
1,456,907,560 / 1,449,320,915 bytes at 12 min).

**Fix, in `makemkv.select`** (docstring rules 5–7, AGENTS.md disc-conversion traps):

- An extra is kept for what it **adds**: at least `extras_min_seconds` not already in the feature
  or an extra kept so far. The shared part is measured from below, out of titles MakeMKV timed
  that fit inside it without sharing a segment (`_overlap`) — so only MakeMKV's own durations are
  used, and an overlap nothing timed (clips under `--minlength`) counts as new. Of the 75 segments
  Rebirth's titles use, 57 are titles in their own right and the other 18 are logged short.
- **The pieces beat the play-all**: a title waits until every candidate *playlist* inside it has
  been weighed. Not raw clips (`Title.is_clip`, source `.m2ts`) — a documentary authored as four
  clips would otherwise become four fragments.
- **A budget**: extras that would take MakeMKV's size estimate past the image are refused
  (`_convert` passes the measured image size). Belt and braces; it does not fire on Rebirth.

Replayed against the real output: **14 extras, 13.0 GB** by MakeMKV's estimate (was 24 / 33.5 GB),
feature + extras 93.0 GB against 94.5. Every featurette once, as the disc's own playlist (8–13)
rather than the bare clip, so each keeps its 3–4 s tail card and loses its opening one. The play-all
goes with *all but 22s of it is in titles 8, 9, 10, 11, 12, 13*. Mortal Kombat's 3-title output
selects exactly as before. One loss, deliberate: title 2 strings together a 77 s piece and a 169 s
one; the 169 s one is kept as its own playlist, the 77 s one was already under the 90 s floor on its
own and goes with the play-all (lower the floor to 60 and it comes back as title 3).

Tests in `tests/test_makemkv.py` carry the real segment maps (the 42 one-minute clips that overlap
nothing are left out). Run against the old `select` with only a `budget` parameter shimmed in, the
six selection tests failed there; the shared-bumper test passes on both, which is its point —
it guards against the fix over-reaching.

**Not verified:** no rip has been done with the new selection, so 13.0 GB is an estimate (it ran
~4.6% high on the feature). The four live discs that already came out larger than their image
(Hunger Games, Once Upon a Time in Hollywood, Dragonslayer, Ratatouille) have no captured robot
output; that this catches them is an inference from their `extras/` folders. **Not deployed.**

## 2026-10-13: two jobs shrank the same file, and the counter counted both

**What happened** (read-only: live DB as uid 99 `mode=ro`, the three backups `immutable=1` from a
throwaway container, `config.json`). Live runs `shrink.continuous` on, `max_concurrent` 1, and
watch folders on `/media/tv` and `/media/movies`, so the scanner skips shrinks entirely and only
two callers ever start one: the arrival check (`_check_arrival` → `apply`) and the continuous
worker (`_shrink_one` → `apply`). Both read the row and probe the file *before* `_shrink` waits
for the one slot, and nothing looked again afterwards. Nothing claimed a path either: `_cancel`
is keyed by path but registered only at the slot and popped as soon as the encode ends, before
verification and the swap, which is exactly the window the second job came through.

Red Dwarf S03E01, BST: `arrival_checked → shrink` 23:38; first search 23:48:11; first encode
23:50:59. The encode ends and frees the slot; the second job takes it at **23:53:02** and searches
with `size` 1,748,079,760, the original's; the first job verifies and swaps at **23:53:48**. The
second search's CRF ladder is identical to the first's to four decimals (92.0746 / 91.5604 /
89.9326 / 87.5444), so it cut its windows out of the original. Its encode at 23:55:42 read the
path, which by then held the first output. VMAF **93.5** is gen 2 against gen 1, not against the
original. `saved` was then reckoned from the stale size, and `shrunk_from` got the original's
size from both jobs.

**Scale: 48 files, not 25.** Merging the activity from all four databases: 48 paths with two
`shrink_done` 4–38 minutes apart. The first was **2026-08-26** (Jeeves and Wooster S01E01); 25
are since 10-07 and 23 sit in the 09-14 and 09-22 backups. Every one has exactly one
`arrival_checked` and two `shrink_search_started` at the same (original) size. None before
08-24, which is when the counters arrived (seeded honestly from `shrunk_from − size`).

- Red Dwarf 10 (S01E04, S02E01, S02E02, S03E01–03, S04E03, S04E05, S05E02, S05E03)
- Have I Got a Bit More News for You 10 (S57E02/03/05/07, S60E10, S65E01/02/07/08/09)
- Jeeves and Wooster 9 (S01E01, S01E02, S02E02, S02E03, S03E03, S03E04, S03E06, S04E04, S04E05)
- It's Always Sunny S18E04, S18E05; Taskmaster S22E02, S22E06
- 1 each: Fantastic Beasts: The Crimes of Grindelwald, Argo, Bad Boys (1995), Bad Boys: Ride or
  Die, Silo S03E09, Paul Merton in India S01E03, Stuart Fails to Save the Universe S01E07,
  Dispatches S2026E07, Cornwall: This Fishing Life S02E03, Deadliest Catch S21E06, Teachers
  S01E01, Scrubs (2026) S02E03, Have I Got News for You S72E02, Mad Men S07E04, Last Week
  Tonight S13E26

46 of these files are still the gen-2 encode on disk. Jeeves S03E03 and Scrubs S02E03 have been
replaced since. **The originals are gone**: the bin holds one file from today. Each file passed
VMAF 92 against the original *once*. The second generation was never measured against it, so
these files are probably under the target. Re-grabbing them through the *arr is the only way back.

**Fixed:**

- `Remediator.apply` allows **one job per file** (`_busy`, `busy_paths()`). A second caller for a
  path that already has a job logs `already_in_flight` and returns `busy` at once, rather than
  queueing on the slot. This applies to every acting decision, not just shrink: two transcodes or
  a transcode and a conversion on one file race the same way.
- `Service._next_shrink_candidate(busy)` skips claimed paths. Without that, the worker would pick
  the arrival's file every time it looked and spin on the refusal.
- `MediaInfo.mtime` is recorded by `probe` (stat'd *before* ffprobe runs). `_shrink` calls
  `_superseded` at four points: when it gets the slot, after the search (the check the live race
  needed), after the encode (before any verdict is recorded), and before the recycle/swap. It
  re-reads `shrunk`/`shrink_skipped` and compares the file's size and mtime with the probe. If
  anything moved, it deletes any output, logs `shrink_superseded`, and returns `superseded`: no
  attempt, no verdict, no counter. The worker waits 60 s after a superseded outcome so that a
  file still being written is not re-probed in a tight loop.
- **Verified the size half cannot misfire:** `probe().size == os.stat().st_size` on 15 live files
  across mkv, mp4, avi, ts and mpg (read-only, the container's own `probe`). Disc images already
  take `os.path.getsize`.
- 5 new tests in `test_shrink.py`, "one job per file", all run against the old source first.
  They failed there with the live shapes: the second job queued behind the first; a job that
  waited re-shrank the file (`'shrink' != 'shrink'`, two encodes); an encode ran after the file
  changed during the search, both for a replacement and for an mtime-only rewrite; and an *arr
  upgrade was recycled and replaced after the file changed during the encode. Full suite: 436 pass (with main's `select` fix merged).

**The over-count is the *first* `saved` of each pair, not the second.** The second job measured
against the original's stale size, so its `saved` alone is already the whole original → gen 2
reduction. It equals `shrunk_from − size` on the row **exactly** for 46 of 48 (the other two
files have been replaced since). The counter got `s1 + s2`, the disk changed by `s2`, so `s1` is
spurious. Subtracting `s2` instead would leave the counter `s2 − s1` short on every file (gen 2 is
smaller than gen 1).

| window | pairs | over-count (Σ first `saved`) |
|---|---|---|
| 10-07 → 10-12 (live log) | 25 | 32,245,577,801 |
| 08-26 → 09-22 (backups) | 23 | 95,977,704,858 |
| **logged total** | **48** | **128,223,282,659 (128.2 GB)** |

(Σ second `saved` would be 139,090,486,980.) `files_shrunk` is over by the same 48.

**Unlogged gaps.** The activity log keeps ~5,000 rows. 09-14 17:34 → 09-21 19:07 and 09-22 20:24 →
10-07 20:10 exist in no database, the bin has been emptied, and `jobs` is pruned. Estimated by
reconciling the counters against the rows shrunk in each window. Validated on 10-07 → 10-12,
where it gives 26 files / 32.65 GB against the known 25 / 32.25 GB, and on 09-21/22 (1 against 1):

- **Gap 1: ~4 files, ~5.4 GB.** No conversions in that window, so this is reasonably firm.
- **Gap 2: ~51–68 files, bytes not measurable.** 68 is the `files_shrunk` excess, an upper bound
  inflated by rows later replaced. 51–54 comes from the recorded VMAF: a double's score is gen 2
  against gen 1 and reads high, 73% ≥ 93.5 against 10% of singles. The bytes residual mixes in
  15 conversions, and two of the six counted by 09-14 ran between the counters landing
  (08-24 01:53) and the log starting (06:19), so their figures are unknown. The
  double count comes out somewhere around **100–240 GB** depending on those two. Pinning it
  needs the per-disc conversion figures from the audit above.

**Not deployed, and nothing written to the live DB.** Corrections waiting on Allan, best applied
together with the conversion one in the entry above:

- `bytes_saved` **+680,813,383,056** (conversions) **− 128,223,282,659** (logged doubles) =
  **+552,590,100,397**; `files_shrunk` **− 48**.
- Optionally the gap estimates: about −5.4 GB / −4 for gap 1, and an unknown −100 to −240 GB /
  −51 to −68 for gap 2.

## 2026-10-13 15:46: deployed — everything above, on the overlay

`unfk` runs **`1ba9dad834dc`** = `docker/makemkv/Dockerfile.overlay` on
`rollback-2026-10-12` (MakeMKV 1.18.4) with the app at **`451d8ef`** — so the crash guard, the
key wrapper fix, `convert_refused`, the arrival saving fix, the overlap extras selection and
one-job-per-file all went live together. Allan's call, asked first. Rollback tag
**`unfuckarr-makemkv:rollback-2026-10-13`** = what was running (`1a04e237107b`, app `5a935be`);
**keep `rollback-2026-10-12`**, it is the only local 1.18.4 the overlay can sit on. Backup at
`/mnt/user/appdata/.unfk-backups/pre-makemkv-crash-2026-10-13/` (online `.backup()` as uid 99,
`integrity_check ok`, 18,798 files, + `config.json`, inspect, and the keyless MakeMKV
`settings.conf`). `/root/recreate-unfk.sh`'s recipe comment now gives the overlay build
(backup `.bak-2026-10-13`). Nothing schema-side: no `db.py` change since `61b00de`.

**Verified in the live container:** healthy, bound to the tailnet address, Sonarr/Radarr/Emby
answering. `docker exec -u 99:100 unfk makemkvcon -r info disc:9999` — the new wrapper found the
keyless file and fetched a key into `/config/.home/.MakeMKV/settings.conf` (`nobody:users`); the
banner came back with no `MSG:5021`. Then, read-only, `makemkv.titles` + `select` on the real
Jurassic World Rebirth image from inside `unfk`: 77 titles, title 0 / 8020 s / 20 chapters,
**14 extras, 13.0 GB estimated** — the overlap selection, against the 24 / 31.6 GB the old one
wrote in the throwaway run.

**What the restart interrupted:** scan **55**, a *manual* scan started 01:16 BST (not by this
session — its containers all used a scratch `/config`). It was 14.5 h into the repair backlog
the 10-12 deploy released: **421 transcodes done**, 2 failed, 3 did not fix, alongside 107
continuous-worker shrinks. Those stand; the restart only closed the row ("interrupted by a
restart") and failed 4 in-flight jobs, which count no attempts. Remember the row's `total` and
`checked` are written only at the end — the zeros it showed beforehand were not a hang. The
18:01 scheduled scan picks the backlog up again.

Startup also removed 71 `*.unfuckarr-*` artwork files (150 MB) Emby/Radarr had generated beside
old temp outputs, and logged that it **could not** remove `The Hunger Games (2012) BR-DISK.unfuckarr.convert/`
— an empty, root-owned work dir from the 08-24 conversion test, which uid 99 cannot delete. It
holds nothing; removing it needs root.

**Not done:** the `bytes_saved` / `files_shrunk` corrections in the two sections above are still
waiting on Allan — this deploy wrote nothing to the live DB beyond what the app itself does.

## 2026-10-13: a transcode or a conversion acted on the file it was handed, not the one there

**The gap ee4bac2 left.** The claim in `apply` stops two jobs on one file *overlapping*; it
does not stop one running after the other. Every caller reads the row and probes the file before
`apply`, and `_transcode` and `_convert` then built their plan from that and never looked again,
while `_shrink` now looks four times. Found by reading the code after the shrink fix, not by a
live incident. **Not looked for on the live box** (this change did not touch it). The query that
found the 48 shrink doubles finds these too: two `transcode_done`, or two `convert_done`, for one
path minutes apart. Scan 55 (entry above: 421 transcodes beside 107 worker shrinks and the watch
folders) ran with this gap open, so that is the place to look first.

What the old code did, each one a new test that failed on it with exactly this:

- **Transcode, second caller after the first finished** (arrival and scan both decide one):
  the old plan ran on the first job's output, and `_confirm_fixed` judged a file the job never
  measured (`2 == 1` runs).
- **Repair queued on the slot while an *arr upgrade lands:** the remux ran on the upgrade,
  recycled it, and put a remux of it in its place.
- **Changed during the remux, or during verification:** swapped in over the change.
- **Repair fails because the file is being replaced:** counted, then fell through to the
  **redownload** and recycled the upgrade. The most expensive one: the replacement is gone, and
  if an *arr owns the row, a delete through the *arr follows it.
- **Stale `fix_attempts`:** one failure on record, two callers. Both ran, and both wrote 2, so
  the cap took three runs to reach.
- **Conversion, second caller after the first finished.** With the image recycled, MakeMKV was
  asked about a file that was not there. The stand-in copied it anyway; a real one fails, and
  that failure is a permanent `convert_skipped`. With `keep_disc_image` on, the image is
  untouched and only the row moved, so the whole disc was copied out again, swapped over the
  first output, and `discs_converted` was counted twice.
- **Disc replaced after its probe:** copied out a disc nobody measured, against the old
  reference runtime.
- **Disc replaced while MakeMKV read it:** `convert_skipped` was written for both verdicts
  (unreadable, no title matching the runtime).
- **Disc replaced during the feature or an extra:** upgrade recycled, old copy swapped in.
- **Copy fails on a replaced disc:** `convert_attempts` 1, which is `MAX_CONVERT_ATTEMPTS`, so
  the upgrade was written off for good.

**Fixed** (`remediation.py`):

- `_changed(path, size, mtime)` is the stat half of the old `_superseded`. `_stand_down`
  deletes any output, logs `<action>_superseded`, and returns `superseded` with nothing
  recorded. All three actions use both. The job message is now *"stood down, nothing recorded
  — <reason>"*, because the old *"the file changed after it was measured"* is wrong when only
  the row moved.
- `_superseded` (shrink) keeps `shrunk`/`shrink_skipped`, and only the shrink path asks them. A
  shrink has no bearing on whether a repair or a conversion should run.
- `_transcode_superseded`: re-stat against the probe, then re-read `fix_attempts` from the row
  (refreshing `file_row`, and standing down at the cap). It runs **on getting the slot**,
  **after the run** (before any verdict, including the redownload fall-through; skipped on a
  cancel, which already counts nothing) and **before the recycle**.
- `_convert_superseded`: first a row elsewhere with `converted_from` = this path and
  `converted > mtime`, which is the kept-image case. Then `convert_refused` on the row as it is
  now. Then re-stat. It runs **on entry** (before `force` clears anything), **after MakeMKV
  reads the structure** (before either skip verdict and before the rip), **after the copy**
  (before the attempt count and verification) and **before the swap**. The baseline is the
  probe's `size`/`mtime`. A disc that did not probe (the libudfread refusals) is stat'd on entry,
  so it is guarded from there but cannot catch a change made before the job began; for those
  the row check is the only defence against the second-caller case.

**Edges, deliberately in the safe direction:**

- `converted > mtime` is what keeps an *old* conversion from blocking a *new* image at the same
  path. An *arr set to change file dates (Radarr "Change File Date") can backdate the new image
  below that time. That disc then stands down until the next scan's sync drops the Matroska row
  the *arr no longer lists. Nothing is recorded meanwhile.
- A stand-down takes a slot from the scan's cap, exactly as `already_in_flight` does. The file
  is probed afresh on the next pass.

**Tests:** 14 new cases: 6 in `test_remediation.py` and 8 in `test_makemkv.py`, five functions
each.
Run against `HEAD` first, in a scratch export with only the test files swapped in: those 14
failed and the other 102 in both files passed. Two existing tests changed, and both had been
leaning on the bug. `test_a_transcode_that_does_not_fix_it_is_not_repeated_for_ever` and
`test_hygiene_remux_that_leaves_its_warning_counts_attempts` replayed the first probe after
their own transcode had replaced the file. With an honest probe, the real remux tags the
languages, round two's plan is a `transcode_no_op`, and the cap is never reached. They now probe
every round and fake a remux that leaves the file as it found it, which is what "did not fix
it" means. Both still pass on `HEAD`, and both fail when `_confirm_fixed` stops counting
(checked by mutation in the scratch copy). Full suite: **450 pass**, and **463** with main's
MakeMKV crash fix (`b2a5039`) merged, whose `Unavailable` paths record nothing and so need no
re-check.

**Not deployed.**

## 2026-10-14: MakeMKV 1.18.4 built from source — the real build works again

Allan asked to adopt MakeMKV 2 and deploy. 2.0.0 was not adopted, and nothing has changed
upstream since 10-13: the PPA still carries only `2.0.0-1~*` (published 09-25) and makemkv.com
lists 2.0.0 as current. Its changelog says "almost no changes, just a version bump".

**Why 2.0.0 crashes, now that more people have hit it.** The forum thread "Version 2.0.0 won't
open the disk structure" (09-25 to 10-10, no reply from the developer) narrows it down. 2.0.0 dies
straight after `AACS directory not present, assuming unencrypted disc` on any Blu-ray **without
an `AACS` folder**: never-encrypted ISOs, BDMV folders, and images decrypted by
AnyDVD HD or Xreveal. Encrypted physical discs work. Windows 11 does the same, so it is not a
Linux packaging fault. Our library is all one kind of disc: unfuckarr's own `disc.Udf` read every
one of the 95 `.iso` rows read-only inside `unfk`. **93 have no `AACS` folder, and the other 2
raise `DiscError`** (not UDF). So 2.0.0 would convert nothing here. There is no workaround that
fits the no-mount design: an ISO only gets an `AACS` folder by being mounted. 2.0.0 is not worth
trying again until a 2.0.x changelog mentions it, and even then only after a real
`info iso:` reaches `TCOUNT`.

**What was done instead, Allan's choice:** `docker/makemkv/Dockerfile` builds 1.18.4 from
makemkv.com's tarballs, so the real build works again and the image no longer depends on
`rollback-2026-10-12` being the last copy of a working MakeMKV.

- **Provenance:** `/download/old/makemkv-sha-1.18.4.txt` is a PGP clearsigned list. The
  signature checked good against `2ECF23305F1FC0B32001673394E3083A18042697`, "MakeMKV (signature)
  <support@makemkv.com>", fetched from keyserver.ubuntu.com by fingerprint. Its hashes for
  `makemkv-oss-1.18.4.tar.gz` (`8590…a453`) and `makemkv-bin-1.18.4.tar.gz` (`cee5…1608`) are the
  build args, and the tarballs downloaded on 10-14 match them.
- **The EULA:** makemkv-bin's `make install` runs `ask_eula.sh` (a `less` and a `read`) unless
  `tmp/eula_accepted` exists. The build refuses unless it is given `MAKEMKV_EULA=accepted`, and
  that refusal was checked. Allan said to pass it for the lilnasx builds.
- **Shape:** an `ubuntu:24.04` build stage runs `./configure --prefix=/usr --disable-gui`
  against noble's `libavcodec-dev` (`libavcodec60`, the same one the PPA linked). The final
  stage installs only the runtime libraries and `curl`, copies `/out/usr`, and fails on any
  `not found` from `ldd`. Libraries land in `/usr/lib`, where the PPA used
  `/usr/lib/x86_64-linux-gnu`. Without Qt the image is 910 MB, against 1.16 GB.
- **Not byte-identical to the PPA:** the tarball's `bin/amd64/makemkvcon` has a different sha256
  from the live `/usr/bin/makemkvcon` (`c6c1…` against `7214…`), presumably from the packaging's
  strip. So it was compared by what it does, from throwaway containers with `/media` read-only,
  scratch `HOME`, and a copy of the live `settings.conf`, at
  `/mnt/user/appdata/.makemkv-src-test/`:
  - `available`: `MakeMKV v1.18.4 linux(x64-release)` from both.
  - `titles` → `select`: identical on both images. Mortal Kombat: Annihilation gave 1 title,
    5685 s, 17 chapters. Jurassic World Rebirth gave 30 titles ≥ 120 s, feature title 0 at
    8020 s / 20 chapters / 79.98 GB, and 13 extras at 13.1 GB.
  - `rip` of Rebirth title 3 (173 s): 339,061,527 bytes from each image, and `ffmpeg -f
    streamhash -hash sha256` is **identical on all five streams** (HEVC, audio, three PGS). The
    files differ from byte 1,349 on, which is container metadata.
  - Key wrapper: started from a `settings.conf` with its `app_Key` removed, the first
    `info disc:9999` fetched a key, with no `MSG:5021`.
  - `ffmpeg -version` is still 8.0.1, and `import unfuckarr.api` works.

`Dockerfile.overlay` stays as the fallback for when makemkv.com cannot be reached. Keep
`rollback-2026-10-12` for that too.

### 2026-10-14 00:42: deployed — the real build, MakeMKV from source, the app at `c747ba4`

`unfk` runs **`7f86f6202`** = `docker/makemkv/Dockerfile` (`MAKEMKV_EULA=accepted`), on base
`ghcr.io/stoatworks-labs/unfuckarr:edge` at `b309a8e`, so `ee862af` (re-checking the file before
acting) is live too. Labels: `makemkv-version=1.18.4`, `app-revision=c747ba4` (docs only since
`b309a8e`). Rollback tag **`unfuckarr-makemkv:rollback-2026-10-14`** = what was running
(`1ba9dad834dc`, the overlay at `451d8ef`). Backup at
`/mnt/user/appdata/.unfk-backups/pre-makemkv-source-2026-10-14/`: an online `.backup()` as uid 99,
`integrity_check ok`, 18,799 files, plus `config.json`, inspect and the old recreate script.
`/root/recreate-unfk.sh`'s comment now gives this build (`.bak-2026-10-14` beside it).

**Verified live:** healthy, the web UI answers 200 on the tailnet, and Sonarr, Radarr and Emby
answered at startup. The code in `/app` is identical to `origin/main`. As uid 99 with the live
`HOME`, `makemkvcon -r info disc:9999` printed `MakeMKV v1.18.4 linux(x64-release)` with no
`MSG:5021`.

**What the restart interrupted:** scan **56** (manual, started 00:24) was closed as "interrupted
by a restart", and one queued transcode (Back to the Future Part III) failed the same way. That
counts no attempts. The shrink that was running had finished as `done`.

## 2026-10-22: plays that fail in Emby — a webhook, and the activity-log reader that never ran

Allan asked whether unfuckarr could investigate a file automatically when it fails to play in
Emby. Everything below was read from the live Emby at `lilnasx` (now **4.10.2.0**, Premiere
active) through `unfk`'s own client, read-only.

**Emby records no failure.** `System/ActivityLog/Entries` went back to 2026-02-16 and held
1,650 entries: 833 `playback.stop`, 728 `playback.start`, logins, plugin updates, one failed
scheduled task. Not one playback error. Pairing starts with stops by user, item and device gave
719 plays; 104 lasted under 30 s (65 under 10 s), covering 52 files still in the library. 13 of
those 52 were disc images. Most of the rest were people browsing, which is why a short play is
a suspect and not a finding (AGENTS invariant 28).

**The evidence is Emby's ffmpeg log, and it lasts about a day.** `GET /System/Logs` lists them
and `GET /System/Logs/{name}` returns the text. At 10:10 UTC only that morning's 17 `ffmpeg-*`
logs were left. The four most recent short plays were azlan121 in Chrome on Windows, 04:03–04:32:
Jason and the Argonauts (twice, 2 s each), Prometheus (1 s), My Neighbor Totoro (0 s). All three
are `BR-DISK.iso`. Each play left three `ffmpeg-transcode-*` logs a second apart, all ending
`<path>.iso: Invalid data found when processing input` with no closing summary. unfuckarr had
Jason as `incompatible` and Prometheus and Totoro as **`ok`**. A successful transcode the same
morning (Spirited Away) logged `Could not find codec parameters for stream 3 (Subtitle:
hdmv_pgs_subtitle)` and finished fine, so a log is only read as failed when ffmpeg never
reached `video:…kB … muxing overhead` and its last words are an error.

**`EmbyClient.playback_failures` and `emby.read_activity_log` were dead.** The setting had a
switch in the UI and the README advertised the feature, but nothing called the method. If
anything had, its filter (`severity error` or "failed" in the text) would have reported the
seven `Failed Login Attempt` entries as playback failures. Both are removed; an old
`config.json` carrying the key still loads, because pydantic ignores it.

**What was built (`claude/emby-playback-failures`):** `playback.py`, with `POST
/api/emby/webhook` (JSON or Emby's multipart form; `?apikey=` when a key is set) and `GET
/api/playback`. A stop within `max_seconds` (30) of where the play started becomes a suspect.
Investigating one means: the transcoder log, the ordinary re-check, and a decode of the stretch
where it stopped. That stretch is often a resume point, which the start/middle/end samples never
reach. The result goes through `decide`, then `_not_for_this` (no shrink, and no remux on the
stopping-place decode alone, because `_confirm_fixed` cannot see there), then `apply`, at most
`max_actions_per_day` (10) times a day, never for a file outside the inventory and never while
paused. Each investigation is a `playback` row, so the next scan's findings rewrite cannot erase
it. The scan now converts a disc that failed to play in the last 30 days before any other disc.
`playback.action` ships on `fix`.

**Checked against the live logs** (11:30, read-only: `playback.py` loaded into a throwaway
process inside `unfk` with the two log calls patched onto the deployed client, no `investigate`).
`read_log` on all 17 of the day's `ffmpeg-*` logs gave **failed** for the 13 Blu-ray transcodes
(Jason ×6, Prometheus ×3, Totoro ×3, plus one more Jason) and **not failed** for the three good
Spirited Away transcodes and the two remuxes of The Hobbit (1966), both of which logged
`corrupt decoded frame in stream 1` and ran to the end. `find_transcoder`, fed this morning's four
short plays from the activity log, matched each to its own failed logs. The two Jason attempts,
five seconds apart, each matched all six because the activity log carries no PlaySessionId; the
webhook does, which narrows it to the attempt's own three.

**At merge, not yet done:** Emby pointed at the webhook, the deploy, and a check of a real 4.10.2
payload. The payload shape came from Emby's plugin API (`NotificationPlaybackInfo`) and a 4.7.2
`playback.stop` posted on the Emby forum. All three were done the same afternoon; see "deployed
`abde675`" below.


## 2026-10-22: good conversions thrown away as "the wrong title"

How it surfaced: three of the four films that failed in Emby this morning (Jason and the
Argonauts, Prometheus, My Neighbor Totoro) were BR-DISK images, which Emby cannot read at all. Its
ffmpeg is handed the raw `.iso` and answers *Invalid data found when processing input*. 97 images
were still waiting, and the last conversion had been Fast & Furious on 10-08. Scan 57 (the
default-audio re-transcode, started 10-14) was still running eight days later, so with
`max_conversions_per_scan` 2 only two discs were tried in that time, both on 10-21 — and both were
good copies, refused:

- Pitch Black (2000): *the converted file is 112 min against an expected 56 min — the wrong title*.
- Riddick (2013): 127 min against 95.

Why: `_verify_conversion` compared the copy with the disc's measured duration both ways at
`output_tolerance_pct` (2%), and that duration is the largest `.m2ts` — one segment of the film on
a seamless-branching disc (see the largest-`.m2ts` note in AGENTS.md). MakeMKV had picked the
right title both times; Pitch Black's 112 min is the director's cut. Neither film has an *arr
runtime, so nothing else was consulted. Ten more waiting discs measure far short of Radarr's
runtime and would have gone the same way: The Blues Brothers (19 of 133 min), F9 (22 of 143),
Underworld (21 of 122), Independence Day (26 of 145), Furious 7, King Kong, Attack of the Clones,
Gone in Sixty Seconds, The Phantom Menace, Return of the Jedi. F9 and The Blues Brothers had
already failed once before 10-08 (the activity log no longer reaches back to say why).

Fix (`3f9b8b4`): the measured length is a floor. A copy short of it is still refused at the tight
tolerance; a copy matching it still passes on that alone, whatever the *arr says; a copy longer
than it is judged on the *arr runtime at `duration_tolerance_pct` (25%), or on MakeMKV's promised
length alone when there is no runtime, as for a disc nothing could measure. Five tests; the two
Pitch Black-shaped ones fail on the old code with the live message.

### 2026-10-22 11:24: deployed `3f9b8b4`, four discs given their attempt back

`unfk` ran **`67e9fd0a8439`** = `docker/makemkv/Dockerfile` (`MAKEMKV_EULA=accepted`, MakeMKV
1.18.4) on base `ghcr.io/stoatworks-labs/unfuckarr:edge` at `3f9b8b4`, app 1.4.0. The 31 code files
in `/app` hash identical to the commit. Rollback tag **`unfuckarr-makemkv:rollback-2026-10-22`** =
what was running (`7f86f6202`, app `c747ba4`). Backup at
`/mnt/user/appdata/.unfk-backups/pre-conversion-floor-2026-10-22/`: `.backup()` as uid 99 with the
container stopped, `integrity_check ok`, 18,886 files, plus `config.json`, inspect and the recreate
script.

With the container stopped, `convert_attempts` 1 → 0 on Pitch Black, Riddick, F9 and The Blues
Brothers (all four `converted` and `convert_skipped` NULL before and after).

**What the restart interrupted:** scan **57** closed as "interrupted by a restart" after eight
days, plus one queued transcode and one queued shrink (X-Files S06E15, S06E14). No attempts
counted. The next scheduled scan is 24 h after the restart, so the reset discs wait for it.

**Verified live:** Pitch Black forced through `POST /api/files/action?action=convert` at 14:12.
The same title 11 (6705 s, 12 chapters) was copied and passed this time: `convert_done`, 112 min,
24 extras in `extras/`, the 96.7 GB image recycled to `/media/.recycle/2026-10-22/`, 6.5 GB saved.
The new MKV (a 4K UHD rip) reads `incompatible` with `not_in_emby` until Emby scans the folder.

Not fixed here: while the copy ran, the watcher logged `watch_settled` and `arrival_checked` for
the files in `Pitch Black (2000) BR-DISK.unfuckarr.convert/` and left a `files` row for each — 21
of them (`own_temp_skipped`, so nothing acted on them). The next scan's `collect` drops every row
the *arrs do not list, which is why no earlier conversion has any left; until then they are only
dashboard noise. Also an empty root-owned `The Hunger Games (2012) BR-DISK.unfuckarr.convert/`
from 08-24 that the service cannot remove at start.

Superseded at 14:49: `abde675` (the Emby playback webhook) was deployed over this at Allan's
request, from the other session; this entry's fix is in it.

### 2026-10-22 14:50: deployed `abde675`, Emby pointed at it, and the first real payload

`unfk` runs **`0e4e69e9`** = `docker/makemkv/Dockerfile` (`MAKEMKV_EULA=accepted`, MakeMKV
1.18.4) on `ghcr.io/stoatworks-labs/unfuckarr:edge` at `abde675` (CI-built, label checked). All 32
files under `/app/unfuckarr` and `/app/web` have the same git blob hashes as the commit. Rollback
tag **`unfuckarr-makemkv:rollback-2026-10-22-3f9b8b4`** = `67e9fd0a8439`; plain
`rollback-2026-10-22` was already the image before that. Backup at
`/mnt/user/appdata/.unfk-backups/pre-playback-webhook-2026-10-22/`: an online `.backup()` as uid
99 taken once Pitch Black's conversion had finished, `integrity_check ok`, 18,907 files, plus
`config.json`, inspect and the recreate script. Healthy about 75 s after `recreate-unfk.sh`, and
Sonarr 4.0.20, Radarr 6.4.4 and Emby 4.10.2 all answered.

**What the restart interrupted, and the trap behind it:** the in-flight check at 14:48 found
nothing running. But Pitch Black's new MKV had landed in the watch folder, and at 14:48:50,
60 s after `convert_done`, its arrival check started transcode **201213** (add an AC3 5.1
default). The stop at 14:49:08 cut it off: `jobs_reconciled`, `fix_attempts` 0, partial output
removed, MKV untouched. The other session's recheck ran it again (201215, done 15:10).
**After a conversion, wait out the watch folder's settle before recreating.** Also:
`abandoned_outputs_removed` lists every leftover it found, including those it failed to delete.
The root-owned Hunger Games `.unfuckarr.convert/` from 08-24 is in its `paths` and is still there.
Fixed on main straight after, and **not deployed**: `Service._sweep_leftovers` now reports only
what it removed and the bytes that actually went (rmtree can get part-way). A leftover it cannot
remove is logged as `abandoned_outputs_not_removed`, with the error, on every start until a person
deletes it.

**Also found afterwards, fixed on main, not deployed:** the hook started each action on a thread
of its own, and its comment claimed the remediator's slots bounded how many ran. They don't for
a conversion, which takes no slot. While the other session's nine-disc forced run was going, a
failed play of any other waiting disc would have started a second MakeMKV rip beside it, and three
failures in a row (as on the morning of 10-22) would have meant three at once. Now one action
worker carries out the hook's decisions in order, kept apart from the investigating worker so a
conversion never delays reading the next transcoder log. Until this is deployed, the live hook can
still start overlapping conversions (at most 10 actions a day).

**Emby cannot reach `http://unfk:6969`.** `EmbyServer` runs with host networking and the router's
DNS (`192.168.1.1`), so `unfk` is NXDOMAIN. The host does reach unfk's tailnet address over
`tailscale1`, so the webhook uses **`http://100.116.31.73:6969/api/emby/webhook`**. That address
is unfk's tailscale identity, which lives in `/config` and survives a recreate. unfuckarr has no
API key set, so the URL needs no `?apikey=`.

**The webhook, made over the API the way Emby's own settings page makes it**
(`settings/notificationeditor.js`, `webhookeditorjs`). `GET
Notifications/Services/Defaults?UserId=<admin>&NotifierKey=webhooknotifications` returns a blank
entry, whose default is multipart. Set `FriendlyName`, `EventIds` [`playback.start`,
`playback.stop`], `Options.Url`, and `Options.EnableMultipartFormData` "false". `POST
Notifications/Services/Configured` returns a **500 null reference unless `UserId` is set**; with it,
204. It is stored as id `43a91e06fba74601bb62828cd0849796` with `UserId` "1", and `DELETE
Notifications/Services/Configured?Id=…&UserId=1` removes it. None of this is in Emby's
`/openapi.json`. `POST Notifications/Services/Test` delivered `system.notificationtest` to unfk as
`application/json`, from the host's tailnet address; the hook ignores it, as it should.

**The first real payload** (15:14, captured passively off unfk's `tailscale0` with an AF_PACKET
reader, since the host has no tcpdump): azlan121 played the new Pitch Black MKV in Chrome on
macOS and stopped it at 2 s. The real 4.10.2 bodies carry everything `parse` reads: `Item.Path` and
`Id`, `Session.DeviceName`/`Client`/`Id`, `User.Name`, and `PlaybackInfo.PositionTicks`,
`PlaySessionId` and `MediaSource` (`Path`, `Id`), plus `PlayedToCompletion` on the stop. `playback.start` also
carries `TranscodingInfo`. Start and stop share the PlaySessionId, so the tracker paired them.
The live hook wrote `playback` row 1: 2.0 s; Emby's transcoder log found and read as not failed
(its last words were `[hevc] Skipping NAL unit 63`, a NAL type ffmpeg does not decode and skips); the
file re-checked as `hygiene` (image-only subtitles, HDR); verdict "nothing wrong found — most
likely the viewer stopped"; action `flag`. Nothing was done to the file, which is right.


## 2026-10-22: eleven disc images nothing could open were never going to be converted

Prometheus and My Neighbor Totoro failed in Emby this morning, and were then converted by hand
(`POST /api/files/action?action=convert`, both fine: 124 min with 3 extras, 86 min with 5). Their
rows said `ok`, which is why no scan had ever touched them. They are two of the **11** waiting
images libudfread refuses: `disc_not_inspectable` is an info finding (invariant 17), so with no
probe, no Emby verdict and nothing found wrong the status is `ok`, and `needs_check` skips an
unchanged `ok` file for `recheck_after_days` (90). Only a re-check reaches `decide`, and `decide`
converts any disc image, unreadable or not (`_is_disc` reads the extension for exactly these). The
other nine, live, at the time: The Lego Movie 2, Rogue One, Independence Day: Resurgence, Jurassic
World Dominion, Hotel Transylvania 1 and 2, The Hunger Games: Mockingjay Part 2, John Wick:
Chapter 4, Blade: Trinity.

A second gap behind the first: the convert order is biggest first by the probe's size, and an
image with no probe counted as 0, so even re-checked they would all have queued behind every
readable disc — about 85 of them at two a night.

Fix: `needs_check` re-checks a disc image on every pass while it can still be converted
(`convert_blocked` says the settings allow it and `convert_refused` says the row does); a
written-off disc, or one with conversion switched off, waits like any other `ok` file. The order
falls back to the row's size. That also puts these discs in front of the failed-to-play ordering
`abde675` added, which only sees files that reach `pending`. Cost: one failed open per unreadable
image per pass. Seven tests; the three that exercise the change fail on the old scanner. AGENTS.md
invariant 17 has the rule.

**Not deployed** (Allan: not until he says). Until it is, these nine wait for a forced conversion
or for a play to fail and the webhook to convert them.

## 2026-10-24: two discs failed in Chrome and the webhook never looked

00:43–00:44 UTC, Chrome on macOS: King Solomon's Mines (1937), The Golden Voyage of Sinbad and
Sinbad and the Eye of the Tiger. The webhook recorded the first (a resume at 14:07 that played
2.3 s and stopped, a plain H.264/AAC direct play; "nothing wrong" was right) and nothing for the
other two, both BR-DISK images that died with "Invalid data found when processing input". Emby's
log shows it posted both stops to unfk and got a 200.

Two things in Emby's stop event, and either one alone loses the play once the other is fixed:

- **`PlayedToCompletion` was true.** Emby cannot probe an ISO, so the item has no `RunTimeTicks`,
  and a stop on an item with no runtime is taken as fully watched: `Played` true, `PlayCount` 1,
  position 0. Both Sinbads now show as watched in Emby. `Tracker.stop` returned on `completed`
  before anything else.
- **The stop's PlaySessionId was not the start's.** Emby Web retried each film twice (direct play,
  `DirectPlayError`, then transcodes), each attempt with a new PlaySessionId (Golden Voyage:
  start `a13cecbf…`, stop `65974ea4…`). So the start was never found and there was no wall clock
  to fall back on.

Fix: `Play.device_key` (session id plus item id) finds the latest start of the same item on the
same device when the PlaySessionId has changed, and a completion with no position past 0 is not
believed: the wall clock measures the play instead, so a client that really played the image
for an hour is still not a suspect. Four tests; the two that reproduce the live sequence fail on
the old tracker. AGENTS.md invariant 28 has the rule.

## 2026-10-24: the disc sweep

Allan asked for one pass that converts every disc instead of two a night. 84 images were still
on disk, 86 of 87 at `convert_attempts` 0. `POST /api/scan/discs` runs `Scanner.run(discs=True)`:
the ordinary enumeration (so a disc that arrived since the last scan has a row), then only disc
images, then only `convert` decisions, with the conversion cap set to the number pending. Written-
off discs are still refused by `convert_refused`. It holds the scan lock, so it never runs beside
a scan, and the scheduler skips its turn while it runs. Its end counts as the last scan finished,
so the next scheduled scan is 24 h after it. AGENTS.md "Disc conversion" has the reasoning.

Space, checked before running it: conversions write beside the image under `/mnt/user/media`.
The media share is cache "yes" with a share floor of about 781 GB, and the cache pool had 716 GB
free (91%), so new media files already go to the array. Recent conversion and shrink output was on
`/mnt/disk2` and `/mnt/disk4`. The array had 34 TB free.

### 2026-10-24 01:22: deployed `1e5aae9`, and the sweep started

CI's test job hung in "Install ffmpeg" until its 10-minute timeout (the apt mirror again; 08bcff7's
run failed the same way), so the image job was skipped and `edge` was still abde675. A re-run of the
failed jobs passed, and the pulled `edge` carried revision `1e5aae9`. Built on lilnasx under its own
tag first, `/app` checked against the build clone (32 files, identical), MakeMKV 1.18.4 answering,
then retagged `edge` and recreated. Image `61ac5ec8`; rollback tag
`unfuckarr-makemkv:rollback-2026-10-24-abde675` (the old `0e4e69e9`); backup
`.unfk-backups/pre-disc-sweep-2026-10-24` (db with its WAL, integrity ok, 18,916 files). This also
deployed b5e4d36, 08bcff7 and d59dc1c, which had been waiting since 10-22.

The restart closed scan 58 as interrupted, 2,222 of 3,393 repairs in (mostly default-audio
transcodes, Vikings). The next scheduled scan takes up the rest. It also interrupted one transcode
and one shrink search, and the start-up sweep removed 88 `*.unfuckarr-*.jpg/png` files, which were
Emby's artwork for a temporary name.

The two Sinbads were unmarked as watched in Emby (`DELETE /Users/{id}/PlayedItems/{item}`).

`POST /api/scan/discs` at 01:23:40 became scan 59: 87 disc rows checked in about two minutes, all 87
pending. F9 went first (biggest, 98.7 GB). It converted in 38 minutes, copying at about
38 MB/s: 150 min, 20 chapters, 22 extras, 83.2 GB, ISO recycled. The Blues Brothers was selected
seven seconds later. At that rate the whole sweep is a day or two of copying.

## 2026-10-31: the sweep stuck on two discs for seven days

Allan asked why the disc repairs were so slow. Scan 59 had done 11 of 87 discs in 187 hours.
The first eight took 35 to 90 minutes each. Monty Python and the Holy Grail then ran from 10-24
08:37 to 10-28 21:41 UTC and failed "no output for 1800s". Star Trek: The Motion Picture started
at 22:03 that evening and was still going three days later. In both, the copy had finished:
Monty Python's settled in the watcher at 11:38 on 10-24, and Star Trek's 83 GB MKV was finalised
at 02:25 on 10-29 (ffprobe 8,203 s, the title's own length). After that, makemkvcon 1.18.4 had
one thread spinning at 100% in user space. It read nothing, wrote nothing to its output and did
not exit. The rip thread sat in `anon_pipe_read`. There is no strace on lilnasx;
`/proc/<pid>/task/<tid>/{io,stat,wchan}` showed all of it.

`rip()` looked at its stall timeout, its eight-hour cap and `cancel` only when `readline()` came
back, and that happens only at EOF. Monty Python reached the stall kill only because its
makemkvcon eventually closed its output without exiting. The sweep holds the scan lock, so no
scheduled scan had run since 10-24 either. Fixed in `06c2936`: the output goes through a queue
and the clock is read every second, as `transcode.run` has done for ffmpeg. A copy MakeMKV
reported at 100% before it hung is kept for `_convert`'s verification instead of being deleted.

### 2026-10-31 21:27: deployed `06c2936`, and the sweep restarted

Edge carried revision `06c2936`. Built on lilnasx as `unfuckarr-makemkv:new-06c2936`. `/app`
matched the build clone (28 `.py` files), MakeMKV 1.18.4 answered, and the version is 1.5.0.
Then it was retagged `edge` and recreated, and was healthy after about 90 s. Image `4f6514e6`;
rollback tag `unfuckarr-makemkv:rollback-2026-10-31-1e5aae9` (the old `61ac5ec8`); backup
`.unfk-backups/pre-makemkv-hang-2026-10-31` (db with its WAL, 18,981 files, integrity ok). While
it was stopped, Monty Python's `convert_attempts` went back from 1 to 0, because this hang spent
it. The restart ended Star Trek's makemkvcon, and the start-up sweep removed its work folder, so
Star Trek copies again.

`POST /api/scan/discs` at 21:28:33 became scan 60: 75 pending, and Monty Python first.

### 2026-11-01: both discs converted, and Star Trek hung again

Monty Python converted from 21:30 to 22:08 UTC. MakeMKV copied it in 37 minutes (three hours last
time) and exited normally. There was no hang, so the new code had nothing to catch. The copy is a
71.8 GB MKV with 3 extras, and the 90.8 GB ISO was recycled.

Star Trek was selected at 22:08:52. Its copy finished in about 95 minutes, and then makemkvcon
hung the same way as before. At 00:13:37 the log said `hung after the copy finished (no output
for 1800s); keeping STAR TREK- THE MOTION PICTURE …`. The kept copy passed `_convert`'s
verification at 8,203 s, title 1 was ripped as its one extra, and it was `convert_done` at
00:13:50. The default-audio transcode then ran over it, finishing at 01:12. The whole disc took
2 h 5 min, where the last attempt was still going after three days. No makemkvcon was left
behind, and the sweep moved on to Underworld.

So the hang is not certain on a given disc: Monty Python hung once and not again, and Star Trek
hung twice. A hang now costs 30 minutes.

## 2026-11-03: Emby's silent refusals, and the tidying that never stuck

Allan asked for the files Emby refuses "but won't say why" to be re-encoded, and for the ones
flagged "needs tidying" to be fixed. 328 files were `incompatible`, every one on an empty
`TranscodeReasons` (Emby 4.10.2 now; 4.9.5 did the same). Asking Emby again with one part of
our device profile relaxed at a time turned 323 of them into direct play: 226 on the audio, 88
on the container (MPEG-TS recordings), 8 on the subtitles (Dark Angel's default forced DVD
subtitle) and 1 on the video. The other five were an AVI and four disc rips, each failing on
two parts at once.

Most of the audio ones were not faults at all. Westworld S04E04 had had its AC-3 default added
at 04:42 that morning; at 18:26 Emby still listed one DTS track and 12,099,700,816 bytes against
12,369,013,883 on disk. A dry run of the new code over all 328 found **197** with Emby's recorded
size out of date. Emby's "Scan media library" had last completed on 10-26 and was sitting at 90%
with no ffprobe running, so nothing replaced since then had been re-read. Neither an item
refresh (default or full) nor `Library/Media/Updated` changed Westworld's record in the half
hour it was watched: the log says it "will be refreshed", queued behind that scan. That one is on
Emby's side.

The rest of the fixes had been failing quietly:

- The Sky at Night and the other HDTV `.ts` captures: every remux to Matroska died on "Can't
  write packet with unknown timestamp" — video, audio or DVB subtitle, whichever came first —
  and `+genpts`, `+igndts` and `-avoid_negative_ts make_zero` all failed the same way. A full
  decode and encode wrote a clean file (120 s in 13 s on the CPU), DVB subtitle included. A copy
  into MP4 also worked, which was not taken: it drops the subtitles.
- MP4 to MKV with a `mov_text` track (The Sandman S02, nine episodes; The Sky at Night 2009):
  Matroska has no `mov_text`, and it was listed as one Matroska could carry.
- Goldfinger: the isolated score is tagged `zxx`, ISO for "no linguistic content". The check
  called that untagged; the fixer, rightly, did not retag it, so the finding came back twice.
- Deep Space Nine S03E21: two default tracks, pl-PL and en-US. The tie-break was channels then
  stream order, so the Polish dub would have won.
- Blazing Saddles and the DTS-only Orphan Black episodes: today's plan works on each (15-second
  dry runs). Their two failures are older than the history that survives, so the counters go
  back to 0 at deploy.

Of the 1,970 "needs tidying" files, 1,538 are `very_low_bitrate` alone and 410
`image_subtitles_only` alone, neither of which a rewrite can change; 16 had something fixable.
The low-bitrate ones are a separate change (a managed replacement through Sonarr).

## 2026-11-03: heavily re-encoded files get a better copy, and keep the old one until it lands

Allan wanted the "heavily re-encoded" files to go looking for a better copy without losing
the one they have. `research` was never going to manage it here. Every Sonarr profile but one
has its cutoff at the floor, so the file on disk already meets it, and an interactive search
for Have I Got News for You S49E07 showed every release refused with "Existing file on disk
is of equal or higher preference". The one release that would have cleared the finding was
720p x264 at 1.5 Mbps, against the file's 0.71 Mbps of HEVC, so it was the same picture in a
worse codec.

So `policy.low_bitrate_action: replace` (default `unfixable`, i.e. unchanged) runs the search
itself, chooses on codec-equivalent bitrate, and grabs with `POST /release`. The *arr may
import our grab by itself, removing the old file, and neither *arr has a recycle bin
(`recycleBin` empty on both). So a hard link of the original goes into unfuckarr's bin first,
and stays there if what was imported turns out worse. The `replacements` table follows each
grab on the intake worker's 10-minute tick. Invariant 30 has the rules.

Cleanuparr runs beside it: queue cleaner every 30 minutes, 3 failed-import strikes, and
qBittorrent its only download client, so it never touches a usenet grab. A torrent grab held
as `importBlocked` would be struck out after an hour or so, and `advance` decides long before
that. I read its config off lilnasx read-only.

The dry run looked at the three largest distinct shows of 1,549 `very_low_bitrate` files, with
real searches and no grab. One would grab: BattleBots S06E02, a 1.96 GB 1080p x265 torrent,
6.27 H.264-equivalent Mbps against 1.98. Two would not: Storyville "Flee" and Voyager's
two-part Endgame. On branch `claude/low-bitrate-replace`; not merged, not deployed, and no
grab has ever been made by it.

Merged with the Emby work as `eefefb5`. On the way in, a kept copy became exempt from the bin's
size limit, its retention sweep and Empty bin while its grab is open (`recycle.held`), and a
ManualImport that never takes is thrown back after an hour instead of blocking the episode.

### 2026-11-03 19:22: deployed `eefefb5`, `replace` switched on

Built on lilnasx as `unfuckarr-makemkv:new-eefefb5` (`825a2193`): `/app` matched the build
clone (29 `.py` files), MakeMKV 1.18.4 answered, version 1.5.0. Rollback tag
`unfuckarr-makemkv:rollback-2026-11-03-06c2936` (the old `4f6514e6`). Backup
`.unfk-backups/pre-emby-refusals-2026-11-03`: db with its WAL, 18,901 files, integrity ok, plus
`config.json` and the recreate script. While unfk was stopped:
- `fix_attempts` went back to 0 for 124 files: 111 `incompatible` and 13 `hygiene`, each with at
  least one finding other than `image_subtitles_only` and `very_low_bitrate`. The 61 left at 2
  have only those.
- `policy.low_bitrate_action` became `replace`.

Healthy about 25 s after `recreate-unfk.sh`.

The first live replacement went through `POST /api/files/recheck?act=true` on BattleBots
S06E02 (0.99 Mbps HEVC 720p). It grabbed "BattleBots 2015 S06E02 1080p HEVC x265-MeGusta"
(1.96 GB torrent, about 3.2× the picture), as the dry run had chosen. `find_grab` named the
download at once, the original's copy in `/media/.recycle` is a hard link (same inode, two
links, so shfs links within the media share), and qBittorrent has it queued.

The first broadcast capture did not go through. The Sky at Night S2019E11 was asked about
again, and the diagnosis found `ContainerNotSupported` itself, as designed. But the plan was a
remux, which died in ten seconds on "Can't write packet with unknown timestamp". Variants on the
same file, written to Matroska on `/dev/null`:

| Variant | Result |
|---|---|
| `-c copy` | fails |
| `-fflags +genpts` | fails |
| `+genpts+igndts`, audio encoded | fails |
| `aresample=async=1` | fails |
| `asetpts` | fails |
| video alone, copied | **fails** |
| audio alone, encoded | passes |
| the real `_reencode` command, 180 s | passes: `hevc_vaapi`, AC-3 224k, the DVB subtitle copied |

So for MPEG-TS there is no smaller job. `plan` now goes straight to `_reencode`
(`UNCOPYABLE_CONTAINERS`), and the first attempt no longer goes on a remux that cannot work.
91 of the library's `.ts` files are `incompatible`.

Six library files are broken downloads from February and March: 0.7 to 10 MB each, against
headers that claim 43 to 85 minutes.
- Silo S01E08
- Once Upon a Time S07E16 and S07E21
- Deadliest Catch S11E01
- Westworld S03E07 and S03E08

They show as `incompatible` or `hygiene` with `very_low_bitrate`, not as corrupt, so the
integrity check is not catching a file that is almost all missing. Left alone; it is a
separate question.

### 2026-11-03 19:35: the first replacement's download, and two things it showed

The BattleBots download finished a minute after the grab. Sonarr left it `importPending` with
"No files found are eligible for import in /data/tv-sonarr/…", and its manual-import list for
the download was empty, though the file was in `downloads/complete/tv-sonarr/` as it should be.
The cause is in the *arrs' setup, not here. Both Sonarr's and Radarr's qBittorrent client is set
to host `192.168.1.2`, while their remote path mapping (`/data/` → `/downloads/`) is for host
`qbt.tail745ddc.ts.net`. The mapping never applies, so the *arr looks for `/data/…`, which its
container does not have. None of Sonarr's last 200 imports came from qBittorrent; they were all
SABnzbd. A torrent grab, ours or anyone's, sits in the queue until something removes it.
Reported to Allan, not changed: it is the *arrs' configuration.

Asking for that download's files with the `seriesId` too, as `manual_import_candidates` did,
brought back the whole series folder, every library episode of it, S06E02's own file among them, with
the right episode id. Had the download been held, `_held_by_arr` would have judged the library's
file and thrown the good download back. Now the candidates are asked for by `downloadId` alone,
and only files under the queue item's own output path are considered. A held download with no
output path waits out the expiry.

### 2026-11-03 19:39: deployed `93f4d08`, and the first broadcast capture re-encoded

Built as `unfuckarr-makemkv:new-93f4d08` (`643ff076`): `/app` matched the clone (29 `.py`), and
MakeMKV 1.18.4 answered. Rollback tag `unfuckarr-makemkv:rollback-2026-11-03-eefefb5`; no
database changes this time. Healthy 15 s after `recreate-unfk.sh`.

The Sky at Night S2019E11 was asked about again with `act`, and went straight to the re-encode.
It took 87 s: `hevc_vaapi` qp 20, AC-3 224k stereo, the DVB subtitle kept and the teletext
dropped. 1,748.76 s long, the same as the `.ts`. 727 MB in, 790 MB out. The `.ts` is in
`/media/.recycle/2026-11-03/`. The row is at `fix_attempts` 3 with `shrink_skipped` set, and
`transcode_awaits_emby` is logged, because Emby's stuck scan has not seen the new file yet. It
now shows only `image_subtitles_only`.

### 2026-11-03 19:50: the *arrs' qBittorrent mapping fixed, and what Sonarr does with our grab

On Allan's go-ahead, remote path mapping 1 in Sonarr and in Radarr went from host
`qbt.tail745ddc.ts.net` to `192.168.1.2`, the host both download clients use. `/data/` →
`/downloads/` stays as it was, and both containers mount `downloads/complete` at `/downloads`.
After one `RefreshMonitoredDownloads`, Sonarr read the BattleBots download at
`/downloads/tv-sonarr/…` and refused it as expected: "Not an upgrade for existing episode
file(s). Existing quality: WEBDL-720p. New Quality HDTV-1080p."

The state stayed `importPending` with that warning, and two refreshes did not move it to
`importBlocked`, which Sonarr 4.0.20 keeps for its own parsing trouble (invariant 24's "matched
by ID"). `replace` waited for `importBlocked` only, so the grab would have sat until it
expired. `replace.held` now counts an `importPending` download whose messages carry one of the
`UPGRADE_REFUSALS`. It does not count "No files found are eligible for import": that means the
*arr cannot reach the file at all, and an empty candidate list would be misread as an empty
download.

### 2026-11-03 20:03: deployed `7e89aed`, and the first replacement landed

Built as `unfuckarr-makemkv:new-7e89aed` (`a3d428db`), `/app` matching the clone. Rollback tag
`unfuckarr-makemkv:rollback-2026-11-03-93f4d08`. Healthy at 19:52.

The first pass after start-up (19:53:28) found BattleBots S06E02 held under `replace.held`, and
the manual-import list for the download alone held the one file. `judge` passed it: 1080p HEVC at
3.13 Mbps (6.26 H.264-equivalent against 1.98), 5,010.97 s, the same as the old file. The
ManualImport came back "Manually imported 1 files". Sonarr put the new file in `Season 6/` as
`…HDTV-1080p.mkv`, 1.96 GB, and removed the old 720p from the series root. The next pass
(20:03:28) found the download gone from the queue and `downloadFolderImported` in its history.
It marked the row `imported`, bumped `files_replaced` to 1, and discarded the hard-linked copy
("its replacement arrived and passed").

So every step is now verified live: search, choice, link, grab, `find_grab`, held state,
candidates, `judge`, ManualImport, history, and letting go of the copy. One thing remains
unverified: an *arr importing a grab by itself, which leads to `imported_worse`.

Cleanuparr had struck the download once, at 19:30, over the old "No files found" warning. The
import came two strikes before it would have removed it.

## 2026-11-15: purple and green — Dolby Vision profile 5, and two files the shrink destroyed

Reported as "Slow Horses S1E1 has an RGB/YUV mismatch" (E2 too), with a screenshot of a magenta
room and green trousers. It is not a tag mismatch. Both are new **Dolby Vision profile 5**
WEB-DLs (`dv_profile` 5, `dv_bl_signal_compatibility_id` 0, no transfer/primaries/matrix): the
base layer is IPTPQc2, so anything that does not decode Dolby Vision shows the IPT planes as
Y'CbCr. E03–E05 of the same season are HDR10 and fine.

A read-only ffprobe survey of all 18,987 files (inside `unfk`, ~25 min): **no RGB matrix on a
Y'CbCr stream anywhere**, 3 BT.2020-SDR Acolyte episodes, 140 `pc`-range files — and **67
profile 5** (Sex Education S3–4, Wednesday, Strange New Worlds, Boba Fett, Spider-Noir,
Bridgerton S2, HotD, Mandalorian, Obi-Wan, two films…), 581 profile 8.1 and 41 profile 7. One
more, House of the Dragon S03E07, has the RPU in every frame and **no** container record, so it
looks like plain untagged HEVC; reading the first frame finds it (0.1–0.4 s). Only 485 files
(untagged 10-bit HEVC with no record) need that read.

**The shrink had been eating them.** `is_hdr` matched side data starting "dolby vision"; ffprobe
calls the stream record "DOVI configuration record", and a profile 5 stream has no other HDR
sign, so it read as SDR. The Pitt S02E08 (shrunk 09-15) and Rings of Power S03E02 (11-11) came
out of the shrink purple and green for good — confirmed by eye from extracted frames, against
an unshrunk neighbouring episode. The recycle bin held only the day's 5 entries, so both
originals are gone: those two need a redownload, not a repair. The Predator (2018), shrunk
09-24, has the same tags (untagged 10-bit, `pc`) but looks like an intended warm grade; left
alone. 65 of the 68 were `unmeasured`, i.e. in the shrink queue. With Allan's go-ahead the live
box had `shrink.enabled` and `shrink.continuous` turned off at 16:20 (the scan's own repair
phase shrinks too — `max_shrinks_per_scan` is 100,000 — so `continuous` alone did nothing) until
this is deployed.

The change is `checks/colour.py` and invariant 31: one finding, `dolby_vision_no_fallback`
(compat, error; info with the new `emby_compat.dolby_vision_clients`), routed to
`unfixable_action`, and four refusals behind it. Checked inside `unfk` against the real files
with the worktree's code on `PYTHONPATH`: Slow Horses E01/E02, HotD E04, Mandalorian S03E04
(an `.mp4`) and the stripped HotD E07 flag, never shrink; HDR10 and SDR files unchanged.

**What fixes the files is not unfuckarr.** No rewrite can, and Sonarr will grab profile 5 again —
the two Slow Horses copies were *Propers*. Sonarr has no custom formats here, so the fix is
TRaSH's "DV (WEBDL)" format at a large negative score (it matches WEB-DL DV without HDR10
fallback), then a re-search. `research` before that format exists just asks for the same thing.
On Emby's side, server tone mapping of profile 5 needs a transcode and is unreliable per the
forums; a Dolby Vision client (Apple TV 4K, a DV TV's own app) is the other way to see these
right.

**A remux keeps the record in Matroska and drops it in MP4.** Measured with `unfk`'s ffmpeg 8.0.1
on a 10 s cut of Slow Horses S01E01: `-c copy` to `.mkv` kept `DOVI configuration record`
(profile 5); to `.mp4` it came out plain `hev1` with no record; to `.mp4` with
`-strict unofficial` it kept it. `build_command` now adds that flag for any Dolby Vision source
copied into MP4. Live `transcode.container` is `mkv`, so no file was stripped this way — HotD
S03E07's missing record came from somewhere else (the release, most likely).

### 2026-11-15 16:41: deployed `0a8e4d4`, shrinking back on, and the two baked files replaced

Built as `unfuckarr-makemkv:new-0a8e4d4` (`d5ad6740`) on top of the published `edge`, whose revision label is the same commit:
`/app` matched the build clone (34 files), MakeMKV present. Rollback tag
`unfuckarr-makemkv:rollback-2026-11-15-7e89aed` (the old `a3d428db`). Backup
`.unfk-backups/pre-dolby-vision-2026-11-15`: online `.backup()` as uid 99, integrity ok, 18,988
files, plus `config.json`, inspect and the recreate script. Scan 69 was stopped first through
`/api/scan/stop`, 41 of 2,961 repairs in; it settled at once.

**Start-up took about five minutes, and read as `unhealthy` for most of it.** Not a hang: the
one thread sat in `request_wait_answer` (a FUSE wait on `/mnt/user`) with an fd open on
`/media/movies` — the watcher adding its inotify watches synchronously, before uvicorn binds,
while spun-down array disks woke one by one. Earlier deploys (15–90 s) found the disks awake.
Look at `/proc/<host pid>/wchan` (`docker top unfk` for the pid) before suspecting the code.

Checked live through `/api/files/recheck`: Slow Horses S01E01 and HotD S03E04/E07 come back
`incompatible` with `dolby_vision_no_fallback` and decision `flag`; Slow Horses S01E03 (HDR10)
is `ok`. `shrink.enabled` and `continuous` went back on once that recheck passed.

**Sonarr and Radarr fell over during this, not because of it.** Both containers were started at
16:48:28 and exited 0 five seconds later (no restart policy), so their tailnet nodes went
offline and every `*arr` call from unfk timed out. Nothing in the deploy touches them; the cause
is unknown. Started again at 17:06 on Allan's say-so and stayed up.

The two files the shrink had baked: **The Pitt S02E08** went through `replace` as it is, which
grabbed `The.Pitt.S02E08.GERMAN.DL.DV.HDR.2160p.WEB.h265-SAUERKRAUT` (2.0x, German + English, so
the default track may be German — nothing here fixes a foreign default). **Rings of Power
S03E02** found nothing: the shrink output is 13.3 Mbps HEVC, and no 2160p release is twice that
H.264-equivalent, because `choose` judges bitrate and this file's fault is colour. Grabbed by hand
instead through the same machinery (`keep_copy`, `grab`, a `replacements` row, id 34) with
`old_mbps` NULL so `judge` skips only the bitrate comparison:
`…S03E02.HDR.2160p.WEB.H265-CAKES`, usenet, 10.7 GB. `replace.advance` takes both from here.

**Converting profile 5 here is not available yet.** `unfk`'s ffmpeg 8.0.1 has libplacebo, Vulkan
and shaderc, and the Radeon 890M's `/dev/dri` is passed in, but the image has no Vulkan driver:
`-init_hw_device vulkan` fails with `VK_ERROR_INCOMPATIBLE_DRIVER`. Mesa's RADV in the image would
be the first step, then proving `libplacebo=apply_dolbyvision=1` output by eye, then an HDR10
encode. **Emby's side cannot fix it either:** its own `ffmpeg 5.1-emby_2023_06_25` has only
`tonemap`, `supertonemap`, `tonemap_opencl/vaapi/cuda`, none of which reads the RPU, and Emby says
direct play to these files anyway.

### 2026-11-15 19:45: the *arr side, and 22 more files with the colour baked in

**Sonarr and Radarr now reject profile 5 WEB releases.** TRaSH's custom format, renamed
`DV (w/o HDR fallback)` in Sept 2025 (it was `DV (WEBDL)`; file `dv-wo-hdr-fallback.json`), was
added to both (Sonarr id 5, Radarr id 1) and scored −10000 in every quality profile. Every profile
has a minimum of 0, so a matching release is refused. The format reads the release title only:
it needs `DV`/`DoVi`/`Dolby Vision` and a WEB source, and it skips titles with `HDR`/`HDR10`/`HDR10+`,
the group Flights, and `hulu`. Checks:
- Sonarr: all 67 files its own mediaInfo calls `DV` match (−10000).
- Radarr: both such files match (`moviefile` shows the score; `movie.movieFile` does not).
- `parse` scores a `DV.H.265` title −10000 and passes `DV.HDR` and `DV.HDR10Plus`.
- A real title is needed for Radarr's `parse` to score at all.

**Side effects:**
- Existing profile 5 files now score below `cutoffFormatScore` 0, so Sonarr and Radarr count
  them as upgradable. RSS will replace them when a clean release turns up, but nothing searches
  for them actively.
- Eight Sex Education S02 files (SiC, `DoVi` with no `HDR` in the name) are really
  `DV HDR10` and match anyway. Same for any other title that omits `HDR`. The cost is only a
  needless upgrade.

`replace.choose` already treats any rejection that is not an upgrade refusal as a skip, so it
now skips profile 5 releases on its own. A dry run picked:
- Andor S02E01: a Vyndros 10-bit re-encode, which may itself be baked.
- Bridgerton S02E02: EDITH's `HDR` release.
- The Electric State: AOC's `SDR` WEB-DL.

**The baked-file sweep earlier today missed most of them.** It asked for 10-bit, untagged, full
range, among files the shrink had touched. Matching the new format against Sonarr's own
mediaInfo turned up files the format matches that Sonarr reads as SDR. A library-wide ffprobe
sweep then found two kinds:
- **8-bit HEVC, `yuvj420p`, full range, no colour tags at all**, 2160p, low bitrate
  (1–4 Mbps). Nineteen files, none touched by unfuckarr's shrink. Their release names say DV,
  and their seasonmates are still live profile 5. Some tool re-encoded them in 8-bit. Mtimes run
  from 2025-05 to 2026-10, and the activity log only goes back to 11-11, so it is unknown what
  did it.
- **Shrink outputs at 10-bit, limited range, untagged.** Strange New Worlds S04E09 and S04E10,
  shrunk 09-18 and 09-24 from DV-named sources. Limited range is why the sweep's `pc` test
  missed them.

Frames show the purple/green cast on Andor S02E01, Bridgerton S02E02, HotD S01E01, Locke & Key
S02E07, SNW S04E09/E10 and The Electric State. MI: The Final Reckoning and Halo S01E05 look
green. Sabrina S02E04 is too dark to call.

The full list, 20 on Sonarr and 2 on Radarr:
- *A Knight of the Seven Kingdoms* S01E01
- *Andor* S02E01, E07, E11, E12
- *Bridgerton* S02E02, E03, E06, E07, E08
- *Chilling Adventures of Sabrina* S02E01, E04, E05
- *Dexter: Resurrection* S01E07
- *Halo* S01E05
- *House of the Dragon* S01E01, E03
- *Locke & Key* S02E07
- *Strange New Worlds* S04E09, E10
- *Mission: Impossible – The Final Reckoning*
- *The Electric State*

Other untagged 4K shrink outputs looked right: Blade Trinity, Futurama S11E05, Scott Pilgrim
Takes Off, and The Wire's upscales.

**unfuckarr cannot see these files.** `dovi_without_fallback` needs Dolby Vision in the file,
and these have none left. There are two signals that would catch them:
- a release title (the *arr's `sceneName`) that names DV with no HDR, on a file with neither a
  DV record nor HDR tags;
- 8-bit full-range untagged HEVC at 2160p.

Neither is built.

### 2026-11-15 20:13: both signals built — `dolby_vision_baked` (not deployed)

`checks.colour.baked` gives a new finding, `dolby_vision_baked` (compat, error), on either signal
above. Invariant 32 has the rules. The release title is now in the inventory: `ArrClient.library`
reads `sceneName` (Radarr's `movie.movieFile` carries it when it has one, 135 of 412; Sonarr
14,077 of 18,692), `files.release` keeps it, and every `check_file` caller passes it on.

Routing: `decide` sends it to the new `policy.baked_colour_action` (`unfixable` by default,
`replace` to grab), otherwise to `unfixable_action`. On the live settings (`unfixable_action:
flag`) a deploy only flags them. `replace` judges a colour replacement on its colour: no bitrate
gain asked, DV-without-HDR titles refused, `old_mbps` NULL. `judge` refuses any download that is
baked by either signal, whatever the switch.

**Checked inside `unfk`** with the worktree's code served from memory (nothing written to the
box): a probe and `colour.check` on every file whose release names DV without HDR (127), every
other file whose stored probe says `yuvj420p` or `pc` (21), and the named comparison sets (79).
- **20 of the 22 flag.** Andor S02E01 and E07 were missing from disk and Bridgerton S02E02 was
  HDR10 by then: the other session's replacements (`replacements` 40–47, grabbed 20:04–20:07)
  had landed. `check_file`, `decide` and `judge` then passed the new files.
- Signals per file: release only for SNW S04E09/E10 and Sabrina S02E04 (10-bit, `pc`); shape
  only for Halo S01E05, HotD S01E01 and The Electric State (no `sceneName`); both for the rest.
- **None of the good ones flag:** Blade Trinity, Futurama S11E05, all 8 Scott Pilgrim Takes Off,
  all 60 The Wire.
- **Not flagged, correctly:** Sherlock S02E01–E03 (8-bit full range at 2160p, but tagged PQ).
  Also 107 DV-titled files that still carry a record (`dolby_vision_no_fallback`), HotD S03E07
  (RPU in the frames), and the 1080p/720p full-range BT.709 files.
- **Two more flag:**
  - **The Pitt S02E08** is the shrink's baked output, its SAUERKRAUT replacement still on the
    way, so that one is right.
  - **The Predator (2018)** is a shrink output (09-24) of
    `The.Predator.2018.1080p.DSNP.WEB-DL.DDP5.1.Atmos.DV.H.265-OnlyWeb`: 10-bit, `pc`, untagged.
    This morning's sweep called it "an intended warm grade". But the shrink took it as SDR, so
    its source carried no HDR tags, and a DV-named WEB-DL with no HDR tags is profile 5. It
    has The Pitt's exact pattern: a DV-named source, shrunk, now 10-bit, `pc` and untagged. So
    it is probably baked. Worth an eye check against a known-good frame before replacing it.

With `baked_colour_action: replace`, a dry `decide` on SNW S04E09, Halo S01E05 and The Electric
State gives `replace`. As replacements, `judge` refuses all three.

Left as they are:
- After an import, `files.release` keeps the old title until the next scan re-enumerates. A watch
  folder arrival in that window is judged against the old name. It only matters for an untagged
  replacement, and `replace.blocked`'s cooldown stops a second grab.
- A 10-bit re-encode of a profile 5 source can pass `choose`'s colour mode, as the Vyndros Andor
  S02E01 might have, and is caught only if it arrives with one of the two signals. That Vyndros
  file turned out tagged HDR10.

### 2026-11-15 23:30: how the replacements went, and Slow Horses

Rows 34–62 have all settled. Every imported copy had its codec, tags and side data probed, and
two frames (at 30% and 60%) were checked by eye.

**20 landed with the right picture:**

| Kind | Files |
|---|---|
| HDR10 | Rings of Power S03E02, Andor S02E01 and E12, Bridgerton S02E02 and E03, Sabrina S02E04, HotD S01E01 (with mastering metadata) |
| DV + HDR10 hybrid | Andor S02E07 and E11, Bridgerton S02E06, HotD S01E03 |
| SDR, tagged BT.709 | Knight S01E01, Bridgerton S02E07 and E08, Sabrina S02E01, Locke & Key S02E07, MI: The Final Reckoning, The Electric State, The Pitt S02E08 |

- The SDR copies are what `choose` picked from titles with no `HDR` in them. Their colour is
  right but they have no HDR. A later HDR upgrade is optional.
- **HotD S01E03 defaults to French audio.** It is QTZ `MULTi VFI`: French audio and French forced
  subtitles are the defaults, and English is audio track 2.
- **Sabrina S02E05 defaults to Portuguese audio** (see below).
- Neither default was changed. There is no mkvtoolnix on lilnasx, on the host or in any
  container. Emby's per-user preferred audio language picks English whatever the flag says.

**8 downloads failed:**

| Cause | Files |
|---|---|
| Incomplete usenet post. SABnzbd: "Aborted, cannot be completed". | SNW S04E09/E10 (SAUERKRAUT), Slow Horses S01E01/E02 (CRFW on NZBFinder) |
| Public torrent stalled and was marked failed at :00 or :30 | Sabrina S02E05, Dexter S01E07, Halo S01E05, The Predator |

Usenet is fine in general: most of today's grabs came through SABnzbd. Posts two or more years
old of popular shows are the ones that come back incomplete. Slow Horses S02E02's REPACK failed
four times before one imported.

**Sonarr fixed four of them by itself.** After each failure, its failed-download handling searched
and imported an alternative. It could do that because those files are not REPACKs.
- SNW S04E09 and E10: 8-bit BT.709.
- Dexter S01E07: 10-bit BT.709.
- Sabrina S02E05: DV + HDR10, but Portuguese is the default audio.

All four frames look right.

**Halo S01E05 and The Predator were still baked**, with green frames. Both were grabbed again by
hand (`replacements` 63–64):
- Halo: GGEZ `HDR.2160p` (kickass, 108 seeders).
- The Predator: NTG 1080p AMZN (TorrentLeech, 36 seeders).

**Slow Horses S01E01/E02 are live profile 5** (NTb `REPACK ... DoVi`), the files that started all
this. Sonarr can never upgrade them on its own:
- The custom format scores them −10000, but Sonarr ranks revision above custom-format score.
- So it refuses every clean release with "Existing file on disk is of equal or higher revision:
  v2".
- This applies to any profile 5 file that came as a REPACK or PROPER. It needs a hand grab, or
  `replace` once `baked_colour_action`/`dolby_vision_no_fallback` routing grabs on colour.

**unfk has no `files` rows for five series:** Slow Horses, Black Doves, Killing Eve and Honey (all
added 11-14), and Cunk on Cinema (added 11-03), 85 episodes in all. No full scan has finished since
(scan 69 was stopped). So the two Slow Horses rows (59–60, then 61–62) were built from Sonarr's
IDs. `replace.advance` works from the `replacements` row alone, so judging and import are
unchanged.

The first grab was CRFW's DV+HDR10 hybrid on usenet, and both posts were incomplete. The second
was the same release from TorrentLeech, with 31 and 13 seeders. For an old, popular episode, a
private-tracker torrent is the safer pick.

Both copies were imported by `replace.advance` at 23:49 ("better in every way measured"):
- HEVC 10-bit, PQ/BT.2020, Dolby Vision profile 8.1 on an HDR10 base, English audio.
- Frames at 25%, 50% and 75% show natural colour.
- The old REPACK files are gone.
- Emby's item for each episode points at the new file, with "DolbyVision Profile 8.1 (HDR10
  compatible)".

Halo S01E05 and The Predator (rows 63–64) were still downloading at the time of writing.

## 2026-11-23: Emby opens on the FIRST audio track — and the promotion that never moved it

**The finding.** The incompatible list had ~30 files that unfuckarr had "fixed" two or three
times each and given up on: Penny Dreadful (26 episodes), The Hobbit BR-DISK, Cosmos S01E06, The
Last of Us S01E08/09, The Sopranos S02E06, Westworld S03E07/08. Every one had a playable AC-3
track that was flagged default but was **not first**. Asked directly (PlaybackInfo as the admin
user, PlayDefaultAudioTrack on, no language preference):

| file | audio | Emby picks | direct play |
|---|---|---|---|
| Penny Dreadful S01E01 | truehd, **ac3\*** | track 1 (truehd) | no |
| same, `AudioStreamIndex` = ac3 | | | **yes** |
| Penny Dreadful S02E07 | **ac3\***, truehd | track 1 (ac3) | **yes** |
| The Dark Knight, Terminator 3 | ac3\* first, truehd later | track 1 | yes |

So invariant 27's premise — "Emby opens a file on its default track" — was wrong; it opens on the
first. The 2026-10-12 Battlestar measurement could not tell the two apart (DTS was both default
*and* first). `_fix_default_audio`'s promote path flipped flags only, so for these files it was a
remux that changed nothing Emby reads, and the escalation re-encoded the picture and kept the
TrueHD first as well (Penny Dreadful S01E01, 2026-11-17: H.264 remux → HEVC, still refused).

**The fix.** `transcode.audio_order` writes the plan's chosen default as output audio 0 (an added
track already went there); `build_command` maps tracks explicitly when the order changes and
routes every per-track option through a source→output index map. `compat.audio_leads` makes the
local check judge the first track as well as the default, so the post-transcode re-check — which
never asks Emby — can now tell a flag flip from a real fix. `_reencode` asks the same question.

**Not covered by this:** the files above are at `fix_attempts` 2–3, so they need the counter
reset (`UPDATE files SET fix_attempts=0 …`) before a forced or scheduled transcode will touch
them — `force_action` does not bypass `MAX_FIX_ATTEMPTS`. At attempts 0 the plan is "move audio
track N first as the default": a stream-copy remux, nothing re-encoded.

**Also learned in the same sweep:** Once Upon a Time S07E14 (DTS only) is container-damaged from
~1.1 GB ("Element … exceeds containing master element"), so every rewrite comes out 906 s of
2591 and `_verify_output` rightly refuses it — the integrity check never flagged the source. A
file stuck at the cap with `transcode_output_bad` is worth a full read before another attempt.

## 2026-11-24: a new file under an old name inherited the old file's history

**What happened.** Cosmos (2014) S01 had held the 1980 series since March: two failed usenet grabs
of the genuine remux, then Sonarr took the 1980 CHX pack for the 2014 series and called it an
upgrade. Those 13 files were recycled and the BONZO remux grabbed instead. It imported at 02:39
under the **same filenames**. `sync_inventory` upserts on path, and the watch folder acts on the
row as it stands, so each new episode came with the 1980 file's `fix_attempts` (0–3) and stale
`arr_id`:

- E04–E06, E09, E10 and E12 were refused ("already transcoded 3 time(s)").
- E03 and E08 were at attempts 1. `_transcode` escalates a refused file at attempts ≥ 1 to a full
  re-encode, so a pristine H.264 remux became HEVC when all it needed was an AC-3 track. E03
  finished and was restored from the bin; E08 was cancelled at 97%.

The rows were reset by hand and E03–E13 re-run through `/api/files/recheck`. Each took the cheap
fix (AC-3 5.1 added as track 0, DTS kept). Afterwards Emby reported direct play for all 13.

**The fix (invariant 33).** `scanner.forget_replaced` clears the per-file history when the size
on disk differs from `checked_signature`, and logs `file_replaced` with what it forgot. Every path
that reads a row before checking or acting calls it. `_move_db_row` and `recycle.restore` now sign
the file they put in place, so unfuckarr's own swaps and the UI's restore are never mistaken for an
outside replacement. Size only, because a mtime-only change is a mover or a `touch`. Forgetting
`shrunk` on one of those would shrink the file twice.

**Not covered:** `arr_id` stays stale until the next scan's enumeration. A redownload decided by
the arrival check before that scan still recycles the file, but `delete_file` is sent the old
episode-file id and fails (`arr_delete_failed`). Sonarr then believes the episode is present until
its own rescan, which is exactly what invariant 1 exists to prevent. It takes an outside
replacement that is itself broken, before a scan has run, so it is rare. The fix would be to look
up the current id when the stored one is refused.

## 2026-12-05: twenty "incompatible" files that were cut off, and the check that could not see it

Asked why 56 `incompatible` files were not being processed. None was queued; all had been decided:
35 Dolby Vision with no fallback (flagged by design, `unfixable_action: flag`), Van Helsing's ISO
(one failed conversion on 11-24, MakeMKV silent for 1800 s, `MAX_CONVERT_ATTEMPTS` 1), and **20
at `fix_attempts` 2**.

**Those 20 are truncated, not incompatible.** The header claims the full runtime and the data
stops early: Once Upon a Time S07E16 is 716,800 bytes of a 43-minute remux. Every transcode came
out short (`transcode_output_bad`, "output is 1890s against a 2592s source", identical on both
tries, in the 10-22 to 11-17 backups), `_verify_output` refused it, and the brake wrote the file
off. Integrity never noticed: duration comes from the header, and the live box runs `depth: quick`,
which returned before any decode. All but three have March 2026 mtimes and sizes that are exact
multiples of 102,400 bytes, so one interrupted copy or restore is the likely source.

**Fixed:** `integrity._truncation_check`, at every depth. `probe.tail_reach` seeks to the last
2.5% of every non-disc file; a file whose data does not reach within 5% of its header duration is
then read end to end by `probe.demuxed_duration`, and only if that agrees is it `truncated`
(error, so `corrupt`, so `corrupt_action`; not repairable). See the invariant in AGENTS.md. The
first version of the confirming read used ffmpeg's `out_time`, which is `N/A` on the two Westworld
stubs; it is ffprobe's packet timestamps now. 8 new tests, 695 pass.

**Trial on the live library** (read-only, throwaway container, media mounted `ro`):

- All 20 flagged, 10% to 100% short.
- 300 files sampled from `ok`/`hygiene`/`unmeasured` (150 mkv, 150 mp4): 299 cleared by the seek
  alone, median 0.14 s, p95 0.27 s, one outlier at 98 s. **One flagged, and it is real:** Bar
  Rescue S09E32, 204,288,000 bytes, 3 min of 42, ffprobe itself says "File ended prematurely".
  So more of these are sitting in `ok`; at 1 in 300 expect a few dozen across the library, and
  expect them to turn `corrupt` and be re-searched as scans reach them.
- The confirming read is disk-bound: up to 5 min for a 9 GB file on the busy array.

**Deployed 2026-12-05 07:48.** `unfk` runs **`a718759`** (1.6.0), image `fd62ad97`; the previous
one is `unfuckarr-makemkv:rollback-2026-12-05-b8b7695`. Backup at
`/mnt/user/appdata/.unfk-backups/pre-truncated-2026-12-05/` (online `.backup()` as uid 99,
`integrity_check ok`, 19,379 files, plus `config.json`, inspect and the recreate script). Healthy
about 25 s after `recreate-unfk.sh`. The recreate interrupted one shrink (Dark Matter S02E04, 53%).
Verified with `recheck act=false`: Once Upon a Time S07E16 reads `corrupt` / `truncated`, 100%
short. Nothing else was rechecked or acted on by hand: the other 19, and whatever else is cut off,
turn `corrupt` and are re-searched as the scheduled scan (next 12-06 06:00 UTC) reaches them.

## 2026-12-17: Dolby Vision profile 5 re-searched; forced research fixed for Sonarr files

**The re-search.** All 63 files with an open `dolby_vision_no_fallback` finding were asked for a
better release: Wake Up Dead Man in Radarr, and 62 episodes in Sonarr as one `EpisodeSearch` per
series (14). None had been re-searched before. Within minutes Sonarr had grabbed HDR releases for
The Mandalorian S03E04 and Obi-Wan Kenobi S01E02 (Italian again), and Radarr an iTA-ENG HDR release
of Wake Up Dead Man, whose default audio needs checking once it lands. A REPACK/PROPER profile 5
file still needs a hand grab: Sonarr ranks revision above custom format score.

**The bug it turned up.** The UI's forced `research` (`POST /api/files/action`) failed on every
Sonarr file with `invalid literal for int() with base 10: '['`. `service.force_action`, `recheck`
and the watch folder hand the remediator the row as SQLite stores it, with `arr_episode_ids` still
a JSON string, and `_research` did `int(e)` over its characters. `_redownload` would have passed
the string on. Both use `replace.episode_ids` now, which takes either form (311dea8, one new test,
696 pass). The 62 episodes went through a one-off script that called `ArrClient.search` with the
ids decoded and wrote the same `last_research` bookkeeping as `_research`.

**Deployed 2026-12-17 12:10.** `unfk` runs **`311dea8`**, image `3a8bf800`; the previous one is
`unfuckarr-makemkv:rollback-2026-12-17-a718759`. Backup at
`/mnt/user/appdata/.unfk-backups/pre-force-research-2026-12-17/` (online `.backup()` as uid 99,
19,379 files, plus `config.json` and the recreate script). One shrink analysis (The Shards S01E05,
CRF search) was cancelled through the API before the stop. Verified with a forced `research` on
Bridgerton S02E01 through the live API: "asked sonarr to look for a better release". Its
`last_research` was cleared by hand first, because the cooldown answers before the ids are read.

## 2026-12-18: scans aborted for a day while the header said every service was fine

**What happened.** Scans 102 (scheduled, 12-18 06:52) and 103 (manual, 14:34) both aborted with
"no library could be enumerated". The container log alone said why: `sonarr unreachable: timed
out`, then the same for radarr. About 05:46 sonarr, radarr, prowlarr, sabnzbd, bazarr and autobrr
had restarted together, and Unraid's Tailscale hook, which installs Tailscale with `apk` at every
container start, hit a DNS failure (`DNS: transient error`) and printed "Starting container without
Tailscale!". unfk reaches both *arrs only at their `*.tail745ddc.ts.net` addresses, so even
`system/status` got a connect timeout. A `docker restart` of the six, with DNS working again,
brought them back on the tailnet, and scan 104 enumerated 2,914 files to check.

**Why it took a day to notice.** `refresh_services()` ran at startup and on a settings save only,
so the header kept the verdict from 12-17 12:09 (the last deploy) and showed Sonarr and Radarr as
OK all through the outage.

**The change.** Every scan now re-checks Sonarr, Radarr and Emby before it starts, and the
scheduler re-checks them every 5 minutes (`SERVICE_CHECK_INTERVAL`), each check with a 10 s
timeout (`SERVICE_PING_TIMEOUT`) so a service that is down cannot hold the scheduler's 30 s tick. A
failure in that check is logged and never stops a scan. An aborted enumeration now names its
causes: "no library could be enumerated: sonarr: sonarr unreachable: timed out; radarr: …". Four
new tests in `tests/test_service_health.py`; 700 pass.

**Deployed 2026-12-19 ~06:20.** `unfk` runs **`0614c23`** (label `com.stoatworks.app-revision`,
verified with `docker exec unfk python -c "import unfuckarr.service as s; print(s.SERVICE_CHECK_INTERVAL)"`
→ 300.0). Previous image tagged `unfuckarr-makemkv:rollback-2026-12-19-311dea8`. Backup at
`/mnt/user/appdata/.unfk-backups/pre-service-check-2026-12-19/` (online `.backup()` as uid 99,
integrity ok, 19,379 files, plus `config.json`, the recreate script and `docker inspect`). Deployed
after scan 104 finished; the shrink worker's analysis of The Bear S03E01 was cancelled through
`POST /api/files/cancel` before the stop and picked up again after the restart. All three services
report OK from the new code.

## 2026-12-19: six replacements closed as "vanished" by one read of a restarted Sonarr's queue

At 03:11, six minutes after Sonarr was restarted to bring it back onto the tailnet, the replacement
pass found rows 195–197 and 199–201 in neither Sonarr's queue nor its history verdicts and closed
all six as "left the queue without being imported". Sonarr had not yet caught up with its download
clients, so its queue read empty. 199–201 failed in Sonarr later (two marked failed by hand, one
repair failure), so only their label was wrong. 195–197 were finished downloads still in the queue
as `importPending`, held for unfuckarr's check that would now never come.

They were reopened by hand at 08:34 (state `grabbed`, fresh held copies 20109–20111), but by then
**Cleanuparr's QueueCleaner had already removed all three at 07:00 UTC as `FailedImport`** and
started its own re-search; Sonarr records that as "Manually marked as failed". The next pass
closed them as `failed`, correctly, and discarded the held copies because the originals were still in
place. Cleanuparr strikes any download that sits in `importPending`, which is what unfuckarr's held
downloads look like. Normally unfuckarr checks them within 10 minutes, so this happens only when
unfuckarr cannot reach the *arr, as here (21 hours).

**The change.** A grab missing from the queue with no import or failure in the history now has
`missing_since` recorded (new column, migrated) and is called vanished only if it is still missing
`VANISH_CONFIRM_SECONDS` (30 min) later. Seeing it in the queue again clears the mark. A verdict in
the history still settles it on the first read. Two new tests and one updated; 702 pass.

**Deployed 2026-12-19 ~09:00.** `unfk` runs **`a1046b8`** (label `com.stoatworks.app-revision`;
`docker exec unfk python -c "import unfuckarr.replace as r; print(r.VANISH_CONFIRM_SECONDS)"` → 1800;
`replacements.missing_since` present after the startup migration; 2 open replacements). Previous
image tagged `unfuckarr-makemkv:rollback-2026-12-19-0614c23`. Backup at
`/mnt/user/appdata/.unfk-backups/pre-vanish-confirm-2026-12-19/` (integrity ok, 19,379 files, 204
replacements, plus `config.json`, the recreate script and `docker inspect`). The Upstart Crow S02E06
shrink was cancelled at 28% before the stop and restarted by the worker afterwards.

## 2026-12-29: replacements that were another episode

`replace` trusted the episode number. For American Dad, Family Guy and 8 Out of 10 Cats, many
releases use a different numbering (Disney+'s, the broadcaster's), so files for S04E01–16 landed in
S05E01–16 and so on. Most came from a bulk run driven through `replace.start` by hand that day; at
least eight came from the ordinary scans of the weeks before. Each passed `judge` (same length,
better bitrate), which discarded the copy of the original. All but one were replaced by title
the same day; 8 Out of 10 Cats S20E10 has no correct release and is missing.

**The change** is invariant 34: `episode_titles`, asked by `choose`. Replayed over the live
`replacements` table it refuses all 39 rows known to be wrong and accepts none of them. What it
costs: releases with no title (193 rows, mostly 8 Out of 10 Cats and Bob's Burgers, whose titles
releases never carry) and alternative titles ("Bar Mitzvah Hustle").

Seen the same day and **not** changed: a file shrunk to under 1 Mbps at VMAF 92 is flagged
`very_low_bitrate` and replaced again; `choose` does not look at language, and OldT releases put
Czech audio first with nothing in the name (**language fixed the same day, below**).

**Deployed 2026-12-29 ~18:35.** `unfk` runs **`c8b2fdd`** (label `com.stoatworks.app-revision`).
Checked on live releases for American Dad S03E06 "Iced, Iced Babies": the old rule chose
`S02E06-Stan.of.Arabia.2`, the new one a release of the right episode (a German dual-audio one: the
language gap above is real). Rollback tag `unfuckarr-makemkv:rollback-2026-12-29-a1046b8`; backup in
`/mnt/user/appdata/.unfk-backups/pre-episode-title-2026-12-29/`.

**The MakeMKV layer no longer builds.** makemkv.com now offers 2.1.0 and both URLs for the 1.18.4
tarballs answer 404, so `docker/makemkv/Dockerfile` fails. 2.0.0 segfaults on this library's images and
2.1.0 is untested. This image is the published `:edge`'s `/app` copied over the rollback image, which works
only while the dependencies and the base are unchanged. Keep that rollback tag: it holds the last 1.18.4.
(**Fixed the same evening, below.**)

**The language check, same evening** (invariant 35, `release_language`). Its name half was run over the
13,534 + 1,475 TV release names the library already holds: what it refuses is dubbed or multi-language, apart
from episode titles with a language in them, which `start` passes in to be left out. That count
is worth knowing by itself: about 1,480 TV files came from releases named as foreign or
multi-language. Nothing here acts on files already in the library.

**Deployed 2026-12-29 evening.** `unfk` runs **`bb6015a`**, again as `/app` over
`rollback-2026-12-29-a1046b8`. For American Dad S03E06 it now picks the plain English playWEB release
where the build before chose `GERMAN.DL`. Rollback tag `rollback-2026-12-29-c8b2fdd` (title check, no
language check); backup `/mnt/user/appdata/.unfk-backups/pre-language-check-2026-12-29/`.

**MakeMKV 2.1.0, same evening: the real build works again.** `docker/makemkv/Dockerfile` is pinned to
2.1.0 (hashes from its signed list, signature good, key `2ECF…2697`). 2.1.0 does not have 2.0.0's
segfault: on the three images left in the library (all UHD, no `AACS` folder) 2.0.0 exits 139 on each,
and 2.1.0's title lists, `select` choices and two ripped extras match 1.18.4's exactly. Details in
`docker/makemkv/README.md`. A stale pin fails as a sha256 mismatch, because `/download/` redirects an old
version to the current file. Deployed later that evening, below.
No full feature has been converted on 2.1.0, so watch the first one.

**Deployed 2026-12-29 23:25: MakeMKV 2.1.0.** Allan approved it. `unfk` runs **`bbd92d0`** (same `/app` as
`bb6015a`, 36 files identical), a real `docker/makemkv/Dockerfile` build again, not an overlay. Healthy
after about 150 s; env, mounts, devices and caps match the old container's; in the live container
`makemkvcon` reports 2.1.0 and reaches `TCOUNT` on Fast & Furious. Rollback tag
`unfuckarr-makemkv:rollback-2026-12-29-bb6015a` (1.18.4); backup
`/mnt/user/appdata/.unfk-backups/pre-makemkv-2.1.0-2026-12-29/` (online `.backup()` as uid 99, integrity
ok, 20,241 files). The restart interrupted one shrink quality search and nothing else.

`/root/recreate-unfk.sh` no longer exists: the box rebooted at 13:24 that day and `/root` is a RAM disk.
Use the copy in the newest `.unfk-backups/` folder (its comments still describe 1.18.4).
