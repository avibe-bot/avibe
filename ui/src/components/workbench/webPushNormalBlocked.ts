/**
 * The plain clause for "the test arrived, but normal notifications would skip
 * you". The server reports a disposition and a policy; both are internal tokens
 * and are never shown. The disposition alone picks one of three clauses (the
 * person signs in again, tries again later, or gets the generic one); anything
 * unrecognized, including a missing disposition, gets the generic one.
 */
export function normalBlockedKey(disposition: string | null | undefined) {
  switch (disposition) {
    case 'authorization_refresh_required':
    case 'revoked':
      return 'workbench.inbox.notifications.normalBlocked.signIn' as const;
    case 'revision_unavailable':
    case 'config_unavailable':
      return 'workbench.inbox.notifications.normalBlocked.later' as const;
    default:
      return 'workbench.inbox.notifications.normalBlocked.other' as const;
  }
}
