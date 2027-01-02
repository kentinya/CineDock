import { describe, expect, it } from 'vitest';
import { episodeFileName, fileRenameTarget, formatFileCoverage, initialFileCoverage, parseFileCoverage } from './fileSelection';

describe('renaming manually selected files', () => {
  it('uses the edited season and episode and preserves the extension', () => {
    expect(episodeFileName('剧集', 'S01:104', '剧集 - S01E133 [e104].MP4')).toBe('剧集 - S01E104.MP4');
    expect(episodeFileName('剧:集', 'S02:1-4', '原名.mkv')).toBe('剧 集 - S02E01-E04.mkv');
  });

  it('does not turn separated episodes or multiple seasons into a continuous range', () => {
    expect(() => episodeFileName('剧集', 'S01:1,3', '原名.mkv')).toThrow('不连续');
    expect(() => episodeFileName('剧集', 'S01:1;S02:1', '原名.mkv')).toThrow('跨季');
  });

  it('keeps renaming opt-in and rejects paths and extension changes', () => {
    expect(fileRenameTarget('原名.mp4', '  ')).toBeUndefined();
    expect(fileRenameTarget('原名.mp4', '原名.mp4')).toBeUndefined();
    expect(fileRenameTarget('原名.mp4', ' 新名.mp4 ')).toBe('新名.mp4');
    for (const name of ['../新名.mp4', '新目录\\新名.mp4', '不同扩展名.mkv', '剧'.repeat(85) + '.mp4']) {
      expect(() => fileRenameTarget('原名.mp4', name)).toThrow();
    }
  });
});

describe('coverage on file selection', () => {
  it('fills the suggested primary number or inferred episode even when review is required', () => {
    expect(initialFileCoverage({ pairs: [[1, 133]], review: true, prefill: true })).toBe('S01:133');
    expect(initialFileCoverage({ pairs: [[2, 5]], review: true, prefill: true })).toBe('S02:5');
  });

  it('keeps complete bundles together and leaves partial or missing evidence blank', () => {
    const pairs = parseFileCoverage('S02:1-4');
    expect(initialFileCoverage({ pairs, review: false, prefill: true })).toBe('S02:1-4');
    expect(initialFileCoverage({ pairs: [[2, 1]], review: true, prefill: false })).toBe('');
    expect(initialFileCoverage({ pairs: [], review: false, prefill: false })).toBe('');
  });

  it('preserves the old behavior for catalogs without the prefill flag', () => {
    expect(initialFileCoverage({ pairs: [[1, 1]], review: false })).toBe('S01:1');
    expect(initialFileCoverage({ pairs: [[1, 1]], review: true })).toBe('');
  });
});

describe('manual file coverage', () => {
  it('round trips an entire multi-episode file and specials', () => {
    const pairs = parseFileCoverage('S00:1；S01:1-78; S02:12,14-15');
    expect(pairs).toHaveLength(82);
    expect(formatFileCoverage(pairs)).toBe('S00:1; S01:1-78; S02:12,14-15');
  });

  it.each(['', 'S01:0', 'S01:4-1', 'S01:1,1', 'S01:1-501', 'S01:5001', 'S100:1', 'E01'])(
    'rejects invalid coverage %j', (input) => {
      expect(() => parseFileCoverage(input)).toThrow();
    },
  );
});
