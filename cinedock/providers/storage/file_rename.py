"""Apply explicit renames only to IDs from a persisted, verified transfer receipt."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable

from ...core.contracts import NeedsManual
from ...core.file_selection import file_name_key


def _target_matches(name: str, target: str) -> bool:
    stem, sep, ext = name.rpartition('.')
    wanted, dot, suffix = target.rpartition('.')
    # 115 may keep its own capitalization of the extension.
    return (stem, sep, ext.lower()) == (wanted, dot, suffix.lower())


def rename_verified(
    files: list[dict], landed: list[dict], read_dir: Callable[[], list[dict]], rename: Callable[[int, str], None],
) -> list[dict]:
    """Receipt and manifest share the same order (including files accepted after partial landing)."""
    if len(files) != len(landed) or len({file['id'] for file in landed}) != len(landed):
        raise NeedsManual('落地回执与转存清单无法一一对应，未执行重命名')
    plan = [(file, source.get('rename_to')) for source, file in zip(files, landed, strict=True)]

    def inspect() -> tuple[list[dict], list[tuple[int, str]]]:
        actual = read_dir()
        by_id = {file['id']: file for file in actual}
        by_name = defaultdict(set)
        for file in actual:
            by_name[file_name_key(file['name'])].add(file['id'])
        verified, pending = [], []
        for previous, target in plan:
            fid, original = previous['id'], previous['name']
            found = by_id.get(fid)
            if not found or found['is_dir'] or found['size'] != previous['size'] or (
                previous.get('sha1') and (found.get('sha1') or '').upper() != previous['sha1'].upper()
            ):
                raise NeedsManual(f'已核验的文件「{original}」已不在任务目录或内容不一致，无法重命名')
            matched_target = target is not None and _target_matches(found['name'], target)
            if found['name'] != original and not matched_target:
                raise NeedsManual(f'「{original}」的当前文件名与回执或目标不一致，请检查任务目录')
            if target is not None:
                if by_name[file_name_key(target)] - {fid}:
                    raise NeedsManual(f'任务目录中已存在「{target}」，不会覆盖')
                if not matched_target:
                    pending.append((int(fid), target))
            verified.append(found)
        return verified, pending

    verified, pending = inspect()
    if not pending:
        return verified  # 上次已改名，或 115 已使用了目标名（扩展名大小写不影响）
    for fid, target in pending:
        rename(fid, target)
    verified, remaining = inspect()
    if remaining:
        raise RuntimeError(f'115 读回尚未确认新文件名「{remaining[0][1]}」')
    return verified
