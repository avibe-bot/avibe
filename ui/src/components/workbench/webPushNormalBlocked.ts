/**
 * The plain sentence for "the test arrived, but normal notifications would skip
 * you". The server reports a disposition and a policy; both are internal tokens
 * and are never shown. Each pair maps to one catalog key that says what is the
 * case and, where there is one, what the person does. Anything unrecognized
 * (including a missing disposition) gets the generic sentence.
 */
export function normalBlockedKey(
  disposition: string | null | undefined,
  policy: string | null | undefined,
) {
  switch (disposition) {
    case 'authorization_refresh_required':
      return 'workbench.inbox.notifications.normalBlocked.signInAgain' as const;
    case 'revision_unavailable':
      return 'workbench.inbox.notifications.normalBlocked.checkLater' as const;
    case 'revoked':
      return policy === 'organization'
        ? ('workbench.inbox.notifications.normalBlocked.revokedOrganization' as const)
        : ('workbench.inbox.notifications.normalBlocked.revoked' as const);
    case 'config_unavailable':
      return 'workbench.inbox.notifications.normalBlocked.unavailable' as const;
    default:
      return 'workbench.inbox.notifications.normalBlocked.other' as const;
  }
}
