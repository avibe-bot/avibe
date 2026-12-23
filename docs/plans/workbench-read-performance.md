# Workbench read performance contract

Chat opens should read a recent page, not sort the full history. Keep the shipped schema and all existing projection, membership, order, role and cursor rules.

- Share transcript covering-key selection between Activity summary and expansion. Apply the existing exclusions during bounded hydration and continue past rejected candidates. Keep masked and missing-index paths. Do not discard an expansion event solely by creation time: its response or legacy anchor can be newer.
- Merge ordered lifecycle runs for the all-status list. Check actual global and pinned project plans and compare against unfiltered pagination, including imported statuses.
- Gate controller overlap on successful Session access. Keep catalog repair separate from reads, reuse read connections and avoid repeated mutable config copies without caching permissions or runtime inputs.
- Check actual SQLite plans before and after statistics, differential payloads, denied requests and warm invalidation. Measure alternating synthetic runs, not live state.
