"""Only the original language, and only that one.

The names are from live searches, 2026-12-29.
"""

from __future__ import annotations

import pytest

from unfuckarr.probe import Stream
from unfuckarr.release_language import (FOREIGN, SEVERAL, listed, mismatch, named,
                                        opens_in_another, original)


def entry(title, *languages):
    return {"title": title, "languages": [{"name": n} for n in languages]}


@pytest.mark.parametrize("title,why", [
    ("American.Dad.S03E06.Iced.Iced.Babies.GERMAN.DL.1080p.WEB.H264-CNHD-xpost", SEVERAL),
    ("American.Dad.S10E11.German.AC3D.DL.1080p.WebHD.x265-FuN", SEVERAL),
    ("American.Dad.S03E06.Iced.Iced.Babies.MULTI.1080p.DSNP.WEB-DL.AAC2.0.x264-AndreMor", SEVERAL),
    ("American.Dad.S02E06.Iced.Iced.Babies.1080p.STRP.WEB-DL.DDP5.1.H.264.DUAL-C76", SEVERAL),
    ("American.Dad.S03E06.Iced.Iced.Babies.1080p.DSNP.WEB-DL.AAC2.0.H.264-OldT", SEVERAL),
    ("American.Dad.S03E06.iTALiAN.1080p.WEB.H264-NTROPiC-xpost", FOREIGN),
    ("American.Dad.S01E01.FRENCH.1080p.HDTV.x264-HYBRiS-xpost", FOREIGN),
    ("The Predator (2018) 1080p H265 ita eng AC3 5 1 sub ita eng Licdom mkv", FOREIGN),
    ("Dexter.Resurrection.S01E07.VOSTFR.FANSUB.HDR.DV.2160p.WEB.H265-TyHD", FOREIGN),
])
def test_the_name_gives_it_away(title, why):
    assert named(title, "English") == why


@pytest.mark.parametrize("title", [
    "American.Dad.S05E04.Choosey.Wives.Choose.Smith.1080p.DSNP.WEB-DL.DDP5.1.H.264-NTb",
    "American Dad S05E04 1080p AMZN WEB DL DDP5 1 H 264-NTb",
    "Family.Guy.S11E10.Brians.Play.1080p.WEBDL.x264",
    "Xena.Warrior.Princess.S01E01.REPACK.NORDiC.1080p.WEB.H264-EGEN",
    "Slow.Horses.S01E01.2160p.ATVP.WEB-DL.MULTi.SUBS.DDP5.1.H.265-NTb",
])
def test_an_ordinary_name_passes(title):
    assert named(title, "English") is None


def test_a_title_is_not_a_description():
    job = "The.Italian.Job.1969.1080p.BluRay.x264-GRP"
    assert named(job, "English") == FOREIGN
    assert named(job, "English", ["The Italian Job"]) is None
    assert named("The.Italian.Job.1969.iTALiAN.1080p", "English",
                 ["The Italian Job"]) == FOREIGN


def test_one_indexer_owning_up_is_enough():
    """The same upload, English on one indexer and four languages on another,
    and the repost of it."""
    name = "Show.S03E06.Babies.1080p.WEB-DL.H.264-GRP"
    said = listed([entry(name, "English"),
                   entry(name + "-xpost", "Czech", "German", "English")])
    assert mismatch(name, said, "English") == SEVERAL
    assert mismatch(name, listed([entry(name, "English")]), "English") is None
    assert mismatch(name, listed([entry(name, "Spanish (Latino)")]), "English") == FOREIGN
    # "Unknown" says nothing either way.
    assert mismatch(name, listed([entry(name, "Unknown")]), "English") is None


def test_the_original_language_need_not_be_english():
    film = "Spirited.Away.2001.JAPANESE.1080p.BluRay.x264-GRP"
    assert mismatch(film, listed([entry(film, "Japanese")]), "Japanese") is None
    assert mismatch(film, listed([entry(film, "English")]), "Japanese") == FOREIGN


def test_original_falls_back_to_english():
    assert original({"originalLanguage": {"name": "Danish"}}) == "Danish"
    assert original({"originalLanguage": {"name": "Portuguese (Brazil)"}}) == "Portuguese"
    assert original({}) == original(None) == "English"


def track(index, language, default=False):
    return Stream(index=index, codec_type="audio", codec_name="aac", channels=2,
                  language=language, is_default=default)


def test_the_file_is_asked_what_it_opens_in():
    assert opens_in_another([track(1, "cze"), track(2, "eng", True)], "English") == "cze"
    assert opens_in_another([track(1, "eng"), track(2, "ger", True)], "English") == "ger"
    # English first and default: it plays in English, whatever else it holds.
    assert opens_in_another([track(1, "en-US", True), track(2, "ger")], "English") is None
    assert opens_in_another([track(1, "und")], "English") is None
    assert opens_in_another([], "English") is None
    assert opens_in_another([track(1, "ger")], "Klingon") is None
