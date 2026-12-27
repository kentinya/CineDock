import { useState } from 'react';
import { ChevronDown, History, Plus, Radio, Regex, Rss, ScanSearch, SlidersHorizontal, Trash2 } from 'lucide-react';
import { EmptyState } from '@/components/app/EmptyState';
import { Field } from '@/components/app/Field';
import { Panel } from '@/components/app/Panel';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { approvalLabels, PARSE_RULE_FIELDS, PARSE_RULE_LABELS, SLOT_LABELS } from '@/lib/status';
import { cn } from '@/lib/utils';
import { obj, prune, rows, strings, text, type Obj } from '@/lib/values';
import { LinesField, ListInput } from './fields';
import { HistoryDialog } from './HistoryDialog';
import { ParseRulesDialog } from './ParseRulesDialog';
import { ParseTestDialog } from './ParseTestDialog';
import { APPROVAL_OPTIONS, botValue, isRssSource, providerLabel, sourceBots, type Catalog } from './shared';

const SHORT_SLOT_HINTS: Record<string, Record<string, string>> = {
  parser: {
    llm: '大模型识别片名、季集与规格，准确率高。',
    regex: '按规则提取字段，不调用 AI，适合规整来源。',
  },
};

const MAIN_SLOTS = ['parser'];

// 来源卡片的本地稳定 key 计数器（不入库；后端严格校验未知键，不能把 id 写进配置）。
let sourceCardSeq = 0;
const nextSourceCardId = () => `source-card-${++sourceCardSeq}`;
const newRssSource = () => 'rss:feed_' + Array.from(crypto.getRandomValues(new Uint8Array(8)), b =>
  b.toString(16).padStart(2, '0')).join('');

interface SourceCardProps {
  index: number;
  source: Obj;
  defaults: Obj;
  aliases: string[];
  catalog: Catalog | null;
  collapsible: boolean;
  expanded: boolean;
  open: boolean;
  onExpandToggle: () => void;
  onToggle: () => void;
  onChange: (patch: Obj) => void;
  onRemove: () => void;
  rssUrls: Record<string, string>;
  rssUrlsSet: string[];
  onRssUrlChange: (name: string, url: string) => void;
}

function SourceCard({ index, source, defaults, aliases, catalog, collapsible, expanded, open, onExpandToggle, onToggle, onChange, onRemove,
  rssUrls, rssUrlsSet, onRssUrlChange }: SourceCardProps) {
  const bots = sourceBots(source);
  const rssBots = bots.filter(isRssSource);
  const singleRss = bots.length === 1 && rssBots.length === 1;
  const name = text(source.name).trim() || (singleRss && /^rss:feed_[a-f0-9]{16}$/.test(bots[0]) ? 'RSS 订阅' : bots.join('、'));
  const filters = obj(source.filters);
  const mode = text(source.approval_mode || defaults.approval_mode);
  const saveTo = text(source.save_to || defaults.save_to);
  const parser = text(source.parser || defaults.parser);
  const parseRules = obj(source.parse_rules);
  const ruleFields = PARSE_RULE_FIELDS.filter(f => text(parseRules[f]).trim());
  const [rulesOpen, setRulesOpen] = useState(false);
  const [testing, setTesting] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const telegramBots = bots.filter(bot => !isRssSource(bot));
  const overrides = Number(strings(filters.must_have).length > 0) + Number(strings(filters.block_keywords).length > 0);
  const setFilter = (key: string, list: string[]) => {
    const next = prune({ ...filters, [key]: list.length ? list : undefined });
    onChange({ filters: Object.keys(next).length ? next : undefined });
  };
  // 当前值不在可选项里（扩展被卸载、目录被删）时，Select 会单独标出来，不会悄悄显示成别的值
  const providerOptions = (slot: string) =>
    (catalog?.providers[slot] ?? []).map(x => ({ value: x.name, label: providerLabel(slot, x.name, catalog) }));

  return (
    <Panel
      icon={singleRss ? Rss : Radio}
      title={(
        <span className="inline-flex flex-wrap items-center gap-2">
          <span>{name || <span className="text-muted-foreground">未命名来源</span>}</span>
        </span>
      )}
      description={[approvalLabels[mode], '保存到「' + saveTo + '」'].join(' · ')}
      actions={(
        <>
          {collapsible ? (
            <Button
              variant="ghost" size="sm" onClick={onExpandToggle} aria-expanded={expanded}
              className="text-muted-foreground hover:text-foreground"
            >
              <span>{expanded ? '收起' : '展开设置'}</span>
              <ChevronDown className={cn('size-4 transition-transform', expanded && 'rotate-180')} />
            </Button>
          ) : null}
          <Button
            variant="ghost" size="icon" className="size-9 text-destructive-ink/80 hover:bg-destructive/10 hover:text-destructive-ink sm:size-8"
            aria-label={`删除监听来源${name || index + 1}`} title="删除来源" onClick={onRemove}
          >
            <Trash2 />
          </Button>
        </>
      )}
      bodyClassName="p-4 sm:p-5"
    >
      {expanded ? (
        <>
          <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            {singleRss ? (
              <Field label="订阅名称（可选）" className="md:col-span-2 xl:col-span-3">
                <Input value={text(source.name)} maxLength={100} placeholder="例如：电影订阅"
                  onChange={e => onChange({ name: e.target.value || undefined })} />
              </Field>
            ) : (
              <Field label={rssBots.length ? 'Telegram 和 RSS 来源' : 'Telegram 频道或 Bot'}
                className="md:col-span-2 xl:col-span-3" hint={bots.length > 1 ? `这 ${bots.length} 个来源共用这张卡片的设置。` : undefined}>
                <ListInput id={`source-${index}`} placeholder="@resource_bot"
                  value={bots} onChange={list => onChange({ bot: botValue(list) })} />
              </Field>
            )}
            {rssBots.map(bot => {
              const key = bot.toLowerCase();
              const saved = rssUrlsSet.includes(key);
              return (
                <Field key={bot} label={singleRss ? 'RSS / Atom 订阅地址' : `订阅地址（${bot}）`}
                  className="md:col-span-2 xl:col-span-3" extra={saved ? '已设置' : undefined}
                  hint={saved ? '地址不会回显；留空保留，粘贴新地址可替换。' : '粘贴 HTTP 或 HTTPS 订阅地址，在页面底部保存。首次拉取只记录已有条目。'}>
                  <Input id={singleRss ? `source-${index}` : undefined} type="password" inputMode="url"
                    autoComplete="new-password" value={rssUrls[key] ?? ''}
                    placeholder={saved ? '输入新地址以替换' : 'https://example.com/feed.xml'}
                    onChange={e => onRssUrlChange(key, e.target.value)} />
                </Field>
              );
            })}
            <Field label="确认方式">
              <Select
                value={text(source.approval_mode)}
                onValueChange={v => onChange({ approval_mode: v || undefined })}
                placeholder="未设置" fallback={{ value: text(defaults.approval_mode) }}
                options={APPROVAL_OPTIONS.map(v => ({ value: v, label: approvalLabels[v] }))}
              />
            </Field>
            {MAIN_SLOTS.map(slot => {
              const current = text(source[slot] || defaults[slot]);
              return (
                <Field key={slot} label={SLOT_LABELS[slot]} hint={SHORT_SLOT_HINTS[slot]?.[current]}>
                  <Select
                    value={current}
                    onValueChange={v => onChange({ [slot]: v || undefined })}
                    options={providerOptions(slot)}
                  />
                </Field>
              );
            })}
            <Field label="保存到">
              <Select
                value={text(source.save_to)}
                onValueChange={v => onChange({ save_to: v || undefined })}
                placeholder="未设置" fallback={{ value: text(defaults.save_to) }}
                options={aliases.map(a => ({ value: a, label: a }))}
              />
            </Field>
          </div>

          <div className="mt-4 flex flex-col gap-2 rounded-lg border border-border/70 bg-background/60 px-3.5 py-2.5 sm:flex-row sm:items-center">
            <Regex className="hidden size-4 shrink-0 text-primary-ink sm:block" />
            <div className="min-w-0 flex-1 text-[13px] leading-5">
              <span className="font-medium">识别规则</span>
              <span className="text-muted-foreground">
                {ruleFields.length
                  ? `：已为${ruleFields.map(f => PARSE_RULE_LABELS[f]).join('、')}单独写了规则`
                  : '：未设置，用通用规则'}
                {parser === 'regex' ? '' : '（AI 识别时作参考，AI 不可用时兜底）'}
              </span>
            </div>
            <div className="flex shrink-0 flex-wrap gap-2">
              <Button size="sm" variant="outline" className="bg-card" onClick={() => setRulesOpen(true)}>
                {ruleFields.length ? '查看与修改' : '设置识别规则'}
              </Button>
              <Button size="sm" variant="outline" className="bg-card" onClick={() => setTesting(true)}
                title="按这个来源当前的设置（含未保存的修改）完整识别一条消息">
                <ScanSearch />测试识别
              </Button>
              {telegramBots.length > 0 && (
                <Button size="sm" variant="outline" className="bg-card" onClick={() => setHistoryOpen(true)}>
                  <History />读取历史并转存
                </Button>
              )}
            </div>
          </div>
          {historyOpen && <HistoryDialog bots={telegramBots} onClose={() => setHistoryOpen(false)} />}
          {testing ? <ParseTestDialog open onOpenChange={setTesting} source={source} bot={bots[0] ?? ''} /> : null}
          {rulesOpen ? (
            <ParseRulesDialog
              open onOpenChange={setRulesOpen} bots={bots} parser={parser} rules={parseRules}
              onSave={rules => onChange({ parse_rules: rules })}
            />
          ) : null}

          <div className="mt-4 border-t border-border/70 pt-3">
            <button
              type="button" onClick={onToggle} aria-expanded={open}
              className="flex min-h-9 w-full items-center gap-2 rounded-md text-left text-[13px] font-medium transition-colors hover:text-primary-ink"
            >
              <SlidersHorizontal className="size-4 shrink-0 text-primary-ink" />
              <span className="shrink-0">高级设置</span>
              <span className="min-w-0 truncate text-xs font-normal text-muted-foreground">
                {overrides ? '已单独设置关键词' : '关键词过滤'}
              </span>
              <ChevronDown className={cn('ml-auto size-4 shrink-0 text-muted-foreground transition-transform', open && 'rotate-180')} />
            </button>
            {open ? (
              <div className="mt-3 space-y-4">
                <div className="grid gap-4 md:grid-cols-2">
                  <Field label="消息必须包含" hint="每行一个词；消息或链接里至少包含其中一个才会处理。">
                    <LinesField value={strings(filters.must_have)} onChange={list => setFilter('must_have', list)} placeholder="如：115" />
                  </Field>
                  <Field label="包含这些词直接忽略" hint="每行一个词；命中任意一个就跳过。">
                    <LinesField value={strings(filters.block_keywords)} onChange={list => setFilter('block_keywords', list)} placeholder="如：广告" />
                  </Field>
                </div>
              </div>
            ) : null}
          </div>
        </>
      ) : null}
    </Panel>
  );
}

interface SourcesTabProps {
  config: Obj;
  catalog: Catalog | null;
  update: (key: string, value: unknown) => void;
  rssUrls: Record<string, string>;
  rssUrlsSet: string[];
  onRssUrlChange: (name: string, url: string) => void;
}

export function SourcesTab({ config, catalog, update, rssUrls, rssUrlsSet, onRssUrlChange }: SourcesTabProps) {
  const sources = rows(config.sources);
  const defaults = obj(config.defaults);
  const aliases = Object.keys(obj(config.save_dirs));
  // 卡片稳定身份：来源配置没有可持久化的 id（后端严格校验未知键），这里用本地 id 数组按增删维护，
  // 编辑来源内容（含 bot 输入）不换 key，避免输入失焦；中间删除时同步移除，防止卡片实例按位置复用携带弹窗状态。
  const [cardIds, setCardIds] = useState<string[]>(() => Array.from({ length: sources.length }, nextSourceCardId));
  if (cardIds.length !== sources.length) {
    // 增长时补齐；因撤销修改/AI 重写而缩短时截断，避免残留尾部 id 被下次 add 静默复用。
    setCardIds((prev) => {
      if (prev.length === sources.length) return prev;
      if (prev.length < sources.length) {
        return [...prev, ...Array.from({ length: sources.length - prev.length }, nextSourceCardId)];
      }
      return prev.slice(0, sources.length);
    });
  }
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set([0]));
  const [open, setOpen] = useState<Set<number>>(new Set());
  const engines = { parser: text(defaults.parser) || 'regex' };
  const add = (kind: 'telegram' | 'rss') => {
    const index = sources.length;
    const bot = kind === 'rss' ? newRssSource() : '';
    update('sources', [...sources, { bot, save_to: defaults.save_to, approval_mode: defaults.approval_mode ?? 'manual', ...engines }]);
    setExpanded(prev => new Set([...prev, index]));
    requestAnimationFrame(() => {
      const input = document.getElementById(`source-${index}`);
      input?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      input?.focus({ preventScroll: true });
    });
  };
  const remove = (index: number) => {
    setCardIds((prev) => prev.filter((_, n) => n !== index));
    update('sources', sources.filter((_, n) => n !== index));
    setExpanded(prev => new Set([...prev].filter(n => n !== index).map(n => (n > index ? n - 1 : n))));
    setOpen(prev => new Set([...prev].filter(n => n !== index).map(n => (n > index ? n - 1 : n))));
  };
  const toggleExpanded = (index: number) => setExpanded(prev => {
    const next = new Set(prev);
    if (next.has(index)) next.delete(index); else next.add(index);
    return next;
  });
  const toggle = (index: number) => setOpen(prev => {
    const next = new Set(prev);
    if (next.has(index)) next.delete(index); else next.add(index);
    return next;
  });
  const addButtons = (
    <>
      <Button variant="outline" onClick={() => add('telegram')}><Plus />添加 Telegram 来源</Button>
      <Button onClick={() => add('rss')}><Rss />添加 RSS 订阅</Button>
    </>
  );

  if (!sources.length) {
    return (
      <EmptyState
        icon={Radio}
        title="还没有监听来源"
        description="添加 Telegram 频道、Bot 或直接粘贴 RSS / Atom 订阅地址。"
        action={(
          <div className="flex flex-wrap justify-center gap-2">
            {addButtons}
          </div>
        )}
        className="bg-card"
      />
    );
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <p className="text-[13px] leading-6 text-muted-foreground">
          共 <b className="font-semibold tabular-nums text-foreground">{sources.reduce((n, s) => n + Math.max(sourceBots(s).length, 1), 0)}</b> 个来源。每张卡片可以单独设置确认方式与保存位置，一张卡片可以填多个来源、共用它的设置；未设置的项沿用「基础」中的默认规则。
        </p>
        <div className="flex shrink-0 flex-wrap gap-2 self-start sm:self-auto">
          {addButtons}
        </div>
      </div>
      {sources.map((source, i) => (
        <SourceCard
          key={cardIds[i] ?? i}
          index={i}
          source={source}
          defaults={defaults}
          aliases={aliases}
          catalog={catalog}
          collapsible={sources.length > 1}
          expanded={sources.length === 1 || expanded.has(i)}
          open={open.has(i)}
          onExpandToggle={() => toggleExpanded(i)}
          onToggle={() => toggle(i)}
          onChange={patch => update('sources', sources.map((s, n) => (n === i ? prune({ ...s, ...patch }) : s)))}
          onRemove={() => remove(i)}
          rssUrls={rssUrls}
          rssUrlsSet={rssUrlsSet}
          onRssUrlChange={onRssUrlChange}
        />
      ))}
    </div>
  );
}
