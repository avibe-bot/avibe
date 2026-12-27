"""Controller binding. One QA-authorized release; nothing here starts a service."""
import asyncio

from binding import controlled
from bounds import Budget, Halt
from driver import order
from playback import Playback, blank_history, template, sample
from scenario import CASES
from supervisor import supervise
from rowpin import RowPin


class Trial:
    def __init__(self, root):
        self.root = root
        self.started = self.prepared = self.closed = self.joined = False
        self.drain_start = None
        self.families = [dict(state='pending', arms=[]) for _ in CASES]
        self._answers = {}
        self._stores = []
        self._samples = []

    async def prepare(self):
        if self.prepared or self.started or self._stores:
            raise Halt('not fresh')
        self.media, self.tokens = await template(self.root, 2 * max(row[2][-1] for row in CASES.values()))
        for _, _, counts, _, _ in CASES.values():
            self._samples.append(await sample(self.media, self.tokens, counts[-1]))
        for i in range(6):
            folder = self.root / str(i)
            folder.mkdir(mode=0o700)
            self._stores.append(await asyncio.to_thread(blank_history, folder))
        self.prepared = True

    async def _preview(self, op, index):
        model, proto, _, _, threshold = tuple(CASES.values())[index]
        await op.preview(model, proto, threshold, self._samples[index])

    async def _chain(self, op, i, pair):
        family = self.families[i // 2]
        if family['state'] != 'running' or len(family['arms']) != i % 2:
            op.gate.budget.stop('unexpected chain')
        await self._preview(op, i // 2)
        _, _, counts, ratio, threshold = tuple(CASES.values())[i // 2]
        engine = self._stores[i]
        play = Playback(op, self.tokens, self.root / str(i), engine, ratio, bool(i % 2), i)
        start = len(op.gate.calls)
        code, body = await play.history(counts, threshold, pair)
        op.gate.check()
        calls = op.gate.calls[start:]
        a, b = play.phase.steps
        if [k for k, _ in calls] != ['private' if i % 2 else 'ordinary'] * (a+b) + ['answer']:
            op.gate.budget.stop('wrong arm')
        if code != 'ok' or body is None:
            op.gate.budget.stop('unscorable')
        family['arms'].append(dict(turns=play.k, folds=play.phase.published, steps=[a, b], concurrent=play.concurrent,
                                   first=calls[0][1], second=calls[a][1], question=calls[-1][1],
                                   input=sum(n for _, n in calls), matched=len(calls)))
        return body

    async def _run(self, controller, budget, allowed, generation, release):
        if order() != tuple(range(6)) or len(CASES) != 3:
            budget.stop('wrong schedule')
        budget.check()
        approved = RowPin(generation).consume(release)
        try:
            if release() is not True:
                budget.stop('late release')
            for family, (model, *_) in zip(self.families, CASES.values(), strict=True):
                if model not in approved:
                    family['state'] = 'missing'
            async with controlled(controller, budget, allowed, self.media, approved, self) as op:
                await self._series(op, budget)
        finally:
            approved.clear()
        return len(self._answers) == 3 and all(f['arms'][1]['concurrent']['covered'] for f in self.families)

    async def _series(self, op, budget):
        for index, family in enumerate(self.families):
            if family['state'] == 'missing':
                continue
            family['state'] = 'running'
            try:
                pair = {}
                ordinary = await self._chain(op, 2*index, pair)
                early = await self._chain(op, 2*index+1, pair)
                op.gate.check()
                receipts = [r for item in self.families for r in item['arms']]
                if sum(r['matched'] for r in receipts) != budget.issued or sum(r['input'] for r in receipts) != budget.spent:
                    budget.stop('incomplete accounting')
                self._answers[index] = (ordinary, early)
                family['state'] = 'paired'
            finally:
                if family['state'] == 'running':
                    family['state'] = 'failed'

    async def once(self, controller, clock, allowed, generation, *, release):
        if self.started or not self.prepared:
            raise Halt('not armed')
        self.started = True
        status = budget = None
        try:
            budget = Budget(self.root, clock)
            status = await supervise(self._run(controller, budget, allowed, generation, release), budget, allowed,
                                     lambda: self.joined and self.closed)
            return status
        finally:
            self.drain_start = budget.drain_start if budget is not None else None
            if status is None or not status.drained:
                self._answers.clear()
