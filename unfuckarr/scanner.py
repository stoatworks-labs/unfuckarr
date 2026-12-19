"""Library enumeration, the per-file check, and the scan loop.

The scan is deliberately conservative about acting. Two brakes exist because
the failure mode that matters is not "missed a broken file" — it is "the array
was unmounted at 3am and unfuckarr deleted the library":

* ``max_actions_per_scan`` caps how many files one pass may touch.
* ``abort_if_failure_ratio_over`` stops the pass entirely when most of the
  library suddenly looks broken, which is what a missing mount looks like.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

from . import db, disc, recycle, transcode
from .checks import CheckResult, Finding
from .checks import colour as colour_checks
from .checks import compat as compat_checks
from .checks import efficiency as efficiency_checks
from .checks import hygiene as hygiene_checks
from .checks import integrity as integrity_checks
from .clients.arr import ArrClient, ArrError
from .clients.emby import EmbyClient, EmbyError
from .config import VIDEO_EXTENSIONS, Settings
from .probe import MediaInfo, ProbeError, probe
from .remediation import Decision, Remediator, convert_blocked, decide
from .state import ScanProgress, bus, clear_task, publish_scan, set_task, state

log = logging.getLogger(__name__)


# -- enumeration ----------------------------------------------------------

def walk_video_files(root: str) -> Iterable[str]:
    """Every video file under ``root``, skipping the noise.

    ``.grab``/``incomplete`` hold partial downloads, Emby/Plex metadata
    directories hold trailers and theme videos that are not library items, and
    ``*.unfuckarr.*`` is our own in-flight transcode output. ``EXTRAS_DIRS``
    holds bonus features — including the ones a disc conversion writes there —
    which are extras of a library item rather than items themselves.
    """
    skip_dirs = {"@eaDir", ".grab", "incomplete", "extrafanart", "extrathumbs",
                 ".unfuckarr", "lost+found", ".Trash", ".recycle", "recycle"}
    skip_dirs |= transcode.EXTRAS_DIRS
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if d not in skip_dirs and not d.startswith(".")]
        for name in filenames:
            if name.startswith(".") or transcode.is_temp_output(name):
                continue
            if Path(name).suffix.lower() in VIDEO_EXTENSIONS:
                yield os.path.join(dirpath, name)


def collect_library(s: Settings) -> tuple[list[dict[str, Any]], list[str]]:
    """Build the file inventory from the *arrs plus any extra roots.

    Returns the rows and a list of problems worth showing in the UI rather
    than raising — one unreachable Radarr should not stop a Sonarr sweep.
    """
    rows: dict[str, dict[str, Any]] = {}
    problems: list[str] = []

    for cfg, flavour in ((s.sonarr, "sonarr"), (s.radarr, "radarr")):
        if not cfg.enabled or not cfg.url:
            continue
        try:
            for item in ArrClient(cfg, flavour).library():
                rows[item["path"]] = item
        except ArrError as exc:
            problems.append(f"{flavour}: {exc}")
            log.warning("%s enumeration failed: %s", flavour, exc)

    for root in s.extra_library_paths:
        if not root or not os.path.isdir(root):
            if root:
                problems.append(f"library path not found: {root}")
            continue
        for path in walk_video_files(root):
            rows.setdefault(path, {
                "path": path, "arr_id": None, "arr_parent_id": None,
                "arr_episode_ids": None, "title": Path(path).stem,
                "expected_runtime": 0, "size": 0, "quality": "", "release": None,
                "source": "folder", "library": Path(root).name or root,
            })

    return list(rows.values()), problems


def sync_inventory(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """Upsert the inventory. Returns (seen, dropped)."""
    conn = db.connect()
    seen = 0
    with conn:
        for r in rows:
            try:
                stat = os.stat(r["path"])
                size, mtime = stat.st_size, stat.st_mtime
            except OSError:
                size, mtime = r.get("size") or 0, 0.0
            conn.execute(
                """INSERT INTO files
                     (path, library, source, arr_id, arr_parent_id, arr_episode_ids,
                      title, size, mtime, expected_runtime, release)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET
                     library=excluded.library, source=excluded.source,
                     arr_id=excluded.arr_id, arr_parent_id=excluded.arr_parent_id,
                     arr_episode_ids=excluded.arr_episode_ids,
                     title=excluded.title, size=excluded.size, mtime=excluded.mtime,
                     expected_runtime=excluded.expected_runtime,
                     release=excluded.release""",
                (r["path"], r.get("library"), r.get("source"), r.get("arr_id"),
                 r.get("arr_parent_id"),
                 json.dumps(r["arr_episode_ids"]) if r.get("arr_episode_ids") else None,
                 r.get("title"), size, mtime, r.get("expected_runtime") or 0,
                 r.get("release") or None),
            )
            seen += 1

    # Files the *arrs no longer list have been deleted or moved elsewhere.
    # Drop them so the dashboard counts stay honest.
    known = {r["path"] for r in rows}
    dropped = 0
    for row in db.q("SELECT path FROM files"):
        if row["path"] not in known:
            db.ex("DELETE FROM files WHERE path=?", (row["path"],))
            db.ex("DELETE FROM findings WHERE path=?", (row["path"],))
            dropped += 1
    return seen, dropped


# -- per-file check -------------------------------------------------------

def _verdict_without_reasons(result: CheckResult) -> bool:
    """Emby refused the file but would not say why.

    A reason `EmbyClient.diagnose` worked out still counts as Emby not having
    said: it names the part of the profile, not the track or the flag, and
    the local table is what says which track that is.
    """
    return any(f.code == "no_direct_play"
               and (not (f.data or {}).get("reasons")
                    or (f.data or {}).get("inferred"))
               for f in result.findings)


def check_file(path: str, s: Settings, expected_runtime: int | None = None,
               emby: EmbyClient | None = None,
               already_shrunk: bool = False,
               release: str | None = None) -> tuple[CheckResult, MediaInfo | None]:
    """Run every enabled check against one file.

    ``release`` is the title of the release the file came from — the *arr's
    ``sceneName``, kept in ``files.release`` — when there is one. Only the
    colour check reads it (`checks.colour.baked`).
    """
    result, info = integrity_checks.check(
        path, s.integrity, ffprobe=s.ffprobe_path, ffmpeg=s.ffmpeg_path,
        expected_runtime=expected_runtime,
    )

    if info is None:
        # ffprobe never got a look, so compat and hygiene have nothing to say.
        if not result.findings and not result.error:
            result.error = "no media information"
        return result, None

    result.probe = info.summary()

    # Emby's own verdict is authoritative; when it answers, the local codec
    # model is skipped so the two cannot contradict each other in the UI.
    answered = False
    if emby is not None and s.emby.enabled and s.emby.use_playback_info:
        try:
            answered = emby.check_direct_play(path, s.emby_compat, result)
        except EmbyError as exc:
            result.add(Finding("emby", "emby_unreachable", "info", str(exc)))
    # A "no" with no `TranscodeReasons` behind it settles *whether* the file
    # plays and says nothing about *what* to change — and the whole planner
    # reads the reasons. Emby 4.9.5.0 answers that way for every file measured
    # (2026-08-27, 63 of 63 no-direct-play verdicts across a 160-file sample),
    # so the local codec table has to supply the actionable half or the plan
    # collapses to a stream copy that cannot possibly clear the verdict. This
    # does not weaken invariant 7: the two only ever run together when they
    # already agree the file is bad, so they cannot contradict each other.
    if not answered or _verdict_without_reasons(result):
        compat_checks.check(info, s.emby_compat, result)
    # Outside the condition above on purpose: Emby says yes to a Dolby
    # Vision file with no fallback, and that yes is how the purple picture
    # reaches the screen (`checks.colour`).
    colour_checks.check(info, s.emby_compat, result, release=release)

    hygiene_checks.check(info, s.hygiene, result)
    efficiency_checks.check(info, s.efficiency, result,
                            already_shrunk=already_shrunk, release=release)
    return result, info


def persist_result(path: str, result: CheckResult, info: MediaInfo | None,
                   size: int, mtime: float) -> None:
    now = time.time()
    # The ordering key rides along on the finding that created it, so the
    # continuous worker can pick the fattest candidate with a plain ORDER BY
    # rather than re-probing the library to work out what to do next.
    priority = None
    for f in result.unmeasured:
        priority = f.data.get("ratio")
        break
    # `size` and `mtime` travel with the rest, because a file that was just
    # rewritten in place is a different size and nothing else updates the
    # column until the next full enumeration. Leaving it stale made the first
    # live shrink report a saving of zero: 10.71 GiB became 3.45 GiB on disk
    # while `files.size` still said 10.71, and the reclaimed total is
    # `shrunk_from - size`.
    db.ex("UPDATE files SET status=?, last_checked=?, last_result=?, probe=?, "
          "checked_signature=?, shrink_priority=?, size=?, mtime=? WHERE path=?",
          (result.status, now, json.dumps(result.as_dict()),
           json.dumps(info.summary()) if info else None,
           f"{size}:{mtime}", priority, size, mtime, path))
    # Findings are replaced wholesale each pass; the previous set is resolved
    # rather than deleted so the activity view can show what changed.
    db.ex("UPDATE findings SET resolved=? WHERE path=? AND resolved IS NULL",
          (now, path))
    for f in result.findings:
        db.ex("INSERT INTO findings (path, category, code, severity, detail, created) "
              "VALUES (?,?,?,?,?,?)",
              (path, f.category, f.code, f.severity, f.detail, now))


# What a pass records about the *bytes* at a path rather than the path itself,
# with the value a file that has never been touched carries. Rows are keyed by
# path and an *arr upgrade imports under the same name, so without a reset the
# new file inherits all of it.
FILE_HISTORY: dict[str, Any] = {
    "fix_attempts": 0,
    "shrunk": None, "shrunk_from": None, "shrink_score": None,
    "shrink_metric": None, "shrink_skipped": None, "shrink_attempts": 0,
    "converted": None, "converted_from": None, "convert_skipped": None,
    "convert_attempts": 0,
    "last_research": None, "research_attempts": 0,
}


def _signed_size(signature: str | None) -> int | None:
    try:
        size = int(str(signature).split(":", 1)[0])
    except (TypeError, ValueError):
        return None
    return size or None              # "0:0.0" is a stat that failed, not a size


def forget_replaced(row: Any) -> dict[str, Any]:
    """The row as a dict, its history cleared if the file is not the one it describes.

    `checked_signature` is the size and mtime of the file the last check saw,
    and every swap unfuckarr makes writes the replacement's at the moment of
    the swap (`Remediator._move_db_row`, `recycle.restore`). So a file on disk
    that differs from it was put there by something else — in practice an *arr
    importing an upgrade under the same name — and the attempts, verdicts and
    cooldowns recorded against the old bytes say nothing about the new ones.
    Live, 2026-11-24: the genuine Cosmos (2014) remux arrived over a misfiled
    1980 pack and inherited its history episode for episode; six episodes were
    refused as already transcoded, and two were fully re-encoded as a "second
    go" when all they needed was an AC-3 track.

    Only the size decides. A changed mtime with the same size is a mover, a
    backup tool or a `touch`, not a new file — and forgetting `shrunk` on one
    of those would shrink the file a second time (invariant 11). An upgrade is
    never byte-for-byte the same length as what it replaced.

    Every path that reads a row and then checks or acts on the file calls this
    first: the scan, the watch folder, the shrink worker, the playback-failure
    check, and the UI's re-check and forced actions. `arr_id` is left alone; the next
    enumeration brings the new one.
    """
    record = dict(row)
    path = record.get("path")
    recorded = _signed_size(record.get("checked_signature"))
    if not path or recorded is None:
        return record
    try:
        size = os.stat(path).st_size
    except OSError:
        return record
    if size == recorded:
        return record
    forgotten = {k: record[k] for k, clean in FILE_HISTORY.items()
                 if k in record and record[k] not in (clean, None)}
    if not forgotten:
        return record
    db.ex("UPDATE files SET " + ", ".join(f"{k}=?" for k in FILE_HISTORY)
          + " WHERE path=?", (*FILE_HISTORY.values(), path))
    record.update(FILE_HISTORY)
    db.log("file_replaced", "info", path, {
        "was": recorded, "now": size, "forgot": forgotten,
        "note": "replaced by something other than unfuckarr; its history "
                "described the old file"})
    return record


def needs_check(row: Any, s: Settings) -> bool:
    """Whether this file is worth probing again this pass."""
    if not s.schedule.skip_unchanged:
        return True
    if row["last_checked"] is None:
        return True
    try:
        stat = os.stat(row["path"])
    except OSError:
        return True                      # gone or unreadable — worth reporting
    signature = f"{stat.st_size}:{stat.st_mtime}"
    if row["checked_signature"] != signature:
        return True
    # A disc image a pass could still convert is re-checked on every pass,
    # whatever its status says, because only a re-check reaches `decide`, and
    # `decide` is what converts it. The images libudfread refuses — the
    # `disc_not_inspectable` ones — have no probe, no Emby verdict and nothing
    # found wrong, so they read "ok", and an unchanged "ok" file waits
    # `recheck_after_days` before anything looks at it again. Live on
    # 2026-10-22 that was 11 of the 96 images waiting, Prometheus and My
    # Neighbor Totoro among them, both failing in Emby that morning: never
    # converted, and invisible to the failed-to-play ordering in `_remediate`
    # as well. The readable images are "incompatible" and re-checked every
    # pass already, so this costs one failed open each for the rest.
    if (disc.is_disc_image(row["path"]) and convert_blocked(s) is None
            and Remediator.convert_refused(dict(row)) is None):
        return True
    # Emby's verdict was set aside last pass because Emby had not re-read the
    # file (`emby_stale`), so the file was judged on the local table alone and
    # most likely reads "ok". Waiting `recheck_after_days` before asking Emby
    # again would leave a file Emby still refuses looking fixed for a month.
    # A substring, not a parse: it is our own code in our own JSON, and this
    # runs for every file in the library on every pass.
    if '"emby_stale"' in (row["last_result"] or ""):
        return True
    # "unmeasured" belongs with "ok" here, not with the faults. Nothing is
    # wrong with the file; it is waiting for a quality search that the
    # per-scan cap doles out slowly. Re-probing every one of them on every
    # pass would mean probing the entire library nightly for ever, because the
    # backlog is the whole library to begin with.
    if row["status"] not in ("ok", "unmeasured"):
        return True                      # keep re-reporting a known-bad file
    age_days = (time.time() - row["last_checked"]) / 86400
    return age_days >= s.schedule.recheck_after_days


# -- the scan -------------------------------------------------------------

class Scanner:
    def __init__(self, settings_getter, remediator: Remediator):
        self._settings = settings_getter
        self.remediator = remediator
        self._stop = False
        # The cancel event of the repair being applied right now, so a stop
        # can end it rather than wait for it. A transcode is minutes, a
        # shrink is an hour or more, and a job queued behind the continuous
        # worker's encode would otherwise sit on the semaphore for the length
        # of *that* encode before it even noticed it had been cancelled.
        self._applying: threading.Event | None = None

    def request_stop(self) -> None:
        """Stop the scan at the first safe point: after the probe in flight,
        or by ending the repair in flight. Safe to call when nothing runs."""
        self._stop = True
        applying = self._applying
        if applying is not None:
            applying.set()
        if state.scan.running and not state.scan.stopping:
            state.scan.stopping = True
            publish_scan()

    def run(self, trigger: str = "manual", paths: list[str] | None = None,
            discs: bool = False) -> dict[str, Any]:
        """One pass over the library, or over ``paths``.

        ``discs`` makes it the one-off disc sweep: every disc image the
        library holds, converted one after another with no per-scan cap, and
        nothing else acted on. It exists because `max_conversions_per_scan`
        drains a backlog at two discs a night, and every disc still waiting
        is a film Emby cannot play (invariant 28).
        """
        s = self._settings()
        self._stop = False
        self._applying = None
        scan_id = db.ex("INSERT INTO scans (started, trigger) VALUES (?,?)",
                        (time.time(), trigger))
        state.scan = ScanProgress(running=True, scan_id=scan_id, trigger=trigger,
                                  phase="enumerating", started=time.time(),
                                  phase_started=time.time())
        publish_scan()
        db.log("scan_started", "info", detail={"trigger": trigger})

        try:
            return self._run_inner(s, scan_id, paths, discs)
        finally:
            state.scan.running = False
            state.scan.stopping = False
            state.scan.phase = ""
            state.scan.current = ""
            state.last_scan_finished = time.time()
            publish_scan()
            clear_task("scan")
            db.ex("UPDATE scans SET finished=?, total=?, checked=?, ok=?, failed=?, "
                  "actions=?, aborted=? WHERE id=?",
                  (time.time(), state.scan.total, state.scan.checked, state.scan.ok,
                   state.scan.failed, state.scan.actions, state.scan.aborted, scan_id))
            db.prune()

    def _run_inner(self, s: Settings, scan_id: int,
                   paths: list[str] | None, discs: bool = False) -> dict[str, Any]:
        if paths is None:
            set_task("scan", kind="scanning", detail="enumerating libraries",
                     progress=-1, started=time.time())
            rows, problems = collect_library(s)
            for p in problems:
                db.log("enumeration_problem", "warn", detail=p)
            if not rows and problems:
                # Nothing enumerated and every service errored: acting now
                # would be acting on stale inventory. The reasons go in the
                # message: live, 2026-12-18, two scans read only "no library
                # could be enumerated" while Sonarr and Radarr had come back
                # from a restart without their tailnet addresses, and the
                # cause was in the container log alone.
                state.scan.aborted = ("no library could be enumerated: "
                                      + "; ".join(problems))
                db.log("scan_aborted", "error", detail=state.scan.aborted)
                return {"aborted": state.scan.aborted}
            sync_inventory(rows)
            candidates = db.q("SELECT * FROM files ORDER BY library, path")
        else:
            placeholders = ",".join("?" for _ in paths)
            candidates = db.q(
                f"SELECT * FROM files WHERE path IN ({placeholders})", paths)
        if discs:
            # After the enumeration, not instead of it, so a disc that arrived
            # since the last scan has a row and is swept with the rest.
            candidates = [r for r in candidates if disc.is_disc_image(r["path"])]

        todo = [r for r in candidates if needs_check(r, s)]
        state.scan.total = len(todo)
        state.scan.phase = "checking"
        state.scan.phase_started = time.time()
        # The abort ratio is measured against everything this pass knows the
        # state of, not just the files it re-probed — see `_remediate`.
        population = len(candidates)
        publish_scan()

        emby = EmbyClient(s.emby) if s.emby.enabled else None
        if emby is not None:
            try:
                emby.build_index()
            except EmbyError as exc:
                db.log("emby_index_failed", "warn", detail=str(exc))
                emby = None

        pending: list[tuple[dict[str, Any], CheckResult, MediaInfo | None, Decision]] = []
        workers = max(1, s.schedule.max_concurrent_probes)

        # Probing is I/O and subprocess bound, so threads are the right tool;
        # remediation is applied on this thread afterwards so the action cap
        # and abort ratio are evaluated against the whole pass.
        #
        # Every probe is submitted up front and the results are read back in
        # library order, which is what `pool.map` did. What `pool.map` did
        # not make explicit is what a stop costs: `cancel_futures` drops
        # everything not yet started, so the shutdown waits only for the one
        # probe per worker already in flight — seconds, not the rest of the
        # library. (Breaking out of `map`'s iterator happens to cancel the
        # queue too, but by way of the generator being garbage-collected,
        # which is not a contract anyone should have to know about.)
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            futures = [pool.submit(self._check_one, r, s, emby) for r in todo]
            for future in futures:
                if self._stop:
                    self._stopped()
                    break
                row, result, info = future.result()
                state.scan.checked += 1
                if result.status == "ok":
                    state.scan.ok += 1
                else:
                    state.scan.failed += 1
                state.scan.current = row["path"]
                publish_scan()

                decision = decide(result, s)
                # The sweep converts and does nothing else. Whatever else a
                # check finds on a disc is the ordinary scan's to act on,
                # under the ordinary scan's caps.
                if discs and decision.action != "convert":
                    continue
                if decision.action not in ("none",):
                    pending.append((row, result, info, decision))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            # The last probe's "7530/7533" would otherwise outlive the pass
            # and sit in /api/status for the whole of the repairing phase.
            clear_task("scan")

        if state.scan.aborted:
            return {"aborted": state.scan.aborted}

        return self._remediate(s, pending, population,
                               max_conversions=len(pending) if discs else None)

    def _stopped(self) -> None:
        """Record a user stop, once, with where the scan had got to."""
        if state.scan.aborted:
            return
        state.scan.aborted = "stopped by user"
        db.log("scan_stopped", "warn", detail={
            "phase": state.scan.phase,
            "checked": state.scan.checked, "of": state.scan.total,
            "repaired": state.scan.position, "pending": state.scan.pending,
            "actions": state.scan.actions,
        })
        publish_scan()

    def _check_one(self, row: Any, s: Settings,
                   emby: EmbyClient | None) -> tuple[dict[str, Any], CheckResult, MediaInfo | None]:
        row = forget_replaced(row)
        path = row["path"]
        set_task("scan", kind="probing", path=path,
                 title=row["title"] or Path(path).name,
                 detail=f"{state.scan.checked + 1}/{state.scan.total}",
                 progress=(state.scan.checked / state.scan.total)
                 if state.scan.total else -1)
        try:
            result, info = check_file(
                path, s, expected_runtime=row["expected_runtime"], emby=emby,
                already_shrunk=bool(row["shrunk"] or row["shrink_skipped"]),
                release=row["release"])
        except ProbeError as exc:
            result, info = CheckResult(path=path, error=str(exc)), None
        except Exception as exc:  # noqa: BLE001
            log.exception("check failed for %s", path)
            result, info = CheckResult(path=path, error=str(exc)), None

        try:
            stat = os.stat(path)
            size, mtime = stat.st_size, stat.st_mtime
        except OSError:
            size, mtime = 0, 0.0
        persist_result(path, result, info, size, mtime)

        record = {k: row[k] for k in row.keys()}
        if record.get("arr_episode_ids"):
            try:
                record["arr_episode_ids"] = json.loads(record["arr_episode_ids"])
            except (TypeError, json.JSONDecodeError):
                record["arr_episode_ids"] = None
        return record, result, info

    def _remediate(self, s: Settings,
                   pending: list[tuple[dict[str, Any], CheckResult,
                                       MediaInfo | None, Decision]],
                   population: int = 0,
                   max_conversions: int | None = None) -> dict[str, Any]:
        # The brake asks "has most of the *library* just broken?", so the
        # denominator is every file whose state this pass knows — the ones it
        # re-probed plus the ones `needs_check` skipped because they were
        # checked before, are unchanged, and were fine. Dividing by the
        # re-probed count instead makes the brake self-locking: `needs_check`
        # re-queues every known-bad file, so the pass after a scan that found
        # real problems consists of almost nothing else, the ratio reads 100%,
        # and the scan aborts for ever without touching a thing.
        # `shrink` is deliberately not in this list. The brake exists to
        # notice a library that has just broken, and "most of this library is
        # large" is not that: an unmounted array produces integrity failures,
        # and a file ffprobe cannot read never reaches the efficiency check at
        # all. Counting shrinks here would also trip the brake permanently on
        # any library that is mostly H.264 — which is most libraries. Shrinks
        # have their own, much smaller cap below instead.
        # `convert` is absent for exactly the same reason: "most of this
        # library is disc images" is a description of somebody's collection,
        # not of a mount that has just gone away, and a disc-heavy library
        # would otherwise abort every scan it ever ran. It gets its own cap
        # below too.
        denominator = max(1, population or state.scan.checked)
        destructive = [p for p in pending
                       if p[3].action in ("redownload", "transcode", "repair")]
        ratio = len(destructive) / denominator

        if ratio > s.policy.abort_if_failure_ratio_over and len(destructive) > 3:
            state.scan.aborted = (
                f"{len(destructive)} of {denominator} files failed "
                f"({ratio:.0%}) — that is a mount or configuration problem, "
                "not a media problem. Nothing was changed."
            )
            db.log("scan_aborted", "error", detail=state.scan.aborted)
            publish_scan()
            return {"aborted": state.scan.aborted, "flagged": len(pending)}

        conversion_cap = (s.policy.max_conversions_per_scan
                          if max_conversions is None else max_conversions)
        applied = 0
        shrinks = 0
        conversions = 0
        researches = 0
        capped_shrinks = False
        capped_conversions = False
        capped_researches = False
        # Repairs first, shrinks last. A broken file is urgent and a remux
        # takes seconds; an unmeasured file is neither urgent nor cheap, and
        # one multi-hour shrink must never consume the pass that a corrupt
        # file is waiting on.
        #
        # Within the shrinks, fattest first. The cap means the order decides
        # which savings land this month and which land next year, so the
        # files furthest above the reference bitrate for their resolution go
        # first — that is where the measurement is most likely to pay, and
        # where it pays most when it does.
        # Conversions sit between the two: a disc image is not urgent, but it
        # is tens of minutes rather than the hours a shrink takes, and it is
        # what *makes* the disc measurable — so it should not queue behind the
        # shrinks it will eventually feed. Biggest first within them, on the
        # same reasoning as fattest-first for shrinks.
        # Re-searches sit at the front with the repairs rather than behind the
        # shrinks, because they cost a single API call and the thing they are
        # queued behind is measured in hours. A stopped scan that got through
        # its repairs and none of its re-searches would drain the backlog at
        # zero files a night.
        #
        # Within them, longest-unasked first — never-asked before asked-once —
        # so the cap walks the backlog instead of circling the same few files.
        # With the shipped cap of 5 a night this ordering is the only thing
        # that decides whether a given file is ever asked about at all.
        #
        # A disc somebody has just failed to watch goes ahead of every other
        # disc. At two a night through a backlog of eighty-odd, biggest first,
        # the four that failed in Chrome on 2026-10-22 had weeks to wait.
        failed_to_play = {r["path"] for r in db.q(
            "SELECT DISTINCT path FROM playback WHERE path IS NOT NULL "
            "AND verdict <> 'repeat' AND ts > ?",
            (time.time() - 30 * 86400,))}

        # An image nothing could open has no probe, so its size is the row's;
        # reading it as 0 put all eleven of them behind every readable disc.
        def order(item: tuple) -> tuple:
            item_row, _, item_info, item_decision = item
            if item_decision.action in ("research", "replace"):
                return (1, item_row.get("last_research") or 0.0)
            if item_decision.action == "convert":
                size = item_info.size if item_info else item_row.get("size") or 0
                return (2, item_row["path"] not in failed_to_play, -size)
            if item_decision.action != "shrink":
                return (0, 0.0)
            return (3, -efficiency_checks.priority(item_info, s.efficiency))

        ordered = sorted(pending, key=order)
        # The second pass, and the long one: the probes took minutes to
        # hours, and this takes as long as the actions do — one job at a
        # time, on this thread, days to weeks on a library with a backlog.
        # It has its own progress figures because reading `checked/total`
        # as the whole scan is exactly how one sat at "100%" for six days.
        state.scan.phase = "repairing"
        state.scan.pending = len(ordered)
        state.scan.position = 0
        state.scan.current = ""
        state.scan.phase_started = time.time()
        publish_scan()
        last_published = time.time()
        for row, result, info, decision in ordered:
            if self._stop:
                break
            state.scan.position += 1
            state.scan.current = row["path"]
            # Flags fly by in milliseconds; an event for every one of a few
            # thousand would swamp the browser for no information, so they
            # publish once a second. An action is about to take minutes, so
            # it publishes at once — the job's own task appears beside it.
            if decision.action != "flag" or time.time() - last_published >= 1.0:
                publish_scan()
                last_published = time.time()
            if decision.action == "shrink":
                if s.shrink.continuous:
                    # The background worker owns shrinking. Running them here
                    # too would mean two encoders competing for the engine the
                    # governor is trying to hold to a share, and a scan that
                    # takes as long as the backlog.
                    continue
                if shrinks >= s.policy.max_shrinks_per_scan:
                    if not capped_shrinks:
                        db.log("shrink_cap_reached", "info", row["path"],
                               {"cap": s.policy.max_shrinks_per_scan})
                        capped_shrinks = True
                    continue
            elif decision.action in ("research", "replace"):
                # The cooldown is checked here, not only inside `apply`,
                # because a file that is merely waiting must not spend one of
                # the pass's slots — otherwise the first five files in the
                # backlog absorb the cap every night for a month and nothing
                # behind them is ever asked about.
                #
                # A replacement shares the re-search cap: it is the same
                # interactive search, fanned out to the same indexers, and the
                # cap is there for them.
                waiting = (self.remediator.research_blocked(row)
                           if decision.action == "research"
                           else self.remediator.replace_blocked(row))
                if waiting is not None:
                    continue
                if researches >= s.policy.max_researches_per_scan:
                    if not capped_researches:
                        db.log("research_cap_reached", "info", row["path"],
                               {"cap": s.policy.max_researches_per_scan})
                        capped_researches = True
                    continue
            elif decision.action == "convert":
                # The same trap as the cooldown above, and it has bitten:
                # `decide` cannot see that a disc was already converted,
                # written off or failed once, and the biggest-first order puts
                # the same written-off discs at the head of every pass. Asked
                # only inside `apply`, two of them took both slots every night
                # and nothing behind them was converted for five days.
                if self.remediator.convert_refused(
                        row, force=decision.force) is not None:
                    continue
                if conversions >= conversion_cap:
                    if not capped_conversions:
                        db.log("convert_cap_reached", "info", row["path"],
                               {"cap": conversion_cap})
                        capped_conversions = True
                    continue
            elif decision.action != "flag" and applied >= s.policy.max_actions_per_scan:
                db.log("action_cap_reached", "warn", row["path"],
                       {"cap": s.policy.max_actions_per_scan})
                break
            # The job's cancel event is made here and handed in, so that a
            # stop can reach the job in flight through `request_stop` — and
            # the re-check closes the gap between "not stopped" above and the
            # event being in place. A stop that lands after this line finds
            # the event; one that landed before it is seen here.
            cancel = threading.Event()
            self._applying = cancel
            if self._stop:
                self._applying = None
                break
            try:
                outcome = self.remediator.apply(row, result, info, decision,
                                                cancel=cancel)
            finally:
                self._applying = None
            if decision.action == "shrink":
                shrinks += 1
            elif decision.action == "convert":
                conversions += 1
            elif decision.action in ("research", "replace"):
                researches += 1
            elif decision.action != "flag":
                applied += 1
            if decision.action != "flag":
                state.scan.actions = applied + shrinks + conversions + researches
                publish_scan()
                last_published = time.time()
            bus.publish("remediated", {"path": row["path"], **outcome})
            if outcome.get("halt"):
                # A full disk fails every job behind this one in seconds, and
                # each would be a failure to explain later. Stop the pass; the
                # next scan picks the backlog up where this one left it.
                state.scan.aborted = (
                    f"stopped repairing after {state.scan.position} of "
                    f"{state.scan.pending}: {outcome['halt']}")
                db.log("repairs_halted", "error", row["path"],
                       {"reason": outcome["halt"],
                        "position": state.scan.position,
                        "pending": state.scan.pending})
                break

        if self._stop:
            self._stopped()
        state.scan.phase = "finishing"
        state.scan.current = ""
        publish_scan()
        recycle.sweep(s.policy.recycle_bin_days, s.policy.recycle_bin_path)
        summary = {"checked": state.scan.checked, "failed": state.scan.failed,
                   "actions": applied, "shrinks": shrinks,
                   "conversions": conversions, "researches": researches}
        if state.scan.aborted:
            return {"aborted": state.scan.aborted, **summary}
        db.log("scan_finished", "info", detail=summary)
        return summary
