"""Deciding and carrying out what happens to a bad file.

The decision is separate from the action so the policy can be tested without a
filesystem, and so the UI can show what *would* happen when a check is set to
flag-only.

Order of preference throughout: fix the file in place if we can, and only fall
back to deleting it and asking the *arr for another copy when we cannot. A
redownload costs the user bandwidth and may return something worse.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from . import db, disc, governor, makemkv, quality, recycle, replace, transcode
from .checks import CheckResult
from .checks import colour as colour_checks
from .checks.compat import resolve as resolve_profile
from .checks.integrity import looks_repairable
from .clients.arr import ArrClient, ArrError
from .clients.emby import EmbyClient, EmbyError
from .config import Settings
from .probe import MediaInfo, ProbeError, probe
from .state import bus, clear_task, set_task

log = logging.getLogger(__name__)

Action = str  # none | flag | transcode | repair | shrink | convert | redownload | research | replace

# A transcode that does not clear the finding would otherwise be repeated on
# every scan for ever. Two goes, then the file is flagged and left alone.
MAX_FIX_ATTEMPTS = 2

# A shrink gets one attempt, not two. Nothing is wrong with the file, so a
# failure costs nothing to leave alone — and the failure modes here (the search
# cannot reach the target, the saving is not there) are properties of the
# content and will be just as true next time, for another few hours of CPU.
MAX_SHRINK_ATTEMPTS = 1

# A conversion gets one attempt for the same reason a shrink does: the failures
# that are about the *disc* — MakeMKV offers no title matching the runtime, the
# image will not open — are properties of the image and will still be true
# tomorrow. The failures that are about the *installation* never reach the
# counter, so an expired key does not burn a disc's only attempt.
MAX_CONVERT_ATTEMPTS = 1

# Long enough for MakeMKV to analyse every playlist on a dual-layer UHD disc,
# short enough that a hung one is noticed the same evening.
INFO_TIMEOUT_SECONDS = 1800


@dataclass
class Decision:
    action: Action
    reason: str
    findings: list[str] = field(default_factory=list)
    # Set only by an explicit request from the UI. It reopens a file the
    # shrink search has already written off — the settings may have changed
    # since — but it never overrides the "already shrunk once" refusal, which
    # is about generation loss and does not become untrue.
    force: bool = False
    # Re-encode everything rather than plan the smallest change: Emby refused
    # the file and nothing smaller explains why (`transcode._reencode`).
    reencode: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"action": self.action, "reason": self.reason,
                "findings": self.findings}


def decide(result: CheckResult, settings: Settings) -> Decision:
    """Map a check result onto an action, honouring the configured policy."""
    policy = settings.policy
    errors = result.errors
    codes = [f.code for f in errors]

    if result.error and not errors:
        return Decision("none", f"check did not complete: {result.error}")

    integrity = [f for f in errors if f.category == "integrity"]
    compat = [f for f in errors if f.category in ("compat", "emby")]
    # Efficiency findings are warnings, but they are not hygiene: a large file
    # is not untidy metadata, and `hygiene_action` must never be what decides
    # to re-encode one.
    warnings = [f for f in result.findings
                if f.severity == "warning" and f.category != "efficiency"]
    # `not_measured` is info severity, not a warning: there is nothing wrong
    # with the file. It is the *absence of an answer* that drives the action.
    unmeasured = result.unmeasured

    if integrity:
        action = policy.corrupt_action
        # A disc image with integrity findings converts rather than being
        # remuxed and then thrown away, whenever a conversion is available.
        # Both of the alternatives are worse than they look: `repair` remuxes
        # through the byte-range path that was measured coming out short, and
        # when that fails `corrupt_action` deletes a 40 GB disc and asks for
        # another copy. The conversion changes nothing until MakeMKV has
        # produced a title of the right length, and refuses outright on an
        # image it cannot open — so it is both the gentler answer and the one
        # that actually finds out.
        if _is_disc(result) and convert_blocked(settings) is None:
            return Decision("convert",
                            "disc image with integrity findings: converting is "
                            "both the repair and the proof — a remux of a disc "
                            "is not available and a redownload throws it away",
                            codes)
        if action == "redownload" and policy.try_repair_before_redownload \
                and looks_repairable(result):
            return Decision(
                "repair",
                "container damage only — trying a remux before re-downloading",
                codes,
            )
        if action == "transcode":
            return Decision("repair", "corrupt; remuxing", codes)
        return Decision(action, "file is corrupt", codes)

    # Before compat, hygiene and efficiency, because converting the image
    # answers all three at once and none of them can answer it. An ISO is not
    # direct-playable, its tracks carry no tags worth the name, and it cannot
    # be shrunk from where it sits — one conversion clears the lot and leaves
    # an ordinary Matroska file behind that every other path already handles.
    # It is also strictly better than what compat would otherwise do to a
    # disc, which is the byte-range encode that came out short on the live
    # library.
    if _is_disc(result):
        blocked = convert_blocked(settings)
        if blocked is None:
            return Decision("convert",
                            "disc image: converting to Matroska, keeping every "
                            "track, the chapters and the bonus features",
                            codes or [f.code for f in result.findings])
        if policy.disc_action == "convert":
            log.debug("not converting %s: %s", result.path, blocked)

    if any(f.code == colour_checks.BAKED for f in compat):
        # The same place and the same reason as profile 5 below: the picture
        # is the fault, and every road through `_transcode` re-encodes the
        # picture. Here the damage is already done, so a re-encode would only
        # spend a generation on it; what fixes the file is a different
        # release. Invariant 32.
        codes = [f.code for f in compat]
        if policy.baked_colour_action == "replace":
            return Decision("replace",
                            "the colour was baked in by a re-encode of Dolby "
                            "Vision profile 5: finding a release with an HDR10 "
                            "or SDR base layer, and keeping this one until it "
                            "has arrived and been checked",
                            codes)
        if policy.unfixable_action == "research":
            return Decision("research",
                            "the colour was baked in by a re-encode of Dolby "
                            "Vision profile 5 — no rewrite can undo it, so ask "
                            "for a release with an HDR10 or SDR base layer",
                            codes)
        return Decision(policy.unfixable_action,
                        "the colour was baked in by a re-encode of Dolby Vision "
                        "profile 5 — no rewrite can undo it",
                        codes)

    if any(f.code == colour_checks.CODE for f in compat):
        # Before the rest of compat, and never the transcoder, whatever else
        # the file has wrong with it. Every road through `_transcode` that
        # could clear Emby's "no" re-encodes the picture, and re-encoding a
        # profile 5 stream writes the purple and green into a normal file —
        # The Pitt S02E08 and Rings of Power S03E02, through the shrink. A
        # DTS default track beside it is beside the point while the picture
        # is the wrong colour. Invariant 31.
        codes = [f.code for f in compat]
        if policy.unfixable_action == "research":
            return Decision("research",
                            "Dolby Vision with no HDR10 or SDR base layer — "
                            "no rewrite can fix the colour, so ask for a "
                            "release that has one",
                            codes)
        return Decision(policy.unfixable_action,
                        "Dolby Vision with no HDR10 or SDR base layer — no "
                        "rewrite can fix the colour, and a re-encode would "
                        "make it permanent",
                        codes)

    if compat:
        action = policy.incompatible_action
        if action == "transcode" and not transcode.plan_has_work(result.findings):
            # Emby refused the file and would not say why, asking it again
            # part by part (`EmbyClient.diagnose`) found no part to blame, and
            # the local codec table — which `scanner.check_file` runs
            # precisely for this case — found nothing wrong either. There is
            # no named defect to build a plan around, and a plan built anyway
            # would be a stream copy that cannot clear the verdict (invariant
            # 22). What is left that can is a re-encode into the profile: the
            # one file Emby is sure to take is one our ffmpeg wrote for it.
            if "no_direct_play" in codes:
                return Decision("transcode",
                                "Emby will not direct play this, would not say "
                                "why, and no single change explains it — "
                                "re-encoding it to the target profile",
                                codes, reencode=True)
            if policy.unfixable_action == "research":
                return Decision("research",
                                "Emby will not direct play this and did not "
                                "say why, and nothing in the file looks wrong "
                                "— no rewrite can help, so ask for a better "
                                "release instead",
                                codes)
            return Decision(policy.unfixable_action,
                            "Emby will not direct play this and did not say "
                            "why, and nothing in the file looks wrong — there "
                            "is no change to make",
                            codes)
        return Decision(action, "Emby cannot direct play this", codes)

    # Before hygiene: a shrink re-encodes the whole file and carries the
    # hygiene fixes with it, so letting a flag-only hygiene finding answer
    # first would mask it. When shrinking is not what happens, this falls
    # through and hygiene decides as it always did.
    if unmeasured and policy.oversize_action == "shrink":
        blocked = shrink_blocked(settings)
        if blocked is None:
            return Decision("shrink",
                            "measuring how small this can be at full "
                            "perceptual quality",
                            [f.code for f in unmeasured])
        log.debug("not shrinking %s: %s", result.path, blocked)

    if warnings and policy.hygiene_action != "none":
        action = policy.hygiene_action
        if action == "transcode" and _is_disc(result):
            # Hygiene findings on a disc image are real — a Blu-ray playlist
            # genuinely has no language tags and no default audio track — but
            # the cheap fix is not available. Tidying metadata on an ordinary
            # file is a remux measured in seconds; on a 90 GB disc image it is
            # a full conversion of the whole disc, and doing that to fix a
            # language tag is a bad trade nobody asked for. Flag it, and let
            # the conversion be what rewrites a disc — it is the one action
            # here that has a reason to touch every byte of one.
            return Decision("flag",
                            "stream metadata needs tidying, but this is a disc "
                            "image and rewriting one to fix tags is not worth "
                            "the work — converting it to Matroska would fix "
                            "both",
                            [f.code for f in warnings])
        if not transcode.plan_has_work(result.findings):
            # Nothing here has a fix behind it. Sending the file to the
            # transcoder anyway builds a plan with no metadata work in it,
            # which collapses to a stream-copy remux: every byte rewritten,
            # the original recycled, and the same warning waiting on the far
            # side. `_confirm_fixed` then counts it as a failed attempt
            # (invariant 9) and it happens a second time before the file is
            # given up on for good. Say so once instead.
            #
            # Asked regardless of `hygiene_action`, which the transcode-only
            # guard here used to make it: whether a rewrite would help is a
            # fact about the findings, not about the action configured for
            # them, and on the default (`flag`) the old shape meant the file
            # was reported as untidy for ever with no way to say "this one
            # needs a better source". `unfixable_action` is that way.
            codes = [f.code for f in warnings]
            if ("very_low_bitrate" in codes
                    and policy.low_bitrate_action == "replace"):
                # The one unfixable finding a better release can be told
                # apart for before it is downloaded — its size over the
                # runtime says how much picture it has. Invariant 30.
                return Decision("replace",
                                "heavily re-encoded: finding a release with "
                                "real detail in it, and keeping this one until "
                                "a better copy has arrived and been checked",
                                codes)
            if policy.unfixable_action == "research":
                # The same reasoning that rules a rewrite out is what makes a
                # re-search the only move left: these findings describe the
                # encode, and the only way to change an encode is to fetch a
                # different one.
                return Decision("research",
                                "nothing a rewrite can change — these describe "
                                "how the file was made, so ask for a better "
                                "release instead",
                                [f.code for f in warnings])
            return Decision(policy.unfixable_action,
                            "nothing a rewrite can change — these describe "
                            "how the file was made, not how it was muxed",
                            [f.code for f in warnings])
        return Decision(action, "stream metadata needs tidying",
                        [f.code for f in warnings])

    if unmeasured and policy.oversize_action != "none":
        return Decision("flag", "not measured for a saving",
                        [f.code for f in unmeasured])

    return Decision("none", "file is fine")


def _size_of(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _max_bin_bytes(settings: Settings) -> int:
    """The recycle bin's size ceiling in bytes, or 0 for no limit."""
    return max(0, settings.policy.recycle_bin_max_gb) * 1024 ** 3


def _is_disc(result: CheckResult) -> bool:
    """Whether the checked file was a disc image.

    Read off the stored probe summary rather than plumbing MediaInfo into
    `decide`, which is deliberately a pure function of the result and the
    policy so it can be tested without a filesystem.

    The extension is accepted as well, and that is not belt-and-braces: the
    five images in the live library that libudfread refuses have no probe at
    all — they are the `disc_not_inspectable` ones — and those are precisely
    the discs a real MakeMKV has the best chance of reading. "We could not open
    it" is a reason to try the other tool, not a reason to write it off
    (invariant 17).
    """
    probe = result.probe or {}
    if probe.get("disc"):
        return True
    return disc.is_disc_image(result.path)


def convert_blocked(settings: Settings) -> str | None:
    """Why a disc image cannot be converted, or None when it can.

    Settings only — whether the configured command actually runs is a question
    for `_convert`, because answering it costs a subprocess and `decide` must
    stay a pure function. Same split as `shrink_blocked` and
    `quality.resolve_metric`.
    """
    if settings.policy.disc_action != "convert":
        return "disc images are set to flag only"
    if not settings.makemkv.enabled:
        return "MakeMKV is switched off"
    if not settings.makemkv.command.strip():
        return "no MakeMKV command is configured"
    return None


def shrink_blocked(settings: Settings) -> str | None:
    """Why a shrink cannot go ahead, or None when it can.

    Separate from ``decide`` so the settings page and the file drawer can say
    *why* nothing is being shrunk, which is otherwise invisible: the finding is
    raised, the policy says shrink, and nothing happens.
    """
    if not settings.shrink.enabled:
        return "shrinking is switched off"
    if not settings.transcode.enabled:
        return "transcoding is switched off, and a shrink is a transcode"
    if not settings.transcode.replace_original:
        # `replace_original` off means "leave the new file beside the old
        # one", which for a repair is a reasonable way to keep a human in the
        # loop. For a shrink it is self-defeating: the point is to use less
        # space, and two copies uses more. Refuse rather than quietly ignore
        # the setting and swap the file out anyway.
        return ("replace_original is off, and a shrink that leaves both files "
                "in place uses more space than it saves")
    codec = settings.shrink.codec
    profile = resolve_profile(settings.emby_compat)
    if settings.emby_compat.enabled and codec not in profile.video:
        # Shrinking into a codec the library's own target profile rejects
        # trades a size win for a file Emby has to transcode on every play,
        # which the compat check would then, correctly, flag as a fault.
        return (f"{codec} is not in the target Emby profile "
                f"({', '.join(sorted(profile.video))}) — shrinking into it "
                "would make the file incompatible")
    return None


def _window_wait(window: str) -> str | None:
    """None when now is inside the configured shrink window."""
    if not window:
        return None
    try:
        start_s, _, end_s = window.partition("-")
        start, end = int(start_s), int(end_s)
    except ValueError:
        return None
    hour = time.localtime().tm_hour
    inside = start <= hour < end if start < end else (hour >= start or hour < end)
    if inside:
        return None
    return f"outside the {window} shrink window (it is {hour:02d}:00)"


class Remediator:
    """Carries out decisions. One instance, shared by the scanner and watcher."""

    def __init__(self, settings_getter):
        self._settings = settings_getter
        self._transcode_sema: threading.Semaphore | None = None
        self._sema_size = 0
        self._cancel: dict[str, threading.Event] = {}
        # Paths with a job under way, from `apply` to its return. Not
        # `_cancel`: that is registered only once a job reaches the slot and
        # dropped the moment the encode ends — before verification and the
        # swap, which is exactly the window a second job got through live.
        self._busy: set[str] = set()
        self._lock = threading.Lock()

    def busy_paths(self) -> list[str]:
        """Files a job is working on now — never a candidate for another."""
        with self._lock:
            return list(self._busy)

    def _semaphore(self, size: int) -> threading.Semaphore:
        with self._lock:
            if self._transcode_sema is None or self._sema_size != size:
                self._transcode_sema = threading.Semaphore(size)
                self._sema_size = size
            return self._transcode_sema

    def cancel(self, path: str) -> bool:
        ev = self._cancel.get(path)
        if ev is None:
            return False
        ev.set()
        return True

    @contextmanager
    def _slot(self, sema: threading.Semaphore,
              cancel: threading.Event) -> Iterator[bool]:
        """Hold a transcode slot for the body, or hand it ``False`` — without
        ever taking one — if the job is cancelled while waiting its turn.

        The slots are shared with the continuous shrink worker, and with
        ``max_concurrent`` at 1 a scan's transcode routinely queues behind an
        encode that has an hour to run. A plain ``with sema:`` would sit
        through all of it before the job could even look at its cancel
        event; a stop that takes an hour to take effect reads as a stop that
        does not work.
        """
        while not sema.acquire(timeout=0.5):
            if cancel.is_set():
                yield False
                return
        if cancel.is_set():
            sema.release()
            yield False
            return
        try:
            yield True
        finally:
            sema.release()

    def _cancelled(self, job_id: int, path: str, action: str) -> dict[str, Any]:
        """A cancel says nothing about the file: no attempt is counted."""
        self._cancel.pop(path, None)
        self._set_job(job_id, "cancelled", 0, "cancelled")
        return {"action": action, "ok": False, "message": "cancelled"}

    @staticmethod
    def _changed(path: str, size: int, mtime: float) -> str | None:
        """Why the file at ``path`` is no longer the one measured as ``size``
        bytes at ``mtime``, or None while it still is. A figure of 0 means
        "not known" and is not compared.

        Size and mtime both, because an in-place rewrite need not change the
        size. `probe` stats the file before ffprobe reads it, so a file that
        changed during the probe reads as changed rather than as measured.
        """
        try:
            st = os.stat(path)
        except OSError as exc:
            return f"it is no longer there: {exc.strerror or exc}"
        if size and st.st_size != size:
            return (f"it is {st.st_size:,} bytes now, against the "
                    f"{size:,} that were measured")
        if mtime and st.st_mtime != mtime:
            return "it has been rewritten since it was measured"
        return None

    def _stand_down(self, job_id: int, action: str, path: str,
                    reason: str | None, measured_size: int,
                    dst: str | None = None) -> dict[str, Any] | None:
        """End a job whose file is no longer the one it measured, or return
        None when ``reason`` is None and the job may go on.

        Every caller of `apply` reads the row and probes the file before it
        gets there, and a job then waits — for the slot, behind a search,
        through an encode or a rip. A job that ran start to finish meanwhile,
        or an *arr importing an upgrade, leaves it holding a plan for a file
        that has gone. Nothing is recorded, because nothing has been learned
        about the file that is there: no attempt, no verdict, no counter, and
        the next look starts from a fresh probe.
        """
        if reason is None:
            return None
        if dst:
            Path(dst).unlink(missing_ok=True)
        self._cancel.pop(path, None)
        msg = f"stood down, nothing recorded — {reason}"
        self._set_job(job_id, "done", 1.0, msg)
        db.log(f"{action}_superseded", "info", path,
               {"reason": reason, "measured_size": measured_size})
        return {"action": "flag", "ok": True, "superseded": True,
                "message": msg}

    # -- entry point ------------------------------------------------------

    def apply(self, file_row: dict[str, Any], result: CheckResult,
              info: MediaInfo | None, decision: Decision,
              cancel: threading.Event | None = None) -> dict[str, Any]:
        """Carry out ``decision`` on the file.

        ``cancel`` lets the caller end the job from outside — the scanner
        passes one per repair so a scan stop can reach the job in flight.
        Without it the job makes its own, which the UI's per-file cancel
        reaches through `cancel(path)` either way.

        One job per file. The scan, the watch folder, the continuous shrink
        worker and the UI all arrive here, each holding a row and a probe it
        read beforehand; a second job for a file that already has one stands
        down at once rather than queueing on the slot to act on a file the
        first is about to replace. Live, the arrival check and the worker
        both shrank at least 48 files that way between 2026-08-26 and 10-12 —
        the second encoding the first one's output (invariant 11) and
        counting the saving again.
        """
        path = file_row["path"]
        if transcode.is_temp_output(path):
            # Our own in-flight output, reached through a watch event, a scan,
            # or the UI before the owning job renamed it into place. Acting on
            # it means racing that job for the file.
            db.log("own_temp_skipped", "info", path, decision.reason)
            return {"action": "none", "ok": True,
                    "message": "unfuckarr's own temporary output — not touched"}
        if decision.action in ("none", "flag"):
            return self._apply(file_row, result, info, decision, cancel)
        with self._lock:
            busy = path in self._busy
            self._busy.add(path)
        if busy:
            db.log("already_in_flight", "info", path,
                   {"action": decision.action, "reason": decision.reason})
            return {"action": "none", "ok": True, "busy": True,
                    "message": "another job is already working on this file"}
        try:
            return self._apply(file_row, result, info, decision, cancel)
        finally:
            with self._lock:
                self._busy.discard(path)

    def _apply(self, file_row: dict[str, Any], result: CheckResult,
               info: MediaInfo | None, decision: Decision,
               cancel: threading.Event | None) -> dict[str, Any]:
        path = file_row["path"]
        job_id = db.ex(
            "INSERT INTO jobs (kind, path, state, message, created) VALUES (?,?,?,?,?)",
            (decision.action, path, "queued", decision.reason, time.time()),
        )
        cancel = cancel or threading.Event()
        try:
            if decision.action in ("none", "flag"):
                self._set_job(job_id, "done", 1.0, decision.reason)
                return {"action": decision.action, "ok": True,
                        "message": decision.reason}
            if decision.action in ("transcode", "repair"):
                return self._transcode(job_id, file_row, result, info, decision,
                                       cancel)
            if decision.action == "shrink":
                return self._shrink(job_id, file_row, result, info, decision,
                                    cancel)
            if decision.action == "convert":
                return self._convert(job_id, file_row, result, info, decision,
                                     cancel)
            if decision.action == "redownload":
                return self._redownload(job_id, file_row, decision.reason)
            if decision.action == "research":
                return self._research(job_id, file_row, decision.reason)
            if decision.action == "replace":
                return self._replace(job_id, file_row, info, result)
            self._set_job(job_id, "failed", 0, f"unknown action {decision.action}")
            return {"action": decision.action, "ok": False,
                    "message": "unknown action"}
        except Exception as exc:  # noqa: BLE001 - a worker must not die
            log.exception("remediation failed for %s", path)
            self._set_job(job_id, "failed", 0, str(exc), error=str(exc))
            db.log("remediation_failed", "error", path, str(exc))
            return {"action": decision.action, "ok": False, "message": str(exc)}
        finally:
            clear_task(f"remediate:{path}")

    def _set_job(self, job_id: int, state: str, progress: float,
                 message: str, error: str | None = None) -> None:
        now = time.time()
        if state == "running":
            db.ex("UPDATE jobs SET state=?, progress=?, message=?, started=? WHERE id=?",
                  (state, progress, message, now, job_id))
        elif state in ("done", "failed", "cancelled"):
            db.ex("UPDATE jobs SET state=?, progress=?, message=?, finished=?, error=? "
                  "WHERE id=?", (state, progress, message, now, error, job_id))
        else:
            db.ex("UPDATE jobs SET state=?, progress=?, message=? WHERE id=?",
                  (state, progress, message, job_id))
        bus.publish("job", {"id": job_id, "state": state, "progress": progress,
                            "message": message})

    # -- transcode / repair ----------------------------------------------

    def _transcode(self, job_id: int, file_row: dict[str, Any],
                   result: CheckResult, info: MediaInfo | None,
                   decision: Decision,
                   cancel: threading.Event | None = None) -> dict[str, Any]:
        s = self._settings()
        path = file_row["path"]
        if not s.transcode.enabled:
            self._set_job(job_id, "done", 1.0, "transcoding is disabled — flagged only")
            return {"action": "flag", "ok": True, "message": "transcoding disabled"}

        attempts = file_row.get("fix_attempts") or 0
        if attempts >= MAX_FIX_ATTEMPTS:
            msg = (f"already transcoded {attempts} time(s) without clearing the "
                   "problem — not trying again")
            self._set_job(job_id, "done", 1.0, msg)
            return {"action": "flag", "ok": True, "message": msg}

        if info is None:
            try:
                info = probe(path, s.ffprobe_path)
            except ProbeError as exc:
                # Cannot plan without stream info; a corrupt file that ffprobe
                # will not read is a redownload, not a transcode.
                self._set_job(job_id, "failed", 0, f"cannot probe: {exc}")
                return self._redownload_row(file_row, f"unprobeable: {exc}")

        repair = decision.action == "repair"
        # A refusal from Emby whose smaller fix has already had its go is
        # re-encoded on the second: the remux that failed (a broadcast
        # MPEG-TS that will not mux without decoding), or the one that ran
        # and left Emby saying no. Hygiene is never escalated — a language
        # tag does not need the picture re-encoded.
        refused = any(f.code == "no_direct_play" for f in result.findings)
        reencode = not repair and (decision.reencode or (refused and attempts >= 1))
        plan = transcode.plan(info, result, s.transcode, s.emby_compat,
                              repair=repair, reencode=reencode)
        if not repair and refused and transcode.changes_nothing(plan, info):
            # The smaller fix for what Emby named is already in the file —
            # the default audio is playable, the flags are clear — and Emby
            # still says no, having re-read it (a verdict on a file Emby has
            # not re-read is set aside as `emby_stale` before it gets here).
            plan = transcode.plan(info, result, s.transcode, s.emby_compat,
                                  reencode=True)
        if plan.video_action == "encode" and info.dovi_without_fallback:
            # `decide` never sends one of these here; this is the guard for
            # every other way in (an Emby refusal escalated on a second
            # attempt, a decision made before the check existed). The encode
            # would read the IPT planes as Y'CbCr and write the purple and
            # green into the file for good. Not counted as an attempt:
            # nothing ran. Invariant 31.
            msg = ("refused: this is Dolby Vision with no HDR10 or SDR base "
                   "layer, and re-encoding it would bake the wrong colours "
                   "into the picture")
            self._set_job(job_id, "done", 1.0, msg)
            db.log("transcode_refused", "warn", path,
                   {"reason": msg, "plan": plan.describe})
            return {"action": "flag", "ok": True, "message": msg}
        if not repair and transcode.changes_nothing(plan, info):
            # `decide` thought there was work here and the planner found none.
            # Nothing ran, so nothing is counted — but it is logged as a
            # warning, because it means the two have drifted apart again.
            msg = ("the plan for this file copies it unchanged — there is "
                   "nothing a transcode would change")
            self._set_job(job_id, "done", 1.0, msg)
            db.log("transcode_no_op", "warn", path,
                   {"reason": decision.reason, "findings": decision.findings})
            return {"action": "flag", "ok": True, "message": msg}
        dst = transcode.output_path(path, plan.container)

        if not transcode.free_space_ok(dst, info.size or file_row.get("size") or 0):
            msg = "not enough free space for the output"
            self._set_job(job_id, "failed", 0, msg)
            db.log("transcode_skipped", "warn", path, msg)
            return {"action": "flag", "ok": False, "message": msg}

        cmd = transcode.build_command(path, dst, info, plan, s.transcode,
                                      ffmpeg=s.ffmpeg_path)
        cancel = cancel or threading.Event()
        self._cancel[path] = cancel

        sema = self._semaphore(max(1, s.transcode.max_concurrent))
        with self._slot(sema, cancel) as got:
            if not got:
                return self._cancelled(job_id, path, "flag")
            # The row and the probe were read before the wait for the slot,
            # which can be the length of another file's encode — and the plan
            # was made from that probe.
            gone = self._transcode_superseded(job_id, file_row, info)
            if gone is not None:
                return gone
            self._set_job(job_id, "running", 0.0, plan.describe)
            set_task(f"remediate:{path}", kind="transcoding", path=path,
                     title=file_row.get("title") or Path(path).name,
                     detail=plan.describe, progress=0.0, started=time.time())
            db.log("transcode_started", "info", path,
                   {"plan": plan.describe, "reason": decision.reason})

            def on_progress(frac: float, eta: float | None) -> None:
                set_task(f"remediate:{path}", progress=frac, eta=eta)
                db.ex("UPDATE jobs SET progress=? WHERE id=?", (frac, job_id))

            ok, message = transcode.run(
                cmd, info.duration, on_progress=on_progress,
                stall_timeout=s.transcode.stall_timeout_seconds,
                nice_level=s.transcode.nice_level, cancel=cancel,
                source=path,
            )
            self._cancel.pop(path, None)

        # Before any verdict, and above all before the redownload a failed
        # repair falls through to: if the file the remux read is not the one
        # on disk now, a failure is no evidence about this one, and the
        # delete-and-re-search would take the file that replaced it.
        if not cancel.is_set():
            gone = self._transcode_superseded(job_id, file_row, info, dst)
            if gone is not None:
                return gone

        if not ok:
            Path(dst).unlink(missing_ok=True)
            if cancel.is_set():
                # A cancel says nothing about the file: no attempt counted,
                # and — this matters — no falling through to the redownload
                # below. A stopped *repair* was a delete-and-re-search of the
                # file being repaired until this line existed.
                db.log("transcode_cancelled", "info", path,
                       {"plan": plan.describe})
                return self._cancelled(job_id, path, "flag")
            self._set_job(job_id, "failed", 0, message, error=message)
            if transcode.out_of_space(message):
                return self._out_of_space(path, "transcode", message)
            # Anything but a cancel or a full disk counts against the cap — a
            # failure that repeats deterministically would otherwise be
            # retried on every scan, for ever.
            db.log("transcode_failed", "error", path,
                   {"message": message,
                    "attempts": self._count_attempt(path, file_row)})
            # A repair that failed means the damage is real. Fall through to a
            # redownload rather than leaving a broken file flagged as "tried".
            if repair and s.policy.corrupt_action == "redownload":
                return self._redownload_row(file_row, f"remux failed: {message}")
            return {"action": "flag", "ok": False, "message": message}

        # Verify the output before letting it replace anything. An ffmpeg that
        # exits 0 having written a file with no video stream is rare but real.
        verify = self._verify_output(dst, info, s)
        if verify is not None:
            Path(dst).unlink(missing_ok=True)
            self._set_job(job_id, "failed", 0, f"output failed verification: {verify}")
            db.log("transcode_output_bad", "error", path,
                   {"message": verify,
                    "attempts": self._count_attempt(path, file_row)})
            if repair and s.policy.corrupt_action == "redownload":
                return self._redownload_row(file_row, f"remux produced a bad file: {verify}")
            return {"action": "flag", "ok": False, "message": verify}

        final = dst
        if s.transcode.replace_original:
            # The last look before the one step that cannot be undone.
            gone = self._transcode_superseded(job_id, file_row, info, dst)
            if gone is not None:
                return gone
            try:
                recycled = recycle.store(
                    path, f"replaced by transcode ({plan.describe})",
                    s.policy.recycle_bin_path, s.policy.recycle_bin_days,
                    _max_bin_bytes(s))
            except OSError as exc:
                Path(dst).unlink(missing_ok=True)
                msg = f"could not recycle the original: {exc}"
                self._set_job(job_id, "failed", 0, msg, error=msg)
                if transcode.out_of_space(msg):
                    return self._out_of_space(path, "recycle", msg)
                return {"action": "flag", "ok": False, "message": msg}
            try:
                final = transcode.replace(path, dst)
            except OSError as exc:
                # The verified output vanished before the swap — something
                # else (an *arr import, another process) took it.
                self._restore_original(path, recycled)
                msg = f"output disappeared before it could replace the original: {exc}"
                self._set_job(job_id, "failed", 0, msg, error=msg)
                db.log("transcode_output_bad", "error", path,
                       {"message": msg,
                        "attempts": self._count_attempt(path, file_row)})
                return {"action": "flag", "ok": False, "message": msg}
            self._move_db_row(path, final)
            if plan.reencode:
                # Once, ever. A re-encode is the last thing this tool can do
                # for a refused file, and if Emby still says no to our own
                # encode, a second would only be a second generation of loss
                # — the cap is what stops it, so the counter goes to the cap.
                # Nor is it ever shrunk: that would be the same loss again
                # for a fraction of the saving (invariant 11).
                file_row["fix_attempts"] = MAX_FIX_ATTEMPTS
                db.ex("UPDATE files SET fix_attempts=?, shrink_skipped=? "
                      "WHERE path=?",
                      (MAX_FIX_ATTEMPTS,
                       "re-encoded for Emby; another encode would be a "
                       "second generation of loss", final))
            self._notify_arr_rescan(file_row)
            self._notify_emby(path, final)
            self._confirm_fixed(path, final, file_row, decision)

        self._set_job(job_id, "done", 1.0, f"{plan.describe} → {Path(final).name}")
        db.log("transcode_done", "info", final,
               {"from": path, "plan": plan.describe, "message": message})
        return {"action": "transcode", "ok": True, "path": final,
                "message": plan.describe}

    def _transcode_superseded(self, job_id: int, file_row: dict[str, Any],
                              info: MediaInfo,
                              dst: str | None = None) -> dict[str, Any] | None:
        """`_stand_down` for a transcode whose file changed, or whose attempt
        count did, since the caller read them.

        The file first: when it is not the one probed, the plan was made for
        a file that has gone, and `_confirm_fixed` and `_count_attempt` would
        record whatever happened against one the job never measured. Then the
        counter, which is the cap and was read with the row: with one failure
        on record and two callers holding that, both run, and both write the
        same second count. It is refreshed here so the count this job writes
        is the real next one.
        """
        path = file_row["path"]
        reason = self._changed(path, info.size, info.mtime)
        if reason is None:
            row = db.q1("SELECT fix_attempts FROM files WHERE path=?", (path,))
            if row is not None:
                attempts = row["fix_attempts"] or 0
                file_row["fix_attempts"] = attempts
                if attempts >= MAX_FIX_ATTEMPTS:
                    reason = (f"another job has transcoded it {attempts} "
                              "time(s) since without clearing the problem")
        return self._stand_down(job_id, "transcode", path, reason, info.size,
                                dst)

    def _verify_output(self, dst: str, source: MediaInfo,
                       s: Settings) -> str | None:
        """Returns a failure reason, or None when the output is good."""
        try:
            out = probe(dst, s.ffprobe_path)
        except ProbeError as exc:
            return f"output is unprobeable: {exc}"
        if out.video is None:
            return "output has no video stream"
        src_v = source.video
        if src_v is not None and (out.video.width, out.video.height) != \
                (src_v.width, src_v.height):
            # Nothing here ever asks for a resolution change, so one is a
            # defect. `hevc_vaapi` on Mesa/AMD pads 1080 to the 1088 CTB
            # boundary and does not signal a conformance window, so the
            # output decodes eight rows taller than the source with padding
            # at the bottom — and the container metadata still says 1080,
            # which is why ffprobe does not give it away. Verified by
            # decoding a frame and counting bytes: 3,133,440 against the
            # source's 3,110,400.
            return (f"output is {out.video.width}x{out.video.height} against a "
                    f"{src_v.width}x{src_v.height} source — the encoder changed "
                    "the picture size, which nothing asked it to do")
        if not out.audio and source.audio:
            return "output lost its audio"
        if source.duration > 0:
            drift = abs(out.duration - source.duration) / source.duration
            # 2% covers container rounding and a trimmed trailing GOP.
            if drift > 0.02:
                return (f"output is {out.duration:.0f}s against a "
                        f"{source.duration:.0f}s source")
        # Only a floor for "ffmpeg wrote a header and nothing else". The
        # duration check above is what actually proves the content is there;
        # a legitimate transcode can be many times smaller than its source.
        if out.size < 64 * 1024:
            return f"output is only {out.size} bytes"
        return None

    def _out_of_space(self, path: str, stage: str, message: str) -> dict[str, Any]:
        """A job that failed because the disk is full.

        Not counted against the file: the file is fine and so is the job, and
        the next one will fail identically until somebody frees space. The
        outcome carries `halt` so `Scanner._remediate` stops the pass rather
        than spending the rest of the backlog's attempts on the same disk —
        which is how 3,815 untouched files were written off on 2026-09-21.
        """
        db.log("no_space", "error", path, {"stage": stage, "message": message})
        return {"action": "flag", "ok": False, "message": message,
                "halt": f"the disk is full ({stage}): {message}"}

    def _count_attempt(self, path: str, file_row: dict[str, Any]) -> int:
        """One more transcode that did not leave a verified fix behind.

        The counter is the brake: at MAX_FIX_ATTEMPTS `_transcode` refuses to
        run again. Every path that ends a transcode without a confirmed fix
        must come through here — an attempt that is never counted is retried
        on every scan, for ever.
        """
        attempts = (file_row.get("fix_attempts") or 0) + 1
        file_row["fix_attempts"] = attempts
        db.ex("UPDATE files SET fix_attempts=? WHERE path=?", (attempts, path))
        return attempts

    def _confirm_fixed(self, old: str, final: str, file_row: dict[str, Any],
                       decision: Decision) -> None:
        """Re-check the replacement and record the result.

        Two reasons this is not optional. The UI would otherwise show a file
        as "not checked" immediately after a successful transcode, and — more
        importantly — a transcode that does *not* clear the finding would be
        re-transcoded on every subsequent scan, for ever, with nothing in the
        log to say why. Surfacing that here turns an infinite loop into one
        warning.
        """
        # Imported here: scanner imports this module, so a top-level import
        # would be circular.
        from .scanner import check_file, persist_result

        s = self._settings()
        try:
            result, info = check_file(
                final, s, expected_runtime=file_row.get("expected_runtime"),
                release=file_row.get("release"))
            stat = os.stat(final)
            persist_result(final, result, info, stat.st_size, stat.st_mtime)
        except Exception as exc:  # noqa: BLE001 - never fail the job over this
            log.warning("post-transcode check failed for %s: %s", final, exc)
            return

        # Success is "nothing is wrong with the replacement, and none of the
        # findings we set out to clear survived" — asked of the findings, not
        # of `result.status`. An allowlist of statuses was the earlier test and
        # it read `("ok", "hygiene")`, which is wrong in a way that hid itself:
        # a *fixed* file whose replacement the efficiency check has not priced
        # yet comes back `unmeasured`, and `unmeasured` is a state, not a claim
        # (invariant 14). That counted a successful repair as a failed attempt,
        # and two of those write off a file that was never broken.
        #
        # It stayed invisible while hygiene-triggered remuxes were failing to
        # clear their findings, because those came back `hygiene` — which the
        # allowlist called success. Fixing that (invariant 22) is what surfaced
        # this. Live proof: 2026-08-27, Licence to Kill, `status: unmeasured`,
        # `findings: []`, logged as `transcode_did_not_fix`.
        #
        # `result.errors` still decides the negative: corrupt and incompatible
        # are error-severity, so a replacement that is genuinely broken fails
        # here whatever its status is called.
        still_open = set(decision.findings) & {f.code for f in result.findings}
        if not result.errors and not still_open:
            # The only place a repair is *known* to have worked, which is why
            # the counter is here and not beside the ffmpeg call: a run that
            # exits 0 and leaves the finding in place has fixed nothing.
            db.bump("files_fixed")
            if "no_direct_play" in decision.findings:
                # Except that this re-check never asks Emby, so for a file
                # Emby refused it cannot see the one verdict that matters.
                # Counted all the same, which is what bounds it: Emby still
                # saying no once it has re-read the file sends the next go to
                # `_reencode`, and that is the last (invariant 29). Left
                # uncounted, a fix Emby does not accept is redone every pass
                # for ever — Blade II, 162 times, was this exact shape.
                attempts = self._count_attempt(final, file_row)
                db.log("transcode_awaits_emby", "info", final, {
                    "was": old, "attempts": attempts,
                    "note": "fixed as far as the file shows; Emby's verdict "
                            "decides once it has re-read it"})
            return

        attempts = self._count_attempt(final, file_row)
        db.log("transcode_did_not_fix", "warn", final, {
            "was": old,
            "status": result.status,
            "findings": sorted({f.code for f in result.errors} | still_open),
            "attempts": attempts,
            "note": ("giving up on transcoding this file" if attempts >= MAX_FIX_ATTEMPTS
                     else "will be retried on the next scan"),
        })

    def _restore_original(self, path: str, recycled: str | None) -> None:
        """Undo the recycle when the swap could not go through."""
        if not recycled or os.path.exists(path):
            return
        row = db.q1("SELECT id FROM recycle WHERE stored=? ORDER BY id DESC LIMIT 1",
                    (recycled,))
        if row is None:
            return
        try:
            recycle.restore(row["id"])
        except (OSError, FileNotFoundError) as exc:
            log.error("could not put %s back after a failed swap: %s", path, exc)

    def _move_db_row(self, old: str, new: str) -> None:
        # The signature of what was just swapped in, written here rather than
        # left to the re-check after it. That re-check swallows its errors and
        # a restart can cut it short, and a file whose size matches no
        # signature reads as replaced by something else, which forgets its
        # history (`scanner.forget_replaced`) — a re-encode's capped attempts
        # and `shrunk` included. `last_checked` goes to NULL in the same
        # write, so `needs_check` still re-checks the file.
        try:
            st = os.stat(new)
            signature: str | None = f"{st.st_size}:{st.st_mtime}"
        except OSError:
            signature = None
        if old == new:
            db.ex("UPDATE files SET status='unknown', last_checked=NULL, "
                  "checked_signature=? WHERE path=?", (signature, old))
            return
        db.ex("UPDATE files SET path=?, status='unknown', last_checked=NULL, "
              "checked_signature=? WHERE path=?", (new, signature, old))
        db.ex("UPDATE findings SET path=? WHERE path=?", (new, old))

    def _notify_arr_rescan(self, file_row: dict[str, Any]) -> None:
        """The *arr still has the old size and quality on record."""
        client = self._arr_for(file_row)
        parent = file_row.get("arr_parent_id")
        if client is None or not parent:
            return
        try:
            client.rescan(int(parent))
        except ArrError as exc:
            db.log("arr_rescan_failed", "warn", file_row["path"], str(exc))

    def _notify_emby(self, old: str, new: str) -> None:
        """Emby still describes the old file until it is told, or its own
        scan gets there — and until then it judges the file we replaced."""
        s = self._settings()
        if not (s.emby.enabled and s.emby.url):
            return
        try:
            EmbyClient(s.emby).media_replaced(old, new)
        except EmbyError as exc:
            db.log("emby_notify_failed", "warn", new, str(exc))

    # -- shrink -----------------------------------------------------------

    def _shrink(self, job_id: int, file_row: dict[str, Any],
                result: CheckResult, info: MediaInfo | None,
                decision: Decision,
                cancel: threading.Event | None = None) -> dict[str, Any]:
        """Re-encode an intact file to a measured quality target.

        The shape is the same as ``_transcode`` — plan, run, verify, recycle,
        replace — with two extra gates that exist only here, because here
        nothing is wrong with the file and the only justification for touching
        it is that the result is both smaller *and* indistinguishable:

        1. the quality search must find a CRF that meets the target, and its
           projected saving must clear ``min_saving_pct``, before a single
           frame of the real encode is run; and
        2. the finished file must actually be that much smaller *and* still
           score at the target when measured against the original.

        Anything short of both, the output is deleted and the original is left
        exactly as it was. That is the normal, expected outcome for a lot of
        files and is not a failure.
        """
        s = self._settings()
        path = file_row["path"]

        blocked = shrink_blocked(s)
        if blocked is not None:
            self._set_job(job_id, "done", 1.0, blocked)
            return {"action": "flag", "ok": True, "message": blocked}

        if file_row.get("shrunk"):
            msg = "already shrunk once — re-encoding an encode is a second "\
                  "generation of loss for a fraction of the saving"
            self._set_job(job_id, "done", 1.0, msg)
            return {"action": "flag", "ok": True, "message": msg}
        if file_row.get("shrink_skipped") and not decision.force:
            msg = f"already assessed and left alone: {file_row['shrink_skipped']}"
            self._set_job(job_id, "done", 1.0, msg)
            return {"action": "flag", "ok": True, "message": msg}
        if decision.force:
            db.ex("UPDATE files SET shrink_skipped=NULL, shrink_attempts=0 "
                  "WHERE path=?", (path,))
            file_row["shrink_skipped"] = None
            file_row["shrink_attempts"] = 0
        if (file_row.get("shrink_attempts") or 0) >= MAX_SHRINK_ATTEMPTS:
            msg = "a previous shrink of this file failed — not trying again"
            self._set_job(job_id, "done", 1.0, msg)
            return {"action": "flag", "ok": True, "message": msg}

        window = _window_wait(s.shrink.only_between_hours)
        if window is not None:
            # Deliberately not recorded as a skip: nothing has been decided
            # about this file, it is simply not the right time of day.
            self._set_job(job_id, "done", 1.0, window)
            return {"action": "flag", "ok": True, "message": window}

        if info is None:
            try:
                info = probe(path, s.ffprobe_path)
            except ProbeError as exc:
                msg = f"cannot probe: {exc}"
                self._set_job(job_id, "failed", 0, msg)
                return {"action": "flag", "ok": False, "message": msg}

        if info.dovi_without_fallback:
            # Ahead of the HDR gate, because `allow_hdr` must not open this
            # one: no encode here can apply the Dolby Vision reshaping, so the
            # output would be purple and green for every client. Invariant 31.
            return self._skip_shrink(job_id, path,
                                     "Dolby Vision with no HDR10 or SDR base "
                                     "layer — a re-encode would bake the "
                                     "wrong colours in")
        if info.is_hdr and not s.efficiency.allow_hdr:
            return self._skip_shrink(job_id, path,
                                     "HDR, and allow_hdr is off")

        metric = quality.resolve_metric(s.shrink, s.ffmpeg_path)
        if metric is None:
            # A configuration problem, not a property of the file: do not
            # write it off permanently, because installing an ffmpeg with
            # libvmaf should be enough to make it work on the next scan.
            msg = ("no quality metric available — neither libvmaf nor ssim "
                   "could be found, so there is no way to prove a re-encode "
                   "still looks like the original")
            self._set_job(job_id, "done", 1.0, msg)
            db.log("shrink_no_metric", "warn", path, msg)
            return {"action": "flag", "ok": True, "message": msg}

        cancel = cancel or threading.Event()
        self._cancel[path] = cancel
        sema = self._semaphore(max(1, s.transcode.max_concurrent))
        title = file_row.get("title") or Path(path).name

        with self._slot(sema, cancel) as got:
            if not got:
                return self._cancelled(job_id, path, "flag")
            # The row and the probe were read before the wait for the slot,
            # which can be the length of another file's encode.
            gone = self._superseded(job_id, path, info, decision)
            if gone is not None:
                return gone
            self._set_job(job_id, "running", 0.0,
                          f"measuring how far {metric.name.upper()} allows")
            set_task(f"remediate:{path}", kind="analysing", path=path,
                     title=title, progress=-1, started=time.time(),
                     detail=f"searching CRF {s.shrink.crf_min}–{s.shrink.crf_max} "
                            f"for {metric.name.upper()} {metric.target:g}")
            db.log("shrink_search_started", "info", path, {
                "metric": metric.name, "target": metric.target,
                "size": info.size,
            })

            qplan = quality.search(info, s.shrink, s.transcode,
                                   ffmpeg=s.ffmpeg_path, metric=metric,
                                   cancel=cancel)
            if not qplan.ok:
                self._cancel.pop(path, None)
                if cancel.is_set():
                    self._set_job(job_id, "cancelled", 0, "cancelled")
                    return {"action": "flag", "ok": False, "message": "cancelled"}
                if qplan.error:
                    # The search could not be carried out — a broken encoder
                    # setting, a missing binary, a source too damaged to read.
                    # That says nothing conclusive about whether the file is
                    # worth shrinking, so it is not recorded as a verdict:
                    # `shrink_skipped` stays empty and fixing the cause makes
                    # the file a candidate again.
                    #
                    # The attempt is still counted, because the continuous
                    # worker picks the fattest candidate every time it looks —
                    # so a failure that repeats deterministically is an
                    # infinite loop on one file. Live, that was 330 identical
                    # failures on a damaged Matroska, one every 55 seconds,
                    # while the rest of the backlog waited.
                    attempts = self._count_shrink_attempt(path, file_row)
                    db.log("shrink_search_failed", "warn", path,
                           {**qplan.as_dict(), "attempts": attempts})
                    self._set_job(job_id, "failed", 0, qplan.reason,
                                  error=qplan.reason)
                    return {"action": "flag", "ok": False,
                            "message": qplan.reason}
                db.log("shrink_declined", "info", path, qplan.as_dict())
                return self._skip_shrink(job_id, path, qplan.reason)

            if qplan.saving_pct < s.shrink.min_saving_pct:
                self._cancel.pop(path, None)
                reason = (
                    f"only about {qplan.saving_pct:.0f}% smaller at "
                    f"{metric.name.upper()} {metric.target:g} "
                    f"({quality.human_size(info.size)} → "
                    f"{quality.human_size(qplan.projected_size)}), "
                    f"under the {s.shrink.min_saving_pct:g}% worth re-encoding for"
                )
                db.log("shrink_declined", "info", path,
                       {**qplan.as_dict(), "reason": reason})
                return self._skip_shrink(job_id, path, reason)

            # ffmpeg is rewriting every byte of this file anyway, so the
            # hygiene tidying rides along for free rather than being left for
            # a second full pass later.
            codes = {f.code for f in result.findings}
            plan = transcode.TranscodePlan(
                reason="shrink",
                video_action="encode",
                audio_action="copy",
                container=s.transcode.container,
                codec=qplan.codec,
                crf=qplan.crf,
                pix_fmt=quality.pix_fmt_for(info),
                is_shrink=True,
                faststart=s.transcode.container == "mp4",
                drop_subtitles=transcode._subtitles_to_drop(
                    info, s.transcode.container),
            )
            transcode.apply_hygiene_fixes(plan, info, codes)
            dst = transcode.output_path(path, plan.container)
            if not transcode.free_space_ok(dst, qplan.projected_size):
                self._cancel.pop(path, None)
                msg = "not enough free space for the output"
                self._set_job(job_id, "failed", 0, msg)
                db.log("shrink_skipped", "warn", path, msg)
                return {"action": "flag", "ok": False, "message": msg}

            # And again after the search, which takes minutes: the CRF it
            # found belongs to the file it sampled. This is the check the live
            # race needed — the second job's search sampled the original, the
            # first swapped its output in meanwhile, and the encode that
            # followed read that output.
            gone = self._superseded(job_id, path, info, decision)
            if gone is not None:
                return gone

            cmd = transcode.build_command(path, dst, info, plan, s.transcode,
                                          ffmpeg=s.ffmpeg_path)
            self._set_job(job_id, "running", 0.0, plan.describe)
            set_task(f"remediate:{path}", kind="shrinking", detail=plan.describe,
                     progress=0.0)
            db.log("shrink_started", "info", path, {
                "plan": plan.describe, **qplan.as_dict(),
            })

            def on_progress(frac: float, eta: float | None) -> None:
                set_task(f"remediate:{path}", progress=frac, eta=eta)
                db.ex("UPDATE jobs SET progress=? WHERE id=?", (frac, job_id))

            gov = governor.Governor(target=s.shrink.gpu_encode_percent / 100)
            ok, message = transcode.run(
                cmd, info.duration, on_progress=on_progress,
                stall_timeout=s.transcode.stall_timeout_seconds,
                nice_level=s.transcode.nice_level, cancel=cancel,
                source=path,
                governor=gov,
            )
            self._cancel.pop(path, None)

        # Whatever the encode made of it, if the file it read is not the file
        # on disk now — an *arr imported over it, hours into the encode — the
        # result says nothing about either, and every verdict below would be
        # recorded against the wrong file.
        if not cancel.is_set():
            gone = self._superseded(job_id, path, info, decision, dst)
            if gone is not None:
                return gone

        if not ok:
            Path(dst).unlink(missing_ok=True)
            self._set_job(job_id, "failed", 0, message, error=message)
            if transcode.out_of_space(message) and not cancel.is_set():
                # A shrink gets one attempt, ever: counting this one would
                # write the file off for good over a disk that was full today.
                return self._out_of_space(path, "shrink", message)
            detail: dict[str, Any] = {"message": message}
            if not cancel.is_set():
                detail["attempts"] = self._count_shrink_attempt(path, file_row)
            db.log("shrink_failed", "error", path, detail)
            return {"action": "flag", "ok": False, "message": message}

        # The same structural verification a repair gets: the streams have to
        # still be there and the duration has to match.
        bad = self._verify_output(dst, info, s)
        if bad is not None:
            Path(dst).unlink(missing_ok=True)
            self._set_job(job_id, "failed", 0, f"output failed verification: {bad}")
            db.log("shrink_output_bad", "error", path, {
                "message": bad, "attempts": self._count_shrink_attempt(path, file_row),
            })
            return {"action": "flag", "ok": False, "message": bad}

        try:
            new_size = os.path.getsize(dst)
        except OSError as exc:
            Path(dst).unlink(missing_ok=True)
            self._set_job(job_id, "failed", 0, str(exc), error=str(exc))
            return {"action": "flag", "ok": False, "message": str(exc)}

        realised = (1 - new_size / info.size) * 100 if info.size else 0.0
        if realised < s.shrink.min_saving_pct:
            # The projection came from short samples; rate control over two
            # hours does not have to agree with it. When it does not, the
            # original wins — there is nothing wrong with it.
            Path(dst).unlink(missing_ok=True)
            reason = (f"finished only {realised:.0f}% smaller "
                      f"({quality.human_size(info.size)} → "
                      f"{quality.human_size(new_size)}), against a projected "
                      f"{qplan.saving_pct:.0f}% — original kept")
            db.log("shrink_declined", "warn", path,
                   {**qplan.as_dict(), "realised_pct": round(realised, 1),
                    "reason": reason})
            return self._skip_shrink(job_id, path, reason)

        set_task(f"remediate:{path}", kind="analysing", progress=-1,
                 detail="checking the result against the original")
        try:
            mean, worst = quality.verify(info.source, dst, info, s.shrink,
                                         metric, cancel=cancel,
                                         ffmpeg=s.ffmpeg_path)
        except quality.QualityError as exc:
            # Unable to prove the output is good is not the same as knowing it
            # is bad, but it is not a licence to replace the original either.
            Path(dst).unlink(missing_ok=True)
            msg = f"could not verify the result: {exc}"
            self._set_job(job_id, "failed", 0, msg, error=msg)
            db.log("shrink_output_bad", "error", path, {
                "message": msg, "attempts": self._count_shrink_attempt(path, file_row),
            })
            return {"action": "flag", "ok": False, "message": msg}

        if mean < metric.target or worst < metric.target - metric.tolerance:
            Path(dst).unlink(missing_ok=True)
            reason = (f"finished file measured {metric.name.upper()} "
                      f"{mean:.1f} (worst sample {worst:.1f}) against a target "
                      f"of {metric.target:g} — original kept")
            db.log("shrink_declined", "warn", path,
                   {**qplan.as_dict(), "measured": round(mean, 2),
                    "worst": round(worst, 2), "reason": reason})
            return self._skip_shrink(job_id, path, reason)

        # Only now is the original allowed to go — if it is still the
        # original. The last look before the one step that cannot be undone.
        gone = self._superseded(job_id, path, info, decision, dst)
        if gone is not None:
            return gone
        try:
            recycled = recycle.store(
                path, f"replaced by shrink ({plan.describe}, "
                      f"{metric.name.upper()} {mean:.1f})",
                s.policy.recycle_bin_path, s.policy.recycle_bin_days,
                _max_bin_bytes(s))
        except OSError as exc:
            Path(dst).unlink(missing_ok=True)
            msg = f"could not recycle the original: {exc}"
            self._set_job(job_id, "failed", 0, msg, error=msg)
            return {"action": "flag", "ok": False, "message": msg}

        try:
            final = transcode.replace(path, dst)
        except OSError as exc:
            self._restore_original(path, recycled)
            msg = f"output disappeared before it could replace the original: {exc}"
            self._set_job(job_id, "failed", 0, msg, error=msg)
            return {"action": "flag", "ok": False, "message": msg}

        self._move_db_row(path, final)
        # Written before the re-check, so that the re-check — and every scan
        # after it — already knows this file is finished with.
        db.ex("UPDATE files SET shrunk=?, shrunk_from=?, shrink_score=?, "
              "shrink_metric=?, shrink_skipped=NULL WHERE path=?",
              (time.time(), info.size, mean, metric.name, final))
        self._notify_arr_rescan(file_row)
        self._notify_emby(path, final)
        self._recheck_after_shrink(final, file_row)

        saved = info.size - new_size
        db.bump("files_shrunk")
        db.bump("bytes_saved", saved)
        summary = (f"{quality.human_size(info.size)} → "
                   f"{quality.human_size(new_size)} "
                   f"({realised:.0f}% smaller), {metric.name.upper()} "
                   f"{mean:.1f} at CRF {qplan.crf}")
        self._set_job(job_id, "done", 1.0, summary)
        db.log("shrink_done", "info", final, {
            "from": path, "saved": saved, "realised_pct": round(realised, 1),
            "crf": qplan.crf, "metric": metric.name, "score": round(mean, 2),
            "worst": round(worst, 2), "estimated_metric": metric.is_estimate,
            "search_seconds": round(qplan.seconds),
        })
        return {"action": "shrink", "ok": True, "path": final,
                "saved": saved, "message": summary}

    def _skip_shrink(self, job_id: int, path: str, reason: str) -> dict[str, Any]:
        """Record, permanently, that this file is not worth shrinking.

        Permanent because the reasons are properties of the content — this
        much grain does not compress, this file is already efficient — and
        they will be just as true on the next scan, after another few hours of
        CPU spent finding that out again.
        """
        db.ex("UPDATE files SET shrink_skipped=? WHERE path=?", (reason, path))
        self._set_job(job_id, "done", 1.0, reason)
        return {"action": "flag", "ok": True, "message": reason}

    def _superseded(self, job_id: int, path: str, info: MediaInfo,
                    decision: Decision,
                    dst: str | None = None) -> dict[str, Any] | None:
        """Stand down when the file is no longer the one this job measured.

        A shrink reads its row and its probe before it waits for the slot,
        and takes its CRF from a search minutes long. The markers come first,
        because a job that priced the file and declined it left the file
        exactly as it was, and both markers are permanent (invariant 11).
        They are asked only here: a shrink does not supersede a transcode or
        a conversion of the same file, which have their own reasons to run.
        """
        row = db.q1("SELECT shrunk, shrink_skipped FROM files WHERE path=?",
                    (path,))
        if row is not None and row["shrunk"]:
            reason = "another job has shrunk it since"
        elif row is not None and row["shrink_skipped"] and not decision.force:
            reason = f"another job has assessed it since: {row['shrink_skipped']}"
        else:
            reason = self._changed(path, info.size, info.mtime)
        return self._stand_down(job_id, "shrink", path, reason, info.size, dst)

    def _count_shrink_attempt(self, path: str, file_row: dict[str, Any]) -> int:
        attempts = (file_row.get("shrink_attempts") or 0) + 1
        file_row["shrink_attempts"] = attempts
        db.ex("UPDATE files SET shrink_attempts=? WHERE path=?", (attempts, path))
        return attempts

    def _recheck_after_shrink(self, final: str, file_row: dict[str, Any]) -> None:
        """Re-check the replacement so the UI is not left showing 'unknown'.

        Unlike ``_confirm_fixed`` there is nothing here to confirm — the
        quality and the saving were both measured before the swap, and the
        `shrunk` marker already guarantees the file is never revisited. This
        exists purely so the file list is honest immediately afterwards.
        """
        self._recheck_replacement(final, file_row, already_shrunk=True)

    def _recheck_replacement(self, final: str, file_row: dict[str, Any],
                             already_shrunk: bool) -> None:
        """Re-check a file we have just put in place of another.

        ``already_shrunk`` is the difference between the two callers and it
        matters: after a shrink it is True because the file must never be
        priced again, and after a conversion it is False because the Matroska
        file that comes out of a disc has never been measured for a saving and
        is usually the biggest candidate in the library.
        """
        from .scanner import check_file, persist_result

        s = self._settings()
        try:
            result, info = check_file(
                final, s, expected_runtime=file_row.get("expected_runtime"),
                already_shrunk=already_shrunk, release=file_row.get("release"))
            stat = os.stat(final)
            persist_result(final, result, info, stat.st_size, stat.st_mtime)
        except Exception as exc:  # noqa: BLE001 - never fail the job over this
            log.warning("post-replacement check failed for %s: %s", final, exc)

    # -- disc conversion --------------------------------------------------

    def _convert(self, job_id: int, file_row: dict[str, Any],
                 result: CheckResult, info: MediaInfo | None,
                 decision: Decision,
                 cancel: threading.Event | None = None) -> dict[str, Any]:
        """Turn a disc image into Matroska, with its bonus features beside it.

        The shape is the one every other action here has — gate, do the work,
        verify, recycle, replace — with two things that are only true of this
        one:

        1. **It produces more than one file.** The feature replaces the image;
           the extras go to `extras/`, where Emby looks for them and where
           `walk_video_files` and the watcher both refuse to follow, because a
           deleted scene checked as if it were a film is found broken and then
           repaired, or redownloaded — and a redownload on a file carrying its
           parent's *arr identity deletes the film.
        2. **Nothing is re-encoded.** MakeMKV stream-copies, so the picture and
           the lossless audio come across untouched. Making it smaller is the
           shrink path's job, on the ordinary Matroska file this leaves behind,
           where it is already measured at both ends — rather than a second
           unproven thing happening inside this one.

        What cannot come across is the menus. No Matroska file has ever held a
        DVD VM program or a BD-J title, and no player in this stack has ever
        run one: Emby picks a title and plays it. What is actually lost is the
        navigation, and what is kept — every audio track, every subtitle track,
        the chapters, and the extras as files — is what anyone was reaching the
        menu for.
        """
        s = self._settings()
        path = file_row["path"]
        cfg = s.makemkv

        blocked = convert_blocked(s)
        if blocked is not None:
            self._set_job(job_id, "done", 1.0, blocked)
            return {"action": "flag", "ok": True, "message": blocked}

        refused = self.convert_refused(file_row, force=decision.force)
        if refused is not None:
            self._set_job(job_id, "done", 1.0, refused)
            return {"action": "flag", "ok": True, "message": refused}

        # The row and the probe were read before this job began, and another
        # conversion can have run start to finish in between. A disc that did
        # not probe — the images libudfread refuses — has no earlier
        # measurement, so it is measured here and guarded from here on.
        if info is not None:
            measured = (info.size, info.mtime)
        else:
            try:
                st = os.stat(path)
                measured = (st.st_size, st.st_mtime)
            except OSError:
                measured = (0, 0.0)
        gone = self._convert_superseded(job_id, file_row, measured, decision)
        if gone is not None:
            return gone
        if decision.force:
            db.ex("UPDATE files SET convert_skipped=NULL, convert_attempts=0 "
                  "WHERE path=?", (path,))
            file_row["convert_skipped"] = None
            file_row["convert_attempts"] = 0

        # Whether the configured command runs at all, asked every time: the
        # failure this catches is an expired beta key, which arrives one
        # morning with nothing else changed. Not a property of the disc, so it
        # never reaches `_count_convert_attempt` and never becomes permanent.
        try:
            version = makemkv.available(cfg.command)
        except makemkv.MakeMKVError as exc:
            return self._makemkv_unusable(job_id, path, exc)

        # Measured off the disk, here, before anything moves the image: it is
        # what the saving is counted against at the end. The row is a snapshot
        # and can predate any size being recorded — a watch-folder arrival
        # inserts one with none — and a saving reckoned from that is minus the
        # whole film. Live, 14 of the first 22 conversions were arrivals, and
        # between them they took 594 GB off the header's total.
        size = _size_of(path) or file_row.get("size") or (info.size if info else 0)
        # A stream copy of one title is smaller than the image it came out of,
        # but the extras are extra, and for a moment both the image and its
        # replacement exist. Ask for the image's size again on top.
        if size and not transcode.free_space_ok(path, size, margin=2.2):
            msg = ("not enough free space to convert this image and keep the "
                   "original until the result is verified")
            self._set_job(job_id, "failed", 0, msg, error=msg)
            db.log("convert_no_space", "warn", path, msg)
            return {"action": "flag", "ok": False, "message": msg}

        cancel = cancel or threading.Event()
        self._cancel[path] = cancel
        work = Path(path).with_name(f"{Path(path).stem}{transcode.TEMP_MARKER}convert")
        try:
            return self._convert_inner(job_id, file_row, info, decision, s,
                                       work, cancel, version, size, measured)
        finally:
            self._cancel.pop(path, None)
            shutil.rmtree(work, ignore_errors=True)

    def _convert_inner(self, job_id: int, file_row: dict[str, Any],
                       info: MediaInfo | None, decision: Decision,
                       s: Settings, work: Path, cancel: threading.Event,
                       version: str, image_size: int,
                       measured: tuple[int, float]) -> dict[str, Any]:
        path = file_row["path"]
        cfg = s.makemkv
        expected = float(file_row.get("expected_runtime") or 0)

        set_task(f"remediate:{path}", kind="analysing", path=path, progress=-1,
                 detail="asking MakeMKV what is on the disc")
        self._set_job(job_id, "running", 0.0, "reading the disc structure")
        unreadable = None
        try:
            # Not `timeout_hours`: that budget belongs to the copy. Reading
            # the structure of a disc is minutes at worst, and a hung one
            # should not hold the worker for an evening.
            found = makemkv.titles(path, cfg.command, cfg.min_title_seconds,
                                   timeout=INFO_TIMEOUT_SECONDS)
        except makemkv.Unavailable as exc:
            return self._makemkv_unusable(job_id, path, exc)
        except makemkv.MakeMKVError as exc:
            found, unreadable = [], f"MakeMKV cannot read this image: {exc}"

        # Nothing is decided from what MakeMKV read until the image is known
        # to be the one it read: both verdicts below are permanent, and the
        # copy after them is hours.
        gone = self._convert_superseded(job_id, file_row, measured, decision)
        if gone is not None:
            return gone
        if unreadable is not None:
            return self._skip_convert(job_id, file_row, unreadable)

        # The disc's own measured duration is the better cross-check when there
        # is one — `disc.stream_duration` agreed with libbluray to within 0.3s
        # on a real disc — and the *arr's nominal runtime is the fallback.
        reference = info.duration if info and info.duration > 0 else expected
        selection = makemkv.select(
            found, reference, cfg.duration_tolerance_pct,
            cfg.extras_min_seconds, cfg.max_extras, budget=image_size)
        if selection.main is None:
            why = selection.rejected[-1][1] if selection.rejected else "no usable title"
            return self._skip_convert(job_id, file_row,
                                      f"no title to convert: {why}")

        main = selection.main
        extras = selection.extras if cfg.extras == "extras_folder" else []
        db.log("convert_selected", "info", path, {
            "makemkv": version, "titles": len(found),
            "main": {"index": main.index, "seconds": round(main.seconds),
                     "chapters": main.chapters},
            "extras": [{"index": t.index, "seconds": round(t.seconds)}
                       for t in extras],
            "rejected": [{"index": t.index, "why": why}
                         for t, why in selection.rejected],
        })

        set_task(f"remediate:{path}", kind="converting", path=path,
                 progress=0.0, detail=f"title {main.index}")
        self._set_job(job_id, "running", 0.0, "copying the feature")

        def on_progress(frac: float) -> None:
            set_task(f"remediate:{path}", progress=frac)
            db.ex("UPDATE jobs SET progress=? WHERE id=?", (frac, job_id))

        reason = None
        try:
            produced = makemkv.rip(path, main, str(work / "main"), cfg.command,
                                   cfg.min_title_seconds,
                                   timeout=cfg.timeout_hours * 3600,
                                   on_progress=on_progress, cancel=cancel)
        except makemkv.Unavailable as exc:
            # Ahead of the clause below, which counts the one attempt a disc
            # gets: a key lapsing mid-copy, or a makemkvcon that crashed, is
            # not the disc's fault (invariant 20).
            return self._makemkv_unusable(job_id, path, exc)
        except makemkv.MakeMKVError as exc:
            if cancel.is_set():
                # A user cancel says nothing about the disc, exactly as it does
                # not for a transcode.
                self._set_job(job_id, "cancelled", 0, "cancelled")
                return {"action": "convert", "ok": False, "message": "cancelled"}
            produced, reason = "", f"MakeMKV could not copy the feature: {exc}"

        # Whatever the copy made of it, if the image it read is not the one on
        # disk now — an *arr imported over it, hours in — the result says
        # nothing about either, and one failure writes a disc off for good.
        gone = self._convert_superseded(job_id, file_row, measured, decision,
                                        produced or None)
        if gone is not None:
            return gone

        if reason is not None:
            self._set_job(job_id, "failed", 0, reason, error=reason)
            if transcode.out_of_space(reason):
                # About the disk, not the disc — invariant 20's reasoning.
                return {**self._out_of_space(path, "convert", reason),
                        "action": "convert"}
            db.log("convert_failed", "error", path, {
                "reason": reason,
                "attempts": self._count_convert_attempt(path, file_row)})
            return {"action": "convert", "ok": False, "message": reason}

        bad = self._verify_conversion(produced, info, expected, main.seconds,
                                      s, cfg)
        if bad is not None:
            Path(produced).unlink(missing_ok=True)
            db.log("convert_output_bad", "error", path, {
                "reason": bad,
                "attempts": self._count_convert_attempt(path, file_row)})
            self._set_job(job_id, "failed", 0, bad, error=bad)
            return {"action": "convert", "ok": False, "message": bad}

        # Extras are ripped after the feature has been verified, so a disc that
        # was never going to work does not spend an hour on its trailers first.
        saved_extras = self._rip_extras(job_id, path, extras, work, cfg, cancel)

        # The last look before the one step that cannot be undone. The
        # extras sit in the work directory, which `_convert` removes.
        gone = self._convert_superseded(job_id, file_row, measured, decision,
                                        produced)
        if gone is not None:
            return gone
        try:
            recycled = None
            if not cfg.keep_disc_image:
                recycled = recycle.store(
                    path, f"converted to Matroska ({main.seconds / 60:.0f} min "
                          f"feature, {len(saved_extras)} extras)",
                    s.policy.recycle_bin_path, s.policy.recycle_bin_days,
                    _max_bin_bytes(s))
        except OSError as exc:
            Path(produced).unlink(missing_ok=True)
            msg = f"could not recycle the image: {exc}"
            self._set_job(job_id, "failed", 0, msg, error=msg)
            return {"action": "convert", "ok": False, "message": msg}

        try:
            final = transcode.replace(path, produced)
        except OSError as exc:
            self._restore_original(path, recycled)
            msg = f"the converted file disappeared before the swap: {exc}"
            self._set_job(job_id, "failed", 0, msg, error=msg)
            return {"action": "convert", "ok": False, "message": msg}

        placed = self._place_extras(path, saved_extras)

        self._move_db_row(path, final)
        db.ex("UPDATE files SET converted=?, converted_from=?, "
              "convert_skipped=NULL WHERE path=?", (time.time(), path, final))
        self._notify_arr_rescan(file_row)
        self._notify_emby(path, final)
        # The result is an ordinary Matroska file now, so re-checking it is
        # what puts it in front of the compat and shrink paths on their own
        # terms — including, for most discs, a shrink to HEVC that could not
        # have been measured while it was an image.
        self._recheck_replacement(final, file_row, already_shrunk=False)

        # The honest saving is the image against *everything* that replaced it:
        # counting the feature alone while the extras sit beside it would
        # report space that was never reclaimed. Keeping the image means
        # nothing was reclaimed at all, so there is nothing to count.
        saved = replaced = 0
        if not cfg.keep_disc_image:
            replaced = _size_of(final) + sum(_size_of(p) for p in placed)
            saved = image_size - replaced
        if saved < 0:
            # A conversion credits what it reclaims and never debits the total.
            # A negative figure is a measurement gone wrong, or extras that
            # repeat one another — a "play all" title beside its parts, two
            # playlists of one featurette — which made four live discs come out
            # larger than their image. `makemkv.select` now refuses both and
            # holds the extras inside the image's size, but on MakeMKV's
            # estimate; this is the measured check behind it, and neither
            # cause is a saving to subtract.
            db.log("convert_output_larger", "warn", final, {
                "from": path, "image": image_size, "replaced": replaced})
            saved = 0
        db.bump("discs_converted")
        db.bump("bytes_saved", saved)

        summary = (f"converted to {Path(final).name}: "
                   f"{main.seconds / 60:.0f} min, {main.chapters} chapters"
                   + (f", {len(placed)} extras" if placed else ""))
        self._set_job(job_id, "done", 1.0, summary)
        db.log("convert_done", "info", final, {
            "from": path, "extras": len(placed), "kept_image": cfg.keep_disc_image,
            "seconds": round(main.seconds), "chapters": main.chapters,
            "image": image_size, "replaced": replaced, "saved": saved,
        })
        return {"action": "convert", "ok": True, "path": final,
                "message": summary}

    def _verify_conversion(self, dst: str, info: MediaInfo | None,
                           expected: float, promised: float, s: Settings,
                           cfg: Any) -> str | None:
        """Returns a failure reason, or None when the conversion is good.

        Not `_verify_output`: that compares against a `MediaInfo` for the
        source, and for the five images libudfread refuses there is no such
        thing — those are exactly the discs worth handing to MakeMKV.

        So there are three references, and the important one is free.
        ``promised`` is the length MakeMKV said the title was, moments before
        it wrote the file, and comparing the two needs nothing to have been
        readable: a copy that stops early is a file that does not match what
        the tool that made it said it would be.

        The disc's own measured duration is the second, and it is the length
        of its largest stream — a floor for the feature, not its length. The
        feature is the longest title, and no stream on the disc is longer
        than that, so a copy shorter than the largest stream is the wrong
        title or a damaged image. A copy that matches it is the best
        cross-check there is. A copy *longer* than it is a disc that builds
        the feature out of segments, where the largest stream is a piece of
        the film: Pitch Black (2000), live on 2026-10-21, measured 56 min,
        and the 112-minute director's cut MakeMKV copied was thrown away as
        the wrong title — for good, one attempt being all a disc gets.
        Riddick (2013) the same, 127 min against 95; ten more discs in the
        library measured as little as a seventh of their film.

        So past the floor, ``expected`` — the *arr's nominal runtime — is the
        third, with the wide tolerance, because a nominal runtime includes ad
        breaks the file never had. With neither, ``promised`` stands alone,
        as it does for a disc nothing could measure.
        """
        try:
            out = probe(dst, s.ffprobe_path)
        except ProbeError as exc:
            return f"the converted file is unprobeable: {exc}"
        if out.video is None:
            return "the converted file has no video stream"
        if not out.audio:
            return "the converted file has no audio"
        if promised > 0:
            drift = abs(out.duration - promised) / promised
            if drift > cfg.output_tolerance_pct / 100:
                return (f"the converted file is {out.duration / 60:.0f} min "
                        f"against an expected {promised / 60:.0f} min — "
                        "the copy stopped early")
        floor = info.duration if info is not None and info.duration > 0 else 0.0
        if floor > 0:
            tolerance = cfg.output_tolerance_pct / 100
            if out.duration < floor * (1 - tolerance):
                return (f"the converted file is {out.duration / 60:.0f} min, "
                        f"shorter than the {floor / 60:.0f} min longest stream "
                        "on the disc — the wrong title, or a damaged image")
            if out.duration <= floor * (1 + tolerance):
                return None
        if expected > 0:
            drift = abs(out.duration - expected) / expected
            if drift > cfg.duration_tolerance_pct / 100:
                return (f"the converted file is {out.duration / 60:.0f} min "
                        f"against an expected {expected / 60:.0f} min — "
                        "the wrong title")
        return None

    def _rip_extras(self, job_id: int, path: str, extras: list[Any],
                    work: Path, cfg: Any,
                    cancel: threading.Event) -> list[tuple[Any, str]]:
        """Copy the bonus features out. A failure here is never fatal.

        The feature is already verified by this point, and losing a deleted
        scene is not a reason to leave a 40 GB image in place.
        """
        saved: list[tuple[Any, str]] = []
        for n, title in enumerate(extras, start=1):
            if cancel.is_set():
                break
            set_task(f"remediate:{path}", kind="converting", path=path,
                     progress=-1, detail=f"extra {n} of {len(extras)}")
            db.ex("UPDATE jobs SET message=? WHERE id=?",
                  (f"copying extra {n} of {len(extras)}", job_id))
            try:
                out = makemkv.rip(path, title, str(work / f"extra{n}"),
                                  cfg.command, cfg.min_title_seconds,
                                  timeout=cfg.timeout_hours * 3600,
                                  cancel=cancel)
            except makemkv.MakeMKVError as exc:
                db.log("convert_extra_failed", "warn", path,
                       {"title": title.index, "error": str(exc)})
                continue
            saved.append((title, out))
        return saved

    def _place_extras(self, source: str, saved: list[tuple[Any, str]]) -> list[str]:
        """Move the bonus features into the `extras/` folder Emby reads.

        Named by length rather than by MakeMKV's title name, which is the
        volume label and the same for all of them. Nothing here tries to sort
        them into `deleted-scenes` and `interviews`: the disc does not say
        which is which, and a wrong guess is worse than no guess.
        """
        folder = Path(source).parent / "extras"
        placed: list[str] = []
        for n, (title, temp) in enumerate(saved, start=1):
            try:
                folder.mkdir(parents=True, exist_ok=True)
                dest = folder / f"Extra {n:02d} ({title.seconds / 60:.0f} min).mkv"
                shutil.move(temp, dest)
                placed.append(str(dest))
            except OSError as exc:
                db.log("convert_extra_unplaced", "warn", source,
                       {"title": title.index, "error": str(exc)})
        return placed

    def _makemkv_unusable(self, job_id: int, path: str,
                          exc: Exception) -> dict[str, Any]:
        """The installation failed, not the disc: nothing is recorded on the row."""
        msg = f"MakeMKV is not usable: {exc}"
        self._set_job(job_id, "failed", 0, msg, error=msg)
        db.log("makemkv_unavailable", "error", path, msg)
        return {"action": "flag", "ok": False, "message": msg}

    @staticmethod
    def convert_refused(file_row: dict[str, Any],
                        force: bool = False) -> str | None:
        """Why this disc will not be converted, ever, or None.

        Split out from `_convert` for the reason `research_blocked` is: the
        scan has to ask *before* spending one of its capped slots. `decide`
        cannot see the file's row, so it keeps deciding `convert` for a disc
        that is already done or written off, and the scan orders the backlog
        biggest first — so the same written-off discs head it every night.
        Live, 2026-10-08 to 10-12: two discs that had each failed once took
        both of the pass's two slots on every scan, and nothing behind them
        was converted for five days.

        ``force`` (the UI asking for this disc specifically) reopens a disc
        that was skipped or failed, because whatever stopped it may since have
        been fixed. It never reopens one marked converted: the row moved with
        the conversion, so it now describes the Matroska file that came out.
        """
        if file_row.get("converted"):
            return "already converted"
        if force:
            return None
        if file_row.get("convert_skipped"):
            return f"already assessed and left alone: {file_row['convert_skipped']}"
        if (file_row.get("convert_attempts") or 0) >= MAX_CONVERT_ATTEMPTS:
            return "a previous conversion of this disc failed — not trying again"
        return None

    def _convert_superseded(self, job_id: int, file_row: dict[str, Any],
                            measured: tuple[int, float], decision: Decision,
                            dst: str | None = None) -> dict[str, Any] | None:
        """`_stand_down` for a conversion whose disc is no longer the one this
        job measured, or which another job has dealt with since.

        The row first, because the image need not change for that to be true.
        With `keep_disc_image` on, a conversion leaves the image exactly as it
        was and moves the row to the Matroska file, so a second job holding
        the old row would copy the whole disc out again, swap it over the
        first job's output and count the disc twice. ``converted > mtime``
        makes that "converted from *this* image": a new image later put where
        a converted one used to be is a different disc. Then
        `convert_refused` on the row as it is now, for a disc another job has
        written off or failed meanwhile. Then the image itself.
        """
        path = file_row["path"]
        size, mtime = measured
        moved = db.q1("SELECT path FROM files WHERE converted_from=? "
                      "AND converted > ? LIMIT 1", (path, mtime))
        row = db.q1("SELECT converted, convert_skipped, convert_attempts "
                    "FROM files WHERE path=?", (path,))
        refused = (self.convert_refused({k: row[k] for k in row.keys()},
                                        force=decision.force)
                   if row is not None else None)
        if moved is not None:
            reason = ("another job has converted it since, to "
                      f"{Path(moved['path']).name}")
        elif refused is not None:
            reason = f"another job has been at it since ({refused})"
        else:
            reason = self._changed(path, size, mtime)
        return self._stand_down(job_id, "convert", path, reason, size, dst)

    def _skip_convert(self, job_id: int, file_row: dict[str, Any],
                      reason: str) -> dict[str, Any]:
        """Record, permanently, that this image is not worth converting."""
        path = file_row["path"]
        db.ex("UPDATE files SET convert_skipped=? WHERE path=?", (reason, path))
        db.log("convert_skipped", "info", path, reason)
        self._set_job(job_id, "done", 1.0, reason)
        return {"action": "flag", "ok": True, "message": reason}

    def _count_convert_attempt(self, path: str, file_row: dict[str, Any]) -> int:
        attempts = (file_row.get("convert_attempts") or 0) + 1
        file_row["convert_attempts"] = attempts
        db.ex("UPDATE files SET convert_attempts=? WHERE path=?", (attempts, path))
        return attempts

    # -- re-search --------------------------------------------------------

    def research_blocked(self, file_row: dict[str, Any]) -> str | None:
        """Why this file should not be re-searched right now, or None.

        Split out from `_research` because the scan has to answer the same
        question *before* spending one of its capped slots: a file in its
        cooldown that consumed a slot would mean the cap walks nowhere, and
        the backlog this exists to drain would never move.
        """
        s = self._settings()
        if not file_row.get("arr_parent_id"):
            return "no Sonarr or Radarr entry owns this file"
        last = file_row.get("last_research")
        if last:
            days = (time.time() - float(last)) / 86400
            if days < s.policy.research_after_days:
                return (f"asked {days:.0f} days ago; waiting "
                        f"{s.policy.research_after_days} between attempts")
        return None

    def _research(self, job_id: int, file_row: dict[str, Any],
                  reason: str) -> dict[str, Any]:
        """Ask the *arr for a better release. Touch nothing on disk.

        There is deliberately no delete, no recycle and no blocklist here, and
        that is the whole difference between this and `_redownload`. The *arr
        downloads the replacement, imports it, and removes the old file itself
        — on a successful import and not before — so a grab that never
        completes leaves what is already on disk exactly where it is. Doing
        the delete ourselves first, the way a redownload does, would turn
        "this file could be better" into "this file is gone and something
        might replace it", which is not a trade anyone asked for on a file
        that plays perfectly well.
        """
        path = file_row["path"]
        blocked = self.research_blocked(file_row)
        if blocked is not None:
            self._set_job(job_id, "done", 1.0, blocked)
            return {"action": "research", "ok": True, "message": blocked}

        client = self._arr_for(file_row)
        if client is None:
            message = "no *arr configured for this file"
            self._set_job(job_id, "done", 1.0, message)
            return {"action": "research", "ok": True, "message": message}

        parent = int(file_row["arr_parent_id"])
        # `replace.episode_ids`, not the field as it stands: the UI's forced
        # actions, its re-check and the watch folder hand over the row straight
        # off SQLite, where the ids are still a JSON string, and `int("[")` failed
        # every Sonarr file asked for by hand (2026-12-17).
        episode_ids = replace.episode_ids(file_row)

        # Ask the profile first. A search the profile forbids is a query to
        # every indexer that cannot possibly end in a grab, and the *arr says
        # nothing about having refused — so this is the only place the reason
        # can be recorded where anyone will see it.
        refusal = client.upgrade_blocked(parent)
        if refusal is not None:
            db.ex("UPDATE files SET last_research=? WHERE path=?",
                  (time.time(), path))
            db.log("research_blocked", "info", path, {"reason": refusal})
            self._set_job(job_id, "done", 1.0, refusal)
            return {"action": "research", "ok": True, "message": refusal}

        try:
            client.search(parent, episode_ids)
        except ArrError as exc:
            db.log("arr_search_failed", "error", path, str(exc))
            self._set_job(job_id, "failed", 0, str(exc), error=str(exc))
            return {"action": "research", "ok": False,
                    "message": f"search failed: {exc}"}

        # The cooldown starts when we asked, not when something arrives — the
        # point of it is to rate-limit *us*, and a search that finds nothing
        # is the case it most needs to cover.
        now = time.time()
        db.ex("UPDATE files SET last_research=?, "
              "research_attempts=COALESCE(research_attempts,0)+1 WHERE path=?",
              (now, path))
        db.bump("researches")
        message = f"asked {client.flavour} to look for a better release"
        db.log("research", "info", path, {"reason": reason})
        self._set_job(job_id, "done", 1.0, message)
        return {"action": "research", "ok": True, "message": message}

    # -- replace ----------------------------------------------------------

    def replace_blocked(self, file_row: dict[str, Any]) -> str | None:
        """`replace.blocked`, for the scan to ask before it spends a slot."""
        return replace.blocked(file_row, self._settings())

    def _replace(self, job_id: int, file_row: dict[str, Any],
                 info: MediaInfo | None,
                 result: CheckResult | None = None) -> dict[str, Any]:
        """Grab a better release for a heavily re-encoded file. Keep the file.

        The grab is all that happens here. What follows — checking the
        download, having the *arr import it, or throwing it back — happens on
        the queue worker's pass (`replace.advance`), because a download takes
        minutes to days and the scan cannot wait on it. Invariant 30.

        A file whose colour is baked in is replaced for its colour, not its
        bitrate (invariant 32), and `replace.start` judges the releases that
        way. Read off the check, not the decision, so that the UI's Replace
        button, whose decision carries no findings, does the same.
        """
        client = self._arr_for(file_row)
        if client is None:
            message = "no *arr configured for this file"
            self._set_job(job_id, "done", 1.0, message)
            return {"action": "replace", "ok": True, "message": message}
        colour = result is not None and any(
            f.code == colour_checks.BAKED for f in result.findings)
        out = replace.start(file_row, info, client, self._settings(),
                            colour=colour)
        self._set_job(job_id, "done" if out["ok"] else "failed",
                      1.0 if out["ok"] else 0, out["message"],
                      error=None if out["ok"] else out["message"])
        return {"action": "replace", **out}

    # -- redownload -------------------------------------------------------

    def _redownload(self, job_id: int, file_row: dict[str, Any],
                    reason: str) -> dict[str, Any]:
        self._set_job(job_id, "running", 0.0, reason)
        out = self._redownload_row(file_row, reason)
        self._set_job(job_id, "done" if out["ok"] else "failed",
                      1.0 if out["ok"] else 0.0, out["message"],
                      error=None if out["ok"] else out["message"])
        return out

    def _redownload_row(self, file_row: dict[str, Any], reason: str) -> dict[str, Any]:
        """Delete the file and ask the *arr for a replacement.

        Deleting through the *arr is what keeps its database honest; we only
        fall back to the recycle bin directly when no *arr owns the file.
        """
        s = self._settings()
        path = file_row["path"]
        client = self._arr_for(file_row)
        arr_id = file_row.get("arr_id")
        parent = file_row.get("arr_parent_id")
        episode_ids = replace.episode_ids(file_row) or None  # see `_research`

        steps: list[str] = []

        # Take our own copy first: the *arr's delete is permanent as far as we
        # are concerned, and the whole point of automatic action is that it is
        # reversible.
        recycled = None
        if s.policy.recycle_bin_days > 0 and os.path.exists(path):
            try:
                recycled = recycle.store(path, f"redownload: {reason}",
                                         s.policy.recycle_bin_path,
                                         s.policy.recycle_bin_days,
                                         _max_bin_bytes(s))
                steps.append("moved to recycle bin")
            except OSError as exc:
                return {"action": "redownload", "ok": False,
                        "message": f"could not recycle the file: {exc}"}

        if client is not None and arr_id:
            try:
                # The file may already be gone (we recycled it); the *arr's
                # delete then just clears its own record, which is what we want.
                client.delete_file(int(arr_id))
                steps.append(f"removed from {client.flavour}")
            except ArrError as exc:
                db.log("arr_delete_failed", "error", path, str(exc))
                steps.append(f"{client.flavour} delete failed: {exc}")
        elif recycled is None and os.path.exists(path):
            # No *arr and no recycle bin: unlink, because a broken file left in
            # place is what the user asked us to remove.
            try:
                os.unlink(path)
                steps.append("deleted from disk")
            except OSError as exc:
                return {"action": "redownload", "ok": False,
                        "message": f"could not delete: {exc}"}

        if client is not None and parent:
            blocklisted = False
            if s.policy.blocklist_on_redownload:
                try:
                    blocklisted = client.blocklist_last_grab(
                        int(parent), [int(e) for e in episode_ids or []])
                    if blocklisted:
                        steps.append("release blocklisted, search queued")
                except ArrError as exc:
                    db.log("arr_blocklist_failed", "warn", path, str(exc))
            if not blocklisted:
                # No grab in history, or blocklisting failed — search anyway,
                # otherwise the episode simply stays missing.
                try:
                    client.search(int(parent), [int(e) for e in episode_ids or []])
                    steps.append("search triggered")
                except ArrError as exc:
                    db.log("arr_search_failed", "error", path, str(exc))
                    steps.append(f"search failed: {exc}")

        # Two counters, not one. Every redownload removes a file, but a file
        # no *arr owns is removed without anything being asked to replace it —
        # and a header that reported those as re-searches would be claiming a
        # replacement is on its way when none is.
        if recycled is not None or "deleted from disk" in steps:
            db.bump("files_deleted")
        if any(step.startswith(("release blocklisted", "search triggered"))
               for step in steps):
            db.bump("redownloads")

        # The replacement the *arr fetches is a different file; it deserves a
        # fresh set of fix attempts.
        db.ex("UPDATE files SET status='missing', last_checked=?, fix_attempts=0 "
              "WHERE path=?", (time.time(), path))
        message = "; ".join(steps) or "nothing to do"
        db.log("redownload", "warn", path, {"reason": reason, "steps": steps})
        return {"action": "redownload", "ok": True, "message": message,
                "recycled": recycled}

    def _arr_for(self, file_row: dict[str, Any]) -> ArrClient | None:
        s = self._settings()
        source = file_row.get("source")
        if source == "sonarr" and s.sonarr.enabled:
            return ArrClient(s.sonarr, "sonarr")
        if source == "radarr" and s.radarr.enabled:
            return ArrClient(s.radarr, "radarr")
        return None
