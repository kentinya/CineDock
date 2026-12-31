"""Conservative filename inference using other files in the same share/folder."""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict

from ...core.media import episode_of, season_of, strip_ext

_HAN = r'[\u3400-\u9fff]'
_GLUED = re.compile(rf'(?P<title>.*{_HAN})(?P<ep>[0-9]{{1,3}})$')
_QUALITY = re.compile(r'(?i)(?P<title>.+?)[ ._-]+(?P<ep>[0-9]{1,4})[ ._-]+'
                      r'(?P<tail>(?:4k|uhd|2160[pi]|1080[pi]|720p|576p|480p)(?![a-z0-9]).*)$')
_REPEATED = re.compile(r'(?P<again>[0-9]{1,4})-(?P<ep>[0-9]{1,4})[. _]+\D')
_TOTAL = re.compile(r'(?i)(?P<title>.+?)[ ._-]+(?P<ep>[0-9]{1,4})_(?P<total>[0-9]{1,4})'
                    r'(?P<tail>(?:\s+-\s+\D.*)?)$')
_ROMAN = re.compile(r'(?i)(?P<title>.+?)[ ._-]+(?P<part>[ivx]{1,6})EP(?P<ep>[0-9]{1,4})(?![a-z0-9])')
_PARTS = dict(zip(('i', 'ii', 'iii', 'iv', 'v', 'vi', 'vii', 'viii', 'ix', 'x'), range(1, 11), strict=True))
_COPY = re.compile(r'(?P<title>.+?)\s+\((?P<ep>[0-9]{1,4})\)$')
_BAD_EPISODES = {480, 576, 720, 1080, 2160}


def _normalized(text: str) -> str:
    return unicodedata.normalize('NFKC', text).strip().casefold()


def _candidate(stem: str):
    """Return (template, episode, possible part, manual only) for narrowly scoped legacy naming styles."""
    if match := _ROMAN.search(stem):
        part = _PARTS.get(match['part'].lower())
        if part:
            return ('roman', match['title'], part), int(match['ep']), part, False
    if match := _REPEATED.match(stem):
        if int(match['again']) == int(match['ep']):
            return ('repeated',), int(match['ep']), None, False
    if match := _TOTAL.fullmatch(stem):
        ep, total = int(match['ep']), int(match['total'])
        if 1 <= ep <= total <= 500 and total not in _BAD_EPISODES:
            return ('total', match['title'], total, match['tail']), ep, None, False
    if match := _QUALITY.fullmatch(stem):
        return ('quality', match['title'], match['tail']), int(match['ep']), None, False
    if match := _GLUED.fullmatch(stem):
        return ('glued', match['title']), int(match['ep']), None, False
    if match := _COPY.fullmatch(stem):
        return ('copy', match['title']), int(match['ep']), None, True
    return None


def infer_episodes(videos: list[dict], season: int | None, *, preview: bool = False) -> dict[str, tuple[int | None, int]]:
    """Only infer from a consistent template with >=3 distinct episodes; never infer from list order.

    Roman parts need independent season evidence (a folder/filename season, or a declared season and
    the only part in the share agrees with the declared season). Parenthesized copy numbers are suggestions for manual review only.
    """
    groups = defaultdict(list)
    parts = set()
    for item in videos:
        name = item['name']
        if episode_of(name)[1] is not None:
            continue
        candidate = _candidate(strip_ext(_normalized(name)))
        if not candidate:
            continue
        template, ep, part, manual_only = candidate
        if not 1 <= ep <= 5000 or ep in _BAD_EPISODES or 1900 <= ep <= 2099:
            continue
        folder = tuple(item.get('folder') or ())
        explicit_season = season_of(name)
        if explicit_season is None:
            explicit_season = next((s for name in reversed(folder) if (s := season_of(name)) is not None), None)
        groups[(folder, template)].append((str(item['id']), ep, explicit_season, part, manual_only))
        if part:
            parts.add(part)

    result = {}
    for (_, template), rows in groups.items():
        episodes = {row[1] for row in rows}
        if len(episodes) < 3 or len(episodes) != len(rows):
            continue
        for file_id, ep, explicit, part, manual_only in rows:
            if explicit is None and part:
                if not preview and (season != part or len(parts) != 1):
                    continue
                explicit = part
            # x_21 is evidence for an episode and a total, never for an inferred later season.
            if not preview and template[0] == 'total' and explicit is None and season not in (None, 1):
                continue
            if preview or not manual_only:
                result[file_id] = (explicit, ep)
    return result
