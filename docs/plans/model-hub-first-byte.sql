WITH posts AS (
    SELECT r.protocol, r.model, s.value AS post,
           json_extract(s.value, '$.hops[#-1]') AS last_hop,
           (SELECT min(h.key) FROM json_each(s.value, '$.hops') h
            WHERE json_extract(h.value, '$.cut_ms') IS NOT NULL) AS cut_index
    FROM _cache_rows r, json_each(r.cache, '$.stream_requests') s
    WHERE r.at >= strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-24 hours')
), results AS (
    SELECT protocol, model, last_hop,
           json_extract(post, '$.hops[' || coalesce(cut_index, '#-1') || ']') AS route,
           CASE WHEN cut_index IS NULL THEN 'uncut'
                WHEN json_extract(post, '$.answered') THEN 'answered'
                WHEN json_array_length(post, '$.hops') > cut_index+1 AND json_extract(last_hop, '$.cut_ms') IS NOT NULL THEN 'cut_again'
                ELSE 'failed' END AS ending
    FROM posts
)
SELECT protocol, model, json_extract(route, '$.source_id') AS source, count(*) AS measured,
       sum(ending!='uncut') AS cuts, sum(ending='answered') AS answered,
       sum(ending='failed') AS failed, sum(ending='cut_again') AS cut_again,
       sum(CASE WHEN ending='answered' AND json_extract(route, '$.source_id')=json_extract(last_hop, '$.source_id')
                     AND json_extract(last_hop, '$.first_byte_ms')>=json_extract(route, '$.cut_ms')
                THEN 1 ELSE 0 END) AS slow_same_source
FROM results GROUP BY protocol, model, source
