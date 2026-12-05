"""Check-engine behaviour, against real files rendered by ffmpeg."""

from __future__ import annotations

import pytest

from unfuckarr.checks import CheckResult, Finding
from unfuckarr.checks import compat, hygiene, integrity
from unfuckarr.probe import ProbeError, probe
from unfuckarr.scanner import check_file

from .conftest import needs_ffmpeg


# -- status precedence ----------------------------------------------------

def test_status_is_corrupt_when_both_corrupt_and_incompatible():
    """A file that is both must read as corrupt: that is the finding that
    decides what happens to it."""
    r = CheckResult(path="x")
    r.add(Finding("compat", "bad_container", "error", ""))
    r.add(Finding("integrity", "decode_errors", "error", ""))
    assert r.status == "corrupt"


def test_warnings_alone_are_hygiene_not_failure():
    r = CheckResult(path="x")
    r.add(Finding("hygiene", "audio_missing_language", "warning", ""))
    assert r.status == "hygiene"


def test_info_findings_do_not_fail_a_file():
    r = CheckResult(path="x")
    r.add(Finding("emby", "not_in_emby", "info", ""))
    assert r.status == "ok"


# -- integrity ------------------------------------------------------------

@needs_ffmpeg
def test_good_file_passes(video_factory, settings):
    path = video_factory("good.mkv", seconds=12,
                         extra=["-metadata:s:a:0", "language=eng"])
    result, info = check_file(str(path), settings)
    assert result.status == "ok", [f.code for f in result.findings]
    assert info is not None and info.video.codec_name == "h264"


def test_zero_length_file(tmp_path, settings):
    p = tmp_path / "empty.mkv"
    p.write_bytes(b"")
    result, info = integrity.check(str(p), settings.integrity,
                                   settings.ffprobe_path, settings.ffmpeg_path)
    assert [f.code for f in result.findings] == ["zero_length"]
    assert info is None


def test_garbage_file_fails_probe(tmp_path, settings):
    p = tmp_path / "junk.mkv"
    p.write_bytes(b"definitely not a matroska file")
    result, _ = integrity.check(str(p), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    codes = {f.code for f in result.findings}
    assert "probe_failed" in codes
    assert result.status == "corrupt"


@needs_ffmpeg
def test_truncated_file_is_detected(video_factory, settings, tmp_path):
    """Half an MP4 has no moov atom, so ffprobe refuses it outright."""
    src = video_factory("whole.mp4", seconds=20, size="640x360")
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(src.read_bytes()[: len(src.read_bytes()) // 2])
    result, _ = integrity.check(str(cut), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert result.status == "corrupt"


@needs_ffmpeg
def test_duration_mismatch_against_arr_runtime(video_factory, settings):
    """The *arr says 90 minutes; the file is 10 seconds. That is truncation
    even though every byte present decodes cleanly."""
    settings.integrity.min_duration_seconds = 5   # so `too_short` does not win first
    path = video_factory("short.mkv", seconds=10)
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path,
                                expected_runtime=5400)
    codes = {f.code for f in result.errors}
    assert "duration_mismatch" in codes


@needs_ffmpeg
def test_nominal_runtime_gap_is_not_corruption(video_factory, settings):
    """The *arr's runtime is the broadcast slot, not the content length. A
    22 min sitcom against a 25 min slot is the single most common file in a
    TV library — calling it corrupt sends a pristine remux to be deleted and
    re-searched, which is what happened live against 2,924 TV files."""
    settings.integrity.min_duration_seconds = 5
    path = video_factory("nominal.mkv", seconds=20)
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path,
                                expected_runtime=25)
    assert "duration_mismatch" not in {f.code for f in result.errors}
    assert result.status == "ok", "a normal episode must not read as corrupt"
    codes = {f.code for f in result.findings}
    assert "duration_below_expected" in codes, "but the gap is still reported"


@needs_ffmpeg
def test_file_short_of_half_its_runtime_is_still_truncated(video_factory, settings):
    """The relaxation must not blind the check: below half the expected
    runtime nothing explains the gap but truncation."""
    settings.integrity.min_duration_seconds = 5
    path = video_factory("cut.mkv", seconds=10)
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path,
                                expected_runtime=25)
    assert "duration_mismatch" in {f.code for f in result.errors}
    assert result.status == "corrupt"


@needs_ffmpeg
def test_longer_than_expected_is_not_a_mismatch(video_factory, settings):
    """An extended cut is longer than the *arr's runtime and is not broken."""
    path = video_factory("long.mkv", seconds=20)
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path,
                                expected_runtime=10)
    assert "duration_mismatch" not in {f.code for f in result.errors}


@needs_ffmpeg
def test_quick_depth_skips_the_decode_pass(video_factory, settings, monkeypatch):
    settings.integrity.depth = "quick"
    called = []
    monkeypatch.setattr(integrity, "decode_check_full",
                        lambda *a, **k: called.append(1))
    video = video_factory("q.mkv", seconds=8)
    integrity.check(str(video), settings.integrity,
                    settings.ffprobe_path, settings.ffmpeg_path)
    assert not called


def test_repairable_only_for_container_damage():
    container = CheckResult(path="x")
    container.add(Finding("integrity", "decode_errors", "error", ""))
    assert integrity.looks_repairable(container)

    gone = CheckResult(path="x")
    gone.add(Finding("integrity", "zero_length", "error", ""))
    assert not integrity.looks_repairable(gone)

    mixed = CheckResult(path="x")
    mixed.add(Finding("integrity", "decode_errors", "error", ""))
    mixed.add(Finding("integrity", "duration_mismatch", "error", ""))
    assert not integrity.looks_repairable(mixed)


# -- compatibility --------------------------------------------------------

@needs_ffmpeg
def test_mpeg2_avi_is_incompatible(video_factory, settings):
    path = video_factory("legacy.avi", seconds=8, vcodec="mpeg2video",
                         acodec="ac3", extra=["-b:v", "1M"])
    result, _ = check_file(str(path), settings)
    codes = {f.code for f in result.errors}
    assert "bad_container" in codes
    assert "bad_video_codec" in codes
    assert result.status == "incompatible"


@needs_ffmpeg
def test_conservative_profile_rejects_hevc(video_factory, settings):
    settings.emby_compat.target_profile = "conservative"
    path = video_factory("hevc.mkv", seconds=6, vcodec="libx265",
                         extra=["-x265-params", "log-level=none"])
    info = probe(str(path), settings.ffprobe_path)
    result = CheckResult(path=str(path))
    compat.check(info, settings.emby_compat, result)
    assert "video_codec_not_in_profile" in {f.code for f in result.errors}


@needs_ffmpeg
def test_modern_profile_accepts_hevc(video_factory, settings):
    path = video_factory("hevc2.mkv", seconds=6, vcodec="libx265",
                         extra=["-x265-params", "log-level=none"])
    info = probe(str(path), settings.ffprobe_path)
    result = CheckResult(path=str(path))
    compat.check(info, settings.emby_compat, result)
    assert not result.errors, [f.code for f in result.errors]


@needs_ffmpeg
def test_one_playable_audio_track_is_enough(video_factory, settings, tmp_path):
    """A DTS track beside a default AAC track is fine — Emby opens a file on
    its default track, and that one plays."""
    base = video_factory("base.mkv", seconds=6)
    import subprocess
    out = tmp_path / "dual.mkv"
    subprocess.run([settings.ffmpeg_path, "-v", "error", "-y", "-i", str(base),
                    "-map", "0:v", "-map", "0:a", "-map", "0:a",
                    "-c:v", "copy", "-c:a:0", "copy", "-c:a:1", "dts",
                    "-strict", "-2", str(out)], check=True, capture_output=True)
    info = probe(str(out), settings.ffprobe_path)
    result = CheckResult(path=str(out))
    compat.check(info, settings.emby_compat, result)
    assert "bad_audio_codec" not in {f.code for f in result.errors}


def _audio_info(*tracks: tuple[str, int, bool]):
    """A file with these (codec, channels, default) audio tracks, built
    without ffmpeg: the question is what the check makes of the tracks."""
    from unfuckarr.probe import MediaInfo, Stream
    streams = [Stream(index=0, codec_type="video", codec_name="h264",
                      width=1920, height=1080, fps=25.0)]
    for i, (codec, channels, default) in enumerate(tracks, start=1):
        streams.append(Stream(index=i, codec_type="audio", codec_name=codec,
                              channels=channels, language="eng",
                              is_default=default))
    return MediaInfo(path="/media/x.mkv", input_url="/media/x.mkv",
                     container="mkv", duration=3600.0, size=6_000_000_000,
                     streams=streams)


def test_an_unplayable_default_track_is_an_error_beside_a_playable_one(settings):
    """Emby judges the default track. Battlestar Galactica S01E01 on the live
    library, DTS default and AC3 second: refused as it stands, direct play
    with the AC3 track selected. "One playable track is enough" was the
    assumption that made every file like this a pointless remux."""
    result = CheckResult(path="/media/x.mkv")
    compat.check(_audio_info(("dts", 6, True), ("ac3", 2, False)),
                 settings.emby_compat, result)
    codes = {f.code: f for f in result.findings}
    assert codes["default_audio_unplayable"].severity == "error"
    assert codes["default_audio_unplayable"].data["default"] == 0
    assert "mixed_audio_support" not in codes


def test_pcm_as_the_default_is_caught_too(settings):
    """Con Air on the live library: PCM default, five AC3 tracks behind it.
    PCM is not in PROBLEM_AUDIO, so the old check said nothing at all."""
    result = CheckResult(path="/media/x.mkv")
    compat.check(_audio_info(("pcm_s16le", 6, True), ("ac3", 6, False)),
                 settings.emby_compat, result)
    assert "default_audio_unplayable" in {f.code for f in result.errors}


def test_with_no_default_flag_the_first_track_is_the_default(settings):
    result = CheckResult(path="/media/x.mkv")
    compat.check(_audio_info(("truehd", 8, False), ("ac3", 6, False)),
                 settings.emby_compat, result)
    assert "default_audio_unplayable" in {f.code for f in result.errors}


def test_an_unplayable_first_track_is_an_error_behind_a_playable_default(settings):
    """Emby opens on the first track and does not read the default flag.
    Penny Dreadful S01E01 on the live library (2026-11-23): TrueHD first, AC-3
    flagged default — refused; direct play with the AC-3 selected; and
    S02E07, AC-3 first, direct plays as it stands."""
    result = CheckResult(path="/media/x.mkv")
    compat.check(_audio_info(("truehd", 6, False), ("ac3", 6, True)),
                 settings.emby_compat, result)
    codes = {f.code: f for f in result.findings}
    found = codes["default_audio_unplayable"]
    assert found.severity == "error"
    assert found.data["track"] == 0 and found.data["default"] == 1
    assert "first audio track is truehd" in found.detail
    assert "mixed_audio_support" not in codes


def test_an_unplayable_track_that_is_not_the_default_is_information(settings):
    result = CheckResult(path="/media/x.mkv")
    compat.check(_audio_info(("ac3", 6, True), ("dts", 6, False)),
                 settings.emby_compat, result)
    assert not result.errors
    assert [f.code for f in result.findings] == ["mixed_audio_support"]


@needs_ffmpeg
def test_faststart_detection(video_factory, tmp_path, settings):
    import subprocess
    src = video_factory("fs_src.mkv", seconds=6)
    slow = tmp_path / "slow.mp4"
    fast = tmp_path / "fast.mp4"
    subprocess.run([settings.ffmpeg_path, "-v", "error", "-y", "-i", str(src),
                    "-c", "copy", str(slow)], check=True, capture_output=True)
    subprocess.run([settings.ffmpeg_path, "-v", "error", "-y", "-i", str(src),
                    "-c", "copy", "-movflags", "+faststart", str(fast)],
                   check=True, capture_output=True)
    from unfuckarr.probe import check_faststart
    assert check_faststart(str(fast)) is True
    assert check_faststart(str(slow)) is False


def test_custom_profile_uses_the_configured_lists(settings):
    settings.emby_compat.target_profile = "custom"
    settings.emby_compat.video_codecs = ["av1"]
    p = compat.resolve(settings.emby_compat)
    assert p.video == frozenset({"av1"})


# -- hygiene --------------------------------------------------------------

@needs_ffmpeg
def test_untagged_audio_is_flagged(video_factory, settings):
    path = video_factory("untagged.mkv", seconds=6)
    info = probe(str(path), settings.ffprobe_path)
    result = CheckResult(path=str(path))
    hygiene.check(info, settings.hygiene, result)
    assert "audio_missing_language" in {f.code for f in result.findings}


@needs_ffmpeg
def test_tagged_audio_is_not_flagged(video_factory, settings):
    path = video_factory("tagged.mkv", seconds=6,
                         extra=["-metadata:s:a:0", "language=eng"])
    info = probe(str(path), settings.ffprobe_path)
    result = CheckResult(path=str(path))
    hygiene.check(info, settings.hygiene, result)
    assert "audio_missing_language" not in {f.code for f in result.findings}


@needs_ffmpeg
def test_single_audio_track_needs_no_default_flag(video_factory, settings):
    """The no-default warning is only meaningful with more than one track."""
    path = video_factory("one.mkv", seconds=6,
                         extra=["-metadata:s:a:0", "language=eng"])
    info = probe(str(path), settings.ffprobe_path)
    result = CheckResult(path=str(path))
    hygiene.check(info, settings.hygiene, result)
    assert "no_default_audio" not in {f.code for f in result.findings}


def test_disabled_checks_produce_nothing(settings):
    settings.hygiene.enabled = False
    result = CheckResult(path="x")
    hygiene.check(None, settings.hygiene, result)
    assert not result.findings


def test_probe_error_on_missing_binary(tmp_path):
    with pytest.raises(ProbeError):
        probe(tmp_path / "nope.mkv", ffprobe="/definitely/not/ffprobe")


# -- sidecar subtitles ----------------------------------------------------

def _pgs_only(path):
    from unfuckarr.probe import MediaInfo, Stream
    return MediaInfo(
        path=str(path), input_url=str(path), container="mkv",
        duration=3600.0, size=6_000_000_000,
        streams=[
            Stream(index=0, codec_type="video", codec_name="h264",
                   width=1920, height=1080, fps=25.0),
            Stream(index=1, codec_type="audio", codec_name="ac3", channels=6,
                   language="eng", is_default=True),
            Stream(index=2, codec_type="subtitle",
                   codec_name="hdmv_pgs_subtitle", language="eng"),
        ],
    )


def test_image_subtitles_only_fires_without_a_sidecar(tmp_path, settings):
    from unfuckarr.checks.hygiene import check as hygiene_check
    media = tmp_path / "Film (1999) Bluray-1080p.mkv"
    media.write_bytes(b"x")
    r = CheckResult(path=str(media))
    hygiene_check(_pgs_only(media), settings.hygiene, r)
    assert "image_subtitles_only" in {f.code for f in r.findings}


def test_a_text_sidecar_clears_image_subtitles_only(tmp_path, settings):
    """PGS is flagged because Emby must burn it in, which forces a video
    transcode. A text sidecar removes that need, so the finding is not true —
    and this is what makes Bazarr's work visible to the scanner."""
    from unfuckarr.checks.hygiene import check as hygiene_check
    media = tmp_path / "Film (1999) Bluray-1080p.mkv"
    media.write_bytes(b"x")
    (tmp_path / "Film (1999) Bluray-1080p.en.srt").write_text("1\n")
    r = CheckResult(path=str(media))
    hygiene_check(_pgs_only(media), settings.hygiene, r)
    assert "image_subtitles_only" not in {f.code for f in r.findings}


def test_a_sidecar_for_a_different_file_does_not_count(tmp_path, settings):
    """Same folder, different episode. The stem has to match or one subtitled
    episode would clear the whole season."""
    from unfuckarr.checks.hygiene import check as hygiene_check
    media = tmp_path / "Film (1999) Bluray-1080p.mkv"
    media.write_bytes(b"x")
    (tmp_path / "Other Film (2001) Bluray-1080p.en.srt").write_text("1\n")
    r = CheckResult(path=str(media))
    hygiene_check(_pgs_only(media), settings.hygiene, r)
    assert "image_subtitles_only" in {f.code for f in r.findings}


def test_an_image_sidecar_does_not_count(tmp_path, settings):
    """A .sup beside the file is the same problem in another wrapper."""
    from unfuckarr.checks.hygiene import check as hygiene_check
    media = tmp_path / "Film (1999) Bluray-1080p.mkv"
    media.write_bytes(b"x")
    (tmp_path / "Film (1999) Bluray-1080p.en.sup").write_text("x")
    r = CheckResult(path=str(media))
    hygiene_check(_pgs_only(media), settings.hygiene, r)
    assert "image_subtitles_only" in {f.code for f in r.findings}


def test_concurrent_lookups_in_different_directories_stay_correct(tmp_path):
    """The scanner probes on a pool, so the directory cache is used
    concurrently. This asserts the answers stay right under that; it does not
    assert the cache is thread-local, because a global one would also answer
    correctly — being thread-local is about not evicting each other, which is
    throughput, not correctness."""
    import threading
    from unfuckarr.checks.hygiene import has_text_sidecar

    a = tmp_path / "A"; a.mkdir()
    b = tmp_path / "B"; b.mkdir()
    (a / "Film.mkv").write_bytes(b"x")
    (a / "Film.en.srt").write_text("1\n")
    (b / "Film.mkv").write_bytes(b"x")          # no sidecar

    results = {}
    barrier = threading.Barrier(2)

    def run(key, path):
        barrier.wait()
        for _ in range(40):
            results[key] = has_text_sidecar(str(path))

    t1 = threading.Thread(target=run, args=("a", a / "Film.mkv"))
    t2 = threading.Thread(target=run, args=("b", b / "Film.mkv"))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results["a"] is True
    assert results["b"] is False


# --- a file that stops before its header says it does ----------------------
#
# Live, 2026-12-05: twenty remuxes sat as `incompatible` for six weeks. Each
# had a header claiming the full runtime and data for a fraction of it — one
# was 716 KB of a 43-minute episode. The transcoder refused every output as
# short, twice, and gave up; nothing ever said the *source* was cut off,
# because the duration is read from the header and the library runs at
# `quick` depth, which never opens the file past it.

def _cut(src, dst, fraction: float):
    data = src.read_bytes()
    dst.write_bytes(data[: int(len(data) * fraction)])
    return dst


@needs_ffmpeg
def test_a_file_cut_off_behind_an_intact_header_is_corrupt(
        video_factory, settings, tmp_path):
    settings.integrity.depth = "quick"
    whole = video_factory("whole.mkv", seconds=60)
    cut = _cut(whole, tmp_path / "cut.mkv", 0.6)
    result, info = integrity.check(str(cut), settings.integrity,
                                   settings.ffprobe_path, settings.ffmpeg_path)
    assert info.duration > 55, "the header still claims the whole runtime"
    found = [f for f in result.errors if f.code == "truncated"]
    assert found, [f.code for f in result.findings]
    assert result.status == "corrupt"
    assert 25 < found[0].data["reached"] < 45
    assert not integrity.looks_repairable(result), \
        "a remux cannot put back data that is not there"


@needs_ffmpeg
def test_a_stub_under_tracks_that_never_got_a_packet_is_corrupt(
        video_factory, settings, tmp_path):
    """The two smallest live files: seconds of data, a dozen subtitle tracks
    declared in the header and none of them reached. An ffmpeg stream copy
    of that reports no time at all."""
    subs = tmp_path / "s.srt"
    subs.write_text("1\n00:00:50,000 --> 00:00:55,000\nlate\n")
    whole = video_factory("whole.mkv", seconds=60)
    import subprocess
    multi = tmp_path / "multi.mkv"
    subprocess.run([settings.ffmpeg_path, "-v", "error", "-y", "-i", str(whole),
                    *sum((["-i", str(subs)] for _ in range(4)), []),
                    "-map", "0", "-map", "1", "-map", "2", "-map", "3",
                    "-map", "4", "-c", "copy", "-c:s", "srt", str(multi)],
                   check=True, capture_output=True)
    cut = _cut(multi, tmp_path / "stub.mkv", 0.1)
    result, _ = integrity.check(str(cut), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert "truncated" in {f.code for f in result.errors}, result.findings


@needs_ffmpeg
def test_a_faststart_mp4_cut_off_is_corrupt(video_factory, settings, tmp_path):
    """The index is at the front, so ffprobe is perfectly happy with it."""
    settings.integrity.depth = "quick"
    whole = video_factory("whole.mp4", seconds=60,
                          extra=["-movflags", "+faststart"])
    cut = _cut(whole, tmp_path / "cut.mp4", 0.6)
    result, _ = integrity.check(str(cut), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert "truncated" in {f.code for f in result.errors}


@needs_ffmpeg
@pytest.mark.parametrize("name", ["whole.mkv", "whole.mp4", "whole.ts", "whole.avi"])
def test_a_whole_file_is_never_called_truncated(video_factory, settings, name):
    """Being wrong here deletes a good file. The default GOP in these clips is
    longer than the tail the cheap probe looks at, so this also covers a
    probe that comes back short on a file that is all there."""
    kw = {"vcodec": "mpeg4", "acodec": "mp3"} if name.endswith(".avi") else {}
    path = video_factory(name, seconds=20, **kw)
    for depth in ("quick", "sample"):
        settings.integrity.depth = depth
        result, _ = integrity.check(str(path), settings.integrity,
                                    settings.ffprobe_path, settings.ffmpeg_path)
        assert "truncated" not in {f.code for f in result.findings}, depth
        assert result.status != "corrupt", (depth, result.findings)


@needs_ffmpeg
def test_a_file_that_reaches_its_end_is_not_read_twice(
        video_factory, settings, monkeypatch):
    """The whole-file read is for suspects only: 19,000 files are checked and
    reading every one end to end is the cost `quick` exists to avoid."""
    settings.integrity.depth = "quick"
    path = video_factory("tight.mkv", seconds=60, extra=["-g", "5"])
    called = []
    monkeypatch.setattr(integrity, "demuxed_duration",
                        lambda *a, **k: called.append(1))
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert not called
    assert result.status == "ok"


@needs_ffmpeg
def test_a_short_probe_alone_condemns_nothing(video_factory, settings, monkeypatch):
    """Two measurements have to agree. The seek is the cheap one and the one
    that can be wrong; the read is the one that decides."""
    path = video_factory("fine.mkv", seconds=20)
    monkeypatch.setattr(integrity, "tail_reach", lambda *a, **k: 3.0)
    result, _ = integrity.check(str(path), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert "truncated" not in {f.code for f in result.findings}


@needs_ffmpeg
def test_a_read_that_cannot_be_measured_condemns_nothing(
        video_factory, settings, monkeypatch, tmp_path):
    whole = video_factory("whole.mkv", seconds=60)
    cut = _cut(whole, tmp_path / "cut.mkv", 0.6)
    monkeypatch.setattr(integrity, "demuxed_duration", lambda *a, **k: None)
    result, _ = integrity.check(str(cut), settings.integrity,
                                settings.ffprobe_path, settings.ffmpeg_path)
    assert "truncated" not in {f.code for f in result.findings}
