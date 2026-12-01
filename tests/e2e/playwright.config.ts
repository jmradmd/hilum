import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { defineConfig } from '@playwright/test';
import { env } from './helpers';

// Workers and project dependencies share only this run's artifacts.
process.env.OPENPACS_E2E_RUN_DIR ??= mkdtempSync(join(tmpdir(), 'openpacs-e2e-'));

export default defineConfig({
  testDir: '.',
  outputDir: join(process.env.OPENPACS_E2E_RUN_DIR, 'results'),
  timeout: 45_000,
  workers: 1,
  retries: 0,
  use: {
    browserName: 'chromium',
    baseURL: env.viewerUrl,
    viewport: { width: 1600, height: 960 },
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
  },
  projects: [
    { name: 'desktop', testMatch: 'beat1_*.spec.ts' },
    // Independent stage threads; do not interpose them between the shared Case A beats.
    { name: 'agentic-pacs-wire', testMatch: 'beat4_agentic_pacs_and_wire.spec.ts' },
    {
      name: 'chart-dispatch',
      testMatch: 'beat2_*.spec.ts',
      use: { baseURL: env.clinicianUrl },
    },
    {
      name: 'patient-mobile',
      testMatch: 'beat3_*.spec.ts',
      dependencies: ['chart-dispatch'],
      use: {
        baseURL: env.patientUrl,
        viewport: { width: 390, height: 844 },
        isMobile: true,
        hasTouch: true,
      },
    },
    {
      name: 'ehr-readback',
      testMatch: 'beat4_*.spec.ts',
      testIgnore: 'beat4_agentic_pacs_and_wire.spec.ts',
      dependencies: ['patient-mobile'],
      use: { baseURL: env.clinicianUrl },
    },
    {
      name: 'audit',
      testMatch: 'beat5_*.spec.ts',
      dependencies: ['chart-dispatch'],
    },
    {
      name: 'wave2',
      testMatch: 'wave2_*.spec.ts',
      dependencies: ['ehr-readback', 'audit'],
    },
    { name: 'replay-fallback', testMatch: 'replay_fallback.spec.ts' },
  ],
});
