"""Controller-side synthetic history harness: only product turns, no service launch here."""
import asyncio
import sqlite3
from contextlib import aclosing, closing
from datetime import datetime, timezone, timedelta
from pathlib import Path

from core.agent_core.agent.events import AgentError, ContextExhausted, RunEnded, MessageCommitted
from core.agent_core.agent.hooks import AgentInput
from core.agent_core.agent.loop import Agent
from core.agent_core.agent.models import RetryPolicy
from core.agent_core.harness import context as HC
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ImageBlock, Origin, TextBlock, ToolCallBlock, UserMessage, text
from core.agent_core.tools.bash import BashTool
from core.agent_core.tools.edit import EditTool
from core.agent_core.tools.read import ReadTool
from core.agent_core.tools.write import WriteTool
from core.agent_input import AgentInputMetadata, RoomInputEntry
from core.bots import BotService
from core.prompt_registry import join_prompt_blocks
from core.system_prompt_injection import AgentPromptInfo, BotPromptInfo, build_system_prompt_blocks
from core.vibe_agents import VibeAgentStore
from modules.agents.vibey import instructions as ins, prompt
from modules.agents.vibey.context import VibeyContextHost
from modules.agents.vibey.media import MediaSnapshots
from storage.db import create_sqlite_engine
from modules.im import MessageContext
from storage import message_deliveries as store, topic_list_setting
from storage.agent_transcript import SQLiteTranscriptStore
from storage.background_turn_runs import run_update_event_transaction

from inventory import Inventory
from binding import Phase, _NO_OUTPUT_CAP
from blind import final_text
from bounds import Halt
import history as H
from scenario import Script, FakeTool, digest, size_part


BOT, SID, CWD = 'xiaohe', 'ses_xiaohe', '/home/avibe/.avibe/bots/xiaohe'
ZONE = timezone(timedelta(hours=8))


def system(model, *, partner=True):
    lead, trail = prompt.split_avibe_blocks(build_system_prompt_blocks(
        backend='vibey', model=model, include_quick_replies=True,
        context=MessageContext(user_id='owner', channel_id=SID, platform='avibe', platform_specific={}),
        enabled_agents=[AgentPromptInfo('main', 'First point of contact.', 'vibey', 'main', '小管家'),
                        AgentPromptInfo(BOT, '帮阿澜打理修补铺。', 'vibey', BOT, '小禾')],
        bot=BotPromptInfo(BOT, '小禾', '帮阿澜打理修补铺。', SID), speaks_by_send=partner, topics=partner))
    return prompt.system_prompt(['read', 'bash', 'edit', 'write'], join_prompt_blocks(trail),
        builtin_agent=False, rg=True, project_context=ins.project_context([
            ins.InstructionFile(CWD + '/AGENTS.md', '# 修补铺\n用户定下的事记在这里，一件一行。')]),
        leading_sections=join_prompt_blocks(lead), speaks_by_send=partner)


def seed(root):
    # Each arm's transcript lives in its own new, synthetic SQLite database. No
    # copy of the controller's store or discovery of an existing chat is needed.
    path = root / 'synthetic.sqlite'
    if path.exists():
        raise Halt('reused history')
    agents = VibeAgentStore(path, track_changes=False)
    try:
        if Path(agents.engine.url.database).resolve() != path.resolve():
            raise Halt('wrong store')
        agents.ensure_builtin_default_agents([])
        with BotService(agents) as bots:
            bots.ensure_main_bot()
            if bots.create_bot(display_name='小禾', handle=BOT).session_id != SID:
                raise Halt('wrong partner')
        with agents.engine.begin() as c:
            topic_list_setting.update_settings(c, {'enabled': True})
        return agents.engine
    finally:
        agents.close()


async def template(root, pictures):
    # Create the synthetic Bot once, before route release. A Bot handle also
    # reserves its home directory; making it once per database is not valid.
    empty = await asyncio.to_thread(seed, root)
    media = MediaSnapshots(empty, root / 'drawings')
    tokens = {}
    for n in range(pictures):
        image = await asyncio.to_thread(H.picture, n)
        tokens[n] = await media.snapshot(image, 'image/png', session_id=SID, name=f'{n:02d}.png')
    return media, tokens


async def sample(media, tokens, pictures):
    sizes = {}
    blocks = [text(H.BEFORE[0].his)]
    for index in range(pictures):
        token = tokens[index]
        data, kind = await media.load(token)
        if kind != 'image/png' or not data or token in sizes:
            raise Halt('missing drawing')
        sizes[token] = len(data)
        blocks.append(ImageBlock(kind, token, f'{index:02d}.png'))
    return (UserMessage(tuple(blocks)),), sizes


def blank_history(root):
    # Only the empty trial template; never the service store or another arm.
    src = root.parent / 'synthetic.sqlite'
    target = root / 'history.sqlite'
    if not src.is_file() or src.is_symlink():
        raise Halt('no template')
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(src.as_uri() + '?mode=ro', uri=True)) as original:
        if original.execute('select count(*) from agent_events').fetchone()[0]:
            raise Halt('template already used')
        with closing(sqlite3.connect(target)) as fresh:
            original.backup(fresh)
    return create_sqlite_engine(target, synchronous_full=True)


def admit(engine, words, at, tid):
    iso = at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    with engine.begin() as c:
        did = store.new_delivery_id()
        store.insert_delivery(c, delivery_id=did, session_id=SID, priority='p3', state='queued',
            dispatch_text=words, now=iso, snapshot=store.message_snapshot(scope_id=None, session_id=SID,
            platform='avibe', author='user', source='user', text=words))
    with engine.begin() as c:
        store.claim_start_batch(c, turn_id=tid, session_id=SID, backend='vibey',
                                deliveries=[store.get_delivery(c, did)], dispatch_text=words)
    with run_update_event_transaction(engine) as c:
        if not store.bind_native_start(c, tid, expected_version=store.get_turn(c, tid)['version'],
                                       runtime_key='r', runtime_turn_id=tid, native_turn_id='n'):
            raise Halt('unbound')
        if not store.materialize_start_acceptance(c, turn_id=tid, evidence={'kind': 'accepted'}):
            raise Halt('not accepted')
        mid = store.get_delivery(c, did)['message_id']
    with engine.begin() as c:
        c.exec_driver_sql('update messages set created_at=? where id=?', (iso, mid))
        n = c.exec_driver_sql('select number from agent_messages where room_message_id=?', (mid,)).scalar_one()
    return mid, n


def finish(engine, tid):
    with run_update_event_transaction(engine) as c:
        store.terminalize_turn(c, tid, outcome='completed', settled_by='done', evidence_kind='result',
                               evidence={'result_text': 'Answered.'})
        return c.exec_driver_sql("select count(*) from agent_events where event_type='context_compaction'").scalar_one()


class Playback:
    def __init__(self, bound, tokens, root, engine, ratio, early, chain):
        self.bound, self.tokens, self.engine = bound, tokens, engine
        origin = bound.pin.origin
        self.measure = Origin('synthetic', bound.pin.protocol, bound.pin.model)
        extra = 1.5 if HC.is_claude_model(origin.model) else HC._DEFAULT_EXTRA
        self.phase = bound.phase = Phase(origin, extra, ratio, early)
        self.inventory = Inventory()
        self.chain, self.k = chain, 0
        self.store = SQLiteTranscriptStore(engine)
        self.env = dict(session=SID, model=origin.model, cwd=CWD, os='Linux', shell='/bin/bash',
                        watches=(), instructions='current')
        self.system = system(origin.model)
        scratch = root / 'scratch'
        scratch.mkdir(mode=0o700)
        self.context = HC.ContextConfig(checkpoint_store=self.store,
            host=VibeyContextHost(engine, environment=lambda _: self.env), scratch_dir=str(scratch),
            checkpoint_dir=str(root / 'checkpoints'), background=bound.lane if early else None)

    async def prepare(self, turn, n, script):
        k = self.k
        for i, batch in enumerate(turn.steps):
            calls = []
            for j, (name, args, result) in enumerate(batch):
                call = ToolCallBlock(f'call_{k}_{i}_{j}', name, args)
                if isinstance(result, tuple):
                    filename = Path(args['path']).name
                    token = self.tokens[result[1]]
                    blocks = (text(f'{args["path"]}, 1200 x 800'), ImageBlock('image/png', token, filename))
                else:
                    blocks = (text(result),)
                script.expect(call, blocks)
                calls.append(call)
            self.phase.script.append((tuple(calls), 'tool_use'))
        if not script.final:
            say = ToolCallBlock(f'call_{k}_say', 'bash', {'command': f"vibe send {BOT}/{n} <<'MSG_END'\n{turn.hers}\nMSG_END"})
            script.expect(say, (text('Sent as xiaohe/9999.'),))
            self.phase.script.extend([((say,), 'tool_use'), ((text('Answered.'),), 'stop')])

    async def turn(self, t, final=False):
        self.bound.gate.check()
        self.k += 1
        tid = f'trial_{self.chain}_{self.k:04d}'
        at = datetime(2026, 12, t.day, *map(int, t.at.split(':')), 20, tzinfo=ZONE)
        mid, n = await asyncio.to_thread(admit, self.engine, t.his, at, tid)
        if not final:
            self.inventory.admit(mid, self.bound.lane._jobs.get(SID))
        head = AgentInputMetadata(workbench_owner=True, speaks_by_send=not final,
                                  room=None if final else RoomInputEntry(BOT, n, None, None)).render(t.his, None, now=at)
        if self.k == 1:
            head = prompt.render_environment(self.env) + '\n' + head
        script = Script()
        script.final = self.phase.final = final
        await self.prepare(t, n, script)
        if not final:
            self.inventory.plan(mid, UserMessage((text(head),)), script, self.phase.script)
        # The binding constructs four declarations. No original tool object is
        # registered, not even Edit. Side scratch operations belong to PolicyGate.
        tools = [FakeTool(x.spec, script) for x in (ReadTool(), BashTool(None), EditTool(), WriteTool())]
        committed, ended = 0, False
        # Use the stock plain-reply mode only for the identical no-lookup quiz.
        # The two folds and all preceding deliveries use the partner system.
        sysp = system(self.phase.origin.model, partner=False) if final else self.system
        async with self.bound.turn(SID, tid) as router:
            agent = Agent(session_id=SID, system=sysp, speaks_by_send=not final, models=router,
                tools=tools, hooks=(), store=self.store, jobs=None, cwd=CWD, env={}, reasoning_effort='high',
                max_tokens=_NO_OUTPUT_CAP, retry=RetryPolicy(max_retries=0), context=self.context)
            async with aclosing(agent.run(AgentInput(mid, UserMessage((text(head),))), turn_id=tid)) as events:
                async for event in events:
                    if not final:
                        self.inventory.observe(event, self.bound.lane._jobs.get(SID))
                    self.phase.observe(event)
                    if isinstance(event, (AgentError, ContextExhausted)):
                        raise Halt('agent failure')
                    if isinstance(event, RunEnded):
                        ended = event.cause is None and event.reason == 'completed'
                    if final and isinstance(event, MessageCommitted) and event.final:
                        committed += 1
        if not ended or script.expected or self.phase.script:
            raise Halt('incomplete script')
        self.phase.committed(await asyncio.to_thread(finish, self.engine, tid))
        if final:
            if script.looked or committed != 1:
                return ('lookup' if script.looked else 'incomplete'), None
            return final_text(agent.last_attempt_response, False)

    async def history(self, counts, threshold, pair):
        phase = self.phase
        offset = len(self.bound.gate.calls)
        fixed = HC.text_tokens(self.system, extra=phase.extra) + 2500
        # Allow for the generator's whole lines and the difference between a
        # synthetic header estimate and the formatted room delivery.
        before = await asyncio.to_thread(size_part, counts, 0, threshold * 1.065 - fixed * phase.ratio,
                                         self.measure, phase.extra, phase.ratio)
        first = digest(before)
        if phase.early and first != pair['first']:
            raise Halt('unmatched first part')
        for turn in before:
            await self.turn(turn)
        await self.bound.join(SID)
        if (not phase.first_fold_size or len(self.bound.gate.calls) == offset or phase.finished != [True, False]
                or phase.steps != [len(self.bound.gate.calls) - offset, 0]):
            raise Halt('first fold absent')
        if not phase.early:
            if pair or phase.published != 1:
                raise Halt('unexpected first fold')
            pair.update(first=first, ratio=self.bound.gate.calls[offset][1] / phase.first_fold_size,
                        refill=threshold * 1.13 - phase.last)
        phase.ratio = pair['ratio']
        between = await asyncio.to_thread(size_part, counts, 1, pair['refill'], self.measure, phase.extra, phase.ratio)
        timeline = digest((before, between, H.LATE, H.ASK))
        if phase.early and pair['timeline'] != timeline:
            raise Halt('unmatched history')
        pair['timeline'] = timeline
        for turn in between:
            await self.turn(turn)
        await self.bound.join(SID)
        for turn in H.LATE:
            await self.turn(turn)
        await self.bound.join(SID)
        if (phase.published != 2 or not all(phase.finished) or min(phase.steps) < 1
                or sum(phase.steps) != len(self.bound.gate.calls) - offset):
            raise Halt('not two folds')
        rows = await self.store.load(SID)
        self.concurrent = await asyncio.to_thread(self.inventory.verify, rows, phase.early)
        view = context_view(rows)
        if view.checkpoint is None or sum(m is view.checkpoint for m in view.messages) != 1:
            raise Halt('no unique checkpoint')
        # Include pinned inputs before the checkpoint as well as the suffix.
        # Only exclude the checkpoint itself, never historical scripted speech.
        words = []
        for message in view.messages:
            if message is view.checkpoint:
                continue
            for block in message.content:
                if isinstance(block, TextBlock):
                    words.append(block.text)
                elif isinstance(block, ToolCallBlock) and block.name == 'bash':
                    words.append(block.arguments['command'])
        tail = '\n'.join(words)
        for t in H.BEFORE + H.BETWEEN + H.LATE:
            expected = int(t in H.LATE)
            if tail.count(t.his) != expected or tail.count(t.hers) != expected:
                raise Halt('unmatched tail')
        if H.BEFORE[-1].steps[0][0][2] in tail:
            raise Halt('old letter survived')
        n = len(self.bound.gate.calls)
        answer = await self.turn(H.Turn(23, '17:00', H.ASK, [], '', ()), final=True)
        await self.bound.join(SID)
        if not phase.answered or len(self.bound.gate.calls) != n + 1 or self.bound.gate.calls[-1][0] != 'answer':
            raise Halt('question count')
        return answer
