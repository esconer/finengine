/**
 * Dashboard layout - wraps all dashboard pages with the main layout components
 * This layout provides the sidebar navigation, header, and Bloomberg CommandBar for all dashboard routes
 */

import type { Metadata } from 'next';
import { DashboardLayout } from '@/components/layout/DashboardLayout';
import { CommandBar } from '@/components/layout/CommandBar';

export const metadata: Metadata = {
  title: {
    template: '%s | Daisy Risk Engine',
    default: 'Daisy Risk Engine - Portfolio Risk Management',
  },
  description: 'Advanced portfolio risk management and analytics platform',
};

export default function RootDashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <DashboardLayout>
      {children}
      <CommandBar />
    </DashboardLayout>
  );
}