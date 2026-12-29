"""Does a release name the episode it would replace?

An episode number is not enough. Release groups follow Disney+'s, the DVD's or
the broadcaster's numbering, the *arr maps the number to TheTVDB's, and the two
can be a whole season apart: live, 2026-12-29, `American.Dad.S04E01.The.
Vacation.Goo` was imported as S05E01 "1600 Candles". Every episode of a sitcom
runs the same length, so no check on the file can see it, and by then the
original is gone. The title in the release name is the one independent witness,
so a release that does not give the wanted one is refused (invariant 34).

Pure text, no I/O. Misses are meant to fall on the safe side: a right release
under another title ("Bar Mitzvah Hustle" for "Bar Mitzvah Shuffle") is refused.
"""

from __future__ import annotations

import re
import unicodedata

# How much of a long title has to match. Release names shorten and reword the
# tail ("(or How Bob Saves the Town)") far more than the start.
PREFIX = 16

NO_TITLE = "the episode has no title to check a release by"
NOT_NAMED = "does not name the episode"
OTHER_NAMED = "names a different episode"

_NUMBER = re.compile(r"(?:s|season[\W_])\d{1,4}[\W_]{0,3}e(?:pisode[\W_])?\d{1,4}(?:[\W_]{0,3}e\d{1,4}|-\d{1,3}(?=[\W_]))*",
                     re.IGNORECASE)
# Where the episode title ends and the description of the file begins.
_SPEC = re.compile(r"(?:\d{3,4}[pi]|[hx]26[45].*|hevc|avc|av1|xvid|hdtv.*|web|webrip|webdl|"
                   r"blu?ray|bdrip|brrip|dvd|dvdrip|remux|uhd|repack\d?|proper|uncut|multi)")
# Placeholders: what a series with no episode titles has instead of them.
_PLACEHOLDER = re.compile(r"(?:episode|part|chapter)?(?:\d+|[ivx]+)?|tb[ad]")


def _tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"['`]", "", text.lower()).replace("&", " and ")
    return re.findall(r"[a-z0-9]+", text)


def _want(title: str) -> str:
    words = _tokens(title)
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return "".join(words)


def _named_part(release: str) -> list[str]:
    """The words between the episode number and the technical description."""
    m = _NUMBER.search(release or "")
    if m is None:
        return []
    out: list[str] = []
    for word in _tokens(release[m.end():]):
        if _SPEC.fullmatch(word):
            break
        out.append(word)
    return out


def _holds(words: list[str], wanted: str, whole: bool) -> bool:
    """``wanted`` in ``words``, starting where a word starts — and, when
    ``whole``, ending where one ends, so "Red" is not found in "Redacted"."""
    joined = "".join(words)
    starts, at = set(), 0
    for w in words:
        starts.add(at)
        at += len(w)
    ends = starts | {at}
    i = joined.find(wanted)
    while i != -1:
        if i in starts and (not whole or i + len(wanted) in ends):
            return True
        i = joined.find(wanted, i + 1)
    return False


def checkable(wanted: list[str], others: list[str]) -> bool:
    """Whether every wanted episode has a title that is its own."""
    taken = {_want(t) for t in others}
    keys = [_want(t) for t in wanted]
    return bool(keys) and all(
        k and not _PLACEHOLDER.fullmatch(k) and k not in taken for k in keys)


def mismatch(release: str, wanted: list[str], others: list[str]) -> str | None:
    """Why ``release`` cannot be trusted to be the ``wanted`` episodes, or None.

    ``wanted`` holds the *arr's titles for the episodes in the file, ``others``
    those of every other episode of the series.
    """
    if not checkable(wanted, others):
        return NO_TITLE
    words = _named_part(release)
    rest = [k for k in (_want(t) for t in others)
            if k and not _PLACEHOLDER.fullmatch(k)]
    for title in wanted:
        key = _want(title)
        start = key[:PREFIX]
        # Two-parters and "Chapter Ninety…" share a beginning; those have to
        # match to the end.
        whole = len(key) <= PREFIX or any(o.startswith(start) for o in rest)
        if not _holds(words, key if whole else start, whole):
            return NOT_NAMED
        # "Pilot" inside "Pilot Error": the longer title is the one meant.
        if any(key in o and _holds(words, o, True) for o in rest):
            return OTHER_NAMED
    return None
