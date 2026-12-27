"""In-binding reconciliation by approved Source row and model. No raw evidence output."""
import re
from dataclasses import dataclass

from bounds import Halt


@dataclass(frozen=True)
class Counts:
    requests: int
    reports: int
    inclusive: int
    reads: int
    writes: int

    def __post_init__(self):
        if (any(type(x) is not int or x < 0 for x in vars(self).values())
                or self.requests < self.reports or self.inclusive < self.reads + self.writes):
            raise Halt('bad counters')

    def plus(self, other):
        return Counts(self.requests + other.requests, self.reports + other.reports,
                      self.inclusive + other.inclusive, self.reads + other.reads, self.writes + other.writes)


ZERO = Counts(0, 0, 0, 0, 0)


def terminal(protocol, usage):
    # Usage is the product's final, split count, not the raw protocol's input field.
    # TTL, reasoning, output, image detail and intermediate SSE frames are NOT addends.
    if usage is None or protocol not in ('anthropic', 'openai_responses', 'google'):
        raise Halt('missing terminal usage')
    fresh, read, write = usage.input_tokens, usage.cache_read_tokens, usage.cache_write_tokens
    if any(type(x) is not int or x < 0 for x in (fresh, read, write)) or fresh + read + write <= 0:
        raise Halt('missing input')
    if protocol == 'anthropic' and (usage.cache_write_total_reported is not True or fresh == 0):
        # If the aggregate never arrived, TTL buckets alone cannot prove the total. A
        # missing fresh count is normalized to zero, so do not accept cache-only here.
        raise Halt('incomplete split')
    if protocol == 'google' and write:
        raise Halt('unexpected cache write')
    return Counts(1, 1, fresh + read + write, read, write)


def source_ok(value):
    return type(value) is str and len(value) <= 4096 and re.fullmatch('src_[a-z0-9]{8,}', value) is not None


def snapshot(rows, degraded):
    # Each day and price tier contributes ONCE. No hours, estimated prices or TTL subtotals.
    if degraded is not False:
        raise Halt('degraded ledger')
    totals = {}
    for row in rows:
        if row.get('history_degraded') or 'billable_requests' in row:
            raise Halt('unexpected service or degraded history')
        model, source = row.get('model_id'), row.get('source_id')
        if type(model) is not str or not model or not source_ok(source):
            raise Halt('unknown route')
        counts = Counts(row['requests'], row['token_reports'], row['input_tokens'],
                        row['cached_input_tokens'], row['cache_write_input_tokens'])
        key = source, model
        totals[key] = totals.get(key, ZERO).plus(counts)
    return totals


def reconcile(before, after, model, protocol, usage, *, source):
    if not source_ok(source):
        raise Halt('no approved source')
    one = terminal(protocol, usage)
    expected = dict(before)
    key = source, model
    expected[key] = expected.get(key, ZERO).plus(one)
    if after != expected:
        raise Halt('Hub delta is not one matching report')
    return one.inclusive
