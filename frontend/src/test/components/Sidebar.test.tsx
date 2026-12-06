import React from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { Sidebar } from '@/components/layout/Sidebar';
import { useUIStore } from '@/lib/store';

vi.mock('next/navigation', () => ({
  usePathname: () => '/dashboard',
}));

describe('Sidebar Component', () => {
  beforeEach(() => {
    useUIStore.setState({ experienceMode: 'simple' });
  });

  it('renders focused Simple mode workspaces first and unlocks Pro Quant Lab on click', () => {
    render(<Sidebar />);

    // Core Simple-mode workspaces are visible immediately
    expect(screen.getByText('Summary')).toBeDefined();
    expect(screen.getByText('Equity Research')).toBeDefined();
    expect(screen.getByText('Stress Testing')).toBeDefined();
    expect(screen.getByText('Unlock Pro Quant Lab')).toBeDefined();

    // Pro Quant Lab routes are hidden until unlocked
    expect(screen.queryByText('Forecast Risk')).toBeNull();

    // Clicking Unlock Pro Quant Lab reveals full Pro routes
    fireEvent.click(screen.getByTestId('sidebar-unlock-pro'));
    expect(screen.getByText('Screener Studio')).toBeDefined();
    expect(screen.getByText('Realized Risk')).toBeDefined();
    expect(screen.getByText('Forecast Risk')).toBeDefined();
  });
});
