import { Copy, ExternalLink, FolderOpen } from 'lucide-react';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import type { IParsedResource } from '@/lib/types';
import { copyText } from '@/lib/utils';

export function CopyLink({ url, label }: { url: string; label: string }) {
  return (
    <Button variant="ghost" size="sm" onClick={() => void copyText(url)
      .then(() => toast.success('链接已复制'))
      .catch(() => toast.error('复制失败，请检查剪贴板权限'))}>
      <Copy />{label}
    </Button>
  );
}

export function TaskLinks({ parsed, cid }: { parsed: IParsedResource | null; cid?: string }) {
  const code = parsed?.share_code;
  const password = parsed?.receive_code;
  // 只用任务实际选中的分享码和访问码，不直接打开来源消息里的任意网址。
  const share = code && /^[a-zA-Z0-9]+$/.test(code)
    ? `https://115.com/s/${code}${password && /^[a-zA-Z0-9]{4}$/.test(password) ? '?password=' + password : ''}`
    : null;
  const folder = cid && /^[1-9]\d*$/.test(cid) ? `https://115.com/?cid=${cid}&offset=0&mode=wangpan` : null;
  if (!share && !folder) return null;

  return (
    <nav aria-label="转存链接" className="flex flex-wrap items-center gap-2">
      {share && (
        <Button asChild variant="outline" size="sm">
          <a href={share} target="_blank" rel="noopener noreferrer"><ExternalLink />查看原分享</a>
        </Button>
      )}
      {folder && (
        <Button asChild variant="outline" size="sm">
          <a href={folder} target="_blank" rel="noopener noreferrer"><FolderOpen />打开 115 保存目录</a>
        </Button>
      )}
      {share && <CopyLink url={share} label="复制分享链接" />}
    </nav>
  );
}
