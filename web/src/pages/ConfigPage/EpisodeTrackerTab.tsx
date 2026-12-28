import { useEffect, useState } from 'react';
import { Download, ListChecks, Tv } from 'lucide-react';
import { toast } from 'sonner';
import { episodeTrackerApi, type EpisodeExport, type EpisodePreview, type EpisodeReport } from '@/api/episodeTracker';
import { Field } from '@/components/app/Field';
import { Panel } from '@/components/app/Panel';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { errorMessage } from '@/lib/utils';
import { numberOrBlank, obj, text, type Obj } from '@/lib/values';
import { SwitchRow } from './fields';

export function EpisodeTrackerTab({ config, update, busy }: {
  config: Obj;
  update: (key: string, value: unknown) => void;
  busy: boolean;
}) {
  const plugins = obj(config.plugins);
  const settings = obj(plugins.episode_tracker);
  const enabled = settings.enabled === true;
  const set = (key: string, value: unknown) => update('plugins', {
    ...plugins, episode_tracker: { ...settings, [key]: value },
  });
  const [status, setStatus] = useState('');
  const [last, setLast] = useState<EpisodeReport | null>(null);
  const [preview, setPreview] = useState<EpisodePreview | null>(null);
  const [roundExport, setRoundExport] = useState<EpisodeExport | null>(null);
  const [checking, setChecking] = useState(false);
  const running = status === '检查中' || status === '等待后台接收';
  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const data = await episodeTrackerApi.status();
        if (active) {
          setStatus(data.status);
          setLast(data.result);
          setRoundExport(data.preview_export);
        }
      } catch (e) {
        if (active) setStatus(errorMessage(e, '读取追剧状态失败'));
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), running ? 2000 : 15000);
    return () => { active = false; window.clearInterval(timer); };
  }, [running]);
  const run = async (action: 'preview' | 'restart' | 'scan') => {
    setChecking(true);
    try {
      if (action !== 'scan') {
        const result = await episodeTrackerApi.preview(action === 'restart');
        setPreview(result);
        setRoundExport(result.export);
      } else {
        await episodeTrackerApi.scan();
        setPreview(null);
        setStatus('等待后台接收');
      }
    } catch (e) {
      toast.error(errorMessage(e, '检查失败'));
    } finally {
      setChecking(false);
    }
  };
  const report = preview ?? last;
  return (
    <div className="space-y-5">
      <Panel icon={Tv} title="追剧补全" description="按 TMDB 已播日期核对 Jellyfin 和转存记录，跳过特别篇、未播集和播出日期未知的集数。" bodyClassName="space-y-5">
        <SwitchRow title="每天自动补集" checked={enabled} onCheckedChange={value => set('enabled', value)}
          description="按剧名搜索已配置的 Telegram 来源。命中缺集后按来源设置自动转存到 115 或等待人工确认。超过计划时间开启会在保存后执行当天的检查。" />
        <Field label="指定 TMDB 剧集 ID（可选）" hint="多个 ID 用逗号分隔。填写后只追这些剧，可添加尚未入库的新剧。留空则轮流检查库中有 TMDB ID 的剧集，包括已完结的剧。">
          <Input placeholder="例如 1396,94605" value={text(settings.tmdb_ids)}
            onChange={event => set('tmdb_ids', event.target.value)} />
        </Field>
        <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
          {([
            ['hour', '每日检查时间（整点）', 0, 23, '使用服务器本地时间'],
            ['max_series', '每次检查剧目数', 1, 100, '超过上限会分批轮流检查'],
            ['search_limit', '每个来源的搜索条数', 1, 100, '每部剧按最新消息优先'],
            ['max_messages', '每次最多入队消息数', 1, 50, '一条消息可能包含多集'],
          ] as const).map(([key, label, min, max, hint]) => (
            <Field key={key} label={label} hint={hint}>
              <Input type="number" min={min} max={max} step="1" value={text(settings[key])}
                onChange={event => set(key, numberOrBlank(event.target.value))} />
            </Field>
          ))}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button variant="outline" disabled={busy || checking || running} onClick={() => void run('preview')}>只查缺集</Button>
          <Button variant="ghost" disabled={busy || checking || running} onClick={() => void run('restart')}>从头查缺集</Button>
          <Button disabled={!enabled || busy || checking || running} onClick={() => void run('scan')}>立即搜索并补集</Button>
          <span className="text-xs text-muted-foreground" role="status">
            {busy ? '请先保存修改' : checking ? '正在请求…' : running ? status : '每次只查下一批，查完一轮可导出整轮缺集。预览不会转存，进度与自动补集独立。'}
          </span>
        </div>
        {roundExport && !checking && (
          <div className="flex flex-wrap items-center gap-3">
            <Button asChild size="sm" variant="outline">
              <a href={episodeTrackerApi.exportUrl}><Download />导出整轮缺集</a>
            </Button>
            <span className="text-xs text-muted-foreground">
              {roundExport.date} · 已检查 {roundExport.checked} / {roundExport.total} 部 · 缺 {roundExport.missing} 集
              {roundExport.checked < roundExport.total && ' · 未查到结果的剧目会在清单中标注'}
            </span>
          </div>
        )}
      </Panel>
      <Panel icon={ListChecks} title={preview ? '缺集预览' : '最近一次补集检查'} description={status ? '后台状态 · ' + status : undefined}
        actions={preview && last ? <Button size="sm" variant="outline" onClick={() => setPreview(null)}>查看后台结果</Button> : null}>
        {!report ? <p className="text-sm text-muted-foreground">暂无记录，可先点击「只查缺集」。</p> : (
          <div className="space-y-3 text-sm">
            {preview && preview.total > 0 && (
              <p role="status" className="font-medium">
                本批第 {preview.start}–{preview.end} 部，共 {preview.total} 部 · {preview.shows.length === 0
                  ? '本批查询失败，进度未推进'
                  : preview.next ? `下次从第 ${preview.next + 1} 部开始` : '已到末尾，下次从头开始'}
              </p>
            )}
            <p>{report.date}{!preview && ` · 共 ${report.total} 部`} · 已检查 {report.shows.length} 部 · 缺 {report.missing} 集
              {!preview && ' · 新入队 ' + report.found + ' 条消息，转存结果请查看任务列表'}</p>
            {report.total === 0 && <p>未找到可追踪的剧集，可填写 TMDB 剧集 ID 后保存。</p>}
            {report.errors.map((error, i) => <p className="text-warning" key={i}>{error}</p>)}
            <div key={preview?.start ?? 'last'} className="max-h-96 divide-y overflow-auto">
              {report.shows.map(show => (
                <div key={show.id} className="grid gap-1 py-3 sm:grid-cols-2">
                  <p className="font-medium">{show.title} <span className="text-xs text-muted-foreground">TMDB {show.id}</span></p>
                  <div className="space-y-1 text-xs leading-5">
                    {!show.seasons.length && '暂无已确认播出的正片'}
                    {show.seasons.map(s => <p key={s.season}>第 {s.season} 季 · 已播至第 {s.latest} 集 · {s.missing ? '缺 ' + s.missing : '已齐'}</p>)}
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </Panel>
    </div>
  );
}
