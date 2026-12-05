'use client';

import React from 'react';
import { DashboardErrorBoundary } from '@/components/layout/DashboardErrorBoundary';

export default function RouteError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  return (
    <DashboardErrorBoundary
      error={error}
      reset={reset}
      routeLabel="Portfolio Optimization"
    />
  );
}
