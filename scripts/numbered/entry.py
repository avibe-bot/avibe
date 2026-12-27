"""A single forced checkpoint arm, in the installed controller's event loop."""
import asyncio
import hashlib
import json
import os
import re
import stat
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path


CLAUDE = ('claude-opus-5-6', 'anthropic', 'xhigh')
ASTRA = ('gpt-6.3-astra', 'openai_responses', 'high')
NEON = ('gemini-4-neon-high', 'google', 'high')
PAIRS = (CLAUDE, ASTRA, NEON, CLAUDE, ASTRA, NEON)
FILES = ('agent/fork.py', 'agent/loop.py', 'agent/scratch.py', 'harness/context.py', 'tools/edit_diff.py')
PINS = ('77dcd2bace85019522567797c5da13c593f10c88fb7937e986108c0a6718690a',
        'ca6f2f7629a77dfbec7857303bb818cf524c5d378248360fba3008fcbcf5bb69')


def require(value):
    if not value:
        raise ValueError('comparison unavailable')


def publish(path, value):
    data = json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    tmp = path.with_suffix('.part')
    with tmp.open('xb') as out:
        out.write(data)
    os.link(tmp, path)
    tmp.unlink()


def arm_number(root):
    require(root.is_absolute() and root.resolve() == root and re.fullmatch(r'arm-(?:0[1-9]|1[0-2])', root.name))
    return int(root.name[-2:])


def installed(arm):
    from core.agent_core.harness import context
    base = Path(context.__file__).resolve().parents[1]
    require(base.is_relative_to(Path(sys.prefix).resolve()))
    digest = hashlib.sha256()
    for name in FILES:
        digest.update((base / name).read_bytes())
    require(digest.hexdigest() == PINS[int(arm in (2, 3, 6, 7, 10, 11))])


def release_id(path):
    state = path.lstat()
    return (state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns)


def unique(items):
    args = dict(items)
    require(len(args) == len(items))
    return args


class Arm:
    def __init__(self, root, cutoff):
        self.arm = arm_number(root)
        self.root = root
        self.release = root / 'release.json'
        self.cutoff = cutoff
        self.until = time.monotonic() + (cutoff - time.time())
        self.fold_until = self.until
        self.stamp = None
        self.active = self.completed = self.drained = 0
        self.records = set()
        self.stopped = False

    def valid(self):
        if self.stopped:
            return False
        try:
            if self.stamp is not None:
                require(self.stamp == release_id(self.release))
            require(not self.controller.shutdown_requested and not os.path.lexists(self.root / 'stop'))
            require(time.time() < self.cutoff and time.monotonic() < min(self.until, self.fold_until))
            return True
        except Exception:
            self.stopped = True
            return False

    def guard(self, fold, request):
        if self.stamp is None or fold != self.active or not 1 <= request <= 8:
            self.stopped = True
        return self.valid()

    async def wait_release(self):
        require(self.valid() and not os.path.lexists(self.release))
        born = int(Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19])
        ready = self.root / 'ready.json'
        publish(ready, dict(pid=os.getpid(), birth_ticks=born))
        while not os.path.lexists(self.release):
            require(self.valid())
            await asyncio.sleep(.1)
        state = self.release.lstat()
        require(stat.S_ISREG(state.st_mode) and state.st_nlink == 1 and 0 < state.st_size <= 1024
                and state.st_ctime_ns >= ready.stat().st_ctime_ns)
        self.stamp = release_id(self.release)
        value = json.loads(self.release.read_bytes(), object_pairs_hook=unique)
        require(self.stamp[1] == state.st_ino and self.valid() and set(value) == {'arm', 'row'}
                and type(value['arm']) is int and value['arm'] == self.arm
                and isinstance(value['row'], str) and 0 < len(value['row']) <= 256)
        return value['row']

    def emit(self, channel, record):
        fold = record['fold']
        require(channel in ('metrics', 'edits', 'blind', 'hub') and fold == self.active)
        if channel == 'hub':
            require(record['closed'] and record['retired'] and record['drained'])
            self.drained = fold
        publish(self.root / f'{channel}-{fold}.json', record)
        self.records.add((channel, fold))
        if channel == 'blind':
            require(record['mind'] and record['now'] and all(m['text'] is not None for m in record['memo']))
            require(self.drained == fold and len(self.records) == 4 * fold and self.valid())
            self.completed = fold
            self.fold_until = self.until

    async def work(self, row):
        from binding import binding
        from cases import case
        from driver import run_arm
        model, protocol, effort = PAIRS[(self.arm - 1) // 2]
        bound = binding(self.controller, model=model, protocol=protocol, effort=effort, row=row,
                        guard=self.guard, emit=self.emit)

        @asynccontextmanager
        async def route(fold):
            require(self.completed == self.active == fold - 1 and self.valid())
            self.active = fold
            self.fold_until = min(self.until, time.monotonic() + 600)
            async with bound(fold) as actual:
                require(self.valid())
                yield actual

        scratch = self.root / 'scratch'
        scratch.mkdir(mode=0o700)
        await run_arm(case_name='en' if self.arm % 4 in (1, 2) else 'zh', case=case,
                      route=route, scratch=scratch, emit=self.emit, guard=self.guard)

    async def compare(self, controller):
        self.controller = controller
        ok = False
        task = None
        try:
            require(controller._loop is asyncio.get_running_loop())
            row = await self.wait_release()
            task = asyncio.create_task(self.work(row))
            while not task.done():
                require(self.valid())
                await asyncio.wait({task}, timeout=.1)
            await task
            ok = self.completed == self.drained == 3 and self.valid()
        except Exception as exc:
            # Numeric locations only, never exception text, objects or local state.
            locations = []
            while exc is not None and len(locations) < 32:
                tb = exc.__traceback__
                locations.append(0)
                while tb:
                    name = Path(tb.tb_frame.f_code.co_filename).name
                    if name in ('entry.py', 'binding.py', 'driver.py', 'cases.py'):
                        locations.append([name, tb.tb_lineno])
                    tb = tb.tb_next
                exc = exc.__context__
            publish(self.root / 'failed.json', locations)
        finally:
            self.stopped = True
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=15)
            if task is not None and task.done() and not task.cancelled():
                task.exception()
            drained = self.drained == self.active and (task is None or task.done())
            publish(self.root / 'done.json', dict(ok=ok and drained, folds=self.completed, drained=drained))


def main():
    require(sys.flags.isolated and sys.platform == 'linux' and len(sys.argv) == 3)
    os.umask(0o077)
    arm = Arm(Path(sys.argv[1]), int(sys.argv[2]))
    installed(arm.arm)
    arm.root.mkdir(mode=0o700)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from vibe import service_main
    load = service_main._load_controller

    def load_once(config, logger):
        service_main._load_controller = load
        base, settings = load(config, logger)

        class Controller(base):
            _comparison = None

            async def _on_runtime_ready(self):
                await super()._on_runtime_ready()
                if not self.shutdown_requested and self._comparison is None:
                    self._comparison = asyncio.create_task(arm.compare(self))

        return Controller, settings

    sys.argv = sys.argv[:1]
    service_main._load_controller = load_once
    service_main.main()


if __name__ == '__main__':
    main()
