import { describe, it, expect } from 'vitest';
import { escapeCsvCell } from '@/lib/utils';

describe('escapeCsvCell (CSV injection + quoting — 04-B6/04-B5)', () => {
  it('prefixes formula-trigger characters with a single quote', () => {
    expect(escapeCsvCell("=cmd|'/c calc'!A0")).toBe(`"'=cmd|'/c calc'!A0"`);
    expect(escapeCsvCell("+cmd|'/c calc'!A0")).toBe(`"'+cmd|'/c calc'!A0"`);
    expect(escapeCsvCell('-2+3')).toBe(`"'-2+3"`);
    expect(escapeCsvCell('@SUM(A1)')).toBe(`"'@SUM(A1)"`);
    expect(escapeCsvCell('\r=cmd')).toBe(`"'\r=cmd"`);
    expect(escapeCsvCell('\tx')).toBe(`"'\tx"`);
  });

  it('preserves plain finite numeric values without a leading quote', () => {
    expect(escapeCsvCell('+1')).toBe('"+1"');
    expect(escapeCsvCell('-1')).toBe('"-1"');
    expect(escapeCsvCell(-12.34)).toBe('"-12.34"');
  });

  it('preserves valid signed and unsigned scientific notation without a leading quote', () => {
    expect(escapeCsvCell('-5e-324')).toBe('"-5e-324"');
    expect(escapeCsvCell('-1e-7')).toBe('"-1e-7"');
    expect(escapeCsvCell('-1e+21')).toBe('"-1e+21"');
    expect(escapeCsvCell('+1.5E-4')).toBe('"+1.5E-4"');
    expect(escapeCsvCell('1e-7')).toBe('"1e-7"');
  });

  it('still escapes malformed scientific notation strings', () => {
    expect(escapeCsvCell('-1e')).toBe(`"'-1e"`);
    expect(escapeCsvCell('-1e+')).toBe(`"'-1e+"`);
    expect(escapeCsvCell('-1e+2+3')).toBe(`"'-1e+2+3"`);
  });

  it('prefixes full-width Unicode formula-trigger characters with a single quote', () => {
    expect(escapeCsvCell('＝SUM(A1)')).toBe(`"'＝SUM(A1)"`);
    expect(escapeCsvCell('＋1')).toBe(`"'＋1"`);
    expect(escapeCsvCell('－1')).toBe(`"'－1"`);
    expect(escapeCsvCell('＠cmd')).toBe(`"'＠cmd"`);
    expect(escapeCsvCell(' ＝SUM(A1)')).toBe(`"' ＝SUM(A1)"`);
  });

  it('always quotes and doubles embedded quotes', () => {
    expect(escapeCsvCell('say "hi"')).toBe('"say ""hi"""');
  });

  it('keeps commas and newlines inside quotes', () => {
    expect(escapeCsvCell('a,b')).toBe('"a,b"');
    expect(escapeCsvCell('line1\nline2')).toBe('"line1\nline2"');
  });

  it('renders null/undefined as empty cell; passes plain text/numbers through', () => {
    expect(escapeCsvCell(null)).toBe('""');
    expect(escapeCsvCell(undefined)).toBe('""');
    expect(escapeCsvCell('INFY.NS')).toBe('"INFY.NS"');
    expect(escapeCsvCell(42)).toBe('"42"');
  });
});
