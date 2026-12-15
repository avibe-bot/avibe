# Save working Anthropic reasoning variants in OpenCode V2 Direct

An untagged V2 relay may declare only its SDK package and base URL. The
settings page recognized it, but the model writer assumed OpenAI. Existing
Anthropic tests used built-in IDs or tagged providers. Simply recognizing the
package exposed a second issue. OpenCode 2.0.32 rejects enabled thinking with
an effort but no budget before making a model request.

- [x] Use the same package lookup for settings and model persistence. Keep
  legacy npm precedence, explicit metadata and built-in Anthropic detection.
- [x] For V2 writes use the shared Claude model rule and existing token budgets.
  Store adaptive effort for supported models and explicit disabled thinking
  for the off setting. Leave V1 serialization and Hub overlays unchanged.
- [x] Exercise the public model writer on an untagged V2 relay, with an
  OpenAI-compatible control. Check 2.0.32 requests against a local mock for
  budget, disabled, adaptive high and adaptive minimal mapped to low.

The writer updates models on save. There is no background rewrite of existing
user configuration. A custom name that hides the model family uses the same
budget fallback as other unrecognized Anthropic-compatible models.
