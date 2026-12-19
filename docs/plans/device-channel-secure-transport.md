# Native device secure transport (#5199)

## Change contract

The native device channel must use authenticated, instance-terminated iroh
transport for credentialed requests and private data. Ordinary Web requests
continue to follow the existing routing policy.

The instance uses the existing `DIRECT_INGRESS_SCOPE_KEY`, set by
`DirectIngressGuard` after validating the TLS ingress. Native route admission
can require this scope marker before parsing a credential or payload. The
release switch `REQUIRE_DIRECT_INGRESS_FOR_NATIVE_DEVICE_CHANNEL` defaults to
`False`; enabling it is a separate coordinated release decision. A refused
native request has HTTP 503, `code: secure_connection_required`, and a retry
hint. Signed Web operations retain their existing authentication and route
policy. Existing challenge-based redemption rotates credentials transactionally,
preserving the device identity, link epoch, and authorization.

The registry records `secure_issued_at` on the credential digest when iPhone
redemption succeeds through that scope, including rotation and adoption of a
legacy Health link. The mark commits with credential installation. A rotation
over any other route installs a digest with a null mark, even when a previous
credential for the same link had one. Older binaries can read and write the
additive schema, and any replacement credentials they install also have a null
mark. The migration leaves all existing credentials unmarked.

The iOS implementation will use a device-specific secure transport policy,
including foreground Health requests, while retaining queued Health data when
no secure path is available. On upgrade, existing background uploads must be
isolated and items without a trusted acknowledgement retained. A credential
that may have been sent before the upgrade must be rotated through the secure
transport, using the existing redemption contract. Before enforcement starts,
devices with unmarked credentials need to rotate over iroh or pair again over
that path. The minimum iOS version and enforcement timing are coordinated
separately with the iOS maintainer.

## Verification

- Exercise native route admission with the release switch both off and on,
  and verify that a refused request does not reach the device operation.
- Exercise credential rotation through the guarded ingress, keeping the link
  identity and removing the old credential from service.
- Exercise native app routing and Health queue retention with secure path
  availability and interruption, including an upgrade with old background work.
- Coordinate the iOS and instance release before enabling admission enforcement.
