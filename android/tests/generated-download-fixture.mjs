// The longest available range with every synthetic model active every day.
// The labels exercise multibyte UTF-8, emoji, quotes and commas in the export.
export function usageReport(win = '60d', { sourceCount = 8, modelsPerSource = 12 } = {}) {
  const days = { '24h': 1, '7d': 7, '30d': 30, '60d': 60 }[win] ?? 60;
  const counters = {
    requests: 314, token_reports: 314, input_tokens: 12345678,
    cached_input_tokens: 234567, output_tokens: 3456789,
  };
  const sources = Array.from({ length: sourceCount }, (_, i) => ({
    ...counters, source_id: `source-${i}`, label: `来源 ${i}，"数据" 🌍`, last_metered_at: '2026-12-17T15:21:00Z',
    models: Array.from({ length: modelsPerSource }, (_, j) => ({
      ...counters, model_id: `model-${i}-${j}`, label: `模型 ${i}-${j}, "深度推理" 🤖`,
    })),
  }));
  const rows = sources.flatMap(({ source_id, models }) => models.map(({ model_id }) => ({
    ...counters, source_id, model_id,
  })));
  const buckets = Array.from({ length: win === '24h' ? 24 : days }, (_, index) => {
    const start = Date.UTC(2026, 11, 18) - (index + 1) * (win === '24h' ? 3_600_000 : 86_400_000);
    const start_at = new Date(start).toISOString();
    const end_at = new Date(start + (win === '24h' ? 3_600_000 : 86_400_000)).toISOString();
    return { key: win === '24h' ? start_at.slice(11, 13) : start_at.slice(0, 10), start_at, end_at, history_complete: true, rows };
  }).reverse();
  return {
    window_days: days, from_day: buckets[0].start_at.slice(0, 10), to_day: '2026-12-17',
    totals: counters, sources, services: [], days: [], window_key: win,
    granularity: win === '24h' ? 'hour' : 'day', from_at: buckets[0].start_at, to_at: buckets.at(-1).end_at, buckets,
  };
}
