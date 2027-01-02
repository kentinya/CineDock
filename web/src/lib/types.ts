import type { EpisodePair } from './fileSelection';

export type TaskState =
  | 'received'
  | 'parsed'
  | 'pending_approval'
  | 'queued'
  | 'rejected'
  | 'skipped'
  | 'saving'
  | 'stored'
  | 'organizing'
  | 'need_manual'
  | 'done'
  | 'failed';

export interface IConnection {
  configured: boolean;
  label: string;
  status: string;
  observed_at?: number;
  error?: string;
}

interface IRuntimeHealth {
  status: string;
  updated_at: number;
  stale: boolean;
  config_revision?: string;
  config_error?: string | null;
  inflight?: number;
  /** 执行超时后迟迟停不下来的任务 ID（同步的网盘调用卡住）；健康检查据此判为不健康 */
  stalled?: string | null;
  /** 后台监控循环（探活/目录路径/复查）长时间未推进；健康检查据此判为不健康 */
  monitor_stalled?: boolean;
}

export interface IDelivery {
  id: number;
  task_id: string;
  kind: 'event' | 'notify';
  event: string;
  target: string;
  status: string;
  attempts: number;
  error: string | null;
}

export interface IDashboard {
  counts: Partial<Record<TaskState, number>>;
  pending: number;
  active: number;
  failed: number;
  done: number;
  mode: 'live' | 'not_configured' | 'not_running';
  /** 后端版本号，反馈问题时需要。 */
  version: string;
  /** 最近入库作品的 TMDB 剧照（毛玻璃背景）；没有时为 null。 */
  backdrop?: string | null;
  connections: Record<string, IConnection>;
  runtime: Record<string, IRuntimeHealth>;
  deliveries: Record<string, number>;
  /** 进行中的系统告警（如 115 凭证失效暂停转存、消息源断开）。 */
  alerts?: IAlert[];
  /** 最近 24 小时：新收消息数与入库数。 */
  recent?: { received_24h: number; done_24h: number };
  config_revision: string;
}

export type TaskActionName =
  | 'approve' | 'reject' | 'retry' | 'reparse' | 'correct'
  | 'reconcile' | 'accept_partial' | 'abandon' | 'dismiss' | 'select_files' | 'confirm_retain';

interface IAlert {
  key: string;
  text: string;
  since: number;
  updated_at: number;
}

export interface IParsedResource {
  is_media?: boolean;
  is_ad?: boolean;
  confidence?: number;
  media_type?: string | null;
  title?: string | null;
  year?: number | null;
  season?: number | null;
  episodes?: number[];
  genres?: string[];
  genre_ids?: number[];
  origin_country?: string[];
  resolution?: string | null;
  size?: string | null;
  share_code?: string | null;
  receive_code?: string | null;
  ed2k?: Array<{ name: string; size: number; hash: string; url: string }>;
  reason?: string | null;
  raw_fields?: Record<string, unknown>;
}

export interface ITaskSummary {
  task_id: string;
  state: TaskState;
  source: string | null;
  msg_id: string | null;
  title: string | null;
  error: string | null;
  retries: number;
  created_at: number;
  updated_at: number;
  media_type?: string | null;
  year?: number | null;
  season?: number | null;
  episodes?: number[];
  /** 跨多季合集的（季, 集）；单季为 null。 */
  episode_pairs?: number[][] | null;
  resolution?: string | null;
  size?: string | null;
  poster_path?: string | null;
  backdrop_path?: string | null;
  rating?: number | null;
  save_dir_alias?: string | null;
}

interface ITaskContext {
  task_id: string;
  state: TaskState;
  raw: {
    source: string;
    msg_id: string;
    text: string;
    urls: string[];
    received_at: number;
    extra: Record<string, unknown>;
  };
  parsed: IParsedResource | null;
  decision: 'save' | 'ask' | 'skip' | null;
  save_dir_alias: string | null;
  save_dir_cid: string | null;
  result: Record<string, unknown> | null;
  source_rule: Record<string, unknown>;
  meta: Record<string, Record<string, unknown>>;
  trail: string[];
}

export interface IFileReviewItem {
  id: string;
  name: string;
  folder: string[];
  size: number | null;
  pairs: EpisodePair[];
  review: boolean;
  primary_numbering: boolean;
  /** 清单里的季集可作为勾选时的初始值，而不只是提示。 */
  prefill?: boolean;
}

export interface IFileReview {
  version: number;
  revision: string;
  episodes: boolean;
  can_rename?: boolean;
  files: IFileReviewItem[];
}

export interface ITaskDetail extends ITaskSummary {
  context: ITaskContext;
  task_dir_cid?: string;
  auto_dir?: string | null;
  auto_path?: string | null;
  actions: TaskActionName[];
}

export interface IExtension {
  name: string;
  label: string;
}

export interface IExtensionCatalog {
  providers: Record<string, IExtension[]>; hooks: IExtension[]; events: IExtension[];
  /** 外部扩展导入或实例化失败的记录。 */
  load_errors?: Array<{ source: string; error: string }>;
}
/** 密钥名称 → 显示名与是否已设置（原值不会返回）。 */
export type ISecretStatus = Record<string, { label: string; set: boolean }>;
export interface IConfigResponse {
  revision: string;
  secrets: ISecretStatus;
  rss_urls_set: string[];
  extensions: IExtensionCatalog;
  config: Record<string, unknown>;
  /** 保存目录别名 → 网盘里的真实路径（后台转存时记录，还没记录的别名没有这一项）。 */
  save_dir_paths: Record<string, string>;
  connections: Record<string, IConnection>;
  config_error: string | null;
}

export interface ITransferPartial {
  landed: number;
  expected: number;
  missing: string[];
}
