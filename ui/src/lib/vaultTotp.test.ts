import { describe, expect, it } from 'vitest';
import {
  decodeBase32,
  disposeTotpSpec,
  formatTotpCode,
  generateTotpAt,
  parseTotpInput,
} from './vaultTotp';

describe('vaultTotp', () => {
  it('parses raw Base32 and otpauth://totp URIs with issuer/account metadata and matches RFC 6238 vectors', async () => {
    const b32 = parseTotpInput('gezd-gnbv gy3t qojq gezd gnbv gy3t qojq===');
    expect(b32.algorithm).toBe('SHA-1');
    expect(b32.digits).toBe(6);
    expect(b32.period).toBe(30);
    const res = await generateTotpAt(b32, 59);
    expect(res.code).toBe('287082');
    expect(formatTotpCode(res.code)).toBe('287 082');
    expect(res.remainingSeconds).toBe(1);
    disposeTotpSpec(b32);
    expect(Array.from(b32.secret).every((b) => b === 0)).toBe(true);

    const uri = parseTotpInput(
      'otpauth://totp/GitHub:alex%40example.com?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&issuer=GitHub&algorithm=SHA1&digits=8&period=30',
    );
    expect(uri.issuer).toBe('GitHub');
    expect(uri.account).toBe('alex@example.com');
    expect(uri.digits).toBe(8);
    expect((await generateTotpAt(uri, 1_234_567_890)).code).toBe('89005924');
    expect(formatTotpCode('89005924')).toBe('8900 5924');
  });

  it('rejects hotp URIs, non-ASCII lookalikes, impossible Base32 lengths, and negative timestamps', async () => {
    expect(() => parseTotpInput('otpauth://hotp/Test?secret=JBSWY3DPEHPK3PXP')).toThrow('unsupported_otpauth_kind');
    expect(() => decodeBase32('ßßßß')).toThrow('invalid_base32');
    expect(() => decodeBase32('ABC')).toThrow('invalid_base32');
    const spec = parseTotpInput('JBSWY3DPEHPK3PXP');
    await expect(generateTotpAt(spec, -5)).rejects.toThrow('invalid_timestamp');
  });
});
