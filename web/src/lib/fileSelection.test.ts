import { describe, expect, it } from 'vitest';
import { formatFileCoverage, initialFileCoverage, parseFileCoverage } from './fileSelection';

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
