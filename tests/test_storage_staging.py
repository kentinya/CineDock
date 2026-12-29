"""转存任务目录的命名、兼容性和冲突保护。"""
from __future__ import annotations

import unittest
from unittest.mock import Mock

from cinedock.core.contracts import ParsedResource, PipelineContext, RawMessage
from cinedock.providers.storage.staging import ensure_task_directory


class TestTaskDirectory(unittest.TestCase):
    def setUp(self):
        self.ctx = PipelineContext(RawMessage('@test', '1', ''), parsed=ParsedResource())
        self.suffix = f' [cinedock-{self.ctx.task_id}]'

    def test_safe_title_is_trimmed_without_cutting_task_marker(self):
        self.ctx.parsed.title = '../好剧\\新作：\x00\n' + '新🎬' * 100
        self.ctx.ns('tmdb').update(matched=True, tmdbid='286160')
        mkdir = Mock(return_value=42)
        self.assertEqual(ensure_task_directory(self.ctx, [], mkdir), 42)
        name = mkdir.call_args.args[0]
        self.assertTrue(name.startswith('好剧 新作： 新🎬'))
        self.assertTrue(name.endswith(' [tmdbid-286160]' + self.suffix))
        self.assertLessEqual(len(name.encode('utf-8')), 180)
        self.assertNotRegex(name, r'[\\/:*?"<>|\x00-\x1f]')

    def test_missing_or_invalid_title_uses_a_visible_fallback(self):
        for title in (None, '.../|'):
            with self.subTest(title=title):
                self.ctx.parsed.title = title
                mkdir = Mock(return_value=42)
                self.assertEqual(ensure_task_directory(self.ctx, [], mkdir), 42)
                mkdir.assert_called_once_with('未识别作品' + self.suffix)

    def test_only_a_valid_matched_tmdb_id_is_added(self):
        self.ctx.parsed.title = '片名'
        self.ctx.parsed.raw_fields['tmdbid'] = 123
        for matched, tmdb_id in [(False, 456), (True, '0'), (True, '456/789'), (True, None)]:
            with self.subTest(matched=matched, tmdb_id=tmdb_id):
                self.ctx.ns('tmdb').update(matched=matched, tmdbid=tmdb_id)
                mkdir = Mock(return_value=42)
                ensure_task_directory(self.ctx, [], mkdir)
                mkdir.assert_called_once_with('片名' + self.suffix)

    def test_conflicts_never_create_or_select_a_directory(self):
        legacy = {'id': 1, 'name': f'.cinedock-{self.ctx.task_id}', 'is_dir': True}
        named = {'id': 2, 'name': '片名' + self.suffix, 'is_dir': True}
        for siblings in ([legacy, named], [{**named, 'is_dir': False}]):
            with self.subTest(siblings=siblings):
                mkdir = Mock()
                with self.assertRaisesRegex(RuntimeError, '目录名称冲突'):
                    ensure_task_directory(self.ctx, siblings, mkdir)
                mkdir.assert_not_called()
