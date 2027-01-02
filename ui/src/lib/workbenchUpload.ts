import type { TranslationKey } from '@/i18n/types';
import { apiFetch } from './apiFetch';
import {
  canSendWorkForOrigin,
  ensureConfirmedHomeIdentity,
  getConfirmedHomeIdentity,
  isDocumentHomeMismatched,
  isLiveSessionConfirmed,
  isOriginMismatchRejection,
  isRemoteHostContext,
  originHeadersFor,
  parseOwnerKey,
  quarantineRefusedWork,
  type HomeIdentity,
} from './homeIdentity';
import { getLocalSnapshotPrincipal } from './localSnapshots';

// Product safety limit, enforced again by core/workbench_media.py. This is an
// Avibe attachment policy, not an upstream proxy limit.
export const MAX_WORKBENCH_ATTACHMENT_BYTES = 100 * 1024 * 1024;

export type WorkbenchUploadErrorCode =
  | 'empty_file'
  | 'network_error'
  | 'session_not_found'
  | 'too_large'
  | 'upload_failed';

export class WorkbenchUploadError extends Error {
  readonly code: WorkbenchUploadErrorCode;
  readonly status?: number;

  constructor(
    code: WorkbenchUploadErrorCode,
    message: string,
    status?: number,
  ) {
    super(message);
    this.name = 'WorkbenchUploadError';
    this.code = code;
    this.status = status;
  }
}

export type WorkbenchUploadResult = {
  token: string;
  name: string;
  mime: string;
  size: number;
  kind: 'image' | 'file';
  url: string;
  width?: number | null;
  height?: number | null;
};

type ErrorPayload = {
  error?: { code?: string; message?: string };
};

const normalizedErrorCode = (code: unknown): WorkbenchUploadErrorCode => {
  if (code === 'too_large' || code === 'empty_file' || code === 'session_not_found') return code;
  return 'upload_failed';
};

export async function uploadWorkbenchAttachment(
  sessionId: string,
  file: File,
  uploadId: string,
  origin?: HomeIdentity | null,
): Promise<WorkbenchUploadResult> {
  if (file.size === 0) throw new WorkbenchUploadError('empty_file', 'File is empty', 400);
  if (file.size > MAX_WORKBENCH_ATTACHMENT_BYTES) {
    throw new WorkbenchUploadError('too_large', 'File exceeds the attachment size limit', 413);
  }
  const capturedOrigin = origin !== undefined
    ? origin
    : (getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal()));
  if (!isLiveSessionConfirmed() && isRemoteHostContext() && !isDocumentHomeMismatched()) {
    await ensureConfirmedHomeIdentity();
  }
  const effectiveOrigin = capturedOrigin ?? getConfirmedHomeIdentity();
  const qKey = `attachment:${effectiveOrigin ? `${effectiveOrigin.homeMark}:${effectiveOrigin.principal}` : 'unmarked'}:${sessionId}:${uploadId}`;
  if (!canSendWorkForOrigin(effectiveOrigin, qKey)) {
    throw new WorkbenchUploadError('upload_failed', '', 409);
  }

  const form = new FormData();
  form.append('upload_id', uploadId);
  form.append('file', file, file.name);

  const originHeaders = originHeadersFor(effectiveOrigin);
  let response: Response;
  try {
    response = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/attachments`, {
      method: 'POST',
      ...(Object.keys(originHeaders).length > 0 ? { headers: originHeaders } : {}),
      body: form,
    });
  } catch (error) {
    throw new WorkbenchUploadError(
      'network_error',
      error instanceof Error ? error.message : 'Network request failed',
    );
  }
  if (response.status === 403 || response.status === 409) {
    const body = (await response.clone().json().catch(() => null)) as { code?: unknown; error?: unknown } | null;
    const nestedError = body?.error && typeof body.error === 'object'
      ? (body.error as { code?: unknown }).code
      : undefined;
    const code = typeof body?.code === 'string'
      ? body.code
      : typeof body?.error === 'string'
        ? body.error
        : typeof nestedError === 'string'
          ? nestedError
          : null;
    if (isOriginMismatchRejection(response.status, code)) {
      quarantineRefusedWork(qKey);
      throw new WorkbenchUploadError('upload_failed', 'Origin mismatch', response.status);
    }
  }

  let payload: (WorkbenchUploadResult & ErrorPayload) | null;
  try {
    payload = await response.json() as (WorkbenchUploadResult & ErrorPayload) | null;
  } catch (error) {
    throw new WorkbenchUploadError(
      'network_error',
      error instanceof Error ? error.message : 'Upload response could not be read',
    );
  }
  if (!response.ok || !payload?.token) {
    throw new WorkbenchUploadError(
      normalizedErrorCode(payload?.error?.code),
      payload?.error?.message || `Upload failed (${response.status})`,
      response.status,
    );
  }
  return payload;
}

export function workbenchUploadErrorTranslationKey(error: unknown): TranslationKey {
  if (!(error instanceof WorkbenchUploadError)) return 'chat.compose.attachmentFailed';
  if (error.code === 'too_large') return 'chat.compose.attachmentTooLarge';
  if (error.code === 'empty_file') return 'chat.compose.attachmentEmpty';
  if (error.code === 'session_not_found') return 'chat.compose.attachmentSessionUnavailable';
  if (error.code === 'network_error') return 'chat.compose.attachmentNetwork';
  return 'chat.compose.attachmentFailed';
}

export function isWorkbenchUploadRetryable(error: unknown): boolean {
  if (!(error instanceof WorkbenchUploadError)) return true;
  if (error.code === 'network_error') return true;
  return error.code === 'upload_failed' && (error.status == null || error.status >= 500);
}
