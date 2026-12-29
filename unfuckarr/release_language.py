"""Is a release in the programme's original language, and only in that?

Emby opens a file on its first audio track (`compat.audio_leads`), and a
dual-audio release puts whichever language it was made for first: German for
`GERMAN.DL`, Czech for OldT, whose names say nothing about it. So a second
language is not a bonus, it is a file that opens in it (invariant 35).

No one source can be believed about this. The *arr's `languages` for a release
is what the indexer said when it said anything: live, 2026-12-29, one American
Dad `MULTI` release was nine languages on one indexer and plain English on
another. So three are asked, and any one of them can refuse: every indexer's
answer for the same release, the release name, and then the tracks of the file
that arrives.

Pure, no I/O.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Iterable

from .checks.compat import audio_leads
from .checks.hygiene import UNKNOWN_LANGS
from .episode_titles import _tokens
from .probe import Stream

# What an *arr that does not say is taken to mean, as in `transcode`.
DEFAULT = "English"

FOREIGN = "is in another language"
SEVERAL = "carries more than one language"

# The *arrs' names, with the tags a file may carry for each.
_TAGS = {
    "English": "en eng", "French": "fr fre fra", "German": "de ger deu",
    "Spanish": "es spa", "Italian": "it ita", "Portuguese": "pt por",
    "Dutch": "nl dut nld", "Flemish": "nl dut nld vls", "Danish": "da dan",
    "Swedish": "sv swe", "Norwegian": "no nor nb nob nn nno", "Finnish": "fi fin",
    "Icelandic": "is ice isl", "Polish": "pl pol", "Czech": "cs cze ces",
    "Slovak": "sk slo slk", "Hungarian": "hu hun", "Romanian": "ro rum ron",
    "Bulgarian": "bg bul", "Greek": "el gre ell", "Turkish": "tr tur",
    "Russian": "ru rus", "Ukrainian": "uk ukr", "Hebrew": "he iw heb",
    "Arabic": "ar ara", "Persian": "fa per fas", "Hindi": "hi hin",
    "Tamil": "ta tam", "Telugu": "te tel", "Thai": "th tha",
    "Vietnamese": "vi vie", "Korean": "ko kor", "Japanese": "ja jpn",
    "Chinese": "zh chi zho cmn yue",
}
# Release-name words beside the languages' own names. Only ones that are not
# also English words or groups: "fin", "dan" and "por" stay out.
# So does "nordic": it is mostly the original audio with Scandinavian
# subtitles, and `opens_in_another` catches the ones that are not.
_WORDS = {
    "ita": "Italian", "ger": "German", "deutsch": "German", "rus": "Russian",
    "vff": "French", "vfq": "French", "vfi": "French", "vf2": "French",
    "truefrench": "French", "vostfr": "French", "subfrench": "French",
    "latino": "Spanish", "castellano": "Spanish", "espanol": "Spanish",
    "dublado": "Portuguese",
    **{name.lower(): name for name in _TAGS},
}
# OldT names nothing and carries ten languages, Czech first.
_SEVERAL = {"multi", "dual", "oldt"}


def _base(name: str) -> str:
    """"Portuguese (Brazil)" and "Spanish (Latino)" are their language."""
    return (name or "").split("(")[0].strip()


def original(record: dict[str, Any] | None) -> str:
    """The original language of a Sonarr series or Radarr film."""
    name = _base(((record or {}).get("originalLanguage") or {}).get("name") or "")
    return DEFAULT if name in ("", "Unknown", "Any", "Original") else name


def listed(releases: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    """Every language any indexer gives for a release, by release name."""
    out: dict[str, set[str]] = defaultdict(set)
    for r in releases:
        out[_key(r.get("title"))] |= {
            _base(x.get("name") or "") for x in r.get("languages") or []
        } - {"", "Unknown", "Any", "Original"}
    return out


def _key(title: str | None) -> str:
    words = _tokens(title or "")
    # The same upload, reposted.
    while words and words[-1] in ("xpost", "asrequested", "obfuscated"):
        words.pop()
    return " ".join(words)


def _without(words: list[str], name: str) -> list[str]:
    """``words`` less the first run that spells ``name``: "The Italian Job"
    and "Russian Doll" say nothing about a release's language."""
    run = _tokens(name)
    for i in range(len(words) - len(run) + 1):
        if run and words[i:i + len(run)] == run:
            return words[:i] + words[i + len(run):]
    return words


def named(title: str, want: str, names: Iterable[str] = ()) -> str | None:
    """Why the release name says it is not ``want`` alone, or None.

    ``names`` are the film's, series' and episodes' titles, which are not read
    as descriptions of the release.
    """
    words = _tokens(title)
    for name in sorted(names, key=len, reverse=True):
        words = _without(words, name)
    for i, word in enumerate(words):
        before = words[i - 1] if i else ""
        after = words[i + 1] if i + 1 < len(words) else ""
        # "DL" is dual language, except in WEB-DL.
        if word == "dl" and before != "web":
            return SEVERAL
        if word in _SEVERAL and not after.startswith("sub"):
            return SEVERAL
    if any(_WORDS.get(w, want) != want for w in words):
        return FOREIGN
    return None


def mismatch(title: str, listed_as: dict[str, set[str]], want: str,
             names: Iterable[str] = ()) -> str | None:
    """Why a release is refused for its language, or None."""
    said = listed_as.get(_key(title)) or set()
    if len(said) > 1:
        return SEVERAL
    if said and said != {want}:
        return FOREIGN
    return named(title, want, names)


def opens_in_another(audio: list[Stream], want: str) -> str | None:
    """The tag of a track the file may open on that is not ``want``, or None.

    Only a tag that says otherwise counts. An untagged track, or a language
    this has no tags for, is not evidence of anything.
    """
    tags = _TAGS.get(want)
    if not audio or tags is None:
        return None
    for a in audio_leads(audio):
        lang = (a.language or "").lower().split("-")[0]
        if lang not in UNKNOWN_LANGS and lang not in ("mul", "zxx", "mis") \
                and lang not in tags.split():
            return lang
    return None
