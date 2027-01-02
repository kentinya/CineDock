"""Limits and input validation shared by the review API and the transfer worker."""
from __future__ import annotations

import re
import unicodedata

MAX_FILE_COVERAGE = 500
MAX_SELECTED_FILES = 2000
MAX_RENAME_BYTES = 255
_BAD_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def file_name_key(name: str) -> str:
    return unicodedata.normalize('NFC', name).casefold()


def validate_rename(name: str) -> None:
    """A portable filename, never a path or a hidden file."""
    if (not isinstance(name, str) or not name or name != name.strip() or name.startswith('.')
            or name.endswith('.') or _BAD_FILENAME.search(name) or len(name.encode('utf-8')) > MAX_RENAME_BYTES):
        raise ValueError(f'新文件名不能包含路径、特殊符号或首尾空格，且最多 {MAX_RENAME_BYTES} 字节')


def validate_choices(files: list[dict]) -> None:
    """Validate request coverage before enqueuing it; the worker will also validate the fresh catalog."""
    if not 1 <= len(files) <= MAX_SELECTED_FILES:
        raise ValueError(f'请选择 1–{MAX_SELECTED_FILES} 个要转存的文件')
    ids, pairs, targets = set(), set(), set()
    for file in files:
        file_id, coverage = file['id'], file['pairs']
        if not file_id or file_id in ids:
            raise ValueError('不能重复选择同一个文件')
        ids.add(file_id)
        target = file.get('rename_to')
        if target is not None:
            validate_rename(target)
            key = file_name_key(target)
            if key in targets:
                raise ValueError(f'新文件名重复：「{target}」')
            targets.add(key)
        if len(coverage) > MAX_FILE_COVERAGE:
            raise ValueError(f'单个文件最多可指定 {MAX_FILE_COVERAGE} 集')
        for season, ep in coverage:
            pair = (season, ep)
            if type(season) is not int or type(ep) is not int or not (0 <= season <= 99 and 1 <= ep <= 5000):
                raise ValueError('季号须为 0–99，集号须为 1–5000')
            if pair in pairs:
                raise ValueError(f'S{season:02d}E{ep:02d} 重复选择；每集只能选一个文件')
            pairs.add(pair)
    if len(pairs) > 10000:
        raise ValueError('选择的总集数过多，请分批处理')
