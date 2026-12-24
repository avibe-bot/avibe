# Catalog and in-flight request lifetimes

The models.dev file outlives individual lookups, but its mutable JSON tree need not. Publish a compact, stat-validated projection for metadata and provider reads; keep full independent JSON available on demand for public loaders and conditional refresh. Preserve provider order, aliases, malformed-row handling, prices, fast tiers, modalities and refresh policy. No file format change.

HTTPX owns the serialized bytes after encoding. Drop the adapter and driver references to the rendered tree, keeping those bytes for failure capture and Anthropic refusal inspection. Keep native handback, thread replay and pause inputs while they can still be used. At gateway ingress retire the read buffer after decoding and the parsed body after resolution, including any buffered replay decision.

Verify with focused parity, invalidation, retry and artifact tests. Existing terminal assertions cannot detect a tree held only during streaming, or a cached tree copied on every lookup: check collection before terminal delivery and across repeated reads. Compare synthetic files and suspended streams against the base in isolated processes.
