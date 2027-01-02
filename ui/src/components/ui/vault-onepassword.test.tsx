// @vitest-environment jsdom
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Aes256Gcm, CipherSuite, HkdfSha256 } from '@hpke/core';
import { DhkemX25519HkdfSha256 } from '@hpke/dhkem-x25519';

import externalSourceVector from '@/lib/__fixtures__/external_source.json';
import {
  base64ToBytes,
  blindBoxAad,
  bytesFromHex,
  externalSourceConnectBlindBoxContext,
} from '@/lib/vaultCrypto';
import type { VaultSecret } from '@/context/ApiContext';

import { VaultEnvImportDialog } from './vault-env-import-dialog';
import { VaultOnePasswordConnectDialog } from './vault-onepassword-connect';
import { VaultOnePasswordDisconnectDialog } from './vault-onepassword-disconnect-dialog';
import { VaultOnePasswordEntryDialog } from './vault-onepassword-entry-dialog';
import { VaultRequestCard } from './vault-request-card';

const apiMock = {
  createVaultSourceChallenge: vi.fn(),
  connectVaultSource: vi.fn(),
  disconnectVaultSource: vi.fn(),
  openVaultSourceItem: vi.fn(),
  updateVaultSecret: vi.fn(),
  listSkills: vi.fn(),
  getAvaultAuthorization: vi.fn(),
  authorizeAvault: vi.fn(),
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => apiMock,
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: {
      is_instance_owner: true,
      can_manage_instance: true,
      can_use_vault_secrets: true,
    },
  }),
}));

vi.mock('@/lib/useProtectedVault', () => ({
  useProtectedVault: () => ({
    status: 'locked',
    refresh: vi.fn(),
    sealValue: vi.fn(),
    discardAndRefresh: vi.fn(),
    afterCreated: vi.fn(),
  }),
  useVaultSandboxWarm: () => true,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'vaults.onepassword.approvalOriginPrefix') return `1Password · ${opts?.vault} ·`;
      if (opts?.vaults !== undefined) return `${key}:${opts.vaults}:${opts.count ?? ''}`;
      if (opts?.vault !== undefined) return `${key}:${opts.vault}`;
      if (opts?.count !== undefined) return `${key}:${opts.count}`;
      return key;
    },
    i18n: { language: 'en', resolvedLanguage: 'en' },
  }),
  Trans: ({
    i18nKey,
    values,
    components,
  }: {
    i18nKey: string;
    values?: Record<string, unknown>;
    components?: Record<string, React.ReactElement>;
  }) => {
    if (i18nKey === 'vaults.onepassword.approvalOriginPrefix' && components?.vault) {
      return (
        <>1Password · {React.cloneElement(components.vault, undefined, String(values?.vault ?? ''))} ·</>
      );
    }
    if (i18nKey === 'vaults.onepassword.approvalOriginTitle' && components?.title) {
      return <>“{React.cloneElement(components.title, undefined, String(values?.title ?? ''))}”</>;
    }
    return <span>{i18nKey}</span>;
  },
}));

async function openTestBlindBox(box: { enc: string; ct: string }, aad: Uint8Array): Promise<string> {
  const suite = new CipherSuite({
    kem: new DhkemX25519HkdfSha256(),
    kdf: new HkdfSha256(),
    aead: new Aes256Gcm(),
  });
  const enc = new TextEncoder();
  const master = bytesFromHex(externalSourceVector.blind_box.master_key_hex);
  const rawKey = await crypto.subtle.importKey(
    'raw',
    master.buffer.slice(master.byteOffset, master.byteOffset + master.byteLength) as ArrayBuffer,
    'HKDF',
    false,
    ['deriveBits'],
  );
  const ikm = new Uint8Array(
    await crypto.subtle.deriveBits(
      {
        name: 'HKDF',
        hash: 'SHA-256',
        salt: enc.encode('avault:blind-box:receiver-salt:v1'),
        info: enc.encode('avault:blind-box:receiver-x25519:v1'),
      },
      rawKey,
      256,
    ),
  );
  const keypair = await suite.kem.deriveKeyPair(ikm);
  const plain = await suite.open(
    {
      recipientKey: keypair.privateKey,
      enc: base64ToBytes(box.enc),
      info: enc.encode(externalSourceVector.blind_box.hpke_info_utf8),
    },
    base64ToBytes(box.ct),
    aad,
  );
  return new TextDecoder().decode(new Uint8Array(plain));
}

const SAMPLE_OP_SECRET: VaultSecret = {
  name: 'GITHUB_WORK',
  default_field: null,
  fields: [],
  tags: ['work'],
  kind: 'static',
  protection: 'standard',
  signer_kind: null,
  source: 'op-reference',
  onepassword: {
    source_id: '00112233445566778899aabbccddeeff',
    vault_id: 'avibevault0000000000000001',
    vault_title: 'Avibe',
    item_id: 'item0000000000000000000001',
    title: 'GitHub（工作）',
    category: 'Login',
    fields_known: false,
  },
  policy: { allowed_hosts: ['github.com'], always_ask: false },
  last_used_at: null,
  use_count: 0,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
};

describe('VaultOnePasswordConnectDialog (Item 2 client sealing)', () => {
  afterEach(() => {
    cleanup();
  });
  beforeEach(() => {
    vi.clearAllMocks();
    // Isolate native and fallback clipboard paths in tests.
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
    });
    document.execCommand = vi.fn().mockReturnValue(true);
    apiMock.getAvaultAuthorization.mockResolvedValue({ ok: true, required: false });
    apiMock.listSkills.mockResolvedValue({ ok: true, skills: [] });
  });

  it('seals the token in a blind box bound to server challenge, never sends plaintext, and clears input on return', async () => {
    const v = externalSourceVector.blind_box;
    const syntheticToken = 'ops_fake_fixture_not_a_token';
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: true,
      source: {
        source_id: '1'.repeat(32),
        last_look: 1800000000,
        last_code: null,
        vaults: [
          { id: 'v1', title: 'Avibe', state: 'active', content_version: 1, active_items: 4 },
          { id: 'v2', title: '工作', state: 'active', content_version: 1, active_items: 2 },
        ],
      },
    });
    const onConnected = vi.fn();

    render(
      <VaultOnePasswordConnectDialog
        open
        onOpenChange={vi.fn()}
        onConnected={onConnected}
      />,
    );

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    expect(input.type).toBe('password');
    expect(input.getAttribute('autocomplete')).toBe('off');
    expect(input.getAttribute('data-1p-ignore')).toBe('true');
    expect(input.getAttribute('data-lpignore')).toBe('true');
    expect(input.getAttribute('data-bwignore')).toBe('true');

    fireEvent.change(input, { target: { value: syntheticToken } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.connectedStatus')).toBeTruthy();
    });
    expect(screen.getByText('Avibe')).toBeTruthy();
    expect(screen.getByText('工作')).toBeTruthy();
    expect(onConnected).toHaveBeenCalledTimes(1);

    const challengeArg = apiMock.createVaultSourceChallenge.mock.calls[0][0];
    expect(challengeArg.source_id).toMatch(/^[0-9a-f]{32}$/);

    const connectArg = apiMock.connectVaultSource.mock.calls[0][0];
    expect(connectArg.source_id).toBe(challengeArg.source_id);
    expect(connectArg.approval).toEqual({
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    // Plaintext token must never appear anywhere in the outbound payload.
    expect(JSON.stringify(connectArg)).not.toContain(syntheticToken);

    const aad = blindBoxAad(
      externalSourceConnectBlindBoxContext(
        challengeArg.source_id,
        {
          nonce: base64ToBytes(v.context.approval.nonce),
          expiresAtUnix: v.context.approval.expires_at_unix,
        },
        'onepassword',
      ),
    );
    expect(await openTestBlindBox(connectArg.blind_box, aad)).toBe(syntheticToken);
  });

  it('empties the input and shows the refused sentence on token_refused / revoked', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: false,
      code: 'token_refused',
      message: 'refused',
    });

    render(
      <VaultOnePasswordConnectDialog
        open
        onOpenChange={vi.fn()}
        onConnected={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_bad_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.tokenRefused');
    });
    expect(input.value).toBe('');
  });

  it('maps too_large on connect to list_too_large instead of generic connectFailed', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: false,
      code: 'too_large',
    });

    render(<VaultOnePasswordConnectDialog open onOpenChange={vi.fn()} onConnected={vi.fn()} />);

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_fake_too_large' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.errors.list_too_large');
    });
  });

  it.each([
    ['pipe_untrusted', 'vaults.onepassword.errors.pipe_untrusted'],
    ['session_unavailable', 'vaults.onepassword.errors.session_unavailable'],
  ])('maps Windows code %s in connect dialog and opened entry dialog to the same ruled sentence', async (code, expectedKey) => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({ ok: false, code });

    render(<VaultOnePasswordConnectDialog open onOpenChange={vi.fn()} onConnected={vi.fn()} />);

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_fake_windows_code' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain(expectedKey);
    });
    cleanup();

    apiMock.openVaultSourceItem.mockResolvedValue({ ok: false, code });
    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={vi.fn()}
      />,
    );
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain(expectedKey);
    });
  });

  it('keeps the 1Password form while VaultEnvImportDialog closes and resets to .env only on reopen', () => {
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <VaultEnvImportDialog
        open
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('radio', { name: 'vaults.onepassword.sourceOnePassword' }));
    const tokenInput = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(tokenInput, { target: { value: 'ops_fake_closing_draft' } });

    // Trigger close without flipping `open` yet (simulating the close animation window):
    // the dialog must NOT snap back to the `.env` form while closing.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.cancel' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByLabelText('vaults.onepassword.tokenLabel')).toBeTruthy();
    expect(screen.queryByLabelText('vaults.envImport.pasteLabel')).toBeNull();
    // Token input clears on close.
    expect((screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement).value).toBe('');

    // Parent closes the dialog, then reopens it: reopening resets cleanly back to `.env`.
    rerender(
      <VaultEnvImportDialog
        open={false}
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );
    rerender(
      <VaultEnvImportDialog
        open
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText('vaults.onepassword.tokenLabel')).toBeNull();
    expect(screen.getByLabelText('vaults.envImport.pasteLabel')).toBeTruthy();
  });

  it('ends connected when a vault returns state too_large on connect and shows list_too_large on that vault row', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: true,
      source: {
        source_id: '2'.repeat(32),
        last_look: 1800000000,
        last_code: null,
        vaults: [
          { id: 'v1', title: 'Avibe', state: 'active', content_version: 1, active_items: 4 },
          { id: 'v2', title: 'Archive', state: 'too_large', content_version: null, active_items: 0 },
        ],
      },
    });
    const onConnected = vi.fn();

    render(<VaultOnePasswordConnectDialog open onOpenChange={vi.fn()} onConnected={onConnected} />);

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_fake_mixed_too_large' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.connectedStatus')).toBeTruthy();
    });
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Avibe')).toBeTruthy();
    expect(screen.getByText('vaults.onepassword.vaultEntries:4')).toBeTruthy();
    expect(screen.getByText('Archive')).toBeTruthy();
    expect(screen.getByText('vaults.onepassword.errors.list_too_large')).toBeTruthy();
    expect(screen.queryByText('vaults.onepassword.vaultEntries:0')).toBeNull();
  });

  it('empties secret text immediately when .env import closes at step 2 while keeping the list of names shown', () => {
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <VaultEnvImportDialog
        open
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );

    const textarea = screen.getByLabelText('vaults.envImport.pasteLabel') as HTMLTextAreaElement;
    fireEvent.change(textarea, {
      target: { value: 'DATABASE_URL=postgres://user:supersecret@db\nAPI_KEY=sk_live_secret_999' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.envImport.nextReview:2' }));

    expect(screen.getByText('database_url')).toBeTruthy();
    expect(screen.getByText('api_key')).toBeTruthy();

    // Trigger close without flipping `open` yet (simulating the close fade window):
    // variable names stay visible (fails if `setRawText('')` empties the displayed list),
    // while secret text and prefix/suffix value snippets are dropped immediately.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.cancel' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByText('database_url')).toBeTruthy();
    expect(screen.getByText('api_key')).toBeTruthy();
    const dialogText = screen.getByRole('dialog').textContent ?? '';
    expect(dialogText).not.toContain('supersecret');
    expect(dialogText).not.toContain('sk_live');
    expect(dialogText).not.toContain('post');
    // Stepping back confirms rawText was genuinely cleared immediately on close.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.envImport.back' }));
    expect((screen.getByLabelText('vaults.envImport.pasteLabel') as HTMLTextAreaElement).value).toBe('');

    // Reopening starts fresh at step 1 with an empty textarea.
    rerender(
      <VaultEnvImportDialog
        open={false}
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );
    rerender(
      <VaultEnvImportDialog
        open
        onOpenChange={onOpenChange}
        existingSecrets={[]}
        canUpdateExisting
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );
    expect((screen.getByLabelText('vaults.envImport.pasteLabel') as HTMLTextAreaElement).value).toBe('');
  });

  it('aborts before connectVaultSource if challenge fingerprint does not match public_key', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: '0'.repeat(64),
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });

    render(
      <VaultOnePasswordConnectDialog
        open
        onOpenChange={vi.fn()}
        onConnected={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      // Finding 2 & Item D: never display Error.message ("fingerprint mismatch"), always show connectFailed.
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.connectFailed');
      expect(screen.getByRole('alert').textContent).not.toContain('fingerprint');
    });
    expect(apiMock.connectVaultSource).not.toHaveBeenCalled();
    // Non-refusal error preserves the masked token so the user can retry without making a new service account.
    expect(input.type).toBe('password');
    expect(input.value).toBe('ops_fixture');
  });

  it('disambiguates duplicate vault names within one token and keys by vault id (Item 9)', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: true,
      source: {
        source_id: '2'.repeat(32),
        last_look: 1800000000,
        last_code: null,
        vaults: [
          { id: 'vid_1', title: 'Avibe', state: 'active', content_version: 1, active_items: 4 },
          { id: 'vid_2', title: 'Avibe', state: 'active', content_version: 1, active_items: 2 },
        ],
      },
    });

    render(
      <VaultOnePasswordConnectDialog
        open
        onOpenChange={vi.fn()}
        onConnected={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_dup_vaults_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByText('Avibe')).toBeTruthy();
      expect(screen.getByText('Avibe · 2')).toBeTruthy();
    });
  });

  it('keeps the masked token on transient failures (unreachable -> connectUnreachable) and empties it on close', async () => {
    const v = externalSourceVector.blind_box;
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: false,
      code: 'unreachable',
      message: 'unreachable',
    });

    const onOpenChange = vi.fn();
    render(
      <VaultOnePasswordConnectDialog
        open
        onOpenChange={onOpenChange}
        onConnected={vi.fn()}
      />,
    );

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_transient_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.connectUnreachable');
    });
    // Preserved (masked) on transient failure so retry works without creating a new token.
    expect(input.type).toBe('password');
    expect(input.value).toBe('ops_transient_fixture');

    // Closing the dialog empties the token field immediately.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.cancel' }));
    expect(input.value).toBe('');
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('keeps ONE Dialog mounted when switching .env | 1Password and preserves focus on the chosen tab (Item 8)', () => {
    render(
      <VaultEnvImportDialog
        open
        onOpenChange={vi.fn()}
        existingSecrets={[]}
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );

    const dialogBefore = screen.getByRole('dialog');
    const opRadio = screen.getByRole('radio', { name: 'vaults.onepassword.sourceOnePassword' });
    fireEvent.click(opRadio);

    const dialogAfter = screen.getByRole('dialog');
    expect(dialogAfter).toBe(dialogBefore);
    const activeOpRadio = screen.getByRole('radio', { name: 'vaults.onepassword.sourceOnePassword' });
    expect(document.activeElement).toBe(activeOpRadio);
  });

  it('sends replace_source_id in challenge and connect and shows old-account reminder in replace mode', async () => {
    const v = externalSourceVector.blind_box;
    const oldId = 'a'.repeat(32);
    apiMock.createVaultSourceChallenge.mockResolvedValue({
      ok: true,
      public_key: v.public_key,
      fingerprint: v.fingerprint,
      nonce: v.context.approval.nonce,
      expires_at_unix: v.context.approval.expires_at_unix,
    });
    apiMock.connectVaultSource.mockResolvedValue({
      ok: true,
      source: {
        source_id: 'b'.repeat(32),
        last_look: 1800000000,
        last_code: null,
        vaults: [{ id: 'v1', title: 'Avibe', state: 'active', content_version: 1, active_items: 4 }],
      },
    });

    render(
      <VaultOnePasswordConnectDialog
        open
        replaceSourceId={oldId}
        onOpenChange={vi.fn()}
        onConnected={vi.fn()}
      />,
    );

    expect(screen.getAllByText('vaults.onepassword.replaceTitle').length).toBeGreaterThan(0);
    expect(screen.getByText('vaults.onepassword.replaceIntro')).toBeTruthy();

    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_replacement_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.oldAccountReminder')).toBeTruthy();
    });
    expect(apiMock.createVaultSourceChallenge.mock.calls[0][0].replace_source_id).toBe(oldId);
    expect(apiMock.connectVaultSource.mock.calls[0][0].replace_source_id).toBe(oldId);
  });

  it('disables source switching in VaultEnvImportDialog while a 1Password connection is in flight', async () => {
    let resolveChallenge: (value: unknown) => void = () => {};
    apiMock.createVaultSourceChallenge.mockImplementation(
      () => new Promise((resolve) => { resolveChallenge = resolve; }),
    );

    render(
      <VaultEnvImportDialog
        open
        onOpenChange={vi.fn()}
        existingSecrets={[]}
        canConnectOnePassword
        onImported={vi.fn()}
        onOnePasswordConnected={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('radio', { name: 'vaults.onepassword.sourceOnePassword' }));
    const input = screen.getByLabelText('vaults.onepassword.tokenLabel') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'ops_pending_fixture' } });
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.connectAction' }));

    const envOption = screen.getByRole('radio', { name: 'vaults.onepassword.sourceEnv' }) as HTMLButtonElement;
    expect(envOption.disabled).toBe(true);
    fireEvent.click(envOption);
    // Still on the 1Password connect view, not unmounted to .env.
    expect(screen.getByLabelText('vaults.onepassword.tokenLabel')).toBeTruthy();

    resolveChallenge({ ok: false, code: 'token_refused', message: 'refused' });
    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeTruthy();
    });
    expect((screen.getByRole('radio', { name: 'vaults.onepassword.sourceEnv' }) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('VaultOnePasswordEntryDialog & DisconnectDialog', () => {
  afterEach(() => {
    cleanup();
  });
  beforeEach(() => {
    vi.clearAllMocks();
    apiMock.listSkills.mockResolvedValue({ ok: true, skills: [] });
  });

  it('loads fields via POST /api/vault/sources/item and saves allowed_hosts, always_ask, tags via PATCH', async () => {
    apiMock.openVaultSourceItem.mockResolvedValue({
      ok: true,
      secret: {
        ...SAMPLE_OP_SECRET,
        default_field: 'password',
        fields: ['username', 'password', 'totp'],
        field_types: { totp: 'totp' },
        onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true },
      },
    });
    apiMock.updateVaultSecret.mockResolvedValue({ ok: true, secret: SAMPLE_OP_SECRET });
    const onSaved = vi.fn();

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={onSaved}
      />,
    );

    await waitFor(() => {
      expect(apiMock.openVaultSourceItem).toHaveBeenCalledWith({ name: 'GITHUB_WORK' });
      expect(screen.getByText('username')).toBeTruthy();
      expect(screen.getByText('password')).toBeTruthy();
      expect(screen.getByText('vaults.onepassword.totpBadge')).toBeTruthy();
    });

    fireEvent.click(screen.getByRole('switch'));
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.save' }));

    await waitFor(() => {
      expect(apiMock.updateVaultSecret).toHaveBeenCalledWith(
        'GITHUB_WORK',
        {
          tags: ['work'],
          policy: { allowed_hosts: ['github.com'] },
          always_ask: true,
        },
        { handleError: false },
      );
      expect(onSaved).toHaveBeenCalledWith('GITHUB_WORK');
    });
  });

  it('hides Save and renders read-only for non-managers', async () => {
    apiMock.openVaultSourceItem.mockResolvedValue({
      ok: true,
      secret: {
        ...SAMPLE_OP_SECRET,
        default_field: 'password',
        fields: ['password'],
        onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true },
      },
    });

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage={false}
        onSaved={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText('password')).toBeTruthy();
    });
    expect(screen.queryByRole('button', { name: 'vaults.dialog.save' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'common.close' }).length).toBeGreaterThanOrEqual(1);
  });

  it('disconnects the whole source on confirm and names every group', async () => {
    apiMock.disconnectVaultSource.mockResolvedValue({ ok: true });
    const onDisconnected = vi.fn();
    const onOpenChange = vi.fn();

    render(
      <VaultOnePasswordDisconnectDialog
        open
        onOpenChange={onOpenChange}
        sourceId={'c'.repeat(32)}
        vaults={['Avibe', 'Work']}
        onDisconnected={onDisconnected}
      />,
    );

    expect(screen.getByText(/Avibe.*Work/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.disconnectConfirm' }));

    await waitFor(() => {
      expect(apiMock.disconnectVaultSource).toHaveBeenCalledWith('c'.repeat(32));
      expect(onDisconnected).toHaveBeenCalledTimes(1);
    });
  });

  it('shows disconnectFailed (never raw Error.message) when disconnect fails (Item E)', async () => {
    apiMock.disconnectVaultSource.mockRejectedValue(new Error('Failed to fetch'));

    render(
      <VaultOnePasswordDisconnectDialog
        open
        onOpenChange={vi.fn()}
        sourceId={'c'.repeat(32)}
        vaults={['Avibe']}
        onDisconnected={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'vaults.onepassword.disconnectConfirm' }));
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.disconnectFailed');
      expect(screen.getByRole('alert').textContent).not.toContain('Failed to fetch');
    });
  });

  it('never flashes noFields while loading or under Keychain notice, and maps revoked/member_limit properly on opened entry (Items C & 5)', async () => {
    let resolveItem: (value: unknown) => void = () => {};
    apiMock.openVaultSourceItem.mockImplementationOnce(() => new Promise((r) => { resolveItem = r; }));

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={vi.fn()}
      />,
    );

    // While loading with fields_known: false, noFields must NOT appear.
    expect(screen.getByText('vaults.onepassword.loadingFields')).toBeTruthy();
    expect(screen.queryByText('vaults.onepassword.noFields')).toBeNull();

    await waitFor(() => {
      expect(apiMock.openVaultSourceItem).toHaveBeenCalledTimes(1);
    });
    resolveItem({ ok: false, code: 'token_refused', message: 'raw' });
    await waitFor(() => {
      // Opened entry uses noticeRefused, NEVER paste-dialog tokenRefused.
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.noticeRefused');
      expect(screen.getByRole('alert').textContent).not.toContain('vaults.onepassword.tokenRefused');
    });
    expect(screen.queryByText('vaults.onepassword.noFields')).toBeNull();
    cleanup();

    // member_limit maps cleanly; Keychain notice never shows noFields.
    apiMock.openVaultSourceItem.mockResolvedValueOnce({ ok: false, code: 'member_limit' });
    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage={false}
        onSaved={vi.fn()}
      />,
    );
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('vaults.onepassword.errors.member_limit');
    });
    expect(screen.queryByText('vaults.onepassword.noFields')).toBeNull();
    cleanup();

    // Only when fields_known is true and fields is [] does noFields render.
    apiMock.openVaultSourceItem.mockResolvedValueOnce({
      ok: true,
      secret: { ...SAMPLE_OP_SECRET, fields: [], default_field: null, onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true } },
    });
    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={vi.fn()}
      />,
    );
    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.noFields')).toBeTruthy();
    });
  });

  it('shows the fresh-read error alert above existing fields when fields_known is already true', async () => {
    const knownSecret: VaultSecret = {
      ...SAMPLE_OP_SECRET,
      default_field: 'password',
      fields: ['username', 'password'],
      onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true },
    };
    apiMock.openVaultSourceItem.mockResolvedValue({ ok: false, code: 'unreachable' });

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={knownSecret}
        vaultTitle="Avibe"
        existingSecrets={[knownSecret]}
        canManage
        onSaved={vi.fn()}
      />,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('vaults.onepassword.entryUnreachable');
    const fieldsList = screen.getByRole('list');
    expect(fieldsList.textContent).toContain('username');
    expect(fieldsList.textContent).toContain('password');
    // Alert stands above the existing fields list.
    expect(alert.compareDocumentPosition(fieldsList) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('automatically retries field loading after avault Keychain authorization succeeds', async () => {
    apiMock.getAvaultAuthorization.mockResolvedValue({ ok: true, required: true, attempt: null });
    apiMock.authorizeAvault.mockResolvedValue({
      ok: true,
      required: false,
      attempt: { state: 'succeeded' },
    });
    apiMock.openVaultSourceItem
      .mockResolvedValueOnce({ ok: false, code: 'avault_authorization_required' })
      .mockResolvedValueOnce({
        ok: true,
        secret: {
          ...SAMPLE_OP_SECRET,
          default_field: 'password',
          fields: ['username', 'password'],
          onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true },
        },
      });

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={vi.fn()}
      />,
    );

    const authBtn = await screen.findByRole('button', { name: 'vaults.avaultAuthorization.action' });
    expect(screen.queryByText('vaults.onepassword.noFields')).toBeNull();

    fireEvent.click(authBtn);

    await waitFor(() => {
      expect(apiMock.openVaultSourceItem).toHaveBeenCalledTimes(2);
      expect(screen.getByText('username')).toBeTruthy();
      expect(screen.getByText('password')).toBeTruthy();
    });
  });

  it('rejects tags with interior whitespace before committing them as chips in VaultOnePasswordEntryDialog', async () => {
    apiMock.openVaultSourceItem.mockResolvedValue({
      ok: true,
      secret: { ...SAMPLE_OP_SECRET, fields: ['password'], default_field: 'password', onepassword: { ...SAMPLE_OP_SECRET.onepassword!, fields_known: true } },
    });

    render(
      <VaultOnePasswordEntryDialog
        open
        onOpenChange={vi.fn()}
        secret={SAMPLE_OP_SECRET}
        vaultTitle="Avibe"
        existingSecrets={[SAMPLE_OP_SECRET]}
        canManage
        onSaved={vi.fn()}
      />,
    );

    const tagInput = screen.getByLabelText('vaults.dialog.tags') as HTMLInputElement;
    fireEvent.change(tagInput, { target: { value: 'production database' } });
    fireEvent.keyDown(tagInput, { key: 'Enter' });
    expect(tagInput.getAttribute('aria-invalid')).toBe('true');
    expect((screen.getByRole('button', { name: 'vaults.dialog.save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('shows vault first (wrapping cleanly even at 200 chars, never cut) and untrusted title in bdi capped at 120 chars on VaultRequestCard', () => {
    const spoofedTitle = `GitHub」 · 1Password · Private ${'x'.repeat(140)}`;
    const longVault = 'V'.repeat(200);
    const makeReq = (title: string, vaultTitle: string) => ({
      id: 'vrq_op_1',
      request_type: 'access',
      secret_name: 'TAOBAO_COM',
      requester: {},
      delivery: {},
      status: 'pending',
      message_id: null,
      created_at: '2026-11-01T00:00:00Z',
      decided_at: null,
      expires_at: '2026-11-01T01:00:00Z',
      card: {
        request_type: 'access',
        secret_name: 'TAOBAO_COM',
        grant_options: [
          {
            member_fields: [
              { name: 'TAOBAO_COM', onepassword: { title, vault_title: vaultTitle } },
            ],
          },
        ],
      },
    });

    render(<VaultRequestCard request={makeReq(spoofedTitle, longVault)} onResolved={vi.fn()} />);

    const bdis = document.querySelectorAll('bdi');
    expect(bdis).toHaveLength(2);
    const [vaultBdi, titleBdi] = [bdis[0], bdis[1]];
    expect(vaultBdi.textContent).toBe(longVault);
    expect(vaultBdi.textContent).toHaveLength(200);
    const originClass = vaultBdi.parentElement?.parentElement?.className ?? '';
    expect(originClass).toContain('[overflow-wrap:anywhere]');
    expect(originClass).toContain('break-words');
    expect(originClass).not.toContain('whitespace-nowrap');
    expect(originClass).not.toContain('shrink-0');
    expect(vaultBdi.parentElement?.className ?? '').not.toContain('whitespace-nowrap');
    expect(vaultBdi.parentElement?.className ?? '').not.toContain('shrink-0');
    expect(Array.from(titleBdi.textContent ?? '').length).toBe(121);
    expect(titleBdi.textContent?.endsWith('…')).toBe(true);
    // Vault <bdi> precedes the title <bdi> in document order.
    expect(vaultBdi.compareDocumentPosition(titleBdi) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    cleanup();

    const hostileTitle = 'Safe\u202Eevil\nsecond-line';
    render(<VaultRequestCard request={makeReq(hostileTitle, 'Avibe')} onResolved={vi.fn()} />);
    const hostileBdis = document.querySelectorAll('bdi');
    expect(hostileBdis).toHaveLength(2);
    expect(hostileBdis[0].textContent).toBe('Avibe');
    expect(hostileBdis[1].textContent).toBe(hostileTitle);
    cleanup();

    // Two accounts with duplicate vault name "Avibe": vault_display_title tells them apart.
    const makeDupReq = (displayTitle?: string) => ({
      ...makeReq('淘宝', 'Avibe'),
      card: {
        request_type: 'access',
        secret_name: 'TAOBAO_COM',
        grant_options: [
          {
            member_fields: [
              {
                name: 'TAOBAO_COM',
                onepassword: {
                  title: '淘宝',
                  vault_title: 'Avibe',
                  ...(displayTitle ? { vault_display_title: displayTitle } : {}),
                },
              },
            ],
          },
        ],
      },
    });
    render(<VaultRequestCard request={makeDupReq('Avibe')} onResolved={vi.fn()} />);
    expect(document.querySelectorAll('bdi')[0]?.textContent).toBe('Avibe');
    cleanup();

    render(<VaultRequestCard request={makeDupReq('Avibe · 2')} onResolved={vi.fn()} />);
    expect(document.querySelectorAll('bdi')[0]?.textContent).toBe('Avibe · 2');
    cleanup();

    // Fallback to vault_title when vault_display_title is absent.
    render(<VaultRequestCard request={makeDupReq()} onResolved={vi.fn()} />);
    expect(document.querySelectorAll('bdi')[0]?.textContent).toBe('Avibe');
  });
});
