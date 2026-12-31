"""A project on a drive that does not answer: the others are still read, a takeover touches nothing, the loop goes on."""

import asyncio
import json
import threading
import time
from unittest.mock import AsyncMock

import pytest

from core.handlers.model_hub import migration_journal, migration_persisted
from core.handlers.model_hub.service import ModelHubError
from tests.scenarios.model_hub.test_model_hub_migration_scenarios import _isolate_native_home, _service, _write


def _claude(key):
    return json.dumps({"env": {"ANTHROPIC_API_KEY": key}})


@pytest.fixture
def silent(monkeypatch):
    """Whatever is read below ``silent.root`` hangs until the test ends."""
    real = migration_journal._read_regular

    class Drive:
        root = None
        asked = 0
        release = threading.Event()

        @classmethod
        def answer(cls):
            cls.release.set()
            time.sleep(0.1)
            cls.release = threading.Event()

    def read(path):
        if Drive.root is not None and path.is_relative_to(Drive.root):
            Drive.asked += 1
            Drive.release.wait(8)
        return real(path)

    monkeypatch.setattr(migration_journal, "_read_regular", read)
    monkeypatch.setattr(migration_persisted, "_read_regular", read)
    yield Drive
    Drive.release.set()


@pytest.fixture
def two_projects(monkeypatch, tmp_path):
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    good, gone = tmp_path / "good", tmp_path / "gone"
    for project, key in ((good, "fixture-good-key"), (gone, "fixture-gone-key")):
        _write(project / ".claude/settings.json", _claude(key))
    service, store, adapter = _service(tmp_path, migration_home=home)
    service.migration_project_roots = lambda: (good, gone)
    return service, adapter, good, gone


def test_the_other_project_is_still_listed(silent, two_projects):
    service, _, good, gone = two_projects
    silent.root = gone
    began = time.monotonic()
    items = service.migration_scan()["items"]
    assert time.monotonic() - began < 6  # Once 3 s for the project, not for each of its files.
    assert silent.asked == 1
    [found] = [item for item in items if item["proposed_action"] == "import"]
    assert found["source_paths"] == [str(good / ".claude/settings.json")]
    lost = [item for item in items if item is not found]  # One row for each backend, whatever files it may have there.
    assert sorted(item["backend"] for item in lost) == ["claude", "codex", "opencode"]
    assert all(item["config_blocker"] and item["notes_key"].endswith(".blocked.silent") for item in lost)
    assert all(item["source_paths"][0].startswith(str(gone)) for item in lost)


def test_many_silent_projects_on_one_drive_fit_into_the_time_of_a_scan(silent, two_projects, tmp_path):
    service, _, good, _ = two_projects
    silent.root = tmp_path / "drive"
    gone = [silent.root / str(n) for n in range(20)]
    for project in gone:
        _write(project / ".claude/settings.json", _claude("fixture-far-key"))
    service.migration_project_roots = lambda: (good, *gone)
    began = time.monotonic()
    rows = {path: item for item in service.migration_scan()["items"] for path in item["source_paths"]}
    assert time.monotonic() - began < 9
    assert rows[str(good / ".claude/settings.json")]["proposed_action"] == "import"
    assert all(rows[str(project / ".claude/settings.json")]["proposed_action"] != "import" for project in gone)


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["a takeover", "the home folder"])
async def test_a_scan_ends_with_a_refusal_and_never_with_an_empty_list(silent, two_projects, tmp_path, monkeypatch, held_by):
    from core.handlers.model_hub import rpc

    service, *_ = two_projects
    real = asyncio.wait_for
    monkeypatch.setattr(rpc.asyncio, "wait_for", lambda job, seconds: real(job, seconds / 20))
    if held_by == "a takeover":
        await service._migration_lock.acquire()
    else:
        silent.root = tmp_path / "native"  # Not a project: without it there is no answer at all.
    with pytest.raises(ModelHubError) as refused:
        await real(rpc.dispatch_model_hub_rpc(service, "migration_scan", {}), 5)
    assert (refused.value.code, refused.value.status) == ("migration_item_conflict", 409)
    assert service._migration_lock.locked() is (held_by == "a takeover")


@pytest.mark.parametrize("clean", [False, True])
def test_a_project_that_falls_silent_at_any_look_of_a_takeover_stops_it(silent, two_projects, monkeypatch, clean):
    """Also at the last one, whose list is only used to find the keys an earlier import left behind."""
    from core.handlers.model_hub import migration

    service, adapter, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    real, looks = migration.scan_native_configs, []

    def scan(*args, **kwargs):
        looks.append(1)
        silent.root = gone if len(looks) == silent_look else None
        try:
            return real(*args, **kwargs)
        finally:
            silent.root = None

    monkeypatch.setattr(migration, "scan_native_configs", scan)
    for silent_look in range(1, (4 if clean else 2) + 1):
        looks.clear()
        with pytest.raises(ModelHubError) as refused:
            asyncio.run(service.migration_apply(ids, clean_api_keys=clean))
        assert len(looks) == silent_look and refused.value.status == 409
        assert [path.read_bytes() for path in files] == before and not adapter.provisioned
        silent.answer()
    looks.clear()
    silent_look = 0
    assert asyncio.run(service.migration_apply(ids, clean_api_keys=clean))["applied"] == 2
    assert len(looks) == (4 if clean else 2)  # Every look was tried above.


def test_a_takeover_that_cannot_see_everything_touches_nothing(silent, two_projects):
    service, adapter, good, gone = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    assert len(ids) == 2
    before = [(p / ".claude/settings.json").read_bytes() for p in (good, gone)]
    silent.root = gone
    for chosen in (ids, ids[:1], ids[1:]):
        with pytest.raises(ModelHubError) as refused:
            asyncio.run(service.migration_apply(chosen, clean_api_keys=True))
        assert (refused.value.code, refused.value.status) == ("migration_item_conflict", 409)
    assert [(p / ".claude/settings.json").read_bytes() for p in (good, gone)] == before
    assert not adapter.provisioned and service.migration_journal.load() is None


@pytest.mark.asyncio
async def test_the_loop_answers_while_the_projects_are_looked_up(two_projects):
    service, *_ = two_projects
    release, asked = threading.Event(), threading.Event()

    def roots():
        asked.set()
        release.wait(10)
        return ()

    service.migration_project_roots = roots
    job = asyncio.create_task(service.migration_apply(["x"], False))
    blocks = asyncio.create_task(service._native_config_blocks_launch(service.store.load(), "claude"))
    try:
        began = time.monotonic()
        while not asked.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert time.monotonic() - began < 2 and not job.done() and not blocks.done()
    finally:
        release.set()
        await asyncio.gather(job, blocks, return_exceptions=True)


def test_a_project_known_only_by_a_link_is_not_read_under_that_name(monkeypatch, tmp_path):
    """It was silent when asked where it lies, and answers now: consent would be bound to the wrong path."""
    home = tmp_path / "native"
    _isolate_native_home(monkeypatch, home)
    _write(tmp_path / "real/.claude/settings.json", _claude("fixture-real-key"))
    (tmp_path / "link").symlink_to(tmp_path / "real")
    service, *_ = _service(tmp_path, migration_home=home)
    service.migration_project_roots = lambda: (tmp_path / "link",)
    items = service.migration_scan()["items"]
    assert len(items) == 3 and all(item["notes_key"].endswith(".blocked.silent") for item in items)


def test_a_silent_project_keeps_its_name(monkeypatch, tmp_path):
    from core.handlers.model_hub import service as module
    from pathlib import Path

    release = threading.Event()
    real = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: release.wait(30) if self.name == "gone" else real(self, *a, **k))
    try:
        (tmp_path / "real").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "real")
        assert module._project_root(str(tmp_path / "link")) == real(tmp_path / "real")
        assert module._project_root(str(tmp_path / "gone")) == tmp_path / "gone"
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_check_files", "_compare_files", "_apply_files", "_check_applied_files", "_restore_files"])
async def test_a_takeover_step_that_hangs_leaves_the_loop_free_and_then_ends_whole(two_projects, monkeypatch, step):
    """Every step on the files, the way back too: it waits as long as it must, off the loop, and no file is left half done."""
    from core.handlers.model_hub import migration

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    entered, release = threading.Event(), threading.Event()
    real = getattr(migration, step)

    def hang(*args, **kwargs):
        entered.set()
        release.wait(20)
        return real(*args, **kwargs)

    monkeypatch.setattr(migration, step, hang)
    if step == "_restore_files":
        def fail(record):
            raise OSError("drive went away")
        monkeypatch.setattr(migration, "_apply_files", fail)
    job = asyncio.create_task(service.migration_apply(ids, clean_api_keys=True))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.01)
            assert not job.done()
        ticks = 0
        for _ in range(20):
            await asyncio.sleep(0.01)
            ticks += 1
        assert ticks == 20 and not job.done()
        job.cancel()  # The page is gone. The step still ends, and what comes behind it too.
        await asyncio.sleep(0.05)
        assert not job.done() and service._migration_lock.locked()
    finally:
        release.set()
    result, = await asyncio.gather(job, return_exceptions=True)
    if step == "_restore_files":
        assert isinstance(result, ModelHubError) and [path.read_bytes() for path in files] == before
    else:
        assert result["applied"] == 2 and all(b"fixture-" not in path.read_bytes() for path in files)
    assert not service._migration_lock.locked() and service.migration_journal.load() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["_check_files", "_compare_files", "_apply_files", "_check_applied_files", "_restore_files"])
async def test_a_cancelled_takeover_keeps_its_lock_until_the_step_has_ended(two_projects, monkeypatch, step):
    """The takeover's own task is cancelled, as a shutdown does it, while a step on the files hangs."""
    from core.handlers.model_hub import migration

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    entered, release = threading.Event(), threading.Event()
    real, apply = getattr(migration, step), migration._apply_files

    def hang(*args, **kwargs):
        entered.set()
        release.wait(20)
        return real(*args, **kwargs)

    def fail(record):
        raise OSError("drive went away")

    monkeypatch.setattr(migration, step, hang)
    if step == "_restore_files":
        monkeypatch.setattr(migration, "_apply_files", fail)
    job = asyncio.create_task(service.migration_apply(ids, clean_api_keys=True))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.01)
        service._migration_task.cancel()  # Not the page: that one the takeover outlives anyway.
        await asyncio.sleep(0.1)
        assert service._migration_lock.locked()
    finally:
        release.set()
        await asyncio.gather(job, service._migration_task, return_exceptions=True)
    monkeypatch.setattr(migration, step, real)
    monkeypatch.setattr(migration, "_apply_files", apply)
    try:
        await migration.recover_native_migration(service)  # The next start.
    except migration.MigrationConflictError:
        assert step == "_restore_files"  # Says so once it has brought everything back.
    now = [path.read_bytes() for path in files]
    assert now == before or all(b"fixture-" not in data for data in now)
    assert service.migration_journal.load() is None


@pytest.mark.parametrize("seen", ["at once", "at the next start"])
def test_a_project_without_a_key_that_falls_silent_stops_an_import_before_the_first_key_is_out(
    silent, two_projects, tmp_path, monkeypatch, seen,
):
    """Its files are only compared. It must not hold up an import that has begun, nor the start behind it."""
    from core.handlers.model_hub import migration

    service, _, good, gone = two_projects
    bare = tmp_path / "bare"
    bare.mkdir()
    service.migration_project_roots = lambda: (good, gone, bare)
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    real, order = migration._compare_files, []

    def compare(record):
        order.append("compare")
        if seen == "at the next start" and len(order) == 1:
            raise OSError("the process ends here")  # Its journal stays, nothing is brought back.
        silent.root = bare
        try:
            real(record)
        finally:
            silent.root = None

    def key_out(*args, **kwargs):
        order.append("key")
        raise AssertionError("a key was taken out")

    monkeypatch.setattr(migration, "_compare_files", compare)
    monkeypatch.setattr(migration, "_apply_files", key_out)
    began = time.monotonic()
    if seen == "at once":
        with pytest.raises(ModelHubError) as refused:
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
        assert refused.value.status == 409
    else:
        monkeypatch.setattr(migration, "_revert_takeover", _ended(migration._revert_takeover, order))
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
        assert service.migration_journal.load()["phase"] == "prepared"
        with pytest.raises(migration.MigrationConflictError):  # Said once to the start, which goes on.
            asyncio.run(service.recover_runtime_intent())
        assert order == ["compare", "compare"]
        asyncio.run(service.recover_runtime_intent())
    assert time.monotonic() - began < 9
    assert "key" not in order and [path.read_bytes() for path in files] == before
    assert service.migration_journal.load() is None and not service.migration_blocked_backends


def _ended(revert, order):
    async def after(host, record):
        if len(order) > 1:  # The first process is gone and brings nothing back.
            await revert(host, record)
    return after


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_at", ["prepared", "exposed"])
async def test_a_start_does_not_wait_for_a_folder_an_unfinished_import_needs(silent, two_projects, monkeypatch, stopped_at):
    """Keys are out already when Avibe ends. The next start meets a silent folder: everything else goes on, no lock is
    held, and the import is brought back or finished by itself once the folder answers."""
    from core.handlers.model_hub import migration, service_usage_probe

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    revert, real = migration._revert_takeover, {name: getattr(migration, name) for name in ("_apply_files", "_check_applied_files")}

    def ends(record):
        real["_apply_files"](record)
        raise OSError("the process ends here")

    async def nothing(host, record):
        return None

    monkeypatch.setattr(migration, "_revert_takeover", nothing)
    monkeypatch.setattr(migration, "_apply_files" if stopped_at == "prepared" else "_check_applied_files",
                        ends if stopped_at == "prepared" else lambda record: ends({"files": []}))
    with pytest.raises(ModelHubError):
        await service.migration_apply(ids, clean_api_keys=True)
    assert service.migration_journal.load()["phase"] == stopped_at
    assert all(b"fixture-" not in path.read_bytes() for path in files)
    monkeypatch.setattr(migration, "_revert_takeover", revert)
    for name, step in real.items():
        monkeypatch.setattr(migration, name, step)

    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.2)
    silent.root = gone
    began = time.monotonic()
    await service.recover_runtime_intent()
    assert time.monotonic() - began < 9
    assert service.migration_blocked_backends == {"claude"} and service.migration_journal.load() is not None
    await asyncio.wait_for(service._ensure_engine_synced(), 8)  # What every model request asks for first.
    assert not service._takeover_task.done()

    silent.root = None
    silent.answer()
    await asyncio.wait_for(asyncio.shield(service._takeover_task), 15)
    now = [path.read_bytes() for path in files]
    assert now == before if stopped_at == "prepared" else all(b"fixture-" not in data for data in now)
    assert not service.migration_blocked_backends
    left = service.migration_journal.load()
    assert left is None or left["phase"] == "complete"


@pytest.mark.asyncio
async def test_an_import_that_meets_a_silent_folder_behind_the_keys_says_so_and_ends_by_itself(silent, two_projects, monkeypatch):
    from core.handlers.model_hub import migration, service_usage_probe

    service, _, good, gone = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    real = migration._apply_files

    def then_silent(record):
        real(record)
        silent.root = gone

    monkeypatch.setattr(migration, "_apply_files", then_silent)
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.2)
    with pytest.raises(ModelHubError) as refused:
        await service.migration_apply(ids, clean_api_keys=True)
    assert (refused.value.code, refused.value.status) == ("migration_recovery_pending", 409)
    silent.root = None
    silent.answer()
    await asyncio.wait_for(asyncio.shield(service._takeover_task), 15)
    assert not service.migration_blocked_backends and len(service.store.load().sources) == 2


@pytest.mark.asyncio
async def test_a_stop_does_not_wait_for_the_next_look_at_a_silent_folder(two_projects):
    service, *_ = two_projects
    service.adapter.stop = AsyncMock()
    service._finish_takeover_later()
    began = time.monotonic()
    await service.stop()
    assert time.monotonic() - began < 2 and service._takeover_task is None
    service._finish_takeover_later()
    assert service._takeover_task is None


def _unfinished(two_projects, monkeypatch):
    """An import whose keys are out and whose receipt is missing, as a process that ended leaves it."""
    from core.handlers.model_hub import migration

    service, *_ = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    check = migration._check_applied_files

    def ends(record):
        raise OSError("the process ends here")

    monkeypatch.setattr(migration, "_check_applied_files", ends)
    with pytest.raises(ModelHubError):
        asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    monkeypatch.setattr(migration, "_check_applied_files", check)
    assert service.migration_journal.load()["phase"] == "exposed"
    return service, ids


def test_an_import_a_person_has_finished_meanwhile_is_not_taken_up_again(two_projects, monkeypatch):
    from core.handlers.model_hub import service_usage_probe

    service, ids = _unfinished(two_projects, monkeypatch)
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)
    guard, entered = service.migration_guard, []

    def counted(backends, **more):
        entered.append(backends)
        return guard(backends, **more)

    async def scene():
        _new_process(service)
        async with service._migration_lock:
            service._finish_takeover_later()
            await asyncio.sleep(0.3)  # It is awake and waits for the lock.
            record = service.migration_journal.load()
            service.migration_journal.complete(record)
            service.migration_blocked_backends.clear()
            service.migration_guard = counted
        await asyncio.wait_for(asyncio.shield(service._takeover_task), 5)

    asyncio.run(scene())
    assert not entered and not service.migration_blocked_backends


@pytest.mark.parametrize("keychain", [False, True])
def test_a_program_started_while_the_files_are_compared_stops_the_import_before_a_write(two_projects, monkeypatch, keychain):
    from contextlib import asynccontextmanager

    from core.backend_restart import NativeMigrationBlockedError
    from core.handlers.model_hub import migration

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]
    running, written, compare = [], [], migration._compare_files

    @asynccontextmanager
    async def guard(backends, **more):
        async def verify_idle():
            if running:
                raise NativeMigrationBlockedError("native_process_running", backends)
        yield verify_idle

    def slow(record):
        if keychain:
            operation = {"kind": "keychain", "service": "s", "account": "a", "before": {}, "after": {}}
            record["keychain"] = [{"version": 1, "backend": "claude", "operations": [operation]}]
        compare(record)
        running.append("claude")

    service.migration_guard = guard
    monkeypatch.setattr(migration, "_compare_files", slow)
    monkeypatch.setattr(migration, "_apply_files", lambda record: written.append("files"))
    monkeypatch.setattr(migration, "apply_keychain_edit", lambda edit, reverse=False: reverse or written.append("keychain"))
    with pytest.raises(ModelHubError) as refused:
        asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert refused.value.code == "migration_native_busy"
    assert not written and [path.read_bytes() for path in files] == before


def test_a_journal_that_cannot_be_read_for_a_while_opens_nothing_and_is_said_once(two_projects, monkeypatch, caplog):
    from core.handlers.model_hub import service_usage_probe

    service, _ = _unfinished(two_projects, monkeypatch)
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)

    load, reads = service.migration_journal.load, []

    def unreadable():
        reads.append(set(service.migration_blocked_backends))
        if len(reads) < 9:
            raise OSError("journal")
        return load()

    async def scene():
        _new_process(service)
        monkeypatch.setattr(service.migration_journal, "load", unreadable)
        service._finish_takeover_later()
        await asyncio.wait_for(asyncio.shield(service._takeover_task), 5)

    asyncio.run(scene())
    assert all(blocked == {"claude"} for blocked in reads[:9]) and not service.migration_blocked_backends
    assert caplog.text.count("is tried again") == 1


def _new_process(service):
    service._migration_lock = asyncio.Lock()
    service._takeover_stopped = asyncio.Event()
    service._resume_runtime_later = lambda: None


@pytest.mark.parametrize("stopped_at", ["prepared", "exposed"])
def test_a_drive_that_is_not_plugged_in_at_a_start_is_waited_for(two_projects, monkeypatch, tmp_path, stopped_at):
    """Taken for a changed file it would close every assistant until Avibe starts again."""
    from core.handlers.model_hub import migration, service_usage_probe

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    if stopped_at == "exposed":
        _unfinished(two_projects, monkeypatch)
    else:
        ids, revert, apply = [item["id"] for item in service.migration_scan()["items"]], migration._revert_takeover, migration._apply_files

        def ends(record):
            apply(record)
            raise OSError("the process ends here")

        monkeypatch.setattr(migration, "_revert_takeover", AsyncMock())
        monkeypatch.setattr(migration, "_apply_files", ends)
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
        monkeypatch.setattr(migration, "_revert_takeover", revert)
        monkeypatch.setattr(migration, "_apply_files", apply)
        assert service.migration_journal.load()["phase"] == "prepared"
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)
    drawer = tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert service.migration_blocked_backends == {"claude"}
        await asyncio.sleep(0.3)  # Several looks.
        assert not service._takeover_task.done() and not gone.exists()
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._takeover_task), 10)

    asyncio.run(scene())
    now = [path.read_bytes() for path in files]
    assert now == before if stopped_at == "prepared" else all(b"fixture-" not in data for data in now)
    assert service.migration_journal.load() is None and not service.migration_blocked_backends


@pytest.mark.parametrize("mended", [True, False])
def test_the_waiting_ends_only_for_what_no_later_look_mends(two_projects, monkeypatch, caplog, mended):
    from core.handlers.model_hub import service_usage_probe

    service, _ = _unfinished(two_projects, monkeypatch)
    _, _, good, _ = two_projects
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)
    start, tries = service.adapter.start, []

    async def engine():
        tries.append(1)
        if len(tries) < 4:
            raise ModelHubError("engine_down", status=503)
        return await start()

    async def scene():
        _new_process(service)
        monkeypatch.setattr(service.adapter, "start", engine)
        if not mended:
            (good / ".claude/settings.json").write_text(_claude("fixture-somebody-elses"))
        service._finish_takeover_later()
        await asyncio.wait_for(asyncio.shield(service._takeover_task), 10)

    asyncio.run(scene())
    assert len(tries) > 3 if mended else not tries
    assert service.migration_blocked_backends == (set() if mended else {"claude"})
    assert caplog.text.count("is tried again") == (1 if mended else 0)
    assert caplog.text.count("cannot be finished") == (0 if mended else 1)


def test_a_login_that_cannot_be_confirmed_is_not_tried_for_ever(two_projects, monkeypatch, tmp_path, caplog):
    """The engine cannot tell a dead login from a line that is down, and each try waits for every running answer."""
    from core.handlers.model_hub import service_usage_probe

    _write(tmp_path / "native/.claude/.credentials.json", json.dumps({"claudeAiOauth": {"accessToken": "inert", "refreshToken": "inert"}}))
    service, ids = _unfinished(two_projects, monkeypatch)
    assert "oauth" in {credential["kind"] for credential in service.migration_journal.load()["credentials"]}
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)
    validate, tries = service.adapter.validate_oauth_credential, []

    async def unknown(ref):
        tries.append(ref)
        raise RuntimeError("inconclusive")

    async def scene():
        _new_process(service)
        monkeypatch.setattr(service.adapter, "validate_oauth_credential", unknown)
        service._finish_takeover_later()
        await asyncio.wait_for(asyncio.shield(service._takeover_task), 10)
        assert len(tries) == 3 and service.migration_blocked_backends == {"claude"}
        assert caplog.text.count("cannot be finished") == 1
        monkeypatch.setattr(service.adapter, "validate_oauth_credential", validate)
        await service.migration_apply(ids, clean_api_keys=True)  # His own press goes on from there.

    asyncio.run(scene())
    assert service.migration_journal.load() is None and not service.migration_blocked_backends
