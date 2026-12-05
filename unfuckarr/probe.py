"""ffprobe / ffmpeg inspection.

Everything here shells out; nothing links libav. That keeps the container to a
distro ffmpeg and makes the failure modes legible in the activity log.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import disc as disc_mod

# ffmpeg writes decode complaints to stderr with these markers. Matching on the
# text is unpleasant but it is the only signal a decode-only pass produces.
DECODE_ERROR_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in (
        r"\berror\b.*\b(decod|while|reading|submitting)",
        r"invalid data found when processing input",
        r"could not find codec parameters",
        r"non-existing (pps|sps)",
        r"\bcorrupt\b",
        r"missing picture in access unit",
        r"co located pocs unavailable",
        r"concealing \d+ dc, \d+ ac",
        r"error splitting the input into nal units",
        r"moov atom not found",
        r"invalid nal unit size",
        r"truncat",
    )
]


class ProbeError(RuntimeError):
    """ffprobe could not read the file at all."""


class DiscUnreadable(ProbeError):
    """A disc image this build has no way to open.

    Deliberately its own exception. "I cannot read this" and "this is broken"
    are different sentences, and conflating them is what put three 42 GB disc
    images in the recycle bin.
    """


@dataclass
class Stream:
    index: int
    codec_type: str
    codec_name: str = ""
    profile: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    bit_depth: int = 8
    fps: float = 0.0
    channels: int = 0
    channel_layout: str = ""
    language: str = ""
    title: str = ""
    is_default: bool = False
    is_forced: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_image_subtitle(self) -> bool:
        return self.codec_name in ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub")


@dataclass
class MediaInfo:
    path: str
    # What to hand ffmpeg. The same as ``path`` for ordinary files, and
    # something like ``bluray:/media/Film/Film.iso`` for a disc image, which
    # ffmpeg cannot open by filename. Everything that shells out uses this;
    # everything that touches the filesystem uses ``path``.
    input_url: str = ""
    disc_kind: str = ""
    container: str = ""
    format_name: str = ""
    duration: float = 0.0
    size: int = 0
    # When the file had this mtime, it had these streams. 0 when unknown. A
    # job that waits — on the transcode slot, or behind minutes of quality
    # search — compares it, and `size`, against the file before it acts, so
    # that it never acts on a file that changed under it.
    mtime: float = 0.0
    bitrate: int = 0
    streams: list[Stream] = field(default_factory=list)
    faststart: bool | None = None  # None when the question does not apply
    # Dolby Vision RPU found in the first frame of a stream whose container
    # has no Dolby Vision record. None when nobody looked — it is only asked
    # of a stream that could be one (`_could_hide_dovi`).
    dovi_in_stream: bool | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def video(self) -> Stream | None:
        # The first video stream that is not an embedded cover image.
        for s in self.streams:
            if s.codec_type == "video" and s.codec_name not in ("mjpeg", "png", "bmp", "gif"):
                return s
        return None

    @property
    def audio(self) -> list[Stream]:
        return [s for s in self.streams if s.codec_type == "audio"]

    @property
    def subtitles(self) -> list[Stream]:
        return [s for s in self.streams if s.codec_type == "subtitle"]

    @property
    def is_hdr(self) -> bool:
        """HDR10, HDR10+, Dolby Vision or HLG.

        Read off the colour metadata rather than the codec: HDR is a property
        of the transfer function, and an HEVC file is as likely to be SDR as
        not. This matters because a re-encode that drops the metadata produces
        a file that still plays and looks grey and washed out — a failure
        nothing reports.
        """
        v = self.video
        if v is None:
            return False
        transfer = (v.raw.get("color_transfer") or "").lower()
        primaries = (v.raw.get("color_primaries") or "").lower()
        if transfer in ("smpte2084", "arib-std-b67"):
            return True
        if primaries == "bt2020" and transfer.startswith("bt2020"):
            return True
        if self.dovi_in_stream:
            return True
        # "DOVI configuration record" is what ffprobe calls the stream-level
        # Dolby Vision record. It matters more than the other names here: a
        # profile 5 stream carries no transfer, primaries or matrix at all, so
        # this record is the *only* sign that it is HDR. Matching "dolby
        # vision" alone missed every one of them and let the shrink re-encode
        # them as SDR, which bakes the purple-and-green cast into the picture.
        return any((sd.get("side_data_type") or "").lower().startswith(
            ("mastering display", "content light level", "dolby vision", "dovi"))
            for sd in v.raw.get("side_data_list") or [])

    @property
    def dovi(self) -> dict[str, Any] | None:
        """The video stream's Dolby Vision configuration record, or None."""
        v = self.video
        if v is None:
            return None
        for sd in v.raw.get("side_data_list") or []:
            kind = (sd.get("side_data_type") or "").lower()
            if kind.startswith(("dovi configuration", "dolby vision configuration")):
                return sd
        return None

    @property
    def dovi_without_fallback(self) -> bool:
        """Dolby Vision whose base layer is neither HDR10, SDR nor HLG.

        Profile 5 is the common case: the base layer is coded in Dolby's own
        IPTPQc2 colour space rather than Y'CbCr, and it is only correct after
        the RPU's reshaping is applied. A player — or an ffmpeg — that does
        not do that reads the IPT planes as if they were Y'CbCr and shows the
        picture purple and green. Streaming WEB-DLs are usually profile 5;
        profile 8.1 (HDR10 underneath) and 7 (Blu-ray, HDR10 underneath)
        degrade to plain HDR10 instead.

        ``dv_bl_signal_compatibility_id`` 0 means "no compatible base layer";
        1, 2, 4 and 6 name HDR10, SDR, HLG and Blu-ray HDR10. It is trusted
        over the profile when both are present but only when the base layer
        itself has no colour description, because a profile-8 stream that
        mislabels its compatibility but carries proper PQ tags still plays
        as HDR10 everywhere.

        A stream with the RPU in its frames and no record at all
        (`dovi_in_stream`) counts too: nothing tells a player it is Dolby
        Vision, so even a Dolby Vision client shows the base layer raw.
        """
        v = self.video
        transfer = ((v.raw.get("color_transfer") if v else None) or "").lower()
        untagged = transfer in ("", "unknown")
        d = self.dovi
        if not d:
            return bool(self.dovi_in_stream) and untagged
        if _to_int(d.get("dv_profile")) == 5:
            return True
        compat = d.get("dv_bl_signal_compatibility_id")
        if compat is None or _to_int(compat) != 0:
            return False
        return untagged

    @property
    def source(self) -> str:
        return self.input_url or self.path

    @property
    def is_disc(self) -> bool:
        return bool(self.disc_kind)

    def summary(self) -> dict[str, Any]:
        """Compact form stored in the DB and rendered in the UI."""
        v = self.video
        return {
            "container": self.container,
            "disc": self.disc_kind or None,
            "duration": round(self.duration, 2),
            "size": self.size,
            "bitrate": self.bitrate,
            "video": {
                "codec": v.codec_name, "profile": v.profile,
                "width": v.width, "height": v.height,
                "pix_fmt": v.pix_fmt, "bit_depth": v.bit_depth,
                "fps": round(v.fps, 3),
                "hdr": self.is_hdr,
                "dovi_profile": _to_int(self.dovi.get("dv_profile")) if self.dovi else None,
                "colour": {k: v.raw.get(k) for k in (
                    "color_space", "color_transfer", "color_primaries", "color_range")},
            } if v else None,
            "audio": [
                {"codec": a.codec_name, "channels": a.channels,
                 "language": a.language, "default": a.is_default}
                for a in self.audio
            ],
            "subtitles": [
                {"codec": s.codec_name, "language": s.language,
                 "forced": s.is_forced, "image": s.is_image_subtitle}
                for s in self.subtitles
            ],
            "faststart": self.faststart,
        }


def _to_float(value: Any) -> float:
    """Parse ffprobe rationals ("24000/1001") and plain numbers."""
    if value in (None, "", "N/A", "0/0"):
        return 0.0
    try:
        if isinstance(value, str) and "/" in value:
            num, _, den = value.partition("/")
            d = float(den)
            return float(num) / d if d else 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _bit_depth(s: dict[str, Any]) -> int:
    depth = _to_int(s.get("bits_per_raw_sample"))
    if depth:
        return depth
    pix = s.get("pix_fmt", "")
    for n in (16, 14, 12, 10):
        if f"{n}le" in pix or f"{n}be" in pix or f"p{n}" in pix:
            return n
    return 8


def _parse_stream(s: dict[str, Any]) -> Stream:
    tags = {k.lower(): v for k, v in (s.get("tags") or {}).items()}
    disp = s.get("disposition") or {}
    fps = _to_float(s.get("avg_frame_rate")) or _to_float(s.get("r_frame_rate"))
    return Stream(
        index=_to_int(s.get("index")),
        codec_type=s.get("codec_type", ""),
        codec_name=(s.get("codec_name") or "").lower(),
        profile=s.get("profile") or "",
        width=_to_int(s.get("width")),
        height=_to_int(s.get("height")),
        pix_fmt=s.get("pix_fmt") or "",
        bit_depth=_bit_depth(s),
        fps=fps,
        channels=_to_int(s.get("channels")),
        channel_layout=s.get("channel_layout") or "",
        language=(tags.get("language") or "").lower(),
        title=tags.get("title") or "",
        is_default=bool(disp.get("default")),
        is_forced=bool(disp.get("forced")),
        raw=s,
    )


def probe(path: str | Path, ffprobe: str = "ffprobe", timeout: int = 120,
          ffmpeg: str = "ffmpeg") -> MediaInfo:
    """Read container and stream metadata. Raises ProbeError if unreadable."""
    path = str(path)
    # Before ffprobe runs, not after: a file that changes while it is being
    # read then carries an mtime older than the file, and reads as changed.
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = 0.0
    url, disc_kind = path, ""
    found_disc = None
    if disc_mod.is_disc_image(path):
        # ffprobe handed a disc image by filename says "Invalid data found",
        # which reads exactly like a corrupt file and is not one. The protocol
        # list is ffmpeg's, not ffprobe's, but they are the same build.
        try:
            url, found_disc = disc_mod.input_url(path, ffmpeg=ffmpeg)
            disc_kind = found_disc.kind
        except disc_mod.DiscError as exc:
            raise DiscUnreadable(str(exc)) from None
    cmd = [
        ffprobe, "-v", "error", "-hide_banner",
        "-print_format", "json",
        "-show_format", "-show_streams",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ProbeError(f"ffprobe not found at {ffprobe!r}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"ffprobe timed out after {timeout}s") from exc

    if proc.returncode != 0 or not proc.stdout.strip():
        noise = [ln for ln in (proc.stderr or "").splitlines()
                 if ln.strip() and not disc_mod.is_noise(ln)]
        message = " ".join(noise) or "ffprobe produced no output"
        if disc_kind:
            raise DiscUnreadable(message.strip()[:500])
        raise ProbeError(message.strip()[:500])

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ProbeError(f"ffprobe returned unparseable JSON: {exc}") from exc

    fmt = data.get("format") or {}
    streams = [_parse_stream(s) for s in data.get("streams") or []]
    format_name = fmt.get("format_name", "")
    size = _to_int(fmt.get("size"))
    if disc_kind:
        # ffprobe reports the size of the *playlist* it selected, not the
        # image. The image is what gets replaced and what the saving is
        # measured against, so the file on disk is the number that matters.
        try:
            size = os.path.getsize(path)
        except OSError:
            pass
    info = MediaInfo(
        path=path,
        input_url=url,
        disc_kind=disc_kind,
        format_name=format_name,
        container=disc_kind or _container_from(path, format_name),
        duration=_to_float(fmt.get("duration")),
        size=size,
        mtime=mtime,
        bitrate=_to_int(fmt.get("bit_rate")),
        streams=streams,
        raw=data,
    )
    if not disc_kind and info.container in ("mp4", "m4v", "mov"):
        info.faststart = check_faststart(path)
    if _could_hide_dovi(info):
        info.dovi_in_stream = dovi_rpu_in_first_frame(url, ffprobe=ffprobe)

    if disc_kind and found_disc is not None and found_disc.runs:
        # A raw MPEG-TS read through `subfile` reports a duration that is
        # simply wrong — 117 seconds for a 137-minute film, measured. That
        # number decides whether the integrity check calls a file truncated,
        # so a disc read this way must have it measured properly rather than
        # taken on trust.
        measured = disc_mod.stream_duration(path, found_disc.runs, ffprobe)
        if measured > 0:
            info.duration = measured
    # A duration missing from the container header is normal for MPEG-TS;
    # fall back to the video stream's own duration before calling it unknown.
    if info.duration <= 0:
        for s in streams:
            d = _to_float((s.raw.get("tags") or {}).get("DURATION-eng")) or _to_float(s.raw.get("duration"))
            if d > 0:
                info.duration = d
                break
    return info


def _container_from(path: str, format_name: str) -> str:
    """ffprobe reports format families ("matroska,webm"); pick something usable."""
    ext = Path(path).suffix.lower().lstrip(".")
    parts = [p.strip() for p in format_name.split(",") if p.strip()]
    if ext and ext in parts:
        return ext
    if "matroska" in parts:
        return "mkv"
    if "mov" in parts or "mp4" in parts:
        return ext if ext in ("mp4", "m4v", "mov") else "mp4"
    if "mpegts" in parts:
        return "ts"
    return parts[0] if parts else ext


def _could_hide_dovi(info: MediaInfo) -> bool:
    """Whether this stream could be Dolby Vision with its record missing.

    HEVC, more than 8 bits, no Dolby Vision record and no transfer function —
    which is exactly what a profile 5 stream looks like once a remux has
    dropped the record. On the live library that was 485 files of 18,976
    (old 10-bit x265 SDR encodes, mostly — one was Dolby Vision), so the
    frame read costs nothing across a scan. A disc image is never one: UHD
    Blu-ray uses profile 7, which carries HDR10 tags.
    """
    v = info.video
    if v is None or info.is_disc or info.dovi is not None:
        return False
    if v.codec_name != "hevc" or v.bit_depth <= 8:
        return False
    transfer = (v.raw.get("color_transfer") or "").lower()
    return transfer in ("", "unknown")


def dovi_rpu_in_first_frame(source: str, ffprobe: str = "ffprobe",
                            timeout: int = 60) -> bool | None:
    """True when the first video frame carries Dolby Vision RPU data.

    ffmpeg's HEVC decoder parses the RPU NAL units and attaches them to the
    frame whatever the container says, so this sees what a container-level
    probe cannot. Measured at 0.1–0.4 s on a 2160p file. None when the frame
    could not be read — "could not look" is not "is not Dolby Vision".
    """
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-select_streams", "v:0", "-read_intervals", "%+#1",
           "-show_frames", "-show_entries", "frame=side_data_list", source]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        frames = json.loads(proc.stdout or "{}").get("frames") or []
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    if not frames:
        return None
    return any((sd.get("side_data_type") or "").lower().startswith("dolby vision")
               for sd in frames[0].get("side_data_list") or [])


def check_faststart(path: str, ffprobe: str = "ffprobe") -> bool | None:
    """True when the MP4 moov atom precedes mdat.

    Emby has to buffer the whole file before it can seek otherwise, which the
    user experiences as "it won't play" on a large file.
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(2 * 1024 * 1024)
    except OSError:
        return None
    moov, mdat = head.find(b"moov"), head.find(b"mdat")
    if moov == -1 and mdat == -1:
        return None          # neither atom in the first 2 MB — cannot say
    if moov == -1:
        return False         # mdat first, moov somewhere far away
    if mdat == -1:
        return True
    return moov < mdat


# How close to the end `tail_reach` seeks, as a share of the runtime. Half of
# the shortfall that counts as truncation, so a seek that lands a keyframe
# early on a file that is all there still comes back inside the tolerance.
TAIL_PROBE_PCT = 2.5


@dataclass
class DecodeResult:
    errors: int
    messages: list[str]
    timed_out: bool = False
    returncode: int = 0


def decode_check(
    path: str | Path,
    ffmpeg: str = "ffmpeg",
    start: float | None = None,
    duration: float | None = None,
    timeout: int = 3600,
    on_disc: bool = False,
) -> DecodeResult:
    """Decode to null and count the complaints ffmpeg makes.

    ``-xerror`` is deliberately not used: we want the whole error count, not an
    abort on the first one, so a handful of damaged macroblocks can be told
    apart from a file that falls over.
    """
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if start is not None:
        # Before -i so ffmpeg seeks rather than decoding up to the point.
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-map", "0", "-c", "copy", "-f", "null", "-"]
    # -c copy validates demuxing (container/index damage) cheaply; the caller
    # asks for a real decode by passing decode=True below.
    return _run_decode(cmd, timeout, on_disc)


def decode_check_full(
    path: str | Path,
    ffmpeg: str = "ffmpeg",
    start: float | None = None,
    duration: float | None = None,
    timeout: int = 3600,
    streams: tuple[str, ...] = ("0:v:0?", "0:a?"),
    on_disc: bool = False,
) -> DecodeResult:
    """Actually decode the video stream — catches damage a remux would miss.

    ``streams`` exists for disc images. A Blu-ray playlist carries a dozen
    audio tracks, several of them TrueHD, and ``0:a?`` decodes every one of
    them: a three-second sample that takes five seconds on the video alone
    runs for minutes with the audio attached. One audio track answers the same
    question — is this readable — for a fraction of the work.
    """
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    for spec in streams:
        cmd += ["-map", spec]
    cmd += ["-f", "null", "-"]
    return _run_decode(cmd, timeout, on_disc)


def tail_reach(path: str | Path, duration: float, start_time: float = 0.0,
               ffprobe: str = "ffprobe", timeout: int = 300) -> float | None:
    """How far into the file a seek to just before its end actually lands.

    The duration ffprobe reports is whatever the header says, and a header
    survives a download that died halfway. This asks the file instead: seek to
    the last few percent and read a handful of packets. On a file that is all
    there they carry timestamps from the end of it. On one that was cut off
    the seek lands on the last data there is, or on nothing.

    Seconds from the start of the file, or None when nothing came back. Cheap —
    one seek through the index and a few hundred packets — and therefore not
    proof: a seek can only land on a keyframe, and some files cannot be seeked
    at all. `demuxed_duration` is the measurement; this decides who needs it.
    """
    at = start_time + duration * (1 - TAIL_PROBE_PCT / 100)
    cmd = [ffprobe, "-v", "error", "-read_intervals", f"{at:.3f}%+#200",
           "-show_entries", "packet=pts_time,dts_time", "-of", "csv=p=0",
           str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ProbeError(f"ffprobe not found at {ffprobe!r}") from exc
    except subprocess.TimeoutExpired:
        return None
    reach: float | None = None
    for line in (proc.stdout or "").splitlines():
        for cell in line.split(","):
            try:
                t = float(cell)
            except ValueError:
                continue
            if reach is None or t > reach:
                reach = t
    return None if reach is None else reach - start_time


def demuxed_duration(path: str | Path, start_time: float = 0.0,
                     ffprobe: str = "ffprobe",
                     timeout: int = 3600) -> float | None:
    """Read every packet in the file and report the last timestamp in it.

    Bound by the disk, not the CPU — nothing is decoded — and the one figure
    for a file's length that does not come from its header. Seconds from the
    start of the file, or None when it could not be measured (a timeout, or
    no packet that carried a timestamp), which is not a statement about the
    file.

    ffprobe's packet list rather than an ffmpeg stream copy and its
    ``out_time``. On the live stubs — a few seconds of data under a dozen
    subtitle tracks that never got a packet — ffmpeg finished with
    ``out_time=N/A``, and the two files with the least in them were the two
    it could say nothing about.
    """
    cmd = [ffprobe, "-v", "error", "-show_entries", "packet=pts_time,dts_time",
           "-of", "csv=p=0", str(path)]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
    except FileNotFoundError as exc:
        raise ProbeError(f"ffprobe not found at {ffprobe!r}") from exc
    expired = threading.Event()

    def stop() -> None:
        expired.set()
        proc.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    last: float | None = None
    try:
        # Line by line: an hour of film is millions of packets, and the only
        # thing wanted from them is the largest number.
        assert proc.stdout is not None
        for line in proc.stdout:
            for cell in line.split(","):
                try:
                    t = float(cell)
                except ValueError:
                    continue
                if last is None or t > last:
                    last = t
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if expired.is_set() or last is None:
        return None
    return last - start_time


def _run_decode(cmd: list[str], timeout: int,
                on_disc: bool = False) -> DecodeResult:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise ProbeError(f"ffmpeg not found at {cmd[0]!r}") from exc
    except subprocess.TimeoutExpired:
        return DecodeResult(errors=0, messages=["decode timed out"], timed_out=True)

    messages: list[str] = []
    for line in (proc.stderr or "").splitlines():
        line = line.strip()
        if not line or disc_mod.is_noise(line, on_disc):
            # libbluray narrates every open (BD-J menus it will not run, a
            # playlist whose first clip has no timestamp) and seeking into a
            # GOP always reports a missing first slice. None of it is damage,
            # and counting it would make every disc image look broken — which
            # is the exact failure this module exists to undo.
            continue
        if any(p.search(line) for p in DECODE_ERROR_PATTERNS):
            messages.append(line)
    # A non-zero exit with no matched line is still a failure; keep the tail so
    # the UI shows something more useful than "it failed".
    if proc.returncode != 0 and not messages:
        tail = [ln.strip() for ln in (proc.stderr or "").splitlines()
                if ln.strip() and not disc_mod.is_noise(ln, on_disc)]
        messages = tail[-3:] or [f"ffmpeg exited {proc.returncode}"]
    return DecodeResult(
        errors=len(messages),
        messages=messages[:20],
        returncode=proc.returncode,
    )
