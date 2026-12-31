import type { IFileReviewItem } from './types';

export type EpisodePair = [number, number];

/** 勾选只填草稿；候选仍可编辑，且必须提交确认。兼容没有 prefill 的旧服务。 */
export function initialFileCoverage(file: Pick<IFileReviewItem, 'pairs' | 'review' | 'prefill'>): string {
  return (file.prefill ?? !file.review) ? formatFileCoverage(file.pairs) : '';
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
