import { readFile, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import {
  expect,
  type APIRequestContext,
  type APIResponse,
  type FrameLocator,
  type Locator,
  type Page,
  type Response,
} from '@playwright/test';
import {
  PE_SYMPTOM_CHECK,
  REGULATORY_NOTICE,
  REPLAY_BADGE,
  SYNTHETIC_BADGE,
} from '../../apps/shared/clinical-strings';

function serviceUrl(name: string, fallback: string): string {
  const url = new URL(process.env[name] ?? fallback);
  if (!['http:', 'https:'].includes(url.protocol)) throw new Error(`Invalid ${name} protocol`);
  return url.href.replace(/\/$/, '');
}

export const env = {
  viewerUrl: serviceUrl('VIEWER_URL', 'http://localhost:3000'),
  clinicianUrl: serviceUrl('CLINICIAN_URL', 'http://localhost:3100'),
  patientUrl: serviceUrl('PATIENT_URL', 'http://localhost:3200'),
  relayUrl: serviceUrl('RELAY_URL', 'http://127.0.0.1:8100'),
  radAgentUrl: serviceUrl('RAD_AGENT_URL', 'http://127.0.0.1:8110'),
  provAgentUrl: serviceUrl('PROV_AGENT_URL', 'http://127.0.0.1:8120'),
  bridgeUrl: serviceUrl('BRIDGE_URL', 'http://127.0.0.1:8130'),
  patientGatewayUrl: serviceUrl('PATIENT_GATEWAY_URL', 'http://127.0.0.1:8140'),
  asrUrl: serviceUrl('ASR_URL', 'http://127.0.0.1:8150'),
  navigatorUrl: serviceUrl('NAVIGATOR_URL', 'http://127.0.0.1:8160'),
  adaptersUrl: serviceUrl('ADAPTERS_URL', 'http://127.0.0.1:8170'),
  hapiUrl: serviceUrl('HAPI_URL', 'http://127.0.0.1:8888/fhir'),
  demoMode: process.env.AGENT_RUNTIME?.trim() === 'replay' ? 'replay' : process.env.DEMO_MODE,
  radiologistParty: process.env.E2E_RADIOLOGIST_PARTY ?? 'demo-radiologist',
  clinicianParty: process.env.E2E_CLINICIAN_PARTY ?? 'demo-provider',
  lockoutPatientUrl: process.env.E2E_LOCKOUT_PATIENT_URL,
} as const;

export const CASE_A = {
  accession: 'SYN-ACC-A001',
  scenario: 'hero.dvt-pe',
  patientRef: 'Patient/syn-patient-casea',
  dob: '1958-03-14',
  finding: 'Acute right popliteal vein DVT',
  medicationRef: 'MedicationRequest/syn-medreq-enoxaparin',
  stopReason: 'Surgical-site hematoma with hemoglobin drop from 12.4 to 9.1 g/dL',
  clinician: 'Dr. Elena Rostova',
  credential: 'MD',
  emergencyDepartment: 'Lakeside Memorial Emergency Department',
  emergencyAddress: '100 Synthetic Medical Plaza, Chicago, IL 60699',
} as const;

export const SHA256 = /^[a-f0-9]{64}$/;
export const PATIENT_JARGON = /<10\s*ms|OFFLINE-SAFE|ZERO LLM|tel:911|relay|queued|Grade\s*6/i;

export type Envelope = {
  thread_id: string;
  message_id: string;
  type: string;
  in_reply_to?: string;
  idempotency_key: string;
  sender: { role: string; actor_type: 'human' | 'agent' | 'system' };
  visibility: { scope: string };
  signature: { alg: string; kid: string; jws: string };
  body: {
    category?: number;
    accession?: string;
    summary?: string;
    text?: string;
    answered_by?: string;
    context_items?: { fhir_refs?: string[]; imaging_refs?: unknown[] }[];
    imaging_refs?: unknown[];
    selected_option_id?: string;
    item_id?: string;
    code?: string;
    escalated_to_category?: number;
    superseded_category?: number;
    trigger_message_id?: string;
    target_message_id?: string;
    gate_type?: string;
    target_id?: string;
    decision?: string;
    subject_hash?: string;
    note?: string;
    order_key?: string;
    fhir_draft_ref?: string;
    fhir_version_ref?: string;
    rendered_text?: string;
    discloses_result?: boolean;
  };
};

export type AskResult = {
  trigger_id: string;
  answer: string;
  cited_refs: string[];
  hops: number;
  trace_url: string;
  elapsed_ms: number;
  timed_out: boolean;
};

type CaseRun = {
  threadId: string;
  patientPath: string;
  imagingQuestionId: string;
  imagingAnswerId: string;
};

export function bearer(token: string): Record<string, string> {
  return { Authorization: `Bearer ${token}` };
}

export async function json<T>(response: APIResponse | Response, status = 200): Promise<T> {
  expect(response.status(), new URL(response.url()).pathname.replace(/\/link\/[^/]+/, '/link/<token>'))
    .toBe(status);
  return response.json() as Promise<T>;
}

export async function probe(request: APIRequestContext, url: string): Promise<void> {
  const response = await request.get(url, { timeout: 5_000 });
  expect(response.status(), `Readiness at ${url}`).toBe(200);
  await response.dispose();
}

export async function devLogin(request: APIRequestContext, partyId: string): Promise<string> {
  const isRad = partyId === env.radiologistParty || partyId.includes('rad');
  const response = await request.post(`${env.relayUrl}/v1/dev/login`, {
    data: {
      participant_id: partyId,
      role: isRad ? 'radiologist' : 'ordering_provider',
      actor_type: 'human',
      actor_display: isRad ? 'Dr. Marcus Chen' : CASE_A.clinician,
      actor_credential: CASE_A.credential,
    },
  });
  const { token, access_token } = await json<{ token?: string; access_token?: string }>(response);
  const accessToken = token ?? access_token;
  if (!accessToken) throw new Error('Demo sign-in returned no session token');
  return accessToken;
}

export async function activeDemoMode(request: APIRequestContext): Promise<'live' | 'replay'> {
  const reply = await json<{ demo_mode?: 'live' | 'replay'; mode?: 'live' | 'replay' }>(
    await request.get(`${env.relayUrl}/v1/demo/mode`),
  );
  const mode = reply.demo_mode ?? reply.mode;
  if (mode !== 'live' && mode !== 'replay') throw new Error('Unrecognized staging demo mode');
  const expectedMode = process.env.AGENT_RUNTIME?.trim() === 'replay' ? 'replay' : env.demoMode;
  if (expectedMode !== undefined) expect(mode).toBe(expectedMode);
  return mode;
}

export async function expectBanners(page: Page, mode: 'live' | 'replay'): Promise<void> {
  await expect(page.getByText(REGULATORY_NOTICE, { exact: true })).toBeVisible();
  await expect(page.getByText(SYNTHETIC_BADGE, { exact: true })).toBeVisible();
  if (mode === 'replay') await expect(page.getByText(REPLAY_BADGE, { exact: true })).toBeVisible();
}

export async function expectNoPatientJargon(page: Page): Promise<void> {
  expect(await page.locator('body').innerText()).not.toMatch(PATIENT_JARGON);
}

export async function expectDaylight(shell: Locator): Promise<void> {
  await expect(shell).toBeVisible();
  const rgb = await shell.evaluate((element) => {
    const channels = (color: string) => color.match(/[\d.]+/g)!.map(Number);
    const probe = document.createElement('span');
    probe.style.color = 'Canvas';
    element.appendChild(probe);
    const canvas = channels(getComputedStyle(probe).color);
    probe.remove();
    const layers: number[][] = [];
    for (let node: Element | null = element; node; node = node.parentElement) {
      layers.unshift(channels(getComputedStyle(node).backgroundColor));
    }
    return layers.reduce((behind, [r, g, b, alpha = 1]) =>
      [r, g, b].map((value, i) => value * alpha + behind[i] * (1 - alpha)), canvas);
  });
  for (const channel of rgb) expect(channel).toBeGreaterThanOrEqual(230);
}

export function isResponse(response: Response, method: string, path: string): boolean {
  return response.request().method() === method && new URL(response.url()).pathname === path;
}

export function patientPath(url: string): string {
  const { pathname } = new URL(url, env.patientUrl);
  if (!/^\/l\/[A-Za-z0-9_-]+$/.test(pathname)) throw new Error('Expected a patient check-in link');
  return pathname;
}

export function clinicianThreadUrl(threadId: string): string {
  return `${env.clinicianUrl}/?thread_id=${encodeURIComponent(threadId)}`;
}

export async function verifyPatientDob(page: Page, path: string): Promise<Response> {
  const verifyPath = `/p/v1/link/${path.split('/').at(-1)}/verify-dob`;
  const response = page.waitForResponse((reply) => isResponse(reply, 'POST', verifyPath));
  await page.getByLabel(/date of birth/i).fill(CASE_A.dob);
  await page.getByRole('button', { name: /verify|continue/i }).click();
  const verified = await response;
  expect(verified.status(), 'Synthetic patient DOB verification').toBe(200);
  return verified;
}

export async function openSymptomChecklist(page: Page, path: string): Promise<void> {
  await page.goto(env.patientUrl + path);
  await verifyPatientDob(page, path);
  await expect(page.getByText(PE_SYMPTOM_CHECK.prompt, { exact: true })).toBeVisible();
}

type DicomRecord = Record<string, { Value?: string[] }>;

export async function findStudy(request: APIRequestContext, accession: string): Promise<string> {
  const records = await json<DicomRecord[]>(await request.get(`${env.viewerUrl}/dicom-web/studies`, {
    params: { AccessionNumber: accession },
    headers: { Accept: 'application/dicom+json' },
  }));
  expect(records).toHaveLength(1);
  const uid = records[0]['0020000D']?.Value?.[0];
  if (!uid || !/^\d+(?:\.\d+)+$/.test(uid)) throw new Error(`Missing DICOM study UID for ${accession}`);
  return uid;
}

export async function openStudy(page: Page, accession: string, threadId?: string): Promise<string> {
  const uid = await findStudy(page.request, accession);
  const suffix = threadId ? `&thread_id=${encodeURIComponent(threadId)}` : '';
  await page.goto(`${env.viewerUrl}/openpacs?StudyInstanceUIDs=${uid}${suffix}`);
  await expect(page.locator('html')).toHaveAttribute('data-openpacs-study-ready', uid, { timeout: 20_000 });
  return uid;
}

export async function expectPartnerClosed(root: Page | FrameLocator): Promise<Locator> {
  const launcher = root.getByTestId('openpacs-partner-launcher');
  await expect(launcher).toBeVisible();
  await expect(launcher).toHaveAttribute('aria-expanded', 'false');
  await expect(root.getByTestId('openpacs-sidebar')).toBeHidden();
  return launcher;
}

export async function openPartnerSidebar(root: Page | FrameLocator, accession?: string): Promise<Locator> {
  const launcher = root.getByTestId('openpacs-partner-launcher');
  const sidebar = root.getByTestId('openpacs-sidebar');
  await expect(launcher).toBeVisible();
  if (!(await sidebar.isVisible())) {
    await expect(launcher).toHaveAttribute('aria-expanded', 'false');
    await launcher.click();
  }
  await expect(launcher).toHaveAttribute('aria-expanded', 'true');
  await expect(sidebar).toBeVisible();
  if (accession) await expect(sidebar).toHaveAttribute('data-accession', accession);
  return sidebar;
}

export async function getMessages(
  request: APIRequestContext,
  token: string,
  threadId: string,
): Promise<Envelope[]> {
  const result = await json<(Envelope | { envelope: Envelope })[] | { messages: (Envelope | { envelope: Envelope })[] }>(
    await request.get(`${env.relayUrl}/v1/threads/${threadId}/messages`, { headers: bearer(token) }),
  );
  const items = Array.isArray(result) ? result : result.messages;
  return items.map((item) => ('envelope' in item ? item.envelope : item));
}

export function expectEd25519(message: Envelope): void {
  expect(message.signature.alg).toBe('EdDSA');
  expect(message.signature.kid).toBeTruthy();
  expect(message.signature.jws).toMatch(/^[\w-]+\.\.[\w-]{86}$/);
  const header = Buffer.from(message.signature.jws.split('.')[0], 'base64url').toString('utf8');
  expect(JSON.parse(header)).toEqual({ alg: 'EdDSA', kid: message.signature.kid });
}

export function actionResponse(page: Page, action: string): Promise<Response> {
  return page.waitForResponse((response) =>
    isResponse(response, 'POST', '/v1/human/actions') &&
    response.request().postDataJSON()?.action === action,
  );
}

function caseArtifact(): string {
  const runDir = process.env.OPENPACS_E2E_RUN_DIR;
  if (!runDir) throw new Error('Missing Playwright run directory');
  return join(runDir, 'case-a.json');
}

export async function saveCase(run: CaseRun): Promise<void> {
  await writeFile(caseArtifact(), JSON.stringify(run), { flag: 'wx', mode: 0o600 });
}

export async function readCase(): Promise<CaseRun> {
  return JSON.parse(await readFile(caseArtifact(), 'utf8')) as CaseRun;
}
