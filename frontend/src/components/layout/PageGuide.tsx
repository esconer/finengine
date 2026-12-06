'use client';

/**
 * Sleek, collapsible "How this page works" disclosure strip mounted in DashboardLayout.
 * Collapsed by default so it never bloats vertical layout or disturbs page tests,
 * expanding in 1 click to reveal summary, 3 concrete steps, Indian context, and Full Guide link.
 */

import React, { useEffect, useState } from 'react';
import { usePathname } from 'next/navigation';
import { BookOpen, ChevronDown, ChevronUp, Sparkles } from 'lucide-react';
import { getPageGuide } from '@/lib/pageGuides';
import { openFeatureGuide } from './FeatureGuideDrawer';
import { cn } from '@/lib/utils';

export function PageGuide({ className }: { className?: string }) {
  const pathname = usePathname();
  const [expanded, setExpanded] = useState(false);
  const guide = getPageGuide(pathname);

  // Reset collapsed state when navigating between routes
  useEffect(() => {
    setExpanded(false);
  }, [pathname]);

  if (!guide) return null;

  return (
    <section
      aria-label="How this page works"
      data-testid="page-guide-strip"
      className={cn(
        'mb-4 rounded-xl border border-slate-200/90 dark:border-slate-800 bg-white/90 dark:bg-slate-900/70 transition-colors',
        className
      )}
    >
      <div className="flex items-center justify-between gap-3 px-3.5 py-2">
        <button
          type="button"
          onClick={() => setExpanded((prev) => !prev)}
          aria-expanded={expanded}
          data-testid="page-guide-toggle"
          className="flex items-center gap-2 min-w-0 flex-1 text-left text-xs text-slate-700 dark:text-slate-300 hover:text-slate-950 dark:hover:text-white transition-colors"
        >
          <BookOpen className="w-3.5 h-3.5 text-blue-600 dark:text-blue-400 shrink-0" />
          <span className="font-semibold shrink-0">How this page works</span>
          <span className="hidden sm:inline text-slate-400 dark:text-slate-600">·</span>
          <span className="hidden sm:inline truncate text-slate-500 dark:text-slate-400">
            {guide.summary}
          </span>
          {expanded ? (
            <ChevronUp className="w-3.5 h-3.5 text-slate-400 shrink-0 ml-auto" />
          ) : (
            <ChevronDown className="w-3.5 h-3.5 text-slate-400 shrink-0 ml-auto" />
          )}
        </button>

        <button
          type="button"
          onClick={() => openFeatureGuide('this-page')}
          data-testid="page-guide-open-drawer"
          aria-label="Open full FinEngine User Guide"
          className="shrink-0 inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-[11px] font-medium text-blue-700 dark:text-blue-300 bg-blue-50 dark:bg-blue-950/50 hover:bg-blue-100 dark:hover:bg-blue-900/60 border border-blue-200/70 dark:border-blue-800/60 transition-colors"
        >
          <span>? Full Guide</span>
        </button>
      </div>

      {expanded && (
        <div
          data-testid="page-guide-content"
          className="px-4 pb-3.5 pt-2.5 border-t border-slate-100 dark:border-slate-800/80 space-y-3 text-xs"
        >
          <p className="text-slate-600 dark:text-slate-300 leading-relaxed">
            {guide.summary}
          </p>

          <ol className="grid grid-cols-1 md:grid-cols-3 gap-2.5">
            {guide.steps.map((step, idx) => (
              <li
                key={idx}
                className="flex items-start gap-2 rounded-lg bg-slate-50 dark:bg-slate-950/60 border border-slate-200/70 dark:border-slate-800 p-2.5 text-slate-700 dark:text-slate-300"
              >
                <span className="flex items-center justify-center w-4 h-4 rounded-full bg-blue-600 text-white text-[10px] font-semibold shrink-0 mt-0.5">
                  {idx + 1}
                </span>
                <span className="leading-snug">{step}</span>
              </li>
            ))}
          </ol>

          <div className="flex flex-wrap items-center gap-2 pt-0.5">
            <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-amber-50 dark:bg-amber-950/40 border border-amber-200/80 dark:border-amber-800/50 text-[11px] text-amber-900 dark:text-amber-200">
              <strong className="font-semibold">India:</strong> {guide.indianContext}
            </span>
            <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full bg-indigo-50 dark:bg-indigo-950/40 border border-indigo-200/80 dark:border-indigo-800/50 text-[11px] text-indigo-900 dark:text-indigo-200">
              <Sparkles className="w-3 h-3 shrink-0" />
              <span>{guide.simpleVsPro}</span>
            </span>
          </div>
        </div>
      )}
    </section>
  );
}

export default PageGuide;
