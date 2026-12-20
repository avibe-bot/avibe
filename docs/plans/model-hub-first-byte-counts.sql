WITH routes AS (
    SELECT r.protocol, r.model, s.value AS post, h.key AS i, h.value AS hop,
           json_extract(h.value, '$.source_id') AS source,
           json_extract(s.value, '$.hops[#-1]') AS last_hop
    FROM _cache_rows r, json_each(r.cache, '$.stream_requests') s, json_each(s.value, '$.hops') h
    WHERE r.at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-24 hours')
      AND (json_extract(h.value, '$.cut_ms') IS NOT NULL OR h.key=json_array_length(s.value, '$.hops')-1)
      AND NOT EXISTS (SELECT 1 FROM json_each(s.value, '$.hops') prior
                      WHERE prior.key<h.key AND json_extract(prior.value, '$.cut_ms') IS NOT NULL
                        AND json_extract(prior.value, '$.source_id')=json_extract(h.value, '$.source_id'))
), results AS (
    SELECT source, protocol, model, hop, last_hop,
           EXISTS (SELECT 1 FROM json_each(post -> 'hops') p
                   WHERE p.value ->> 'source_id' = source AND p.value ->> 'policy' = 'patient'
                     AND p.value ->> 'first_byte_ms' IS NOT NULL) AS patient_first_byte,
           CASE WHEN json_extract(hop, '$.cut_ms') IS NULL THEN 'uncut'
                WHEN EXISTS (SELECT 1 FROM json_each(post, '$.hops') later
                             WHERE later.key>i AND json_extract(later.value, '$.source_id')=source
                               AND json_extract(later.value, '$.cut_ms') IS NOT NULL) THEN 'cut_again'
                WHEN json_extract(post, '$.answered') THEN 'answered'
                ELSE 'failed' END AS ending
    FROM routes
)
SELECT protocol, model, source, count(*) AS measured,
       sum(ending!='uncut') AS cuts, sum(ending='answered') AS answered,
       sum(ending='failed') AS failed, sum(ending='cut_again') AS cut_again,
       sum(patient_first_byte) AS patient_first_byte,
       sum(CASE WHEN ending='answered' AND source=json_extract(last_hop, '$.source_id')
                     AND json_extract(last_hop, '$.first_byte_ms')>=json_extract(hop, '$.cut_ms')
                THEN 1 ELSE 0 END) AS slow_same_source
FROM results GROUP BY protocol, model, source
