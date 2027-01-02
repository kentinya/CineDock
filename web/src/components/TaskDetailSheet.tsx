import {
AlertTriangle,Check,CircleAlert,FolderTree,Loader2,RefreshCw,RotateCcw,ShieldCheck,Trash2,X
} from 'lucide-react';
import { useState } from 'react';
import { toast } from 'sonner';
import { configApi } from '@/api/config';
import { taskApi } from '@/api/tasks';
import { ErrorState } from '@/components/app/ErrorState';
import { Field } from '@/components/app/Field';
import { MediaCover } from '@/components/app/MediaCover';
import { Select } from '@/components/app/Select';
import { Sheet } from '@/components/app/Sheet';
import { StatusBadge, ToneBadge } from '@/components/app/StatusBadge';
import { TaskFileReview } from '@/components/TaskFileReview';
import { CopyLink, TaskLinks } from '@/components/TaskLinks';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Textarea } from '@/components/ui/textarea';
import { useAsync } from '@/hooks/useAsync';
import { refreshDashboard } from '@/hooks/useDashboard';
import { confirmDialog } from '@/lib/confirm';
import { confirmAbandon } from '@/lib/conflict';
import { episodeLabel, fullTime, mediaTypeLabel, relativeTime } from '@/lib/format';
import { CONFIDENCE_CAP_LABELS, MEDIA_TYPE_LABELS } from '@/lib/status';
import {
ACTION_DONE,ACTION_ENDPOINT,actionBody,allows,buildParsedPatch,isParsedDirty,type PostedAction,
} from '@/lib/taskActions';
import type { IParsedResource, ITaskDetail, ITransferPartial, TaskActionName } from '@/lib/types';
import { cn, errorMessage } from '@/lib/utils';

const MEDIA_TYPES = Object.entries(MEDIA_TYPE_LABELS).map(([value, label]) => ({ value, label }));

function Section({ title, badge, icon: Icon, children }: {
  title: string; badge?: React.ReactNode; icon?: typeof FolderTree; children: React.ReactNode;
}) {
  return (
    <section className="space-y-3 border-t border-border/75 pt-4 first:border-t-0 first:pt-0">
      <div className="flex items-center justify-between gap-2">
        <h3 className="flex items-center gap-1.5 text-[13px] font-semibold tracking-[0.01em] text-foreground">
          {Icon ? <Icon className="size-3.5 text-primary-ink" /> : null}
          {title}
        </h3>
        {badge}
      </div>
      {children}
    </section>
  );
}

interface TaskDetailSheetProps {
  taskId: string | null;
  onClose: () => void;
  /** 任务状态被修改后回调，用于刷新列表。 */
  onChanged?: () => void;
}

interface TaskMeta {
  confidence?: { score?: number; caps?: string[] };
  storage?: { landed?: Array<{ id: string; name: string }>; partial?: ITransferPartial };
  task?: { approval_round?: number };
}

export function TaskDetailSheet({ taskId, onClose, onChanged }: TaskDetailSheetProps) {
  const loaded = useAsync(() => (taskId ? taskApi.get(taskId) : Promise.resolve(null)), [taskId], '读取任务详情失败');
  const detail = loaded.stale ? null : loaded.data ?? null;
  const [shown, setShown] = useState<ITaskDetail | null>(null);
  const [draft, setDraft] = useState<Partial<IParsedResource>>({});
  const [episodesText, setEpisodesText] = useState('');
  const [targetDir, setTargetDir] = useState('');
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState('');

  // 换了任务或保存了修改：表单回到这份详情（渲染时同步，而不是在 effect 里再设一次）
  if (detail !== shown) {
    const switchedTask = detail?.task_id !== shown?.task_id;
    setShown(detail);
    setDraft(detail?.context.parsed ?? {});
    setEpisodesText((detail?.context.parsed?.episodes ?? []).join(', '));
    if (switchedTask) {
      setTargetDir('');
      setActionError('');
    }
  }

  const can = (action: TaskActionName) => allows(detail?.actions, action);
  const needDirs = can('approve');
  const fetchedDirs = useAsync(async () => {
    if (!needDirs) return null;
    const data = await configApi.get();
    return { dirs: Object.keys(data.config.save_dirs ?? {}), paths: data.save_dir_paths ?? {} };
  }, [taskId, needDirs]);
  const dirs = fetchedDirs.data;

  const parsed = detail?.context.parsed;
  const isMovie = draft.media_type === 'movie';
  const patchPayload = () => buildParsedPatch(draft, episodesText);
  const dirty = can('correct') && isParsedDirty(draft, episodesText, parsed);

  const updateDraft = (patch: Partial<IParsedResource>) => {
    setActionError('');
    setDraft((prev) => ({ ...prev, ...patch }));
  };

  const finish = (message: string) => {
    toast.success(message);
    void refreshDashboard();
    onChanged?.();
    onClose();
  };

  const requestClose = () => {
    if (busy) return;
    if (!dirty) { onClose(); return; }
    void confirmDialog({
      title: '放弃未保存的识别修改？',
      description: '你修改了识别结果但尚未保存，关闭后这些更改将丢失。',
      confirmText: '放弃并关闭',
      cancelText: '继续编辑',
      destructive: true,
    }).then((ok) => { if (ok) onClose(); });
  };

  const run = async (action: PostedAction) => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    let savedFirst = false;
    try {
      let current = detail;
      if (dirty && can('correct') && action === 'approve') {
        const next = await taskApi.correct(detail.task_id, patchPayload());
        current = next;
        loaded.mutate(() => next);
        savedFirst = true;
        void refreshDashboard();
        onChanged?.();
      }
      const taskMeta = (current.context.meta?.task ?? {}) as NonNullable<TaskMeta['task']>;
      await taskApi.act(
        detail.task_id,
        ACTION_ENDPOINT[action],
        actionBody(action, {
          dir: targetDir,
          approvalRound: taskMeta.approval_round,
        }),
      );
      finish(ACTION_DONE[action]);
    } catch (err) {
      const base = errorMessage(err, '操作失败');
      const msg = savedFirst ? `识别修改已保存，但操作失败：${base}` : base;
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const saveParsed = async () => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    try {
      const next = await taskApi.correct(detail.task_id, patchPayload());
      loaded.mutate(() => next);
      toast.success('识别信息已保存');
      void refreshDashboard();
      onChanged?.();
    } catch (err) {
      const msg = errorMessage(err, '保存失败');
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const confirmRetention = async () => {
    if (!detail) return;
    setBusy(true);
    setActionError('');
    try {
      const { version, revision, files, missing } = await taskApi.reviewRetention(detail.task_id);
      if (!(await confirmDialog({
        title: '人工确认并保留？',
        description: '请先确认下列文件就是你要的。确认后，按实际已到的文件登记，不要求大小或 SHA-1 与原清单一致。不重新转存、改名或删除。',
        details: [
          ...files.map((file) => ({
            label: file.name,
            value: `实际 ${file.size.toLocaleString()} 字节；清单 ${file.expected_size?.toLocaleString() ?? '未知'}${file.expected_size == null ? '' : ' 字节'}${file.sha1_mismatch ? '；SHA-1 不一致或不可核对' : ''}`,
          })),
          ...(missing.length ? [{ label: '未落盘，不登记', value: missing.join('\n') }] : []),
        ],
        confirmText: '人工确认并保留',
      }))) return;
      await taskApi.confirmRetention(detail.task_id, { version, revision });
      finish('已排队：人工确认并保留');
    } catch (err) {
      const msg = errorMessage(err, '人工确认失败');
      setActionError(msg);
      toast.error(msg);
    } finally {
      setBusy(false);
    }
  };

  const backdrop = parsed?.raw_fields?.backdrop_path as string | undefined;
  const tmdbid = parsed?.raw_fields?.tmdbid as number | undefined;
  const meta = (detail?.context.meta ?? {}) as TaskMeta;
  const partial = meta.storage?.partial;

  // 底部按钮明确主次：每个状态只突出一个主推荐操作
  const primaryAction = can('approve') ? 'approve'
      : can('accept_partial') ? 'accept_partial'
        : can('reconcile') ? 'reconcile'
          : can('retry') ? 'retry'
            : dirty && can('correct') ? 'correct' : null;
  const dangerBtn = 'border-destructive/35 text-destructive-ink not-disabled:hover:bg-destructive/12 not-disabled:hover:text-destructive-ink';

  const epText = episodeLabel(parsed?.season, parsed?.episodes);
  const confScore = meta.confidence?.score;
  const confPct = confScore !== undefined ? Math.round(confScore * 100) : null;

  const footer = detail && detail.actions.length ? (
    <div className="space-y-2.5">
      {actionError ? (
        <div role="alert" className="flex items-start gap-2 rounded-md border-l-[3px] border-destructive bg-destructive/12 px-3 py-2 text-xs leading-5 text-destructive-ink">
          <CircleAlert className="mt-0.5 size-3.5 shrink-0" />
          <span className="min-w-0 break-words">{actionError}</span>
        </div>
      ) : null}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-2">
          {can('correct') ? (
            <Button variant={primaryAction === 'correct' ? 'default' : 'outline'} size="sm" disabled={busy || !dirty} onClick={() => void saveParsed()}>
              {busy && primaryAction === 'correct' ? <Loader2 className="animate-spin" /> : null}
              保存修改{dirty ? ' *' : ''}
            </Button>
          ) : null}
          {can('reparse') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reparse')} title="清空识别结果并重新解析原始消息">
              <RotateCcw />重新识别
            </Button>
          ) : null}
          {can('retry') ? (
            <Button variant={primaryAction === 'retry' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('retry')} title="从上次失败的步骤继续执行">
              <RefreshCw />重试
            </Button>
          ) : null}
          {can('reconcile') ? (
            <Button variant={primaryAction === 'reconcile' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('reconcile')}>
              <ShieldCheck />核验转存
            </Button>
          ) : null}
          {can('accept_partial') ? (
            <Button variant={primaryAction === 'accept_partial' ? 'default' : 'outline'} size="sm" disabled={busy} onClick={() => void run('accept_partial')}>
              <Check />按已到的{partial ? ` ${partial.landed} 个` : '文件'}继续
            </Button>
          ) : null}
          {can('confirm_retain') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void confirmRetention()}>
              <Check />人工确认并保留
            </Button>
          ) : null}
          {can('abandon') ? (
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              className={dangerBtn}
              onClick={() => void confirmAbandon(parsed?.title, partial).then((ok) => { if (ok) void run('abandon'); })}
            >
              <Trash2 />放弃并删除
            </Button>
          ) : null}
        </div>
        <div className="flex gap-2">
          {can('dismiss') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('dismiss')} className={dangerBtn}>
              <X />忽略
            </Button>
          ) : null}
          {can('reject') ? (
            <Button variant="outline" size="sm" disabled={busy} onClick={() => void run('reject')} className={dangerBtn}>
              <X />忽略
            </Button>
          ) : null}
          {can('approve') ? (
            <Button size="sm" disabled={busy} onClick={() => void run('approve')}>
              {busy ? <Loader2 className="animate-spin" /> : <Check />}
              {dirty
                ? '保存并转存'
                : '确认转存'}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  ) : null;

  const autoAlias = detail?.state === 'pending_approval' ? detail.auto_dir?.split('/')[0] : detail?.context.save_dir_alias;

  return (
    <Sheet
      open={taskId !== null}
      onOpenChange={(open) => { if (!open) requestClose(); }}
      title={detail ? (parsed?.title || '尚未识别片名') : '任务详情'}
      description={detail ? `${detail.context.raw.source || '未知来源'} · ${relativeTime(detail.created_at)}` : undefined}
      footer={footer}
      backdrop={detail ? backdrop : null}
    >
      {!detail ? (
        loaded.error ? (
          <ErrorState title="读取任务详情失败" error={loaded.error} onRetry={loaded.reload} retrying={loaded.loading} className="border-none" />
        ) : (
          <div className="space-y-3"><Skeleton className="h-32 w-full rounded-md" /><Skeleton className="h-48 w-full rounded-md" /></div>
        )
      ) : (
        <div className="space-y-5">
          {/* 顶部 35mm 影片档案摘要 */}
          <div className={cn('flex gap-4', backdrop ? 'items-end pt-24' : 'items-start')}>
            <MediaCover
              title={parsed?.title}
              posterPath={parsed?.raw_fields?.poster_path as string | undefined}
              mediaType={parsed?.media_type}
              className="relative w-16 shrink-0 rounded-md shadow-xl ring-1 ring-border sm:w-[76px]"
              quality="w185"
            />
            <div className="relative min-w-0 flex-1 space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <StatusBadge state={detail.state} />
                {detail.context.result?.manual_retained === true ? <ToneBadge tone="info">人工确认</ToneBadge> : null}
                {parsed?.year ? <span className="font-mono text-xs text-muted-foreground">{parsed.year}</span> : null}
                {tmdbid ? <span className="font-mono text-xs text-success-ink">TMDB #{tmdbid}</span> : null}
              </div>

              {/* 35mm 规格栏 */}
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 font-mono text-xs text-muted-foreground">
                <span className="font-semibold text-foreground">{mediaTypeLabel(parsed?.media_type)}</span>
                {epText ? <><span className="text-faint">/</span><span className="font-semibold text-primary-ink">{epText}</span></> : null}
                {parsed?.resolution ? <><span className="text-faint">/</span><span>{parsed.resolution}</span></> : null}
                {parsed?.size ? <><span className="text-faint">/</span><span className="tabular-nums">{parsed.size}</span></> : null}
              </div>

              {confPct !== null ? (
                <div className="flex flex-wrap items-center gap-2 font-mono text-xs text-muted-foreground">
                  <span className="inline-flex items-center gap-1.5">
                    <span>信度</span>
                    <span className="h-[3px] w-10 overflow-hidden rounded-full bg-muted">
                      <span
                        className={cn('block h-full', (confScore ?? 0) >= 0.8 ? 'bg-success' : (confScore ?? 0) >= 0.5 ? 'bg-primary' : 'bg-destructive')}
                        style={{ width: `${Math.max(confPct, 6)}%` }}
                      />
                    </span>
                    <span className="font-semibold tabular-nums text-foreground">{confPct}%</span>
                  </span>
                  {(meta.confidence?.caps ?? []).map((cap) => (
                    <ToneBadge key={cap} tone="warning">{CONFIDENCE_CAP_LABELS[cap] ?? cap}</ToneBadge>
                  ))}
                </div>
              ) : null}

              <div className="truncate font-mono text-[11.5px] text-faint">
                {detail.context.save_dir_alias ? <>目录「{detail.context.save_dir_alias}」 · </>
                  : detail.auto_dir ? <>自动落盘「{detail.auto_path ?? detail.auto_dir}」 · </> : null}
                <span title={fullTime(detail.updated_at)}>更新于 {relativeTime(detail.updated_at)}</span>
              </div>
            </div>
          </div>

          <TaskLinks parsed={detail.context.parsed} cid={detail.task_dir_cid} />

          {/* 异常与待人工诊断块（统一安全灯红） */}
          {detail.error ? (
            <div className="flex gap-2.5 rounded-md border-l-[3px] border-destructive bg-destructive/10 px-3.5 py-3 text-sm">
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-destructive-ink" />
              <div className="min-w-0 space-y-1">
                <p className="break-words">{detail.error}</p>
              </div>
            </div>
          ) : null}

          {can('select_files') ? (
            <TaskFileReview key={`${detail.task_id}/${detail.updated_at}`} taskId={detail.task_id}
              title={parsed?.title ?? detail.title ?? ''} disabled={busy || dirty}
              onBusy={setBusy} onQueued={() => finish('已确认文件并排队')} />
          ) : null}

          {needDirs && dirs?.dirs.length ? (
            <Section title="115 保存目录">
              <Select
                value={targetDir}
                onValueChange={setTargetDir}
                className="font-mono text-xs"
                options={dirs.dirs.map((d) => ({ value: d, label: dirs.paths[d] ? `${d}（${dirs.paths[d]}）` : d }))}
                placeholder={detail.state === 'pending_approval' ? `自动 · ${detail.auto_path ?? detail.auto_dir ?? '来源默认目录'}`
                  : `保持当前目录「${detail.context.save_dir_alias ?? '默认'}」`}
                fallback={detail.state === 'pending_approval'
                  ? { value: autoAlias ?? '', label: `${detail.auto_path ?? detail.auto_dir} · 自动` }
                  : { value: autoAlias ?? '', note: '当前' }}
              />
              {targetDir && targetDir !== autoAlias ? (
                <p className="mt-1.5 text-xs text-muted-foreground">存入任务目录，父目录为「{dirs.paths[targetDir] ?? targetDir}」。</p>
              ) : null}
            </Section>
          ) : null}

          {can('correct') ? (
            <Section
              title="识别结果（可修改）"
              badge={dirty ? <ToneBadge tone="primary" dot={false}>有未保存修改</ToneBadge> : null}
            >
              <div className="grid grid-cols-2 gap-3">
                <Field label="片名" className="col-span-2">
                  <Input value={String(draft.title ?? '')} onChange={(e) => updateDraft({ title: e.target.value })} />
                </Field>
                <Field label="类型">
                  <Select
                    value={String(draft.media_type ?? '')}
                    onValueChange={(v) => updateDraft({ media_type: v || null })}
                    placeholder="未识别"
                    options={MEDIA_TYPES}
                  />
                </Field>
                <Field label="年份">
                  <Input
                    inputMode="numeric"
                    className="font-mono"
                    value={String(draft.year ?? '')}
                    onChange={(e) => updateDraft({ year: Number(e.target.value) || null })}
                  />
                </Field>
                {!isMovie ? (
                  <Field label="季">
                    <Input
                      inputMode="numeric"
                      className="font-mono"
                      value={String(draft.season ?? '')}
                      onChange={(e) => {
                        const value = e.target.value.trim();
                        if (value === '' || /^\d+$/.test(value)) updateDraft({ season: value === '' ? null : Number(value) });
                      }}
                    />
                  </Field>
                ) : null}
                <Field label="清晰度" className={isMovie ? 'col-span-2' : undefined}>
                  <Input className="font-mono" value={String(draft.resolution ?? '')} onChange={(e) => updateDraft({ resolution: e.target.value })} />
                </Field>
                {!isMovie ? (
                  <Field label="集号（逗号分隔）" className="col-span-2">
                    <Input className="font-mono" value={episodesText} onChange={(e) => { setActionError(''); setEpisodesText(e.target.value); }} />
                  </Field>
                ) : null}
                <Field label="判断理由" className="col-span-2">
                  <Textarea
                    value={String(draft.reason ?? '')}
                    onChange={(e) => updateDraft({ reason: e.target.value })}
                    placeholder="可选：补充说明或判断依据"
                    className="min-h-10 resize-y"
                  />
                </Field>
              </div>
            </Section>
          ) : parsed?.reason ? (
            <Section title="判断理由">
              <p className="text-sm leading-6 text-muted-foreground">{parsed.reason}</p>
            </Section>
          ) : null}

          {meta.storage?.landed?.length ? (
            <Section title="已转存文件">
              {meta.storage.landed.map(file => <p key={file.id} className="break-all">{file.name}</p>)}
            </Section>
          ) : null}

          {parsed?.ed2k?.length ? (
            <Section title="115 离线下载 · ed2k">
              {parsed.ed2k.map(item => (
                <div key={item.hash} className="flex items-center justify-between gap-2">
                  <span className="min-w-0 break-all">{item.name}</span>
                  {item.url && <CopyLink url={item.url} label="复制 ed2k 链接" />}
                </div>
              ))}
            </Section>
          ) : null}

          <Section title="来源消息">
            <div className="max-h-56 overflow-y-auto whitespace-pre-wrap break-words rounded-md bg-muted/75 p-3 font-mono text-xs leading-6 text-muted-foreground">
              {detail.context.raw.text || '（空消息）'}
            </div>
          </Section>

          <Section title="处理过程">
            <ol className="relative ml-1.5 border-l border-border pl-4">
              {detail.context.trail.length ? detail.context.trail.map((line, index) => (
                <li key={`${index}-${line}`} className="relative pb-2.5 font-mono text-xs leading-5 text-muted-foreground last:pb-0">
                  <span className={cn(
                    'absolute -left-[21px] top-1.5 size-2 rounded-full ring-2 ring-popover',
                    index === detail.context.trail.length - 1 ? 'bg-primary' : 'bg-success/75',
                  )} />
                  {line}
                </li>
              )) : <li className="text-xs text-muted-foreground">暂无处理记录</li>}
            </ol>
          </Section>
        </div>
      )}
    </Sheet>
  );
}
