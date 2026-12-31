import { useState } from 'react';
import { taskApi } from '@/api/tasks';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { formatFileCoverage, initialFileCoverage, parseFileCoverage } from '@/lib/fileSelection';
import type { IFileReview, IFileReviewItem } from '@/lib/types';
import { errorMessage } from '@/lib/utils';

export function TaskFileReview({ taskId, disabled, onQueued, onBusy }: {
  taskId: string;
  disabled: boolean;
  onQueued: () => void;
  onBusy: (busy: boolean) => void;
}) {
  const [catalog, setCatalog] = useState<IFileReview>();
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [query, setQuery] = useState('');
  const [error, setError] = useState('');

  const load = async () => {
    setError('');
    onBusy(true);
    try {
      setCatalog(await taskApi.reviewFiles(taskId));
      setSelected({});
    } catch (err) {
      setError(errorMessage(err, '无法读取文件清单'));
    } finally {
      onBusy(false);
    }
  };

  const toggle = (file: IFileReviewItem, checked: boolean) => {
    setError('');
    setSelected((current) => {
      if (checked && !catalog?.episodes) return { [file.id]: '' };
      const next = { ...current };
      if (checked) next[file.id] = initialFileCoverage(file);
      else delete next[file.id];
      return next;
    });
  };

  const selectSingles = (usePrimary = false) => {
    if (!catalog) return;
    const used = new Map<string, number>();
    for (const file of catalog.files) {
      for (const pair of file.pairs) {
        const key = pair.join('/');
        used.set(key, (used.get(key) ?? 0) + 1);
      }
    }
    setSelected((current) => {
      const next = { ...current };
      const covered = new Set<string>();
      for (const text of Object.values(current)) {
        if (!text) continue;
        try {
          for (const pair of parseFileCoverage(text)) covered.add(pair.join('/'));
        } catch {
          // Keep the user's incomplete edits for them to finish.
        }
      }
      for (const file of catalog.files) {
        if (Object.hasOwn(next, file.id) || file.pairs.length !== 1) continue;
        if (usePrimary ? !file.primary_numbering : file.review) continue;
        const key = file.pairs[0].join('/');
        if (used.get(key) !== 1 || covered.has(key)) continue;
        // 旧服务的双编号仍保留原来的显式批量操作。
        const initial = usePrimary && file.prefill === undefined ? formatFileCoverage(file.pairs) : initialFileCoverage(file);
        if (initial) next[file.id] = initial;
      }
      return next;
    });
    setError('');
  };

  const submit = async () => {
    if (!catalog) return;
    setError('');
    onBusy(true);
    try {
      const files = catalog.files.filter((file) => Object.hasOwn(selected, file.id)).map((file) => {
        try {
          return { id: file.id, pairs: catalog.episodes ? parseFileCoverage(selected[file.id]) : [] };
        } catch (err) {
          throw new Error(`${file.name}：${errorMessage(err, '季集填写有误')}`);
        }
      });
      await taskApi.queueFiles(taskId, { version: catalog.version, revision: catalog.revision, files });
      onQueued();
    } catch (err) {
      setError(errorMessage(err, '提交文件选择失败'));
    } finally {
      onBusy(false);
    }
  };

  const visible = catalog?.files.filter((file) =>
    [...file.folder, file.name].join('/').toLowerCase().includes(query.trim().toLowerCase()));
  const count = Object.keys(selected).length;

  return (
    <section className="space-y-3 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">人工选文件</h3>
        <Button size="sm" variant="outline" disabled={disabled} onClick={() => void load()}>
          {catalog ? '重新读取清单' : '读取分享文件'}
        </Button>
      </div>
      {error ? <p role="alert" className="break-words text-sm text-destructive-ink">{error}</p> : null}
      {catalog ? (
        catalog.files.length === 0 ? <p className="text-xs text-muted-foreground">没有可选择的正片文件。</p> : (
          <>
            <p className="text-xs leading-5 text-muted-foreground">
              只会转存勾选的文件，发送前还会核对分享和库存。
              {catalog.episodes ? '勾选时会带入可用的候选季集，请核对或修改。没有候选时需手动填写；合并文件只能整段接收。' : '电影请选择一个正片。'}
            </p>
            <div className="flex flex-wrap gap-2">
              <Input className="min-w-32 flex-1" aria-label="搜索分享文件" placeholder="按文件名或目录筛选"
                value={query} onChange={(event) => setQuery(event.target.value)} />
              {catalog.episodes ? (
                <Button size="sm" variant="outline" disabled={disabled} onClick={() => selectSingles()}>勾选已识别的唯一单集</Button>
              ) : null}
              {catalog.files.some((file) => file.primary_numbering) ? (
                <Button size="sm" variant="outline" disabled={disabled} onClick={() => selectSingles(true)}
                  title="仅勾选主编号唯一的双编号单集，忽略括号内的另一套编号；仍需提交确认">双编号：采用 SxxExx</Button>
              ) : null}
            </div>
            <ul className="max-h-80 space-y-2 overflow-auto">
              {visible?.map((file) => {
                const checked = Object.hasOwn(selected, file.id);
                const suggested = formatFileCoverage(file.pairs);
                const canPrefill = file.prefill ?? !file.review;
                const label = !suggested ? '未识别'
                  : !canPrefill ? '仅供参考，需手动填写'
                  : file.primary_numbering ? '主编号 · 请确认'
                  : file.review ? '候选 · 请确认' : '已识别';
                return (
                  <li key={file.id} className="space-y-1 rounded border border-border p-2 text-xs">
                    <label className="flex items-start gap-2 break-all">
                      <input className="mt-0.5" type="checkbox" checked={checked} disabled={disabled}
                        onChange={(event) => toggle(file, event.target.checked)} />
                      <span>
                        {file.folder.length ? <span className="block text-muted-foreground">{file.folder.join('/')}/</span> : null}
                        {file.name}
                        {typeof file.size === 'number' ? <span className="block text-muted-foreground">{(file.size / 2 ** 20).toFixed(1)} MiB</span> : null}
                      </span>
                    </label>
                    {catalog.episodes ? (
                      <>
                        <p className="pl-5 text-muted-foreground">{label}
                          {suggested ? `：${suggested}` : ''}</p>
                        {checked ? (
                          <Input aria-label={`${file.name} 覆盖的季集`} placeholder="S01:1-3,5"
                            value={selected[file.id]} disabled={disabled}
                            onChange={(event) => setSelected((current) => ({ ...current, [file.id]: event.target.value }))} />
                        ) : null}
                      </>
                    ) : null}
                  </li>
                );
              })}
              {!visible?.length ? <li className="text-xs text-muted-foreground">没有匹配的文件。</li> : null}
            </ul>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-muted-foreground">已选 {count} / {catalog.files.length} 个文件</span>
              <Button size="sm" disabled={disabled || !count} onClick={() => void submit()}>确认选择并排队</Button>
            </div>
          </>
        )
      ) : null}
    </section>
  );
}
