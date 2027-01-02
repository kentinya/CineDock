"""存储 Provider：转存与中断恢复、选集、目录浏览。"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from urllib.error import HTTPError

from p115client import check_response as sdk_check_response
from urllib3_future.exceptions import MaxRetryError, ReadTimeoutError

from cinedock.core import works
from cinedock.providers.storage.auth115 import CredentialStore
from cinedock.core.contracts import (
    ParsedResource, PipelineContext, RawMessage, StorageBrowseError, StorageBusy, TaskState, TransferUncertain,
)
from cinedock.core.pipeline import Pipeline
from cinedock.core.registry import Registry, discover
from cinedock.core.service import ConflictError, ManagementService
from cinedock.core.store import Store
from cinedock.core.worker import Worker
from cinedock.providers import dryrun
from cinedock.providers.storage import cloud, drive, p115
from cinedock.providers.storage.drive import DirectoryMissing, ListingIncomplete, browse_dirs, list_dir
from cinedock.providers.storage.p115 import P115Storage
from cinedock.providers.storage.selection import _select_video_items, verified_files
from tests.fakes import deliver_all


def sdk_error(resp):
    """真实 SDK 对这份失败回应抛出的异常。"""
    try:
        sdk_check_response(dict(resp))
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError(f'不是失败的回应：{resp}')


class Cloud:
    def __init__(self):
        self.lock = threading.RLock()
        self.items = {
            1: self.directory(1, 0, 'library'),
            2: self.directory(2, 0, 'other-library'),
        }
        self.next_id = 100
        self.shares = {}
        self.share_gone = {}  # 分享码 -> 不可用原因（如「链接已过期」）
        self.calls = []
        self.receive_mode = {}
        self.landing = {}  # 暂存目录 -> [还要被查看几次, 待落地文件, 届时消失的临时项 ID]
        self.barrier = None
        self.before_receive = None
        self.before_mutation = None
        self.fail_move_after_effect = False
        self.ignore_move = False
        self.fail_delete = None  # 'before'：请求失败未生效；'after'：已删除但响应中断；'ignore'：返回成功却没删
        self.cloud_tasks = {}  # 云下载任务：哈希 -> 任务（与 115 返回的字段一致）
        self.cloud_mode = {}   # 哈希 -> 'instant'（115 已有，马上到）/'slow'（下载中）/'fail'（下载失败）
        self.before_listing = None  # 列目录前的回调 (cid, offset)，模拟列目录期间网盘被别的程序改动
        self.share_page_cap = None  # 列分享时 115 每页最多返回几条（None 不截）
        self.share_snap_failure = None  # 查分享时 115 的失败回应（如登录失效、风控），None 正常回应
        self.task_list_failure = None   # 查云下载任务时 115 的失败回应
        self.task_del_failure = None    # 删云下载任务记录时 115 的失败回应
        self.filesystems = 0  # 建过几个 P115FileSystem

    @staticmethod
    def directory(fid, pid, name):
        return {'id': fid, 'parent_id': pid, 'name': name, 'is_dir': True, 'size': 0}

    def add(self, item, pid):
        with self.lock:
            self.next_id += 1
            fid = self.next_id
            self.items[fid] = {**item, 'id': fid, 'parent_id': pid, 'pickcode': f'pc{fid}'}
            return dict(self.items[fid])

    def add_share(self, code, *names):
        self.shares[code] = [
            {'id': str(500 + i), 'parent_id': 0, 'name': name, 'size': 123 + i,
             'sha1': f'{i + 1:040X}', 'is_dir': False}
            for i, name in enumerate(names)
        ]

    def children(self, pid):
        if not isinstance(pid, int):
            raise AssertionError('SDK 的字符串参数是路径；文件 ID 必须传 int')
        with self.lock:
            return [dict(x) for x in self.items.values() if x['parent_id'] == pid]

    def land(self, pid):
        """模拟 115 后台落地：转存被接受后，目录要再被查看几次文件才出现。"""
        with self.lock:
            pending = self.landing.get(pid)
            if pending:
                pending[0] -= 1
                if pending[0] <= 0:
                    _, items, temporary = self.landing.pop(pid)
                    for item in items:
                        self.add(item, pid)
                    for fid in temporary:
                        self.items.pop(fid)

    def sdk(self):
        cloud = self
        module = types.ModuleType('p115client')
        module.P115Client = lambda cookies: cloud

        class FS:
            # 只用来取属性：CineDock 自己逐页列目录（drive.list_dir），建目录、改名、移动走凭证中心
            def __init__(self, client):
                assert getattr(client, 'target', client) is cloud
                cloud.filesystems += 1

            # 与已核对的 p115client SDK 一致：第一个参数是必需的位置参数。
            def get_attr(self, id_or_path, /, *, refresh=False):
                assert isinstance(id_or_path, int) and refresh
                with cloud.lock:
                    return dict(cloud.items[id_or_path])

        module.P115FileSystem = FS
        module.check_response = sdk_check_response  # 真实 SDK 的回应检查：state 为 false 或 0 都抛 P115OSError
        return module

    def share_info(self, share_code, **kwargs):
        """链接没带访问码时查分享的访问码（与 115 webapi /share/shareinfo 的返回结构一致）。"""
        return {'state': True, 'data': {'share_code': share_code, 'receive_code': 'code'}}

    def share_receive(self, payload, **kwargs):
        """转存（与 115 webapi /share/receive 的参数一致：file_id 是逗号分隔的分享文件 ID）。"""
        code, to_pid = payload['share_code'], payload['cid']
        ids = str(payload['file_id']).split(',')
        if self.before_receive:
            self.before_receive(code, to_pid)
        if self.barrier:
            self.barrier.wait(timeout=5)
        with self.lock:
            self.calls.append(('receive', code, to_pid, ids))
            selected = [x for x in self.shares[code] if x['id'] in ids]
            mode = self.receive_mode.get(code)
            if mode == 'partial':
                selected = selected[:1]
            if mode == 'background':
                self.landing[to_pid] = [3, selected, []]
                return {'state': True}
            if mode == 'refused':  # 115 明确拒绝（回应 state 为 0，与开放平台一样），什么都没转存
                return {'state': 0, 'errno': 4100018, 'error': '接收失败，请稍后再试'}
            if mode == 'risk':  # 风控：请求没有执行
                return {'state': False, 'errno': 990009, 'error': '操作太频繁，请稍后再试'}
            if mode == 'login_expired':  # cookie 已失效：没登录的请求不会转存
                return {'state': False, 'errno': 99, 'error': '请重新登录'}
            if mode == 'not_landed':  # 115 接受了请求，文件却一直没到
                return {'state': True, 'errno': 0, 'error': ''}
            if mode == 'unsettled':  # 文件已到齐，但列表里暂时多一个临时目录
                for item in selected:
                    self.add(item, to_pid)
                temp = self.add(Cloud.directory(0, to_pid, '.receiving'), to_pid)
                self.landing[to_pid] = [2, [], [temp['id']]]
                return {'state': True}
            for item in selected:
                copied = self.add(item, to_pid)
                if mode == 'corrupt':
                    self.items[copied['id']]['sha1'] = 'wrong-hash'
            if mode == 'timeout':
                raise TimeoutError('转存成功，但响应中断')
            if mode == 'lost':
                for item in list(self.items.values()):
                    if item['parent_id'] == to_pid:
                        self.items.pop(item['id'])
                raise TimeoutError('请求超时，结果不明')
            if mode in ('busy', 'expired', 'rejected_after_landing'):
                error = '链接已过期' if mode == 'expired' else '接收失败，请稍后再试'
                if mode == 'expired':
                    self.share_gone[code] = error
                if mode != 'rejected_after_landing':
                    for item in list(self.items.values()):
                        if item['parent_id'] == to_pid:
                            self.items.pop(item['id'])
                # 与 p115client 一致：业务错误以 P115OSError(errno, 响应) 抛出
                raise OSError(5, {'state': False, 'error': error, 'errno': 4100018})
            return {'state': True}

    def fs_files(self, payload, **kwargs):
        """与 115 webapi /files 的返回一致，包括两个坑：目录不存在（或这个 ID 不是目录）时不报错，
        而是返回根目录的列表（cid 为 0）；offset 超过末尾时退回第一页（offset 为 0）。"""
        cid, offset, limit = payload['cid'], payload['offset'], payload['limit']
        if not isinstance(cid, int):
            raise AssertionError('目录 ID 必须传 int')
        if self.before_listing:
            self.before_listing(cid, offset)
        with self.lock:
            if cid and not (cid in self.items and self.items[cid].get('is_dir')):
                cid = 0
        if offset == 0 and cid:
            self.land(cid)
        children = self.children(cid)
        if offset >= len(children):
            offset = 0
        data = [{'cid': str(x['id']), 'pid': str(cid), 'n': x['name']} if x.get('is_dir') else
                {'fid': str(x['id']), 'cid': str(cid), 'n': x['name'], 's': x.get('size'), 'sha': x.get('sha1') or ''}
                for x in children[offset:offset + limit]]
        return {'state': True, 'cid': str(cid) if cid else 0, 'count': len(children), 'offset': offset,
                'limit': limit, 'data': data}

    # 与凭证中心 cookie 写路径使用的 webapi 方法签名一致。
    def fs_mkdir(self, payload):
        pid = payload['pid']
        if not isinstance(pid, int):
            raise AssertionError('mkdir 必须传入父目录 ID')
        if pid and not (pid in self.items and self.items[pid].get('is_dir')):
            return {'state': False, 'errno': 20009, 'error': '父目录不存在。'}
        made = self.add(Cloud.directory(0, pid, payload['cname']), pid)
        return {'state': True, 'file_id': made['id']}

    def fs_rename(self, pair):
        fid, name = pair
        if self.before_mutation:
            self.before_mutation('rename', fid)
        with self.lock:
            self.calls.append(('rename', fid, name))
            self.items[fid]['name'] = name
        return {'state': True}

    def fs_move(self, fid, pid=0):
        if self.before_mutation:
            self.before_mutation('move', fid)
        with self.lock:
            self.calls.append(('move', fid, pid))
            if not self.ignore_move:
                self.items[fid]['parent_id'] = pid
            if self.fail_move_after_effect:
                self.fail_move_after_effect = False
                raise TimeoutError('移动成功，但响应中断')
        return {'state': True}

    def fs_delete(self, ids):
        with self.lock:
            self.calls.append(('delete', list(ids)))
            fail, self.fail_delete = self.fail_delete, None
            if fail == 'busy':  # 115 同一时间只处理一个删除：这次被推迟，没有执行
                return {'state': False, 'errno': 990009, 'code': 990009, 'error': '删除[.cinedock-other]操作尚未执行完成，请稍后再试！'}
            if fail == 'before':
                raise TimeoutError('删除请求超时')
            if fail != 'ignore':
                for fid in ids:
                    self.items.pop(int(fid), None)
            if fail == 'after':
                raise TimeoutError('删除成功，但响应中断')
        return {'state': True}

    def share_snap(self, payload, **kwargs):
        """分享状态与一页条目（与 115 webapi /share/snap 的返回结构一致：文件有 fid，count 是这个目录的总条目数）。
        share_page_cap 模拟 115 把一页截得比请求的更短。"""
        code = payload['share_code']
        if self.share_snap_failure is not None:
            return self.share_snap_failure
        reason = self.share_gone.get(code)
        info = {'share_state': 7, 'forbid_reason': reason} if reason else {'share_state': 1, 'forbid_reason': ''}
        self.calls.append(('share_snap', code, payload.get('offset', 0)))
        items = self.shares.get(code, []) if not payload.get('cid') else []
        offset = payload.get('offset', 0)
        limit = min(payload['limit'], self.share_page_cap or payload['limit'])
        page = [{'fid': x['id'], 'cid': '0', 'n': x['name'], 's': x['size'], 'sha': x['sha1']}
                for x in items[offset:offset + limit]]
        return {'state': True, 'data': {'shareinfo': info, 'count': len(items), 'list': page}}

    def receives(self):
        return [x for x in self.calls if x[0] == 'receive']

    # 115 云下载（与 p115client 的 clouddownload_* 方法、115 的返回结构一致）
    def clouddownload_task_add_urls(self, payload):
        stage, results = int(payload['wp_path_id']), []
        for key in sorted(k for k in payload if k.startswith('url[')):
            url = payload[key]
            _, _, name, size, digest, _ = url.split('|', 5)
            with self.lock:
                self.calls.append(('cloud_add', digest, stage))
                if digest in self.cloud_tasks:
                    results.append({'state': False, 'errcode': 10008, 'info_hash': digest, 'url': url,
                                    'error_msg': '任务已存在，请勿输入重复的链接地址'})
                    continue
                mode = self.cloud_mode.get(digest, 'instant')
                status = {'instant': 2, 'slow': 1, 'fail': -1}[mode]
                self.cloud_tasks[digest] = {'info_hash': digest, 'name': name, 'size': int(size), 'status': status,
                                            'percentDone': 100 if status == 2 else 40, 'wp_path_id': str(stage)}
                if mode == 'instant':
                    self.add({'name': name, 'size': int(size), 'sha1': None, 'is_dir': False}, stage)
                results.append({'state': True, 'errcode': 0, 'info_hash': digest, 'url': url})
        ok = all(r['state'] for r in results)
        return {'state': ok, 'data': {'state': ok, 'result': results}}

    def clouddownload_task_list(self, payload):
        if self.task_list_failure is not None:
            return self.task_list_failure
        with self.lock:
            return {'state': True, 'page': 1, 'page_count': 1, 'tasks': [dict(t) for t in self.cloud_tasks.values()]}

    def clouddownload_task_del(self, payload):
        if self.task_del_failure is not None:
            return self.task_del_failure
        with self.lock:
            hashes = [v for k, v in payload.items() if k.startswith('hash[')]
            self.calls.append(('cloud_del', sorted(hashes), payload['flag']))
            for digest in hashes:
                self.cloud_tasks.pop(digest, None)
        return {'state': True}

    def cloud_finish(self, digest):
        """慢的云下载下完了：文件出现在保存目录里。"""
        with self.lock:
            task = self.cloud_tasks[digest]
            task.update(status=2, percentDone=100)
            self.add({'name': task['name'], 'size': task['size'], 'sha1': None, 'is_dir': False},
                     int(task['wp_path_id']))


class NoWaitGate:
    """限流器不真的等（风控冷却照常检查，见 rate._TrafficMixin._wait_for_request）。"""

    def acquire(self, qps):
        pass


class GovernedCloud:
    """像托管客户端（rate._TrafficMixin._managed_client_class）一样：每次调用 115 接口都经过凭证中心的请求治理——
    冷却期间不发，回应是风控时进入全局冷却并抛 RiskRefused。"""

    def __init__(self, cloud, store):
        self.target, self._store = cloud, store

    def __getattr__(self, name):
        attr = getattr(self.target, name)
        if not name.startswith(('share_', 'fs_', 'clouddownload_')):
            return attr
        lane = 'share' if name.startswith('share_') else 'cookie'
        return lambda *args, **kwargs: self._store._governed(lane, lambda: attr(*args, **kwargs))


class CloudCredentials(CredentialStore):
    """真实凭证中心的 cookie 读写路径与请求治理，只把 SDK 客户端换成内存网盘。"""

    def __init__(self, cloud, path):
        super().__init__(path)
        self._gates = {lane: NoWaitGate() for lane in self._gates}
        self._client = GovernedCloud(cloud, self)

    @property
    def has_cookie(self):
        return True

    def cookie_client(self):
        return self._client

    def end_cooldown(self):
        """风控冷却结束（模拟时间过去）。"""
        with self._cooldown_lock:
            self._cooldown_until = 0.0


class TestLandingVerification(unittest.TestCase):
    def setUp(self):
        self.expected = {'name': 'EP31.TS', 'size': 2966060772, 'sha1': 'a' * 40, 'is_dir': False}
        self.actual = {**self.expected, 'name': 'EP31.ts', 'sha1': 'A' * 40}

    def test_extension_case_change_needs_same_basename_size_and_hash(self):
        self.assertEqual(verified_files([self.expected], [self.actual]), [self.actual])
        for changes in ({'name': 'ep31.ts'}, {'name': 'EP31.mkv'}, {'size': 2966060771},
                        {'sha1': 'B' * 40}, {'sha1': None}):
            with self.subTest(changes=changes), self.assertRaises(TransferUncertain):
                verified_files([self.expected], [{**self.actual, **changes}])
        for changes in ({'size': None}, {'sha1': None}, {'sha1': 'not-a-sha1'}):
            with self.subTest(changes=changes), self.assertRaises(TransferUncertain):
                verified_files([{**self.expected, **changes}], [{**self.actual, **changes}])

    def test_exact_names_take_priority_over_extension_case_matches(self):
        exact = {**self.expected, 'name': 'EP31.Ts'}
        self.assertEqual(verified_files([self.expected, exact], [exact, self.actual]), [self.actual, exact])
        with self.assertRaises(TransferUncertain) as error:
            verified_files([self.expected, exact], [self.actual])
        self.assertIsNone(getattr(error.exception, 'partial', None))  # 无法判断哪一个文件到了
        with self.assertRaises(TransferUncertain):
            verified_files([self.expected, {**exact, 'name': 'EP32.TS'}], [self.actual, exact])


class TestTransferRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.cloud = Cloud()
        self.sdk = patch.dict('sys.modules', {'p115client': self.cloud.sdk()})
        self.sdk.start()
        self.no_wait = patch.object(p115, 'LANDING_WAIT', 0)  # 部分落地的用例不真的等待
        self.no_wait.start()
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / 'tasks.db'
        self.store = Store(self.db_path)
        self.credentials = CloudCredentials(self.cloud, Path(self.tempdir.name) / 'credentials.json')
        self.storage = P115Storage(auth=self.credentials)
        self.reg = Registry()
        self.reg.add_provider('storage', self.storage)
        self.cfg = {'save_dirs': {'默认': '1', '新目录': '2'}, 'defaults': {'save_to': '默认'}, 'providers': {'notify': []}}
        self.pipeline = Pipeline(self.reg, self.store, self.cfg)
        self.service = ManagementService(self.store, self.pipeline, config_path=Path(self.tempdir.name) / 'config.yaml')

    def tearDown(self):
        self.store.close()
        self.tempdir.cleanup()
        self.no_wait.stop()
        self.sdk.stop()
        self.env.stop()

    def task(self, code='share', *, title='剧集', episodes=(1,), alias='默认'):
        ctx = PipelineContext(RawMessage('@bot', str(len(self.store.list_tasks())), 'message'))
        ctx.parsed = ParsedResource(is_media=True, media_type='tv', title=title,
                                    year=2026, season=1, episodes=list(episodes), share_code=code)
        ctx.save_dir_alias = alias
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)
        return ctx

    async def execute(self, ctx):
        await self.pipeline.execute_save(self.store.get_task(ctx.task_id))
        return self.store.get_task(ctx.task_id)

    def reopen(self):
        self.store.close()
        self.store = Store(self.db_path)
        self.pipeline = Pipeline(self.reg, self.store, self.cfg)
        self.service = ManagementService(self.store, self.pipeline, config_path=Path(self.tempdir.name) / 'config.yaml')
        self.store.recover_interrupted()

    async def review_task(self, code, *names, episodes=(1,)):
        self.cloud.add_share(code, *names)
        failed = await self.execute(self.task(code, episodes=episodes))
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn('select_files', self.service.task_actions(failed))
        return failed, await self.service.review_files(failed.task_id)

    def queue_review(self, ctx, review, files):
        self.service.queue_file_selection(ctx.task_id, version=review['version'],
                                          revision=review['revision'], files=files)

    async def test_manual_episode_variant_selection_does_not_send_from_web(self):
        ctx, review = await self.review_task('share', 'S01E01.1080p.mkv', 'S01E01.2160p.mkv')
        self.assertEqual([file['pairs'] for file in review['files']], [[[1, 1]], [[1, 1]]])
        prior_calls = list(self.cloud.calls)
        self.queue_review(ctx, review, [{'id': '501', 'pairs': [[1, 1]]}])
        self.assertEqual(self.cloud.calls, prior_calls)
        self.assertEqual((await self.execute(ctx)).result['saved_files'], ['S01E01.2160p.mkv'])
        self.assertEqual(self.cloud.receives()[0][3], ['501'])

    async def test_dual_numbering_requires_confirmation_of_the_displayed_primary(self):
        name = '凡人修仙传 - S01E133 - 外海风云09 [e104].mp4'
        ctx, review = await self.review_task('share', name)
        file, = review['files']
        self.assertTrue(file['review'])
        self.assertTrue(file['primary_numbering'])
        self.assertTrue(file['prefill'])
        self.assertEqual(file['pairs'], [[1, 133]])
        self.queue_review(ctx, review, [{'id': file['id'], 'pairs': file['pairs']}])
        self.assertEqual((await self.execute(ctx)).episode_pairs(), [(1, 133)])

    async def test_manual_rename_only_changes_the_verified_copy(self):
        original = '剧集 - S01E133 [e104].mp4'
        target = '剧集 - S01E104.mp4'
        ctx, review = await self.review_task('share', original)
        prior_calls = list(self.cloud.calls)
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 104]], 'rename_to': target}])
        self.assertEqual(self.cloud.calls, prior_calls)

        def before_rename(op, fid):
            if op == 'rename':
                checkpoint = self.store.get_task(ctx.task_id)
                self.assertEqual(checkpoint.state, TaskState.STORED)
                self.assertTrue(checkpoint.ns('storage')['rename_pending'])
                item, = checkpoint.result['landed']
                self.assertEqual(int(item['id']), fid)
                self.assertEqual(item['name'], original)

        self.cloud.before_mutation = before_rename
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], [target])
        self.assertEqual(self.cloud.children(done.result['staging_cid'])[0]['name'], target)
        self.assertEqual(self.cloud.shares['share'][0]['name'], original)
        self.assertEqual(self.store.stored_episode_pairs(works.of(ctx.parsed, {}), '1', 'p115'), [[1, 104]])

    async def test_manual_rename_uncertain_write_recovers_without_another_receive_or_rename(self):
        ctx, review = await self.review_task('share', '剧集 - S01E104 [e99].mp4')
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 104]], 'rename_to': '剧集.S01E104.mp4'}])
        rename = self.cloud.fs_rename

        def timed_out(pair):
            rename(pair)
            raise TimeoutError('changed the name but could not return the response')

        with patch.object(self.cloud, 'fs_rename', side_effect=timed_out):
            failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertEqual(failed.ns('task')['retry_from'], TaskState.STORED.value)
        self.assertIn('不会重新转存', self.store.get_task_record(ctx.task_id)['error'])
        self.reopen()
        await self.service.retry(ctx.task_id)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], ['剧集.S01E104.mp4'])
        self.assertEqual(len(self.cloud.receives()), 1)
        self.assertEqual(sum(call[0] == 'rename' for call in self.cloud.calls), 1)

    async def test_manual_rename_cannot_target_another_selected_file_or_change_extension(self):
        ctx, review = await self.review_task('share', '剧集 - S01E01 [e99].mkv', '剧集.S01E02.mkv')
        picks = [{'id': '500', 'pairs': [[1, 1]]}, {'id': '501', 'pairs': [[1, 2]]}]
        for target, error in [('剧集.S01E01.mp4', '原扩展名'), ('剧集.S01E02.mkv', '另一个选中文件冲突')]:
            with self.subTest(target=target):
                picks[0]['rename_to'] = target
                self.queue_review(ctx, review, picks)
                failed = await self.execute(ctx)
                self.assertEqual(failed.state, TaskState.FAILED)
                self.assertIn(error, self.store.get_task_record(ctx.task_id)['error'])
                self.assertFalse(self.cloud.receives())
                review = await self.service.review_files(ctx.task_id)

    async def test_manual_rename_waits_for_transfer_verification(self):
        ctx, review = await self.review_task('share', '剧集 - S01E104 [e99].mp4')
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 104]], 'rename_to': '剧集.S01E104.mp4'}])
        self.cloud.receive_mode['share'] = 'corrupt'
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
        self.assertFalse(any(call[0] == 'rename' for call in self.cloud.calls))

    async def test_manual_rename_requires_readback_and_does_not_overwrite_new_collision(self):
        original, target = '剧集 - S01E104 [e99].mp4', '剧集.S01E104.mp4'
        ctx, review = await self.review_task('share', original)
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 104]], 'rename_to': target}])
        with patch.object(self.cloud, 'fs_rename', return_value={'state': True}):
            failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn('读回尚未确认', self.store.get_task_record(ctx.task_id)['error'])
        stage = failed.result['staging_cid']
        self.cloud.add({'name': target, 'size': 51, 'is_dir': False}, stage)
        await self.service.retry(ctx.task_id)
        self.assertEqual((await self.execute(ctx)).state, TaskState.FAILED)
        self.assertIn('不会覆盖', self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual({file['name'] for file in self.cloud.children(stage)}, {original, target})
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_manual_review_prefills_inferred_siblings_but_not_unknown_names(self):
        _, review = await self.review_task('share', '古灵精探 (5).mkv', '古灵精探 (7).mkv',
                                           '古灵精探 (9).mkv', 'video.mkv')
        files = {file['name']: file for file in review['files']}
        for ep in (5, 7, 9):
            file = files[f'古灵精探 ({ep}).mkv']
            self.assertEqual(file['pairs'], [[1, ep]])
            self.assertTrue(file['review'])
            self.assertTrue(file['prefill'])
        self.assertEqual(files['video.mkv']['pairs'], [])
        self.assertFalse(files['video.mkv']['prefill'])
        self.assertFalse(self.cloud.receives())

    async def test_manual_review_does_not_prefill_partial_range_even_with_bracket_number(self):
        _, review = await self.review_task('share', '剧集.S01E01-E600 [e104].mkv')
        file, = review['files']
        self.assertEqual(file['pairs'], [[1, 1]])
        self.assertTrue(file['review'])
        self.assertFalse(file['primary_numbering'])
        self.assertFalse(file['prefill'])

    async def test_manual_review_does_not_prefill_when_season_is_ambiguous(self):
        self.cloud.add_share('share', '剧集.S01E01.mkv', '剧集.S02E01.mkv', '剧集.E02.mkv')
        ctx = self.task()
        ctx.parsed.season = None
        self.store.save_task(ctx)
        self.assertEqual((await self.execute(ctx)).state, TaskState.FAILED)
        review = await self.service.review_files(ctx.task_id)
        files = {file['name']: file for file in review['files']}
        self.assertFalse(files['剧集.E02.mkv']['prefill'])
        self.assertTrue(files['剧集.S02E01.mkv']['prefill'])

    async def test_manual_review_does_not_publish_only_one_movie_disc(self):
        self.cloud.add_share('parts', 'Film.CD1.mkv', 'Film.CD2.mkv')
        ctx = self.task('parts', title='Film', episodes=())
        ctx.parsed.media_type = 'movie'
        self.store.save_task(ctx)
        failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        with self.assertRaisesRegex(ValueError, '不能只选一段'):
            await self.service.review_files(ctx.task_id)
        self.assertFalse(self.cloud.receives())

    async def test_manual_bundle_records_all_covered_episodes_only_after_verification(self):
        name = '一昭成名 - S01E01-E78 - 1080p - 24fps - SDR - H265 - AAC 2.0.mp4'
        ctx, review = await self.review_task('share', name)
        coverage = [[1, ep] for ep in range(1, 79)]
        self.assertEqual(review['files'][0]['pairs'], coverage)
        self.assertFalse(review['files'][0]['review'])
        self.assertTrue(review['files'][0]['prefill'])
        self.queue_review(ctx, review, [{'id': '500', 'pairs': coverage}])
        self.cloud.before_receive = lambda *_: self.assertFalse(self.store.stored_episode_pairs(
            works.of(ctx.parsed, {}), '1', 'p115'))
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], [name])
        self.assertEqual(done.ns('storage')['manifest']['files'][0]['pairs'], coverage)
        self.assertEqual(self.store.stored_episode_pairs(works.of(ctx.parsed, {}), '1', 'p115'), coverage)

    async def test_manual_bundle_cannot_be_mislabeled_as_just_one_episode(self):
        ctx, review = await self.review_task('share', '剧集 - S01E01-E63.mp4')
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 1]]}])
        failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn('不能只转其中几集', self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual(self.cloud.receives(), [])

    async def test_manual_files_reject_changed_share_before_creating_directory(self):
        ctx, review = await self.review_task('share', '古灵精探 (5).mkv')
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 5]]}])
        self.cloud.shares['share'][0]['sha1'] = '2' * 40
        failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn('文件清单已变更', self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual(self.cloud.children(1), [])
        self.assertEqual(self.cloud.receives(), [])

    async def test_manual_selection_does_not_use_stale_task_identity(self):
        ctx, review = await self.review_task('share', '古灵精探 (5).mkv')
        self.service.patch_parsed(ctx.task_id, {'season': 2})
        with self.assertRaisesRegex(ConflictError, '任务已更新'):
            self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 5]]}])

    async def test_manual_bundle_keeps_source_scope(self):
        ctx, _ = await self.review_task('share', '剧集 - S01E01-E03.mkv')
        ctx.source_rule['episodes_from'] = 'message'
        self.store.save_task(ctx)
        review = await self.service.review_files(ctx.task_id)
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 1], [1, 2], [1, 3]]}])
        self.assertEqual((await self.execute(ctx)).state, TaskState.FAILED)
        self.assertIn('范围以外', self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual(self.cloud.receives(), [])

    async def test_queued_bundle_is_never_sent_after_a_different_task_stores_one_of_its_episodes(self):
        ctx, review = await self.review_task('package', '剧集.S01E01-E03.mkv', episodes=())
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 1], [1, 2], [1, 3]]}])
        self.cloud.add_share('single', '剧集.S01E02.mkv')
        single = self.task('single', episodes=(2,))
        self.store.claim_resource(self.store.get_task(single.task_id), 'p115:1:single',
                                  content_keys=['p115:1:episode:' + works.claim_key('剧集', 1, 2)])
        waiting = await self.execute(ctx)
        self.assertEqual(waiting.state, TaskState.QUEUED)
        self.assertEqual(waiting.ns('storage')['manifest']['pairs'], [[1, 1], [1, 2], [1, 3]])
        self.assertEqual((await self.execute(single)).state, TaskState.DONE)
        failed = await self.execute(ctx)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn('已有部分集入库', self.store.get_task_record(ctx.task_id)['error'])
        self.assertIsNone(failed.ns('storage').get('manifest'))
        self.assertEqual([call[1] for call in self.cloud.receives()], ['single'])

    async def test_waiting_manual_checkpoints_reject_share_changes_before_sending(self):
        ctx, review = await self.review_task('package', '剧集.S01E01-E03.mkv', episodes=())
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 1], [1, 2], [1, 3]]}])
        single = self.task('single', episodes=(2,))
        self.store.claim_resource(self.store.get_task(single.task_id), 'p115:1:single',
                                  content_keys=['p115:1:episode:' + works.claim_key('剧集', 1, 2)])
        waiting = await self.execute(ctx)
        self.assertEqual(waiting.state, TaskState.QUEUED)
        self.assertEqual(waiting.ns('storage')['phase'], 'ready')
        self.store.release_resource(single.task_id)
        self.cloud.shares['package'][0]['name'] = '改名.S01E01-E03.mkv'
        self.assertEqual((await self.execute(ctx)).state, TaskState.FAILED)
        self.assertIn('文件清单已变更', self.store.get_task_record(ctx.task_id)['error'])
        self.assertFalse(self.cloud.receives())

    async def test_partial_manual_bundle_does_not_commit_unlanded_episodes(self):
        ctx, review = await self.review_task('package', '剧集.S01E01-E03.mkv', '剧集.S01E04-E05.mkv')
        self.queue_review(ctx, review, [{'id': '500', 'pairs': [[1, 1], [1, 2], [1, 3]],
                                        'rename_to': '剧集 - S01E01-E03.mkv'},
                                       {'id': '501', 'pairs': [[1, 4], [1, 5]],
                                        'rename_to': '剧集 - S01E04-E05.mkv'}])
        self.cloud.receive_mode['package'] = 'partial'
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
        with self.assertRaises(ConflictError):
            await self.service.review_files(ctx.task_id)
        await self.service.accept_partial_transfer(ctx.task_id)
        saved = await self.execute(ctx)
        self.assertEqual(saved.state, TaskState.DONE)
        self.assertEqual(saved.result['saved_files'], ['剧集 - S01E01-E03.mkv'])
        self.assertEqual(sum(call[0] == 'rename' for call in self.cloud.calls), 1)
        self.assertEqual(saved.episode_pairs(), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual(self.store.stored_episode_pairs(works.of(ctx.parsed, {}), '1', 'p115'),
                         [[1, 1], [1, 2], [1, 3]])
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_manifest_is_committed_before_receive_and_files_are_untouched(self):
        self.cloud.add_share('share', 'Show.S01E01.mkv')
        ctx = self.task()
        def before_receive(code, stage):
            stored = self.store.get_task(ctx.task_id)
            self.assertEqual(stored.state, TaskState.SAVING)
            self.assertEqual(stored.ns('storage')['phase'], 'receiving')
            self.assertEqual(stored.ns('storage')['manifest']['staging_cid'], stage)
        def before_mutation(operation, fid):
            self.fail(f"Unexpected mutation {operation} on {fid}")
        self.cloud.before_receive = before_receive
        self.cloud.before_mutation = before_mutation
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertTrue(done.result['storage_verified'])
        fid = int(done.ns('storage')['landed'][0]['id'])
        self.assertEqual(self.cloud.items[fid]['name'], 'Show.S01E01.mkv')
        self.assertEqual(self.cloud.items[fid]['parent_id'], done.ns('storage')['manifest']['staging_cid'])

    async def test_numbered_files_keep_the_series_name_in_distinct_task_directories(self):
        title = '美顺与长生'
        self.cloud.add_share('first', '01.mp4')
        self.cloud.add_share('next', '01.mp4', '02.mp4')
        first = self.task('first', title=title)
        later = self.task('next', title=title, episodes=(1, 2))
        for task, filename in [(first, '01.mp4'), (later, '02.mp4')]:
            task.ns('tmdb').update(matched=True, tmdbid=286160, kind='tv')
            self.store.save_task(task)
            saved = await self.execute(task)
            self.assertEqual(saved.state, TaskState.DONE)
            self.assertEqual(saved.result['saved_files'], [filename])
            stage = saved.result['staging_cid']
            self.assertEqual(self.cloud.items[stage]['name'], f'{title} [tmdbid-286160] [cinedock-{task.task_id}]')
            self.assertEqual([item['name'] for item in self.cloud.children(stage)], [filename])
        self.assertEqual(len(self.cloud.children(1)), 2)

    async def test_preparing_reuses_an_existing_directory_after_upgrade_or_title_correction(self):
        for version, tmdbid in [('legacy', 286160), ('corrected', 286161)]:
            with self.subTest(version=version):
                self.cloud.add_share(version, '01.mp4')
                task = self.task(version, title=f'更正后的片名 {version}')
                task.ns('tmdb').update(matched=True, tmdbid=tmdbid, kind='tv')
                self.store.save_task(task)
                name = (f'.cinedock-{task.task_id}' if version == 'legacy' else
                        f'更正前的片名 [cinedock-{task.task_id}]')
                stage = self.cloud.add(Cloud.directory(0, 1, name), 1)['id']
                saved = await self.execute(task)
                self.assertEqual(saved.state, TaskState.DONE)
                self.assertEqual(saved.result['staging_cid'], stage)
                self.assertEqual(self.cloud.items[stage]['name'], name)
        self.assertEqual(len(self.cloud.children(1)), 2)

    async def test_concurrent_shares_own_separate_staging_directories(self):
        self.cloud.add_share('a', 'Alpha.S01E01.mkv')
        self.cloud.add_share('b', 'Beta.S01E01.mp4')
        self.cloud.barrier = threading.Barrier(2)
        a, b = self.task('a', title='Alpha'), self.task('b', title='Beta')
        done_a, done_b = await asyncio.gather(self.execute(a), self.execute(b))
        self.assertEqual([done_a.state, done_b.state], [TaskState.DONE, TaskState.DONE])
        self.assertNotEqual(done_a.result['staging_cid'], done_b.result['staging_cid'])
        self.assertEqual(done_a.result['saved_files'], ['Alpha.S01E01.mkv'])
        self.assertEqual(done_b.result['saved_files'], ['Beta.S01E01.mp4'])
        self.assertNotEqual(done_a.result['landed'][0]['id'], done_b.result['landed'][0]['id'])

    async def test_queued_duplicate_share_is_rechecked_before_execution(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        a, b = self.task(), self.task()
        await asyncio.gather(self.execute(a), self.execute(b))
        done_b = await self.execute(b)
        self.assertEqual(done_b.state, TaskState.SKIPPED)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_different_shares_of_same_episode_are_serialized(self):
        self.cloud.add_share('a', 'S01E01.mkv')
        self.cloud.add_share('b', 'S01E01.mkv')
        a, b = self.task('a'), self.task('b')
        await asyncio.gather(self.execute(a), self.execute(b))
        self.assertEqual((await self.execute(b)).state, TaskState.SKIPPED)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_same_title_different_works_are_not_deduplicated(self):
        """同名的不同作品（如翻拍剧）不会互相当成已入库；同一部作品照常去重。"""
        for code in ('old', 'new', 'again', 'unmatched'):
            self.cloud.add_share(code, 'S01E01.mkv')

        def work(code, year, tmdbid):
            ctx = self.task(code)
            ctx.parsed.year = year
            if tmdbid:
                ctx.parsed.raw_fields['tmdbid'] = tmdbid
            self.store.save_task(ctx)
            return ctx

        self.assertEqual((await self.execute(work('old', 1980, 1001))).state, TaskState.DONE)
        # 以前会被判定为「分享内第 1 季的 1 集均已入库」而跳过
        self.assertEqual((await self.execute(work('new', 2024, 2002))).state, TaskState.DONE)
        self.assertEqual((await self.execute(work('again', 2024, 2002))).state, TaskState.SKIPPED)
        # TMDB 没匹配上：按规范片名与年份认作品
        self.assertEqual((await self.execute(work('unmatched', 1980, None))).state, TaskState.SKIPPED)
        self.assertEqual(len(self.cloud.receives()), 2)

    async def test_share_listing_decides_episodes_and_later_update_is_skipped(self):
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        a, b = self.task(episodes=(1,)), self.task(episodes=(1, 2))
        done_a = await self.execute(a)
        self.assertEqual(done_a.parsed.episodes, [1, 2])
        self.assertEqual((await self.execute(b)).state, TaskState.SKIPPED)
        self.assertEqual([x[3] for x in self.cloud.receives()], [['500', '501']])

    async def test_numbered_episodes_with_promos_skip_when_jellyfin_has_all(self):
        title = '人民的名义'
        listing = [f'{title} {ep:02d}.mp4' for ep in range(1, 56)]
        self.cloud.add_share('share', *listing, '【更多电视剧集下载请访问 www.BPHDTV.com】.MKV')

        def task():
            ctx = self.task(title=title, episodes=range(1, 56))
            ctx.parsed.year = 2017
            ctx.parsed.raw_fields['tmdbid'] = 71100
            self.store.save_task(ctx)
            return ctx

        series = {'work': works.identity(title, 2017, 71100, 'tv'), 'season': 1, 'episodes': list(range(1, 56))}
        view = {'movies': [], 'series': [series], 'movie_unavailable': False, 'episode_unavailable': False}
        with patch.object(self.pipeline, 'external_library_view', return_value=view):
            duplicate = await self.execute(task())
        self.assertEqual(duplicate.state, TaskState.SKIPPED)
        self.assertIn('55 集均已入库', duplicate.trail[-1])
        self.assertFalse(self.cloud.receives())
        self.assertFalse(any(call[0] == 'mkdir' for call in self.cloud.calls))

        # 如果库存只缺第 55 集，只存这一集；不重存已在库的集，也不接收广告。
        series['episodes'].pop()
        with patch.object(self.pipeline, 'external_library_view', return_value=view):
            done = await self.execute(task())
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], [listing[-1]])
        self.assertEqual([x[3] for x in self.cloud.receives()], [['554']])

    def path_of(self, fid):
        parts = []
        while fid in self.cloud.items and fid != 1:  # 1 = 默认目录
            parts.append(self.cloud.items[fid]['name'])
            fid = self.cloud.items[fid]['parent_id']
        return '/'.join(reversed(parts))

    async def test_multi_season_share_retains_original_names(self):
        self.cloud.add_share('pack', 'Show.S01E01.mkv', 'Show.S01E02.mkv', 'Show.S02E01.mkv', 'Show.S02E02.mkv')
        ctx = self.task('pack', episodes=())
        ctx.parsed.season = None
        self.store.save_task(ctx)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual((done.parsed.season, done.parsed.episodes), (None, [1, 2]))
        self.assertEqual(sorted(x['name'] for x in done.ns('storage')['landed']),
                         ['Show.S01E01.mkv', 'Show.S01E02.mkv', 'Show.S02E01.mkv', 'Show.S02E02.mkv'])
        self.assertEqual(self.store.stored_episode_pairs(works.identity('剧集'), '1', 'p115'), [[1, 1], [1, 2], [2, 1], [2, 2]])

        # 另一个分享里 S02E02 已入库，只转存 S03E01；占位同样按（季, 集）
        self.cloud.add_share('next', 'Show.S02E02.mkv', 'Show.S03E01.mkv')
        later = self.task('next', episodes=())
        later.parsed.season = None
        self.store.save_task(later)
        done = await self.execute(later)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual([x[3] for x in self.cloud.receives()][-1], ['501'])
        self.assertEqual((done.parsed.season, done.parsed.episodes), (3, [1]))
        self.assertEqual(done.ns('storage')['landed'][0]['name'], 'Show.S03E01.mkv')
        self.assertEqual(done.ns('storage')['content_keys'], ['p115:1:episode:剧集|S03|E01'])

    async def test_message_scope_only_receives_new_declared_episodes(self):
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        a, b = self.task(episodes=(1,)), self.task(episodes=(1, 2))
        for ctx in (a, b):
            ctx.source_rule = {'episodes_from': 'message'}
            self.store.save_task(ctx)
        await self.execute(a)
        done = await self.execute(b)
        self.assertEqual(done.parsed.episodes, [2])
        self.assertEqual([x[3] for x in self.cloud.receives()], [['500'], ['501']])
        self.assertEqual(done.state, TaskState.DONE)

    async def test_unresolvable_episode_stops_before_transfer_without_auto_retry(self):
        self.cloud.add_share('share', 'video.mkv')
        failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertTrue(failed.ns('task')['no_auto_retry'])
        self.assertEqual(self.cloud.receives(), [])
        self.assertEqual(self.store._conn.execute('SELECT COUNT(*) FROM resource_claims').fetchone()[0], 0)

    def claims(self):
        return self.store._conn.execute('SELECT COUNT(*) FROM resource_claims').fetchone()[0]

    async def test_expired_share_fails_before_creating_staging_directory(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.share_gone['share'] = '链接已过期'
        failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertTrue(failed.ns('task')['no_auto_retry'])
        self.assertEqual(self.store.get_task_record(failed.task_id)['error'], '分享不可用，无法转存：链接已过期')
        self.assertEqual((self.cloud.receives(), self.cloud.children(1), self.claims()), ([], [], 0))

    async def test_share_expiring_at_transfer_is_a_failure_not_an_unknown_result(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'expired'
        failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)  # 115 明确拒绝：不是「结果不明待核验」
        self.assertTrue(failed.ns('task')['no_auto_retry'])
        self.assertIn('分享不可用，无法转存：链接已过期', self.store.get_task_record(failed.task_id)['error'])
        self.assertNotIn('manifest', failed.ns('storage'))
        self.assertEqual(self.cloud.children(1), [])  # 空暂存目录已清理
        self.assertEqual(self.claims(), 0)

    async def test_transient_rejection_is_retried_and_sends_again(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'busy'
        failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertFalse(failed.ns('task').get('no_auto_retry'))
        self.assertEqual(failed.ns('storage')['phase'], 'ready')  # 没有发生转存，重试时重新发送
        self.assertIn('接收失败，请稍后再试', self.store.get_task_record(failed.task_id)['error'])
        self.cloud.receive_mode.pop('share')
        await self.service.retry(failed.task_id)
        done = await self.execute(failed)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 2)
        self.assertEqual(done.ns('storage')['manifest']['staging_cid'], failed.ns('storage')['manifest']['staging_cid'])

    async def test_rejection_with_files_landed_is_still_verified_not_resent(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'rejected_after_landing'
        done = await self.execute(self.task())
        self.assertEqual(done.state, TaskState.DONE)  # 只读核验发现文件已完整落地
        self.assertEqual(len(self.cloud.receives()), 1)
        self.assertTrue(any('改为只读核验，不重发' in line for line in done.trail))

    async def test_rejection_with_state_zero_is_a_retryable_failure_not_an_unknown_result(self):
        """115 以 state 0 明确拒绝转存（SDK 同样当作失败）：确定没有转存，稍后重新发送，不是「结果不明待人工」。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'refused'
        failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertEqual(failed.ns('storage')['phase'], 'ready')
        self.assertIn('115 拒绝转存：接收失败，请稍后再试（errno: 4100018）', self.store.get_task_record(failed.task_id)['error'])

    def row(self, ctx):
        return self.store._conn.execute("SELECT state, retries, not_before FROM tasks WHERE task_id=?",
                                        (ctx.task_id,)).fetchone()

    async def test_risk_rejection_of_a_transfer_is_verified_after_the_cooldown_before_resending(self):
        """115 以风控拒绝转存：请求到过 115、冷却随即开始，读不回暂存目录，不能当作没发出而回到发送前；
        保持 receiving 等冷却结束，只读核验确认暂存目录仍为空后才按拒绝记录重发。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'risk'
        ctx = self.task()
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        row = self.row(ctx)
        self.assertEqual((row['state'], row['retries']), ('queued', 0))
        self.assertGreater(row['not_before'], time.time() + 600)  # 冷却结束后再核验
        deferred = self.store.get_task(ctx.task_id)
        self.assertEqual(deferred.ns('storage')['phase'], 'receiving')  # 只核验，不重发
        self.assertIn('风控', deferred.ns('storage')['manifest']['refused'])
        self.assertIsNotNone(self.credentials.cooldown())  # 触发风控的这一次就进入了全局冷却
        self.assertTrue(deferred.ns('storage')['manifest']['refused_busy'])
        deferred.ns('storage')['auto_recheck'] = {'since': time.time() - 86000, 'count': 30, 'notified': True}
        self.store.defer_task(deferred, until=0)  # 上一轮待核验留下的复查记录
        self.credentials.end_cooldown()
        self.cloud.receive_mode.pop('share')
        # 暂存目录仍为空、115 以风控拒绝过：确认没有转存，回到发送前直接重发；与冷却一样不算失败、不消耗重试次数
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        row = self.row(ctx)
        self.assertEqual((row['state'], row['retries'], row['not_before']), ('queued', 0, 0))
        resend = self.store.get_task(ctx.task_id)
        self.assertEqual(resend.ns('storage')['phase'], 'ready')
        # 回到发送前落库的快照里没有上一次的拒绝记录与复查记录
        self.assertEqual([k for k in ('refused', 'refused_busy') if k in resend.ns('storage')['manifest']], [])
        self.assertNotIn('auto_recheck', resend.ns('storage'))
        self.assertEqual(len(self.cloud.receives()), 1)
        done = await self.execute(resend)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertNotIn('refused', done.ns('storage')['manifest'])
        self.assertEqual(len(self.cloud.receives()), 2)

    async def reject_once(self, code, mode):
        """第一次发送被 115 拒绝（风控或普通拒绝），确认没有转存后回到发送前，可以领取。"""
        self.cloud.receive_mode[code] = mode
        ctx = self.task(code, title=f'剧集{mode}')
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        if mode == 'risk':  # 冷却结束后读回暂存目录为空，回到发送前
            self.credentials.end_cooldown()
            await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        else:
            self.store.set_state(ctx.task_id, TaskState.QUEUED, expected=TaskState.FAILED)
        ready = self.store.get_task(ctx.task_id)
        self.assertEqual((ready.state, ready.ns('storage')['phase']), (TaskState.QUEUED, 'ready'))
        self.cloud.receive_mode.pop(code)
        return ready

    async def test_second_send_interrupted_by_a_restart_is_only_verified_not_resent(self):
        """第一次转存被拒、回到发送前；第二次 115 接受了、文件还在落地途中进程重启。恢复后暂存目录暂时为空，
        只能核验：发送前落库的快照里不能带着第一次的拒绝记录，否则会据它再转存一份。"""
        class Crash(BaseException):
            """进程在这里被杀掉：没有任何异常处理、落库。"""

        def arm_crash(stage):
            def crash(cid, offset):
                if cid == stage:
                    raise Crash()
            return crash

        for mode in ('risk', 'refused'):
            with self.subTest(mode):
                code = f'share-{mode}'
                self.cloud.add_share(code, 'S01E01.mkv')
                ready = await self.reject_once(code, mode)
                stage = ready.ns('storage')['manifest']['staging_cid']
                snapshots = []

                def before_receive(share, to_pid, ready=ready, snapshots=snapshots, crash=arm_crash(stage)):
                    stored = self.store.get_task(ready.task_id).ns('storage')
                    snapshots.append((stored['phase'], {k for k in ('refused', 'refused_busy') if k in stored['manifest']}))
                    self.cloud.before_listing = crash  # 115 接受了转存，读回之前进程被杀

                self.cloud.receive_mode[code] = 'background'  # 接受了，文件过一会儿才到
                self.cloud.before_receive = before_receive
                with self.assertRaises(Crash):
                    await self.execute(ready)
                self.cloud.before_receive = self.cloud.before_listing = None
                self.assertEqual(snapshots, [('receiving', set())])
                self.reopen()
                for _ in range(5):
                    checked = await self.execute(ready)
                    if checked.state == TaskState.DONE:
                        break
                    self.assertEqual((checked.state, checked.ns('storage')['phase']),
                                     (TaskState.NEED_MANUAL, 'receiving'))  # 只核验，等文件落地
                    await self.service.reconcile_transfer(checked.task_id)
                self.assertEqual(checked.state, TaskState.DONE)
                self.assertEqual(len([r for r in self.cloud.receives() if r[1] == code]), 2)

    async def test_a_failed_listing_before_the_next_send_does_not_replay_the_old_refusal(self):
        """回到发送前后，下一次发送前读暂存目录失败：改为只读核验时不能拿上一次的风控拒绝当作「可以直接重发」，
        否则不退避、不计次数地一直循环。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        ready = await self.reject_once('share', 'risk')
        stage = ready.ns('storage')['manifest']['staging_cid']
        failures = []

        def unreachable_once(cid, offset):
            if cid == stage and not failures:
                failures.append(cid)
                raise RuntimeError('读暂存目录失败')
        self.cloud.before_listing = unreachable_once
        await Worker(self.pipeline, self.store)._handle(ready.task_id, TaskState.QUEUED)
        checked = self.store.get_task(ready.task_id)
        # 什么都没发出：按可重试的失败退避（计入次数），不是结果不明、也不按旧的拒绝立刻重发
        self.assertEqual((checked.state, checked.ns('storage')['phase']), (TaskState.QUEUED, 'ready'))
        row = self.store._conn.execute("SELECT retries, not_before FROM tasks WHERE task_id=?",
                                       (ready.task_id,)).fetchone()
        self.assertEqual(row['retries'], 1)
        self.assertGreater(row['not_before'], time.time())
        self.assertIn('发送前读不了暂存目录', self.store.get_task_record(ready.task_id)['error'])
        self.assertEqual(len(self.cloud.receives()), 1)
        self.cloud.before_listing = None
        self.store._conn.execute("UPDATE tasks SET not_before=0 WHERE task_id=?", (ready.task_id,))
        self.store._conn.commit()
        done = await self.execute(self.store.get_task(ready.task_id))  # 读得到了：照常发送
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 2)

    async def test_refusal_whose_readback_fails_is_remembered_and_resent_later(self):
        """115 明确拒绝了转存，读回暂存目录却失败（超时、列不全）：记下拒绝，下一次读回为空时据它重发，
        不能卡在「结果待核验」里永远不重发。"""
        failures = {'超时': (TimeoutError('read timed out'), drive.DIR_ATTEMPTS),
                    '列不全': (ListingIncomplete('列目录期间条目总数变了'), 1)}
        for label, (error, times) in failures.items():
            with self.subTest(label):
                code = f'share-{label}'
                self.cloud.add_share(code, 'S01E01.mkv')
                self.cloud.receive_mode[code] = 'refused'
                failed_reads = []

                def readback_fails(share, stage, error=error, times=times, failed_reads=failed_reads):
                    def listing(cid, offset):
                        if cid == stage and len(failed_reads) < times:
                            failed_reads.append(cid)
                            raise error
                    self.cloud.before_listing = listing
                self.cloud.before_receive = readback_fails
                # _fetch 超时重试间有可取消退避；这里不真实等待。
                with patch.object(drive, "wait_cancel", return_value=False):
                    resend = await self.execute(self.task(code, title=f'剧集{label}'))
                self.cloud.before_receive = self.cloud.before_listing = None
                self.assertEqual(len(failed_reads), times)
                # 紧接着的只读核验读回为空：按记下的拒绝回到发送前，退避后重发
                self.assertEqual((resend.state, resend.ns('storage')['phase']), (TaskState.FAILED, 'ready'))
                self.assertIn('接收失败，请稍后再试', self.store.get_task_record(resend.task_id)['error'])
                self.assertNotIn('refused', resend.ns('storage')['manifest'])
                self.cloud.receive_mode.pop(code)

    async def test_refusal_whose_readback_hits_an_expired_login_pauses_then_resends(self):
        """115 明确拒绝了转存，读回暂存目录时 cookie 已失效：记下拒绝、保持 receiving，Worker 暂停存储、不消耗重试次数；
        重新登录后读回为空，据拒绝记录回到发送前。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'refused'
        expired = sdk_error({'state': False, 'errno': 99, 'error': '请重新登录'})
        logged_out = []

        def listing(cid, offset):
            if logged_out:
                raise expired
        self.cloud.before_receive = lambda code, stage: logged_out.append(True)
        self.cloud.before_listing = listing
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        paused = self.store.get_task(ctx.task_id)
        self.assertEqual((self.row(ctx)['state'], self.row(ctx)['retries']), ('queued', 0))
        self.assertEqual(paused.ns('storage')['phase'], 'receiving')
        self.assertEqual(paused.ns('storage')['manifest']['refused'], '接收失败，请稍后再试（errno: 4100018）')
        self.assertTrue(worker.storage_paused)
        logged_out.clear()  # 重新登录
        self.cloud.before_receive = self.cloud.before_listing = None
        self.cloud.receive_mode.pop('share')
        resend = await self.execute(paused)
        self.assertEqual((resend.state, resend.ns('storage')['phase']), (TaskState.FAILED, 'ready'))
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_staging_deleted_before_sending_prepares_the_transfer_again(self):
        """回到发送前之后，暂存目录在网盘里被删了：什么都没发出，丢掉指着它的清单，下次重试从准备开始，
        新建的暂存目录先落库再发送；不会一直拿着失效的清单失败。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        ready = await self.reject_once('share', 'refused')
        old_stage = ready.ns('storage')['manifest']['staging_cid']
        self.cloud.items.pop(old_stage)  # 用户在网盘里删掉了暂存目录
        await Worker(self.pipeline, self.store)._handle(ready.task_id, TaskState.QUEUED)
        failed = self.store.get_task(ready.task_id)
        self.assertEqual(failed.state, TaskState.QUEUED)  # 退避后重试
        self.assertEqual([k for k in ('manifest', 'phase', 'identity', 'content_keys') if k in failed.ns('storage')], [])
        self.assertEqual(self.claims(), 0)
        self.assertIn('暂存目录已不在网盘里', self.store.get_task_record(ready.task_id)['error'])
        sent_to = []

        def before_receive(code, stage):
            stored = self.store.get_task(ready.task_id).ns('storage')
            sent_to.append((stage, stored['phase'], stored['manifest']['staging_cid']))
        self.cloud.before_receive = before_receive
        done = await self.execute(failed)
        self.assertEqual(done.state, TaskState.DONE)
        [(stage, phase, persisted)] = sent_to
        self.assertNotEqual(stage, old_stage)
        self.assertEqual((phase, persisted), ('receiving', stage))  # 新暂存目录先落库再发送
        self.assertEqual(len(self.cloud.receives()), 2)

    async def test_preparing_again_starts_from_what_the_message_said(self):
        """清单会把识别出的季与集改成分享里的实际情况；丢掉清单重新准备时要还原成消息原本的写法。
        否则跨多季的合集（消息没写季与集、只按消息选集）重新准备时，会把上一份清单的集号当成「消息只写了集数」，
        永久卡在需人工处理。"""
        self.cloud.add_share('share', 'S01E01.mkv', 'S02E01.mkv')
        self.cloud.receive_mode['share'] = 'refused'
        ctx = self.task(episodes=())
        ctx.parsed.season = None
        ctx.source_rule = {'episodes_from': 'message'}
        self.store.save_task(ctx)
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        self.store.set_state(ctx.task_id, TaskState.QUEUED, expected=TaskState.FAILED)
        ready = self.store.get_task(ctx.task_id)
        self.assertEqual((ready.parsed.season, ready.ns('storage')['phase']), (None, 'ready'))
        self.assertEqual(ready.parsed.episodes, [1])  # 清单改写的：两季的集号并集
        self.cloud.receive_mode.pop('share')
        self.cloud.items.pop(ready.ns('storage')['manifest']['staging_cid'])
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        again = self.store.get_task(ctx.task_id)
        self.assertEqual((again.parsed.season, again.parsed.episodes), (None, []))  # 消息原本的写法
        self.assertNotIn('message_hints', again.ns('storage'))
        done = await self.execute(again)
        self.assertEqual(done.state, TaskState.DONE, self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual(sorted(map(tuple, done.ns('storage')['manifest']['pairs'])), [(1, 1), (2, 1)])

    async def test_refusal_with_files_landed_drops_the_refusal_record(self):
        """拒绝记录还在时核验发现已有文件落地：拒绝不再说明什么，清掉，之后不会据它重发。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'rejected_after_landing'
        self.cloud.before_receive = lambda code, stage: self.credentials._enter_cooldown('别的请求触发了风控')
        ctx = self.task()
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        deferred = self.store.get_task(ctx.task_id)
        self.assertIn('refused', deferred.ns('storage')['manifest'])  # 读回被冷却挡下，记着拒绝
        self.cloud.before_receive = None
        self.credentials.end_cooldown()
        done = await self.execute(deferred)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual([k for k in ('refused', 'refused_busy') if k in done.ns('storage')['manifest']], [])
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_refusal_whose_share_check_is_blocked_is_verified_later(self):
        """转存被拒、暂存目录为空，查分享状态却撞上风控或登录失效：说不清是分享不可用还是可以重试，
        保持 receiving、记着拒绝，冷却结束或重新登录后读回再决定（这里分享仍可用：重发）。"""
        failures = {'风控': {'state': False, 'errno': 990009, 'error': '操作太频繁，请稍后再试'},
                    '登录失效': {'state': False, 'errno': 99, 'error': '请重新登录'}}
        for label, failure in failures.items():
            with self.subTest(label):
                code = f'share-{label}'
                self.cloud.add_share(code, 'S01E01.mkv')
                self.cloud.receive_mode[code] = 'refused'

                def blocked(share, stage, failure=failure):
                    self.cloud.share_snap_failure = failure
                self.cloud.before_receive = blocked
                ctx = self.task(code, title=f'剧集{label}')
                await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
                held = self.store.get_task(ctx.task_id)
                self.assertEqual((held.state, held.ns('storage')['phase'], self.row(ctx)['retries']),
                                 (TaskState.QUEUED, 'receiving', 0))
                self.assertEqual(held.ns('storage')['manifest']['refused'], '接收失败，请稍后再试（errno: 4100018）')
                self.cloud.before_receive = self.cloud.share_snap_failure = None
                self.cloud.receive_mode.pop(code)
                self.credentials.end_cooldown()
                resend = await self.execute(held)  # 读回仍为空、分享可用：按拒绝回到发送前
                self.assertEqual((resend.state, resend.ns('storage')['phase']), (TaskState.FAILED, 'ready'))
                self.assertNotIn('refused', resend.ns('storage')['manifest'])
                self.assertEqual(len([r for r in self.cloud.receives() if r[1] == code]), 1)

    async def test_cooldown_while_verifying_a_sent_transfer_keeps_it_receiving(self):
        """转存请求发出后结果不明（超时），改为只读核验时撞上风控冷却：请求已经发出，不能回到发送前，冷却后只核验。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'timeout'  # 文件已落地，响应中断
        self.cloud.before_receive = lambda code, stage: self.credentials._enter_cooldown('别的请求触发了风控')
        ctx = self.task()
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        deferred = self.store.get_task(ctx.task_id)
        self.assertEqual((self.row(ctx)['state'], self.row(ctx)['retries']), ('queued', 0))
        self.assertEqual(deferred.ns('storage')['phase'], 'receiving')
        self.cloud.before_receive = None
        self.credentials.end_cooldown()
        done = await self.execute(deferred)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 1)  # 没有重发

    async def test_refusal_whose_readback_hits_the_cooldown_is_verified_before_resending(self):
        """115 明确拒绝了转存，读回暂存目录时被风控冷却挡下：确认不了什么都没转存，冷却后只读核验再决定重发。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'refused'
        self.cloud.before_receive = lambda code, stage: self.credentials._enter_cooldown('别的请求触发了风控')
        ctx = self.task()
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        deferred = self.store.get_task(ctx.task_id)
        self.assertEqual(deferred.ns('storage')['phase'], 'receiving')
        self.assertEqual(deferred.ns('storage')['manifest']['refused'], '接收失败，请稍后再试（errno: 4100018）')
        self.cloud.before_receive = None
        self.credentials.end_cooldown()
        resend = await self.execute(deferred)
        self.assertEqual((resend.state, resend.ns('storage')['phase']), (TaskState.FAILED, 'ready'))
        self.assertIn('接收失败，请稍后再试', self.store.get_task_record(ctx.task_id)['error'])
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_refusal_with_unclear_share_status_is_still_a_retryable_rejection(self):
        """转存被拒、暂存目录为空，查分享状态却说不清（115 的其他错误）：仍按可以重试的拒绝处理，不落进待人工。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'refused'

        def unclear(code, stage):  # 列分享、选集时正常，转存时查分享状态失败
            self.cloud.share_snap_failure = {'state': False, 'errno': 50028, 'error': '服务器开小差了'}
        self.cloud.before_receive = unclear
        failed = await self.execute(self.task())
        self.assertEqual((failed.state, failed.ns('storage')['phase']), (TaskState.FAILED, 'ready'))
        self.assertFalse(failed.ns('task').get('no_auto_retry'))
        self.assertFalse(any('改为只读核验' in line for line in failed.trail))  # 转存当时就判定为被拒，不是结果不明
        self.assertIn('接收失败，请稍后再试', self.store.get_task_record(failed.task_id)['error'])

    async def test_expired_login_on_transfer_pauses_storage_and_resends_after_relogin(self):
        """转存时 cookie 已失效：没登录的请求不会转存，回到发送前；Worker 暂停存储，不消耗重试次数，重新登录后重发。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'login_expired'
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        paused = self.store.get_task(ctx.task_id)
        self.assertEqual((self.row(ctx)['state'], self.row(ctx)['retries']), ('queued', 0))
        self.assertEqual(paused.ns('storage')['phase'], 'ready')
        self.assertIn('需要重新登录', worker.storage_paused)
        self.assertEqual(len(self.cloud.receives()), 1)
        self.cloud.receive_mode.pop('share')
        self.assertEqual((await self.execute(paused)).state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 2)

    async def test_expired_login_before_sending_pauses_storage(self):
        """发出转存前读暂存目录就发现 cookie 失效：什么都没发出，同样暂停存储、回到发送前，不是「结果不明待人工」。"""
        self.cloud.add_share('share', 'S01E01.mkv')
        ctx = self.task()
        expired = sdk_error({'state': False, 'errno': 99, 'error': '请重新登录'})

        def before_listing(cid, offset):
            stored = self.store.get_task(ctx.task_id)
            if stored.ns('storage').get('phase') == 'receiving':
                raise expired
        self.cloud.before_listing = before_listing
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        paused = self.store.get_task(ctx.task_id)
        self.assertEqual((self.row(ctx)['state'], self.row(ctx)['retries']), ('queued', 0))
        self.assertEqual(paused.ns('storage')['phase'], 'ready')
        self.assertTrue(worker.storage_paused)
        self.assertEqual(self.cloud.receives(), [])

    async def test_verifying_while_115_restricts_the_share_api_keeps_the_manifest(self):
        """暂存目录为空时核验要查分享还在不在：查分享遇到风控或登录失效时说不清分享状态，不能判定转存永久失败、丢掉清单。"""
        for label, failure in {'风控': {'state': False, 'errno': 990009, 'error': '操作太频繁，请稍后再试'},
                               '登录失效': {'state': False, 'errno': 99, 'error': '请重新登录'}}.items():
            with self.subTest(label):
                code = f'share-{label}'
                self.cloud.add_share(code, 'S01E01.mkv')
                self.cloud.receive_mode[code] = 'lost'
                uncertain = await self.execute(self.task(code, title=f'剧集{label}'))
                self.assertEqual(uncertain.state, TaskState.NEED_MANUAL)
                self.cloud.share_snap_failure = failure
                await self.service.reconcile_transfer(uncertain.task_id)
                worker = Worker(self.pipeline, self.store)
                await worker._handle(uncertain.task_id, TaskState.QUEUED)
                checked = self.store.get_task(uncertain.task_id)
                # 风控：到冷却结束再核验；登录失效：暂停存储，重新登录后再核验。都不消耗重试次数、不丢清单、不重发
                self.assertEqual((self.row(checked)['state'], self.row(checked)['retries']), ('queued', 0))
                self.assertEqual(checked.ns('storage')['phase'], 'receiving')
                self.assertIn('manifest', checked.ns('storage'))
                if label == '登录失效':
                    self.assertTrue(self.storage.is_auth_failure(self.store.get_task_record(checked.task_id)['error']))
                    self.assertTrue(worker.storage_paused)
                self.cloud.share_snap_failure = None
                self.credentials.end_cooldown()
                self.assertEqual(len([r for r in self.cloud.receives() if r[1] == code]), 1)

    async def test_verifying_an_empty_staging_after_the_share_expired_concludes_failure(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'lost'
        uncertain = await self.execute(self.task())
        self.assertEqual(uncertain.state, TaskState.NEED_MANUAL)  # 分享仍有效：结果不明，只核验不重发
        await self.service.reconcile_transfer(uncertain.task_id)
        self.assertEqual((await self.execute(uncertain)).state, TaskState.NEED_MANUAL)
        self.cloud.share_gone['share'] = '链接已过期'
        await self.service.reconcile_transfer(uncertain.task_id)
        checking = self.store.get_task(uncertain.task_id)
        checking.ns('storage')['auto_recheck'] = {'since': time.time() - 600, 'count': 3}
        checking.ns('storage')['partial'] = {'landed': 0}
        self.store.save_task(checking)
        failed = await self.execute(uncertain)
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertTrue(failed.ns('task')['no_auto_retry'])
        self.assertEqual([k for k in ('auto_recheck', 'partial') if k in failed.ns('storage')], [])  # 复查记录一并作废
        self.assertEqual((len(self.cloud.receives()), self.cloud.children(1), self.claims()), (1, [], 0))

    async def test_failed_or_manual_tasks_can_be_ignored_only_without_files_left_on_the_drive(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.share_gone['share'] = '链接已过期'
        gone = await self.execute(self.task())
        self.assertEqual(gone.state, TaskState.FAILED)
        await self.service.reject(gone.task_id)
        ignored = self.store.get_task(gone.task_id)
        self.assertEqual(ignored.state, TaskState.SKIPPED)
        self.assertIn('管理端忽略了这条任务', ignored.trail[-1])
        self.assertIsNone(self.store.get_task_record(gone.task_id)['error'])
        self.assertEqual(self.store._conn.execute('SELECT COUNT(*) FROM feedback').fetchone()[0], 0)  # 不当作不想要
        # 发出转存后被 115 明确拒绝：暂存目录已清理，也可以忽略
        self.cloud.share_gone.clear()
        self.cloud.add_share('b', 'S01E01.mkv')
        self.cloud.receive_mode['b'] = 'expired'
        rejected = await self.execute(self.task('b'))
        self.assertEqual(rejected.state, TaskState.FAILED)
        await self.service.reject(rejected.task_id)
        self.assertEqual(self.store.get_task(rejected.task_id).state, TaskState.SKIPPED)
        self.assertEqual(self.claims(), 0)

    async def test_ignoring_is_refused_while_transfer_is_unclear(self):
        self.cloud.add_share('c', 'S01E01.mkv')
        self.cloud.receive_mode['c'] = 'lost'  # 请求超时、结果不明
        uncertain = await self.execute(self.task('c'))
        self.assertEqual((uncertain.state, uncertain.ns('storage')['phase']), (TaskState.NEED_MANUAL, 'receiving'))
        with self.assertRaises(ConflictError):
            await self.service.reject(uncertain.task_id)
        self.assertEqual(self.store.get_task(uncertain.task_id).state, TaskState.NEED_MANUAL)

    async def test_waiting_task_rechecks_episodes_stored_meanwhile(self):
        self.cloud.add_share('a', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.add_share('b', 'S01E02.mkv', 'S01E03.mkv')
        a, b = self.task('a', episodes=()), self.task('b', episodes=())
        # a 先占住 E02：b 拿到清单后无法占位，释放全部占位重新排队（不持有任何键等待）。
        self.store.claim_resource(self.store.get_task(a.task_id), 'p115:1:a',
                                  content_keys=['p115:1:episode:' + works.claim_key('剧集', 1, 2)])
        waiting = await self.execute(b)
        self.assertEqual(waiting.state, TaskState.QUEUED)
        self.assertEqual(waiting.ns('storage')['manifest']['episodes'], [2, 3])
        self.assertEqual(self.store._conn.execute(
            'SELECT COUNT(*) FROM resource_claims WHERE task_id=?', (b.task_id,)).fetchone()[0], 0)
        await self.execute(a)
        done_b = await self.execute(b)
        self.assertEqual(done_b.state, TaskState.DONE)
        self.assertEqual(done_b.parsed.episodes, [3])
        self.assertEqual([x[1] for x in self.cloud.receives()], ['a', 'b'])
        self.assertEqual(len(self.cloud.receives()[1][3]), 1)

    async def test_same_share_link_with_new_episodes_is_not_share_deduped(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        await self.execute(self.task())
        self.cloud.shares['share'].append({'id': '600', 'parent_id': 0, 'name': 'S01E02.mkv',
                                           'size': 200, 'sha1': 'F' * 40, 'is_dir': False})
        done = await self.execute(self.task())
        self.assertEqual((done.state, done.parsed.episodes), (TaskState.DONE, [2]))
        self.assertEqual([x[3] for x in self.cloud.receives()], [['500'], ['600']])

    def existing_library_file(self, name='剧集 - S01E01 - 第 1 集.mkv', size=10):
        show = self.cloud.add(Cloud.directory(0, 1, '剧集 (2026)'), 1)
        season = self.cloud.add(Cloud.directory(0, show['id'], 'Season 01'), show['id'])
        return self.cloud.add({'name': name, 'size': size, 'is_dir': False}, season['id']), season['id']

    async def test_dedup_is_scoped_to_target_directory(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        await self.execute(self.task())
        done = await self.execute(self.task(alias='新目录'))
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 2)
        self.assertEqual(done.result['to_cid'], 2)

    async def test_timeout_after_receive_is_reconciled_without_resending(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'timeout'
        done = await self.execute(self.task())
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_restart_after_receive_before_receipt_uses_read_only_reconciliation(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        ctx = self.task()
        original_save = self.storage.save
        async def crash_after_receive(context):
            await original_save(context)
            raise asyncio.CancelledError('模拟进程在保存回执前退出')
        self.storage.save = crash_after_receive
        with self.assertRaises(asyncio.CancelledError):
            await self.execute(ctx)
        self.assertEqual(self.store.get_task(ctx.task_id).ns('storage')['phase'], 'receiving')
        self.reopen()
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_receipt_dedup_and_claim_release_roll_back_as_one_unit(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        ctx = self.task()
        self.store._conn.execute("CREATE TRIGGER fail_receipt BEFORE INSERT ON dedup WHEN NEW.kind='share' BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await self.execute(ctx)
        persisted = self.store.get_task(ctx.task_id)
        self.assertEqual(persisted.state, TaskState.SAVING)
        self.assertEqual(persisted.ns('storage')['phase'], 'receiving')
        self.assertIsNone(persisted.result)
        self.assertFalse(self.store.saved_share('share', '1', 'p115'))
        self.assertGreater(self.store._conn.execute('SELECT COUNT(*) FROM resource_claims').fetchone()[0], 0)
        self.store._conn.execute('DROP TRIGGER fail_receipt')
        self.reopen()
        self.assertEqual((await self.execute(ctx)).state, TaskState.DONE)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_files_landing_in_the_background_are_waited_for(self):
        for code, mode, waits in (('a', 'background', 2), ('b', 'unsettled', 1)):
            self.cloud.add_share(code, 'S01E01.mkv', 'S01E02.mkv')
            self.cloud.receive_mode[code] = mode
            sleeps = []
            with patch.object(p115, 'LANDING_WAIT', 60), \
                    patch.object(p115, 'wait_cancel', lambda delay, sleeps=sleeps: sleeps.append(delay) or False):
                done = await self.execute(self.task(code, title=f'剧集{code}', episodes=(1, 2)))
            self.assertEqual(done.state, TaskState.DONE)
            self.assertEqual(len(sleeps), waits)
            self.assertFalse(any('没有确认结果' in line for line in done.trail))
        self.assertEqual(len(self.cloud.receives()), 2)
        # 等到时限仍不一致：交给只读核验，错误里写明实际数量
        self.cloud.add_share('c', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.receive_mode['c'] = 'partial'
        manual = await self.execute(self.task('c', title='剧集c', episodes=(1, 2)))
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertIn('暂存目录已到 1/2 个文件，还差 1 个：S01E02.mkv', manual.trail[-1])

    async def test_share_truncated_into_short_pages_is_still_listed_and_received_completely(self):
        """115 把分享列表一页截成 1 条：照样按实际条数翻页列全，转存与核验用的是完整清单。"""
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv', 'S01E03.mkv')
        self.cloud.share_page_cap = 1
        done = await self.execute(self.task(episodes=(1, 2, 3)))
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(done.result['landed']), 3)
        self.assertEqual(self.cloud.receives()[0][3], ['500', '501', '502'])

    async def test_share_count_mismatch_stops_before_receiving(self):
        """列出的条目数与 115 回报的总数对不上：不能确认分享完整，不转存（以前会按半份清单转存并「核验通过」）。"""
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        original = self.cloud.share_snap

        def short_listing(payload, **kwargs):
            resp = original(payload, **kwargs)
            resp['data']['count'] += 1  # 115 说还有一条，却怎么翻也拿不到
            return resp

        self.cloud.share_snap = short_listing
        failed = await self.execute(self.task(episodes=(1, 2)))
        self.assertNotEqual(failed.state, TaskState.DONE)
        self.assertEqual(self.cloud.receives(), [])
        self.assertIn('不能确认分享内容完整', self.store.get_task_record(failed.task_id)['error'])

    async def test_partial_transfer_retains_claim_and_manual_recheck_never_resends(self):
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.TS')
        self.cloud.receive_mode['share'] = 'partial'
        ctx = self.task(episodes=(1, 2))
        manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertIsNone(manual.result)
        with self.assertRaises(ConflictError):
            await self.service.reparse(ctx.task_id)
        with self.assertRaises(ConflictError):
            self.service.patch_parsed(ctx.task_id, {'title': '改名'})
        other = self.task(episodes=(1, 2))
        self.assertEqual((await self.execute(other)).state, TaskState.QUEUED)
        await self.service.reconcile_transfer(ctx.task_id)
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
        stage = manual.ns('storage')['manifest']['staging_cid']
        # 115 延迟落地，并把扩展名转成小写。
        self.cloud.add({**self.cloud.shares['share'][1], 'name': 'S01E02.ts'}, stage)
        await self.service.reconcile_transfer(ctx.task_id)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], ['S01E01.mkv', 'S01E02.ts'])
        self.assertEqual((await self.execute(other)).state, TaskState.SKIPPED)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def partial_task(self):
        """分享两集，转存只到了第 1 集：转人工并记下进度。"""
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.receive_mode['share'] = 'partial'
        ctx = self.task(episodes=(1, 2))
        manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertEqual(manual.ns('storage')['partial'], {'landed': 1, 'expected': 2, 'missing': ['S01E02.mkv']})
        return ctx, manual.ns('storage')['manifest']['staging_cid']

    async def test_accept_partial_records_only_verified_episodes(self):
        ctx, _ = await self.partial_task()
        await self.service.accept_partial_transfer(ctx.task_id)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual([x['name'] for x in done.ns('storage')['landed']], ['S01E01.mkv'])
        self.assertEqual((done.parsed.episodes, done.ns('storage')['manifest']['missing']), ([1], ['S01E02.mkv']))
        self.assertTrue(any('按已到的 1 个文件继续' in line for line in done.trail))
        self.assertFalse({'partial', 'accept_partial'} & set(done.ns('storage')))
        self.assertEqual(len(self.cloud.receives()), 1)  # 没到的那集不补转存
        # 没到的第 2 集没有记为已入库：以后别的分享还能转存
        self.cloud.add_share('b', 'Show.S01E02.mkv')
        later = await self.execute(self.task('b', episodes=(2,)))
        self.assertEqual(later.state, TaskState.DONE)
        self.assertEqual(self.claims(), 0)

    async def test_retain_partial_refuses_a_changed_file_then_records_only_landed_episodes(self):
        ctx, stage = await self.partial_task()
        fid = self.cloud.children(stage)[0]['id']
        self.cloud.items[fid].update(size=456, sha1='different')
        review = await self.service.preview_retention(ctx.task_id)
        self.assertTrue(review['files'][0]['sha1_mismatch'])
        self.assertEqual(review['missing'], ['S01E02.mkv'])
        self.service.queue_retention(ctx.task_id, version=review['version'], revision=review['revision'])
        self.cloud.items[fid]['size'] += 1  # preview and Worker must see the same file facts
        manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertNotIn('retain_revision', manual.ns('storage'))
        self.assertIn('文件已变化', self.store.get_task_record(ctx.task_id)['error'])
        self.assertGreater(self.claims(), 0)

        review = await self.service.preview_retention(ctx.task_id)
        self.service.queue_retention(ctx.task_id, version=review['version'], revision=review['revision'])
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.episode_pairs(), [(1, 1)])
        self.assertTrue(done.result['manual_retained'])
        self.assertEqual(done.result['landed'][0]['size'], 457)
        self.assertEqual(done.result['missing'], ['S01E02.mkv'])
        self.assertEqual(self.claims(), 0)
        self.assertEqual(len(self.cloud.receives()), 1)
        self.cloud.add_share('other', 'S01E02.mkv')
        self.assertEqual((await self.execute(self.task('other', episodes=(2,)))).state, TaskState.DONE)

    async def test_retain_needs_real_matching_files_in_the_task_folder(self):
        ctx, stage = await self.partial_task()
        fid = self.cloud.children(stage)[0]['id']
        self.cloud.items[fid]['name'] = 'SomethingElse.mkv'
        with self.assertRaisesRegex(ConflictError, '清单外'):
            await self.service.preview_retention(ctx.task_id)
        del self.cloud.items[fid]
        with self.assertRaisesRegex(ConflictError, '没有已落盘'):
            await self.service.preview_retention(ctx.task_id)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.NEED_MANUAL)

    async def test_accept_partial_with_extension_case_change_keeps_the_matching_manifest_file(self):
        self.cloud.add_share('share', 'S01E01.TS', 'S01E02.ts')
        self.cloud.receive_mode['share'] = 'not_landed'
        ctx = self.task(episodes=(1, 2))
        manual = await self.execute(ctx)
        stage = manual.ns('storage')['manifest']['staging_cid']
        self.cloud.add({**self.cloud.shares['share'][0], 'name': 'S01E01.ts'}, stage)
        await self.service.reconcile_transfer(ctx.task_id)
        checked = await self.execute(ctx)
        self.assertEqual(checked.ns('storage')['partial'], {'landed': 1, 'expected': 2, 'missing': ['S01E02.ts']})
        await self.service.accept_partial_transfer(ctx.task_id)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(done.result['saved_files'], ['S01E01.ts'])
        self.assertEqual(done.parsed.episodes, [1])
        self.assertEqual([f['name'] for f in done.ns('storage')['manifest']['files']], ['S01E01.TS'])
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_accept_partial_needs_files_that_match_the_manifest(self):
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.receive_mode['share'] = 'lost'  # 一个也没到
        ctx = self.task(episodes=(1, 2))
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
        with self.assertRaises(ConflictError):
            await self.service.accept_partial_transfer(ctx.task_id)

    async def test_abandon_deletes_the_staging_folder_and_ignores_the_task(self):
        ctx, stage = await self.partial_task()
        await self.service.abandon_transfer(ctx.task_id)
        skipped = await self.execute(ctx)
        self.assertEqual(skipped.state, TaskState.SKIPPED)
        self.assertNotIn(stage, self.cloud.items)
        self.assertEqual(self.cloud.calls.count(('delete', [stage])), 1)
        self.assertEqual((len(self.cloud.receives()), self.claims()), (1, 0))
        self.assertIn('已放弃这次转存', skipped.trail[-1])

    async def test_abandon_is_verified_and_safe_to_retry(self):
        ctx, stage = await self.partial_task()
        await self.service.abandon_transfer(ctx.task_id)
        self.cloud.fail_delete = 'ignore'  # 返回成功却没删：读回发现
        manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertIn('读回仍在', self.store.get_task_record(ctx.task_id)['error'])
        self.assertIn(stage, self.cloud.items)
        await self.service.abandon_transfer(ctx.task_id)
        self.cloud.fail_delete = 'after'  # 已删除但响应中断
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
        self.assertNotIn(stage, self.cloud.items)
        await self.service.abandon_transfer(ctx.task_id)
        self.assertEqual((await self.execute(ctx)).state, TaskState.SKIPPED)  # 读回已不在，不再删除
        self.assertEqual(self.cloud.calls.count(('delete', [stage])), 2)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_abandon_is_retried_when_115_is_still_running_another_delete(self):
        """同时放弃两条转存时，115 推迟第二个删除（990009「操作尚未执行完成」）：不是令牌失效、也不是风控，到点自动重试。"""
        ctx, stage = await self.partial_task()
        await self.service.abandon_transfer(ctx.task_id)
        self.cloud.fail_delete = 'busy'
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        row = self.store._conn.execute("SELECT state, retries, not_before FROM tasks WHERE task_id=?",
                                       (ctx.task_id,)).fetchone()
        self.assertEqual((row['state'], row['retries']), ('queued', 0))  # 不算失败
        self.assertGreater(row['not_before'], time.time())
        deferred = self.store.get_task(ctx.task_id)
        self.assertTrue(deferred.ns('storage')['abandon'])  # 放弃的决定保留
        self.assertIn('115 还在执行上一个操作', deferred.trail[-1])
        self.assertIsNone(self.credentials.cooldown())  # 不进入风控冷却
        self.assertIn(stage, self.cloud.items)
        await worker._handle(ctx.task_id, TaskState.QUEUED)  # 到点后再执行
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.SKIPPED)
        self.assertNotIn(stage, self.cloud.items)
        self.assertEqual(self.cloud.calls.count(('delete', [stage])), 2)

    async def test_partial_transfer_that_stops_changing_is_notified_early(self):
        from cinedock.core.worker import RECHECK_STABLE_TIMES, RECHECK_WINDOW_SEC
        from cinedock.providers.notify import ConsoleNotify
        notify = ConsoleNotify()
        self.reg.add_provider('notify', notify)
        self.cfg = {**self.cfg, 'providers': {'notify': ['console']}}
        self.pipeline = Pipeline(self.reg, self.store, self.cfg)
        ctx, _ = await self.partial_task()
        worker, now = Worker(self.pipeline, self.store), time.time()

        def notices():
            return self.store._conn.execute("SELECT COUNT(*) FROM outbox WHERE task_id=? AND event='transfer_uncertain'",
                                            (ctx.task_id,)).fetchone()[0]
        for _ in range(RECHECK_STABLE_TIMES - 1):  # 前几次到达数没变化也先不打扰
            now += 3600
            self.assertEqual(await worker.recheck_transfers(now), 1)
            self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
            self.assertEqual(notices(), 0)
        now += 3600
        self.assertEqual(await worker.recheck_transfers(now), 0)  # 第 3 次仍是 1/2：提前提醒，这一轮不复查
        manual = self.store.get_task(ctx.task_id)
        self.assertEqual((manual.state, manual.ns('storage')['auto_recheck']['notified']), (TaskState.NEED_MANUAL, True))
        self.assertEqual(notices(), 1)
        await deliver_all(self.pipeline)
        self.assertEqual(await worker.recheck_transfers(now + 1), 1)  # 后台继续复查
        await self.execute(ctx)
        self.assertEqual(await worker.recheck_transfers(now + RECHECK_WINDOW_SEC * 2), 0)  # 24 小时到了也不再提醒
        self.assertEqual(notices(), 1)
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_transfer_that_never_lands_is_notified_early_with_the_115_response(self):
        """115 接受了转存请求，暂存目录却一直是空的：以前要等 24 小时才提醒，现在连续几次核验结果一样就提醒。"""
        from cinedock.core.worker import RECHECK_STABLE_TIMES
        from cinedock.providers.notify import ConsoleNotify
        notify = ConsoleNotify()
        self.reg.add_provider('notify', notify)
        self.cfg = {**self.cfg, 'providers': {'notify': ['console']}}
        self.pipeline = Pipeline(self.reg, self.store, self.cfg)
        self.cloud.add_share('share', 'S01E07.mkv')
        self.cloud.receive_mode['share'] = 'not_landed'
        ctx = self.task(episodes=(7,))
        manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        # 115 当时的回应写进轨迹，供排查
        self.assertTrue(any(line.endswith('网盘对这次转存请求的回应：{"state": true, "errno": 0, "error": ""}')
                            for line in manual.trail))
        worker, now = Worker(self.pipeline, self.store), time.time()

        def notices():
            return self.store._conn.execute("SELECT COUNT(*) FROM outbox WHERE task_id=? AND event='transfer_uncertain'",
                                            (ctx.task_id,)).fetchone()[0]
        for _ in range(RECHECK_STABLE_TIMES - 1):  # 前几次先不打扰：115 有时要十几分钟才落地
            now += 3600
            self.assertEqual(await worker.recheck_transfers(now), 1)
            self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)
            self.assertEqual(notices(), 0)
        now += 3600
        self.assertEqual(await worker.recheck_transfers(now), 0)  # 第 3 次核验结果仍一样：提前提醒，这一轮不复查
        self.assertEqual(notices(), 1)
        await deliver_all(self.pipeline)
        self.assertEqual(await worker.recheck_transfers(now + 1), 1)  # 后台继续复查
        await self.execute(ctx)
        self.assertEqual(notices(), 1)  # 只提醒一次
        self.assertEqual(len(self.cloud.receives()), 1)  # 始终不重发

    async def test_late_landing_is_rechecked_automatically_and_only_notified_when_giving_up(self):
        from cinedock.core.worker import RECHECK_FIRST_SEC, RECHECK_WINDOW_SEC
        self.cfg = {**self.cfg, 'providers': {'notify': ['console']}}
        self.pipeline = Pipeline(self.reg, self.store, self.cfg)
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.receive_mode['share'] = 'partial'
        ctx = self.task(episodes=(1, 2))
        with self.assertLogs('cinedock.pipeline', 'INFO') as logs:
            manual = await self.execute(ctx)
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertTrue(any(f'任务 {ctx.task_id}' in line and '后台自动复查' in line for line in logs.output))

        def notices(task_id):
            return self.store._conn.execute("SELECT COUNT(*) FROM outbox WHERE task_id=? AND event='transfer_uncertain'",
                                            (task_id,)).fetchone()[0]
        self.assertEqual(notices(ctx.task_id), 0)  # 后台还会复查，先不提醒
        worker, now = Worker(self.pipeline, self.store), time.time()
        self.assertEqual(await worker.recheck_transfers(now), 0)  # 还没到 5 分钟
        first = now + RECHECK_FIRST_SEC + 1
        self.assertEqual(await worker.recheck_transfers(first), 1)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.QUEUED)
        self.assertEqual((await self.execute(ctx)).state, TaskState.NEED_MANUAL)  # 还没到齐
        self.assertEqual(notices(ctx.task_id), 0)
        self.assertEqual(await worker.recheck_transfers(first + 1), 0)  # 间隔翻倍
        stage = manual.ns('storage')['manifest']['staging_cid']
        self.cloud.add(self.cloud.shares['share'][1], stage)  # 115 在后台落地了剩下的文件
        self.assertEqual(await worker.recheck_transfers(first + 2 * RECHECK_FIRST_SEC + 1), 1)
        done = await self.execute(ctx)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertTrue(done.result["verified"])
        self.assertEqual(len(self.cloud.receives()), 1)
        self.assertTrue(any('自动只读核验转存（第 2 次）' in line for line in done.trail))
        self.assertEqual(notices(ctx.task_id), 0)  # 复查通过，整个过程没有打扰
        # 24 小时仍未核验通过：停止自动复查，这时才通知
        self.cloud.add_share('other', 'S01E05.mkv', 'S01E06.mkv')
        self.cloud.receive_mode['other'] = 'partial'
        stuck = self.task('other', title='另一部', episodes=(5, 6))
        await self.execute(stuck)
        late = time.time() + RECHECK_WINDOW_SEC + 10
        self.assertEqual(await worker.recheck_transfers(late), 0)
        stuck = self.store.get_task(stuck.task_id)
        self.assertEqual((stuck.state, stuck.ns('storage')['auto_recheck']['gave_up']), (TaskState.NEED_MANUAL, True))
        self.assertEqual(notices(stuck.task_id), 1)
        self.assertEqual(await worker.recheck_transfers(late + RECHECK_WINDOW_SEC), 0)
        self.assertEqual(notices(stuck.task_id), 1)
        # 放弃复查后人工「核验转存」仍不通过：照常提醒
        await self.service.reconcile_transfer(stuck.task_id)
        self.assertEqual((await self.execute(stuck)).state, TaskState.NEED_MANUAL)

    async def test_expired_share_whose_declared_episodes_are_all_stored_is_a_duplicate(self):
        self.cloud.add_share('a', 'S01E01.mkv', 'S01E02.mkv')
        self.assertEqual((await self.execute(self.task('a', episodes=(1, 2)))).state, TaskState.DONE)
        self.cloud.add_share('b', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.share_gone['b'] = '链接已过期'
        duplicate = await self.execute(self.task('b', episodes=(1, 2)))
        self.assertEqual(duplicate.state, TaskState.SKIPPED)
        self.assertIn('均已入库', duplicate.trail[-1])
        self.cloud.add_share('c', 'S01E02.mkv', 'S01E03.mkv')
        self.cloud.share_gone['c'] = '链接已过期'
        failed = await self.execute(self.task('c', episodes=(2, 3)))  # E03 还没入库：仍是失败，提醒换个资源
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertEqual(self.claims(), 0)

    async def test_corrupt_landed_content_is_not_committed_as_success(self):
        self.cloud.add_share('share', 'S01E01.mkv')
        self.cloud.receive_mode['share'] = 'corrupt'
        manual = await self.execute(self.task())
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        self.assertFalse(self.store.saved_share('share', '1', 'p115'))
        self.assertFalse(any(x[0] == 'rename' for x in self.cloud.calls))

    async def test_dry_run_storage_verifies_in_memory(self):
        """模拟存储：转存都在内存网盘里真实执行并读回核验，不初始化 115 客户端。"""
        with patch('p115client.P115Client', side_effect=AssertionError('不允许初始化真实客户端')):
            registry = discover()
            storage = dryrun.install(registry)
            library = storage.drive.mkdir(0, '剧集')
            cfg = {**self.cfg, 'save_dirs': {'默认': str(library)}, 'defaults': {'save_to': '默认', 'storage': 'dryrun'}}
            pipeline = Pipeline(registry, self.store, cfg)
            ctx = self.task(episodes=(1, 2))
            ctx.source_rule = {'storage': 'dryrun'}
            self.store.save_task(ctx)
            await pipeline.execute_save(ctx)
        self.assertEqual(ctx.state, TaskState.DONE)
        self.assertTrue(ctx.result['storage_verified'])
        manifest = ctx.ns('storage')['manifest']
        self.assertEqual(len(storage.drive.iterdir(int(manifest['staging_cid']))), 2)
        self.assertEqual(storage.drive.get_attr(manifest['staging_cid'])['name'],
                         f'剧集 [cinedock-{ctx.task_id}]')
        self.assertEqual(self.cloud.calls, [])

    async def test_worker_drains_parse_then_save_and_duplicate_tasks(self):
        from cinedock.providers.decision import DefaultDecision
        class Parser:
            name = 'fake'
            async def parse(self, ctx):
                await asyncio.sleep(0.02)
                return ParsedResource(is_media=True, confidence=1, title='剧集', media_type='tv',
                                      season=1, episodes=[1], share_code='share')
        self.reg.add_provider('parser', Parser())
        self.reg.add_provider('decision', DefaultDecision())
        self.pipeline.cfg['defaults'].update({'parser': 'fake', 'approval_mode': 'auto'})
        self.cloud.add_share('share', 'S01E01.mkv')
        for msg_id in ('a', 'b'):
            await self.pipeline.accept(PipelineContext(RawMessage('@bot', msg_id, 'message')))
        worker = Worker(self.pipeline, self.store, concurrency=2)
        await asyncio.wait_for(worker.run(drain=True), timeout=5)
        self.assertEqual(self.store.counts_by_state(), {'done': 1, 'skipped': 1})
        self.assertEqual(len(self.cloud.receives()), 1)

    async def test_waiting_for_claim_does_not_starve_other_queued_tasks(self):
        self.cloud.add_share('share', 'S01E01.mkv', 'S01E02.mkv')
        self.cloud.add_share('other', 'Other.S01E01.mkv')
        self.cloud.receive_mode['share'] = 'partial'
        await self.execute(self.task(episodes=(1, 2)))
        blocked = self.task(episodes=(1, 2))
        runnable = self.task('other', title='Other')
        self.assertEqual(self.store.list_by_state(TaskState.QUEUED, 1)[0]['task_id'], blocked.task_id)
        await self.execute(blocked)
        self.assertEqual(self.store.list_by_state(TaskState.QUEUED, 1)[0]['task_id'], runnable.task_id)
        self.assertEqual((await self.execute(runnable)).state, TaskState.DONE)

    async def test_consumer_failure_stops_worker_and_releases_database_lock(self):
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)
        async def broken_consumer(*args):
            raise RuntimeError('模拟持久层不可用')
        worker._handle = broken_consumer
        with self.assertRaisesRegex(RuntimeError, '持久层'):
            await asyncio.wait_for(worker.run(), timeout=1)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.QUEUED)
        other_store = Store(self.db_path)
        try:
            other_store.acquire_worker()
        finally:
            other_store.close()

    async def test_await_landing_wakes_immediately_when_cancelled(self):
        """停机取消时，转存后的轮询等待应立即结束，不卡满 180 秒。"""
        from cinedock.core.contracts import TransferUncertain
        from cinedock.core.io import run_blocking

        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def never_ready():
            loop.call_soon_threadsafe(started.set)
            raise TransferUncertain('还没落地')

        task = asyncio.create_task(run_blocking(p115._await_landing, never_ready, 180.0))
        await asyncio.wait_for(started.wait(), timeout=2)
        await asyncio.sleep(0.05)  # 已进入 wait_cancel 等待
        t0 = time.monotonic()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        self.assertLess(time.monotonic() - t0, 1.0)

    async def test_cancellation_waits_for_inflight_remote_thread(self):
        from cinedock.core.io import run_blocking
        started, release = threading.Event(), threading.Event()
        completed = []
        def remote_operation():
            started.set()
            release.wait(timeout=2)
            completed.append(True)
        operation = asyncio.create_task(run_blocking(remote_operation))
        try:
            await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)
            operation.cancel()
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await operation
        self.assertEqual(completed, [True])


def ed2k(name, size=1412118844, digest="5cb8d06865e9eec6fec50acf81818cde"):
    return {"name": name, "size": size, "hash": digest, "url": f"ed2k://|file|{name}|{size}|{digest}|/"}


class TestCloudDownload(unittest.IsolatedAsyncioTestCase):
    """只有电驴链接的资源：交给 115 云下载到独占暂存目录，按链接里的文件名与大小核对，保留原文件名。"""

    setUp, tearDown, execute = TestTransferRecovery.setUp, TestTransferRecovery.tearDown, TestTransferRecovery.execute

    DOULUO = "斗罗大陆Ⅱ绝世唐门.2023.S01E177.WEB-DL.2160p.SDR.HEVC.EAC3.mkv"
    HASH = "5cb8d06865e9eec6fec50acf81818cde"

    def task(self, code=None, *, title="斗罗大陆Ⅱ绝世唐门", episodes=(177,), alias="默认", links=None, rule=None):
        ctx = PipelineContext(RawMessage("@bot", str(len(self.store.list_tasks())), "message"))
        ctx.parsed = ParsedResource(is_media=True, media_type="anime", title=title, year=2023, season=1,
                                    episodes=list(episodes), ed2k=links or [ed2k(self.DOULUO)])
        ctx.source_rule = rule or {}
        ctx.save_dir_alias = alias
        ctx.state = TaskState.QUEUED
        self.store.save_task(ctx)
        return ctx

    def cloud_calls(self, kind):
        return [c for c in self.cloud.calls if c[0] == kind]

    async def test_rss_ed2k_download_and_telegram_share_use_same_movie_history(self):
        from cinedock.core import secret_store, tmdb
        from cinedock.plugins import jellyfin
        from cinedock.providers import rss
        from tests.fakes import ingest

        reg = discover()
        reg.providers["storage"]["p115"] = self.storage
        self.pipeline = Pipeline(reg, self.store, {
            **self.cfg, "plugins": {"jellyfin": {"enabled": True}},
            "defaults": {"parser": "regex", "approval_mode": "auto", "save_to": "默认"},
            "sources": [{"bot": "rss:film"}, {"bot": "@movies"}],
        }, require_inventory=True)
        self.store.state_set("jellyfin", "inventory", {
            **jellyfin.inventory([]), "fingerprint": jellyfin.connection()[-1],
            "version": "1", "scanned_at": time.time(),
        })
        name = "Arrival.2016.1080p.mkv"
        link = ed2k(name)["url"]
        xml = f"""<rss version="2.0"><channel><item><title>Arrival (2016) 1080p</title>
          <description><![CDATA[<a href="{link}">离线下载</a>]]></description></item></channel></rss>"""
        first = PipelineContext(next(rss.entries("rss:film", xml.encode())))
        duplicate = PipelineContext(RawMessage("@movies", "2", "Arrival (2016) 1080p https://115.com/s/abc123"))
        hit = {"id": 329865, "title": "Arrival", "release_date": "2016-01-01", "_kind": "movie", "_score": 1}
        with secret_store.override(tmdb_api_key="fake"), patch.object(tmdb, "best_match", return_value=(hit, [])), \
                patch.object(tmdb, "details", return_value={}):
            await ingest(self.pipeline, first)
            self.assertEqual(first.state, TaskState.QUEUED, first.trail)
            done = await self.execute(first)
            self.assertEqual(done.state, TaskState.DONE, done.trail)
            self.assertEqual(done.result["via"], "cloud_download")
            self.assertEqual(done.result["saved_files"], [name])
            self.cloud.add_share("abc123", name)
            await ingest(self.pipeline, duplicate)
            other = await self.execute(duplicate)
            self.assertEqual(other.state, TaskState.SKIPPED, other.trail)
        self.assertEqual(len(self.cloud_calls("cloud_add")), 1)
        self.assertEqual(self.cloud.receives(), [])

    async def test_file_115_already_has_lands_at_once_with_original_name(self):
        done = await self.execute(self.task())
        self.assertEqual(done.state, TaskState.DONE)
        stage = done.ns("storage")["manifest"]["staging_cid"]
        self.assertEqual(self.cloud_calls("cloud_add"), [("cloud_add", self.HASH, stage)])  # 加到独占暂存目录
        self.assertEqual(done.result["via"], "cloud_download")
        fid = int(done.ns("storage")["landed"][0]["id"])
        self.assertEqual(self.cloud.items[fid]["name"], self.DOULUO)
        self.assertEqual(self.cloud.cloud_tasks, {})  # 核验通过后删掉任务记录（不删文件）
        self.assertEqual(self.cloud_calls("cloud_del")[-1], ("cloud_del", [self.HASH], 0))

    async def test_retain_ed2k_size_mismatch_does_not_modify_115(self):
        manual = await self.waiting_task()
        self.cloud.cloud_finish(self.HASH)
        stage = manual.ns('storage')['manifest']['staging_cid']
        fid = self.cloud.children(stage)[0]['id']
        self.cloud.items[fid]['size'] -= 123
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        self.assertIn('大小与清单不一致', self.store.get_task_record(manual.task_id)['error'])
        # 人工确认应原样保留，即使此前请求过核验后重命名。
        checked.ns('storage')['manifest']['files'][0]['rename_to'] = 'Renamed.mkv'
        self.store.save_task(checked)
        review = await self.service.preview_retention(manual.task_id)
        expected = review['files'][0]
        self.assertEqual(expected['expected_size'] - expected['size'], 123)
        self.service.queue_retention(manual.task_id, version=review['version'], revision=review['revision'])
        done = await self.execute(manual)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertTrue(done.result['manual_retained'])
        self.assertEqual(done.result['saved_files'], [expected['name']])
        self.assertEqual(self.cloud.items[fid]['name'], expected['name'])
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)
        for action in ('delete', 'rename', 'cloud_del'):
            self.assertEqual(self.cloud_calls(action), [])

    async def test_an_old_finished_task_for_the_same_link_is_replaced(self):
        """115 只认一次同一个链接：已完成的旧任务记录在时文件不会放进新目录，删掉记录再加。"""
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 2, "percentDone": 100,
                                             "name": self.DOULUO, "size": 1412118844, "wp_path_id": "2"}
        done = await self.execute(self.task())
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud_calls("cloud_add")), 2)
        self.assertEqual(self.cloud_calls("cloud_del")[0], ("cloud_del", [self.HASH], 0))

    async def test_same_link_still_downloading_elsewhere_defers_with_backoff(self):
        """同一链接已在别处下载中：抛 StorageBusy 延迟排队，不耗重试次数；连续命中指数退避（2/4 分钟）。"""
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 1, "percentDone": 30,
                                             "name": self.DOULUO, "size": 1412118844, "wp_path_id": "2"}
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)

        await worker._handle(ctx.task_id, TaskState.QUEUED)
        first = self.store.get_task(ctx.task_id)
        self.assertEqual(first.state, TaskState.QUEUED)
        self.assertEqual(first.ns("storage")["phase"], "ready")  # 请求没有发出，回到发送前
        row = self.store._conn.execute(
            "SELECT retries, not_before FROM tasks WHERE task_id=?", (ctx.task_id,)).fetchone()
        self.assertEqual(row["retries"], 0)
        record = first.ns("storage")["cloud_busy"]
        self.assertEqual(record["count"], 1)
        self.assertGreater(row["not_before"], time.time() + 100)   # 首次退避 120s
        self.assertLess(row["not_before"], time.time() + 140)
        self.assertNotIn("cloud_del", [c[0] for c in self.cloud.calls])  # 别处还在下的任务不动

        # 仍在下：第二次命中，count=2、退避 240s
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        second = self.store.get_task(ctx.task_id)
        self.assertEqual(second.ns("storage")["cloud_busy"]["count"], 2)
        nb2 = self.store._conn.execute(
            "SELECT not_before FROM tasks WHERE task_id=?", (ctx.task_id,)).fetchone()["not_before"]
        self.assertGreater(nb2, time.time() + 220)
        self.assertLess(nb2, time.time() + 260)

    async def test_same_link_busy_backoff_caps_at_30_minutes(self):
        ctx = self.task()
        ctx.ns("storage")["cloud_busy"] = {"since": time.time() - 3600, "count": 6}  # 下一次 count=7
        self.store.save_task(ctx)
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 1,
                                             "name": self.DOULUO, "size": 1, "wp_path_id": "2"}
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        deferred = self.store.get_task(ctx.task_id)
        self.assertEqual(deferred.ns("storage")["cloud_busy"]["count"], 7)
        nb = self.store._conn.execute(
            "SELECT not_before FROM tasks WHERE task_id=?", (ctx.task_id,)).fetchone()["not_before"]
        self.assertGreater(nb, time.time() + 1780)  # 2**6*120=7680 封顶 1800
        self.assertLessEqual(nb, time.time() + 1810)

    async def test_same_link_downloading_over_24h_goes_manual(self):
        """累计退避超过 24 小时仍在下：转 permanent 拒绝，标记不自动重试，留给人工到 115 确认。"""
        ctx = self.task()
        ctx.ns("storage")["cloud_busy"] = {"since": time.time() - 25 * 3600, "count": 20}
        self.store.save_task(ctx)
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 1,
                                             "name": self.DOULUO, "size": 1, "wp_path_id": "2"}
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        task = self.store.get_task(ctx.task_id)
        self.assertEqual(task.state, TaskState.FAILED)
        self.assertTrue(task.ns("task").get("no_auto_retry"))
        self.assertIn("超过 24 小时", self.store.get_task_record(ctx.task_id)["error"])
        self.assertNotIn("cloud_busy", task.ns("storage"))  # 超窗后清掉退避计数

    async def test_same_link_finishes_then_replaces_and_clears_busy(self):
        """退避期间任务下完：下一轮删掉旧记录、重新加到独占目录并入库，cloud_busy 被清除。"""
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 1, "percentDone": 30,
                                             "name": self.DOULUO, "size": 1412118844, "wp_path_id": "2"}
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        self.assertEqual(self.store.get_task(ctx.task_id).state, TaskState.QUEUED)  # 先退避

        # 115 侧已下完（status=2）：再跑一轮走“旧任务完成→删记录→重新添加→落地”
        self.cloud.cloud_tasks[self.HASH].update(status=2, percentDone=100)
        done = await self.execute(self.store.get_task(ctx.task_id))
        self.assertEqual(done.state, TaskState.DONE)
        self.assertNotIn("cloud_busy", done.ns("storage"))

    async def test_failure_after_some_links_were_accepted_is_verified_not_resent(self):
        """两个链接：一个加上了（已在往暂存目录下载），另一个已有旧任务，删旧记录时 115 触发风控。
        已经有下载发生，不能当作什么都没发出而回到发送前：只读核验，冷却后按下载进度复查。"""
        other, digest = "Other.S01E178.mkv", "6cb8d06865e9eec6fec50acf81818cde"
        self.cloud.cloud_mode[digest] = "slow"
        self.cloud.cloud_tasks[self.HASH] = {"info_hash": self.HASH, "status": 2, "percentDone": 100,
                                             "name": self.DOULUO, "size": 1412118844, "wp_path_id": "2"}
        self.cloud.task_del_failure = {"state": False, "errno": 911, "error": "请验证账号"}
        ctx = self.task(episodes=(177, 178), links=[ed2k(self.DOULUO), ed2k(other, 1000, digest)])
        await Worker(self.pipeline, self.store)._handle(ctx.task_id, TaskState.QUEUED)
        deferred = self.store.get_task(ctx.task_id)
        self.assertEqual(deferred.state, TaskState.QUEUED)  # 冷却结束后只读核验
        self.assertEqual(deferred.ns("storage")["phase"], "receiving")
        self.assertIn("改为只读核验，不重发", "\n".join(deferred.trail))
        self.assertEqual(len(self.cloud_calls("cloud_add")), 2)  # 第一次添加的两个链接，没有再加

    async def test_expired_login_when_adding_links_pauses_storage(self):
        """添加云下载时 cookie 已失效：一个都没加上，回到发送前，Worker 暂停存储、不消耗重试次数。"""
        original = self.cloud.clouddownload_task_add_urls
        self.cloud.clouddownload_task_add_urls = lambda payload: {"state": False, "errno": 99, "error": "请重新登录"}
        ctx = self.task()
        worker = Worker(self.pipeline, self.store)
        await worker._handle(ctx.task_id, TaskState.QUEUED)
        paused = self.store.get_task(ctx.task_id)
        retries = self.store._conn.execute("SELECT retries FROM tasks WHERE task_id=?", (ctx.task_id,)).fetchone()[0]
        self.assertEqual((paused.state, paused.ns("storage")["phase"], retries), (TaskState.QUEUED, "ready", 0))
        self.assertTrue(worker.storage_paused)
        self.cloud.clouddownload_task_add_urls = original
        self.assertEqual((await self.execute(paused)).state, TaskState.DONE)

    async def test_slow_download_waits_with_progress_then_lands_on_recheck(self):
        self.cloud.cloud_mode[self.HASH] = "slow"
        with patch.object(p115, 'CLOUD_WAIT', 0):
            manual = await self.execute(self.task())
        self.assertEqual(manual.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)["error"]
        self.assertIn("115 云下载还没完成：已到 0/1 个文件，1 个还在下载，进度 40%", error)
        self.cloud.cloud_finish(self.HASH)
        await self.service.reconcile_transfer(manual.task_id)
        done = await self.execute(manual)
        self.assertEqual(done.state, TaskState.DONE)
        self.assertEqual(len(self.cloud_calls("cloud_add")), 1)  # 复查只读核验，不重新加任务

    async def waiting_task(self, links=None, *, title='示例剧集'):
        links = links or [ed2k('Example.S01E18.2160p.mkv')]
        self.cloud.cloud_mode.update({f['hash']: 'slow' for f in links})
        with patch.object(p115, 'CLOUD_WAIT', 0):
            return await self.execute(self.task(title=title, episodes=(18,), links=links))

    async def test_completed_download_waits_for_files_without_saying_still_downloading(self):
        manual = await self.waiting_task()
        self.cloud.cloud_tasks[self.HASH].update(status=2, percentDone=100)
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)['error']
        self.assertIn('已到 0/1 个文件', error)
        self.assertIn('1 个已完成，等待暂存目录文件核验', error)
        self.assertNotIn('还在下载', error)
        self.assertIsNone(checked.result)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)
        self.assertEqual(self.cloud_calls('cloud_del'), [])
        self.cloud.cloud_finish(self.HASH)
        await self.service.reconcile_transfer(manual.task_id)
        self.assertEqual((await self.execute(manual)).state, TaskState.DONE)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)

    async def test_full_progress_without_done_status_still_requires_verification(self):
        manual = await self.waiting_task()
        self.cloud.cloud_tasks[self.HASH].update(percentDone=100)
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)['error']
        self.assertIn('进度已到 100%，等待 115 确认完成', error)
        self.assertIsNone(checked.result)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)
        self.assertEqual(self.cloud_calls('cloud_del'), [])

    async def test_waiting_download_uses_115_waiting_state_instead_of_running(self):
        manual = await self.waiting_task()
        self.cloud.cloud_tasks[self.HASH].update(
            status=1, percentDone=0, display_status='waiting', status_text='等待中',
            waiting_text='等待中', rateDownload=0, peers=0)
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)['error']
        self.assertIn('1 个在 115 等待下载，进度 0%', error)
        self.assertNotIn('还在下载', error)
        self.assertNotIn('无源', error)  # 115 只说等待，不能据此认定资源没有下载源。
        self.assertIsNone(checked.result)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)
        self.assertEqual(self.cloud_calls('cloud_del'), [])

    async def test_matching_files_win_over_stale_download_status(self):
        manual = await self.waiting_task()
        manifest = manual.ns('storage')['manifest']
        self.cloud.add(manifest['files'][0], manifest['staging_cid'])
        self.assertEqual(self.cloud.cloud_tasks[self.HASH]['status'], 1)
        await self.service.reconcile_transfer(manual.task_id)
        self.assertEqual((await self.execute(manual)).state, TaskState.DONE)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)

    async def test_completed_download_does_not_hide_a_filename_mismatch(self):
        manual = await self.waiting_task()
        self.cloud.cloud_finish(self.HASH)
        stage = manual.ns('storage')['manifest']['staging_cid']
        landed = self.cloud.children(stage)[0]
        self.cloud.items[landed['id']]['name'] = 'Different.S01E18.2160p.mkv'
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)['error']
        self.assertIn('落地文件名称或大小与清单不一致', error)
        self.assertNotIn('还在下载', error)
        self.assertIsNone(checked.result)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 1)
        self.assertEqual(self.cloud_calls('cloud_del'), [])

    async def test_completed_download_keeps_size_count_and_directory_checks(self):
        for index, mismatch in enumerate(('size', 'extra', 'directory'), 1):
            with self.subTest(mismatch=mismatch):
                digest = f'{index:032x}'
                manual = await self.waiting_task([ed2k('Example.S01E18.mkv', digest=digest)],
                                                 title=f'示例剧集{index}')
                self.cloud.cloud_finish(digest)
                stage = manual.ns('storage')['manifest']['staging_cid']
                landed = self.cloud.children(stage)[0]
                if mismatch == 'size':
                    self.cloud.items[landed['id']]['size'] += 1
                elif mismatch == 'extra':
                    self.cloud.add({**landed, 'name': 'Unexpected.mkv'}, stage)
                else:
                    folder = self.cloud.add(Cloud.directory(0, stage, 'Nested'), stage)
                    self.cloud.items[landed['id']]['parent_id'] = folder['id']
                await self.service.reconcile_transfer(manual.task_id)
                checked = await self.execute(manual)
                self.assertEqual(checked.state, TaskState.NEED_MANUAL)
                error = self.store.get_task_record(manual.task_id)['error']
                self.assertIn('不一致', error)
                self.assertNotIn('还在下载', error)
                self.assertIsNone(checked.result)
                self.assertEqual(len(self.cloud_calls('cloud_add')), index)
                self.assertEqual(self.cloud_calls('cloud_del'), [])

    async def test_unexpected_file_prevents_failure_or_retry_when_download_record_is_gone(self):
        for index, status in enumerate(('absent', 'failed'), 1):
            with self.subTest(status=status):
                digest = f'{index:032x}'
                manual = await self.waiting_task([ed2k('Example.S01E18.mkv', digest=digest)],
                                                 title=f'示例剧集{index}')
                manifest = manual.ns('storage')['manifest']
                self.cloud.add({**manifest['files'][0], 'name': 'Unexpected.mkv'}, manifest['staging_cid'])
                if status == 'absent':
                    self.cloud.cloud_tasks.pop(digest)
                else:
                    self.cloud.cloud_tasks[digest]['status'] = -1
                await self.service.reconcile_transfer(manual.task_id)
                checked = await self.execute(manual)
                self.assertEqual(checked.state, TaskState.NEED_MANUAL)
                self.assertEqual(checked.ns('storage')['phase'], 'receiving')
                self.assertIn('落地文件名称或大小与清单不一致',
                              self.store.get_task_record(manual.task_id)['error'])
                self.assertEqual(self.cloud_calls('cloud_del'), [])
        self.assertEqual(len(self.cloud_calls('cloud_add')), 2)

    async def test_mixed_download_states_report_only_verified_files_as_arrived(self):
        links = [ed2k(f'Example.S01E{i:02d}.mkv', 100 + i, f'{i:032x}') for i in range(1, 6)]
        manual = await self.waiting_task(links)
        self.cloud.cloud_finish(links[0]['hash'])
        self.cloud.cloud_tasks[links[1]['hash']].update(status=2, percentDone=100)
        self.cloud.cloud_tasks[links[3]['hash']]['status'] = -1
        self.cloud.cloud_tasks.pop(links[4]['hash'])
        await self.service.reconcile_transfer(manual.task_id)
        checked = await self.execute(manual)
        self.assertEqual(checked.state, TaskState.NEED_MANUAL)
        error = self.store.get_task_record(manual.task_id)['error']
        self.assertIn('已到 1/5 个文件', error)
        self.assertIn('1 个已完成，等待暂存目录文件核验', error)
        self.assertIn('1 个还在下载，进度 40%', error)
        self.assertIn('1 个下载失败', error)
        self.assertIn('1 个在云下载里找不到', error)
        self.assertEqual(checked.ns('storage')['partial']['landed'], 1)
        self.assertEqual(len(self.cloud_calls('cloud_add')), 5)
        self.assertEqual(self.cloud_calls('cloud_del'), [])

    async def test_cloud_task_list_failure_is_not_read_as_missing_tasks(self):
        """查云下载任务时 cookie 失效：不能当成「云下载里没有这次的任务」（那样会重新发送），而是报登录失效让 Worker 暂停。"""
        self.cloud.cloud_mode[self.HASH] = "slow"
        with patch.object(p115, 'CLOUD_WAIT', 0):
            manual = await self.execute(self.task())
        self.cloud.task_list_failure = {"state": False, "errno": 99, "error": "请重新登录"}
        await self.service.reconcile_transfer(manual.task_id)
        worker = Worker(self.pipeline, self.store)
        await worker._handle(manual.task_id, TaskState.QUEUED)
        checked = self.store.get_task(manual.task_id)
        error = self.store.get_task_record(checked.task_id)["error"]
        self.assertTrue(self.storage.is_auth_failure(error), error)
        self.assertNotIn("没有这次的任务", error)
        self.assertTrue(worker.storage_paused)  # 暂停存储，重新登录后继续核验
        self.assertEqual((checked.state, checked.ns("storage")["phase"]), (TaskState.QUEUED, "receiving"))  # 只核验
        self.cloud.task_list_failure = None
        self.cloud.cloud_finish(self.HASH)
        self.assertEqual((await self.execute(checked)).state, TaskState.DONE)
        self.assertEqual(len(self.cloud_calls("cloud_add")), 1)

    async def test_failed_download_fails_the_task_without_retry(self):
        self.cloud.cloud_mode[self.HASH] = "fail"
        with patch.object(p115, 'CLOUD_WAIT', 0):
            failed = await self.execute(self.task())
        self.assertEqual(failed.state, TaskState.FAILED)
        self.assertIn("无法转存：115 云下载失败", self.store.get_task_record(failed.task_id)["error"])
        self.assertTrue(failed.ns("task")["no_auto_retry"])

    async def test_abandoning_a_slow_download_removes_the_cloud_task(self):
        self.cloud.cloud_mode[self.HASH] = "slow"
        with patch.object(p115, 'CLOUD_WAIT', 0):
            manual = await self.execute(self.task())
        stage = manual.ns("storage")["manifest"]["staging_cid"]
        await self.service.abandon_transfer(manual.task_id)
        self.assertEqual((await self.execute(manual)).state, TaskState.SKIPPED)
        self.assertEqual(self.cloud.cloud_tasks, {})  # 不再往删掉的目录里下
        self.assertNotIn(stage, self.cloud.items)

    async def test_episode_choice_follows_the_source_setting_and_non_videos_are_ignored(self):
        """消息里的电驴链接相当于分享里的文件：默认都下；「只转存消息写明的集」时只下写明的那集。字幕等不下。"""
        links = [ed2k(f"Show.S01E0{i}.1080p.mkv", 100 + i, f"{i:032x}") for i in (1, 2)]
        links.append(ed2k("Show.S01E01.ass", 5, "f" * 32))
        done = await self.execute(self.task(title="Show", episodes=(2,), links=links))
        self.assertEqual(done.result["saved_files"], ["Show.S01E01.1080p.mkv", "Show.S01E02.1080p.mkv"])
        self.assertNotIn("f" * 32, [c[1] for c in self.cloud_calls("cloud_add")])
        self.cloud.calls.clear()
        links = [ed2k(f"Other.S01E0{i}.1080p.mkv", 200 + i, f"{i + 10:032x}") for i in (1, 2)]
        done = await self.execute(self.task(title="Other", episodes=(2,), links=links,
                                            rule={"episodes_from": "message"}))
        self.assertEqual(done.result["saved_files"], ["Other.S01E02.1080p.mkv"])
        self.assertEqual([c[1] for c in self.cloud_calls("cloud_add")], [f"{12:032x}"])


class TestCloudTasksPaging(unittest.TestCase):
    """cloud_tasks 翻页完整性：翻满上限且可能还有页时不能把“没找到”当成“不存在”。"""

    class PagedClient:
        def __init__(self, page_count, target_page=None, target_hash='target-hash', omit_count=False):
            self.page_count = page_count
            self.target_page = target_page
            self.target_hash = target_hash
            self.omit_count = omit_count
            self.pages_fetched = []

        def clouddownload_task_list(self, payload):
            page = int(payload['page'])
            self.pages_fetched.append(page)
            tasks = []
            # 每页放若干无关任务，保证目标不在常规页内
            for i in range(5):
                tasks.append({'info_hash': f'other-{page}-{i}', 'status': 1})
            if self.target_page == page:
                tasks.append({'info_hash': self.target_hash, 'status': 1})
            resp = {'state': True, 'page': page, 'tasks': tasks}
            if not self.omit_count:
                resp['page_count'] = self.page_count
            return resp

        def clouddownload_task_add_urls(self, payload):
            return {'state': False, 'data': {'result': [
                {'state': False, 'errcode': 10008, 'info_hash': self.target_hash}]}}

    def test_capped_with_more_pages_raises_incomplete(self):
        client = self.PagedClient(page_count=20)  # 只翻 10 页，目标始终不在
        with self.assertRaises(drive.ListingIncomplete):
            cloud.cloud_tasks(client, {'target-hash'})
        self.assertEqual(client.pages_fetched, list(range(1, cloud.CLOUD_PAGES + 1)))

    def test_found_before_cap_returns_and_stops(self):
        client = self.PagedClient(page_count=20, target_page=3)
        found = cloud.cloud_tasks(client, {'target-hash'})
        self.assertIn('target-hash', found)
        self.assertEqual(client.pages_fetched, [1, 2, 3])

    def test_reached_declared_last_page_and_absent_returns_partial(self):
        client = self.PagedClient(page_count=3)  # 服务端声明只有 3 页
        found = cloud.cloud_tasks(client, {'target-hash'})
        self.assertEqual(found, {})  # 已到末页仍没有：确实不存在，不抛错

    def test_missing_page_count_with_nonempty_pages_keeps_paging_then_raises(self):
        client = self.PagedClient(page_count=1, omit_count=True)  # 服务端不回报总页数
        with self.assertRaises(drive.ListingIncomplete):
            cloud.cloud_tasks(client, {'target-hash'})
        self.assertEqual(client.pages_fetched, list(range(1, cloud.CLOUD_PAGES + 1)))

    def test_cloud_add_incomplete_does_not_drop_existing_task(self):
        storage = p115.P115Storage.__new__(p115.P115Storage)
        client = self.PagedClient(page_count=20)
        files = [{'id': 'target-hash', 'name': 'x.mkv', 'url': 'ed2k://|file|x.mkv|1|abc|/'}]
        dropped = []
        with patch.object(p115, 'cloud_drop', lambda c, h: dropped.append(h)):
            with self.assertRaises(drive.ListingIncomplete):
                storage._cloud_add(client, files, 1, {})
        self.assertEqual(dropped, [])  # 列不全时绝不删除“可能仍在下载”的旧任务


class TestStorageEpisodeSelection(unittest.TestCase):
    ITEMS = [
        {"id": "1", "name": "Show.S01E08.mkv"},
        {"id": "2", "name": "Show.S01E09.mkv"},
        {"id": "3", "name": "Show.S01E10.mkv"},
    ]

    def test_share_listing_is_source_of_truth_and_skips_stored(self):
        parsed = ParsedResource(media_type="tv", episodes=[10])  # 消息只提示最新一集
        selected = _select_video_items(self.ITEMS, parsed, stored=[[1, 8]])
        self.assertEqual([item["id"] for item in selected["files"]], ["2", "3"])
        self.assertEqual((selected["episodes"], selected["season"]), ([9, 10], 1))

    def test_corroborated_legacy_patterns_from_failed_shares(self):
        cases = {
            '[H265]马大帅{:02d}.mkv': (1, 4, 9),
            '[H265]暗算{:02d}.mkv': (1, 2, 3),
            '我和僵屍有個約會{:02d}.ts': (1, 2, 3),
            '滤镜_{:02d}_4K HDR.mp4': (17, 20, 22),
            'TVB Drama 劍魔獨孤求敗 1080P {:d}_21 - 國語中字.mp4': (1, 2, 3),
        }
        for pattern, episodes in cases.items():
            with self.subTest(pattern):
                files = [{'id': str(ep), 'name': pattern.format(ep)} for ep in reversed(episodes)]
                result = _select_video_items(files, ParsedResource(media_type='tv'), stored=[[1, episodes[0]]])
                self.assertEqual(result['episodes'], list(episodes[1:]))
        files = [{'id': str(i), 'name': name} for i, name in enumerate([
            '1-01.烦恼的生日-720P 高清-AVC.mp4', '10-10.老婆是自己的好-720P 高清-AVC.mp4',
            '100-100.唔食最安全-720P 高清-AVC.mp4',
        ])]
        self.assertEqual(_select_video_items(files, ParsedResource(media_type='tv'))['episodes'], [1, 10, 100])

    def test_long_bundle_is_not_received_automatically_but_is_ignored_if_already_stored(self):
        from cinedock.core.contracts import AlreadyStored, NeedsManual

        files = [{'id': '1', 'name': '砚边青梅 - S03E01-E63 - 1080p - 30fps - SDR - H265 - AAC 2.0.mp4'}]
        parsed = ParsedResource(media_type='tv', season=3)
        with self.assertRaisesRegex(NeedsManual, '单文件多集'):
            _select_video_items(files, parsed)
        with self.assertRaises(AlreadyStored):
            _select_video_items(files, parsed, stored=[[3, i] for i in range(1, 64)])

    def test_total_suffix_does_not_confirm_a_later_season(self):
        from cinedock.core.contracts import NeedsManual

        files = [{'id': str(ep), 'name': f'TVB Drama 劍魔獨孤求敗 1080P {ep}_21 - 國語中字.mp4'}
                 for ep in (1, 2, 3)]
        with self.assertRaises(NeedsManual):
            _select_video_items(files, ParsedResource(media_type='tv', season=4))

    def test_roman_part_needs_corroboration_for_season(self):
        from cinedock.core.contracts import NeedsManual

        files = [{'id': str(i), 'name': f'本港台 - 我和殭屍有個約會 IIEP{i:02}双语简繁字幕.mkv'}
                 for i in (1, 2, 3)]
        with self.assertRaises(NeedsManual):
            _select_video_items(files, ParsedResource(media_type='tv'))
        with self.assertRaises(NeedsManual):
            _select_video_items(files, ParsedResource(media_type='tv', season=1))
        self.assertEqual(_select_video_items(files, ParsedResource(media_type='tv', season=2))['pairs'],
                         [[2, 1], [2, 2], [2, 3]])
        for file in files:
            file['folder'] = ['Season 2']
        self.assertEqual(_select_video_items(files, ParsedResource(media_type='tv'))['season'], 2)

    def test_legacy_inference_does_not_guess_copy_numbers_or_technical_digits(self):
        from cinedock.core.contracts import NeedsManual

        examples = [
            ['陀枪师姐1 (7).mkv', '陀枪师姐1 (5).mkv', '陀枪师姐1 (3).mkv'],
            ['古灵精探 (5).mkv', '古灵精探 (9).mkv', '古灵精探 (7).mkv'],
            ['进击的巨人完结篇前篇.mp4', '进击的巨人完结篇后篇.mp4'],
            ['剧集720.mkv', '剧集480.mkv', '剧集576.mkv'],
            ['马大帅01.mkv', '马大帅02.mkv'],
            ['马大帅01.mkv', '马大帅01.mp4', '马大帅02.mkv', '马大帅03.mkv'],
        ]
        for names in examples:
            with self.subTest(names=names), self.assertRaisesRegex(NeedsManual, '无法从文件名识别集号'):
                _select_video_items([{'id': str(i), 'name': name} for i, name in enumerate(names)],
                                    ParsedResource(media_type='tv'))

    def test_empty_llm_episodes_still_select_from_filenames(self):
        selected = _select_video_items(self.ITEMS, ParsedResource(media_type="tv"))
        self.assertEqual(selected["episodes"], [8, 9, 10])

    def test_message_scope_restricts_to_declared_episodes(self):
        parsed = ParsedResource(media_type="tv", episodes=[9, 10])
        selected = _select_video_items(self.ITEMS, parsed, scope="message")
        self.assertEqual([item["id"] for item in selected["files"]], ["2", "3"])

    def test_message_scope_requires_all_declared_episodes(self):
        from cinedock.core.contracts import NeedsManual
        parsed = ParsedResource(media_type="tv", episodes=[9, 10])
        with self.assertRaises(NeedsManual):
            _select_video_items([{"id": "2", "name": "Show.S01E09.mkv"}], parsed, scope="message")

    def test_ambiguous_incremental_share_fails_closed(self):
        from cinedock.core.contracts import NeedsManual
        parsed = ParsedResource(media_type="tv", episodes=[9])
        with self.assertRaises(NeedsManual):
            _select_video_items([self.ITEMS[1], {"id": "4", "name": "video.mkv"}], parsed, stored=[[1, 9]])

    def test_all_stored_raises_already_stored(self):
        from cinedock.core.contracts import AlreadyStored
        with self.assertRaises(AlreadyStored):
            _select_video_items(self.ITEMS, ParsedResource(media_type="tv"), stored=[[1, 8], [1, 9], [1, 10]])

    def test_extras_are_dropped_before_episode_detection(self):
        items = [*self.ITEMS[:1], {"id": "9", "name": "预告片.mp4"}, {"id": "8", "name": "Show.Sample.mkv"}]
        selected = _select_video_items(items, ParsedResource(media_type="tv"))
        self.assertEqual([item["id"] for item in selected["files"]], ["1"])

    def test_movie_drops_small_extras_and_rejects_multiple_mains(self):
        from cinedock.core.contracts import NeedsManual
        movie = ParsedResource(media_type="movie")
        items = [{"id": "m", "name": "Film.2160p.mkv", "size": 20_000},
                 {"id": "f", "name": "Featurette.mkv", "size": 900},
                 {"id": "x", "name": "Bonus.mkv", "size": 1_000}]
        selected = _select_video_items(items, movie)
        self.assertEqual([x["id"] for x in selected["files"]], ["m"])
        self.assertEqual((selected["season"], selected["episodes"], selected["pairs"]), (None, [], []))
        with self.assertRaises(NeedsManual):
            _select_video_items([{"id": "a", "name": "Film.CD1.mkv", "size": 9_000},
                                 {"id": "b", "name": "Film.CD2.mkv", "size": 8_000}], movie)

    def test_movie_never_selects_an_explicit_ad_even_if_it_is_large(self):
        from cinedock.core.contracts import NeedsManual
        parsed = ParsedResource(media_type="movie")
        movie = {"id": "m", "name": "Film.mkv", "size": 2 << 30}
        advert = {"id": "a", "name": "广告视频.mp4", "size": 10 << 30}
        self.assertEqual(_select_video_items([advert, movie], parsed)["files"], [movie])
        with self.assertRaisesRegex(NeedsManual, "未找到正片"):
            _select_video_items([advert], parsed)

    def test_disc_named_after_its_bundled_extras_is_still_the_movie(self):
        # 原盘文件名列出附带内容：「花絮中字」
        from cinedock.core.contracts import NeedsManual
        disc = {"id": "d", "name": "[Film 2018][原盘 简繁字幕 花絮中字][40.91G].iso", "size": 40 << 30}
        trailer = {"id": "t", "name": "Film 预告片.mp4", "size": 80 << 20}
        movie = ParsedResource(media_type="movie")
        self.assertEqual([x["id"] for x in _select_video_items([disc, trailer], movie)["files"]], ["d"])
        with self.assertRaises(NeedsManual):  # 只有预告片
            _select_video_items([trailer], movie)
        with self.assertRaises(NeedsManual):  # 剧集分享里只有花絮时仍转人工
            _select_video_items([{**disc, "name": "Show 花絮 E01.mkv"}], ParsedResource(media_type="tv"))

    MULTI = [{"id": "11", "name": "Show.S01E01.mkv"}, {"id": "12", "name": "Show.S01E02.mkv"},
             {"id": "21", "name": "Show.S02E01.mkv"}, {"id": "22", "name": "Show.S02E02.mkv"}]

    def test_multi_season_share_is_received_season_by_season(self):
        selected = _select_video_items(self.MULTI, ParsedResource(media_type="tv"), stored=[[1, 1]])
        self.assertEqual([(x["id"], x["season"], x["episode"]) for x in selected["files"]],
                         [("12", 1, 2), ("21", 2, 1), ("22", 2, 2)])
        self.assertEqual((selected["season"], selected["episodes"], selected["pairs"]),
                         (None, [1, 2], [[1, 2], [2, 1], [2, 2]]))

    def test_message_season_still_restricts_multi_season_share(self):
        selected = _select_video_items(self.MULTI, ParsedResource(media_type="tv", season=2))
        self.assertEqual(([x["id"] for x in selected["files"]], selected["season"], selected["pairs"]),
                         (["21", "22"], 2, [[2, 1], [2, 2]]))

    def test_ambiguous_multi_season_shares_still_stop_before_transfer(self):
        from cinedock.core.contracts import AlreadyStored, NeedsManual
        cases = {
            "有文件名不带季号": [*self.MULTI, {"id": "9", "name": "Show.E03.mkv"}],
            "第 2 季第 1 集有多个文件": [*self.MULTI, {"id": "23", "name": "Show.S02E01.1080p.mkv"}],
        }
        for reason, items in cases.items():
            with self.subTest(reason), self.assertRaisesRegex(NeedsManual, reason):
                _select_video_items(items, ParsedResource(media_type="tv"))
        with self.assertRaisesRegex(NeedsManual, "消息只写了集数"):
            _select_video_items(self.MULTI, ParsedResource(media_type="tv", episodes=[1]), scope="message")
        with self.assertRaisesRegex(AlreadyStored, "2 季共 4 集"):
            _select_video_items(self.MULTI, ParsedResource(media_type="tv"), stored=[[1, 1], [1, 2], [2, 1], [2, 2]])


class TestListDir(unittest.TestCase):
    """CineDock 自己逐页列 115 目录：目录不在时报错而不是无限重试，翻页不重复计数，超时有限重试。"""

    def setUp(self):
        self.cloud = Cloud()
        sdk = patch.dict('sys.modules', {'p115client': self.cloud.sdk()})
        sdk.start()
        self.addCleanup(sdk.stop)
        self.listings = []
        self.cloud.before_listing = lambda cid, offset: self.listings.append((cid, offset))

    def files(self, count, parent=1):
        return [self.cloud.add({'name': f'S01E0{i}.mkv', 'is_dir': False, 'size': i, 'sha1': f'{i:040X}'}, parent)
                for i in range(1, count + 1)]

    def test_lists_files_and_folders_with_int_ids(self):
        folder = self.cloud.add(Cloud.directory(0, 1, 'Season 1'), 1)
        [video] = self.files(1)
        self.assertEqual(list_dir(self.cloud, 1), [
            {'id': folder['id'], 'parent_id': 1, 'name': 'Season 1', 'is_dir': True, 'size': None, 'sha1': None},
            {'id': video['id'], 'parent_id': 1, 'name': 'S01E01.mkv', 'is_dir': False, 'size': 1,
             'sha1': f'{1:040X}'}])

    def test_missing_directory_raises_at_once_instead_of_listing_the_root(self):
        self.cloud.items.pop(2)  # 115 对不存在的目录返回根目录的列表
        with self.assertRaises(DirectoryMissing):
            list_dir(self.cloud, 2)
        [video] = self.files(1)
        with self.assertRaises(DirectoryMissing):  # 文件 ID 不是目录，115 同样返回根目录
            list_dir(self.cloud, video['id'])
        self.assertEqual(len(self.listings), 2)

    def test_pages_are_read_in_order_without_counting_a_file_twice(self):
        made = self.files(5)
        with patch.object(drive, 'DIR_PAGE_SIZE', 2):
            self.assertEqual([x['id'] for x in list_dir(self.cloud, 1)], [x['id'] for x in made])
            self.assertEqual(self.listings, [(1, 0), (1, 2), (1, 4)])
            self.listings.clear()
            made.extend(self.files(1))  # 正好整页：读完就停，不请求超过末尾的页
            self.assertEqual(len(list_dir(self.cloud, 1)), 6)
            self.assertEqual(self.listings, [(1, 0), (1, 2), (1, 4)])

    def test_directory_changing_while_paging_raises_instead_of_returning_part_of_it(self):
        """列表期间文件变少，下一页超过末尾时 115 退回第一页：不把第一页再算一遍，也不悄悄返回半份列表
        （放弃转存据列表判断暂存目录还在不在，半份列表会让它以为已经删掉了）。"""
        _, second = self.files(2)

        def file_moved_away(cid, offset):
            if offset == 1:
                self.cloud.items.pop(second['id'])

        self.cloud.before_listing = file_moved_away
        with patch.object(drive, 'DIR_PAGE_SIZE', 1), self.assertRaises(ListingIncomplete):
            list_dir(self.cloud, 1)

    def test_timeouts_are_retried_a_few_times_and_other_errors_not_at_all(self):
        client = Mock()
        client.fs_files.side_effect = TimeoutError('read timed out')
        with self.assertRaises(TimeoutError):
            list_dir(client, 1)
        self.assertEqual(client.fs_files.call_count, 3)
        client.fs_files.reset_mock()
        client.fs_files.side_effect = [TimeoutError('read timed out'),
                                       {'state': True, 'cid': '1', 'count': 0, 'offset': 0, 'data': []}]
        self.assertEqual(list_dir(client, 1), [])
        # urllib3 把读超时包在 MaxRetryError 里：同样按超时重试
        client.fs_files.reset_mock()
        client.fs_files.side_effect = [MaxRetryError(None, '/files', ReadTimeoutError(None, '/files', 'read timed out')),
                                       {'state': True, 'cid': '1', 'count': 0, 'offset': 0, 'data': []}]
        self.assertEqual(list_dir(client, 1), [])
        self.assertEqual(client.fs_files.call_count, 2)
        for error in (StorageBusy('115 触发风控，冷却中', time.time() + 60),
                      OSError(5, {'state': False, 'error': '请重新登录'})):
            client.fs_files.reset_mock()
            client.fs_files.side_effect = error
            with self.assertRaises(type(error)):
                list_dir(client, 1)
            self.assertEqual(client.fs_files.call_count, 1)

    def test_listing_that_cannot_be_confirmed_complete_raises(self):
        client = Mock()
        pages = {
            '没有回报总数': [{'state': True, 'cid': '1', 'offset': 0, 'data': [{'fid': '5', 'cid': '1', 'n': 'a.mkv'}]}],
            '没到总数就给了空页': [{'state': True, 'cid': '1', 'offset': 0, 'count': 3,
                             'data': [{'fid': '5', 'cid': '1', 'n': 'a.mkv'}]},
                            {'state': True, 'cid': '1', 'offset': 1, 'count': 3, 'data': []}],
            # 翻页期间一删一增，总数不变：第一页的文件挪到了第二页（被列两次），另一个文件一次也没列到
            '翻页期间一删一增': [{'state': True, 'cid': '1', 'offset': 0, 'count': 2,
                          'data': [{'fid': '5', 'cid': '1', 'n': 'a.mkv'}]},
                         {'state': True, 'cid': '1', 'offset': 1, 'count': 2,
                          'data': [{'fid': '5', 'cid': '1', 'n': 'a.mkv'}]}],
        }
        for label, answers in pages.items():
            with self.subTest(label):
                client.fs_files.side_effect = answers
                with self.assertRaises(ListingIncomplete):
                    list_dir(client, 1)

    def test_making_a_directory_under_a_missing_parent_is_file_not_found(self):
        """整理在目录被移走时靠 FileNotFoundError 重新找或建目录（library() 的契约），建目录也要遵守。"""
        storage = P115Storage(auth=CloudCredentials(self.cloud, None))
        with self.assertRaises(FileNotFoundError):
            storage.library().mkdir(424242, 'Season 01')
        self.assertEqual(storage.library().mkdir(1, 'Season 01'), max(self.cloud.items))

    def test_discarding_a_staging_folder_that_is_already_gone_is_a_no_op(self):
        storage = P115Storage(auth=CloudCredentials(self.cloud, None))
        self.cloud.items.pop(2)
        storage._discard_sync(2)
        self.assertEqual(self.cloud.calls, [])


class TestDirectoryReads(unittest.TestCase):
    def test_long_id_preserved_and_pagination(self):
        client=Mock()
        client.fs_files.return_value={'state':True,'count':3,'path':[{'cid':'0','name':'根目录'}],'data':[
            {'cid':'9876543210987654301','n':'影视','pid':'0'},
            {'fid':'999','cid':'0','n':'file.txt'}]}
        result=browse_dirs(SimpleNamespace(has_oauth=False,cookie_client=lambda:client),'0',0,2)
        self.assertEqual(result['items'][0]['id'],'9876543210987654301')
        self.assertEqual(result['path'][-1], {'id': '0', 'name': '根目录'})
        self.assertEqual(result['next_offset'],2)
        self.assertEqual(len(result['items']),1)

    def test_open_list_response(self):
        client=Mock()
        client.fs_files_open.return_value={'state':True,'count':1,'path':[{'file_id':'9876543210987654301','file_name':'电影'}],'data':[{'file_id':'9876543210987654301','file_name':'电影','file_category':'0','parent_id':'0'}]}
        result=browse_dirs(SimpleNamespace(has_oauth=True,open_client=lambda:client,cookie_client=lambda:None),'9876543210987654301')
        self.assertEqual(result['items'][0]['id'],'9876543210987654301')
        self.assertEqual(result['path'][-1]['name'],'电影')
        self.assertEqual(result['via'],'oauth')

    def test_open_list_uses_short_field_names(self):
        # 开放接口实际返回的字段：fid / fn / fc（0 目录、1 文件）/ pid；path 是 cid / name
        client=Mock()
        client.fs_files_open.return_value={'state':True,'count':3,'path':[{'cid':'0','name':'根目录'},{'cid':'42','name':'电影'}],'data':[
            {'fid':'101','fn':'国产电影','fc':'0','pid':'42'},{'fid':'102','fn':'欧美电影','fc':'0','pid':'42'},
            {'fid':'103','fn':'a.mkv','fc':'1','pid':'42'}]}
        result=browse_dirs(SimpleNamespace(has_oauth=True,open_client=lambda:client,cookie_client=lambda:None),'42')
        self.assertEqual([(i['id'],i['name'],i['pid']) for i in result['items']],[('101','国产电影','42'),('102','欧美电影','42')])
        self.assertEqual(result['path'],[{'id':'0','name':'根目录'},{'id':'42','name':'电影'}])

    def test_expired_credentials_and_missing_directory(self):
        client=Mock()
        credentials=SimpleNamespace(has_oauth=False,cookie_client=lambda:client)
        client.fs_files.return_value={'state':False,'errno':99,'error':'请重新登录'}
        with self.assertRaises(StorageBrowseError) as caught:
            browse_dirs(credentials,'0')
        self.assertEqual(caught.exception.code,'credentials_expired')
        client.fs_files.return_value={'state':True,'data':[],'path':[{'cid':'0'}]}
        with self.assertRaises(StorageBrowseError) as caught:
            browse_dirs(credentials,'12')
        self.assertEqual(caught.exception.code,'directory_missing')

    WEB_LISTING = {'state': True, 'cid': '42', 'count': 1, 'path': [{'cid': '0', 'name': '根目录'}, {'cid': '42', 'name': '电影'}],
                   'data': [{'cid': '101', 'pid': '42', 'n': '国产电影'}]}

    def test_oauth_that_cannot_be_used_falls_back_to_a_working_cookie(self):
        failures = {
            'access_token 失效（state 0）': lambda: Mock(fs_files_open=Mock(return_value={
                'state': 0, 'code': 40140125, 'message': 'access_token 无效（已过期或者已解除授权）'})),
            'HTTP 401': lambda: Mock(fs_files_open=Mock(side_effect=HTTPError(
                'https://proapi.115.com/open/ufile/files', 401, 'Unauthorized', {}, None))),
            '刷新令牌失败': Mock(side_effect=sdk_error({'state': 0, 'code': 40140119, 'message': 'refresh_token 已过期'})),
        }
        for label, open_client in failures.items():
            with self.subTest(label):
                cookie = Mock(fs_files=Mock(return_value=dict(self.WEB_LISTING)))
                result = browse_dirs(SimpleNamespace(has_oauth=True, open_client=open_client,
                                                     cookie_client=lambda cookie=cookie: cookie), '42')
                self.assertEqual((result['via'], [i['id'] for i in result['items']]), ('cookie', ['101']))
        expired = Mock(fs_files=Mock(return_value={'state': False, 'errno': 99, 'error': '请重新登录'}))
        with self.assertRaises(StorageBrowseError) as caught:
            browse_dirs(SimpleNamespace(has_oauth=True, open_client=failures['HTTP 401'],
                                        cookie_client=lambda: expired), '42')
        self.assertEqual(caught.exception.code, 'credentials_expired')

    def test_missing_directory_is_detected_without_a_path_and_count_may_be_absent(self):
        def credentials(client):
            return SimpleNamespace(has_oauth=True, open_client=lambda: client, cookie_client=lambda: None)

        client = Mock(fs_files_open=Mock(return_value={'state': 1, 'data': [], 'path': []}))
        with self.assertRaises(StorageBrowseError) as caught:
            browse_dirs(credentials(client), '12')
        self.assertEqual(caught.exception.code, 'directory_missing')
        client.fs_files_open.return_value = {'state': 1, 'count': None, 'path': [{'cid': '12', 'name': '剧集'}],
                                             'data': [{'fid': '7', 'fn': 'S1', 'fc': '0', 'pid': '12'}]}
        result = browse_dirs(credentials(client), '12', 0, 1)
        self.assertEqual((result['next_offset'], result['total_entries']), (1, 1))  # 没回报总数：这一页满了就再翻


class TestFetchRetryBackoff(unittest.TestCase):
    def _method(self, attempts):
        calls = []

        def method(payload, timeout=None):
            calls.append(timeout)
            n = len(calls)
            if n <= attempts:
                raise TimeoutError("read timed out")
            return {"state": 1, "data": {}}

        return method, calls

    def test_timeout_retries_with_increasing_cancellable_backoff(self):
        method, calls = self._method(drive.DIR_ATTEMPTS - 1)  # 前两次超时，第三次成功
        delays = []
        with patch.object(drive, "wait_cancel", side_effect=lambda d: delays.append(d) or False):
            result = drive._fetch(method, {"cid": 0})
        self.assertEqual(result["data"], {})
        self.assertEqual(len(calls), drive.DIR_ATTEMPTS)
        self.assertEqual(calls, [drive.DIR_TIMEOUT] * drive.DIR_ATTEMPTS)  # 显式 30s 超时不被默认值覆盖
        self.assertEqual(delays, [1.0, 2.0])  # 1s、2s 递增退避

    def test_cancel_during_backoff_aborts_without_more_attempts(self):
        method, calls = self._method(99)  # 一直超时
        with patch.object(drive, "wait_cancel", return_value=True):
            with self.assertRaises(TimeoutError):
                drive._fetch(method, {"cid": 0})
        self.assertEqual(len(calls), 1)  # 第一次退避即被取消，不再重试

    def test_non_timeout_error_raises_immediately_without_backoff(self):
        calls = []

        def method(payload, timeout=None):
            calls.append(1)
            raise RuntimeError("boom")

        with patch.object(drive, "wait_cancel") as wait:
            with self.assertRaises(RuntimeError):
                drive._fetch(method, {"cid": 0})
        self.assertEqual(len(calls), 1)
        wait.assert_not_called()


if __name__ == "__main__":
    unittest.main()
