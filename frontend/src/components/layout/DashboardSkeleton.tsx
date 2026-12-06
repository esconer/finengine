import React from 'react';

export interface DashboardSkeletonProps {
  label?: string;
}

export function DashboardSkeleton({ label }: DashboardSkeletonProps) {
  const ariaLabel = label ? `Loading ${label}` : 'Loading dashboard view';

  return (
    <div
      role="status"
      aria-busy="true"
      aria-label={ariaLabel}
      data-testid="dashboard-skeleton"
      className="space-y-6 py-2 animate-pulse"
    >
      {/* Header skeleton */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-2">
          <div className="h-6 w-56 rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-3.5 w-80 max-w-full rounded bg-slate-200/70 dark:bg-slate-800/70" />
        </div>
        {label ? (
          <span className="rounded border border-slate-200 dark:border-slate-800 bg-slate-100 dark:bg-slate-900 px-2.5 py-1 font-mono text-[11px] uppercase tracking-wider text-slate-600 dark:text-slate-400">
            Loading {label}…
          </span>
        ) : (
          <div className="h-7 w-28 rounded bg-slate-200 dark:bg-slate-800" />
        )}
      </div>

      {/* KPI row skeleton */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        {[0, 1, 2, 3].map((idx) => (
          <div
            key={idx}
            className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/90 p-4 space-y-2.5"
          >
            <div className="h-3 w-20 rounded bg-slate-200 dark:bg-slate-800" />
            <div className="h-6 w-28 rounded bg-slate-200/90 dark:bg-slate-800/90" />
            <div className="h-2.5 w-16 rounded bg-slate-200/60 dark:bg-slate-800/60" />
          </div>
        ))}
      </div>

      {/* Primary content panels skeleton */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/90 p-5 space-y-4">
          <div className="h-4 w-40 rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-44 w-full rounded-lg bg-slate-100 dark:bg-slate-950/70 border border-slate-200 dark:border-slate-800/80" />
        </div>
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900/90 p-5 space-y-3">
          <div className="h-4 w-36 rounded bg-slate-200 dark:bg-slate-800" />
          {[0, 1, 2, 3, 4].map((row) => (
            <div
              key={row}
              className="flex items-center justify-between gap-3 rounded bg-slate-100/80 dark:bg-slate-950/60 px-3 py-2.5"
            >
              <div className="h-3 w-24 rounded bg-slate-200 dark:bg-slate-800" />
              <div className="h-3 w-16 rounded bg-slate-200/80 dark:bg-slate-800/80" />
            </div>
          ))}
        </div>
      </div>

      <span className="sr-only">{ariaLabel}</span>
    </div>
  );
}

export default DashboardSkeleton;
