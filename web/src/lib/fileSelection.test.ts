import { describe, expect, it } from 'vitest';
import { formatFileCoverage, parseFileCoverage } from './fileSelection';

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
