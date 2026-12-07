import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import React from 'react';
import { escapeCsvCell } from '@/lib/exportCsv';
import { escapeCsvCell as utilsEscapeCsvCell } from '@/lib/utils';
import { MetricCard } from '@/components/ui/MetricCard';

describe('escapeCsvCell numeric preservation & formula-injection neutralization', () => {
  it('keeps plain finite numbers and plain numeric strings unprefixed', () => {
    expect(escapeCsvCell(-12.34)).toBe('"-12.34"');
    expect(escapeCsvCell('-12.34')).toBe('"-12.34"');
    expect(escapeCsvCell(0)).toBe('"0"');
    expect(escapeCsvCell(42.5)).toBe('"42.5"');
    expect(escapeCsvCell(-0.05)).toBe('"-0.05"');
    expect(escapeCsvCell('+42.5')).toBe('"+42.5"');
    expect(escapeCsvCell('-.5')).toBe('"-.5"');
  });

  it('neutralizes formula-injection strings with a leading single quote', () => {
    expect(escapeCsvCell('-2+3')).toBe('"\'-2+3"');
    expect(escapeCsvCell('=SUM(A1)')).toBe('"\'=SUM(A1)"');
    expect(escapeCsvCell("+cmd|'/c calc'!A0")).toBe(`"'+cmd|'/c calc'!A0"`);
    expect(escapeCsvCell("-cmd|'/c calc'!A0")).toBe(`"'-cmd|'/c calc'!A0"`);
    expect(escapeCsvCell('@SUM(A1)')).toBe('"\'@SUM(A1)"');
    expect(escapeCsvCell('\n=1')).toBe('"\'\n=1"');
    expect(escapeCsvCell('\r=1')).toBe('"\'\r=1"');
    expect(escapeCsvCell('\t=1')).toBe('"\'\t=1"');
    expect(escapeCsvCell('  =cmd')).toBe('"\'  =cmd"');
    expect(escapeCsvCell('  -12.34')).toBe('"\'  -12.34"');
  });

  it('re-exports the exact same escapeCsvCell function from utils.ts', () => {
    expect(utilsEscapeCsvCell).toBe(escapeCsvCell);
  });
});

describe('MetricCard changeType override', () => {
  it('respects explicit changeType="positive" on a negative change (e.g. lower risk/drawdown)', () => {
    render(<MetricCard title="Volatility" value={14.2} change={-2.5} changeType="positive" />);
    const chip = screen.getByText('-2.50%');
    expect(chip).toHaveClass('text-green-600', 'dark:text-green-400', 'bg-green-100');
  });

  it('respects explicit changeType="negative" on a positive change (e.g. higher expense/risk)', () => {
    render(<MetricCard title="Max Drawdown" value={18.0} change={3.4} changeType="negative" />);
    const chip = screen.getByText('+3.40%');
    expect(chip).toHaveClass('text-red-600', 'dark:text-red-400', 'bg-red-100');
  });

  it('respects explicit changeType="neutral" on a non-zero change', () => {
    render(<MetricCard title="Beta" value={1.05} change={1.2} changeType="neutral" />);
    const chip = screen.getByText('+1.20%');
    expect(chip).toHaveClass('text-gray-600', 'dark:text-gray-400', 'bg-gray-100');
  });

  it('falls back to sign polarity when changeType is omitted', () => {
    const { rerender } = render(<MetricCard title="Return" value={100} change={2.5} />);
    expect(screen.getByText('+2.50%')).toHaveClass('text-green-600', 'dark:text-green-400');

    rerender(<MetricCard title="Return" value={100} change={-2.5} />);
    expect(screen.getByText('-2.50%')).toHaveClass('text-red-600', 'dark:text-red-400');

    rerender(<MetricCard title="Return" value={100} change={0} />);
    expect(screen.getByText('+0.00%')).toHaveClass('text-gray-600', 'dark:text-gray-400');
  });
});
