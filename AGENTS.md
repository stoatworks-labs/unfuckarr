# AGENTS.md — unfuckarr

Onboarding for an LLM or a newcomer. `README.md` is the user-facing document; this is the *why*.

## What this is

A Docker service that validates a Sonarr/Radarr media library against Emby and repairs it
unattended — transcoding, remuxing, or deleting-and-re-searching. Python 3.12, FastAPI, SQLite,
vanilla-JS web UI (no build step), ffmpeg via subprocess.

## Mental model

```
scanner.collect_library()      → inventory from Sonarr/Radarr APIs + extra paths
  ↓
scanner.check_file()           → integrity → (emby direct-play OR local compat) → hygiene → efficiency
  ↓                              produces CheckResult: a list of Findings with categories
remediation.decide()           → CheckResult + Policy → Decision (none|flag|transcode|repair|shrink|convert|research|replace|redownload)
  ↓
Remediator.apply()             → transcode.plan() → build_command() → run() → verify → replace
                                 or: quality.search() → encode → quality.verify() → replace
                                 or: makemkv.titles() → select() → rip() → verify → replace + extras/
                                 or: recycle.store() → arr.delete_file() → arr.blocklist_last_grab()
                                 or: replace.start() → arr.releases() → choose() → recycle.keep_copy() → arr.grab()
```

`Scanner._remediate()` sits between decide and apply and holds the safety brakes.

A failed play in Emby arrives by webhook and is investigated before anything decides (invariant 28):

```
api.emby_webhook → playback.PlaybackWatcher.handle()
  ↓
Tracker.stop()                 → a suspect: stopped within max_seconds of where it started
  ↓                              (queued; one worker)
investigate()                  → Emby's ffmpeg log → check_file → decode where it stopped
  ↓
decide() → _not_for_this()     → the action worker, one at a time → Remediator.apply(),
                                 within max_actions_per_day
```

The queue path is separate and touches no library file:

```
intake.IntakeWatcher.run_pass()
  ↓
arr.queue()                    → every queue record from both *arrs
  ↓
intake.normalise()             → QueueItem, path-mapped to what this container can see
  ↓
intake.triage()                → pure; working | manual | unrecognised. NEVER bad_release
  ↓
intake.inspect()               → opens the files; the ONLY route to bad_release (invariant 23)
  ↓
arr.remove_from_queue()        → remove + blocklist + let the *arr re-search, in one call
```

A replacement grab is followed on the same worker's tick, whether or not intake is enabled
(invariant 29):

```
replace.advance()              → every open row in `replacements`, against one queue read per *arr
  ↓
held by the *arr?              → judge() the download → ManualImport, or remove + blocklist, no re-search
imported by the *arr itself?   → judge() what it imported → imported, or imported_worse (the copy stays)
failed / vanished / stuck      → recorded; the old file was never touched
```

The watch folder path is the same pipeline with a different trigger:
`watcher.WatchManager` → settle timer → `service._check_arrival()` → `check_file` → `decide` → `apply`.

## Load-bearing invariants

Break any of these and the failure is quiet and expensive.

1. **Deletes go through the *arr API, never `os.unlink`.** `os.unlink` leaves Sonarr believing
   the episode is present until its next rescan. The only exception is a file no *arr owns.
2. **Blocklist before search.** `POST /history/failed/{id}` blocklists *and* searches. A plain
   search re-grabs the same broken release. `blocklist_last_grab` returning `False` (no grab in
   history — a hand-imported file) is normal, and the caller falls back to a plain search.
3. **`Remediator._verify_output` must run before `transcode.replace`.** ffmpeg exits 0 having
   written a file with no video stream often enough to matter.
4. **The two brakes in `Scanner._remediate` are the point of the whole design.** An unmounted
   array makes every file fail every check. `abort_if_failure_ratio_over` catches that;
   `max_actions_per_scan` caps the damage if it does not. Do not "optimise" them away.
   **The abort ratio is measured against the library, not the worklist** — `_remediate` takes a
   `population` (every file the pass knows the state of), because `needs_check` deliberately
   re-queues known-bad files. Divide by the re-probed count and the brake becomes self-locking:
   the pass after a scan that found real problems consists of almost nothing *but* known-bad
   files, so the ratio reads 100% and every scan aborts for ever. That is not theoretical —
   live it ran 8 scans and took **zero** actions, escalating 62% → 100% as the worklist shrank
   to exactly the files it had already flagged.
5. **Hygiene findings can never delete.** `Policy.hygiene_action` is typed `none|flag|transcode`
   — the literal type is the enforcement, and `test_hygiene_never_deletes` asserts it.
6. **`CheckResult.status` priority is deliberate**: corrupt > incompatible > hygiene. A file that
   is both corrupt and incompatible must read as corrupt, because that is the finding that
   decides what happens to it.
7. **Emby's verdict wins over the local codec table.** When `check_direct_play` returns `True`
   (Emby answered), `compat.check` is skipped entirely so the two cannot contradict each other
   in the UI. `colour.check` runs regardless: Emby says yes to a Dolby Vision file with no
   fallback, and that yes is how the purple picture reaches the screen (invariant 31).
8. **Only `/config` is chowned at start.** Recursively chowning a 40 TB media mount on every
   container start is how someone loses an evening.
9. **A transcode must be confirmed to have fixed the finding.** `_confirm_fixed` re-checks the
   replacement, and *every* outcome short of a verified fix goes through
   `Remediator._count_attempt`: a run that fails, an output that fails verification or vanishes
   before the swap, and a re-check that still shows the findings the transcode was meant to
   clear — hygiene included, because a hygiene-triggered remux whose warnings survive has fixed
   nothing. Only a user cancel does not count, and a redownload resets the counter (the
   replacement is a different file). Nor does a stand-down: `_transcode_superseded` re-stats the
   file against the probe the plan came from, and re-reads the counter, on getting the slot,
   after the run and before the recycle. A file that moved meanwhile is not the one measured,
   and a failed repair on it would otherwise fall through to a redownload of whatever replaced
   it. At `MAX_FIX_ATTEMPTS` (2) `_transcode` refuses. Without
   this, a transcode that does not clear the finding is redone on *every* scan, for ever, with
   nothing in the log saying why — live proof: 86 identical remuxes of one film (2026-08),
   because the hygiene path and the failure paths never counted.
10. **A shrink is measured at both ends, and nothing else in the codebase works this way.**
    Every other action fixes a *fault*; `shrink` re-encodes a file that is perfectly good, so the
    only thing that justifies it is proof. `quality.search` finds the largest CRF still meeting
    the target on sampled windows, and its projected saving must clear `min_saving_pct` before a
    single frame of the real encode runs. Then the **finished file** is checked again: it must be
    that much smaller *and* still score at the target when measured against the original
    (`quality.verify`). Failing either, the output is deleted and the source is untouched. Do not
    "optimise" the second measurement away because the first one passed — the sample search
    genuinely lands over the line and the full encode genuinely misses it (observed: samples
    92.0, full encode 90.3, output correctly discarded).

11. **A file is shrunk at most once, ever.** `files.shrunk` and `files.shrink_skipped` are both
    permanent, and `checks/efficiency.check` returns nothing for a file carrying either. Without
    that, an encode gets re-encoded — a second generation of loss for a fraction of the saving —
    and a file the search has already priced gets priced again, for hours of CPU, to reach the
    same answer. `Decision.force` (the UI's Shrink button) reopens a *skipped* file, because the
    settings may have changed; it never reopens a *shrunk* one, because generation loss does not
    become untrue.

    The markers are only as good as the row the job reads, and every caller reads it *before*
    waiting for the slot. So `Remediator.apply` allows **one job per file** (`busy_paths`; a
    second caller stands down at once, and the continuous worker's candidate query skips a busy
    file rather than spin on the refusal), and `_shrink` re-reads the row and re-stats the file
    against the probe's `size`/`mtime` (`_superseded`) when it gets the slot, after the search,
    after the encode and before the swap — standing down, counting nothing, if either moved.
    Without both, the watch-folder arrival and the worker shrank the same file within minutes at
    least 48 times (2026-08-26 to 10-12): the second job's search sampled the original, the first
    swapped its output in, and the second encoded *that* and counted the saving a second time.

12. **The measurement is the gate — nothing decides in advance which files are "too big".**
    An earlier version of `checks/efficiency.py` selected candidates by video bitrate against a
    target for their resolution. That is a guess about how an encoder will behave on content it
    has not seen, and it is wrong in both directions: it condemns grain-heavy 35mm that will not
    compress and waves through a lazy encode that would halve. `EfficiencyConfig` now decides
    only whether the *search is worth spending* (size floor, duration floor, HDR, a codec skip
    list that is purely a cost optimisation); `min_saving_pct` and the quality target decide
    everything else. `target_mbps` survives only to **order** the backlog fattest-first, because
    the per-scan cap means the order decides which savings land this month and which land next
    year. Do not reintroduce it as a filter.

13. **The shrink worker selects on the *finding*, not the status.** `CheckResult.status` is a
    single word and its precedence puts anything with untidy metadata under `hygiene` — but
    `decide` deliberately prefers a shrink over a hygiene flag, because the re-encode rewrites
    every byte and carries the tag fixes with it. A worker querying `status='unmeasured'`
    therefore disagrees with `decide` about the same file. Found on the live library the hour it
    was deployed: 1,489 candidates were invisible to the worker while `decide` would have shrunk
    every one of them, leaving a backlog of 28 where there were 1,517. `corrupt` and
    `incompatible` stay excluded, which also matches `decide`: something is wrong with those
    files and repairing them comes first.

14. **`unmeasured` is a state, not a claim, and it has to drain.** The finding is `not_measured`
    at info severity: nothing is wrong with the file, it simply has not been priced. Every file
    ends in one of two terminal states on the row — `shrunk` or `shrink_skipped`, both permanent
    — and `checks/efficiency.check` then returns nothing for it. That is what makes the count a
    progress figure rather than a permanent pill on the whole library. `CheckResult.unmeasured`
    is deliberately narrower than `.efficiency` for the same reason: an HDR file being skipped is
    an efficiency finding but a *terminal* one, so it reads as `ok` with an explanation rather
    than sitting in a backlog it will never leave. `needs_check` also treats `unmeasured` like
    `ok` — the backlog is the whole library at the start, and re-probing all of it nightly buys
    nothing.

15. **Efficiency findings are carried separately from everything else, and each separation is
    load-bearing.** They are excluded from `CheckResult`'s hygiene warning set (so
    `hygiene_action` cannot be what decides to re-encode a 40 GB file), they are last in the
    status precedence (a corrupt file that is also large is corrupt), `oversize_action` is typed
    `none|flag|shrink` so it can never delete, and — most importantly — **shrinks are not in
    `_remediate`'s destructive list**. The abort ratio exists to notice a library that has just
    broken. "Most of this library is H.264" is not that; an unmounted array produces integrity
    failures, and a file ffprobe cannot read never reaches the efficiency check. Counting shrinks
    there would disable the scanner permanently on almost every real library. They get
    `max_shrinks_per_scan` instead, and are applied *after* every repair.

16. **Shrinking is paced, not rationed, and the pacing is measured.** It runs on its own
    worker for as long as the service is up, because a library of thousands of candidates is not
    a per-scan job — a nightly batch of five takes years, and a batch big enough to matter is a
    scan that runs all day and blocks everything behind it. What makes that safe to leave on is
    `governor.py`: `drm-engine-enc` in `/proc/<pid>/fdinfo`, sampled over wall clock, is a direct
    percentage of the GPU's *encode* engine for that process, and SIGSTOP/SIGCONT holds it at
    `gpu_encode_percent`. Measured on the target hardware — flat out 958 ms/s, stopped a true 0,
    resumed 966 ms/s, output valid. **Do not swap this for `gpu_busy_percent` or debugfs
    `VCN Load`**: both read 0 through a saturating 4K encode on this GPU, because the first
    tracks the graphics engine and the second is not mounted in a container. The governor must
    also always leave the process running on exit, or a cancelled job sits in state T for ever
    holding a semaphore and looking exactly like a hang; and it must stand down entirely for
    software encodes, which have no engine to share.

17. **"I cannot read this" and "this is broken" are different sentences.** `probe` raises
    `DiscUnreadable` (a `ProbeError` subclass) for a disc image no available route can open, and
    the integrity check turns that into an *info* `disc_not_inspectable` — never `probe_failed`,
    which is in `REPAIRABLE_CODES` and leads to a remux and then a redownload. This is not a
    hypothetical: before disc support existed, every BR-DISK in the live library was queued for
    delete-and-re-search, and three 42 GB images are recoverable only because the recycle bin
    caught them. Any new "cannot open" path must land on the info finding, not the error one.

    The other half: an info finding leaves the file "ok", and `needs_check` skips an unchanged
    "ok" file for `recheck_after_days`. So a disc image a pass could still convert is re-checked
    on every pass whatever its status, or it never reaches `decide`, which converts it. Live, 11
    unreadable images sat at "ok" unconverted until 2026-10-22, two of them failing in Emby.

18. **The tailnet-only stance is policy, not decoration.** The README warning (private
    network/tailnet only, never the public internet, no independent human security review) stays,
    because the service deletes media unattended and has no auth until a key is set. In the same
    spirit, `__main__.resolve_host` **fails the start** when `UNFUCKARR_BIND_INTERFACE` names an
    interface that never gets an address — falling back to `0.0.0.0` would silently expose the
    service exactly when the VPN is down. Do not "fix" that into a fallback.

19. **A conversion is the only action that produces more than one file, and only
    one of them is a library item.** The feature replaces the image; the bonus
    features go to `extras/`, and `walk_video_files`, the watcher and
    `transcode.is_extras_path` all refuse to follow them. That is not tidiness.
    A deleted scene checked as if it were a film is short, often has no usable
    audio track, and reads as corrupt or incompatible — so it gets *repaired*,
    or redownloaded, and a redownload on a file carrying its parent's *arr
    identity deletes the film. `EXTRAS_DIRS` deliberately does not contain
    `specials`: that is Sonarr's season-zero folder and a real part of the
    library.

20. **A failure of the MakeMKV installation is never recorded against a disc.**
    `files.convert_skipped` and `convert_attempts` are permanent, and the
    failures that earn them are properties of the image — no title matching the
    runtime, an image MakeMKV cannot open. An expired beta key is not one of
    those: it arrives one morning with nothing else changed, a new key fixes
    it, and writing it to every disc it touched would silently retire the whole
    feature. Hence `makemkv.KeyExpired`, which is an `Unavailable`, and the
    availability check that runs before every conversion.

    A `makemkvcon` killed by a signal is the same kind of failure:
    `makemkv.Crashed`, also an `Unavailable`, whether it dies reading the
    titles or part-way through the copy (where it would otherwise spend the
    disc's one attempt). Not hypothetical: MakeMKV 2.0.0 segfaults on every
    Blu-ray image in the live library, and before `Crashed` that read as "no
    titles reported" — `convert_skipped`, permanently, two discs a scan. The
    availability check does not catch it, because `info disc:9999` opens no
    image and 2.0.0 answers it normally.

    Because those markers are permanent, **the scan must read them before it
    spends a conversion slot**, the same rule invariant 25 sets for the
    research cooldown. `decide` cannot see the row, so it goes on deciding
    `convert` for a disc that is converted, skipped or out of attempts; the
    pass orders discs biggest first, so the same written-off discs head it
    every night. `Remediator.convert_refused` is asked in `Scanner._remediate`
    before the cap and again inside `_convert` as the backstop (the watch
    folder and the UI reach `apply` without the scan). `force` reopens a
    skipped or failed disc, never a converted one. Live, 2026-10-08 to 10-12:
    F9 and The Blues Brothers, each failed once, took both of the two nightly
    slots to be refused, and the 84 discs behind them waited five days.

    For the same reason, a verdict is only recorded against the image it is
    about. `_convert_superseded` re-reads the row and re-stats the image on
    entry, after MakeMKV reads the structure, after the copy and before the
    swap, and stands down with nothing written if either moved. The row check
    includes `converted_from`, because with `keep_disc_image` on a conversion
    leaves the image byte-for-byte as it was: a second job holding the old
    row would copy the whole disc out again and count it twice.

21. **The tool is never bundled, and that is a licence fact, not a preference.**
    MakeMKV's binary half is not redistributable, so a public image cannot ship
    it. `MakeMKVConfig.command` is a whole command line rather than a path so
    that a container shim is expressible without this codebase knowing anything
    about containers — with the trap that the paths must mean the same thing on
    both sides of that mount, and MakeMKV's error when they do not says only
    that it cannot open the disc.

22. **An action is only offered when there is a fix behind it.** `decide` sends a hygiene
    warning to the transcoder only when its code is in `transcode.HYGIENE_FIXABLE`, and every
    code in that set must be one `transcode.apply_hygiene_fixes` acts on
    (`test_every_fixable_code_is_one_the_planner_acts_on` asserts the pairing). Three of the
    eight hygiene codes describe the *source* — image-only subtitles, a bitrate that says the
    file is a re-encode of a re-encode, a frame rate no rewrite can change — and a plan built
    for one of those has no work in it, so it collapses to a stream copy: every byte rewritten,
    the original recycled, and the identical warning on the far side. Invariant 9 then counts it
    as a failed attempt, so it happens *twice* before the file is written off. Live on
    2026-08-26 that was 269 files parked at `fix_attempts` 2 — 240 of them for
    `image_subtitles_only` alone — with 2,733 of the 3,749 hygiene files queued to join them,
    and it read from the outside exactly like a tool that logs problems and fixes nothing.
    Adding a check is cheap; adding one whose finding no action can clear is not.

    The `plan_has_work` guard is asked regardless of `hygiene_action`, not only when it is
    `transcode`. Whether a rewrite would help is a fact about the findings, not about the action
    configured for them, and on the shipped default (`flag`) the old transcode-only shape meant
    these files were reported as untidy for ever with no way to say "this one needs a better
    source". `policy.unfixable_action` is that way — see invariant 25.

23. **In `intake`, only the files can condemn a release — never the status message.** The queue
    has two failures that look identical from the outside: a release that is unusable (unpacked
    to nothing, still in a rar, only a sample, video that will not open), where another copy is
    the fix; and a release that is *fine* and the *arr cannot place (matched by ID, cannot parse
    the name, path denied, not an upgrade), where another copy blocks in exactly the same way and
    blocklisting throws away good media. Every other tool in this space — Cleanuparr, decluttarr,
    the *arr's own settings — tells them apart by matching the status message, which is a guess,
    and it is wrong in the expensive direction. So `triage` is pure and **has no route to
    `bad_release` at all**; it decides only whether the files are worth opening. `inspect` opens
    them, and it is the only function that can condemn one.
    `test_triage_can_never_return_bad_release` asserts the asymmetry.

    The corollary is invariant 17 in its natural home: when the path does not resolve, when the
    directory will not read, when ffprobe will not run, the answer is `unrecognised` — flag, act
    on nothing. "I could not look" is not "the release is bad". An empty directory where the *arr
    recorded gigabytes is `unrecognised` too, and specifically **not** `bad_release`: between "the
    release evaporated" and "the path mapping lands somewhere that merely exists", the second is
    far likelier and the first is not worth a blocklist to find out.

    Live proof, 2026-09-03, which is why the module is shaped this way: three complete usenet
    downloads (1.3–2.0 GB, ~41 min each, h264 in mkv, all opening cleanly) sat in Sonarr's queue
    as `importBlocked` carrying *"Found matching series via grab history, but release was matched
    to series by ID. Automatic import is not possible."* The queue cleaner running beside
    unfuckarr had already recorded two `failedimport` strikes against each. A third would have
    deleted 5 GB of good media and blocklisted three clean releases. Both halves of this module —
    the message table and, independently, opening the files with the message table bypassed —
    return `manual` for all three.

24. **`intake` never touches a stalled, slow or metadata-stuck download, and that is scope, not
    an omission.** Those are a download-client question, they are what the dedicated queue
    cleaners already do well on a strike model, and **two tools removing from one queue race each
    other**: the loser's `DELETE` hits a queue id that no longer exists, or — much worse —
    blocklists the replacement the winner's re-search has just grabbed. If this ever grows to
    cover them, the queue cleaner beside it has to be switched off in the same change.

25. **`research` asks and nothing else — no delete, no recycle, no blocklist.** That is the
    entire difference between it and `redownload`, and it is not an optimisation to tidy away.
    Sonarr and Radarr already replace a file the safe way round: the grab goes to the download
    client, is imported, and only *then* does the old file go — so a download that fails, stalls
    or is rejected leaves what is on disk exactly where it was. Deleting first, the way a
    redownload must because the file it is replacing is broken, would turn "this file could be
    better" into "this file is gone and something might replace it" — on a file that plays
    perfectly well. `test_research_asks_the_arr_and_keeps_the_file` asserts both halves.

    Two things gate it, and both exist because the *arr will not tell you it refused.
    `ArrClient.upgrade_blocked` reads the quality profile first: a profile with `upgradeAllowed`
    off, or with its cutoff pinned to the *lowest* quality it allows (Sonarr upgrades only until
    it reaches the cutoff, so a cutoff at the floor is met by every file that exists), can never
    produce a grab — but the command is still accepted, fanned out to every indexer, and every
    release silently rejected. Measured on the live install 2026-09-22: all six Radarr profiles
    had upgrades off and five of six Sonarr profiles had the cutoff at the floor. And
    `max_researches_per_scan` is indexer etiquette, not server load — the backlog it drains was
    1,476 files, and asking for all of them in one pass is how an account gets banned. The
    cooldown is checked in `Scanner._remediate` as well as in `apply` so a waiting file does not
    spend one of the pass's slots; without that the first five files absorb the cap every night
    for a month and nothing behind them is ever asked about.

26. **A full disk is never recorded against a file.** `transcode.out_of_space` recognises
    ENOSPC/EDQUOT in a failure, and `Remediator._out_of_space` logs `no_space`, counts nothing —
    not `fix_attempts`, not the single permanent shrink or convert attempt — and returns `halt`,
    which ends `Scanner._remediate`'s pass and backs the shrink worker off for half an hour.
    `free_space_ok` cannot be trusted to see it coming on Unraid: `shutil.disk_usage` on a user
    share reports the whole array, and a share that writes to the cache pool first fails as soon
    as the *pool* fills. Live, 2026-09-21/22: the pool filled with terabytes free on the array,
    two scans started 4,059 repairs each and finished in 20 and 8 minutes, and 3,815 files that
    nothing had ever touched were written off at `fix_attempts` 2 — refused by every scan after
    it, a month of nightly "actions" that were all flags.

27. **Emby opens a file on its FIRST audio track, not the default-flagged one, so the plan's
    default is always written as output audio 0.** Corrected 2026-11-23: Penny Dreadful
    S01E01 (TrueHD first, AC-3 flagged default) is refused, direct play with `AudioStreamIndex`
    on the AC-3, and S02E07 (AC-3 first) direct plays as it stands — Emby 4.10.2, admin user with
    PlayDefaultAudioTrack on. `compat.audio_leads` (the first track, then the default) is what
    the check judges: either one unplayable beside a playable track is `default_audio_unplayable`
    (error). `compat.default_audio` (flagged, else first) still picks the language and channels a
    stand-in must match. `_fix_default_audio` promotes a stand-in (same language, not a
    commentary or description, channels ≥ min(default, 6)) — flagged default **and moved to the
    front** by `transcode.audio_order` — or else adds a converted copy of the default as
    output audio 0 and keeps the original. Every per-track option in `build_command` (codec,
    language tag, disposition) goes through the source→output index map, never `i` or `i + 1`.
    Before this, a promotion only flipped flags: 26 Penny Dreadful episodes sat at the attempt cap
    after two remuxes and a full re-encode that each left the TrueHD first. A file with *no* playable track (`bad_audio_codec`)
    takes the same add path rather than having every track re-encoded and the DTS discarded;
    only a non-Matroska target, which cannot carry DTS or TrueHD, still re-encodes everything.
    Verified against live Emby 2026-10-12: Battlestar
    Galactica S01E01, DTS default + AC3 2.0, refused as it stands and direct play with
    `AudioStreamIndex` on the AC3. `mixed_audio_support` is now information only and **not** in
    `COMPAT_ACTIONABLE`: it was, `plan` never acted on it, and `changes_nothing` exists because of
    what followed. The post-transcode re-check does not ask Emby, so the unchanged copy was
    recorded as a fix; the swap looks like an arrival to the watch folder, which asked Emby, got
    the same *no*, and did it again. ~15 TB rewritten in five days, Blade II 162 times. `_transcode`
    now refuses any non-repair plan that `changes_nothing` and logs `transcode_no_op` as a warning
    — if that event ever appears, `decide` and `plan` have drifted apart again.

28. **A failed play is a reason to look, never a finding.** Emby has no "playback failed" event
    (live 4.10.2, 2026-10-22: 1,650 activity-log entries over eight months, every one a start,
    stop, login or plugin update), so `playback.Tracker` calls a play that stopped within
    `max_seconds` of where it started a *suspect* — and 104 of 719 live plays were that short,
    mostly browsing. `investigate` then gathers evidence and hands it to the ordinary `decide`:
    Emby's transcoder log (`read_log` — a log is failed only if ffmpeg never reached its closing
    summary *and* its last words are an error; a good transcode logs "Could not find codec
    parameters" for every PGS track), the ordinary re-check, and a decode of the stretch where it
    stopped (`playback_decode_errors`). The short play itself becomes `emby_playback_failed` at
    **info** severity, so it can never drive an action — the same asymmetry as invariant 23, for
    the same reason. Three more rules keep it honest. `_not_for_this` turns a shrink into a flag
    (size is not why a film will not start) and turns a remux into a flag when the stopping-place
    decode is its only reason, because `_confirm_fixed` re-checks with the ordinary samples, never
    looks there, and would record a fix it had not seen (invariant 9). The transcoder log is read
    **first and at once**: Emby prunes `ffmpeg-*` logs within about a day, which is why this is a
    webhook and not a scan step. And the history lives in the `playback` table, not in findings,
    which every check replaces wholesale. What it decides is carried out by **one** action worker,
    kept apart from the investigating one. A conversion takes no slot in the remediator (only
    transcodes and shrinks wait on `transcode.max_concurrent`), so a thread per action, which is
    how abde675 shipped, would have started a MakeMKV rip for every disc that failed in a row.

    What prompted it: 2026-10-22 04:03–04:32, four plays in Chrome lasting 0–2 s, three Blu-ray
    images behind them. Emby's own ffmpeg cannot open a UDF image ("Invalid data found when
    processing input", three retries in a second), so any client that cannot play an ISO itself
    fails. unfuckarr had two of the three as `ok`; conversion was the fix and they were waiting
    at two a night, biggest first. `Scanner._remediate` now converts a disc that failed to play
    in the last 30 days before any other.

    Emby's "completed" is no more evidence than its silence. An item with no runtime, which is
    every disc image its ffmpeg cannot open, is marked watched on any stop: `PlayedToCompletion`
    true, position 0. And Emby Web takes a new PlaySessionId for every retry, so the stop does
    not carry the start's. Live 2026-10-24, both Sinbad discs failed in a second that way and
    `Tracker.stop` discarded them on the completed flag before measuring anything. So a stop
    falls back to the latest start of the same item on the same device (`Play.device_key`),
    and a completion is believed only with a position past 0; without one, the wall clock
    measures the play. Keep both: either alone still loses that play.

29. **Emby's silent "no" is asked again before anything acts on it, and is re-encoded at most
    once.** Emby 4.9.5 and 4.10.2 give no `TranscodeReasons` at all, and on 2026-11-03 all 328
    files it refused sat flagged "nothing in the file looks wrong". Three rules came out of
    measuring them, and each one is load-bearing.

    *A verdict about a file Emby has not re-read is not a verdict.* `EmbyClient._stale` compares
    Emby's recorded `Size` with the file on disk, and a mismatch sets the answer aside as
    `emby_stale` (info), asks Emby to re-read it, and lets the local table speak until it has;
    `needs_check` asks again next pass. **197 of the 328 were this**: unfuckarr had already fixed
    them, and Emby, whose library scan had sat at 90% since about 10-26, was still describing the
    old files. Every replacement now sends `Library/Media/Updated` (`Remediator._notify_emby`),
    and a stale verdict asks for an item refresh as well. Neither had been seen to work when this
    was written — Emby queued both behind the stuck scan — which is why the size comparison, not
    the request, is what decides: whatever Emby does with the request, its answer counts only
    once its record matches the file.

    *The reason is found by asking, not guessed.* `EmbyClient.diagnose` relaxes the four parts of
    our own device profile — container, video, audio, subtitles — checks that relaxing all four
    plays, then puts each back alone; the parts that turn it back to "no" become Emby-named
    reasons marked `inferred`, which `transcode.plan` reads like any other. Putting parts *back*,
    not taking them away, is what names both halves of a two-part fault (an AVI). The local table
    still runs beside an inferred reason (`_verdict_without_reasons`): the reason names a part,
    the table names the track.

    *The re-encode is last, and once.* `transcode._reencode` encodes the video and keeps the
    original audio behind a playable default where the container timestamps every packet, and
    decodes all of it where it does not (MPEG-TS: every Matroska remux of a broadcast capture
    died on "Can't write packet with unknown timestamp", whatever the flags). It runs when the
    diagnosis names nothing, when the smaller fix has had its go, or when the smaller fix is
    already in the file and Emby still says no — and first, for an MPEG-TS source
    (`UNCOPYABLE_CONTAINERS`), where even its video will not copy into Matroska and there is no
    smaller job to try. A fix for an Emby refusal is counted in
    `fix_attempts` *even when the re-check passes*, because that re-check never asks Emby — leave
    it uncounted and a fix Emby does not accept is redone every pass, which is invariant 27's
    Blade II again. A re-encode sets the counter to the cap and `shrink_skipped`: a second encode
    would be a second generation of loss.

30. **`replace` grabs, and still never deletes, recycles or blocklists the file it is
    replacing.** It exists because `research` cannot help a heavily re-encoded file on a library
    set up like the live one: a cutoff at the floor is met by the file already there (invariant
    25), so the *arr refuses every release and grabs nothing. `replace` (behind
    `policy.low_bitrate_action`, off by default, and only for `very_low_bitrate`: image-only
    subtitles say nothing a release's size can answer) runs the interactive search itself and
    overrules exactly one kind of refusal, "the file on disk is already as good"
    (`UPGRADE_REFUSALS`). Every other refusal stands: seeders, size limits, wrong episode,
    unparseable, already in the queue. `choose` is pure, like `decide`.

    Candidates are compared on **codec-equivalent** bitrate, not raw. The first live search
    (2026-11-03, Have I Got News for You S49E07, HEVC 720p at 0.71 Mbps) offered one release that
    cleared the finding by its number: 720p x264 at 1.5 Mbps, which is the same picture in a
    worse codec. A pass needs twice the H.264-equivalent rate, 1.25 Mbps raw, no drop in
    resolution tier, the same number of episodes, and no season pack. The smallest that passes
    wins, with weakly seeded torrents last. Each pass is checked again on arrival by `judge`
    with the ordinary `check_file`, because a release's size is the indexer's claim.

    The old file's safety is the point of the design, and the *arr does not provide it. A
    same-quality release passes Sonarr's import check (it rejects only downgrades), so the *arr
    may import our grab by itself and remove the old file in the same moment. Neither *arr has a
    recycle bin (`recycleBin` empty on both, live 2026-11-03). So before the grab,
    `recycle.keep_copy` hard-links the original into unfuckarr's own bin, and **no bin means no
    grab**. While the grab is open the copy is exempt from the size limit, the retention sweep
    and emptying the bin (`recycle.held`), and the limit makes room only for a full copy, never
    for a link. The copy is let go only when the replacement was checked before it was imported, or
    the original is still there unchanged. Whatever the *arr imported that `judge` then refuses
    is `imported_worse`, and the copy stays for `recycle_bin_days`, restorable from the bin page.
    The usual path is the *arr holding the download. Sonarr 4.0.20 leaves it `importPending`
    with a "Not an upgrade" warning, not `importBlocked`, which it keeps for its own parsing
    trouble (`replace.held`). There `advance` opens it and asks for a ManualImport only if it passes. Otherwise it removes and
    blocklists it with `skip_redownload`, because the next attempt is unfuckarr's to choose, and
    the original never moved. **Only files inside the download's own output path are ever judged
    or imported**: ask `manualimport` by `downloadId` alone, because given a `seriesId` too Sonarr
    4.0.20 lists the series folder instead, the file being replaced included.

    Three more rules. `intake` must never act on our grab, so `replace.owns` turns its verdict to
    `manual` whatever the message says. Its `bad_release` path would remove the grab and let the
    *arr re-search, and the *arr would then grab something nobody chose (invariant 24's race,
    with ourselves). The grab also shares `max_researches_per_scan` and `research_after_days`
    with `research`, checked in `Scanner._remediate` before a slot is spent, and each episode
    gets at most `MAX_ATTEMPTS` (3), one open at a time, and a ManualImport that has not taken an
    hour on is thrown back rather than left open. And Cleanuparr runs beside it on the
    live box (queue cleaner every 30 minutes, 3 failed-import strikes, qBittorrent its only
    client, `failed_import_skip_if_not_found_in_client` on). So a usenet grab is never struck,
    and a torrent held with a warning could be removed after 60–90 minutes. The 10-minute
    `advance` gets there first. If unfuckarr is paused that long, the worst case is one
    blocklisted release, recorded as `failed` or `vanished`, with the original still in place.

31. **Dolby Vision with no HDR10 or SDR base layer is never re-encoded, by any path.** A profile 5
    stream (most streaming WEB-DLs) codes its base layer in IPTPQc2, not Y'CbCr, and is right only
    after the RPU's reshaping. No ffmpeg here applies it, so an encode reads the IPT planes as
    Y'CbCr and writes a purple-and-green, flat picture into an ordinary file with the Dolby Vision
    metadata gone — wrong for every client, Dolby Vision ones included, and nothing in the
    output's tags says so afterwards. That is how The Pitt S02E08 (2026-09-15) and Rings of Power
    S03E02 (2026-11-11) were destroyed: `is_hdr` matched "dolby vision" and ffprobe calls the
    stream record "DOVI configuration record", so a stream with no colour tags read as SDR and
    the shrink took it. 65 more were queued when it was found (2026-11-15).

    So the refusal is in four places, not one: `decide` sends `dolby_vision_no_fallback` to
    `unfixable_action` before the compat branch (so Emby's silent "no" cannot become invariant
    29's re-encode, and a fixable DTS track beside it does not open the transcoder either);
    `efficiency.check` gives it the terminal `dolby_vision_not_shrunk` ahead of the HDR gate, so
    `allow_hdr` cannot open it; `_shrink` skips it permanently; and `_transcode` refuses any plan
    with `video_action == "encode"`, uncounted. `replace.judge` turns away a replacement that is
    one, whatever `dolby_vision_clients` says, because the file it replaces plays everywhere.
    `MediaInfo.dovi_without_fallback` is the one test all of them ask — it also covers the RPU in
    the frames with no container record (`dovi_in_stream`, read only for untagged 10-bit HEVC),
    which no tag can show. `dolby_vision_clients` changes the finding's severity and nothing else.

32. **A file whose colour was baked in by that re-encode is replaced, never rewritten.** Once an
    encode has read the IPT planes as Y'CbCr, the purple and green are in the pixels of an
    ordinary file and nothing of the Dolby Vision is left — no record, no RPU, no colour tags —
    so invariant 31's test cannot see it. The 2026-11-15 sweep found 22: nineteen 8-bit
    full-range HEVC 2160p files some earlier tool made, and two of the shrink's own outputs
    (Strange New Worlds S04E09/E10, 10-bit, limited range). `checks.colour.baked` gives
    `dolby_vision_baked` (compat, error, whatever `dolby_vision_clients` says) on either of two
    signals, each taken from those files and nothing else:

    - **release**: the release the file came from names Dolby Vision and no HDR — TRaSH's
      "DV (w/o HDR fallback)" title test, `\b(dv|dovi|dolby[ .]?v(ision)?)\b` without
      `\bHDR(\b|\d)`, any case — and the file has no Dolby Vision and no colour tags. The
      release is the *arr's `sceneName`, now carried as `files.release` from `ArrClient.library`
      through `sync_inventory` to every `check_file`. It survives a re-encode in place, which is
      the only reason the shrink outputs can be found at all: as streams they are a plain
      untagged SDR encode.
    - **shape**: HEVC, 8-bit, full range (`yuvj420p`, or `pc`), 2160p by height or width, no
      colour tags. Every such file in the live library was baked; an honest 8-bit 4K encode is
      limited range or tagged (Sherlock S02 is full range and tagged PQ).

    Both refuse when anything says otherwise: any colour tag, a Dolby Vision record or RPU (that
    is invariant 31's file, still curable by a Dolby Vision client), a disc image, or a first
    frame that could have held an RPU and could not be read. A plain untagged SDR file whose
    release says nothing of Dolby Vision is never flagged.

    `decide` routes the finding ahead of the compat branch, beside invariant 31's, to
    `policy.baked_colour_action: replace` (off by default; its own switch, so that replacing
    heavily re-encoded files does not start replacing these) or else to `unfixable_action`
    (`research` or a flag). Never to the transcoder or the shrink: `efficiency.check` gives it
    the terminal `dolby_vision_not_shrunk` too. A colour replacement goes through invariant 30's
    machinery with one difference: `choose` asks for no bitrate gain (Mission: Impossible's baked
    file is 6.3 Mbps HEVC, and Rings of Power's shrink output was 13.3 — no 2160p release is
    twice either) and refuses DV-without-HDR titles instead, and the row records `old_mbps` NULL
    so `judge` does not ask for the gain either. `judge` refuses any download that is itself
    baked by either signal, with the grabbed title as its release, whatever the switch says.

33. **A file replaced by something other than unfuckarr starts with no history.** Rows are keyed
    by path and an *arr upgrade imports under the old name, so the new file used to inherit
    everything recorded against the old bytes: `fix_attempts`, every shrink and conversion
    marker, the research cooldown. With attempts inherited, `_transcode`'s escalation
    (`refused and attempts >= 1` → re-encode) or the cap then acted on a file nothing had ever
    touched. Live, 2026-11-24: the genuine Cosmos (2014) remux replaced a misfiled 1980 pack.
    Six episodes were refused as "already transcoded", and E03/E08 were fully re-encoded to HEVC
    when all they needed was an AC-3 track (E08 was stopped at 97%).

    `scanner.forget_replaced` is the reset, and every path that reads a row and then checks or
    acts calls it first: the scan's `_check_one`, the watch folder, the shrink worker, the
    playback-failure check, and the UI's re-check and forced actions. It clears
    `scanner.FILE_HISTORY` when the file's **size** differs from `checked_signature`'s, and logs
    `file_replaced` with what it forgot. Three things keep it from firing on unfuckarr's own work,
    and each is load-bearing, because a false positive wipes `shrunk` and the file is shrunk a
    second time (invariant 11):

    - **Size only, never mtime.** A mover, a backup tool or a `touch` changes the mtime of a file
      that is still the same bytes. An upgrade is never byte-for-byte the same length.
    - **`_move_db_row` signs the swap.** All three swaps (transcode, shrink, convert) write the
      replacement's signature at the moment of the swap. The re-check after them would write it
      too, but it swallows its errors, and a restart can cut it short.
    - **`recycle.restore` signs the restored file.** A restore is an undo. Read as a new file it
      would lose `shrunk`, and the worker would shrink the file the user had just put back.

    `arr_id` is not touched; the next enumeration brings the new one.

34. **A replacement release has to name the episode it replaces.** Matching the number is not
    enough: releases follow Disney+'s, the DVD's or the broadcaster's numbering, and Sonarr maps
    them to TheTVDB's, up to a season off. Live, 2026-12-29, more than thirty American Dad,
    Family Guy and 8 Out of 10 Cats slots were found holding another episode. Nothing in `judge` can see
    that: the episodes run the same length, so the wrong one passes, and passing discards the
    held copy of the right one.

    `episode_titles.mismatch` is the check, pure, called from `choose` with the *arr's titles
    for the wanted episodes and for the rest of the series. A Sonarr release that gives no
    title, or another episode's, is refused, and `start` passes the titles every time, for a
    colour replacement too. An episode with only a placeholder ("Episode 7") or a title it shares
    has nothing to check, so it is **not searched at all**, though its cooldown starts. It fails
    towards refusing: a right release under an alternative title is lost, and that costs
    nothing but the replacement. Do not loosen it to accept title-less releases for "shows
    whose numbering agrees"; which shows those are is what nobody knew.

    It covers `replace` only. `research` and `redownload` leave the choice to the *arr.

35. **A replacement release is in the programme's original language, and only that.** Emby opens a
    file on its first audio track (`compat.audio_leads`), and a dual-audio release puts its own
    language there: German for `GERMAN.DL`, Czech for OldT, whose names do not say so. Allan
    asked for both kinds to be refused, 2026-12-29. `release_language` asks three
    witnesses and any one can refuse, because none is reliable alone:
    - the *arr's `languages`, **merged over every indexer listing the same release**: one
      American Dad `MULTI` release was nine languages on one and plain English on another;
    - the release name, after taking out the film, series and episode titles ("The Italian Bob",
      "Russian Doll"). `NORDiC` is deliberately not a marker: it is mostly English audio
      with Scandinavian subtitles;
    - in `judge`, the tags of the tracks the file may open on, against
      `replacements.language`. Extra languages behind the right one pass there: it plays right.

    "Original" is the *arr's `originalLanguage`, not English: a Japanese film is replaced by a
    Japanese release. If it cannot be read, nothing is grabbed. `replace` only, as above.

## Traps found the hard way

- **The recycle bin's size is what is on disk, not `SUM(size)` from the table.** The two disagree,
  and the disk is the one holding the space: measured live on 2026-09-03 the database reported
  **0 files and 0 bytes** while a 14.5 GB Blu-ray remux sat in `/media/.recycle/2026-09-03/` with
  no row. `recycle.contents()` reads the bin and is what `usage()`, the size limit and the UI all
  work from; `tracked_*` is reported alongside so the difference is visible rather than the
  smaller number being quietly shown.

- **An orphaned bin file's mtime is not when it was recycled.** `shutil.move` preserves the
  original's mtime, so a row-less file's mtime is when the *video* was made. Ordering "oldest
  first" by it put a film recycled today behind an episode recycled a fortnight earlier — caught
  by running the real thing, not by a test. The dated folder name is the only honest record for a
  file with no row, and `BinEntry.order` uses it with mtime only as a within-day tiebreaker.

- **Retention was gated behind scheduled scans.** `service._scheduler` did
  `if state.paused or not s.schedule.scan_enabled: continue` *before* the recycle sweep, two
  lines above a comment reading "Retention runs on the same tick; it is cheap and needs no scan
  to have happened". So turning scheduled scans off — an ordinary thing to do — silently stopped
  the bin ever being swept and it grew without limit. Housekeeping now runs before that gate, and
  is skipped only while paused. It also called `sweep(days)` with **no bin path**, so the orphan
  half looked in the default `/config/recycle` rather than the configured bin: on any install
  following the README, an orphan was never purged by anything except "Empty now" in the UI.


- **A scan starting up holds the SQLite write lock long enough to fail an API write.**
  `scanner.sync_inventory` rewrites the whole library in one transaction — 18,440 rows on the
  live instance — and any other write arriving in that window waits out `busy_timeout` (30s) and
  raises `database is locked`. Two consequences, both found deploying `intake` on 2026-09-03:
  `db.ex` **must roll back** on failure, or Python's implicit transaction stays open on that
  thread's connection and, because FastAPI reuses worker threads, poisons every later request
  that lands on it (`conn.in_transaction` was measured True after the failure); and any periodic
  worker must not let a bookkeeping write throw away work it has already done — `intake.run_pass`
  lost a completed pass to its own summary log line. **The busy timeout is honoured** — a blocked
  write fails after exactly `busy_timeout`, measured — so a *fast* `database is locked` means
  something other than plain contention, and a slow one means a lock genuinely held that long.
  The real fix, not yet done, is for `sync_inventory` to commit in batches.

  Diagnostic note worth keeping: the first theory was a dangling `q1` cursor holding a read
  transaction, which does produce an instant `database is locked` — but only when the cursor is
  held in a variable. `db.q1` returns `connect().execute(...).fetchone()`, whose cursor is a
  temporary that CPython frees at once, so it was never exposed. The repro that "confirmed" it
  had been written to hold the cursor, which the real code never does. Reproduce against the
  actual helper, not a paraphrase of it.

- **A Blu-ray image is pure UDF, not ISO9660.** Measured across the live library: of 104 disc
  images, 98 were pure UDF (`BEA01`/`NSR03`/`TEA01` at sector 16), 5 carried an ISO9660 bridge as
  well, and exactly one was ISO9660 with a BDMV directory. An identifier that looks for `CD001`
  recognises none of the 98. `disc.identify` reads the Volume Recognition Sequence and only walks
  an ISO9660 directory when one is actually there — which is the DVD case, and the case where
  telling a DVD from a Blu-ray needs the directory.
- **A Blu-ray's file metadata is usually not where its blocks appear to say.** UDF 2.50 puts file
  entries and directory contents inside a *metadata file*, addressed through a second, virtual
  partition; every disc measured here does that, so a reader resolving logical blocks directly
  finds the file set descriptor missing. Behind that sits the opposite trap: the metadata
  partition holds the metadata, but **file data stays in the physical partition underneath**.
  Resolving data extents through the metadata file lands past its end, and the symptom is
  exquisitely misleading — every directory reads perfectly and every single `.m2ts` fails.
- **A raw MPEG-TS read through `subfile` reports a duration that is simply wrong** — 117 seconds
  for a 137-minute film. That number decides whether the integrity check calls a file truncated,
  so `disc.stream_duration` measures it from the first and last video presentation timestamps
  instead, each found by probing a small window rather than reading 77 GiB. Cross-checked against
  libbluray on a disc both can read: 8201.7 seconds against libbluray's 8201.4.
- **The main title is the largest `.m2ts`, and that is a heuristic, not a fact.** On a disc using
  seamless branching the feature is split, and the largest stream is one segment: measured across
  ten real discs, two read short for that reason, one by 85%. So a *disc* that reads short of its
  expected runtime raises `duration_below_expected` (info) and never `duration_mismatch` — on an
  ordinary file that shortfall means truncation, on a disc it almost always means the heuristic
  picked a segment. Reading `BDMV/PLAYLIST/*.mpls` for the longest playlist is the real fix.
  The same goes for checking a conversion: `_verify_conversion` treats the measured length as a
  floor, and a copy longer than it is judged on the *arr's runtime instead. Compared both ways it
  threw away good copies for good — Pitch Black's 112-minute cut against a 56-minute stream.
- **Never fall back to the ISO9660 bridge to find a Blu-ray's streams.** It is tempting when
  libudfread cannot read the UDF (4 of 104 images), and it is wrong: ISO9660 cannot describe a
  file over 4 GB in one extent, so the bridge lists the main feature in fragments. On a real 96 GB
  disc the largest entry it offered was 1.1 GiB — a trailer. The fallback would not fail, it
  would silently pick the wrong title. Report "not inspectable" instead. (The same limit does not
  apply to DVD: the spec caps a VOB at 1 GB precisely so it fits one extent.)
- **ffmpeg's `subfile` URL needs doubled commas**: `subfile,,start,X,end,Y,,:/path`. Drop either
  one and it fails with "Error parsing options string", which points nowhere near the cause.
- **libbluray narrates every open** — BD-J menus it will not run, a playlist whose first clip has
  no timestamp — and seeking into a GOP always reports a missing first slice. `disc.is_noise`
  filters all of it out of the decode-error count. Without that, every disc image reads as
  damaged, which is the failure the module exists to undo.
- **No distribution ffmpeg has libvmaf.** Not Debian bookworm (5.1.9), not Debian trixie (7.1.5),
  not jellyfin-ffmpeg — check `debian/rules` in any of them and `--enable-libvmaf` is simply not
  there. The image therefore takes its one ffmpeg from linuxserver.io's 8.x build, which has it
  (the 1088 trap below is why that build rather than a second scorer beside Debian's), and the
  Dockerfile greps its filter list so a build that changes shape fails instead of silently
  downgrading every shrink to SSIM. `ffmpeg-vmaf` is still looked for first, for a source install.
- **`verify` has to cut both sides out too, not just the search.** Seeking two different files to
  the same timestamp does not reliably reach the same frame, and while that was survivable when
  both were ordinary Matroska with the same timebase, a disc image is read as a raw MPEG-TS byte
  range whose timestamps start wherever the stream does. Live, every disc encode scored between
  0.0 and 32 against a target of 92 — not quality loss, a comparison of two different films. The
  guards held and nothing was damaged, but each verdict cost a full encode.
- **Never compare a sample against a re-seeked source.** Two seeks to the same timestamp in the
  same file do not reliably land on the same frame, and when they do not the metric reports
  quality loss that is not there. It fails *plausibly*, which is why it survived a whole
  calibration run: lossy encodes still produced believable numbers, and only the one case with a
  known answer gave it away — a **lossless** encode scored **VMAF 62**, where it must score ~100.
  `quality.extract_window` cuts each window out once, losslessly, and every candidate encode and
  every comparison then works from exactly those frames. Same media, after the fix: 99.93.
  `test_a_lossless_encode_scores_as_lossless` is the guard; if it ever fails again, every number
  the search produces is wrong by an unknown amount, in the direction of encoding harder than
  necessary.
- **The two inputs to a quality comparison must be seeked identically.** `quality.score_pair`
  takes a `distorted_window` for exactly this. Cutting the window out of a finished file with
  `-c copy` first does *not* work: a stream copy cannot start mid-GOP, so it silently begins at
  the previous keyframe and every frame is then compared against the wrong one. The resulting
  score looks precisely like quality loss and is not — a byte-identical copy scores in the 50s.
  There is a test for this (`test_a_misaligned_comparison_is_not_mistaken_for_quality_loss`).
- **libvmaf wants the distorted input first**, reference second. Getting it backwards does not
  error; it returns a different, wrong number.
- **A quality search must use the encoder the real job will use.** `transcode.video_encode_args`
  is split out for this. A CRF found with libx265 does not transfer to `hevc_vaapi`, which has no
  CRF at all (`-qp`), and a sample encoded with different settings produces a number that means
  nothing about the file that actually gets written.
- **`-nostdin` on every ffmpeg call.** Without it a stalled ffmpeg consumes the parent's stdin
  and hangs the worker. Same trap as the rest of this fleet's ffmpeg tooling.
- **A size floor cannot detect a "sample instead of the movie".** `TINY_FILE_BYTES` is 128 KB and
  only catches stubs; the real detection is `duration_mismatch` against the *arr's runtime, and
  `too_short`. A floor high enough to catch a 20 MB fake would condemn every legitimate short extra.
- **The *arr's expected runtime is nominal, not measured.** For TV it is the broadcast slot from
  TVDB, ad breaks included, so a healthy 22 min sitcom reads 12% short of its 25 min slot and a
  healthy 44 min US drama reads 27% short of its 60 min one. Treating that gap as truncation
  flagged **2,924 of 3,153** TV files on the live library as corrupt — Blu-ray remuxes queued for
  delete-and-re-search. Hence two thresholds: `duration_tolerance_pct` only produces an *info*
  `duration_below_expected`, and `duration_truncated_pct` (50%) is what raises the *error*
  `duration_mismatch`. Do not lower the second one to catch "more" — below half its runtime is the
  only shortfall a nominal runtime cannot explain.
- **A file's duration is what its header says, not what is in it.** A download or copy that dies
  partway leaves the header whole, so ffprobe reports the full runtime of a file holding a
  fraction of it, nothing a decoder complains about, and every check passes. Twenty such remuxes
  sat as `incompatible` for six weeks: each transcode came out short, `_verify_output` rightly
  refused it, and two attempts wrote the file off when it needed fetching again. `_truncation_check`
  asks the file instead, at every depth including `quick`. It takes **two measurements and both
  must agree**: `tail_reach` (a seek to the last 2.5%, cheap, asked of every file, and not proof —
  a seek lands on a keyframe and some files cannot be seeked) and, only for a file that fails it,
  `demuxed_duration` (every packet read, the last timestamp kept). `truncated` is an error and an
  error here deletes the file, so do not make the seek alone enough, and do not swap the read for
  an ffmpeg stream copy's `out_time`: on a stub under subtitle tracks that never got a packet it
  is `N/A`. Not asked of disc images.
- **`ffprobe` reports format *families*.** `format_name` is `"matroska,webm"`, not `"mkv"`.
  `_container_from` reconciles that against the extension.
- **PGS subtitles cannot be copied into MP4** — it fails the whole job. `_subtitles_to_drop`
  handles it per container.
- **`hevc_vaapi` on Mesa/AMD emits 1088 rows for a 1080p source, and hides it.** It pads to the
  CTB boundary and does not signal a conformance window, so the output *decodes* eight rows
  taller than the source with padding at the bottom — while the container metadata still says
  1080, so `ffprobe` reports the right number and everything looks fine. The only way to see it
  is to decode a frame and count bytes: 3,133,440 against the source's 3,110,400 for yuv420p
  1920x1080. Consequences, both found on 2026-08-19:
  - **The quality search cannot run at all on VAAPI output.** Every comparison dies with
    "Width and height of input videos must be same" — libvmaf *and* ssim, so it is not a metric
    problem.
  - **A VAAPI re-encode silently changes the picture.** `_verify_output` did not look at
    dimensions, so a shrink or a compat transcode would have replaced a 1080p file with a padded
    1088p one. It checks now, and that check must stay: nothing in this application ever asks for
    a resolution change, so one is always a defect.

  `scale_vaapi` does not fix it — it breaks the pipeline outright, consistent with the trap
  below. **The fix is a newer ffmpeg**, established by testing the same command and source
  against four builds on the same hardware:

  | ffmpeg | VAAPI geometry | libvmaf |
  |---|---|---|
  | Debian bookworm 5.1.9 (what the image shipped up to v1.1.0) | **1088, padded** | no |
  | Debian trixie 7.1.5 | **1088, padded** | no |
  | BtbN static (master) | aborts — bundled libva cannot reach the host driver | yes |
  | **linuxserver.io 8.0.1** | **1080, correct** | **yes** |

  So ffmpeg 8.x fixes it, and the linuxserver.io build has libvmaf as well — one binary instead
  of Debian's plus a separate scorer. That is exactly what Shrinkray does (it is built *from*
  `lscr.io/linuxserver/ffmpeg`), which is why it could do VAAPI encodes when this could not.

  **The image is now built the same way** — Ubuntu 24.04 plus a multi-stage copy of that
  ffmpeg's `/usr/local`, verified by building it and running it on the target hardware: correct
  1080p geometry, VMAF 91.65 on a QP 26 encode against a calibration that predicted 91.96, and
  the PUID/PGID drop still working.

  **What that build does not have is libbluray**, so there's no `bluray:` protocol for Blu-ray
  images. DVD images are unaffected, because that path parses ISO9660
  here and reads the VOB through `subfile`, which is a builtin. BtbN's static build *does* carry
  all three flags, but it needs a libva newer than Ubuntu ships (it aborts on `vaMapBuffer2`
  against 2.20), and once given linuxserver's libva 2.23 its VAAPI and libvmaf worked while
  reading a disc still did not. So the durable fix went in: disc reading no longer depends on the
  ffmpeg build, because UDF is parsed here (`disc.bluray_main_title`), the way the DVD path
  parses ISO9660, and ffmpeg is handed a `subfile` range.

  Grafting that binary onto a Debian Python base does **not** work as-is: its `/usr/local/lib`
  carries its own libva (2.23), which shadows the distro's and then cannot load Mesa's
  `radeonsi_drv_video.so`, so device creation fails with "unknown libva error". Either leave that
  libva behind and use the distro's, or take Mesa from the same image too. Seventeen ordinary
  system libraries also have to be installed alongside (libxcb*, libX11, libglib, libgomp,
  libv4l2, libxml2, libasound, libbrotli, libexpat, libOpenCL).

  Until the image ships an ffmpeg 8.x, **hardware encoding is unusable for anything that has to
  be compared with its source**, and `_verify_output`'s dimension check is what stops it doing
  damage. On ffmpeg 8 it works and measures well — see the calibration table below, where VAAPI
  reached the quality target at a slightly *lower* bitrate than x265 `medium`.
- **Never ask VAAPI to filter frames it did not decode.** `-hwaccel vaapi
  -hwaccel_output_format vaapi` + `scale_vaapi` only works when the *decoder* also ran on the
  GPU. Hardware decode is per-codec, and the sources this tool exists to fix are exactly the ones
  GPUs have dropped — no recent AMD part decodes MPEG-2 at all. The decode silently falls back to
  software and the filter then dies **partway through the file** with "Failed to inject frame
  into filter network: Function not implemented", which reads like a driver fault rather than a
  command-line one. Decode in software, `format=nv12,hwupload`, encode on the GPU: the encode is
  the expensive half, and it works whatever the decoder did.
- **`-ss` before `-i`** so ffmpeg seeks rather than decoding up to the point. Sampling the middle
  of a 40 GB file takes seconds this way and minutes the other way.
- **ffmpeg exits 0 having written a header and no frames** when the region it was asked for is
  damaged: it complains on stderr and returns success. Checking the exit code and that the output
  exists — the obvious pair — catches neither, so `extract_window` checks the size as well. Live,
  a Matroska with EBML damage produced a 576-byte "window", and every failure downstream then
  pointed at the sample encode instead of at the source.
- **Report the *tail* of ffmpeg's stderr, never the head.** It narrates as it goes, so the cause
  is the last thing it says; `[:300]` from the front reliably returned the warnings and discarded
  the error. Worse, with no writable home Mesa prints a shader-cache complaint on *every*
  invocation, which sat at the front of every captured message. The entrypoint now gives the app
  user a real cache directory, and `quality.ffmpeg_error` filters what is left.
- **Anything the continuous worker can fail at, it will fail at in a tight loop.** It picks the
  fattest candidate every time it looks, so a deterministic failure is an infinite loop on one
  file — 330 identical failures on one damaged Matroska, one every 55 seconds, while the rest of
  the backlog waited. Every path out of `_shrink` that is not a success must therefore either
  record a verdict (`shrink_skipped`) or count an attempt. A search that *could not run* counts
  the attempt without recording a verdict: fixing the cause and forcing from the UI clears both.
- **A watch folder covering the library sees a shrink's own output as an arrival.** The new file
  lands, the settle timer fires about a minute later, and `_check_arrival` re-checks it — so
  every path that calls `check_file` has to pass `already_shrunk`, not just the scanner. Missing
  it there does not re-shrink anything (the `shrunk` marker still refuses), but it re-raises
  `not_measured` and overwrites the post-shrink state, and the file then sits in the backlog for
  ever. Observed on the live library within two minutes of the very first real shrink.
- **`persist_result` has to write `size` and `mtime`, not just the signature.** Nothing else
  updates that column until the next full enumeration, so a file rewritten in place keeps its old
  size on record — and the reclaimed total is `shrunk_from - size`, so the first live shrink
  reported a saving of zero while the file on disk had gone from 10.71 GiB to 3.45.
- **unfuckarr's own `*.unfuckarr.*` temp outputs look exactly like media files.** A watch folder
  covering the library, or a scan running during a long remux, would pick up the half-written
  output, check it (it carries the same findings as its source — it is a copy of the streams),
  and start a second job that loses the race with the first one's rename into place. Live, that
  paired every remux with a spurious `transcode_failed: No such file or directory` on the temp
  path. `transcode.is_temp_output` is the single test; the walker, the watcher and
  `Remediator.apply` all use it.
- **Unraid user shares are SMB/NFS and produce no inotify events.** `WatchManager._needs_polling`
  reads `/proc/mounts` and falls back to `PollingObserver`. When it cannot tell, it polls, because
  a missed event is silent and polling only costs a stat.
- **A trailing `-- comment` on a column line breaks `ALTER TABLE ... DROP COLUMN` on older
  SQLite.** DROP COLUMN rewrites the stored `CREATE TABLE` text, and the comment then swallows
  the line after the removed one: *"error in table files after drop column: incomplete input"*.
  Newer SQLite handles it, so this passes locally and fails on the CI runner. Production never
  drops a column — the migration only ever ADDs — so it is only ever a problem for tests that
  synthesise an old schema, which strip the comments first.
- **SQLite objects are per-thread.** `db.connect()` uses `threading.local`. Scan workers, transcode
  workers and the async web layer are all different threads.
- **The event bus crosses the thread/async boundary** via `loop.call_soon_threadsafe`, with the
  loop captured in the FastAPI lifespan. A worker thread has no loop of its own.
- **The scan is single-flight** via `Service._scan_lock`, and `__main__.py` pins uvicorn to one
  worker. Two workers would mean two scanners fighting over the same library.
- **A scan is two passes, and the second is the long one.** `checking` probes the files
  (minutes to hours); `repairing` then applies what they decided, one job at a time on the
  scan thread, and takes as long as the jobs do. With `max_actions_per_scan` in the thousands
  that is weeks, and the scan holds `_scan_lock` for all of it — the scheduled scan is silently
  skipped every tick, and "Scan now" is refused. Live, 2026-09-13: scan 30 had read
  `7,533 of 7,533 checked` for **six days** at 495 actions, and the only progress figure on
  show was the first pass's. `ScanProgress.phase`, `position` and `pending` describe the second
  pass; anything that reports a scan must read the phase, not just `checked/total`.
- **A stop must reach the job in flight, and it must not count as a failure.** The repairing
  loop always checked `_stop` between jobs; it never reached the job under way, and a transcode
  queued behind the continuous worker's encode sat on the semaphore for the length of *that*
  encode before it could even look at its cancel event. So `Scanner.request_stop` sets the
  in-flight job's cancel event (the scanner makes one per repair and hands it to `apply`),
  `Remediator._slot` polls the semaphore against the event instead of blocking on it, and a
  cancelled transcode returns *before* the failed-repair fall-through — which was a
  delete-and-re-search of the file being repaired. `docs/NOTES.md` previously blamed
  `pool.map` for a stop not working; it was wrong, and the measured story is there.

### Disc conversion

- **The per-scan cap paces the backlog; it is not a judgement on it.** Two discs a scan keeps
  one scan from becoming two days of MakeMKV, but every disc still waiting is a film Emby
  cannot play in a browser. `POST /api/scan/discs` is the one-off answer: a scan (same lock,
  same stop, a `scans` row with trigger `discs`) that enumerates the library, keeps only disc
  images, and converts every one the row does not refuse, in the usual order, with no cap. It
  acts on nothing but conversions, so whatever else a check finds on a disc waits for the
  ordinary scan and its caps. It runs on the scan thread rather than beside it because
  conversions take no remediator slot: a second converter running beside a scan would
  double the I/O and race it for the same discs.
- **Menus cannot come across, and nothing in this stack ever played them.** No
  Matroska file has ever held a DVD VM program or a BD-J title; MakeMKV does not
  preserve them and never has. Emby picks a title and plays it, from an image
  as much as from a file. So what a conversion actually costs is the
  navigation, and what it keeps — every audio track including the lossless
  ones, every subtitle track, the chapters, and the bonus features as files in
  `extras/` — is what anyone was opening the menu to reach. Do not accept a
  feature request to "keep the menus": the honest answer is that the format
  cannot and the player would not.
- **MakeMKV's own reported duration is the free verification, and it is the
  better one.** `_verify_conversion` compares the finished file against the
  length MakeMKV said the title was moments before writing it. That reference
  needs nothing to have been readable, which matters: the five images
  libudfread refuses have no `MediaInfo` at all, and they are exactly the ones
  worth handing to MakeMKV. The *arr's nominal runtime is the second reference
  and gets a much wider tolerance, for the same reason
  `duration_below_expected` exists.
- **An expired key reports as "no titles", which reads exactly like an
  unreadable disc.** Confirmed against makemkvcon 1.18.4 on the deployment
  target: a lapsed beta key produced `MSG:5073` ("Your temporary key has
  expired and was removed") and `MSG:5021` ("This application version is too
  old"), the drive list, and **not one TINFO record**. Without `_KEY_TROUBLE`
  that is indistinguishable from an image MakeMKV cannot open, and `_convert`
  would write `convert_skipped` on the disc permanently — on the first disc
  anyone converted. The patterns are matched on wording rather than MSG code
  because the codes have moved between releases and the wording has not; both
  real messages are pinned as test fixtures.
- **The work directory is the leftover, not a file.** A rip goes into
  `<name>.unfuckarr.convert/`, because MakeMKV names the files it writes and
  the only thing marking them as ours is the folder. `is_temp_output` therefore
  checks every path component rather than the filename — and the startup sweep
  removes directories as well as files, because a conversion killed by a
  restart is the 199 GB trap again with a partial Blu-ray inside it.
- **Nothing is re-encoded by a conversion.** MakeMKV stream-copies, so a UHD
  disc arrives already in HEVC and a conversion is minutes of I/O rather than
  hours of encode. Making it smaller stays the shrink path's job, on the
  ordinary Matroska file the conversion leaves behind, where it is already
  measured at both ends. Two proven steps beat one step doing two unproven
  things.
- **A conversion supersedes compat, hygiene and efficiency, so it decides
  before all three.** An image is not direct-playable, its tracks carry no
  tags, and it cannot be shrunk from where it sits; one conversion clears all
  of it. It is also strictly better than what the compat path would otherwise
  do to a disc, which is the byte-range encode that came out short live.
- **A disc offers one featurette several ways, and only one pair of them has
  identical segment maps.** Jurassic World Rebirth (2025), 77 titles: segment
  498 is the raw clip (title 71), the core of two playlists that differ only
  by a 3-second title card (`498,499` and `497,498,499`), and the tail of a
  56-minute "play all" of six featurettes. Deduping on an identical map kept
  all four, so 24 extras came to 31.6 GB beside a 76.3 GB feature, out of a
  94.5 GB image — with `keep_disc_image` off, a conversion that *grows* the
  library. `makemkv.select` now keeps an extra only for what it adds: at least
  `extras_min_seconds` not already in the feature or an extra already kept,
  with the shared part measured from below, out of durations MakeMKV itself
  reported. Two decisions inside that are deliberate:
  - **The pieces beat the play-all.** In Emby an extra is one item in a list,
    so six featurettes are choosable and one 56-minute file is not. Longest-
    first would keep the play-all and measure every piece against it, so a
    title waits until every candidate *playlist* inside it has been weighed.
  - **It waits for playlists, never for raw clips.** MakeMKV lists every
    `.m2ts` over `--minlength` beside the playlists, so a documentary
    authored as four clips arrives with all four listed; waiting for them
    would swap one film for four fragments cut at file boundaries.

  Behind both, `select` refuses any extra that would take MakeMKV's estimate
  of the output past the image's size: an image holds each segment once, so
  output bigger than it is something copied twice. The estimate runs a few
  percent high (79.98 GB promised, 76.3 GB written), so this errs towards
  dropping an extra, and `convert_output_larger` is still the measured check
  after the fact.

## Verified vs assumed

**Verified on real hardware — `vaapi`:** an AMD Radeon 880M (gfx1150) encodes 1080p MPEG-2 to
HEVC at ~12x realtime through `plan` → `build_command` → `run`, output probed as hevc/yuv420p
with the audio and duration intact. Two things had to be fixed to get there, and both are the
kind of thing only hardware finds: Debian stable's Mesa cannot initialise any AMD GPU newer than
RDNA2 (hence bookworm-backports in the Dockerfile, until v1.2.0 moved to linuxserver.io's
ffmpeg 8 and the VA drivers that come with it), and the command asked the GPU to filter
frames it had never decoded (see the trap below).

**Verified in live use (since 1.0.0), and the limits of it:** a real Sonarr, Radarr and Emby
setup has been connected and used against a ~17,000-file library. Genuinely exercised: library
enumeration from both *arrs, the settle timer on real arrivals, and real repairs — remuxes
completed and verified, originals recycled, delete-and-re-search triggered.

What that does **not** cover, found by auditing the live instance on 2026-08-15 rather than by
any test:

- **No scan has ever applied an action.** Eight scans, `actions=0` on every one, all stopped by
  the abort ratio (invariant 4). Every repair in the live activity log came from the watch
  folder, and 415 of its 505 action rows were one film looping against its own temp output
  (fixed in 5427095). The distinct-file count is 22.
- **Emby's `PlaybackInfo` is barely exercised.** `emby/not_in_emby` covers 17,569 of 17,715
  files — the path mapping does not resolve, so invariant 7 almost never fires and compat
  decisions come from the local codec table. The *connection* works; the lookup does not.
- Still untested: hardware *encode* against the live library (every observed repair was a
  stream-copy remux), the CA template install path, and large-library scan performance.

Keep this section honest. "It is running in production" is not the same claim as "the code path
has run", and this project has now been wrong about that once.

**Verified against the live Sonarr, 2026-09-03 — `intake`:** the queue shape was read off
Sonarr 4.0.19.2979 before a line was written (`downloadId`, `trackedDownloadState`,
`statusMessages`, `outputPath`, and the trap that a metadata-stuck torrent reports `size: 0`
*and* `sizeleft: 0`, so any `1 - sizeleft/size` progress figure divides by zero or reads as
complete). The classifier was then run against the live queue from a throwaway container with
the real media mounted read-only: three `importBlocked` downloads, all classified `manual`, and
still `manual` on a second run with the message table bypassed so only the file evidence
decided — 1.3–2.0 GB, 2437–2526 s, h264/mkv, opening cleanly. What that does **not** cover: no
`bad_release` has been produced from live data (the queue held none), and **no removal has ever
been executed against a real queue** — `remove_from_queue` is exercised only against a mock. The
`fix` action is therefore assumed, not verified. Also assumed: every entry in `ARR_SIDE_MARKERS`
except the by-ID match, which is the one that was read off the wire.

**Deployment note found the same day:** the *arr reports `outputPath` as its download client
sees it (`/downloads/...`), so `intake` needs a path mapping on the *arr to reach the files.
On the live install the downloads sit at `/mnt/user/media/downloads/complete`, inside the
existing `/mnt/user/media → /media` bind, so the mapping is `/downloads` → `/media/downloads/complete`
and no new volume is needed. Without a mapping every blocked download reads as `unrecognised`,
which is the safe direction but does nothing useful.

**Read off the live *arrs, 2026-11-03 — `replace`, and what was not run:** the release search
shape was read off Sonarr 4.0.20 (`rejections` as plain strings, `downloadAllowed`,
`mappedEpisodeNumbers`, `fullSeason`, `quality.quality.resolution`, `protocol`, `seeders`).
`history?downloadId=` returns the grab and the import, with `eventType` as a name, not a
number, and `data.importedPath` path-maps to the file unfuckarr sees. That was checked on two
Sonarr imports and two Radarr imports. Then a dry run of `choose` on the three largest
distinct shows among 1,549 `very_low_bitrate` files, with a real interactive search and
nothing grabbed. BattleBots S06E02 (720p HEVC, 0.99 Mbps) would take a 1.96 GB 1080p x265
torrent: 6.27 H.264-equivalent Mbps against 1.98. Storyville S2024E11 (1080p HEVC, 0.98 Mbps)
had nothing clearly better among 17 releases. Voyager's two-part Endgame had nothing among 122,
none of which covered both episodes. One search took 103 s, which is why `releases` waits
180. **Not run against anything real:** the grab, `find_grab`, `manual_import`, the ManualImport
command, removing our own grab, and `keep_copy` on Unraid's shfs. The bin and the library
report the same device, so it should be a hard link, but if `link` fails `keep_copy` makes a
full copy instead. Those paths are tested only against a fake *arr.

**Verified in CI** — the test suite, green, run against real ffmpeg output on every push:

- That the measurement decides, not a bitrate guess: a modest HEVC file and a fat MPEG-2 one
  both queue for measurement, the fattest is ordered first, a skip-listed codec is excluded only
  as a cost optimisation and included again when the list is emptied, and an HDR skip reads as a
  terminal `ok` rather than sitting in a backlog it will never leave.
- The whole check engine against files ffmpeg actually renders: good, garbage, truncated,
  MPEG-2/AVI, HEVC, dual-audio, faststart vs not.
- The transcode planner's copy-vs-encode decisions, and one full end-to-end run
  (MPEG-2 AVI → detected → H.264/MKV → output verified → original recycled → re-check passes).
- Both safety brakes — including that the abort ratio is measured against the library rather
  than the worklist, and that it still trips when the whole library fails — the action cap,
  that flag-only findings do not consume it, and that a
  transcode which fails to fix the file is not repeated for ever — including a run whose output
  is missing at verify, and a hygiene-triggered remux that leaves its warnings in place.
- That `*.unfuckarr.*` temp outputs are invisible to the walker and the watcher, and that the
  remediator refuses to act on one.
- The `fix_attempts` schema migration against a database created in the 1.0.0 shape.
- Recycle store/restore/sweep, including two files with the same basename.
- Path mapping, including that `/tv` does not rewrite `/tvshows`.
- The full API surface, settings round-trip, API-key gating, and the settle timer.
- **The quality search runs in CI**, not just locally: the runner installs the same static
  `ffmpeg-vmaf` the image ships, so the real-media shrink and the VMAF discrimination tests
  execute there rather than skipping. Before that, the part of the application that decides
  whether a re-encode may replace someone's file was the one thing CI could not exercise.
- The web UI: dashboard, files list, file drawer, and a settings round-trip driven through the
  real page in a browser, persisted to disk.
- **The Docker image builds and runs, with both ffmpegs.** CI boots it and asserts `/health`,
  `/api/status`, the served UI, and — since 2026-08-19 — that the image really carries both
  halves of the transcoding stack: Debian's ffmpeg 5.1.9 for encoding, the static `ffmpeg-vmaf`
  with a working `libvmaf` filter for scoring, and the `bluray` and `subfile` protocols the disc
  reader needs. Build-time greps prove the layer; the smoke test proves the image. Also
  `ffmpeg -version`; the log shows the PUID/PGID drop working
  (`unfuckarr starting as unfuckarr:unfuckarr (1000:1000)`). Multi-arch amd64 + arm64 on tags.
  This is the only container proof available — there is no runtime on the dev machine.
- That the scheduled-scan time survives a restart.
- **Stopping a scan, in both passes**: a stop during checking discards the probe queue rather
  than draining it; a stop during repairing reaches the job in flight through its cancel
  event, including one that landed in the gap before the job registered it; a job waiting for
  the transcode slot is cancelled without waiting for the slot's holder; a cancelled repair
  leaves the file untouched, counts no attempt and never falls through to a redownload; the
  repairing pass reports its own `position`/`pending`; scans a restart killed are closed at
  startup; and stop/restart over the API, including a restart withdrawn by a later stop.
  Every one of these was run against the pre-fix sources first and failed there.
- **`intake`, 46 tests**: that `triage` has no route to `bad_release`; that the live by-ID
  message and the permissions/upgrade/parse family all read as `manual`; that an empty, packed,
  junk-only, sample-only, unopenable or far-too-small download reads as `bad_release` while a
  complete healthy one never does even with the policy set to `fix`; that a **season pack** is
  not read as a sample (Sonarr puts the pack's total size on every episode's record, so judging
  completeness by the largest single file condemned all twenty — the completeness test measures
  every video present instead); that an empty directory where the *arr recorded gigabytes is a
  path problem rather than a bad release; both brakes (the blocked-ratio abort with its
  small-queue floor, and the per-pass cap); that a paused service acts on nothing; that an item
  is acted on once; that `blocked_since` survives a renumbered queue and resets when a download
  goes back to downloading; and that **an unreachable *arr does not retire what it was
  tracking** — reading an outage as an empty queue would lose `blocked_since` on every item and
  restart every timer on reconnection.
- **The shrink path, including a full pass against real media** — search, encode, structural
  verification, realised-saving check, VMAF verification of the finished file, recycle, replace,
  and the permanent marker. Plus every brake individually: never twice, never reassessed, a
  forced request reopening a skipped file but not a shrunk one, a projection under the floor
  never starting an encode, an output that is not smaller being discarded, an output that
  measures below target being discarded, one bad sample failing a passing mean, an unverifiable
  output being discarded, HDR left alone, a missing metric not writing the file off, the shrink
  window wrapping past midnight, shrinks staying out of the abort ratio, their own cap, repairs
  ordered ahead of them, and the six new columns migrating onto a 1.0.0-shaped database. And
  one job per file: a second job for a file being shrunk standing down (and the worker not
  offered it), a job that waited not re-shrinking what another just shrank, and a file that
  changed during the search or the encode being neither encoded nor replaced, with nothing
  counted — each run against the old source first and failing there.
- **The same race for a transcode and a conversion.** A job that waited does not re-run its
  plan on what another just transcoded, re-convert a disc another just converted (image
  recycled or kept), or retry past a cap another job has just reached. A file or disc replaced
  while queued for the slot, after its probe, while MakeMKV read it, during the remux, copy or
  verification is never swapped. A failure on a replaced file is neither counted, written off,
  nor redownloaded. Each was run against the old source first and failed there.
- That VMAF actually discriminates: a near-lossless re-encode scores above 90 and CRF 51 below
  80, measured against media ffmpeg rendered.
- **Disc images**, against ISO9660 volumes the tests assemble byte by byte (so no fixture and no
  `xorriso` on the runner): pure-UDF recognised as Blu-ray, a DVD recognised from its VIDEO_TS
  with the menu VOB correctly excluded, an ISO9660 bridge still read as Blu-ray, a truncated or
  non-disc image refused, libbluray chatter not counted as damage, an unopenable image producing
  an info finding and a `none` decision, and the DVD `subfile` route reading a real MPEG-PS
  stream back out of a real image through the byte range the parser computed.

**Calibrated on real media, 2026-08-20**, with the fixed comparison — one 6-second 1080p window
cut losslessly out of a 28.9 Mbps H.264 Blu-ray remux, every candidate encoded from that window
and scored against it:

| target | hevc_vaapi | libx265 |
|---|---|---|
| control (near-lossless) | QP 1 → **99.87** | CRF 0 → **99.73** |
| excellent (95) | QP 22 → 95.55, 9.3 Mbps | CRF 18 → 95.34, 8.1 Mbps |
| **good (92)** | **QP 26 → 91.96, 2.2 Mbps (92% smaller)** | **CRF 22 → 92.46, 2.7 Mbps (91% smaller)** |
| acceptable (85) | QP 31 ≈ 85, ~1 Mbps | CRF 29 ≈ 85, ~0.7 Mbps |

Two things follow. **The default range 18–34 brackets all three tiers for both encoders**, with
the "good" target landing mid-range where a bisection can actually find it — so it needs no
change. And **VAAPI is not the poor relation here**: at the 92 target it reached a slightly lower
bitrate than x265 `medium` for the same score. That is one window of one file and should not be
read as a general claim about the encoders, but it does mean there is no quality argument for
preferring software once the geometry bug is fixed.

The control rows are the point of the table. Before `extract_window`, those same two encodes
scored 76.7 and 62.

**Verified on the GPU, 2026-08-19** — `governor.py` driving a real 4K HEVC VAAPI encode in the
shipped container, measured through `drm-engine-enc`:

| asked for | settled at | on-fraction |
|---|---|---|
| 50% | **50.5%** (range 49–56%) | 0.51 |
| 25% | **27.0%** (range 24–61%) | 0.26 |

The first two or three samples of any run read 96–97%: the controller deliberately runs the first
period flat out to find out whether the job touches the encode engine at all, and averaging those
in is what makes a correct governor look like it overshoots. Judge it on the settled figure.

**Verified against the live library on 2026-08-19** — 104 real disc images, read with the
container's own ffmpeg:

- `disc.identify` classified all 104 correctly (98 pure UDF, 5 UDF+ISO9660, 1 ISO9660/BDMV).
- 99 of 104 opened through `bluray:` and gave full stream information — an 88 GiB image reporting
  2h17m of HEVC 4K HDR with six audio tracks, at 89 Mbps, which is the best shrink candidate in
  the library.
- 5 could not be opened by libudfread (UDF 2.50 metadata partitions: *"read metadata file 0:
  unexpected tag 261"*, *"ECMA 167 Volume Recognition failed"*). Those now produce
  `disc_not_inspectable` and no action, where previously they produced `probe_failed` and a
  redownload.
- Seeking an hour into a 4K disc and encoding two seconds took 5 seconds, so the quality search
  is usable on a disc rather than merely possible.

**Still assumed:**

- **`dolby_vision_baked` rests on 22 files.** Checked inside `unfk` on 2026-11-15 with the
  worktree's code: it flags all 20 of the 22 still on disk (Andor S02E01/E07 and Bridgerton
  S02E02 had been replaced that evening, and their replacements pass), and none of Blade
  Trinity, Futurama S11E05, the eight Scott Pilgrim Takes Off or the sixty The Wire files. It
  also flags The Pitt S02E08 (the shrink's baked output, its replacement still downloading) and
  The Predator (2018), a shrink output whose release says DV with no HDR; the first sweep that
  day called its picture a warm grade, by eye and with nothing to compare. The signals are evidence from one
  library, not a specification: a DV-named release that some tool tone-mapped properly and left
  untagged would be flagged too, and a baked re-encode whose name drops the DV and whose range is
  limited would not.
- **A colour replacement has never been grabbed by this code.** The two grabbed on 11-15 for
  baked files (The Pitt, Rings of Power) were by hand, through the same calls; `choose`'s colour
  mode picks the smallest release that passes, and a 10-bit re-encode of a profile 5 source can
  pass it and only be caught on arrival.
- **`allow_hdr` is better than it was and still not proven.** `transcode.colour_args` now carries
  the transfer function, primaries, matrix and range onto the encode — ffmpeg does not do that on
  its own, and without them an HDR re-encode plays grey and washed out with nothing reporting it.
  What is *not* carried is mastering-display and MaxCLL side data, which needs per-encoder
  plumbing (`-x265-params master-display=...`) and there is no HDR source on the dev machine to
  verify against. That is why the default stays off, and why most 4K discs report
  `hdr_not_shrunk` rather than being touched. Do not flip the default without an HDR file to
  check the output against.
- **The continuous worker has never run against the live library.** Its parts are covered — the
  candidate query, the idle conditions, the governor against a real GPU — but "a worker that runs
  for weeks" is a claim only time can support, and the failure mode to watch for is the backlog
  not draining because every candidate fails for the same reason.
- **Encoding *out of* a disc image does not work yet, and is off by default**
  (`shrink_disc_images`). Reading and measuring them is verified against the real library; the
  full encode is not — on the live run it came out short, 1620s of a 6604s film, on a stream read
  through `concat:`/`subfile`. Every one was caught by the duration check in `_verify_output` and
  discarded, so the failure mode is wasted CPU rather than damaged media, but it is wasted a
  whole encode at a time. The likely culprit is timestamp handling on a raw MPEG-TS byte range;
  `-fflags +genpts+igndts` is already set, so it needs a proper look rather than another guess.
- **No disc has actually been shrunk.** The read path is verified against the real library; the
  write path — a multi-hour 4K HEVC encode out of a disc image, replacing a 90 GB `.iso` with an
  `.mkv` — has not been run. Note also that most 4K discs are HDR, and `allow_hdr` is off by
  default, so out of the box the majority of them will report `hdr_not_shrunk` and be left alone.
- **Nothing has been shrunk on the live library.** The whole path is exercised end to end in CI
  against real media, and the search has been run by hand against a 400 MB 720p clip (83 Mbps →
  CRF 29 at VMAF 92.7). What has *not* happened is a shrink of a real 40 GB remux, on the array,
  with the hardware encoder — so the timings are arithmetic, and `hevc_vaapi`'s `-qp` scale has
  never been through the search at all. Expect the first live run to want `crf_min`/`crf_max`
  adjusting for VAAPI, whose QP numbers do not mean what libx265's CRF numbers mean.
- **The read path has now been run against real discs; the write path has not.**
  With a fresh beta key, makemkvcon 1.18.4 was pointed at two Blu-ray images
  from the live library and the output parsed by `makemkv.titles` and
  `makemkv.select`:

  - *Mortal Kombat: Annihilation* — 3 titles. Selected the 94.8 min feature
    with 17 chapters against a 95 min *arr runtime; one 90 s extra kept, one
    75 s title rejected under the floor.
  - *No Time to Die* — **54 titles**. Selected the 163.6 min feature (20
    chapters, 83.8 GB) against a 163 min runtime, kept 6 extras between 4 and
    47 minutes, rejected 43 as too short and **4 as duplicates**.

  That duplicate count is the finding. Titles 1 and 52 are the same 83.77 GB
  under two playlists — same duration, same segment map — so without the
  segment-map dedupe a conversion would have written **167 GB for one film**.
  It also exposed a real bug: only title 1 carries the chapter marks, and
  ordering by index alone kept the right one by luck. `select` now breaks a tie
  on chapter count first.

  **What these two discs do *not* prove is the case MakeMKV is here for.** Both
  features are a single segment, so `disc.bluray_main_title`'s largest-`.m2ts`
  heuristic would have found them too. A seamless-branching disc, where it
  would not, is still untested.

- **A conversion has now run end to end, and it found the feature could not
  fire.** A 17 GB Blu-ray converted in **121 seconds** — 95 min feature, 17
  chapters, one extra placed in `extras/`, the image kept, the database row
  moved. But `check_file` on that image returned **`corrupt`**, from 207 decode
  errors that were entirely artefacts of reading it: DTS `Error submitting
  packet to decoder` on a secondary audio track, and h264 `error while decoding
  MB` at the seek points. `corrupt` decides before the disc branch, so
  `decide` returned **`repair`** — a remux a disc cannot have — and its failure
  falls through to a redownload that deletes the disc.

  MakeMKV's stream copy of the same disc probes with **zero** decode errors,
  which is what settles that the disc was fine and the reading was not.

  Two changes, and both are load-bearing. `is_noise` takes an `on_disc` flag
  and filters those artefacts only for a disc — they are the *primary* evidence
  of damage in an ordinary file and still count there. And `decide` now sends a
  disc with integrity findings to the conversion rather than to repair: the
  conversion changes nothing until MakeMKV has produced a title of the right
  length, so it is both the gentler answer and the one that finds out.

  Sampled across 15 disc images, **2 read as `corrupt` from read artefacts
  alone**. Do not read that as "most discs are fine" — read it as: the failure
  is intermittent, it depends on the audio layout of the disc, and before these
  changes each occurrence was one scan away from deleting a good Blu-ray.

- **The tool now runs from unfuckarr's own image, and `rip` works.** MakeMKV
  1.18.4 was installed from the `~heyarje/makemkv-beta` PPA as a signed apt
  source — not from makemkv.com, whose download host was answering
  Cloudflare 525 to everyone — until the PPA dropped it; since 2026-10-14 it
  is built from makemkv.com's tarballs. Built on the target and driven by this codebase:
  `titles` read 51 titles off a UHD disc, `select` picked the feature and six
  extras, and `rip` produced a 4.2 min extra in 5 seconds — **HEVC 3840x2160
  10-bit, AC3 5.1, 251.8s against the 251s MakeMKV promised (0.32% drift)**.
  That last figure is `_verify_conversion`'s primary check, measured on real
  media for the first time.

  Worth drawing out, because it decides what this feature is *for*: on a UHD
  disc the video is already HEVC, so a conversion is a stream copy that yields
  HEVC in Matroska with no encode, and the HDR survives because nothing decodes
  it. `allow_hdr` gates the *shrink*, never this.

  Building it also found that the application image ships no `curl`, which the
  key wrapper needs and whose absence is silent by design.

- **Discs are converted live, but only single-segment ones have been seen.**
  `disc_action` has been `convert` on the live instance since 2026-08-24, and
  `totals.discs_converted` read 22 on 2026-10-13 (Fast & Furious on 10-08: a
  107 min, 20-chapter feature and three extras placed in `extras/`). CI still
  runs the path against a stand-in that speaks MakeMKV's protocol, because
  MakeMKV cannot be installed there. What none of it proves is the only thing
  MakeMKV is here for: that it picks the right playlist off a real Blu-ray with
  seamless branching.
- **The feature is still chosen by length and nothing more.** "The longest
  title is the feature" was right on every disc measured, and the discs where
  it will not be — an anthology, a TV season on one disc, a concert film with
  a longer bonus concert — are real and are not represented in any test here.
  `max_extras` and the extras floor limit the damage; nothing prevents it.
- **The extras are now chosen by overlap, and that is verified on one disc's
  structure, not on a rip.** The real 77-title output of Jurassic World Rebirth
  is a test fixture: the old selection kept 24 extras (33.5 GB by MakeMKV's
  estimate), the new one keeps 14 (13.0 GB), every featurette once, and
  feature plus extras come to 93.0 GB against a 94.5 GB image. What that does
  *not* cover: no conversion has run with the new selection, so the written
  sizes are MakeMKV's estimates; and the four live discs that came out larger
  than their image (The Hunger Games, Once Upon a Time in Hollywood,
  Dragonslayer, Ratatouille) were converted before anyone captured their
  robot output, so that this catches them is inferred from their `extras/`
  folders — near-identical pairs and a 122-minute play-all — not measured.
  Overlap made of clips shorter than `--minlength` cannot be measured and
  counts as new, so it can still be copied twice; on Rebirth every such clip
  is a 3–4 second title card. One deliberate loss: a 77-second piece reached
  only through a play-all (Rebirth's title 2) goes when the play-all does,
  because on its own it is under the 90-second floor.
- **MakeMKV 2.0.0 cannot open a Blu-ray image; 2.1.0 can, and is what the image builds.**
  Measured 2026-10-13 on the deployment target: 2.0.0 builds cleanly and answers
  `info disc:9999` in exactly 1.18.4's shape, then segfaults (exit 139, a NULL read inside
  `makemkvcon`) on `info iso:`, straight after `AACS directory not present`. So the version
  probe proves nothing about a new release: only `TCOUNT` on a real image does. On 2026-12-29
  makemkv.com dropped the 1.18.4 tarballs the image was pinned to (its `/download/` then
  *redirects* the old name to the current file, so a stale pin fails as a checksum mismatch),
  and 2.1.0 was tested against the three images left in the library, none with an `AACS`
  folder: 2.0.0 still crashed on all three, and 2.1.0's `CINFO`/`TINFO`/`SINFO` lines,
  `select`'s choices and two ripped extras' stream hashes were all identical to 1.18.4's.
  **Not run on 2.1.0:** a full feature, a non-UHD Blu-ray, a DVD, a disc with branching.
  `Dockerfile.overlay` is for when no version will build. The 2.0.0 crash was upstream's, on any Blu-ray without an
  `AACS` folder — 93 of the live box's 95 images, the other two not UDF — and
  is reported on Windows too. What *was* run on 2026-10-13, on
  1.18.4 with this code, from a copy of the live box's keyless
  `settings.conf`: the full `check_file` → `decide` → `apply` on a 94.5 GB
  UHD image (Jurassic World Rebirth) — key fetched, 77 titles, 8020 s /
  20-chapter feature verified to 0.01 s, HEVC 10-bit PQ and TrueHD intact,
  24 extras placed, 1,307 s. That rip is also the one *written* measurement of
  the old extras selection on this disc: 31.6 GB of extras on disk (MakeMKV
  estimated 33.5), feature plus extras 13 GB *larger* than the image — the
  case the overlap selection above was built for.
- **No Unraid server has installed the CA template.** It is written against the CA conventions
  used elsewhere in this fleet (root `<Container version="2">`, no trailing colon on subcategory
  tokens, per-image `<Registry>` URL) and `scripts/validate_template.py` checks those in CI, but
  "valid XML" and "installs cleanly" are different claims.
- **`qsv`, `nvenc` and `videotoolbox` are untested** — command-line construction only, no Intel,
  NVIDIA or macOS hardware has ever run them. (`vaapi` is now verified; see below.)
- **Performance on a very large library is unmeasured.** `sample` depth should be a few seconds
  per file, but 10,000-file behaviour is still arithmetic, not measurement.
- ~~Interface binding not yet observed against a real `tailscale0`~~ — it now is: the live
  container runs `UNFUCKARR_BIND_INTERFACE=tailscale0` under Unraid's per-container Tailscale,
  bound to the tailnet address with the LAN refusing connections. That first live run also found
  the healthcheck bug (a hard-coded 127.0.0.1 probe reports a healthy tailnet-bound server as
  dead) — hence `unfuckarr/healthcheck.py` probes the address `resolve_host` returns.

## Layout

```
unfuckarr/
  config.py          Settings model, JSON persistence, env overrides, path mapping
  db.py              SQLite schema + per-thread connections
  probe.py           ffprobe/ffmpeg wrappers, MediaInfo, decode passes, faststart
  checks/
    __init__.py      Finding, CheckResult, status precedence
    integrity.py     Is it intact? + looks_repairable()
    compat.py        Local Emby direct-play model + the three presets
    hygiene.py       Stream metadata
    colour.py        Dolby Vision with no fallback (profile 5) — never re-encoded;
                     and its colour already baked in by a re-encode — replaced
    efficiency.py    Is it far bigger than it needs to be? + the bitrate arithmetic
  clients/
    arr.py           Sonarr + Radarr v3
    emby.py          PlaybackInfo, item index, activity log
  transcode.py       Plan builder, ffmpeg command, progress runner
  quality.py         Metric discovery, sampling, VMAF/SSIM scoring, the CRF search
  governor.py        Per-process GPU encode share from fdinfo, held by SIGSTOP/SIGCONT
  disc.py            Reading .iso/.img without mounting: a UDF reader (metadata
                     partitions included), ISO9660 for DVDs, subfile/concat URLs
  makemkv.py         Converting a disc image to Matroska through an external
                     MakeMKV: robot-output parsing, title selection, the rip
  intake.py          The download queue: imports the *arr will not make, and
                     the evidence that tells a bad release from a good one
  replace.py         Replacing a heavily re-encoded file with a better release
  episode_titles.py  Does a release name the episode it would replace?
  release_language.py  Is it in the original language, and only that?
  recycle.py         Recycle bin + retention
  remediation.py     decide() and Remediator
  scanner.py         Enumeration, check_file, the scan loop, the brakes
  watcher.py         Watch folders + settle timer
  service.py         Scheduler, single-flight scan, watch wiring
  state.py           Live state + SSE event bus
  api.py             FastAPI app
web/                 index.html + app.js + style.css, no build step
unraid/              CA template (must be copied into the templates repo to list)
```

## Sibling projects

Packaging follows the conventions in `stoatworks-unraid` — but note that repo's generators
**must not** be pointed at this one: unfuckarr has a hand-written Dockerfile (`hasOwnDocker`),
because a generated static-site image would serve nothing.

## Notes

`docs/NOTES.md` carries this repo's working notes — current status, decisions
already made, and the traps that have actually bitten. Read it before changing
anything non-obvious. Cross-cutting fleet knowledge lives in
[fleet-notes](https://github.com/stoatworks-labs/fleet-notes).
