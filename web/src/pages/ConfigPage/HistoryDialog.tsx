import { useState } from 'react';
import { Loader2, Shuffle } from 'lucide-react';
import { toast } from 'sonner';
import { sourceApi, type ISourceMessages } from '@/api/sources';
import { Field } from '@/components/app/Field';
import { Select } from '@/components/app/Select';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { errorMessage } from '@/lib/utils';

type Messages = ISourceMessages['messages'];

export function HistoryDialog({ bots, onClose }: { bots: string[]; onClose: () => void }) {
  const [bot, setBot] = useState(bots[0] ?? '');
  const [mode, setMode] = useState('random');
  const [count, setCount] = useState('10');
  const [messages, setMessages] = useState<Messages>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [busy, setBusy] = useState<'read' | 'send' | null>(null);
  const [notice, setNotice] = useState('');
  const random = mode === 'random';
  const limit = Number(count);
  const valid = Number.isInteger(limit) && limit >= 1 && limit <= 100;
  const ids = messages.map(m => m.msg_id!);
  const clear = () => {
    setMessages([]);
    setSelected([]);
    setNotice('');
  };

  async function read(beforeId = 0) {
    if (busy || !valid) return;
    setBusy('read');
    setNotice('');
    try {
      const result = await sourceApi.messages(bot, limit, random, beforeId);
      if (result.origin !== 'telegram') {
        setNotice(result.problem || '未连接 Telegram，暂时无法读取历史。');
        return;
      }
      const batch = result.messages.filter(m => m.msg_id);
      if (!batch.length) {
        setNotice(random ? '本次没抽到可用的新消息，可以再抽一次或改为按时间读取。' : '没有读到更多带正文的消息。');
        return;
      }
      setMessages(batch);
      setSelected(batch.map(m => m.msg_id!));
      if (batch.length < limit) setNotice(`本次只读到 ${batch.length} 条可用消息。`);
    } catch (error) {
      setNotice(errorMessage(error, '读取历史消息失败'));
    } finally {
      setBusy(null);
    }
  }

  async function submit() {
    if (busy || !selected.length) return;
    setBusy('send');
    try {
      const chosen = messages.filter(m => selected.includes(m.msg_id!));
      const result = await sourceApi.historyTransfer(bot, chosen);
      toast.success(`已入队 ${result.accepted} 条，跳过重复 ${result.duplicate} 条`);
      setSelected([]);
      setNotice('本次提交已完成。可继续读取下一批。');
    } catch (error) {
      toast.error(errorMessage(error, '提交历史消息失败'));
    } finally {
      setBusy(null);
    }
  }

  return (
    <Dialog open onOpenChange={open => { if (!open && busy !== 'send') onClose(); }}>
      <DialogContent className="flex max-h-[90dvh] max-w-2xl flex-col gap-3 overflow-hidden p-5">
        <DialogHeader className="pr-7 text-left">
          <DialogTitle className="text-base">读取历史并转存</DialogTitle>
          <DialogDescription className="text-xs leading-5">
            预览只读取 Telegram。确认后，勾选的消息会按已保存的来源设置进入识别、查重和 115 转存流程。
          </DialogDescription>
        </DialogHeader>
        <div className="min-h-0 space-y-3 overflow-y-auto">
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <Field label="Telegram 来源" className="col-span-2 sm:col-span-1">
              <Select value={bot} disabled={!!busy} options={bots.map(b => ({ value: b, label: b }))}
                onValueChange={v => { setBot(v); clear(); }} />
            </Field>
            <Field label="读取方式">
              <Select value={mode} disabled={!!busy} onValueChange={v => { setMode(v); clear(); }}
                options={[{ value: 'random', label: '随机抽取' }, { value: 'recent', label: '从新到旧' }]} />
            </Field>
            <Field label="读取条数（1–100）">
              <Input type="number" value={count} min={1} max={100} step={1} disabled={!!busy}
                aria-invalid={!valid} onChange={e => { setCount(e.target.value); clear(); }} />
            </Field>
          </div>
          <p className="text-xs leading-5 text-muted-foreground">{random
            ? '从当前 Telegram 帐号可见的全部历史中抽取随机位置，最多检查 1000 个位置；已处理消息会跳过，删除或无权读取的消息可能让实际数量少于设置值。'
            : '从最新消息开始，可逐批向前翻。换批会替换当前预览，未确认的消息不会入队。'}</p>
          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="outline" disabled={!!busy || !valid || !bot} onClick={() => void read()}>
              {busy === 'read' ? <Loader2 className="animate-spin" /> : random && <Shuffle />}
              {random ? messages.length ? '重新抽取' : '随机预览' : '读取最新'}
            </Button>
            {!random && !!messages.length && (
              <Button size="sm" variant="outline" disabled={!!busy} onClick={() => void read(Number(ids.at(-1)))}>
                更早一批
              </Button>
            )}
          </div>
          {notice && <p role="status" className="text-sm">{notice}</p>}
          {messages.length > 0 && (
            <div className="divide-y rounded-lg border text-sm">
              <label className="flex items-center gap-3 bg-muted/50 px-3 py-2">
                <input type="checkbox" disabled={!!busy} checked={selected.length === messages.length}
                  onChange={e => setSelected(e.target.checked ? ids : [])} />
                全选 · 已选 {selected.length} / {messages.length} 条
              </label>
              {messages.map(m => {
                const id = m.msg_id!;
                return (
                  <label key={id} className="flex cursor-pointer items-start gap-3 px-3 py-2 hover:bg-muted/40">
                    <input type="checkbox" className="mt-1" disabled={!!busy} checked={selected.includes(id)}
                      onChange={e => setSelected(e.target.checked ? [...selected, id] : selected.filter(i => i !== id))} />
                    <span className="min-w-0">
                      <span className="block text-xs tabular-nums text-muted-foreground">
                        #{id} {m.date && new Date(m.date).toLocaleString('zh-CN')}
                      </span>
                      <span className="line-clamp-2 whitespace-pre-line break-all" title={m.text}>{m.text}</span>
                    </span>
                  </label>
                );
              })}
            </div>
          )}
        </div>
        {selected.length > 5 && <p className="text-xs text-muted-foreground">批量转存可能触发 115 限频，建议先勾选少量消息测试。</p>}
        <DialogFooter>
          <Button variant="outline" disabled={busy === 'send'} onClick={onClose}>关闭</Button>
          <Button disabled={!!busy || !selected.length} onClick={() => void submit()}>
            {busy === 'send' && <Loader2 className="animate-spin" />}确认转存 {selected.length} 条
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
