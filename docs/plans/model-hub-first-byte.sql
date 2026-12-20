-- One row per settled POST with a short cut. Narrow the time range for large histories.
WITH posts AS (
    SELECT r.at, r.request_id, r.protocol, r.model, s.key AS post_index,
           s.value ->> 'total_ms' / 1000.0 AS total_s, s.value ->> 'answered' AS answered,
           s.value -> 'hops' AS hops, json_array_length(s.value -> 'hops') - 1 AS last_i
    FROM _cache_rows r, json_each(r.cache -> 'stream_requests') s
    WHERE r.at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-16 days')
      AND EXISTS (SELECT 1 FROM json_each(s.value -> 'hops') h
                  WHERE h.value ->> 'policy' = 'short' AND h.value ->> 'cut_ms' IS NOT NULL)
)
SELECT at, protocol, model, post_index, total_s, answered,
       EXISTS (SELECT 1 FROM json_each(hops) p
               WHERE p.value ->> 'policy' = 'patient' AND p.value ->> 'first_byte_ms' IS NOT NULL) AS patient_first_byte,
       (answered AND hops -> last_i ->> 'policy' = 'patient') AS patient_answered,
       (SELECT json_group_array(json_object(
           'source', hop ->> 'source_id', 'policy', hop ->> 'policy',
           'limit_s', hop ->> 'limit_ms' / 1000.0, 'cut_s', hop ->> 'cut_ms' / 1000.0,
           'first_byte_s', hop ->> 'first_byte_ms' / 1000.0, 'first_output_s', hop ->> 'first_output_ms' / 1000.0,
           'ending', CASE WHEN hop ->> 'cut_ms' IS NOT NULL THEN
                              CASE WHEN hop ->> 'policy' = 'short' THEN 'short_cut' ELSE 'cut_again' END
                          WHEN i = last_i AND answered THEN 'answered' ELSE 'failed' END
       )) FROM (SELECT key AS i, value AS hop FROM json_each(hops) ORDER BY key)) AS chain
FROM posts
ORDER BY patient_first_byte DESC, patient_answered DESC, at, request_id, post_index
