# Device Channel Wire Fixtures

These JSON files record the exact HTTP replies and decrypted push envelopes produced by
the instance's real device-channel handlers and native routes (`#4510`).

- **Generated, not hand-edited.** They are produced by
  [`tests/test_device_channel_wire_fixtures.py`](../../test_device_channel_wire_fixtures.py)
  driving the real FastAPI routes and push handoff against a hermetic temporary home with a
  fixed wall clock and seeded synthetic tokens.
- **Consumed by both sides.** Python CI verifies that every file matches what the real
  instance handlers produce today; the iOS App's Swift tests parse these same files to guard
  against wire-type and field-name drift across Python and Swift. Note: the upload ACK
  fixtures (`health_days_ack.json`, `health_days_history_ack.json`) and
  `error_409_grant_retired.json` are generated and checked here, but the iOS App's contract
  test does not drive them yet. `error_409_claim_mismatch.json` is a receipt-retain case,
  not a terminal drop case.
- **Formats.**
  - HTTP route fixtures: `{"request": {"method": ..., "path": ..., "body": {...}}, "status": <int>, "response": {...}}`
  - Push payload fixtures (`push_*.json`): `{"payload": {...}}` (the decrypted JSON payload
    handed to the encrypted push transport)

## Regenerate

When an intentional wire-contract change updates handler output, regenerate the fixtures and
commit the updated files alongside the change:

```bash
AVIBE_UPDATE_DEVICE_CHANNEL_WIRE_FIXTURES=1 uv run pytest tests/test_device_channel_wire_fixtures.py
```
