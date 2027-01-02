import type { IFileReviewItem } from './types';

export type EpisodePair = [number, number];

/** 勾选只填草稿；候选仍可编辑，且必须提交确认。兼容没有 prefill 的旧服务。 */
export function initialFileCoverage(file: Pick<IFileReviewItem, 'pairs' | 'review' | 'prefill'>): string {
  return (file.prefill ?? !file.review) ? formatFileCoverage(file.pairs) : '';
}

const extension = (name: string) => /\.[a-z0-9]+$/i.exec(name)?.[0] ?? '';

export function fileRenameTarget(original: string, value: string): string | undefined {
  const name = value.trim();
  if (!name || name === original) return undefined;
  if (name.startsWith('.') || /[<>:"/\\|?*]/.test(name)
      || [...name].some((char) => char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127)
      || new TextEncoder().encode(name).length > 255) {
    throw new Error('新文件名不能包含路径或特殊符号，且最多 255 字节');
  }
  if (extension(name).toLowerCase() !== extension(original).toLowerCase()) {
    throw new Error(`新文件名请保留原扩展名 ${extension(original)}`);
  }
  return name;
}

/** 仅生成单集或同季连续多集的名称，避免把不连续集数误写成完整范围。 */
export function episodeFileName(title: string, coverage: string, original: string): string {
  const pairs = parseFileCoverage(coverage).sort(([s1, e1], [s2, e2]) => s1 - s2 || e1 - e2);
  const [season, first] = pairs[0];
  const last = pairs.at(-1)![1];
  if (pairs.some(([s, e], i) => s !== season || e !== first + i)) {
    throw new Error('跨季或不连续的集数请手动填写新文件名');
  }
  const label = (n: number) => String(n).padStart(2, '0');
  const safeTitle = title.replace(/[<>:"/\\|?*]/g, ' ').trim().replace(/^\.+/, '').trim() || '剧集';
  const range = first === last ? '' : `-E${label(last)}`;
  const suggestion = `${safeTitle} - S${label(season)}E${label(first)}${range}${extension(original)}`;
  fileRenameTarget(original, suggestion);
  return suggestion;
}

/** S01:1-3,5; S02:1 — per file, with the same limits as the transfer worker. */
export function parseFileCoverage(value: string): EpisodePair[] {
  const pairs: EpisodePair[] = [];
  const seen = new Set<string>();
  for (const part of value.trim().toUpperCase().split(/[;；]/)) {
    const group = /^S?(\d{1,2})\s*[:：]\s*(.+)$/.exec(part.trim());
    if (!group) throw new Error('请写成 S01:1-3,5；S02:1');
    const season = Number(group[1]);
    for (const token of group[2].split(/[,，]/)) {
      const span = /^(\d{1,4})(?:\s*[-–]\s*(\d{1,4}))?$/.exec(token.trim());
      if (!span) throw new Error('集号写法无效，例如 S01:1-3,5');
      const start = Number(span[1]);
      const end = Number(span[2] ?? span[1]);
      if (start < 1 || end < start || end > 5000) throw new Error('集号须为 1–5000，区间不能倒序');
      for (let ep = start; ep <= end; ep++) {
        const key = `${season}/${ep}`;
        if (seen.has(key)) throw new Error('同一个文件内不能重复填写同一集');
        if (pairs.length >= 500) throw new Error('单个文件最多填写 500 集');
        seen.add(key);
        pairs.push([season, ep]);
      }
    }
  }
  return pairs;
}

export function formatFileCoverage(pairs: EpisodePair[]): string {
  const groups = new Map<number, number[]>();
  for (const [s, e] of pairs) {
    const values = groups.get(s) ?? [];
    values.push(e);
    groups.set(s, values);
  }
  return Array.from(groups).sort(([a], [b]) => a - b).map(([season, values]) => {
    const spans: string[] = [];
    const sorted = [...new Set(values)].sort((a, b) => a - b);
    for (let i = 0; i < sorted.length; i++) {
      const start = sorted[i];
      while (sorted[i + 1] === sorted[i] + 1) i++;
      spans.push(start === sorted[i] ? String(start) : `${start}-${sorted[i]}`);
    }
    return `S${String(season).padStart(2, '0')}:${spans.join(',')}`;
  }).join('; ');
}
