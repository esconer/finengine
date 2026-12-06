/**
 * Dashboard layout - wraps all dashboard pages with the main layout components.
 * CommandBar and FeatureGuideDrawer are mounted inside DashboardLayout so
 * routes outside /dashboard (such as /portfolio/manage) share full parity.
 */

import type { Metadata } from 'next';
import { DashboardLayout } from '@/components/layout/DashboardLayout';

export const metadata: Metadata = {
  title: {
    template: '%s | FinEngine',
    default: 'FinEngine — Portfolio Risk & Quant Terminal',
  },
  description:
    'Local-first portfolio risk management, Indian tax ledger, and quantitative analytics platform',
};

export default function RootDashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return <DashboardLayout>{children}</DashboardLayout>;
}