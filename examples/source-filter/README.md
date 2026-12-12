# Information cocoon script hooks: schemas, samples, and test runner

This directory holds machine-readable JSON Schemas, synthetic sample payloads, and a standalone runner for testing Avibe [Information cocoon](https://docs.avibe.bot/concepts/source-filter) script hooks offline—no Avibe service or live session required.

## Layout

- `schemas/<hook>.request.schema.json` — standalone Draft 2020-12 JSON Schema for each hook's `stdin` request (`before_search`, `after_search`, `before_fetch`, `after_fetch`, `after_read`, `after_bash`).
- `schemas/<hook>.response.schema.json` — standalone Draft 2020-12 JSON Schema for each hook's `stdout` response.
- `samples/<hook>.request.json` — default synthetic request for each hook.
- `samples/` extra request variants:
  - `after_search.request.failed.json`
  - `after_fetch.request.failed.json`
  - `after_read.request.image.json`
  - `after_bash.request.error.json`
- `samples/<hook>.response.{pass,replace,block}.json` and `samples/before_{search,fetch}.response.respond.json` — valid response examples.
- `run_hook.py` — local validation runner (Python 3.10+, standard library only, no installs).

## Quick start

Run `run_hook.py` from this directory against a **trusted development copy** of your hook stored outside `~/.avibe/hooks/source_filter/`:

```bash
cd examples/source-filter
python3 run_hook.py /path/to/after_read.py after_read
python3 run_hook.py /path/to/after_read.py after_read --variant image
```

`run_hook.py` executes the script with the invoking Python interpreter (`sys.executable`) and prints a short verdict only: exit code, `stdout` byte size, and schema validation result.

## Execution behavior and safety

- **Not a sandbox.** `run_hook.py` runs your script directly with your user privileges; scripts can have side effects (reading/writing files, making network calls). Only run trusted development copies, and keep tests pointed outside your live hooks directory.
- **Process environment:** working directory is the script's parent folder; I/O is UTF-8 (`PYTHONIOENCODING=utf-8`, `PYTHONUTF8=1`); environment contains `PATH`, `HOME`, and a temporary `AVIBE_HOME`. `AVIBE_GATEWAY_URL` and `AVIBE_GATEWAY_KEY` are forwarded **only** if you explicitly export them in your shell.
- **Protocol bounds enforced:** `stdout` must be a single UTF-8 JSON object within 4 MB (`4,194,304` bytes), and the process must finish within 600 seconds. `stderr` is discarded by the helper.

## Schema strictness vs. Avibe runtime

Each schema targets **canonical, lossless responses** and is intentionally stricter than Avibe's runtime in a few places:

- **Bounds and truncation:** the schemas reject oversize fields or more than 50 search results in a hook's response, whereas the runtime truncates long strings and keeps only the first 50 search results a script writes. (These are hook-write limits: `after_search` may receive more or longer fields from a gateway executor than a hook can write back.)
- **Unusable optional values:** the schemas reject malformed optional fields and invalid `error.code` values, whereas the runtime drops unusable optional fields or codes.
- **Before-hook replacements:** when a `before_*` hook returns `replace` with an `args` object, the runtime forwards it into the normal tool check, where a refusal becomes a failed call seen by the corresponding `after_*` hook. Non-object `args` fail the hook outright (`replace needs an args object`).
- **Web fetch `content`:** page content length is enforced separately at runtime by a 48,000-byte budget per fetch result (the runtime's framed record budget) rather than a fixed character limit in the schema.
