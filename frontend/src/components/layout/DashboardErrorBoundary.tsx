'use client';

import React, { useEffect } from 'react';
import Link from 'next/link';
import { AlertTriangle, ArrowLeft, RefreshCw } from 'lucide-react';

export interface DashboardErrorBoundaryProps {
  error: Error & { digest?: string };
  reset: () => void;
  routeLabel?: string;
}

const DEFAULT_ERROR_MESSAGE =
  'An unexpected error occurred while rendering this view.';
const MAX_ERROR_MESSAGE_LENGTH = 240;

/**
 * Sanitize error messages before displaying them in the UI:
 * - Drops multiline stack traces
 * - Redacts local filesystem paths
 * - Normalizes whitespace and caps length
 */
export function sanitizeErrorMessage(error: unknown): string {
  const raw =
    error instanceof Error
      ? error.message
      : typeof error === 'object' &&
          error !== null &&
          'message' in error &&
          typeof (error as { message?: unknown }).message === 'string'
        ? (error as { message: string }).message
        : '';

  if (!raw) {
    return DEFAULT_ERROR_MESSAGE;
  }

  const firstLine = raw.split(/\r?\n/)[0] ?? '';
  const withoutStack = firstLine.replace(/\s+at\s+.*$/, '');
  const redacted = withoutStack
    .replace(/(?:[A-Za-z]:\\|\/(?:Users|home|tmp|var|opt|working_dir|app|srv)\/)[^\s:'"()]+/g, '[redacted-path]')
    .replace(/\s+/g, ' ')
    .trim();

  if (!redacted) {
    return DEFAULT_ERROR_MESSAGE;
  }

  if (redacted.length > MAX_ERROR_MESSAGE_LENGTH) {
    return `${redacted.slice(0, MAX_ERROR_MESSAGE_LENGTH - 1)}…`;
  }

  return redacted;
}

export function DashboardErrorBoundary({
  error,
  reset,
  routeLabel = 'Dashboard',
}: DashboardErrorBoundaryProps) {
  useEffect(() => {
    console.error(`[DashboardErrorBoundary:${routeLabel}]`, error);
  }, [error, routeLabel]);

  const sanitizedMessage = sanitizeErrorMessage(error);
  const digest =
    typeof error?.digest === 'string' && error.digest.trim().length > 0
      ? error.digest.trim()
      : null;

  return (
    <div
      role="alert"
      data-testid="dashboard-error-boundary"
      className="mx-auto my-8 max-w-2xl rounded-xl border border-red-200 dark:border-red-900/60 bg-white dark:bg-slate-900 p-6 shadow-lg"
    >
      <div className="flex items-start gap-4">
        <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-red-200 dark:border-red-800/70 bg-red-50 dark:bg-red-950/60 text-red-600 dark:text-red-400">
          <AlertTriangle className="h-5 w-5" aria-hidden="true" />
        </div>

        <div className="min-w-0 flex-1 space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <span
              data-testid="error-route-label"
              className="inline-flex items-center rounded border border-slate-200 dark:border-slate-700 bg-slate-100 dark:bg-slate-950 px-2 py-0.5 font-mono text-[11px] font-medium uppercase tracking-wider text-slate-700 dark:text-slate-300"
            >
              {routeLabel}
            </span>
            <span className="font-mono text-[11px] text-red-600 dark:text-red-400">
              View Fault
            </span>
          </div>

          <h2 className="text-base font-semibold text-slate-900 dark:text-white">
            Unable to render {routeLabel}
          </h2>

          <p
            data-testid="error-message"
            className="rounded-lg border border-red-200 dark:border-slate-800 bg-red-50/60 dark:bg-slate-950/80 px-3 py-2.5 font-mono text-xs text-red-700 dark:text-red-300 break-words"
          >
            {sanitizedMessage}
          </p>

          {digest && (
            <p
              data-testid="error-digest"
              className="font-mono text-[11px] text-slate-500"
            >
              Digest: <span className="text-slate-700 dark:text-slate-300">{digest}</span>
            </p>
          )}

          <div className="flex flex-wrap items-center gap-3 pt-2">
            <button
              type="button"
              onClick={() => reset()}
              className="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-4 py-2 text-xs font-medium text-white transition hover:bg-blue-500 focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Retry View</span>
            </button>

            <Link
              href="/dashboard"
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 dark:border-slate-700 bg-slate-100 dark:bg-slate-800 px-4 py-2 text-xs font-medium text-slate-800 dark:text-slate-200 transition hover:bg-slate-200 dark:hover:bg-slate-700 focus:outline-none focus:ring-2 focus:ring-slate-500"
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              <span>Back to Dashboard</span>
            </Link>
          </div>
        </div>
      </div>
    </div>
  );
}

export default DashboardErrorBoundary;
