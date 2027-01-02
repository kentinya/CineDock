"""Manual file review. A selection applies only to the exact catalog the operator saw."""
from __future__ import annotations

import hashlib
import json
import re

from ...core.contracts import AlreadyStored, NeedsManual, PipelineContext
from ...core.file_selection import MAX_FILE_COVERAGE, file_name_key, validate_choices
from ...core.media import episode_of, is_episodic, manifest_episode_pairs, parse_episodes_in_filename, summarize_pairs
from .episode_names import infer_episodes

_PRIMARY = re.compile(r'(?i)(?<![a-z0-9])S(\d{1,2})[ ._-]*EP?(\d{1,4})(?![a-z0-9])')
_ALTERNATE_SUFFIX = re.compile(r'(?i)\[EP?\d{1,4}\](?=\.[a-z0-9]+$)')


def _catalog(videos: list[dict]) -> dict[str, dict]:
    catalog = {str(f['id']): f for f in videos}
    if len(catalog) != len(videos):
        raise NeedsManual('分享内文件标识重复，无法安全选择')
    return catalog


def _revision(catalog: dict[str, dict]) -> str:
    facts = [[key, f['name'], f.get('size'), f.get('sha1'), f.get('folder') or []]
             for key, f in sorted(catalog.items())]
    return hashlib.sha256(json.dumps(facts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def verify_catalog(videos: list[dict], revision: str) -> dict[str, dict]:
    catalog = _catalog(videos)
    if revision != _revision(catalog):
        raise NeedsManual('分享文件清单已变更，请重新读取文件后选择')
    return catalog


def _evidence(name: str) -> tuple[list[tuple[int | None, int]], bool]:
    pairs, uncertain = parse_episodes_in_filename(name, max_span=MAX_FILE_COVERAGE)
    if pairs or uncertain:
        return pairs, uncertain
    season, episode = episode_of(name)
    return ([(season, episode)] if episode is not None else []), False


def _has_dual_numbering(name: str, pairs: list[tuple[int | None, int]]) -> bool:
    primary = _PRIMARY.findall(name)
    if len(primary) != 1 or len(pairs) != 1 or tuple(map(int, primary[0])) != pairs[0]:
        return False
    without_suffix, removed = _ALTERNATE_SUFFIX.subn('', name)
    # Only prefill the main number when the suffix is the only ambiguity, never a partial range.
    return bool(removed) and _evidence(without_suffix) == (pairs, False)


def describe_files(ctx: PipelineContext, videos: list[dict]) -> dict:
    catalog = _catalog(videos)
    parsed = ctx.parsed
    episodic = is_episodic(parsed, ctx.meta.get('tmdb'))
    default_season = parsed.season if parsed.season is not None else 1
    inferred = infer_episodes(videos, parsed.season, preview=True) if episodic else {}
    evidence = {key: _evidence(file['name']) for key, file in catalog.items()} if episodic else {}
    marked = {season for pairs, _ in evidence.values() for season, _ in pairs if season is not None}
    marked.update(season for season, _ in inferred.values() if season is not None)
    if parsed.season is None and len(marked) == 1:
        default_season = next(iter(marked))
    files = []
    for key, f in catalog.items():
        pairs, uncertain = evidence.get(key, ([], False))
        suggested = inferred.get(key) if not pairs and not uncertain else None
        if suggested:
            pairs = [suggested]
        ambiguous_season = parsed.season is None and len(marked) > 1 and any(s is None for s, _ in pairs)
        dual_numbering = uncertain and _has_dual_numbering(f['name'], pairs)
        coverage = [[default_season if season is None else season, ep] for season, ep in pairs]
        prefill = (not ambiguous_season and (not uncertain or dual_numbering)
                   and 1 <= len(coverage) <= MAX_FILE_COVERAGE
                   and all(0 <= season <= 99 and 1 <= ep <= 5000 for season, ep in coverage))
        files.append({
            'id': key, 'name': f['name'], 'size': f.get('size'), 'folder': f.get('folder') or [],
            'pairs': coverage,
            'review': uncertain or ambiguous_season or suggested is not None,
            'primary_numbering': dual_numbering,
            'prefill': prefill,
        })
    return {'version': ctx.version, 'revision': _revision(catalog), 'episodes': episodic, 'files': files}


def _check_rename_collisions(files: list[dict]) -> None:
    # No swaps or replacing another selected file, even if that file also has a new name.
    originals: dict[str, set[str]] = {}
    for file in files:
        originals.setdefault(file_name_key(file['name']), set()).add(file['id'])
    for file in files:
        if (target := file.get('rename_to')) and originals.get(file_name_key(target), set()) - {file['id']}:
            raise NeedsManual(f'新文件名「{target}」与另一个选中文件冲突，请换一个名字')


def select_files(ctx: PipelineContext, videos: list[dict], plan: dict) -> dict:
    try:
        validate_choices(plan['files'])
    except ValueError as exc:
        raise NeedsManual(str(exc)) from exc
    catalog = verify_catalog(videos, plan['revision'])
    parsed = ctx.parsed
    episodic = is_episodic(parsed, ctx.meta.get('tmdb'))
    tracker = ctx.raw.extra.get('episode_tracker')
    allowed = {tuple(pair) for pair in tracker['pairs']} if tracker else None
    if ctx.source_rule.get('episodes_from') == 'message' and parsed.episodes:
        scope = set(parsed.episodes)
        if allowed is not None:
            allowed = {(s, ep) for s, ep in allowed if ep in scope and parsed.season in (None, s)}
    else:
        scope = None
    stored = {tuple(pair) for pair in ctx.ns('storage').get('stored_episodes', [])}
    files, names = [], set()
    for item in plan['files']:
        source = catalog.get(item['id'])
        if source is None:
            raise NeedsManual('选中的文件已不在分享的正片清单中')
        name = source['name']
        pairs = {tuple(pair) for pair in item['pairs']}
        if episodic and not pairs:
            raise NeedsManual(f'请为「{name}」指定覆盖的季集')
        if not episodic and pairs:
            raise NeedsManual('电影不应指定季集，请修正识别结果后重新选择')
        outside_tracker = allowed is not None and not pairs.issubset(allowed)
        outside_message = scope is not None and any(ep not in scope or parsed.season not in (None, s) for s, ep in pairs)
        if outside_tracker or outside_message:
            raise NeedsManual(f'「{name}」包含本次范围以外的季集，不能转存')
        detected, uncertain = _evidence(name) if episodic else ([], False)
        if uncertain:
            wide, wide_uncertain = parse_episodes_in_filename(name, max_span=5000)
            if not wide_uncertain and len(wide) > MAX_FILE_COVERAGE:
                raise NeedsManual(f'「{name}」超出单文件可确认的 {MAX_FILE_COVERAGE} 集上限，请选择逐集文件')
        if len(detected) > 1 and not uncertain:
            exact = {(s, ep) for s, ep in detected if s is not None}
            if not exact.issubset(pairs) or {ep for _, ep in pairs} != {ep for _, ep in detected} \
                    or len(pairs) != len(detected):
                raise NeedsManual(f'「{name}」是单文件多集，请按完整覆盖范围选择，不能只转其中几集')
        if pairs and pairs.issubset(stored):
            continue
        if pairs & stored:
            raise NeedsManual(f'「{name}」已入库一部分集，无法单独转存其中的缺集；请选择逐集文件')
        if name in names:
            raise NeedsManual(f'选中的文件重名「{name}」，不能在同一个任务目录核验')
        names.add(name)
        if (target := item.get('rename_to')) and target != name:
            if target.rpartition('.')[2].lower() != name.rpartition('.')[2].lower() or '.' not in target:
                raise NeedsManual(f'「{name}」重命名必须保留原扩展名')
            source = {**source, 'rename_to': target}
        if len(pairs) == 1:
            season, ep = next(iter(pairs))
            files.append({**source, 'season': season, 'episode': ep})
        else:
            files.append({**source, **({'pairs': [list(pair) for pair in sorted(pairs)]} if pairs else {})})
    if not files:
        raise AlreadyStored('所选文件覆盖的各集均已入库')
    if not episodic and len(files) != 1:
        raise NeedsManual('请选择一个电影正片文件')
    _check_rename_collisions(files)
    pairs = manifest_episode_pairs(files)
    season, episodes = summarize_pairs(pairs)
    return {'files': files, 'season': season, 'episodes': episodes, 'pairs': pairs}
