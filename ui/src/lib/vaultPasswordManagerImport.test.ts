import { deflateRawSync } from 'node:zlib';
import { describe, expect, it, vi } from 'vitest';

import { MAX_VAULT_FIELDS, VAULT_FIELD_PATTERN } from './vaultFields';
import {
  disposeParsedImport,
  importedItemTags,
  MAX_IMPORT_FILE_BYTES,
  normalizeImportTag,
  normalizeImportTags,
  parsePasswordManagerImportBytes,
  parsePasswordManagerImportFile,
  PasswordManagerImportError,
  resolveImportConflicts,
} from './vaultPasswordManagerImport';
import * as vaultTotp from './vaultTotp';

// RFC 6238 standard test seed (ASCII "12345678901234567890" -> Base32) — 100% synthetic.
const SYNTHETIC_BASE32_SEED = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ';
const SYNTHETIC_TOTP_URI = `otpauth://totp/Example:demo@example.test?secret=${SYNTHETIC_BASE32_SEED}&issuer=Example`;

const SECRET_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;

// Not keys: the armour lines are put together here so that no scanner reads this file as holding one.
const armoured = (kind: string, body: string) =>
  [`-----BEGIN ${kind}PRIVATE KEY-----`, body, `-----END ${kind}PRIVATE KEY-----`, ''].join('\n');
const SYNTHETIC_OPENSSH_KEY = armoured('OPENSSH ', 'SYNTHETIC-NOT-A-KEY-LINE-1\nSYNTHETIC-NOT-A-KEY-LINE-2');
const SYNTHETIC_PKCS8_KEY = armoured('', 'SYNTHETIC-NOT-A-KEY-PKCS8');
const SYNTHETIC_PUBLIC_KEY = 'ssh-ed25519 AAAASYNTHETICNOTAKEY deploy@example.test';
// The card networks' published test number.
const SYNTHETIC_CARD_NUMBER = '4111111111111111';

/** `depth` empty arrays inside one another: it holds nothing, but deeper than the reader follows. */
function bottomless(depth: number): unknown {
  let value: unknown = [];
  for (let i = 0; i < depth; i += 1) value = [value];
  return value;
}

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
  it('parses supported categories, maps encrypted notes/urls/totp, sets defaults, reports what cannot come in and leaves deleted items out', async () => {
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
                  // Archived is kept: listed like any other, with the tag `archived`.
                  {
                    state: 'archived',
                    categoryUuid: '001',
                    overview: { title: 'Old Login', tags: ['Work Team'] },
                    details: { password: 'SYNTH_OLD_PW' },
                  },
                  // Deleted: left out without a word, and out of the count.
                  { state: 'active', trashed: true, categoryUuid: '001', overview: { title: 'Trashed Login' }, details: { password: 'x' } },
                  {
                    state: 'active',
                    categoryUuid: '002',
                    overview: { title: 'Visa Card' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'cardholder', title: 'cardholder name', value: { string: 'DEMO HOLDER' } },
                            { id: 'type', title: 'type', value: { creditCardType: 'visa' } },
                            { id: 'ccnum', title: 'number', value: { creditCardNumber: SYNTHETIC_CARD_NUMBER } },
                            { id: 'cvv', title: 'verification number', value: { concealed: '123' } },
                            { id: 'expiry', title: 'expiry date', value: { monthYear: 202812 } },
                            { id: 'validFrom', title: 'valid from', value: { monthYear: 202401 } },
                          ],
                        },
                      ],
                    },
                  },
                  // Every kind that has fields comes in as an ordinary item.
                  {
                    state: 'active',
                    categoryUuid: '004',
                    overview: { title: 'My Identity' },
                    details: {
                      sections: [
                        {
                          title: 'Identification',
                          fields: [
                            { id: 'firstname', title: 'first name', value: { string: 'Demo' } },
                            { id: 'address', title: 'address', value: { address: { street: '1 Test Street', city: 'Testville', country: 'tt', zip: '0000', state: '' } } },
                          ],
                        },
                      ],
                    },
                  },
                  // Nothing but an attached file: it stays out, and says why.
                  {
                    state: 'active',
                    categoryUuid: '006',
                    overview: { title: 'Passport PDF' },
                    details: { documentAttributes: { fileName: 'passport.pdf', documentId: 'doc_1', decryptedSize: 3 } },
                  },
                  {
                    state: 'active',
                    categoryUuid: '101',
                    overview: { title: 'Checking Bank' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'accountNo', title: 'account number', value: { string: '000123456789' } },
                            { id: 'telephonePin', title: 'PIN', value: { concealed: '0000' } },
                          ],
                        },
                      ],
                    },
                  },
                  {
                    state: 'active',
                    categoryUuid: '114',
                    overview: { title: 'Deploy SSH Key' },
                    details: {
                      sections: [
                        {
                          fields: [
                            {
                              id: 'private_key',
                              title: 'private key',
                              value: {
                                sshKey: {
                                  privateKey: SYNTHETIC_PKCS8_KEY,
                                  metadata: {
                                    privateKey: SYNTHETIC_OPENSSH_KEY,
                                    publicKey: SYNTHETIC_PUBLIC_KEY,
                                    fingerprint: 'SHA256:synthetic-fingerprint',
                                    keyType: 'ed25519',
                                  },
                                },
                              },
                            },
                          ],
                        },
                      ],
                    },
                  },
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
                  {
                    state: 'active',
                    categoryUuid: '109',
                    overview: { title: 'Home Wifi' },
                    details: {
                      sections: [
                        {
                          fields: [
                            { id: 'network_name', title: 'network name', value: { string: 'demo-net' } },
                            { id: 'password', title: 'password', value: { concealed: 'SYNTH_WIFI_PW' } },
                          ],
                        },
                      ],
                    },
                  },
                  // A kind this reader has no name for.
                  {
                    state: 'active',
                    categoryUuid: '199',
                    overview: { title: 'Later Kind Of Item' },
                    details: { sections: [{ fields: [{ id: 'f1', title: 'code', value: { concealed: 'SYNTH_LATER' } }] }] },
                  },
                  // Fields and a file: the item comes in, and says that the file did not.
                  {
                    state: 'active',
                    categoryUuid: '006',
                    overview: { title: 'Scan With Notes' },
                    details: {
                      notesPlain: 'Synthetic note beside a scan',
                      documentAttributes: { fileName: 'scan.pdf', documentId: 'doc_2', decryptedSize: 3 },
                    },
                  },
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
    expect(parsed.sourceTag).toBe('1password');
    expect(parsed).not.toHaveProperty('exceedsBatchLimit');
    expect(parsed.items).toHaveLength(15);
    // 20 in the file, one of them deleted.
    expect(parsed.totalCount).toBe(19);
    expect(parsed.items.length + parsed.skipped.length).toBe(parsed.totalCount);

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

    const archived = parsed.items[7];
    expect(archived.title).toBe('Old Login');
    expect(archived.tags).toEqual(['work-team', 'archived']);

    const card = parsed.items[8];
    expect(card.category).toBe('payment_card');
    expect(card.suggestedName).toBe('VISA_CARD');
    expect(card.defaultField).toBe('number');
    expect(card.fieldTypes).toEqual({});
    expect(card.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['number', SYNTHETIC_CARD_NUMBER],
      ['expiry', '12/2028'],
      ['cvv', '123'],
      ['holder', 'DEMO HOLDER'],
      ['type', 'visa'],
      ['valid_from', '01/2024'],
    ]);

    const titled = (title: string) => parsed.items.find((item) => item.title === title)!;

    const identity = titled('My Identity');
    expect(identity.category).toBe('other');
    expect(identity.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['first_name', 'Demo'],
      ['address', '1 Test Street, Testville, 0000, tt'],
    ]);
    expect(identity.defaultField).toBe('first_name');

    const bank = titled('Checking Bank');
    expect(bank.category).toBe('other');
    expect(bank.fields.map((f) => f.fieldName)).toEqual(['account_number', 'pin']);

    const wifi = titled('Home Wifi');
    expect(wifi.category).toBe('other');
    expect(wifi.suggestedName).toBe('HOME_WIFI');
    expect(wifi.defaultField).toBe('password');

    expect(titled('Later Kind Of Item').fields.map((f) => [f.fieldName, f.value])).toEqual([['code', 'SYNTH_LATER']]);

    const scan = titled('Scan With Notes');
    expect(scan.fields.map((f) => f.fieldName)).toEqual(['notes']);
    expect(scan.unreadFields).toEqual(['scan.pdf']);
    expect(scan.warnings).toContain('fields_unread');

    const sshKey = titled('Deploy SSH Key');
    expect(sshKey.category).toBe('ssh_key');
    expect(sshKey.suggestedName).toBe('DEPLOY_SSH_KEY');
    expect(sshKey.defaultField).toBe('private_key');
    // The OpenSSH form is the one kept, with its line breaks.
    expect(sshKey.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['private_key', SYNTHETIC_OPENSSH_KEY],
      ['public_key', SYNTHETIC_PUBLIC_KEY],
      ['fingerprint', 'SHA256:synthetic-fingerprint'],
    ]);

    expect(parsed.items.some((item) => item.title === 'Trashed Login')).toBe(false);
    // What stays out: the wallet for its own road, a passkey with nothing else, a thing that is only a
    // file (named), and what is empty.
    expect(parsed.skipped.map((s) => [s.title, s.reason, s.unreadFields])).toEqual([
      ['Passport PDF', 'fields_unread', ['passport.pdf']],
      ['Solana Seed', 'dedicated_key_flow', undefined],
      ['Passkey Only Site', 'dedicated_key_flow', undefined],
      ['Empty Note', 'empty', undefined],
    ]);
  });

  it('reads an email field in both its shapes, keeps one plain value of a kind it does not know, and says which fields it could not read', async () => {
    const archive = build1puxArchive({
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
                  overview: { title: 'Mail Demo' },
                  details: {
                    loginFields: [{ designation: 'password', value: 'SYNTH_PW', fieldType: 'P' }],
                    sections: [
                      {
                        title: 'More',
                        fields: [
                          { title: 'Recovery email', id: 'f1', value: { email: { email_address: 'recovery@example.test', provider: 'example' } } },
                          { title: 'Old email', id: 'f2', value: { email: 'old@example.test' } },
                          { title: 'No provider', id: 'f3', value: { email: { email_address: 'plain@example.test', provider: null } } },
                          { title: 'Later kind', id: 'f4', value: { somethingNew: 'kept-as-it-stands' } },
                          { title: 'Later number', id: 'f5', value: { somethingCounted: 42 } },
                          { title: 'Sign in with', id: 'f6', value: { ssoLogin: { provider: 'example', item: { vault: 'v', id: 'i' } } } },
                          { title: 'Contract', id: 'f7', value: { file: { fileName: 'contract.pdf', documentId: 'doc1', decryptedSize: 10 } } },
                          { title: 'Related', id: 'f8', value: { reference: 'someitemuuid' } },
                          { title: 'Empty', id: 'f9', value: { string: '' } },
                          { title: 'Empty email', id: 'f10', value: { email: { email_address: '', provider: null } } },
                          { title: 'Born', id: 'f11', value: { date: 946728000 } },
                          { title: 'Bottomless', id: 'f12', value: { somethingNested: bottomless(200) } },
                          { title: 'Hollow', id: 'f13', value: { somethingNested: { a: [null, '', { b: null }] } } },
                        ],
                      },
                    ],
                  },
                },
                {
                  state: 'active',
                  categoryUuid: '005',
                  overview: { title: 'Plain One' },
                  details: { password: 'SYNTH_PLAIN_PW' },
                },
              ],
            },
          ],
        },
      ],
    });

    const parsed = await parsePasswordManagerImportBytes('kinds.1pux', archive);
    const item = parsed.items[0];
    expect(item.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['password', 'SYNTH_PW'],
      // The address under the field's own name, its provider beside it.
      ['recovery_email', 'recovery@example.test'],
      ['recovery_email_provider', 'example'],
      ['old_email', 'old@example.test'],
      ['no_provider', 'plain@example.test'],
      ['later_kind', 'kept-as-it-stands'],
      ['later_number', '42'],
      // Seconds as the export has them: the day depends on a time zone it does not name.
      ['born', '946728000'],
    ]);
    // An attachment and a kind that is no plain value are named, not dropped; a pointer to another item
    // and empty fields are passed over. Labels only: nothing of their content.
    // What is nested deeper than any export goes is named too, and followed no further; what holds
    // nothing at any depth is passed over like any empty field.
    expect(item.unreadFields).toEqual(['Sign in with', 'Contract', 'Bottomless']);
    expect(item.warnings).toContain('fields_unread');

    expect(parsed.items[1].unreadFields).toEqual([]);
    expect(parsed.items[1].warnings).not.toContain('fields_unread');
  });

  it('an item that holds only what cannot be read is never called empty', async () => {
    const field = (title: string, value: unknown) => ({ title, id: title, value });
    const item = (title: string, categoryUuid: string, ...fields: unknown[]) => ({
      state: 'active',
      categoryUuid,
      overview: { title },
      details: { sections: [{ title: 's', fields }] },
    });
    const parsed = await parsePasswordManagerImportBytes(
      'only.1pux',
      build1puxArchive({
        accounts: [
          {
            attrs: {},
            vaults: [
              {
                attrs: { name: 'P' },
                items: [
                  item('A note with a file', '003', field('Contract', { file: { fileName: 'a.pdf', documentId: 'x' } })),
                  item('Nothing at all', '003', field('blank', { string: '' })),
                  item('Sign in with only', '001', field('Sign in with', { ssoLogin: { provider: 'example' } })),
                  // A passkey and a file: both are said, not the passkey alone.
                  item(
                    'Passkey and a file',
                    '001',
                    field('Passkey', { passkey: { credentialId: 'pk' } }),
                    field('Scan', { file: { fileName: 'scan.png', documentId: 'y' } }),
                  ),
                  // A bare number or a list is no value a 1PUX field has: named, not passed over.
                  item('Odd values', '005', field('password', { concealed: 'SYNTH_PW' }), field('Count', 7), field('List', ['a']), field('Nil', null)),
                ],
              },
            ],
          },
        ],
      }),
    );
    expect(parsed.items.map((each) => [each.title, each.unreadFields])).toEqual([['Odd values', ['Count', 'List']]]);
    expect(parsed.skipped.map((each) => [each.title, each.reason, each.unreadFields])).toEqual([
      ['A note with a file', 'fields_unread', ['Contract']],
      ['Nothing at all', 'empty', undefined],
      ['Sign in with only', 'fields_unread', ['Sign in with']],
      ['Passkey and a file', 'dedicated_key_flow', ['Scan']],
    ]);
    expect(parsed.items.length + parsed.skipped.length).toBe(parsed.totalCount);
  });
});

describe('1Password .csv parser', () => {
  it('handles UTF-8 BOM, multiline quoted notes, TOTP, tags, archived and deleted rows, and custom columns', async () => {
    const csv = [
      '\uFEFFTitle,Username,Password,OTPAuth,URL,Notes,Type,Tags,Archived,Trashed,Environment',
      `"Portal Demo",alice,"SYNTH_PW_01","${SYNTHETIC_TOTP_URI}",https://portal.example.test,"Line 1\nLine 2",Login,"skill:ops; Team Alpha",false,false,staging`,
      'Archived One,bob,SYNTH_PW_02,,https://old.example.test,,Login,Team Alpha,true,false,',
      'Deleted One,eve,SYNTH_PW_03,,https://gone.example.test,,Login,,false,true,',
      'SSH Item,,,,,,SSH Key,,,,',
      'Card Item,,,,,,Credit Card,,,,',
      'Router Item,,SYNTH_WIFI_PW,,,,Wireless Router,,,,',
    ].join('\n');

    const parsed = await parsePasswordManagerImportBytes('1p-export.csv', new TextEncoder().encode(csv));
    expect(parsed.format).toBe('onepassword_csv');
    expect(parsed.sourceTag).toBe('1password');
    expect(parsed.items).toHaveLength(3);
    // Six rows, one of them deleted.
    expect(parsed.totalCount).toBe(5);

    const item = parsed.items[0];
    expect(item.suggestedName).toBe('PORTAL_DEMO');
    expect(item.description).toBeNull();
    expect(item.policy).toBeNull();
    expect(item.tags).toEqual(['ops', 'team-alpha']);
    expect(item.fieldTypes).toEqual({ totp: 'totp' });
    expect(item.fields.find((f) => f.fieldName === 'notes')?.value).toBe('Line 1\nLine 2');
    expect(item.fields.find((f) => f.fieldName === 'environment')?.value).toBe('staging');
    expect(parsed.items[1].title).toBe('Archived One');
    expect(parsed.items[1].tags).toEqual(['team-alpha', 'archived']);
    // Any other kind of row comes in with the columns it has.
    expect(parsed.items[2].category).toBe('other');
    expect(parsed.items[2].fields.map((f) => [f.fieldName, f.value])).toEqual([['password', 'SYNTH_WIFI_PW']]);
    // A CSV export has no column for a key or a card's number.
    expect(parsed.skipped.map((s) => [s.title, s.reason])).toEqual([
      ['SSH Item', 'unsupported_category'],
      ['Card Item', 'unsupported_category'],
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

  it('parses personal & org Bitwarden JSON, folders/collections as safe tags, custom fields, passkeys, cards, SSH keys, and skips', async () => {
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
            { name: 'Linked With Value', value: 'never read', type: 3, linkedId: 101 },
            { name: 'Later Kind', value: 'kept-all-the-same', type: 7 },
            { name: 'Object Value', value: { nested: true }, type: 0 },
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
        {
          id: 'i4',
          type: 3,
          name: 'Corp Card',
          deletedDate: null,
          card: {
            cardholderName: 'DEMO HOLDER',
            brand: 'Visa',
            number: SYNTHETIC_CARD_NUMBER,
            expMonth: '3',
            expYear: '2029',
            code: '321',
          },
        },
        {
          id: 'i5',
          type: 4,
          name: 'Passport ID',
          deletedDate: null,
          identity: {
            title: 'Dr',
            firstName: 'Demo',
            middleName: null,
            lastName: 'Person',
            address1: '1 Test Street',
            address2: null,
            city: 'Testville',
            passportNumber: 'X0000000',
            licenseNumber: '',
          },
        },
        {
          id: 'i6',
          type: 5,
          name: 'Prod SSH',
          deletedDate: null,
          sshKey: {
            privateKey: SYNTHETIC_OPENSSH_KEY,
            publicKey: SYNTHETIC_PUBLIC_KEY,
            keyFingerprint: 'SHA256:synthetic-fingerprint',
          },
        },
        { id: 'i7', type: 1, name: 'Deleted Login', deletedDate: '2026-10-01T00:00:00Z', login: { password: 'x' } },
        // A kind of item that came later: its own object is read by its keys.
        {
          id: 'i8',
          type: 9,
          name: 'Later Bank',
          deletedDate: null,
          bankAccount: { bankName: 'Demo Bank', accountNumber: '000123', pin: 1234, branch: { city: 'Testville' } },
          attachments: [{ id: 'a1', fileName: 'statement.pdf' }],
        },
        { id: 'i9', type: 9, name: 'Only A File', deletedDate: null, attachments: [{ id: 'a2', fileName: 'only.bin' }] },
      ],
    };

    const parsed = await parsePasswordManagerImportBytes(
      'bitwarden-export.json',
      new TextEncoder().encode(JSON.stringify(payload)),
    );
    expect(parsed.format).toBe('bitwarden_json');
    expect(parsed.sourceTag).toBe('bitwarden');
    expect(parsed.items).toHaveLength(6);
    // Nine in the file, one of them deleted.
    expect(parsed.totalCount).toBe(8);
    expect(parsed.items.length + parsed.skipped.length).toBe(parsed.totalCount);
    const titled = (title: string) => parsed.items.find((item) => item.title === title)!;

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
    // Only a linked field has no value of its own; a kind this reader does not know yet keeps its value.
    expect(gh.fields.find((f) => f.fieldName === 'later_kind')?.value).toBe('kept-all-the-same');
    expect(gh.fields.some((f) => f.fieldName === 'linked_with_value' || f.fieldName === 'object_value')).toBe(false);
    // A value that is no plain value is not what Bitwarden writes: the item says that it was not imported.
    expect(gh.unreadFields).toEqual(['Object Value']);
    expect(gh.warnings).toContain('fields_unread');
    expect(parsed.items[1].unreadFields).toEqual([]);

    expect(parsed.items[1].category).toBe('secure_note');
    expect(parsed.items[1].defaultField).toBe('notes');

    const card = parsed.items[2];
    expect(card.category).toBe('payment_card');
    expect(card.suggestedName).toBe('CORP_CARD');
    expect(card.defaultField).toBe('number');
    expect(card.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['number', SYNTHETIC_CARD_NUMBER],
      ['expiry', '03/2029'],
      ['cvv', '321'],
      ['holder', 'DEMO HOLDER'],
      ['brand', 'Visa'],
    ]);

    const sshKey = titled('Prod SSH');
    expect(sshKey.category).toBe('ssh_key');
    expect(sshKey.defaultField).toBe('private_key');
    expect(sshKey.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['private_key', SYNTHETIC_OPENSSH_KEY],
      ['public_key', SYNTHETIC_PUBLIC_KEY],
      ['fingerprint', 'SHA256:synthetic-fingerprint'],
    ]);

    // An identity is an ordinary item: every plain value under its own key, the empty ones left out.
    const identity = titled('Passport ID');
    expect(identity.category).toBe('other');
    expect(identity.suggestedName).toBe('PASSPORT_ID');
    expect(identity.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['title', 'Dr'],
      ['first_name', 'Demo'],
      ['last_name', 'Person'],
      ['address1', '1 Test Street'],
      ['city', 'Testville'],
      ['passport_number', 'X0000000'],
    ]);
    expect(identity.unreadFields).toEqual([]);

    // So is a kind that came later; what is no plain value, and an attachment, are named.
    const later = titled('Later Bank');
    expect(later.category).toBe('other');
    expect(later.fields.map((f) => [f.fieldName, f.value])).toEqual([
      ['bank_name', 'Demo Bank'],
      ['account_number', '000123'],
      ['pin', '1234'],
    ]);
    expect(later.unreadFields).toEqual(['branch', 'statement.pdf']);

    expect(parsed.skipped.map((s) => [s.title, s.reason, s.unreadFields])).toEqual([
      ['Passkey Only Account', 'dedicated_key_flow', undefined],
      ['Only A File', 'fields_unread', ['only.bin']],
    ]);
  });
});

describe('Bitwarden .csv parser', () => {
  it('parses Bitwarden CSV columns, multiline Key: Value custom fields, and multiple URIs safely', async () => {
    const csv = [
      'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp',
      `"SKILL:Cloud Ops",0,login,"AWS Console","Root hint","Account ID: 123456789012\nEndpoint: https://sso.example.test:8443/app\nBlankField: ",0,"https://a.example.test/x?q=1,2,https://b.example.test",admin,SYNTH_AWS_PW,"${SYNTHETIC_TOTP_URI}"`,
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

  it('keeps every line of a custom field of several lines: the empty ones and one that ends in a colon', async () => {
    const csv = [
      'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp',
      `,0,login,"Multi Line","","Token: first\n\nsecond\nends with a colon:\n\nRegion: eu\n",0,https://m.example.test,u,SYNTH_PW,`,
    ].join('\n');

    const parsed = await parsePasswordManagerImportBytes('bw-lines.csv', new TextEncoder().encode(csv));
    const fields = parsed.items[0].fields;
    // Not one byte of a sealed value is dropped: a changed credential is a broken one.
    expect(fields.find((f) => f.fieldName === 'token')?.value).toBe('first\n\nsecond\nends with a colon:\n');
    expect(fields.find((f) => f.fieldName === 'region')?.value).toBe('eu\n');
    expect(fields.some((f) => f.fieldName.startsWith('ends_with'))).toBe(false);
  });

  it('refuses a CSV with broken quoting whole instead of importing what a guess recovers', async () => {
    // The password's quote is never closed, so the next row would be read into it.
    const csv = [
      'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp',
      ',0,login,First,"","",0,https://a.example.test,u,"SYNTH_UNTERMINATED_PW,',
      ',0,login,Second,"","",0,https://b.example.test,u,SYNTH_PW_2,',
    ].join('\n');
    await expectImportError(
      parsePasswordManagerImportBytes('bw-broken.csv', new TextEncoder().encode(csv)),
      'malformed_csv',
    );

    const onePassword = ['Title,Username,Password,Notes', 'First,u,"SYNTH"TRAILING,note', 'Second,u,SYNTH_PW_2,'].join('\n');
    await expectImportError(
      parsePasswordManagerImportBytes('1p-broken.csv', new TextEncoder().encode(onePassword)),
      'malformed_csv',
    );
  });

  it('refuses a CSV whose rows are not as wide as its header, or that has a value in a column without a name', async () => {
    const parse = (name: string, lines: string[]) =>
      parsePasswordManagerImportBytes(name, new TextEncoder().encode(lines.join('\n')));

    // One comma too many: `second` would be read as the notes and `note` dropped.
    await expectImportError(parse('1p-wide.csv', ['Title,Username,Password,Notes', 'Demo,u,first,second,note']), 'malformed_csv');
    // One too few: the password would be read as the notes' neighbour, or not at all.
    await expectImportError(parse('1p-narrow.csv', ['Title,Username,Password,Notes', 'Demo,u,SYNTH_PW']), 'malformed_csv');
    await expectImportError(
      parse('bw-wide.csv', [
        'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp',
        ',0,login,Good,,,0,https://a.example.test,u,SYNTH_PW,',
        ',0,login,Bad,,,0,https://b.example.test,u,SYNTH,PW,',
      ]),
      'malformed_csv',
    );
    // A value nothing can name is not dropped quietly either.
    await expectImportError(parse('1p-nameless.csv', ['Title,Username,Password,,Notes', 'Demo,u,SYNTH_PW,stray,note']), 'malformed_csv');
    // No content of a cell is in the message.
    await expect(parse('1p-wide.csv', ['Title,Username,Password,Notes', 'Demo,u,first,second,note'])).rejects.toThrow(
      'CSV data row 1 has 5 columns where the header has 4.',
    );

    // An empty column a spreadsheet left behind harms nothing.
    const kept = await parse('1p-trailing.csv', ['Title,Username,Password,Notes,', 'Demo,u,SYNTH_PW,note,', 'Other,v,SYNTH_PW_2,,']);
    expect(kept.items.map((item) => item.suggestedName)).toEqual(['DEMO', 'OTHER']);
    expect(kept.items[0].fields.map((f) => f.fieldName)).toEqual(['username', 'password', 'notes']);
  });

  it('reads or keeps every cell that holds a value: a column named twice, one it does not know, a cell that is no list of fields', async () => {
    const parse = (name: string, lines: string[]) =>
      parsePasswordManagerImportBytes(name, new TextEncoder().encode(lines.join('\n')));
    const fieldsOf = (item: { fields: Array<{ fieldName: string; value: string }> }) =>
      item.fields.map((f) => [f.fieldName, f.value]);

    // 1Password: the second password, and the one-time password beside the otpauth address, come along.
    const onePassword = await parse('1p-twice.csv', [
      'Title,Username,Password,Password,OTPAuth,One-time password,Notes',
      `Demo,u,SYNTH_PW_A,SYNTH_PW_B,"${SYNTHETIC_TOTP_URI}",SYNTH_SECOND_OTP,note`,
    ]);
    expect(fieldsOf(onePassword.items[0])).toEqual([
      ['username', 'u'],
      ['password', 'SYNTH_PW_A'],
      ['totp', SYNTHETIC_TOTP_URI],
      ['notes', 'note'],
      ['password_2', 'SYNTH_PW_B'],
      ['one_time_password', 'SYNTH_SECOND_OTP'],
    ]);

    // Bitwarden's columns are fixed: one named twice is damage, one this reader does not know is kept.
    const bitwardenHeader = 'folder,favorite,type,name,notes,fields,reprompt,login_uri,login_username,login_password,login_totp';
    await expectImportError(
      parse('bw-twice.csv', [`${bitwardenHeader},login_password`, ',0,login,Demo,,,0,https://a.example.test,u,SYNTH_PW_A,,SYNTH_PW_B']),
      'malformed_csv',
    );
    const bitwarden = await parse('bw-more.csv', [
      `${bitwardenHeader},recovery_code`,
      ',1,login,Demo,,"no field begins this cell\nToken: looks like one",1,https://a.example.test,u,SYNTH_PW,,SYNTH_RECOVERY',
    ]);
    expect(fieldsOf(bitwarden.items[0])).toEqual([
      ['username', 'u'],
      ['password', 'SYNTH_PW'],
      ['url', 'https://a.example.test'],
      // Not what the exporter writes, so nothing of it is guessed at or lost.
      ['fields', 'no field begins this cell\nToken: looks like one'],
      ['recovery_code', 'SYNTH_RECOVERY'],
    ]);
  });
});

describe('TOTP validation, fallback, disposal, field caps, names, same-name rule & error union', () => {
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

  it('names an item from the main part of its site only when its title gives no name', async () => {
    const login = (name: string, uri: string | null) => ({
      type: 1,
      name,
      login: { password: 'SYNTH_PW', uris: uri ? [{ uri }] : [] },
    });
    const payload = {
      encrypted: false,
      items: [
        login('阿里云 主账号', 'https://signin.aliyun.com/login.htm?callback=https%3A%2F%2Fprivate.example.test'),
        login('阿里云 子账号', 'https://ram.console.aliyun.com/users/secret-user'),
        login('淘宝', 'login.taobao.com/member/login.jhtml'),
        login('英国银行', 'https://online.example.co.uk/accounts/12345678'),
        login('GitHub 工作', 'https://enterprise.example.test'),
        login('路由器', 'http://192.168.1.1/admin'),
        login('本机', 'http://localhost:8080/'),
        login('安卓应用', 'androidapp://com.example.app'),
        login('中文域名', 'https://www.xn--fiq228c5hs.com/'),
        login('没有网址', null),
      ],
    };

    const parsed = await parsePasswordManagerImportBytes('names.json', new TextEncoder().encode(JSON.stringify(payload)));
    expect(parsed.items.map((i) => i.suggestedName)).toEqual([
      'ALIYUN',
      'ALIYUN_2',
      'TAOBAO',
      'EXAMPLE',
      // A title with a Latin letter stays the source of the name.
      'GITHUB',
      // No main domain to take: an address, a single label, another scheme, punycode, nothing at all.
      'IMPORTED_LOGIN_1',
      'IMPORTED_LOGIN_2',
      'IMPORTED_LOGIN_3',
      'IMPORTED_LOGIN_4',
      'IMPORTED_LOGIN_5',
    ]);
    // Nothing of a subdomain, a path or a query reaches the name, which is not sealed.
    for (const item of parsed.items) {
      expect(item.suggestedName).not.toMatch(/SIGNIN|RAM|CONSOLE|LOGIN_HTM|CALLBACK|PRIVATE|SECRET|MEMBER|ONLINE|ACCOUNTS|12345678|ADMIN/);
      expect(SECRET_NAME_PATTERN.test(item.suggestedName)).toBe(true);
    }
  });

  it('gives many items of one title their names in order, passing over a name another item has', async () => {
    const login = (name: string) => ({ type: 1, name, login: { password: 'SYNTH_PW' } });
    const payload = {
      encrypted: false,
      items: [
        login('Dup 3'),
        ...Array.from({ length: 5000 }, () => login('Dup')),
        login('日本'),
        login('Imported Login 2'),
        login('中文'),
        login('한국'),
      ],
    };

    const parsed = await parsePasswordManagerImportBytes('same.json', new TextEncoder().encode(JSON.stringify(payload)));
    const names = parsed.items.map((i) => i.suggestedName);
    // DUP_3 belongs to the first item, so the run of DUP goes ..., DUP_2, DUP_4, ...
    expect(names.slice(0, 5)).toEqual(['DUP_3', 'DUP', 'DUP_2', 'DUP_4', 'DUP_5']);
    expect(names[5000]).toBe('DUP_5001');
    expect(names.slice(5001)).toEqual(['IMPORTED_LOGIN_1', 'IMPORTED_LOGIN_2', 'IMPORTED_LOGIN_3', 'IMPORTED_LOGIN_4']);
    expect(new Set(names.map((name) => name.toLowerCase())).size).toBe(names.length);

    // The same holds for names the Vault has: the next free one, each once.
    const resolved = resolveImportConflicts(
      [...Array.from({ length: 3000 }, (_, idx) => ({ id: String(idx), suggestedName: 'A' })), { id: 'last', suggestedName: 'a_4' }],
      ['A', 'a_3'],
    );
    expect(resolved.slice(0, 3).map((r) => r.resolvedName)).toEqual(['A_2', 'A_4', 'A_5']);
    expect(resolved[2999].resolvedName).toBe('A_3002');
    expect(resolved[3000]).toEqual({ itemId: 'last', originalName: 'a_4', resolvedName: 'a_4_2', conflict: { kind: 'case', existing: 'A_4' } });
    expect(new Set(resolved.map((r) => r.resolvedName.toLowerCase())).size).toBe(resolved.length);
  });

  it('never overwrites a name the Vault has: it marks it and gives the next free name', () => {
    const batch = [
      { id: '1', suggestedName: 'GITHUB' },
      { id: '2', suggestedName: 'GITHUB_2' },
      { id: '3', suggestedName: 'STRIPE' },
      { id: '4', suggestedName: 'STRIPE', targetName: 'stripe' },
    ];
    const existing = ['GitHub', 'STRIPE_2'];

    // Against the Vault's names and the items before it, without regard to case.
    const resolved = resolveImportConflicts(batch, existing);
    expect(resolved.map((r) => [r.itemId, r.originalName, r.resolvedName, r.conflict?.kind ?? null])).toEqual([
      ['1', 'GITHUB', 'GITHUB_2', 'case'],
      ['2', 'GITHUB_2', 'GITHUB_2_2', 'taken'],
      ['3', 'STRIPE', 'STRIPE', null],
      ['4', 'stripe', 'stripe_3', 'case'],
    ]);
    for (const resolution of resolved) {
      expect(resolution).not.toHaveProperty('action');
      expect(existing).not.toContain(resolution.resolvedName);
    }
    // There is no third argument that could ask for anything else.
    expect(resolveImportConflicts.length).toBe(2);

    // A free name is left alone.
    expect(resolveImportConflicts([{ id: '9', suggestedName: 'NEW_ONE' }], existing)).toEqual([
      { itemId: '9', originalName: 'NEW_ONE', resolvedName: 'NEW_ONE', conflict: null },
    ]);
  });

  it('tags every item with its source first, once', () => {
    expect(importedItemTags({ sourceTag: '1password' }, { tags: ['work', 'infra'] })).toEqual(['1password', 'work', 'infra']);
    expect(importedItemTags({ sourceTag: 'bitwarden' }, { tags: ['work', 'bitwarden'] })).toEqual(['bitwarden', 'work']);
    expect(importedItemTags({ sourceTag: 'bitwarden' }, { tags: [] })).toEqual(['bitwarden']);
  });

  it('takes an export of any size whole, and clears secrets via disposeParsedImport', async () => {
    const items = Array.from({ length: 1205 }, (_, idx) => ({
      type: 1,
      name: `Service ${idx + 1}`,
      login: { username: `u${idx}`, password: `SYNTH_LONG_PASSWORD_VALUE_${idx}` },
    }));

    const parsed = await parsePasswordManagerImportBytes(
      'large.json',
      new TextEncoder().encode(JSON.stringify({ encrypted: false, items })),
    );
    expect(parsed.items).toHaveLength(1205);
    expect(parsed.totalCount).toBe(1205);
    expect(parsed).not.toHaveProperty('exceedsBatchLimit');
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
    // A file that holds nothing but deleted items has nothing to import.
    await expectImportError(
      parsePasswordManagerImportBytes(
        'deleted-only.json',
        new TextEncoder().encode(JSON.stringify({ encrypted: false, items: [{ type: 1, name: 'Gone', deletedDate: '2026-10-01T00:00:00Z', login: { password: 'x' } }] })),
      ),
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
