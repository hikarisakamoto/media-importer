"""Propose relative Watch Later paths for owner review. Never place files."""

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

from guessit import guessit
from guessit.api import GuessitException

from .inventory import NAME_BYTES, SAMPLE, SUBTITLE, VIDEO, sanitise


@dataclass(frozen=True, slots=True)
class Plan:
    reason: str | None
    paths: dict[str, str]


_EXTRA = re.compile(r"(?i)(?:^|[\W_])(?:extras?|trailers?|featurettes?|behind.the.scenes|"
                    r"deleted.scenes|interviews?|bonus|samples?|specials?|outtakes?)(?:[\W_]|$)")
_EDITION = re.compile(r"(?i)(?:^|[\W_])(?:extended|edition|uncut|unrated|directors?.cut|remastered)(?:[\W_]|$)")
_EPISODE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})e(\d{1,3})(?:(?:-e?|e)(\d{1,3}))?(?![a-z0-9])")
_YEAR = re.compile(r"(?<!\d)(?:18|19|20)\d{2}(?!\d)")
_LANG = re.compile(r"(?:\.[a-z]{2,3})?(?:\.forced)?(?:\.sdh)?")


class _Review(ValueError):
    """Only explicit reason codes may leave the parser."""


def _video(stem):
    parsed = guessit(stem, options={"name_only": True})
    title = parsed.get("title")
    if not isinstance(title, str) or not title.strip(" .-_") or sanitise(title) != title:
        raise _Review("title")
    if _EDITION.search(stem) or parsed.get("edition") or parsed.get("part") or len(_YEAR.findall(stem)) > 1:
        raise _Review("ambiguous")
    if parsed.get("type") == "movie":
        if _EPISODE.search(stem) or re.search(r" - \d{1,3}\b", stem):
            raise _Review("numbering")
        if year := parsed.get("year"):
            title += f" ({year})"
        return title, f"{title}/{title}", None

    match = _EPISODE.search(stem)
    if not match:
        raise _Review("numbering")
    season, first, last = (int(value) if value else None for value in match.groups())
    episodes = parsed.get("episode")
    if not isinstance(episodes, list):
        episodes = [episodes]
    if (not first or not season or (last is not None and last <= first) or parsed.get("season") != season
            or episodes != list(range(first, (last or first) + 1))):
        raise _Review("numbering")
    suffix = f"S{season:02}E{first:02}"
    if last:
        suffix += f"-E{last:02}"
    return title, f"{title}/Season {season:02}/{title} {suffix}", {(season, e) for e in episodes}


def plan(paths: list[str]) -> Plan:
    """All or nothing: inventory and validation must already have passed."""
    videos = {}
    subtitles = []
    targets = {}
    seen = set()
    series = None
    for raw in paths:
        parts = raw.split("/")
        if any(not part or part != sanitise(part) for part in parts):
            return Plan("unsafe", {})
        if SAMPLE.search(raw) or _EXTRA.search(raw):
            return Plan("extra", {})
        source = PurePosixPath(raw)
        extension = source.suffix.lower()
        if extension in SUBTITLE:
            subtitles.append(source)
            continue
        if extension not in VIDEO:
            return Plan("unsupported", {})
        if len(set(_YEAR.findall(raw))) > 1:
            return Plan("conflicting-years", {})
        try:
            title, base, episodes = _video(source.stem)
        except _Review as error:
            return Plan(str(error), {})
        except (GuessitException, ValueError):
            return Plan("parse", {})
        if videos and (not episodes or series != title or seen.intersection(episodes)):
            return Plan("pack", {})
        if episodes:
            seen.update(episodes)
            series = title
        videos[source.with_suffix("")] = base
        targets[raw] = base + extension
    if not videos:
        return Plan("no-video", {})
    for sub in subtitles:
        matches = []
        for stem, base in videos.items():
            if stem.parent == sub.parent and sub.stem.startswith(stem.name):
                tags = sub.stem[len(stem.name):].lower()
                if _LANG.fullmatch(tags):
                    matches.append(base + tags + sub.suffix.lower())
        if len(matches) != 1:
            return Plan("sidecar", {})
        targets[str(sub)] = matches[0]
    if any(len(part.encode()) > NAME_BYTES for target in targets.values() for part in target.split("/")):
        return Plan("length", {})
    if len({unicodedata.normalize("NFKC", t).casefold() for t in targets.values()}) != len(paths):
        return Plan("collision", {})
    return Plan(None, targets)
