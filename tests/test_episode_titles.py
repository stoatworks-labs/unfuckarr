"""A release has to name the episode it would replace.

The names are the ones that mattered on the live library, 2026-12-29.
"""

from __future__ import annotations

import pytest

from unfuckarr.episode_titles import (NO_TITLE, NOT_NAMED, OTHER_NAMED,
                                      checkable, mismatch)

SERIES = ["The Vacation Goo", "Meter Made", "1600 Candles", "Jack's Back",
          "The Best Little Horror House in Langley Falls", "Pilot"]


def check(release, title, others=SERIES):
    return mismatch(release, [title], [t for t in others if t != title])


@pytest.mark.parametrize("release,title", [
    ("American.Dad.S05E01.1600.Candles.1080p.DSNP.WEB-DL.DDP5.1.H.264-GRP", "1600 Candles"),
    ("American.Dad.S05E13.Jacks.Back.1080p.WEB-DL", "Jack's Back"),
    ("American Dad! - S05E13 - Jack’s Back [1080p]", "Jack's Back"),
    ("American.Dad-S13E14-The.Nova.Centauris-burgh.Board.of.Tourism.Presents-[HDTV-1080p]",
     "The Nova Centauris-burgh Board of Tourism Presents: American Dad"),
    ("American.Dad.S07E03.Best.Little.Horror.House.in.Langley.Falls.1080p.WEB",
     "The Best Little Horror House in Langley Falls"),
    ("Family.Guy.(1999).-.S11E10.-.Brians.Play.[DSNP][WEBDL-1080p]", "Brian's Play"),
    ("Dark.Angel.S01E10.Red.720p.WEB", "Red"),
    ("Family.Guy.Season.4.Episode.6.Petarded.H265.1080p.WEBRip", "Petarded"),
    ("Show.S01E01.Café.and.Bar.1080p", "Cafe & Bar"),
])
def test_the_right_release_is_accepted(release, title):
    assert check(release, title) is None


@pytest.mark.parametrize("release,title", [
    # Disney+'s numbering, imported as S05E01 and S05E02.
    ("American.Dad-S04E01-The.Vacation.Goo-[HDTV-1080p]h265.AAC", "1600 Candles"),
    ("American.Dad.S04E02.Meter.Made.REPACK.1080p.DSNP.WEB-DL", "The One That Got Away"),
    # No title at all: three of these were another episode.
    ("Family.Guy.S11E09.1080p.WEB.x264-MEMENTO-xpost", "Space Cadet"),
    ("8.Out.Of.10.Cats.S20E08.1080p.HDTV.x264-PLUTONiUM", "Jordan Stephens, Desiree Burch"),
    # A dubbed release's own title.
    ("Dark.Angel.S01E10.Kunstliebhaber.German.DL.720p.WEB", "Red"),
    # Found only as part of a word, or only in the release's description.
    ("Show.S01E02.Redacted.1080p.WEB", "Red"),
    ("Show.S01E02.1080p.WEB.x264-RED", "Red"),
    # Nothing after an episode number to read.
    ("Show.2024.05.01.Red.1080p.WEB", "Red"),
])
def test_anything_else_is_refused(release, title):
    assert check(release, title) == NOT_NAMED


def test_a_longer_title_is_not_the_shorter_one():
    others = ["Pilot Error"]
    assert mismatch("Show.S01E05.Pilot.Error.1080p", ["Pilot"], others) == OTHER_NAMED
    assert mismatch("Show.S01E01.Pilot.1080p", ["Pilot"], others) is None


def test_two_parters_are_told_apart():
    one, two = "Stan of Arabia: Part 1", "Stan of Arabia: Part 2"
    assert mismatch("AD.S01E12.Stan.of.Arabia.Part.1.1080p", [one], [two]) is None
    assert mismatch("AD.S01E12.Stan.of.Arabia.Part.2.1080p", [one], [two]) == NOT_NAMED
    assert mismatch("AD.S01E12.Stan.of.Arabia.1080p", [one], [two]) == NOT_NAMED


def test_a_double_episode_names_both():
    both = ["The Beginning", "The End"]
    assert mismatch("Show.S01E01E02.The.Beginning.The.End.1080p", both, []) is None
    assert mismatch("Show.S01E01-E02.The.Beginning.1080p", both, []) == NOT_NAMED


@pytest.mark.parametrize("title", ["Episode 7", "TBA", "", "Part 3", "Chapter IV", "12"])
def test_a_placeholder_is_no_title(title):
    assert not checkable([title], [])
    assert mismatch("Show.S01E07.Episode.7.1080p", [title], []) == NO_TITLE


def test_a_title_two_episodes_share_settles_nothing():
    assert not checkable(["Best Bits"], ["Best Bits", "Another"])
