export const utf8 = new TextEncoder();
export const decodeUtf8 = new TextDecoder('utf-8', { fatal: true });

export function base64url(bytes: Uint8Array): string {
  return btoa(Array.from(bytes, (byte) => String.fromCharCode(byte)).join(''))
    .replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

export function decodeBase64url(text: string): Uint8Array<ArrayBuffer> {
  if (!/^[\w-]+$/.test(text)) throw new Error('Invalid base64url');
  const bytes = Uint8Array.from(atob(text.replaceAll('-', '+').replaceAll('_', '/')), (char) => char.charCodeAt(0));
  if (base64url(bytes) !== text) throw new Error('Noncanonical base64url');
  return bytes;
}

export async function credentialGeneration(credential: string): Promise<string> {
  return base64url(new Uint8Array(await crypto.subtle.digest('SHA-256', decodeBase64url(credential))));
}
