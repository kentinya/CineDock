import { useState } from 'react';
import { CircleAlert, Folder, FolderPlus, FolderSearch, Plus, ShieldCheck, Trash2 } from 'lucide-react';
import { toast } from 'sonner';
import DirectoryPicker from '@/components/DirectoryPicker';
import { Field } from '@/components/app/Field';
import { Panel } from '@/components/app/Panel';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { approvalLabels } from '@/lib/status';
import { cn } from '@/lib/utils';
import { obj, rows, text, type Obj } from '@/lib/values';
import { RadioCards } from './fields';
import { APPROVAL_HINTS, APPROVAL_OPTIONS, } from './shared';

interface BasicTabProps {
  config: Obj;
  update: (key: string, value: unknown) => void;
  setField: (key: string, name: string, value: unknown) => void;
  /** 目录编号 → 网盘路径；没有的是后台还没记录过的目录。 */
  dirNames: Record<string, string>;
  rememberDir: (id: string, name: string) => void;
}

function Tag({ children, muted }: { children: React.ReactNode; muted?: boolean }) {
  return (
    <span className={cn(
      'rounded-full px-1.5 text-[11px] font-medium leading-[18px] ring-1 ring-inset',
      muted ? 'bg-muted text-muted-foreground ring-line-strong' : 'bg-primary/10 text-primary-ink ring-primary/20',
    )}>{children}</span>
  );
}

export function BasicTab({ config, update, setField, dirNames, rememberDir }: BasicTabProps) {
  const dirs = obj(config.save_dirs);
  const defaults = obj(config.defaults);
  const sources = rows(config.sources);
  const aliases = Object.keys(dirs);
  const [newAlias, setNewAlias] = useState('');
  const [newDir, setNewDir] = useState<{ id: string; name: string } | null>(null);
  const [addError, setAddError] = useState('');
  const [picker, setPicker] = useState<{ alias?: string; cid: string; name: string } | null>(null);

  const dirLabel = (cid: string): string | undefined => (cid === '0' ? '根目录' : dirNames[cid]);
  const usage = (alias: string) => ({
    isDefault: text(defaults.save_to) === alias,
    sources: sources.filter(s => s.save_to === alias).length,
  });

  const addDir = () => {
    const alias = newAlias.trim();
    if (!alias) { setAddError('请给目录取个名字'); return; }
    if (Object.hasOwn(dirs, alias)) { setAddError(`已经有名为「${alias}」的目录`); return; }
    if (!newDir) { setAddError('请从 115 网盘中选择对应的目录'); return; }
    update('save_dirs', { ...dirs, [alias]: newDir.id });
    setNewAlias(''); setNewDir(null); setAddError('');
  };
  const removeDir = (alias: string) => {
    const u = usage(alias);
    const users = [u.isDefault && '默认规则', u.sources && `${u.sources} 个监听来源`].filter(Boolean);
    if (users.length) { toast.error(`「${alias}」正被${users.join('、')}使用，请先改用其他目录再删除`); return; }
    const next = { ...dirs };
    delete next[alias];
    update('save_dirs', next);
  };

  return (
    <div className="space-y-5">
      <Panel
        icon={FolderPlus}
        title="保存目录"
        description="给 115 网盘里的常用目录取个好记的名字，之后选择保存位置时直接选名字即可。"
        bodyClassName="p-4 sm:p-5"
      >
        <div className="grid gap-2.5 md:grid-cols-2">
          {Object.entries(dirs).map(([alias, cid]) => {
            const u = usage(alias);
            const inUse = u.isDefault || u.sources > 0;
            const name = dirLabel(text(cid));
            return (
              <div key={alias} className="flex items-center gap-3 rounded-lg bg-muted/55 p-3 transition-colors hover:bg-muted/80">
                <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary-ink">
                  <Folder className="size-4" />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="truncate text-sm font-medium">{alias}</span>
                    {u.isDefault ? <Tag>{alias === '默认' ? '默认位置' : '默认'}</Tag> : null}
                    {u.sources ? <Tag muted>{u.sources} 个来源</Tag> : null}
                  </div>
                  <p className="mt-0.5 flex items-center gap-1 text-xs leading-5 text-muted-foreground" title={`115 目录编号 ${text(cid)}`}>
                    <span className="truncate">{name === undefined ? `目录编号 ${text(cid)}` : `115 / ${name}`}</span>
                  </p>
                </div>
                <div className="flex shrink-0 items-center gap-1">
                  <Button
                    variant="ghost" size="sm" className="px-2 text-muted-foreground hover:text-primary-ink"
                    aria-label={`更换「${alias}」对应的目录`} title="更换目录"
                    onClick={() => setPicker({ alias, cid: text(cid), name: name?.split(' / ').at(-1) || alias })}
                  >
                    <FolderSearch /><span>更换</span>
                  </Button>
                  <Button
                    variant="ghost" size="icon"
                    disabled={inUse}
                    className={cn(
                      'size-9 sm:size-8',
                      inUse ? 'text-muted-foreground' : 'text-destructive-ink/80 hover:bg-destructive/10 hover:text-destructive-ink',
                    )}
                    aria-label={`删除目录「${alias}」`}
                    title={inUse ? '正在被默认规则或监听来源使用，先改用其他目录再删除' : '删除'}
                    onClick={() => removeDir(alias)}
                  >
                    <Trash2 />
                  </Button>
                </div>
              </div>
            );
          })}
        </div>
        {Object.values(dirs).some(cid => dirLabel(text(cid)) === undefined) ? (
          <p className="mt-3 flex items-start gap-1.5 text-xs leading-5 text-muted-foreground">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
            <span>只显示编号的目录还没有转存过，后台第一次存入时会记下它在网盘里的路径；也可以点「更换」重新选一次。</span>
          </p>
        ) : null}

        <div className="mt-4 rounded-lg border border-dashed border-border p-3 sm:p-4">
          <p className="mb-2.5 text-[13px] font-medium">添加目录</p>
          <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1.3fr)_auto]">
            <Input
              aria-label="新目录名称" placeholder="名字，如：纪录片" className="bg-card"
              value={newAlias} onChange={e => { setNewAlias(e.target.value); setAddError(''); }}
              onKeyDown={e => { if (e.key === 'Enter' && newAlias.trim() && newDir) addDir(); }}
            />
            <Button
              type="button" variant="outline" className="min-w-0 justify-start bg-card font-normal"
              onClick={() => setPicker({ cid: newDir?.id ?? '0', name: newDir?.name ?? '根目录' })}
            >
              <FolderSearch className="text-primary" />
              <span className={cn('truncate', !newDir && 'text-muted-foreground')}>{newDir ? `115 / ${newDir.name}` : '选择 115 目录'}</span>
            </Button>
            <Button type="button" disabled={!newAlias.trim() || !newDir} onClick={addDir}><Plus />添加</Button>
          </div>
          {addError ? <p className="mt-2 text-xs text-destructive-ink">{addError}</p> : null}
        </div>
      </Panel>

        <Panel icon={ShieldCheck} title="默认处理方式" description="监听来源没有单独设置时，按这里的规则处理新资源。" bodyClassName="p-4 sm:p-5">
          <div className="space-y-5">
            <div className="space-y-1.5">
              <p className="text-[13px] font-medium leading-5">新资源如何处理</p>
              <RadioCards
                label="默认确认方式"
                value={text(defaults.approval_mode)}
                onChange={v => setField('defaults', 'approval_mode', v)}
                options={APPROVAL_OPTIONS.map(v => ({ value: v, label: approvalLabels[v], hint: APPROVAL_HINTS[v] }))}
              />
              <p className="text-xs leading-5 text-muted-foreground">自动转存时，识别置信度不足的资源仍会交给你确认。</p>
            </div>
            <Field label="默认识别方式" hint="AI 识别需要在「AI 与 TMDB」中配置模型和密钥。">
              <Select value={text(defaults.parser)} onValueChange={v => setField('defaults', 'parser', v)}
                options={[{ value: 'regex', label: '规则识别' }, { value: 'llm', label: 'AI 识别' }]} />
            </Field>
            <Field label="默认保存到">
              <Select
                value={text(defaults.save_to)}
                onValueChange={v => setField('defaults', 'save_to', v)}
                options={aliases.map(a => ({ value: a, label: a }))}
              />
            </Field>
          </div>
        </Panel>

      {picker ? (
        <DirectoryPicker
          open
          initialCid={picker.cid}
          initialName={picker.name}
          onOpenChange={open => { if (!open) setPicker(null); }}
          onSelect={dir => {
            rememberDir(dir.id, dir.path);
            if (picker.alias) setField('save_dirs', picker.alias, dir.id);
            else { setNewDir({ id: dir.id, name: dir.path }); setAddError(''); }
          }}
        />
      ) : null}
    </div>
  );
}
