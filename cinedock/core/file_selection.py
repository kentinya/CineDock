"""Limits and input validation shared by the review API and the transfer worker."""
from __future__ import annotations

MAX_FILE_COVERAGE = 500
MAX_SELECTED_FILES = 2000


def validate_choices(files: list[dict]) -> None:
    """Validate request coverage before enqueuing it; the worker will also validate the fresh catalog."""
    if not 1 <= len(files) <= MAX_SELECTED_FILES:
        raise ValueError(f'请选择 1–{MAX_SELECTED_FILES} 个要转存的文件')
    ids, pairs = set(), set()
    for file in files:
        file_id, coverage = file['id'], file['pairs']
        if not file_id or file_id in ids:
            raise ValueError('不能重复选择同一个文件')
        ids.add(file_id)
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
