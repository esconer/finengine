/**
 * Playwright E2E smoke suite for FinEngine institutional terminal routes.
 *
 * Designed to execute cleanly under `@playwright/test` in CI/E2E runners while
 * also passing strict `tsc --noEmit` when `@playwright/test` is not installed
 * in minimal local dev environments.
 */

// @ts-ignore -- optional peer dependency installed when running Playwright E2E
import { test, expect } from '@playwright/test';

interface SmokeLocator {
  first(): SmokeLocator;
  click(): Promise<void>;
  isVisible(): Promise<boolean>;
}

interface SmokePage {
  goto(url: string, options?: { waitUntil?: 'load' | 'domcontentloaded' | 'networkidle' }): Promise<unknown>;
  locator(selector: string): SmokeLocator;
  getByRole(role: string, options?: { name?: string | RegExp }): SmokeLocator;
  getByText(text: string | RegExp): SmokeLocator;
  on(event: 'pageerror', listener: (err: Error) => void): void;
}

const BASE_URL = process.env.E2E_BASE_URL || 'http://127.0.0.1:3000';

const TERMINAL_ROUTES: ReadonlyArray<{ path: string; heading: RegExp }> = [
  { path: '/dashboard/portfolio', heading: /Portfolio & Institutional Ledger/i },
  { path: '/dashboard/equity-research', heading: /Equity Research Terminal/i },
  { path: '/dashboard/macro', heading: /India Macro, FX & FPI Terminal/i },
  { path: '/dashboard/ledger', heading: /Portfolio Ledger/i },
];

test.describe('FinEngine Terminal Smoke Suite', () => {
  for (const route of TERMINAL_ROUTES) {
    test(`renders ${route.path} without uncaught runtime errors`, async ({
      page,
    }: {
      page: SmokePage;
    }) => {
      const pageErrors: string[] = [];
      page.on('pageerror', (err: Error) => {
        pageErrors.push(err.message);
      });

      await page.goto(`${BASE_URL}${route.path}`, { waitUntil: 'domcontentloaded' });
      await expect(page.getByRole('heading', { name: route.heading }).first()).toBeVisible();
      expect(pageErrors).toEqual([]);
    });
  }

  test('portfolio toolbar exposes tax report, CSV import, corporate action, and export controls', async ({
    page,
  }: {
    page: SmokePage;
  }) => {
    await page.goto(`${BASE_URL}/dashboard/portfolio`, { waitUntil: 'domcontentloaded' });

    await expect(page.locator('[data-testid="open-tax-report-btn"]')).toBeVisible();
    await expect(page.locator('[data-testid="open-import-csv-btn"]')).toBeVisible();
    await expect(page.locator('[data-testid="open-corporate-action-btn"]')).toBeVisible();
    await expect(page.locator('[data-testid="export-portfolio-csv-btn"]')).toBeVisible();
    await expect(page.locator('[data-testid="export-portfolio-xls-btn"]')).toBeVisible();
    await expect(page.locator('[data-testid="export-portfolio-pdf-btn"]')).toBeVisible();

    await page.locator('[data-testid="open-corporate-action-btn"]').click();
    await expect(
      page.getByText(/Apply Corporate Action \(Split \/ Bonus \/ Demerger\)/i)
    ).toBeVisible();
  });

  test('equity research and macro pages expose tear-sheet and CSV export actions', async ({
    page,
  }: {
    page: SmokePage;
  }) => {
    await page.goto(`${BASE_URL}/dashboard/equity-research`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('button', { name: /Export PDF Tear-Sheet/i })).toBeVisible();
    await expect(page.getByRole('button', { name: /Export Financials/i }).first()).toBeVisible();

    await page.goto(`${BASE_URL}/dashboard/macro`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('button', { name: /Export Macro CSV/i })).toBeVisible();
    await expect(page.getByRole('button', { name: /Export PDF Brief/i })).toBeVisible();
  });
});
