"""A hung folder must neither occupy the shared executor nor publish a stale tool write."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from core.agent_core.tools import read, write
from core.agent_core.tools.bash import BashTool
from core.agent_core.tools.edit import EditTool
from core.agent_core.tools.jobs import LocalJobHost
from tests.agent_core.tools.conftest import result_text


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), 5)


async def test_twenty_readers_share_one_hang_not_the_default_executor(tmp_path, make_ctx, monkeypatch):
    bad, good = tmp_path / 'bad', tmp_path / 'good'
    for root in (bad, good):
        root.mkdir()
        (root / 'f').write_text('answer')
    entered, release = [], threading.Event()
    load = read._load

    def stall(path, *args):
        if path == str(bad / 'f'):
            entered.append(threading.current_thread().name)
            assert release.wait(10)
        return load(path, *args)

    monkeypatch.setattr(read, '_load', stall)
    tool = read.ReadTool()

    async def ask(root, i):
        ctx = replace(make_ctx(cwd=str(root)), session_id=f'session{i}')
        return await tool.execute({'path': 'f'}, ctx)

    # A tiny default pool proves isolation without tying up a machine's worth of threads.
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(asyncio.get_running_loop(), '_default_executor', pool)
        tasks = [asyncio.create_task(ask(bad, i)) for i in range(20)]
        try:
            await _until(lambda: entered)
            pulse, answer = await asyncio.wait_for(asyncio.gather(asyncio.to_thread(lambda: 42), ask(good, 20)), 2)
            assert pulse == 42 and result_text(answer) == 'answer'
            results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
            results.append(await asyncio.wait_for(ask(bad, 21), 0.5))
            assert all(r.is_error and str(bad) in result_text(r) and 'seconds' in result_text(r) for r in results)
            assert '3 seconds' in result_text(results[0])
            assert len(entered) == 1
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
    from core.folder_health import folder_silence
    await _until(lambda: folder_silence(bad) is None)
    assert result_text(await ask(bad, 22)) == 'answer'


@pytest.mark.parametrize('op', ['write', 'edit', 'publish'])
async def test_timed_out_mutation_keeps_ownership_until_cleanup(tmp_path, make_ctx, monkeypatch, op):
    target = tmp_path / 'f'
    target.write_text('original')
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    function = 'replace' if op == 'publish' else 'fsync'
    if os.name == 'nt' and op == 'publish':
        function = 'write'
    original = getattr(os, function)

    def block(*args):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
            returned.set()
        return original(*args)

    monkeypatch.setattr(os, function, block)
    ctx = make_ctx()
    tool, args = write.WriteTool(), {'path': 'f', 'content': 'older'}
    if op == 'edit':
        tool, args = EditTool(), {'path': 'f', 'edits': [{'oldText': 'original', 'newText': 'older', 'replaceAll': False}]}
    task = asyncio.create_task(tool.execute(args, ctx))
    try:
        await _until(entered.is_set)
        first = await asyncio.wait_for(task, 5)
        assert first.is_error
        assert ('not known' in result_text(first)) == (op == 'publish')
        second = await asyncio.wait_for(write.WriteTool().execute(
            {'path': 'f', 'content': 'second'}, replace(ctx, session_id='second')), 0.5)
        assert second.is_error and 'Nothing was written' in result_text(second)
        if op != 'publish':
            target.write_text('external')
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    from core.folder_health import folder_silence
    await _until(lambda: returned.is_set() and folder_silence(tmp_path) is None)
    assert target.read_text() == ('older' if op == 'publish' else 'external')
    assert not list(tmp_path.glob('.avibe-*.tmp'))
    assert not (await write.WriteTool().execute({'path': 'f', 'content': 'latest'}, ctx)).is_error
    assert target.read_text() == 'latest'


async def test_a_late_wrapper_never_gets_permission_to_launch(tmp_path, make_ctx, monkeypatch):
    host = LocalJobHost(str(tmp_path / 'jobs'))
    release, abandoned = threading.Event(), threading.Event()
    decisions = []

    def delayed(*args):
        assert release.wait(10)
        return ('late', None, None, {})

    def decide(job, decision):
        decisions.append((job, decision))
        abandoned.set()

    monkeypatch.setattr(host, '_spawn', delayed)
    monkeypatch.setattr(host, '_create_decision', decide)
    try:
        result = await asyncio.wait_for(BashTool(host).execute({'command': 'never'}, make_ctx()), 5)
        assert result.is_error and 'not started' in result_text(result)
    finally:
        release.set()
    await _until(abandoned.is_set)
    assert decisions == [('late', 'abandon')]
