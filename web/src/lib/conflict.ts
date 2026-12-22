import { confirmDialog } from './confirm';
import type { ITransferPartial } from './types';
/** 放弃转存：暂存目录连同已到的文件移进 115 回收站，任务改为忽略。 */
export function confirmAbandon(title: string | null | undefined, partial?: ITransferPartial | null): Promise<boolean> {
  return confirmDialog({
    title: `放弃《${title ?? '这条资源'}》的这次转存？`,
    description: '暂存目录连同已到的文件移进 115 回收站，任务改为忽略。',
    details: partial ? [{ label: '已到', value: `${partial.landed} / ${partial.expected} 个文件` },
      { label: '没到', value: partial.missing.join('\n') }] : undefined,
    confirmText: '放弃并删除',
    destructive: true,
  });
}
