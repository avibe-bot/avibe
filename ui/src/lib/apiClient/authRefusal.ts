import { ApiError } from './transport';

/** True when a read failed because the caller is no longer authorized (401/403). */
export function isAuthorizationRefusal(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status === 401 || error.status === 403;
  }
  if (error && typeof error === 'object' && 'status' in error) {
    const status = (error as { status?: unknown }).status;
    return status === 401 || status === 403;
  }
  return false;
}
