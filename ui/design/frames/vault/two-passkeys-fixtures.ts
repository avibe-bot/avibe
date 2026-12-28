// One synthetic vault for vault/two-passkeys and vault/two-passkeys-window: 19 Protected entries, a first
// passkey from before Avibe recorded where one is stored, and a second in 1Password.
import type { VaultRequest, VaultSecret } from '@/context/ApiContext';

import { APPLE_PASSWORDS, type VaultKey } from '../../kit/vault-keys';
import { DESIGN_NOW } from '../../shell/clock';
import { accessRequest, grant, secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const now = new Date(DESIGN_NOW).toISOString();
const daysAgo = (days: number) => new Date(DESIGN_NOW - days * 86_400_000).toISOString();

/** Its name on screen, 「12 月 27 日建的通行密钥」, is this date in the reader's language, never a string. */
const FIRST_CREATED = '2025-12-27T08:00:00Z';

export const first: VaultKey = { id: 'first', createdAt: FIRST_CREATED, last: { kind: 'used', at: now } };
/** The first one, for someone who set the vault up this same day. */
export const firstToday: VaultKey = { ...first, createdAt: now };
export const second: VaultKey = { id: 'second', place: '1Password', createdAt: '2026-01-04T08:00:00Z', last: { kind: 'verified', at: '2026-03-12T08:00:00Z' } };
export const secondJustNow: VaultKey = { ...second, createdAt: now, last: { kind: 'verified', at: now } };
/** Its store did not say. Added the day after the first, so its name reads 「12 月 28 日建的通行密钥」. */
export const secondUnplaced: VaultKey = { ...secondJustNow, place: null, createdAt: new Date(2025, 11, 28, 14, 20).toISOString() };
/** The first one, had it been created that same day: both names then carry the time. */
export const firstSameDay: VaultKey = { ...first, createdAt: new Date(2025, 11, 28, 9, 5).toISOString() };
export const secondInUse: VaultKey = { ...second, last: { kind: 'used', at: now } };
export const firstDead: VaultKey = { ...first, fault: { kind: 'dead', since: now } };
export const firstDrifted: VaultKey = { ...first, fault: { kind: 'drifted', since: now } };
/** What replaced the first one. */
export const replacement: VaultKey = { id: 'third', place: APPLE_PASSWORDS, createdAt: now, last: { kind: 'verified', at: now } };

const PROTECTED = [
  'STRIPE_LIVE_KEY', 'PAYPAL_LIVE_SECRET', 'APP_STORE_CONNECT_KEY', 'BACKUP_ENCRYPTION_KEY', 'BANK_EXPORT_LOGIN',
  'CLOUDFLARE_ADMIN', 'DOMAIN_REGISTRAR', 'EMAIL_LOGIN', 'GOLD_IMAGE_SIGNING', 'HOME_ROUTER_ADMIN', 'INVOICE_PORTAL',
  'KUBE_PROD_ADMIN', 'MONGO_PROD_URI', 'NAS_ADMIN', 'NOTARY_PASSWORD', 'PAYROLL_LOGIN', 'POSTGRES_PROD_URL',
  'SSH_JUMP_HOST', 'TAX_PORTAL_LOGIN',
];
export const PROTECTED_COUNT = PROTECTED.length;

const secrets: VaultSecret[] = [
  ...vaultSecrets.filter((s) => s.protection === 'standard'),
  ...PROTECTED.map((name, index) => (
    vaultSecrets.find((s) => s.name === name)
    ?? secret(name, { protection: 'protected', use_count: index % 4, last_used_at: index % 4 ? daysAgo(index + 1) : null })
  )),
];

export const SECRET_NAME = 'STRIPE_LIVE_KEY';
export const SESSION_TITLE = '月底对账';
export const COMMAND = 'python scripts/settle_payouts.py --month 2026-10';

/** An Agent asks to use a Protected secret: the approval the changed passkey interrupts. */
const request: VaultRequest = {
  ...accessRequest,
  id: 'vrq_payouts',
  secret_name: SECRET_NAME,
  session: { id: 'ses_payouts', title: SESSION_TITLE, label: null, platform: 'avibe', scope_kind: 'project', is_workbench: true },
  card: {
    ...accessRequest.card,
    secret_name: SECRET_NAME,
    secret_names: [SECRET_NAME],
    protected_secret_names: [SECRET_NAME],
    protection: 'protected',
    reason: '核对 10 月的打款和退款',
    command: COMMAND,
    egress: 'api.stripe.com',
    source_selector: { env: [SECRET_NAME] },
    grant_options: [{
      grant_id: 'grt_payouts',
      default_ttl_seconds: 300,
      session_binding_default: true,
      member_count: 1,
      member_snapshot: [SECRET_NAME],
      unlock_material: [{ name: SECRET_NAME, kind: 'static', envelope: { ciphertext: 'c2VhbGVk', nonce: 'bm9uY2U=', wrap_meta: '{}' } }],
    }],
  },
};

/** The vault with nothing waiting. */
export const quiet = vaultFixtures(vaultApi({ secrets, grants: [], requests: [] }));
/** The vault with that request waiting. */
export const asked = vaultFixtures(vaultApi({ secrets, grants: [], requests: [request] }));
/** The same request, answered: the Agent has its five minutes. */
export const answered = vaultFixtures(vaultApi({
  secrets,
  grants: [grant('grt_payouts', { env: [SECRET_NAME] }, [SECRET_NAME], 4 * 60 + 52, { session_id: 'ses_payouts' })],
  requests: [],
}));
