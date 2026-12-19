"""The long-lived service: scheduler, watch-folder wiring, single-scan lock.

Everything here runs on background threads. The web layer only ever calls into
this module — it never touches the scanner directly — so "is a scan already
running" has exactly one answer.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from . import config, db, intake, playback, quality, recycle, replace, transcode
from .clients.arr import ArrClient, ArrError
from .clients.emby import EmbyClient, EmbyError
from .config import Settings, WatchFolder
from .probe import probe
from .remediation import Remediator, decide
from .scanner import Scanner, check_file, forget_replaced, persist_result
from .state import bus, clear_task, set_task, state
from .watcher import WatchManager

log = logging.getLogger(__name__)

# How often the scheduler re-checks Sonarr, Radarr and Emby between scans,
# and how long one check may wait. The check is `system/status`, which answers
# in milliseconds when a service is up; the short timeout keeps a service that
# is down from holding the scheduler's 30-second tick for a minute and a half.
SERVICE_CHECK_INTERVAL = 300.0
SERVICE_PING_TIMEOUT = 10.0


def _size_on_disk(path: str) -> int:
    """Bytes under ``path``, a file or a directory; 0 once it has gone.

    Whatever cannot be read counts as nothing, before a removal and after
    it alike, so the difference between the two is what actually went.
    """
    if os.path.isdir(path):
        total = 0
        for folder, _, names in os.walk(path):
            for name in names:
                try:
                    total += os.lstat(os.path.join(folder, name)).st_size
                except OSError:
                    pass
        return total
    try:
        return os.lstat(path).st_size
    except OSError:
        return 0


class Service:
    def __init__(self) -> None:
        self.remediator = Remediator(config.get)
        self.scanner = Scanner(config.get, self.remediator)
        self.intake = intake.IntakeWatcher(config.get)
        self.playback = playback.PlaybackWatcher(config.get, self.remediator)
        self.watcher = WatchManager(config.get, self._on_watch_ready)
        self._scan_lock = threading.Lock()
        self._scan_thread: threading.Thread | None = None
        self._restart_after_stop = False
        self._sched_stop = threading.Event()
        self._sched_thread: threading.Thread | None = None
        self._watch_pool = threading.Semaphore(2)
        self._estimate_lock = threading.Lock()
        self._shrink_thread: threading.Thread | None = None
        self._intake_thread: threading.Thread | None = None
        self._intake_lock = threading.Lock()
        self._services_checked = 0.0

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        db.init()
        config.load()
        # Reconcile first: a scan the restart killed is closed as ended *now*,
        # and the schedule then counts from that rather than from the last
        # scan that ran to completion — which on the live instance was
        # nineteen days and eight interrupted scans earlier, so every
        # restart began a new scan thirty seconds in. `scan_at_startup` is
        # the switch for that, not an accident of the history table.
        self._reconcile_interrupted_work()
        self._restore_last_scan()
        self.watcher.start()
        self._sched_stop.clear()
        self._sched_thread = threading.Thread(target=self._scheduler, daemon=True,
                                              name="unfuckarr-scheduler")
        self._sched_thread.start()
        self._shrink_thread = threading.Thread(target=self._shrink_worker,
                                               daemon=True,
                                               name="unfuckarr-shrink")
        self._shrink_thread.start()
        self._intake_thread = threading.Thread(target=self._intake_worker,
                                               daemon=True,
                                               name="unfuckarr-intake")
        self._intake_thread.start()
        self.refresh_services()
        s = config.get()
        if s.schedule.scan_enabled and s.schedule.scan_at_startup:
            self.start_scan("startup")
        db.log("service_started", "info")

    def stop(self) -> None:
        self._sched_stop.set()
        self.scanner.request_stop()
        self.watcher.stop()
        if self._sched_thread is not None:
            self._sched_thread.join(timeout=5)
        db.log("service_stopped", "info")

    def _reconcile_interrupted_work(self) -> None:
        """Clear up after a transcode that was killed part-way.

        Nothing can be in flight at startup — the process has only just begun —
        so any job still marked running, and any ``*.unfuckarr.*`` left beside
        a known media file, is a leftover by definition. That is a safe rule
        and it needs to exist: `is_temp_output` deliberately makes the scanner
        and the watcher ignore these files, which stops them being acted on and
        equally stops anyone noticing them. Live, four had accumulated to
        **199 GB** inside the library, and Emby had indexed each as a separate
        film and pulled artwork for it.
        """
        stale = db.q("SELECT id, kind, path FROM jobs WHERE state IN "
                     "('running','queued')")
        for job in stale:
            db.ex("UPDATE jobs SET state='failed', finished=?, error=? WHERE id=?",
                  (time.time(), "interrupted by a restart", job["id"]))
        if stale:
            db.log("jobs_reconciled", "warn",
                   detail={"interrupted": len(stale),
                           "paths": [j["path"] for j in stale if j["path"]][:10]})

        # The same rule for scans: a row with no `finished` at startup is a
        # scan the restart killed, and it only ever gets its counters written
        # at the end. Left open, the history reads as eight scans that never
        # happened, and "last scan finished" points at the one before them.
        open_scans = db.q("SELECT id FROM scans WHERE finished IS NULL")
        for scan in open_scans:
            db.ex("UPDATE scans SET finished=?, aborted=? WHERE id=?",
                  (time.time(), "interrupted by a restart", scan["id"]))
        if open_scans:
            db.log("scans_reconciled", "warn",
                   detail={"interrupted": [r["id"] for r in open_scans]})

        # On a background thread: it is a listdir per media directory, and a
        # slow array must not hold up the web server coming back.
        threading.Thread(target=self._sweep_leftovers, daemon=True,
                         name="unfuckarr-leftovers").start()

    @staticmethod
    def _sweep_leftovers() -> dict[str, Any]:
        """Remove our leftovers beside known media, and say which went.

        Only what actually went is reported as removed, with the bytes that
        actually went. This used to list everything it *found* under
        `abandoned_outputs_removed`, and count a directory's size before trying
        to delete it. So a leftover it could not delete was logged as removed
        on every start: live 2026-10-22, a root-owned Hunger Games
        `.unfuckarr.convert/` from 08-24, which the service, running as uid 99,
        cannot touch. One it cannot remove is logged on its own, with the
        reason, because only a person can fix that.
        """
        paths = [r["path"] for r in db.q("SELECT path FROM files")]
        removed: list[str] = []
        failed: list[dict[str, str]] = []
        freed = 0
        for path in transcode.abandoned_outputs(paths):
            # A conversion killed part-way leaves a *directory* — the work dir
            # MakeMKV was ripping into — and it is the same trap as the
            # abandoned transcode output, at the same size: invisible to
            # everything that enumerates media, and full of a partial copy of
            # a Blu-ray.
            before = _size_on_disk(path)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            except OSError as exc:
                log.warning("could not remove leftover %s: %s", path, exc)
                failed.append({"path": path, "error": str(exc)})
                # rmtree can get part-way, so count what did go.
                freed += max(0, before - _size_on_disk(path))
                continue
            removed.append(path)
            freed += before
        if removed:
            db.log("abandoned_outputs_removed", "warn", detail={
                "count": len(removed), "bytes": freed, "paths": removed[:10],
            })
        if failed:
            db.log("abandoned_outputs_not_removed", "warn", detail={
                "count": len(failed), "leftovers": failed[:10],
            })
        return {"removed": removed, "failed": failed, "bytes": freed}

    # -- continuous shrinking ---------------------------------------------

    def _shrink_worker(self) -> None:
        """Work through the shrink backlog for as long as the service runs.

        A library of thousands of candidates is not a per-scan job. At a
        quarter of an hour or more each, a nightly batch of five takes years,
        and a nightly batch large enough to matter is a scan that runs all
        day and blocks everything behind it. So shrinking is a worker that is
        simply always running, and is *paced* rather than *rationed* — see
        governor.py, which holds it to a share of the GPU's encode engine so
        that leaving it on permanently is not the reason a film stutters.

        The scan's job is now only to decide *what* is a candidate; this
        decides when, and in what order.
        """
        from .remediation import Decision, shrink_blocked

        # Nothing at all until the first scan has had a chance to populate the
        # backlog, and so that a restart does not immediately start encoding.
        self._sched_stop.wait(30)

        while not self._sched_stop.is_set():
            wait = 60.0
            try:
                s = config.get()
                reason = self._shrink_idle_reason(s, shrink_blocked)
                if reason is not None:
                    # Nothing to do, and nothing wrong. Checking every five
                    # minutes is often enough for a state that only changes
                    # when someone edits the settings or a scan finishes.
                    self._sched_stop.wait(300)
                    continue

                row = self._next_shrink_candidate(self.remediator.busy_paths())
                if row is None:
                    self._sched_stop.wait(300)
                    continue

                outcome = self._shrink_one(row, Decision(
                    "shrink",
                    "measuring how small this can be at full perceptual quality"))
                # Straight on to the next one: the governor is what paces
                # this, not a delay here — unless the disk is full, when the
                # same file would come straight back and fail the same way;
                # or the file changed under the job, which counts nothing, so
                # a file still being written would otherwise be re-probed and
                # refused in a tight loop until it settles.
                outcome = outcome or {}
                wait = (1800.0 if outcome.get("halt")
                        else 60.0 if outcome.get("superseded") else 0.0)
            except Exception as exc:  # noqa: BLE001 - the worker must not die
                log.exception("shrink worker failed")
                db.log("shrink_worker_error", "error", detail=str(exc))
                wait = 300.0
            if wait:
                self._sched_stop.wait(wait)

    @staticmethod
    def _shrink_idle_reason(s: Settings, shrink_blocked) -> str | None:
        """Why the worker has nothing to do, or None when it should work."""
        if not s.shrink.continuous:
            return "continuous shrinking is off"
        if s.policy.oversize_action != "shrink":
            return f"the policy is {s.policy.oversize_action!r}"
        if state.paused:
            return "paused"
        blocked = shrink_blocked(s)
        if blocked is not None:
            return blocked
        from .remediation import _window_wait
        return _window_wait(s.shrink.only_between_hours)

    @staticmethod
    def _next_shrink_candidate(busy: list[str] | None = None
                               ) -> dict[str, Any] | None:
        """The fattest file still waiting to be measured.

        Fattest first because the order decides which savings land this month
        and which land next year. `shrink_priority` is how far above the
        reference bitrate for its resolution the file sits; NULLs sort last
        under DESC in SQLite, so a row that has never been checked falls to
        the back rather than to the front.

        ``busy`` is the files another job already has — a watch-folder
        arrival, usually. `apply` would turn the worker away from one, but
        the row would still be the fattest next time it looked, and the time
        after: the worker would spin on the refusal for as long as the other
        job ran.
        """
        busy = busy or []
        not_busy = (f" AND path NOT IN ({','.join('?' * len(busy))})"
                    if busy else "")
        # `hygiene` as well as `unmeasured`, because `decide` deliberately
        # prefers a shrink over a hygiene flag — the re-encode rewrites every
        # byte and carries the tag fixes with it. Selecting on status alone
        # missed that: status precedence puts a file with untidy metadata
        # under `hygiene`, so on the live library 1,489 perfectly good
        # candidates were invisible to the worker while `decide` would have
        # shrunk every one of them.
        #
        # `corrupt` and `incompatible` stay out, and that also matches
        # `decide`: something is wrong with those files, and repairing them
        # comes first. They become candidates once repaired.
        row = db.q1(
            "SELECT * FROM files "
            " WHERE status IN ('unmeasured', 'hygiene') "
            "   AND shrunk IS NULL AND shrink_skipped IS NULL "
            "   AND COALESCE(shrink_attempts, 0) = 0 "
            "   AND EXISTS (SELECT 1 FROM findings d WHERE d.path = files.path "
            "               AND d.code = 'not_measured' AND d.resolved IS NULL) "
            + not_busy +
            " ORDER BY shrink_priority DESC, size DESC LIMIT 1", tuple(busy))
        return {k: row[k] for k in row.keys()} if row else None

    def _shrink_one(self, record: dict[str, Any], decision) -> dict[str, Any] | None:
        record = forget_replaced(record)
        path = record["path"]
        if not Path(path).exists():
            db.ex("UPDATE files SET status='missing' WHERE path=?", (path,))
            return None
        s = config.get()
        result, info = check_file(
            path, s, expected_runtime=record.get("expected_runtime"),
            already_shrunk=bool(record.get("shrunk") or record.get("shrink_skipped")),
            release=record.get("release"))
        try:
            stat = Path(path).stat()
            persist_result(path, result, info, stat.st_size, stat.st_mtime)
        except OSError:
            pass
        # The file may have changed since the scan flagged it — repaired,
        # replaced by the *arr, or no longer a candidate at all.
        if not result.unmeasured:
            return None
        outcome = self.remediator.apply(record, result, info, decision)
        bus.publish("remediated", {"path": path, **outcome})
        return outcome

    # -- the download queue -----------------------------------------------

    def _intake_worker(self) -> None:
        """Watch the *arr queue for imports that will never happen.

        Its own thread rather than a tick inside `_scheduler` because a pass
        opens media files — ffprobe on the largest video in each blocked
        download — and a slow array must not delay the recycle sweep or the
        next scheduled scan behind it.

        Nothing at all for the first minute: at startup the *arrs may still be
        coming up themselves, and a queue read that fails is a warning in the
        log for no reason.
        """
        self._sched_stop.wait(60)
        while not self._sched_stop.is_set():
            s = config.get()
            wait = max(60, s.intake.poll_minutes * 60)
            if s.intake.enabled and not state.paused:
                try:
                    self.run_intake_pass()
                except Exception as exc:  # noqa: BLE001 - the worker must not die
                    log.exception("intake pass failed")
                    db.log("intake_worker_error", "error", detail=str(exc))
                    wait = max(wait, 300)
            # Replacements unfuckarr grabbed itself ride on the same tick
            # whether or not the intake watch is on: they are ours, they are
            # in the queue, and the step after a finished download — check it,
            # import it or throw it back — must not wait for the nightly scan.
            if not state.paused:
                try:
                    replace.advance(s, lambda source: self.remediator._arr_for(
                        {"source": source}))
                except Exception as exc:  # noqa: BLE001 - the worker must not die
                    log.exception("replacement pass failed")
                    db.log("replacement_worker_error", "error", detail=str(exc))
            self._sched_stop.wait(wait)

    def run_intake_pass(self, force: bool = False) -> dict[str, Any]:
        """One queue sweep. Single-flight, like a scan."""
        if not self._intake_lock.acquire(blocking=False):
            return {"ok": False, "message": "a queue pass is already running"}
        try:
            result = self.intake.run_pass(force=force)
            self.intake.sweep()
            return {"ok": True, **result.as_dict()}
        finally:
            self._intake_lock.release()

    def _restore_last_scan(self) -> None:
        """Carry the last scan time across a restart.

        Without this a container restart reports "No scan yet" on a library
        that has been scanned for months, and — worse — `_recompute_next_scan`
        falls back to `time.time()`, so every restart pushes the next
        scheduled scan out by a full interval. A daily restart would mean the
        schedule never fires at all.
        """
        row = db.q1("SELECT MAX(finished) f FROM scans WHERE finished IS NOT NULL")
        if row and row["f"]:
            state.last_scan_finished = row["f"]

    def reload(self) -> None:
        """Called after settings are saved."""
        self.watcher.start()
        self.refresh_services()
        self._recompute_next_scan()
        bus.publish("settings", None)

    # -- scans ------------------------------------------------------------

    @property
    def scanning(self) -> bool:
        return state.scan.running

    def start_scan(self, trigger: str = "manual",
                   paths: list[str] | None = None, discs: bool = False) -> bool:
        """Returns False when a scan is already running. ``discs`` is the
        one-off disc sweep (`Scanner.run`), which holds the same lock: it is
        a scan, and two passes converting at once would race for the disk."""
        if not self._scan_lock.acquire(blocking=False):
            return False
        self._launch(trigger, paths, discs)
        return True

    def _launch(self, trigger: str, paths: list[str] | None,
                discs: bool = False) -> None:
        """Run a scan on its own thread. The caller holds `_scan_lock`; the
        scan thread releases it when it is done, whatever way it ends."""
        def run() -> None:
            try:
                # The service verdicts the UI shows were otherwise taken at
                # startup and on a settings save only. Live, 2026-12-18, the
                # header said Sonarr and Radarr were fine for a day and a half
                # while every scan aborted because neither could be reached.
                self._refresh_services_quietly()
                self.scanner.run(trigger=trigger, paths=paths, discs=discs)
            except Exception:  # noqa: BLE001
                log.exception("scan crashed")
                db.log("scan_crashed", "error")
            finally:
                self._recompute_next_scan()
                self._scan_lock.release()

        self._scan_thread = threading.Thread(target=run, daemon=True,
                                             name="unfuckarr-scan")
        self._scan_thread.start()

    def stop_scan(self) -> bool:
        """Ask the running scan to stop. Returns False when none is running.

        Stopping is not instant and does not pretend to be: the probe in
        flight finishes (seconds), or the repair in flight is killed and its
        output removed, and the scan then records where it got to and lets
        go. `state.scan.stopping` is true for the duration.
        """
        self._restart_after_stop = False
        if not self.scanning:
            return False
        self.scanner.request_stop()
        return True

    def restart_scan(self, trigger: str = "manual") -> bool:
        """Stop the running scan and start a fresh one the moment it lets go.

        Returns False when nothing was running — then it is just a start.
        The wait happens on a thread of its own because the stop takes as
        long as ending the job in flight takes, and an HTTP request should
        not sit on that.
        """
        if self.start_scan(trigger):
            return False
        self._restart_after_stop = True
        self.scanner.request_stop()

        def wait_then_start() -> None:
            self._scan_lock.acquire()
            # A plain stop arriving while we waited withdraws the restart.
            if not self._restart_after_stop:
                self._scan_lock.release()
                return
            self._restart_after_stop = False
            self._launch(trigger, None)

        threading.Thread(target=wait_then_start, daemon=True,
                         name="unfuckarr-scan-restart").start()
        return True

    def _scheduler(self) -> None:
        self._recompute_next_scan()
        while not self._sched_stop.wait(30.0):
            s = config.get()

            # Retention and the size limit first, and outside the scan gate
            # below. They are about the recycle bin, not about scanning: this
            # used to sit after an early `continue`, so turning scheduled
            # scans off — a perfectly ordinary thing to do — silently stopped
            # the bin ever being swept, and it grew without limit. The comment
            # here has always said it "needs no scan to have happened"; the
            # code disagreed. Still skipped while paused, because paused means
            # the user has asked for nothing to happen.
            if not state.paused:
                try:
                    self.housekeeping(s)
                except Exception:  # noqa: BLE001
                    log.exception("recycle housekeeping failed")

            # Keep the service verdicts current between scans too, so an
            # outage shows in the header when it happens rather than when the
            # next scan trips over it.
            if time.time() - self._services_checked >= SERVICE_CHECK_INTERVAL:
                self._refresh_services_quietly()

            if state.paused or not s.schedule.scan_enabled:
                state.next_scan_at = None
                continue
            due = state.next_scan_at
            if due is not None and time.time() >= due and not self.scanning:
                self.start_scan("scheduled")

    @staticmethod
    def housekeeping(s: Settings) -> None:
        """Retention and the size ceiling. Its own method so it is testable —
        driving `_scheduler` means waiting on a 30-second timer."""
        # `recycle_bin_path` was missing from this call, and without it the
        # orphan half of the sweep looked in the *default* bin
        # (/config/recycle) rather than the configured one — so on any install
        # that moved its bin, which is every install following the README, a
        # bin file whose row is gone was never purged by anything. Only
        # "Empty now" in the UI ever passed the path.
        recycle.sweep(s.policy.recycle_bin_days, s.policy.recycle_bin_path)
        recycle.enforce_limit(
            max(0, s.policy.recycle_bin_max_gb) * 1024 ** 3,
            s.policy.recycle_bin_path)

    def _recompute_next_scan(self) -> None:
        s = config.get()
        if not s.schedule.scan_enabled:
            state.next_scan_at = None
        else:
            base = state.last_scan_finished or time.time()
            state.next_scan_at = base + s.schedule.scan_interval_hours * 3600
        bus.publish("state", state.snapshot())

    # -- watch folders ----------------------------------------------------

    def _on_watch_ready(self, path: str, folder: WatchFolder) -> None:
        """A settled file in a watch folder. Check it and act immediately.

        Handed to a thread so the settle loop keeps running while a transcode
        of the previous arrival is still going.
        """
        threading.Thread(target=self._check_arrival, args=(path,), daemon=True,
                         name="unfuckarr-arrival").start()

    def _check_arrival(self, path: str) -> None:
        with self._watch_pool:
            s = config.get()
            row = db.q1("SELECT * FROM files WHERE path = ?", (path,))
            if row is None:
                # Not in the inventory yet — the *arr may not have imported it.
                # Record it so the result has somewhere to live.
                db.ex("INSERT OR IGNORE INTO files (path, library, source, title) "
                      "VALUES (?,?,?,?)",
                      (path, "Watch", "watch", Path(path).stem))
                row = db.q1("SELECT * FROM files WHERE path = ?", (path,))
            # An *arr import lands under the old name, so this is often the
            # first look at a new file through the old file's row.
            record = forget_replaced(row)

            set_task(f"watch:{path}", kind="probing", path=path,
                     title=record.get("title") or Path(path).name,
                     detail="new arrival", progress=-1, started=time.time())
            emby = EmbyClient(s.emby) if s.emby.enabled else None
            try:
                result, info = check_file(
                    path, s, expected_runtime=record.get("expected_runtime"),
                    emby=emby,
                    # A watch folder covering the library sees the *output* of
                    # a shrink as an arrival, roughly a minute later. Without
                    # this the arrival check re-raises `not_measured` and
                    # overwrites the post-shrink state, so a finished file
                    # sits in the backlog for ever — observed on the live
                    # library within two minutes of the first real shrink.
                    already_shrunk=bool(record.get("shrunk")
                                        or record.get("shrink_skipped")),
                    release=record.get("release"))
            except Exception as exc:  # noqa: BLE001
                log.exception("arrival check failed for %s", path)
                db.log("arrival_check_failed", "error", path, str(exc))
                clear_task(f"watch:{path}")
                return
            finally:
                clear_task(f"watch:{path}")

            try:
                stat = Path(path).stat()
                persist_result(path, result, info, stat.st_size, stat.st_mtime)
            except OSError:
                persist_result(path, result, info, 0, 0.0)

            decision = decide(result, s)
            db.log("arrival_checked", "info", path,
                   {"status": result.status, "action": decision.action,
                    "reason": decision.reason})
            bus.publish("arrival", {"path": path, "status": result.status,
                                    "action": decision.action})
            if decision.action != "none":
                outcome = self.remediator.apply(record, result, info, decision)
                bus.publish("remediated", {"path": path, **outcome})

    # -- single-file operations from the UI -------------------------------

    def recheck(self, path: str, act: bool = True) -> dict[str, Any]:
        s = config.get()
        row = db.q1("SELECT * FROM files WHERE path = ?", (path,))
        record = (forget_replaced(row) if row
                  else {"path": path, "source": "folder", "title": Path(path).name})
        emby = EmbyClient(s.emby) if s.emby.enabled else None
        result, info = check_file(
            path, s, expected_runtime=record.get("expected_runtime"), emby=emby,
            already_shrunk=bool(record.get("shrunk") or record.get("shrink_skipped")),
            release=record.get("release"))
        try:
            stat = Path(path).stat()
            persist_result(path, result, info, stat.st_size, stat.st_mtime)
        except OSError:
            pass
        decision = decide(result, s)
        out: dict[str, Any] = {"result": result.as_dict(),
                               "decision": decision.as_dict()}
        if act and decision.action != "none":
            out["outcome"] = self.remediator.apply(record, result, info, decision)
        return out

    def force_action(self, path: str, action: str) -> dict[str, Any]:
        """Run a specific action against a file regardless of policy."""
        from .remediation import Decision

        s = config.get()
        row = db.q1("SELECT * FROM files WHERE path = ?", (path,))
        if row is None:
            raise FileNotFoundError(path)
        record = forget_replaced(row)
        result, info = check_file(
            path, s, expected_runtime=record.get("expected_runtime"),
            # An explicit request should see the file as it is, not as the
            # shrink bookkeeping has already labelled it.
            already_shrunk=action != "shrink" and bool(record.get("shrunk")),
            release=record.get("release"))
        return self.remediator.apply(
            record, result, info,
            Decision(action, f"{action} requested from the web UI", force=True),
        )

    def estimate_shrink(self, path: str) -> bool:
        """Measure what a shrink would save, and change nothing.

        This is the honest answer to "what would automatic shrinking do to my
        library" — it runs the same search the real action runs, on one file,
        and reports the CRF, the score and the projected saving without
        encoding anything. It costs the same minutes the search always costs,
        so it runs on a background thread and reports through the event
        stream rather than holding an HTTP request open for them.
        """
        if not self._estimate_lock.acquire(blocking=False):
            return False

        def run() -> None:
            s = config.get()
            key = f"estimate:{path}"
            try:
                set_task(key, kind="analysing", path=path,
                         title=Path(path).name, progress=-1,
                         started=time.time(), detail="measuring a shrink")
                info = probe(path, s.ffprobe_path)
                metric = quality.resolve_metric(s.shrink, s.ffmpeg_path)
                if metric is None:
                    payload = {"path": path, "ok": False,
                               "reason": "no quality metric available — "
                                         "neither libvmaf nor ssim was found"}
                else:
                    plan = quality.search(info, s.shrink, s.transcode,
                                          ffmpeg=s.ffmpeg_path, metric=metric)
                    payload = {"path": path, **plan.as_dict()}
                db.log("shrink_estimate", "info", path, payload)
            except Exception as exc:  # noqa: BLE001 - a worker must not die
                log.exception("shrink estimate failed for %s", path)
                payload = {"path": path, "ok": False, "reason": str(exc)}
                db.log("shrink_estimate", "warn", path, payload)
            finally:
                clear_task(key)
                self._estimate_lock.release()
            bus.publish("shrink_estimate", payload)

        threading.Thread(target=run, daemon=True,
                         name="unfuckarr-estimate").start()
        return True

    # -- service health ---------------------------------------------------

    def _refresh_services_quietly(self) -> None:
        """`refresh_services` for the background callers: a failure in it
        must not stop a scan or the scheduler."""
        try:
            self.refresh_services()
        except Exception:  # noqa: BLE001
            log.exception("service check failed")

    def refresh_services(self) -> dict[str, Any]:
        self._services_checked = time.time()
        s = config.get()
        out: dict[str, Any] = {}
        for name, cfg, flavour in (("sonarr", s.sonarr, "sonarr"),
                                   ("radarr", s.radarr, "radarr")):
            if not cfg.enabled or not cfg.url:
                out[name] = {"configured": False}
                continue
            try:
                out[name] = {"configured": True, **ArrClient(cfg, flavour, timeout=SERVICE_PING_TIMEOUT).ping()}
            except ArrError as exc:
                out[name] = {"configured": True, "ok": False, "error": str(exc)}
        if s.emby.enabled and s.emby.url:
            try:
                out["emby"] = {"configured": True, **EmbyClient(s.emby, timeout=SERVICE_PING_TIMEOUT).ping()}
            except EmbyError as exc:
                out["emby"] = {"configured": True, "ok": False, "error": str(exc)}
        else:
            out["emby"] = {"configured": False}
        state.services = out
        bus.publish("services", out)
        return out


service = Service()
