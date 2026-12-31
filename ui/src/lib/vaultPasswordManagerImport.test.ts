import { deflateRawSync } from 'node:zlib';
import { describe, expect, it, vi } from 'vitest';

import { MAX_VAULT_FIELDS, VAULT_FIELD_PATTERN } from './vaultFields';
import {
  disposeParsedImport,
  MAX_IMPORT_BATCH_ITEMS,
  MAX_IMPORT_FILE_BYTES,
  normalizeImportTag,
  normalizeImportTags,
  parsePasswordManagerImportBytes,
  parsePasswordManagerImportFile,
  PasswordManagerImportError,
  resolveImportConflicts,
  type ImportConflictStrategy,
} from './vaultPasswordManagerImport';
import * as vaultTotp from './vaultTotp';

// RFC 6238 standard test seed (ASCII "12345678901234567890" -> Base32) — 100% synthetic.
const SYNTHETIC_BASE32_SEED = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ';
const SYNTHETIC_TOTP_URI = `otpauth://totp/Example:demo@example.test?secret=${SYNTHETIC_BASE32_SEED}&issuer=Example`;

const SECRET_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (let i = 0; i < bytes.byteLength; i += 1) {
    crc ^= bytes[i];
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc & 1) !== 0 ? (0xedb88320 ^ (crc >>> 1)) : (crc >>> 1);
    }
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function build1puxArchive(exportDataObj: unknown, extraEntries?: Array<{ name: string; bytes: Uint8Array; method?: number; flags?: number }>): Uint8Array {
  const encoder = new TextEncoder();
  const entries = [
    {
      name: 'export.data',
      bytes: encoder.encode(JSON.stringify(exportDataObj)),
      method: 8,
      flags: 0,
    },
    ...(extraEntries ?? []),
  ];

  const localParts: Uint8Array[] = [];
  const cdParts: Uint8Array[] = [];
  let offset = 0;

  for (const entry of entries) {
    const nameBytes = encoder.encode(entry.name);
    const method = entry.method ?? 0;
    const flags = entry.flags ?? 0;
    const compressed = method === 8 ? new Uint8Array(deflateRawSync(entry.bytes)) : entry.bytes;
    const crc = crc32(entry.bytes);

    const lfh = new Uint8Array(30 + nameBytes.byteLength);
    const lv = new DataView(lfh.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, flags, true);
    lv.setUint16(8, method, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, compressed.byteLength, true);
    lv.setUint32(22, entry.bytes.byteLength, true);
    lv.setUint16(26, nameBytes.byteLength, true);
    lfh.set(nameBytes, 30);
    localParts.push(lfh, compressed);

    const cd = new Uint8Array(46 + nameBytes.byteLength);
    const cv = new DataView(cd.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, flags, true);
    cv.setUint16(10, method, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, compressed.byteLength, true);
    cv.setUint32(24, entry.bytes.byteLength, true);
    cv.setUint16(28, nameBytes.byteLength, true);
    cv.setUint32(42, offset, true);
    cd.set(nameBytes, 46);
    cdParts.push(cd);

    offset += lfh.byteLength + compressed.byteLength;
  }

  const cdOffset = offset;
  const cdSize = cdParts.reduce((s, p) => s + p.byteLength, 0);
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, cdSize, true);
  ev.setUint32(16, cdOffset, true);

  const out = new Uint8Array(cdOffset + cdSize + 22);
  let pos = 0;
  for (const part of [...localParts, ...cdParts, eocd]) {
    out.set(part, pos);
    pos += part.byteLength;
  }
  return out;
}

async function expectImportError(promise: Promise<unknown>, code: string): Promise<void> {
  try {
    await promise;
    expect.unreachable(`Expected PasswordManagerImportError(${code}) to be thrown`);
  } catch (error) {
    expect(error).toBeInstanceOf(PasswordManagerImportError);
    expect((error as PasswordManagerImportError).code).toBe(code);
  }
}

describe('normalizeImportTag & skill: prefix blocking', () => {
  it('normalizes whitespace to hyphens, lowercases, deduplicates, and strictly strips/blocks all skill: prefixes', () => {
    expect(normalizeImportTag('  Work Team  ')).toBe('work-team');
    expect(normalizeImportTag('Work\tOps\nProd\x00')).toBe('work-ops-prod');
    expect(normalizeImportTag('skill:github-release')).toBe('github-release');
    expect(normalizeImportTag('SKILL:Deploy Prod')).toBe('deploy-prod');
    expect(normalizeImportTag('skill:skill:nested-agent')).toBe('nested-agent');
    expect(normalizeImportTag('Skill: SKILL:  deep')).toBe('deep');
    expect(normalizeImportTag('-skill:leading-dash')).toBe('leading-dash');
    expect(normalizeImportTag('---skill:skill:sneaky')).toBe('sneaky');
    expect(normalizeImportTag('skill:')).toBeNull();
    expect(normalizeImportTag('skill:skill:   ')).toBeNull();

    const tags = normalizeImportTags([
      'Work Ops',
      'work-ops',
      'skill:github-release',
      'SKILL:SKILL:github-release',
      'skill:',
      'Prod',
    ]);
    expect(tags).toEqual(['work-ops', 'github-release', 'prod']);
    expect(tags.some((tag) => /^skill:/i.test(tag))).toBe(false);
  });
});

describe('1Password .1pux parser', () => {
  it('parses supported categories, maps encrypted notes/urls/totp, sets defaults, and explicitly reports skipped items', async () => {
    const archive = build1puxArchive(
      {
        accounts: [
          {
            attrs: { name: 'Demo Account' },
            vaults: [
              {
                attrs: { name: 'Personal' },
                items: [
                  {
                    state: 'active',
                    categoryUuid: '001',
                    overview: {
                      title: 'Example App',
                      url: 'https://app.example.test',
                      urls: [
                        { label: 'primary', url: 'https://app.example.test' },
                        { label: 'admin', url: 'https://admin.example.test' },
                      ],
                      tags: ['Work Team', 'skill:skill:auto-deploy'],
                    },
                    details: {
                      loginFields: [
                        { designation: 'username', value: 'demo@example.test', fieldType: 'T' },
                        { designation: 'password', value: 'SYNTHETIC_DEMO_PASS_01', fieldType: 'P' },
                        { name: 'submit', value: 'Sign in', fieldType: 'B' },
                      ],
                      notesPlain: 'Private recovery hint — must never be in description',
                      sections: [
                        {
                          title: 'Security',
                          fields: [
                            { title: 'one-time password', id: 'TOTP_1', value: { totp: SYNTHETIC_TOTP_URI } },
                            { title: 'Passkey', id: 'pk_1', value: { passkey: { credentialId: 'pk-demo' } } },
                            { title: 'Tenant ID', id: 'f_tenant', value: { string: 'tenant-42' } },
                          ],
                        },
                      ],
                    },
                  },
                  {
                    state: 'active',
                    categoryUuid: '112',
                    overview: { title: 'Billing API' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'credential', title: '凭据', value: { concealed: 'tok_synth_demo_999' } },
                            { id: 'hostname', title: 'Host', value: { string: 'api.billing.test' } },
                          ],
                        },
                      ],
                    },
                  },
                  {
                    state: 'active',
                    categoryUuid: '003',
                    overview: { title: '微信备忘录' },
                    details: { notesPlain: 'Synthetic secure note body' },
                  },
                  {
                    state: 'active',
                    categoryUuid: '005',
                    overview: { title: 'Router Pass' },
                    details: { password: 'SYNTH_ROUTER_PW' },
                  },
                  {
                    state: 'active',
                    categoryUuid: '102',
                    overview: { title: 'Prod Postgres' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'username', title: 'username', value: { string: 'pg_demo' } },
                            { id: 'password', title: 'password', value: { concealed: 'SYNTH_DB_PW' } },
                          ],
                        },
                      ],
                    },
                  },
                  {
                    state: 'active',
                    categoryUuid: '110',
                    overview: { title: 'Bastion Server' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'password', title: 'password', value: { concealed: 'SYNTH_SRV_PW' } },
                          ],
                        },
                      ],
                    },
                  },
                  {
                    state: 'active',
                    category: 'API Credential',
                    overview: { title: 'String Category API' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { title: 'credential', value: { concealed: 'tok_synth_str_cat' } },
                          ],
                        },
                      ],
                    },
                  },
                  // Skipped items:
                  { state: 'archived', categoryUuid: '001', overview: { title: 'Old Login' }, details: {} },
                  { state: 'active', trashed: true, categoryUuid: '001', overview: { title: 'Trashed Login' }, details: {} },
                  { state: 'active', categoryUuid: '002', overview: { title: 'Visa Card' }, details: {} },
                  { state: 'active', categoryUuid: '004', overview: { title: 'My Identity' }, details: {} },
                  { state: 'active', categoryUuid: '006', overview: { title: 'Passport PDF' }, details: {} },
                  { state: 'active', categoryUuid: '008', overview: { title: 'Checking Bank' }, details: {} },
                  { state: 'active', categoryUuid: '114', overview: { title: 'Deploy SSH Key' }, details: {} },
                  { state: 'active', categoryUuid: '115', overview: { title: 'Solana Seed' }, details: {} },
                  {
                    state: 'active',
                    categoryUuid: '001',
                    overview: { title: 'Passkey Only Site', url: 'https://passkey.example.test' },
                    details: {
                      sections: [
                        { fields: [{ title: 'Passkey', value: { passkey: { credentialId: 'pk-only' } } }] },
                      ],
                    },
                  },
                  { state: 'active', categoryUuid: '003', overview: { title: 'Empty Note' }, details: {} },
                ],
              },
            ],
          },
        ],
      },
      // Ensure attachment entry is ignored completely
      [{ name: 'files/doc_1.bin', bytes: new Uint8Array([0, 1, 2]), method: 99, flags: 0x0001 }],
    );

    const parsed = await parsePasswordManagerImportBytes('1password-export.1pux', archive);
    expect(parsed.format).toBe('onepassword_1pux');
    expect(parsed.exceedsBatchLimit).toBe(false);
    expect(parsed.items).toHaveLength(7);

    const login = parsed.items[0];
    expect(login.suggestedName).toBe('EXAMPLE_APP');
    expect(login.defaultField).toBe('password');
    expect(login.description).toBeNull();
    expect(login.policy).toBeNull();
    expect(login.tags).toEqual(['work-team', 'auto-deploy']);
    expect(login.warnings).toContain('passkey_skipped');
    expect(login.fieldTypes).toEqual({ totp: 'totp' });
    expect(login.fields.map((f) => [f.fieldName, f.fieldType])).toEqual([
      ['username', 'secret'],
      ['password', 'secret'],
      ['url', 'secret'],
      ['url_2', 'secret'],
      ['notes', 'secret'],
      ['totp', 'totp'],
      ['tenant_id', 'secret'],
    ]);

    const apiCred = parsed.items[1];
    expect(apiCred.category).toBe('api_credential');
    expect(apiCred.defaultField).toBe('credential');

    const cjkNote = parsed.items[2];
    expect(cjkNote.suggestedName).toBe('IMPORTED_NOTE_1');
    expect(cjkNote.defaultField).toBe('notes');

    expect(parsed.items[3].defaultField).toBe('password');
    expect(parsed.items[4].defaultField).toBe('password');
    expect(parsed.items[5].defaultField).toBe('password');
    expect(parsed.items[6].category).toBe('api_credential');
    expect(parsed.items[6].defaultField).toBe('credential');

    expect(parsed.skipped.map((s) => [s.title, s.reason])).toEqual([
      ['Old Login', 'trashed_or_archived'],
      ['Trashed Login', 'trashed_or_archived'],
      ['Visa Card', 'unsupported_category'],
      ['My Identity', 'unsupported_category'],
      ['Passport PDF', 'unsupported_category'],
      ['Checking Bank', 'unsupported_category'],
      ['Deploy SSH Key', 'dedicated_key_flow'],
      ['Solana Seed', 'dedicated_key_flow'],
      ['Passkey Only Site', 'dedicated_key_flow'],
      ['Empty Note', 'empty'],
    ]);
  });
});

describe('1Password .csv parser', () => {
  it('handles UTF-8 BOM, multiline quoted notes, TOTP, tags, archived rows, and custom columns', async () => {
    const csv = [
      '\uFEFFTitle,Username,Password,OTPAuth,URL,Notes,Type,Tags,Archived,Environment',
      `"Portal Demo",alice,"SYNTH_PW_01","${SYNTHETIC_TOTP_URI}",https://portal.example.test,"Line 1\nLine 2",Login,"skill:ops; Team Alpha",false,staging`,
      'Archived One,bob,SYNTH_PW_02,,https://old.example.test,,Login,,true,',
      'SSH Item,,,,,,SSH Key,,,',
    ].join('\n');

    const parsed = await parsePasswordManagerImportBytes('1p-export.csv', new TextEncoder().encode(csv));
    expect(parsed.format).toBe('onepassword_csv');
    expect(parsed.items).toHaveLength(1);

    const item = parsed.items[0];
    expect(item.suggestedName).toBe('PORTAL_DEMO');
    expect(item.description).toBeNull();
    expect(item.policy).toBeNull();
    expect(item.tags).toEqual(['ops', 'team-alpha']);
    expect(item.fieldTypes).toEqual({ totp: 'totp' });
    expect(item.fields.find((f) => f.fieldName === 'notes')?.value).toBe('Line 1\nLine 2');
    expect(item.fields.find((f) => f.fieldName === 'environment')?.value).toBe('staging');
    expect(parsed.skipped.map((s) => [s.title, s.reason])).toEqual([
      ['Archived One', 'trashed_or_archived'],
      ['SSH Item', 'dedicated_key_flow'],
    ]);
  });
});

describe('Bitwarden .json parser', () => {
  it('fails closed FIRST with encrypted_export on encrypted Bitwarden JSON exports', async () => {
    const encAccount = JSON.stringify({ encrypted: true, items: [{ id: '1', type: 1, name: '2.abc' }] });
    await expectImportError(
      parsePasswordManagerImportBytes('bw-enc.json', new TextEncoder().encode(encAccount)),
      'encrypted_export',
    );

    const encPassword = JSON.stringify({
      encrypted: true,
      passwordProtected: true,
      encKeyValidation_DO_NOT_EDIT: '2.synthetic',
      data: '2.ciphertext',
    });
    await expectImportError(
      parsePasswordManagerImportBytes('bw-pw-enc.json', new TextEncoder().encode(encPassword)),
      'encrypted_export',
    );
  });

  it('parses personal & org Bitwarden JSON, folders/collections as safe tags, custom fields, passkeys, and skips', async () => {
    const payload = {
      encrypted: false,
      folders: [
        { id: 'f1', name: 'skill:Dev Folder' },
      ],
      collections: [
        { id: 'c1', name: 'Platform Ops' },
      ],
      items: [
        {
          id: 'i1',
          folderId: 'f1',
          collectionIds: ['c1'],
          type: 1,
          name: 'GitHub Demo',
          notes: 'Synthetic note — must stay encrypted',
          deletedDate: null,
          fields: [
            { name: 'Region', value: 'us-east', type: 0 },
            { name: 'Secret Token', value: 'tok_synth_1', type: 1 },
            { name: 'Admin Flag', value: 'true', type: 2 },
            { name: 'Empty Field', value: '', type: 0 },
            { name: 'Linked Username', value: null, type: 3, linkedId: 100 },
          ],
          login: {
            username: 'octo-demo',
            password: 'MYSUPERPASSWORDALLCAPS', // Must NOT be misclassified as Base32 TOTP!
            totp: SYNTHETIC_BASE32_SEED,
            uris: [
              { uri: 'https://github.example.test/login' },
              { uri: 'https://api.github.example.test' },
            ],
            fido2Credentials: [{ credentialId: 'fido-demo-1' }],
          },
        },
        {
          id: 'i2',
          type: 1,
          name: 'Passkey Only Account',
          deletedDate: null,
          login: {
            username: 'pk-user',
            password: null,
            totp: null,
            uris: [{ uri: 'https://pk.example.test' }],
            fido2Credentials: [{ credentialId: 'fido-only-1' }],
          },
        },
        {
          id: 'i3',
          type: 2,
          name: 'Recovery Note',
          notes: 'Synthetic recovery text',
          deletedDate: null,
        },
        { id: 'i4', type: 3, name: 'Corp Card', deletedDate: null },
        { id: 'i5', type: 4, name: 'Passport ID', deletedDate: null },
        { id: 'i6', type: 5, name: 'Prod SSH', deletedDate: null },
        { id: 'i7', type: 1, name: 'Deleted Login', deletedDate: '2026-10-01T00:00:00Z', login: { password: 'x' } },
      ],
    };

    const parsed = await parsePasswordManagerImportBytes(
      'bitwarden-export.json',
      new TextEncoder().encode(JSON.stringify(payload)),
    );
    expect(parsed.format).toBe('bitwarden_json');
    expect(parsed.items).toHaveLength(2);

    const gh = parsed.items[0];
    expect(gh.suggestedName).toBe('GITHUB_DEMO');
    expect(gh.description).toBeNull();
    expect(gh.policy).toBeNull();
    expect(gh.tags).toEqual(['dev-folder', 'platform-ops']);
    expect(gh.warnings).toContain('passkey_skipped');
    expect(gh.fieldTypes).toEqual({ totp: 'totp' });
    expect(gh.fields.find((f) => f.fieldName === 'password')?.fieldType).toBe('secret');
    expect(gh.fields.find((f) => f.fieldName === 'url')?.value).toBe('https://github.example.test/login');
    expect(gh.fields.find((f) => f.fieldName === 'url_2')?.value).toBe('https://api.github.example.test');
    expect(gh.fields.find((f) => f.fieldName === 'region')?.value).toBe('us-east');
    expect(gh.fields.find((f) => f.fieldName === 'secret_token')?.value).toBe('tok_synth_1');
    expect(gh.fields.find((f) => f.fieldName === 'admin_flag')?.value).toBe('true');
    expect(gh.fields.some((f) => f.fieldName === 'linked_username' || f.fieldName === 'empty_field')).toBe(false);

    expect(parsed.items[1].category).toBe('secure_note');
    expect(parsed.items[1].defaultField).toBe('notes');

    expect(parsed.skipped.map((s) => [s.title, s.reason])).toEqual([
      ['Passkey Only Account', 'dedicated_key_flow'],
      ['Corp Card', 'unsupported_category'],
      ['Passport ID', 'unsupported_category'],
      ['Prod SSH', 'dedicated_key_flow'],
      ['Deleted Login', 'trashed_or_archived'],
    ]);
  });
});

describe('Bitwarden .csv parser', () => {
  it('parses Bitwarden CSV columns, multiline Key: Value custom fields, and multiple URIs safely', async () => {
    const csv = [
      'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp',
      `"SKILL:Cloud Ops",0,login,"AWS Console","Root hint","Account ID: 123456789012\nEndpoint: https://sso.example.test:8443/app\nBlankField:",0,"https://a.example.test/x?q=1,2,https://b.example.test",admin,SYNTH_AWS_PW,"${SYNTHETIC_TOTP_URI}"`,
      ',0,note,Plain Note,"Just a note","",0,,,,',
      ',0,card,My Card,"","",0,,,,',
    ].join('\n');

    const parsed = await parsePasswordManagerImportBytes('bw.csv', new TextEncoder().encode(csv));
    expect(parsed.format).toBe('bitwarden_csv');
    expect(parsed.items).toHaveLength(2);

    const aws = parsed.items[0];
    expect(aws.tags).toEqual(['cloud-ops']);
    expect(aws.description).toBeNull();
    expect(aws.policy).toBeNull();
    expect(aws.fieldTypes).toEqual({ totp: 'totp' });
    expect(aws.fields.find((f) => f.fieldName === 'url')?.value).toBe('https://a.example.test/x?q=1,2');
    expect(aws.fields.find((f) => f.fieldName === 'url_2')?.value).toBe('https://b.example.test');
    expect(aws.fields.find((f) => f.fieldName === 'account_id')?.value).toBe('123456789012');
    expect(aws.fields.find((f) => f.fieldName === 'endpoint')?.value).toBe('https://sso.example.test:8443/app');
    expect(aws.fields.some((f) => f.fieldName === 'blankfield')).toBe(false);

    expect(parsed.skipped).toEqual([{ title: 'My Card', sourceCategory: 'card', reason: 'unsupported_category' }]);
  });
});

describe('TOTP validation, fallback, disposal, field caps, conflicts, batch limits & error union', () => {
  it('validates TOTP candidates, disposes every ParsedTotpSpec immediately, and falls back to encrypted secret on unsupported schemes', async () => {
    const disposeSpy = vi.spyOn(vaultTotp, 'disposeTotpSpec');
    try {
      const payload = {
        encrypted: false,
        items: [
          {
            type: 1,
            name: 'Steam Account',
            login: { username: 'gamer', password: 'SYNTH_STEAM_PW', totp: 'steam://GEZDGNBVGY3TQOJQ' },
          },
          {
            type: 1,
            name: 'HOTP Legacy',
            login: { username: 'legacy', password: 'SYNTH_HOTP_PW', totp: `otpauth://hotp/Legacy:u?secret=${SYNTHETIC_BASE32_SEED}&counter=1` },
          },
          {
            type: 1,
            name: 'Malformed OTP',
            login: { username: 'broken', password: 'SYNTH_BROKEN_PW', totp: 'otpauth://totp/Bad?secret=NOT!BASE32!' },
          },
          {
            type: 1,
            name: 'Valid OTP',
            login: { username: 'ok', password: 'SYNTH_OK_PW', totp: SYNTHETIC_TOTP_URI },
          },
        ],
      };

      const parsed = await parsePasswordManagerImportBytes('totp.json', new TextEncoder().encode(JSON.stringify(payload)));
      expect(parsed.items).toHaveLength(4);

      const steamTotp = parsed.items[0].fields.find((f) => f.fieldName === 'totp')!;
      expect(steamTotp.fieldType).toBe('secret');
      expect(steamTotp.totpFallbackReason).toBe('unsupported_steam_scheme');
      expect(steamTotp.value).toBe('steam://GEZDGNBVGY3TQOJQ');
      expect(parsed.items[0].warnings).toContain('totp_fallback');

      const hotpField = parsed.items[1].fields.find((f) => f.fieldName === 'totp')!;
      expect(hotpField.fieldType).toBe('secret');
      expect(hotpField.totpFallbackReason).toBe('unsupported_hotp');

      const brokenField = parsed.items[2].fields.find((f) => f.fieldName === 'totp')!;
      expect(brokenField.fieldType).toBe('secret');
      expect(brokenField.totpFallbackReason).toBe('invalid_base32');

      const validField = parsed.items[3].fields.find((f) => f.fieldName === 'totp')!;
      expect(validField.fieldType).toBe('totp');
      expect(validField.totpFallbackReason).toBeUndefined();
      expect(parsed.items[3].fieldTypes).toEqual({ totp: 'totp' });

      // disposeTotpSpec must be called in finally for every parseTotpInput attempt (4 items).
      expect(disposeSpy).toHaveBeenCalledTimes(4);
      const validSpecArg = disposeSpy.mock.calls[3]?.[0];
      expect(validSpecArg).toBeTruthy();
      expect(validSpecArg?.secret.every((byte) => byte === 0)).toBe(true);
    } finally {
      disposeSpy.mockRestore();
    }
  });

  it('normalizes field names, deduplicates collisions, caps at 128 fields, and enforces unique batch secret names', async () => {
    const customFields = Array.from({ length: 135 }, (_, idx) => ({
      name: idx < 3 ? 'API Key!' : idx === 3 ? '123-Numeric' : `Custom Field ${idx}`,
      value: `synth-val-${idx}`,
      type: 0,
    }));

    const payload = {
      encrypted: false,
      items: [
        { type: 1, name: 'Duplicate Title', login: { password: 'p1' }, fields: customFields },
        { type: 1, name: 'duplicate title', login: { password: 'p2' } },
        { type: 1, name: '日本語タイトル', login: { password: 'p3' } },
        { type: 1, name: '🔑🔐', login: { password: 'p4' } },
        { type: 1, name: '1Password Item', login: { password: 'p5' } },
      ],
    };

    const parsed = await parsePasswordManagerImportBytes('caps.json', new TextEncoder().encode(JSON.stringify(payload)));
    expect(parsed.items.map((i) => i.suggestedName)).toEqual([
      'DUPLICATE_TITLE',
      'DUPLICATE_TITLE_2',
      'IMPORTED_LOGIN_1',
      'IMPORTED_LOGIN_2',
      'IMPORTED_1PASSWORD_ITEM',
    ]);
    for (const item of parsed.items) {
      expect(SECRET_NAME_PATTERN.test(item.suggestedName)).toBe(true);
    }

    const big = parsed.items[0];
    expect(big.fields).toHaveLength(MAX_VAULT_FIELDS);
    expect(big.truncatedFieldCount).toBe(1 + 135 - MAX_VAULT_FIELDS);
    expect(big.warnings).toContain('fields_truncated');
    expect(big.fields.slice(0, 5).map((f) => f.fieldName)).toEqual([
      'password',
      'api_key',
      'api_key_2',
      'api_key_3',
      'f_123_numeric',
    ]);
    for (const field of big.fields) {
      expect(VAULT_FIELD_PATTERN.test(field.fieldName)).toBe(true);
    }
  });

  it('resolves conflicts ONLY with skip (default) or rename across existing Vault and sibling batch names (case-insensitive)', () => {
    const batch = [
      { id: '1', suggestedName: 'GITHUB' },
      { id: '2', suggestedName: 'GITHUB_2' },
      { id: '3', suggestedName: 'STRIPE' },
      { id: '4', suggestedName: 'STRIPE', targetName: 'stripe' },
    ];
    const existing = ['GitHub', 'STRIPE_2'];

    // Default strategy is 'skip'
    const skipped = resolveImportConflicts(batch, existing);
    expect(skipped.map((r) => [r.itemId, r.action, r.resolvedName, r.conflict?.kind ?? null])).toEqual([
      ['1', 'skip', 'GITHUB', 'case'],
      ['2', 'import', 'GITHUB_2', null],
      ['3', 'import', 'STRIPE', null],
      ['4', 'skip', 'stripe', 'case'],
    ]);

    // Rename disambiguates against existing Vault names AND previously resolved batch siblings
    const renamed = resolveImportConflicts(batch, existing, 'rename');
    expect(renamed.map((r) => [r.itemId, r.action, r.resolvedName])).toEqual([
      ['1', 'rename', 'GITHUB_2'],
      ['2', 'rename', 'GITHUB_2_2'],
      ['3', 'import', 'STRIPE'],
      ['4', 'rename', 'stripe_3'],
    ]);

    // Even an invalid runtime cast never overwrites — defaults safely to 'skip'
    const forced = resolveImportConflicts(batch, existing, 'overwrite' as unknown as ImportConflictStrategy);
    expect(forced[0].action).toBe('skip');
  });

  it('parses all items past MAX_IMPORT_BATCH_ITEMS (200), exposes exceedsBatchLimit, and clears secrets via disposeParsedImport', async () => {
    const items = Array.from({ length: MAX_IMPORT_BATCH_ITEMS + 5 }, (_, idx) => ({
      type: 1,
      name: `Service ${idx + 1}`,
      login: { username: `u${idx}`, password: `SYNTH_LONG_PASSWORD_VALUE_${idx}` },
    }));

    const parsed = await parsePasswordManagerImportBytes(
      'large.json',
      new TextEncoder().encode(JSON.stringify({ encrypted: false, items })),
    );
    expect(parsed.items).toHaveLength(MAX_IMPORT_BATCH_ITEMS + 5);
    expect(parsed.exceedsBatchLimit).toBe(true);
    expect(parsed.items[0].fields[1].value).toBe('SYNTH_LONG_PASSWORD_VALUE_0');

    disposeParsedImport(parsed);
    for (const item of parsed.items) {
      for (const field of item.fields) {
        expect(field.value).toBe('');
        expect(field).not.toHaveProperty('maskedValue');
      }
    }
    expect(() => disposeParsedImport(null)).not.toThrow();
  });

  it('fails closed with exact typed error codes across unsupported files, bad UTF-8, invalid JSON, unrecognized CSV, empty exports, and file_too_large', async () => {
    await expectImportError(
      parsePasswordManagerImportBytes('notes.txt', new TextEncoder().encode('hello')),
      'unsupported_file_type',
    );
    await expectImportError(
      parsePasswordManagerImportFile({
        name: 'huge.json',
        size: MAX_IMPORT_FILE_BYTES + 1,
        arrayBuffer: async () => new ArrayBuffer(0),
      }),
      'file_too_large',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('bad.json', new Uint8Array([0xc3, 0x28])),
      'invalid_utf8',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('broken.json', new TextEncoder().encode('{not-json')),
      'invalid_json',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('unknown.csv', new TextEncoder().encode('col_a,col_b\n1,2\n')),
      'unrecognized_csv',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('empty.json', new TextEncoder().encode(JSON.stringify({ encrypted: false, items: [] }))),
      'empty_export',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('empty.csv', new TextEncoder().encode('folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp\n')),
      'empty_export',
    );
    await expectImportError(
      parsePasswordManagerImportBytes('bad.1pux', new Uint8Array([1, 2, 3, 4])),
      'corrupt_archive',
    );
  });
});
