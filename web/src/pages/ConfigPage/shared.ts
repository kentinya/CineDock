import { PROVIDER_LABELS } from '@/lib/status';
import type { IExtensionCatalog, ISecretStatus } from '@/lib/types';
import { obj, text, type Obj } from '@/lib/values';

export type Catalog = IExtensionCatalog;

export const APPROVAL_OPTIONS = ['manual', 'auto'];
export const APPROVAL_HINTS: Record<string, string> = {
  manual: '每条符合要求的资源都等你确认后再转存。',
  auto: '识别与去重通过后自动接收分享或提交 ed2k 离线下载，拿不准时等你确认。',
};

/** 来源卡片上的来源：bot 可以是一个，也可以是多个（共用这张卡片的设置）。 */
export const sourceBots = (source: Obj): string[] =>
  (Array.isArray(source.bot) ? source.bot : [source.bot]).map(v => text(v).trim()).filter(Boolean);
export const isRssSource = (name: string) => name.toLowerCase().startsWith('rss:');
/** 写回卡片：一个时写成字符串（与以前的配置一致），多个时写成列表。 */
export const botValue = (bots: string[]): string | string[] => (bots.length === 1 ? bots[0] : bots.length ? bots : '');
/** 能力实现的中文名；未知实现回退到目录里的 label，再回退到内部名。 */
export function providerLabel(slot: string, name: string, catalog?: Catalog | null): string {
  if (!name) return '';
  const known = PROVIDER_LABELS[slot]?.[name];
  if (known) return known;
  return catalog?.providers[slot]?.find(x => x.name === name)?.label || name;
}

/** 设置页各分区：用于未保存提示、页签上的小圆点，以及把后端的校验错误归到分区。 */
export const CONFIG_SECTIONS = [
  { label: '保存目录', tab: 'common', paths: ['save_dirs'] },
  { label: '默认处理方式', tab: 'common', paths: ['defaults.approval_mode', 'defaults.save_to', 'defaults.parser'] },
  { label: '监听来源', tab: 'sources', paths: ['sources'] },
  { label: '识别准确度', tab: 'advanced', paths: ['defaults.confidence_threshold', 'defaults.llm_response_format'] },
  { label: '确认超时', tab: 'advanced', paths: ['approval'] },
  { label: 'AI 服务', tab: 'services', paths: ['llm'] },
  { label: 'TMDB', tab: 'services', paths: ['tmdb'] },
  { label: 'Telegram', tab: 'telegram', paths: ['telegram'] },
  { label: '追剧补全', tab: 'tracker', paths: ['plugins.episode_tracker'] },
  { label: 'Jellyfin', tab: 'jellyfin', paths: ['jellyfin'] },
  { label: '115 请求限速', tab: 'connections', paths: ['p115'] },
  { label: '网络代理', tab: 'proxy', paths: ['proxy'] },
  { label: '运行参数', tab: 'system', paths: ['runtime'] },
];
export const SYSTEM_KEYS = ['save_dirs', 'defaults', 'sources', 'approval',
  'llm', 'tmdb', 'telegram', 'jellyfin', 'p115', 'proxy', 'runtime'];

/**
 * 后端的校验错误（如「llm.model 不能为空」「sources[0] bot 重复」）前面标上分区名，方便找到要改的地方。
 * 保存前不在前端重复做范围检查：/api/config/validate 与保存接口用的是同一套校验，以后端为准。
 */
export function describeConfigError(message: string): string {
  const key = /^([a-z_0-9]+)(?:[.[\s]|$)/.exec(message)?.[1];
  if (!key) return message;
  const section = CONFIG_SECTIONS.find(s => s.paths.some(p => p === key || p.startsWith(`${key}.`))
    && (key !== 'defaults' || s.paths.some(p => message.startsWith(p))));
  return section ? `「${section.label}」${message}` : message;
}

/** 将后端/SDK 的模型列表报错整理为单前缀中文提示，避免重复前缀或裸露英文异常名。 */
export function formatModelError(raw: string): { summary: string; detail?: string } {
  const cleaned = raw.replace(/^(?:获取模型列表失败[：:]\s*)+/, '').trim();
  if (/APIConnectionError|Connection error/i.test(cleaned)) {
    return { summary: '无法连接到接口地址，请检查地址、网络或代理设置', detail: cleaned };
  }
  if (/AuthenticationError|HTTP 401/i.test(cleaned)) {
    return { summary: '密钥认证失败，请检查 AI 接口密钥', detail: cleaned };
  }
  if (/TimeoutError|APITimeoutError|timed out/i.test(cleaned)) {
    return { summary: '连接接口超时，请检查网络或代理设置', detail: cleaned };
  }
  if (/NotFoundError|HTTP 404/i.test(cleaned)) {
    return { summary: '该接口未提供模型列表查询（404）', detail: cleaned };
  }
  return { summary: `获取模型列表失败：${cleaned}` };
}

/** 接口地址、代理地址 → 属于它的密钥：地址改了，后端保存时会清除这个密钥。 */
export const URL_SECRETS: Array<{ path: string; secret: string; label: string }> = [
  { path: 'llm.base_url', secret: 'llm_api_key', label: 'AI 服务' },
  { path: 'tmdb.base_url', secret: 'tmdb_api_key', label: 'TMDB' },
  { path: 'proxy.url', secret: 'proxy_password', label: '网络代理' },
];

/** 比较接口地址时去掉首尾空白与末尾的斜杠（与后端一致）。 */
export const normalizeUrl = (value: unknown) => text(value).trim().replace(/\/+$/, '');

/** 保存后后端清除的密钥（cleared_secrets）标为未设置。 */
export function clearSecrets(status: ISecretStatus, cleared: readonly string[]): ISecretStatus {
  if (!cleared.length) return status;
  return Object.fromEntries(Object.entries(status).map(([name, item]) => [name, cleared.includes(name) ? { ...item, set: false } : item]));
}

/** 网盘路径「/影视/剧集」→「影视 / 剧集」；根目录为空串。 */
export const pathLabel = (path: string) => path.split('/').filter(Boolean).join(' / ');

/** 保存目录编号 → 显示名：来自 GET /api/config 的 save_dir_paths（按当时的配置对应到编号）。 */
export function dirNamesFrom(config: Obj, paths: Record<string, string>): Record<string, string> {
  const names: Record<string, string> = { '0': '根目录' };
  for (const [alias, cid] of Object.entries(obj(config.save_dirs))) {
    const path = paths[alias];
    if (path !== undefined && text(cid) !== '0') names[text(cid)] = pathLabel(path) || '根目录';
  }
  return names;
}
