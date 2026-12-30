#!/usr/bin/env node
/**
 * Headless Playwright E2E smoke test for FinEngine frontend routes.
 *
 * Environment variables:
 *   BASE_URL  Frontend origin (default: http://127.0.0.1:3000)
 *   API_URL   Backend API origin (default: http://127.0.0.1:8000)
 */

import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { chromium } = require('playwright');

const BASE_URL = (process.env.BASE_URL || 'http://127.0.0.1:3000').replace(/\/+$/, '');
const API_URL = (process.env.API_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
const NAV_TIMEOUT_MS = Number.parseInt(process.env.E2E_TIMEOUT_MS || '30000', 10);

const ROUTES = [
  '/dashboard',
  '/portfolio/manage',
  '/dashboard/mutual-funds',
  '/dashboard/alerts',
  '/dashboard/concentration',
  '/dashboard/risk-studio',
  '/dashboard/settings',
];

const FORBIDDEN_TOKEN_PATTERNS = [
  { label: 'NaN', regex: /\bNaN\b/ },
  { label: 'Infinity', regex: /\bInfinity\b/ },
  { label: '[object Object]', regex: /\[object Object\]/ },
  { label: 'N/A [N/A]', regex: /N\/A \[N\/A\]/ },
  { label: 'Untitled filing', regex: /Untitled filing/i },
];

async function run() {
  process.stdout.write(`[e2e_smoke] BASE_URL=${BASE_URL} API_URL=${API_URL}\n`);

  const browser = await chromium.launch({ headless: true });
  const results = [];
  let hasFailure = false;

  try {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 900 },
    });

    for (const route of ROUTES) {
      const page = await context.newPage();
      const serverErrors = [];
      const pageErrors = [];

      page.on('response', (response) => {
        if (response.status() >= 500) {
          serverErrors.push(`${response.status()} ${response.url()}`);
        }
      });

      page.on('pageerror', (error) => {
        pageErrors.push(error?.message || String(error));
      });

      const url = `${BASE_URL}${route}`;
      let navError = null;
      let badTokens = [];
      let overflow = 0;

      try {
        await page.goto(url, { waitUntil: 'networkidle', timeout: NAV_TIMEOUT_MS });
        await page.waitForTimeout(500);

        const bodyText = await page.evaluate(() => document.body?.innerText || '');
        for (const { label, regex } of FORBIDDEN_TOKEN_PATTERNS) {
          if (regex.test(bodyText)) {
            badTokens.push(label);
          }
        }

        overflow = await page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth
        );
      } catch (error) {
        navError = error?.message || String(error);
      } finally {
        await page.close();
      }

      const routeFailures = [];
      if (navError) routeFailures.push(`nav_error=${navError}`);
      if (serverErrors.length > 0) routeFailures.push(`5xx=[${serverErrors.join('; ')}]`);
      if (pageErrors.length > 0) routeFailures.push(`pageerror=[${pageErrors.join('; ')}]`);
      if (badTokens.length > 0) routeFailures.push(`bad_tokens=[${badTokens.join(', ')}]`);
      if (overflow > 0) routeFailures.push(`ovf=${overflow}px`);

      const passed = routeFailures.length === 0;
      if (!passed) hasFailure = true;

      results.push({ route, passed, overflow, routeFailures });
      process.stdout.write(
        `[e2e_smoke] ${passed ? 'PASS' : 'FAIL'} ${route} (ovf=${overflow}px)` +
          (passed ? '' : ` — ${routeFailures.join(' | ')}`) +
          '\n'
      );
    }

    await context.close();
  } finally {
    await browser.close();
  }

  const passedCount = results.filter((r) => r.passed).length;
  process.stdout.write(`[e2e_smoke] Summary: ${passedCount}/${results.length} routes passed.\n`);

  if (hasFailure) {
    process.exitCode = 1;
  }
}

run().catch((error) => {
  console.error('[e2e_smoke] Fatal error:', error);
  process.exit(1);
});
