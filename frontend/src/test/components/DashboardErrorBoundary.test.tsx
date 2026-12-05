import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import React from 'react';
import {
  DashboardErrorBoundary,
  sanitizeErrorMessage,
} from '@/components/layout/DashboardErrorBoundary';
import { DashboardSkeleton } from '@/components/layout/DashboardSkeleton';

vi.mock('next/link', () => ({
  default: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: React.ReactNode;
    [key: string]: unknown;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

describe('DashboardErrorBoundary & DashboardSkeleton', () => {
  let consoleErrorSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    consoleErrorSpy.mockRestore();
  });

  it('displays route label, sanitized error message, digest, and dashboard link', () => {
    const reset = vi.fn();
    const err = Object.assign(
      new Error('Failed to load /tmp/finengine/data.parquet\n    at loader.ts:42:10'),
      { digest: 'DIGEST-9021' }
    );

    render(
      <DashboardErrorBoundary
        error={err}
        reset={reset}
        routeLabel="Stress Testing"
      />
    );

    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByTestId('error-route-label')).toHaveTextContent('Stress Testing');
    expect(screen.getByTestId('error-message')).toHaveTextContent(
      'Failed to load [redacted-path]'
    );
    expect(screen.getByTestId('error-message').textContent).not.toContain('loader.ts');
    expect(screen.getByTestId('error-digest')).toHaveTextContent('DIGEST-9021');

    const backLink = screen.getByRole('link', { name: /Back to Dashboard/i });
    expect(backLink).toHaveAttribute('href', '/dashboard');
  });

  it('invokes reset() when clicking Retry View', () => {
    const reset = vi.fn();
    const err = new Error('Network timeout');

    render(
      <DashboardErrorBoundary
        error={err}
        reset={reset}
        routeLabel="Portfolio Optimization"
      />
    );

    fireEvent.click(screen.getByRole('button', { name: /Retry View/i }));
    expect(reset).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('error-digest')).toBeNull();
  });

  it('falls back to a generic sanitized message when error message is empty', () => {
    expect(sanitizeErrorMessage(new Error(''))).toBe(
      'An unexpected error occurred while rendering this view.'
    );
  });

  it('renders DashboardSkeleton with accessible loading attributes and optional label', () => {
    const { rerender } = render(<DashboardSkeleton label="Pairs Trading" />);

    const status = screen.getByRole('status');
    expect(status).toHaveAttribute('aria-busy', 'true');
    expect(status).toHaveAttribute('aria-label', 'Loading Pairs Trading');
    expect(screen.getByTestId('dashboard-skeleton')).toBeInTheDocument();
    expect(screen.getAllByText(/Loading Pairs Trading/i).length).toBeGreaterThanOrEqual(1);

    rerender(<DashboardSkeleton />);
    expect(screen.getByRole('status')).toHaveAttribute(
      'aria-label',
      'Loading dashboard view'
    );
  });
});
