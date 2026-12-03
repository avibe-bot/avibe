# Querying Bot replies

These are SQLite statements for `vibe data query --sql-file`. They measure the durable reply on the Bot's own conversation, not receipt on an external IM service, a push reaching a device, or the user reading it.

## How many mid-Turn replies did each Bot send per UTC day?

Count the dispatcher's `result` row, **not** tool calls, tool results, or completed Turns. The `reply:<response_id>:<call_id>` output identity distinguishes the tool from ordinary final replies and from replies superseded by an incoming steer. A control-only call sends nothing and has no such row. A day with no replies has no group.

```sql
SELECT m.session_id AS bot_session, date(coalesce(m.delivered_at, m.created_at)) AS utc_day,
       count(*) AS mid_turn_replies
FROM messages AS m
JOIN session_turns AS t ON t.id = json_extract(m.metadata_json, '$.turn_id') AND t.session_id = m.session_id
WHERE m.platform = 'avibe' AND m.author = 'agent' AND m.type = 'result'
  AND json_extract(m.metadata_json, '$.output_id') GLOB 'reply:*'
  AND coalesce(json_extract(m.metadata_json, '$.delivery_suppressed'), 0) = 0
GROUP BY bot_session, utc_day
ORDER BY utc_day, bot_session;
```

## How long from a user steer to the first reply that could have answered it?

Start at the accepted Delivery's **submission** time, not the later time it entered model context. An accepted steer can arrive while an earlier answer is being generated. Compare the consumed input's `messages.context_seq` with the **originating model response's sequence**, not the time the reply appeared. A tool's display-only result has no sequence; its `output_id` names the response that made the call. A regular Vibey reply is itself a sequenced response. Both must belong to the steered Turn. The `content.kind` guard excludes a model response committed before dispatch ever wrote its display. The clock is the ledger's transcript timestamp (`delivered_at` or `created_at`), not a device timestamp.

This is time to the first **eligible** reply, not a claim about what its text answers. Two questions consumed together may share a first eligible reply. `NULL` means no qualifying reply has been observed, including when the input has not yet been consumed. This excludes queued or refused inputs and initial inputs, which are not accepted steers.

```sql
WITH bots(session_id) AS (
  SELECT 'ses_main'
  UNION
  SELECT 'ses_' || json_extract(metadata_json, '$.bot.handle') FROM agents
  WHERE json_extract(metadata_json, '$.bot.handle') IS NOT NULL
), steers AS (
  SELECT d.id AS delivery_id, d.session_id, d.turn_id, d.submitted_at,
         u.context_seq AS input_seq
  FROM message_deliveries AS d
  JOIN bots AS b ON b.session_id = d.session_id
  JOIN messages AS u ON u.id = d.message_id AND u.session_id = d.session_id
  WHERE d.state = 'accepted' AND d.turn_role = 'steer'
    AND u.author = 'user' AND u.type = 'user'
), replies AS (
  SELECT m.session_id, m.id, json_extract(m.metadata_json, '$.turn_id') AS turn_id,
         coalesce(m.delivered_at, m.created_at) AS at, m.context_seq,
         json_extract(m.metadata_json, '$.output_id') AS output_id
  FROM messages AS m
  JOIN bots AS b ON b.session_id = m.session_id
  WHERE m.platform = 'avibe' AND m.author = 'agent' AND m.type = 'result'
    AND json_extract(m.content_json, '$.kind') = 'result'
    AND coalesce(json_extract(m.metadata_json, '$.delivery_suppressed'), 0) = 0
), origins AS (
  SELECT r.*, coalesce(r.context_seq, src.context_seq) AS response_seq
  FROM replies AS r
  LEFT JOIN messages AS src ON r.output_id GLOB 'reply:*:*'
    AND src.id = substr(r.output_id, 7, instr(substr(r.output_id, 7), ':') - 1)
    AND src.session_id = r.session_id AND json_extract(src.metadata_json, '$.turn_id') = r.turn_id
), ranked AS (
  SELECT s.*, r.id AS first_reply_id, r.at AS first_reply_at,
         row_number() OVER (PARTITION BY s.delivery_id ORDER BY r.at, r.response_seq, r.id) AS n
  FROM steers AS s
  LEFT JOIN origins AS r ON r.session_id = s.session_id AND r.turn_id = s.turn_id
    AND r.response_seq > s.input_seq
)
SELECT session_id, turn_id, delivery_id, submitted_at, first_reply_id, first_reply_at,
       round((julianday(first_reply_at) - julianday(submitted_at)) * 86400, 3) AS seconds_to_reply
FROM ranked WHERE n = 1
ORDER BY submitted_at, delivery_id;
```
