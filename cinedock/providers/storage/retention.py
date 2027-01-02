"""人工确认只适用于任务目录内能按原名对应的已落盘文件。"""
from __future__ import annotations

import hashlib
import json

from ...core.contracts import NeedsManual


def retention_plan(manifest: dict, actual: list[dict]) -> tuple[dict, list[dict]]:
    expected = {f['name']: f for f in manifest['files']}
    found = {f['name']: f for f in actual}
    if not found:
        raise NeedsManual('任务目录没有已落盘的文件，不能人工确认')
    if (len(expected) != len(manifest['files']) or len(found) != len(actual)
            or len({f['id'] for f in actual}) != len(actual)
            or not found.keys() <= expected.keys()
            or any(f['is_dir'] or type(f.get('size')) is not int or f['size'] <= 0 for f in actual)):
        raise NeedsManual('任务目录含重名、大小未知、空文件、子目录或清单外的文件，不能安全确认')

    landed = [found[name] for name in expected if name in found]
    # 将用户确认绑定到实际文件 ID、名称、大小和可用的 SHA1。115 列表顺序变化不影响确认。
    facts = [manifest['staging_cid'], [[f['id'], f['name'], f['size'], f.get('sha1')] for f in landed]]
    revision = hashlib.sha256(json.dumps(facts, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    files = [
        {'name': f['name'], 'size': f['size'], 'expected_size': expected[f['name']].get('size'),
         'sha1_mismatch': bool((sha1 := expected[f['name']].get('sha1'))
                               and sha1.upper() != (f.get('sha1') or '').upper())}
        for f in landed
    ]
    return {'revision': revision, 'files': files, 'missing': sorted(expected.keys() - found.keys())}, landed
