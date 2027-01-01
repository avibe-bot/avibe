// Shared wire primitives, refusal table/parser, and JSON request helpers
// for both `/api/mail/mailboxes*` and `/api/mail/friends*`.
import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import type { BotAvatar } from '@/lib/bots';

export const LETTERS_POST_DEADLINE_MS = 30_000;

export type LettersUnavailableReason = 'not_paired' | 'pair_again' | 'not_offered' | 'later';

const UNAVAILABLE_SET: ReadonlySet<string> = new Set<LettersUnavailableReason>([
  'not_paired',
  'pair_again',
  'not_offered',
  'later',
]);

export const COMMON_REFUSAL_CODES = [
  'changed',
  'not_paired',
  'not_offered',
  'pair_again',
  'later',
] as const;

export type CommonLettersRefusalCode = (typeof COMMON_REFUSAL_CODES)[number];

/** Distributes a union of code literals into a discriminated `{ error: C1 } | { error: C2 }` union. */
export type SimpleRefusal<TCode extends string> = TCode extends string ? { error: TCode } : never;

export class LettersApiError<TRefusal extends { error: string }> extends Error {
  readonly status: number;
  readonly refusal: TRefusal;
  /** True when the response carried no structured server `error` code (e.g. 502 HTML, bare 503, broken 200). */
  readonly noServerAnswer: boolean;

  constructor(
    status: number,
    refusal: TRefusal,
    message?: string,
    errorName = 'LettersApiError',
    noServerAnswer = false,
  ) {
    super(message ?? `Letters request refused: ${refusal.error} (${status})`);
    this.name = errorName;
    this.status = status;
    this.refusal = refusal;
    this.noServerAnswer = noServerAnswer;
  }
}

export const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v);

export const nonEmptyStr = (v: unknown): string | null =>
  typeof v === 'string' && v.trim().length > 0 ? v.trim() : null;

export const nullableStr = (v: unknown): string | null =>
  typeof v === 'string' && v.length > 0 ? v : null;

/** The face of a partner on another Avibe, as this one's server has checked it, or nothing at all. A picture comes from this server alone, never from
 *  an address in a letter. */
export function parseFace(raw: unknown): { avatar?: BotAvatar } {
  if (!isRecord(raw)) return {};
  if (raw.kind === 'mascot') return { avatar: { kind: 'mascot' } };
  if (raw.kind === 'emoji' && typeof raw.emoji === 'string' && raw.emoji && typeof raw.hue === 'number') return { avatar: { kind: 'emoji', emoji: raw.emoji, hue: raw.hue } };
  return raw.kind === 'image' && typeof raw.url === 'string' && raw.url.startsWith('/api/mail/face?id=') ? { avatar: { kind: 'image', url: raw.url } } : {};
}

export const strOrEmpty = (v: unknown): string => (typeof v === 'string' ? v : '');

export const wholeNonNegInt = (v: unknown): number | null =>
  typeof v === 'number' && Number.isInteger(v) && v >= 0 ? v : null;

export const optNonNegInt = (v: unknown): number | undefined =>
  typeof v === 'number' && Number.isFinite(v) && v >= 0 ? Math.floor(v) : undefined;

export const parseUnavailableReason = (v: unknown): LettersUnavailableReason | undefined =>
  typeof v === 'string' && UNAVAILABLE_SET.has(v) ? (v as LettersUnavailableReason) : undefined;

export const isTransientUnavailable = (
  available: boolean,
  reason: LettersUnavailableReason | undefined,
): boolean => !available && (reason === 'later' || reason === undefined);

/** Filters an array through `parse`, keeping malformed / unknown-state items out. */
export function parseItems<T>(raw: unknown, parse: (item: unknown) => T | null): T[] {
  if (!Array.isArray(raw)) return [];
  const out: T[] = [];
  for (const item of raw) {
    const parsed = parse(item);
    if (parsed !== null) out.push(parsed);
  }
  return out;
}

/** One refusal parser driven by a table of simple codes plus optional payload extractors. */
export function parseLettersRefusal<TRefusal extends { error: string }>(
  status: number,
  body: unknown,
  simpleCodes: ReadonlySet<string>,
  parameterized?: Record<string, (data: Record<string, unknown>) => TRefusal>,
): TRefusal {
  if (status === 403) return { error: 'forbidden' } as TRefusal;
  if (!isRecord(body) || typeof body.error !== 'string') {
    return (status === 503 ? { error: 'later' } : { error: 'unknown' }) as TRefusal;
  }
  const builder = parameterized?.[body.error];
  if (builder) return builder(body);
  return (simpleCodes.has(body.error) ? { error: body.error } : { error: 'unknown' }) as TRefusal;
}

function raceWithSignal<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) {
    return Promise.reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (err) => {
        signal.removeEventListener('abort', onAbort);
        reject(err);
      },
    );
  });
}

async function readJsonBody(res: Response, signal?: AbortSignal): Promise<unknown> {
  try {
    return await raceWithSignal(res.json(), signal);
  } catch (err) {
    if (signal?.aborted) throw err;
    return null;
  }
}

export async function fetchLettersJson<TRefusal extends { error: string }>(
  path: string,
  init: RequestInit | undefined,
  makeError: (
    status: number,
    refusal: TRefusal,
    message?: string,
    noServerAnswer?: boolean,
  ) => LettersApiError<TRefusal>,
  parseRefusal: (status: number, body: unknown) => TRefusal,
): Promise<{ status: number; body: unknown }> {
  const signal = init?.signal ?? undefined;
  const res = await raceWithSignal(apiFetch(path, init), signal);
  const body = await readJsonBody(res, signal);
  if (!res.ok) {
    const noServerAnswer = res.status !== 403 && (!isRecord(body) || typeof body.error !== 'string');
    throw makeError(res.status, parseRefusal(res.status, body), undefined, noServerAnswer);
  }
  return { status: res.status, body };
}

export const postLettersJson = <TRefusal extends { error: string }>(
  path: string,
  payload: Record<string, unknown>,
  makeError: (
    status: number,
    refusal: TRefusal,
    message?: string,
    noServerAnswer?: boolean,
  ) => LettersApiError<TRefusal>,
  parseRefusal: (status: number, body: unknown) => TRefusal,
  externalSignal?: AbortSignal,
) =>
  withApiDeadline(LETTERS_POST_DEADLINE_MS, externalSignal, (signal) =>
    fetchLettersJson(
      path,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal,
      },
      makeError,
      parseRefusal,
    ),
  );

/** A file of an ordinary mail. Its place on that computer is never told. */
export interface LetterFile {
  name: string;
  size: number;
  /** Its name under `/api/media/`. Null when the file is no longer there. */
  id: string | null;
  /** Set only for a picture, by its own bytes: its size in points. */
  picture: { width: number; height: number } | null;
}

/** A file too large for the letter. It waits at avibe.bot until somebody wants it. */
export interface LargeFile {
  n: number;
  name: string;
  size: number;
  /** `no_room`: this computer has no space for it, `need` bytes are missing; it goes on by itself once there is. `again`: it can only be opened once it was sent again.
   *  `program`: one of a stranger, which is never fetched. */
  state: 'waits' | 'coming' | 'gone' | 'no_room' | 'again' | 'program';
  /** On its way: how many bytes are here already. */
  here?: number;
  /** It is `coming`, and nothing of it has moved for minutes. */
  rests?: boolean;
  need?: number;
  /** It is `gone` because this computer had no space for it in time. */
  noRoom?: boolean;
}

const LARGE_STATES = ['waits', 'coming', 'no_room', 'again', 'program'] as const;

export function parseLargeFiles(raw: unknown): LargeFile[] {
  return parseItems(raw, (item): LargeFile | null => {
    const n = isRecord(item) ? wholeNonNegInt(item.n) : null, name = isRecord(item) ? nonEmptyStr(item.name) : null;
    if (!isRecord(item) || n === null || !name) return null;
    // A word we do not know promises nothing and offers nothing.
    return { n, name, size: wholeNonNegInt(item.size) ?? 0, state: LARGE_STATES.find((state) => state === item.state) ?? 'gone', here: wholeNonNegInt(item.here) ?? 0, rests: item.rests === true, need: wholeNonNegInt(item.need) ?? 0, noRoom: item.no_room === true };
  });
}

export interface LetterAttachments {
  /** There was more than came along. With no text and no file: the mail could not be read. */
  cut: boolean;
  files: LetterFile[];
  /** Larger files that are not here, and until when they can be had. */
  later: LargeFile[];
  laterUntil: string | null;
  missing: { name: string; size: number | null }[];
  /** How many files beyond `missing` stayed behind. */
  moreMissing: number;
}

export function parseLetterAttachments(raw: Record<string, unknown>): LetterAttachments {
  const file = (item: unknown) => {
    const name = isRecord(item) ? nonEmptyStr(item.name) : null;
    return name && isRecord(item) ? { name, size: wholeNonNegInt(item.size) } : null;
  };
  return {
    cut: raw.cut === true,
    files: parseItems(raw.files, (item): LetterFile | null => {
      const known = file(item);
      if (!known || !isRecord(item)) return null;
      const id = typeof item.id === 'string' && /^letter_[0-9A-Z]{26}_[0-9]{1,2}$/.test(item.id) ? item.id : null;
      const width = wholeNonNegInt(item.width), height = wholeNonNegInt(item.height);
      return { name: known.name, size: known.size ?? 0, id, picture: id && width && height ? { width, height } : null };
    }),
    later: parseLargeFiles(raw.later),
    laterUntil: nonEmptyStr(raw.later_until),
    missing: parseItems(raw.missing, file),
    moreMissing: wholeNonNegInt(raw.more_missing) ?? 0,
  };
}
