import React from 'react';
import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MetricHelp } from '@/components/ui/MetricHelp';
import { useUIStore } from '@/lib/store';

describe('MetricHelp contextual explainer', () => {
  it('opens plain-English help popover and toggles formula drawer', () => {
    render(<MetricHelp metricKey="sharpe_ratio" reading="1.24 — Strong" />);

    const trigger = screen.getByTestId('metric-help-sharpe_ratio');
    fireEvent.click(trigger);

    expect(screen.getByText(/extra return you earn/i)).toBeTruthy();
    expect(screen.getByText(/1\.24 — Strong/)).toBeTruthy();

    // Formula hidden until requested (Simple-first progressive disclosure)
    expect(screen.queryByText(/Annualized Return − Risk-Free Rate/i)).toBeNull();

    fireEvent.click(screen.getByText(/Show formula & pro details/i));
    expect(screen.getByText(/Annualized Return − Risk-Free Rate/i)).toBeTruthy();
  });

  it('returns null for unknown metric keys', () => {
    const { container } = render(<MetricHelp metricKey="nonexistent_metric" />);
    expect(container.firstChild).toBeNull();
  });
});

describe('UIStore Simple/Pro mode and AnalyticsWindow state', () => {
  beforeEach(() => {
    useUIStore.setState({ experienceMode: 'simple', analyticsWindow: '1Y' });
  });

  it('defaults to simple mode and 1Y window and toggles cleanly', () => {
    expect(useUIStore.getState().experienceMode).toBe('simple');
    expect(useUIStore.getState().analyticsWindow).toBe('1Y');

    useUIStore.getState().toggleExperienceMode();
    expect(useUIStore.getState().experienceMode).toBe('pro');

    useUIStore.getState().setAnalyticsWindow('3Y');
    expect(useUIStore.getState().analyticsWindow).toBe('3Y');
  });
});
