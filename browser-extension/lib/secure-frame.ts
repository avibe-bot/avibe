import { asObject } from './manifest-trust';

export type Frame = Record<string, unknown> & { type: string };

export class ChannelError extends Error {
  constructor(readonly code: string) { super(code); }
}

export function parseFrame(text: string): Frame {
  const parsed = asObject(JSON.parse(text));
  if (typeof parsed.type !== 'string' || Object.values(parsed).some((value) => value !== null && typeof value === 'object')) {
    throw new Error('Expected a flat typed frame');
  }
  // JSON.parse accepts duplicates. Match complete string tokens, including escapes.
  const keys = [...text.matchAll(/("(?:[^"\\]|\\.)*")\s*(:)?/g)].filter((match) => match[2]);
  if (keys.length !== Object.keys(parsed).length) throw new Error('Duplicate frame field');
  return parsed as Frame;
}
