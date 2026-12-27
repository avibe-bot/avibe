"""Hosted offline checks: controller admission, in-flight stop, limits and fixture integrity."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cases import case  # noqa: E402
from entry import Arm, installed, publish  # noqa: E402
from core.agent_core.harness.context import mind_labels, review_mind  # noqa: E402


async def check(reason):
    with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as tmp:
        root = Path(tmp).resolve()/'arm-02'
        root.mkdir()
        arm = Arm(root, time.time()+3)
        controller = SimpleNamespace(_loop=asyncio.get_running_loop(), shutdown_requested=False)
        started = asyncio.Event()
        stopped = asyncio.Event()
        record = {'arm': 2, 'row': 'test'}

        async def work(row):
            arm.active = 1
            started.set()
            try:
                if reason == 'loop':
                    assert all(arm.guard(1, i) for i in range(1, 9))
                    assert not arm.guard(1, 9) and not arm.guard(1, 1)
                    return
                await asyncio.Event().wait()
            finally:
                stopped.set()

        arm.work = work
        if reason == 'preexisting':
            publish(arm.release, record)
        task = asyncio.create_task(arm.compare(controller))
        await asyncio.sleep(.02)
        assert not started.is_set()
        if reason != 'preexisting':
            assert (root/'ready.json').exists()
            if reason == 'wrong':
                record['arm'] = 1
            publish(arm.release, record)
            if reason != 'wrong':
                await asyncio.wait_for(started.wait(), 1)
                if reason == 'replace':
                    publish(root/'other', record)
                    (root/'other').replace(arm.release)
                if reason == 'shutdown':
                    controller.shutdown_requested = True
                if reason == 'stop':
                    (root/'stop').touch()
                if reason == 'absolute':
                    arm.cutoff = time.time() - 1
                if reason == 'timeout':
                    arm.fold_until = time.monotonic() - 1
                assert not arm.guard(1, 1)
        await asyncio.wait_for(task, 1)
        assert stopped.is_set() == started.is_set() == (reason not in ('preexisting', 'wrong'))
        assert json.loads((root/'done.json').read_text()) == dict(ok=False, folds=0, drained=not started.is_set())
        print('FENCE', reason, 'PASS')


if __name__ == '__main__':
    assert os.environ['GITHUB_ACTIONS'] == 'true'
    installed(2)
    try:
        installed(1)
    except ValueError:
        pass
    else:
        raise AssertionError('wrong-build')
    for name, markers in [('en', ('450', 'Tuesday', '90 days')), ('zh', ('15 分钟', '周工汇总', '32 MB'))]:
        mind, steps = case(name)
        assert len(steps) == 3 and all(len(step) == 5 for step in steps)
        assert '\n@17 ' in mind and '@17' not in mind_labels(mind)
        assert not review_mind(mind, mind, 200000).problems()
        lengths = [max(len(line) for line in mind.splitlines() if marker in line) for marker in markers]
        print('CASE', name, (len(mind.encode())+3)//4, lengths, flush=True)
    for item in ('preexisting', 'wrong', 'loop', 'shutdown', 'stop', 'replace', 'absolute', 'timeout'):
        asyncio.run(check(item))
