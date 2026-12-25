// 监听来源：识别测试和识别规则
// AI 起草的内容只返回草案与改动清单，写入仍走带版本号的 configApi.saveSections，由用户确认。
import type { ParseRuleField } from '@/lib/status';
import type { IParsedResource } from '@/lib/types';
import { get, post, query } from './request';

export interface IConfidence {
  score: number;
  checks?: Record<string, boolean>;
  caps?: string[];
  /** 非影视消息只有这一项。 */
  note?: string;
}

/** 识别测试：与真实管线一致的解析、置信度与决策。 */
export interface ITestParseResp {
  parsed: IParsedResource | null;
  decision: string;
  confidence: IConfidence | null;
  trail: string[];
}

export interface IParseRulesPreview {
  /** 去掉留空字段后的规则。 */
  rules: Partial<Record<ParseRuleField, string>>;
  /** 每条样例按规则识别的结果；from_rules 是来源规则匹配到的字段，其余来自通用规则。 */
  results: Array<{
    preview: string; title: string | null; year: number | null; season: number | null; episodes: number[];
    resolution: string | null; size: string | null; media_type: string | null; from_rules: ParseRuleField[];
  }>;
  /** AI 起草时写的提醒。 */
  notes?: string[];
}

export interface ISourceMessages {
  messages: Array<{ text: string; urls: string[]; msg_id?: string; source?: string; date?: string | null }>;
  /** telegram：主进程实时读取；history：读取失败，用的是这个来源已经收到的消息（problem 是原因）。 */
  origin: 'telegram' | 'history';
  problem: string | null;
}

export const sourceApi = {
  /** draft：来源卡片上还没保存的设置（sources[] 的一项），省略时按已保存的来源规则。 */
  // 这些接口会触发 Telegram 读取或 AI 起草/试解析，可能较慢，统一给 120s。
  testParse: (text: string, urls: string[], source?: string, draft?: Record<string, unknown>) =>
    post<ITestParseResp>('sources/test-parse', { text, urls, source, draft }, 120_000),
  messages: (bot: string, limit = 10, randomize = false, beforeId = 0) =>
    get<ISourceMessages>(`sources/messages${query({ bot, limit, randomize: randomize ? 'true' : undefined,
      before_id: beforeId || undefined })}`, 120_000),
  historyTransfer: (bot: string, messages: ISourceMessages['messages']) =>
    post<{ accepted: number; duplicate: number }>('sources/history-transfer', { bot, messages }, 120_000),
  draftParseRules: (bot: string, samples: string[]) =>
    post<IParseRulesPreview>('sources/parse-rules/draft', { bot, samples }, 120_000),
  previewParseRules: (rules: Record<string, string>, samples: string[]) =>
    post<IParseRulesPreview>('sources/parse-rules/preview', { rules, samples }, 120_000),
};
