"""A project on a drive that does not answer: the others are still read, a takeover touches nothing, the loop goes on."""

import asyncio
import json
import os
import threading
import time
from unittest.mock import AsyncMock

import pytest

from core.handlers.model_hub import migration_journal, migration_persisted
from core.handlers.model_hub.service import ModelHubError
from tests.scenarios.model_hub.test_model_hub_migration_scenarios import (
    _isolate_native_home, _service, _write, _write_claude_oauth,
)


def _claude(key):
    return json.dumps({"env": {"ANTHROPIC_API_KEY": key}})


@pytest.fixture(autouse=True)
def _fast_silent_folder_timeout(monkeypatch):
    """Keep real folder-timeout backoff while scaling the 3 s probe budget down for tests."""
    from core import folder_health
    from core.handlers.model_hub import migration as migration_mod, service as service_mod

    real_read_folder_sync = folder_health.read_folder_sync

    def _fast_read_folder_sync(root, operation, *, timeout=0.2, abandon=None):
        return real_read_folder_sync(root, operation, timeout=timeout, abandon=abandon)

    for target_mod in (folder_health, migration_persisted, migration_mod, service_mod):
        monkeypatch.setattr(target_mod, "read_folder_sync", _fast_read_folder_sync)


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
    scan = service.migration_scan()
    items = scan["items"]
    assert scan["silent_projects"] == ["gone"]
    assert time.monotonic() - began < 6  # Once 3 s for the project, not for each of its files.
    assert silent.asked == 1
    [found] = [item for item in items if item["proposed_action"] == "import"]
    assert found["source_paths"] == [str(good / ".claude/settings.json")]
    lost = [item for item in items if item is not found]  # One row for each backend, whatever files it may have there.
    assert sorted(item["backend"] for item in lost) == ["claude", "codex", "opencode"]
    assert all(not item["config_blocker"] and item["notes_key"].endswith(".blocked.silent") for item in lost)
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


def test_a_key_that_can_no_longer_be_seen_is_not_imported_unseen(silent, two_projects):
    """He chose it while its project answered."""
    service, adapter, good, gone = two_projects
    rows = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    far = [item["id"] for item in rows if item["source_paths"][0].startswith(str(gone))]
    before = [(p / ".claude/settings.json").read_bytes() for p in (good, gone)]
    silent.root = gone
    for chosen in ([item["id"] for item in rows], far):
        with pytest.raises(ModelHubError) as refused:
            asyncio.run(service.migration_apply(chosen, clean_api_keys=True))
        assert (refused.value.code, refused.value.status) == ("migration_item_conflict", 409)
    assert [(p / ".claude/settings.json").read_bytes() for p in (good, gone)] == before
    assert not adapter.provisioned and service.migration_journal.load() is None


@pytest.mark.parametrize("clean", [False, True])
@pytest.mark.parametrize("same_key", [False, True])
def test_an_import_takes_what_it_can_see_and_names_the_silent_project(silent, two_projects, clean, same_key):
    service, adapter, good, gone = two_projects
    mine, far = good / ".claude/settings.json", gone / ".claude/settings.json"
    if same_key:
        far.write_bytes(mine.read_bytes())
    before = far.read_bytes()
    service.migration_project_names = lambda roots: [f"My {root.name}" for root in roots]

    def importable():
        return [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]

    silent.root = gone
    [found] = importable()
    silent.asked, began = 0, time.monotonic()
    done = asyncio.run(service.migration_apply([found["id"]], clean_api_keys=clean))
    assert time.monotonic() - began < 6 and silent.asked <= 1  # Not asked again at every further look.
    assert (done["applied"], done["silent_projects"]) == (1, ["My gone"])
    assert (b"fixture-" in mine.read_bytes()) is not clean and far.read_bytes() == before
    assert len(service.store.load().sources) == 1 and service.migration_journal.load() is None
    silent.root = None
    silent.answer()
    listed = [item["source_paths"] for item in importable()]
    # The Hub has the very same key already. Kept in his files on purpose, it is one matter; cleaned, the other file is another.
    assert listed == ([] if same_key and not clean else [[str(far)]])
    if listed:
        done = asyncio.run(service.migration_apply([item["id"] for item in importable()], clean_api_keys=clean))
        assert (done["applied"], done["silent_projects"]) == (1, [])
        assert (b"fixture-" in far.read_bytes()) is not clean and not importable()
        assert len(service.store.load().sources) == (1 if same_key else 2)


@pytest.mark.parametrize("clean", [True, False])
@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "DEEPSEEK_API_KEY"])  # The second is a key only because a file refers to it.
def test_a_line_of_the_shell_stays_for_a_silent_project_and_is_listed_again_with_it(
    silent, two_projects, monkeypatch, tmp_path, clean, name,
):
    from core.handlers.model_hub import service_usage_probe

    service, _, good, gone = two_projects
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    shell, config = tmp_path / "native/.zshrc", good / "opencode.json"
    line = f'export {name}="fixture-shell-key"\n'
    _write(shell, line)
    _write(gone / "opencode.json", json.dumps({"provider": {"openai": {"options": {"apiKey": f"{{env:{name}}}"}}}}))
    _write(config, json.dumps({"provider": {
        "openai": {"options": {"apiKey": f"{{env:{name}}}"}}, "anthropic": {"options": {"apiKey": "fixture-plain-key"}},
    }}))

    def importable():
        return [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]

    async def scene():
        silent.root = gone
        ids = [item["id"] for item in importable()]
        for _ in range(2):  # The second press is for an answer that was lost on its way.
            done = await service.migration_apply(ids, clean_api_keys=clean)
            assert (done["silent_projects"], done["shell_kept"]) == (["gone"], clean) and not importable()
        assert shell.read_text() == line and name in config.read_text()
        assert ("fixture-plain-key" in config.read_text()) is not clean
        await asyncio.sleep(0.3)
        assert not importable() and service._absent_task.done() is not clean
        silent.root = None
        silent.answer()
        if clean:
            await asyncio.wait_for(asyncio.shield(service._absent_task), 15)
        listed = sorted({path for item in importable() for path in item["source_paths"]})
        far = str(gone / ".claude/settings.json")
        if not clean:  # He left them all where they are, on purpose.
            assert listed == [far]
            return
        assert {far, str(shell), str(config)} <= {*listed}
        done = await service.migration_apply([item["id"] for item in importable()], clean_api_keys=True)
        assert (done["silent_projects"], done["shell_kept"]) == ([], False)

    asyncio.run(scene())
    if clean:
        assert name not in shell.read_text() + config.read_text() + (gone / "opencode.json").read_text()
        assert not importable() and len(service.store.load().sources) == 4  # One of them serves whoever names the shell's key.


def test_projects_that_are_owed_something_are_asked_together_and_each_for_itself(silent, two_projects, monkeypatch, tmp_path):
    """Three on one drive that is silent, later a file nobody may read in one of them."""
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, adapter, good, gone = two_projects
    drive, drawer = tmp_path / "drive", tmp_path / "in the drawer"
    places = [drive / name for name in ("a", "b", "c")]
    for place in places:
        _write(place / ".claude/settings.json", _claude(f"fixture-{place.name}"))
    service.migration_project_roots = lambda: (good, *places)
    _cut_off(two_projects, monkeypatch, "prepared")
    drive.rename(drawer)
    real = migration_journal._read_regular

    def refused(path):
        if path.is_relative_to(places[0]):
            raise PermissionError(13, "not yours")
        return real(path)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert len(_owed(service)) == 3
        drawer.rename(drive)
        silent.root = drive
        began = time.monotonic()
        await dispatch_model_hub_rpc(service, "migration_scan", {})
        assert time.monotonic() - began < 6 and len(_owed(service)) == 3
        silent.root = None
        silent.answer()
        with monkeypatch.context() as patch:
            patch.setattr(migration_journal, "_read_regular", refused)
            patch.setattr(migration_persisted, "_read_regular", refused)
            await service.look_after_the_absent()
        assert _owed(service) == [[str(places[0])]]
        await service.look_after_the_absent()
        assert _owed(service) == []
        service.adapter.stop = AsyncMock()
        await service.stop()

    asyncio.run(scene())
    assert not any(b"fixture-" in (place / ".claude/settings.json").read_bytes() for place in places)


@pytest.mark.asyncio
async def test_whoever_opens_the_window_when_the_project_is_back_sees_all_of_it_at_once(silent, two_projects, tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, _, good, gone = two_projects
    shell = tmp_path / "native/.zshrc"
    _write(shell, 'export OPENAI_API_KEY="fixture-shell-key"\n')

    async def opened():
        began = time.monotonic()
        rows = (await dispatch_model_hub_rpc(service, "migration_scan", {}))["items"]
        assert time.monotonic() - began < 6
        return [item["id"] for item in rows if item["proposed_action"] == "import"], {path for item in rows for path in item["source_paths"]}

    silent.root = gone
    ids, _ = await opened()
    assert (await service.migration_apply(ids, clean_api_keys=True))["shell_kept"]
    ids, paths = await opened()
    assert not ids and str(shell) not in paths
    silent.root = None
    silent.answer()
    ids, paths = await opened()  # The regular look comes once a minute.
    assert len(ids) == 2 and {str(shell), str(gone / ".claude/settings.json")} <= paths
    service.adapter.stop = AsyncMock()
    await service.stop()


def test_an_import_that_is_finished_by_a_second_press_still_names_whom_it_left_out(silent, two_projects, monkeypatch):
    service, adapter, good, gone = two_projects
    silent.root = gone
    [found] = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    with monkeypatch.context() as patch:
        patch.setattr(service, "_sync_sources", AsyncMock(side_effect=OSError("no engine")))
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply([found["id"]], clean_api_keys=True))
    assert service.migration_journal.load()["phase"] == "exposed"
    done = asyncio.run(service.migration_apply([found["id"]], clean_api_keys=True))
    assert (done["applied"], done["silent_projects"], done["shell_kept"]) == (1, ["gone"], False)


def test_an_import_that_is_done_is_not_reported_as_failed_for_a_name(silent, two_projects):
    service, _, good, gone = two_projects
    silent.root = gone
    [found] = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]

    def busy(roots):
        raise OSError("the database is busy")

    service.migration_project_names = busy
    assert asyncio.run(service.migration_apply([found["id"]]))["silent_projects"] == ["gone"]


def test_an_assistant_can_be_switched_while_a_project_is_silent(silent, two_projects):
    service, _, good, gone = two_projects
    silent.root = gone
    assert not asyncio.run(service._native_config_blocks_launch(service.store.load(), "claude"))
    (good / ".claude/settings.json").write_text("{broken")
    assert asyncio.run(service._native_config_blocks_launch(service.store.load(), "claude"))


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


def _cut_off(two_projects, monkeypatch, stopped_at):
    """Keys are out when Avibe ends; its journal says ``stopped_at``."""
    from core.handlers.model_hub import migration

    if stopped_at == "exposed":
        return _unfinished(two_projects, monkeypatch)[0]
    service, *_ = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    with monkeypatch.context() as patch:
        apply = migration._apply_files

        def ends(record):
            apply(record)
            raise OSError("the process ends here")

        async def back(host, record):
            record["phase"] = "reverting"
            host.migration_journal.save(record)

        patch.setattr(migration, "_revert_takeover", back if stopped_at == "reverting" else AsyncMock())
        patch.setattr(migration, "_apply_files", ends)
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert service.migration_journal.load()["phase"] == stopped_at
    return service


def _owed(service):
    return [copy["clean_in"] for copy in service.migration_journal.completed()["retained_native_ids"].values() if "clean_in" in copy]


@pytest.mark.parametrize("away", ["silent", "unplugged"])
@pytest.mark.parametrize("stopped_at", ["prepared", "reverting", "exposed"])
def test_a_project_that_is_away_keeps_nobody_waiting(silent, two_projects, monkeypatch, tmp_path, stopped_at, away):
    """The import was cut off, and one of its projects is away at the next start, for good or for a while."""
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, stopped_at)
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    mine, drawer = gone / ".claude/settings.json", tmp_path / "in the drawer"
    if stopped_at != "exposed":
        mine.write_text(_claude("fixture-gone-key"))  # The process may have ended before it came to this file.
    if away == "silent":
        silent.root = gone
    else:
        gone.rename(drawer)

    async def scene():
        for _start in range(2):
            _new_process(service)
            began = time.monotonic()
            await service.recover_runtime_intent()
            assert time.monotonic() - began < 9
            assert not service.migration_blocked_backends and service.migration_journal.load() is None
            assert b"fixture-" not in (good / ".claude/settings.json").read_bytes()
            assert len(service.store.load().sources) == 2 and not service.adapter.revoked
            await service._commit_synced(service.store.load(), service._clone_config(service.store.load()))  # Settings can be saved.
            assert _owed(service) == ([] if stopped_at == "exposed" else [[str(gone)]])
        await asyncio.sleep(0.3)
        assert service._absent_task.done() is (stopped_at == "exposed")
        silent.root = None
        silent.answer()
        if away == "unplugged":
            drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert b"fixture-" not in mine.read_bytes() and _owed(service) == []


@pytest.mark.parametrize("meanwhile", ["another key", "removed from Avibe", "its own sign-in", "copy removed", "another setting"])
def test_what_he_did_while_the_project_was_away_counts(two_projects, monkeypatch, tmp_path, meanwhile):
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    mine, drawer = gone / ".claude/settings.json", tmp_path / "in the drawer"
    mine.write_text(_claude("fixture-gone-key"))
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert _owed(service) == [[str(gone)]]
        config = service.store.load()
        if meanwhile == "another key":
            (drawer / ".claude/settings.json").write_text(_claude("fixture-his-new-key"))
        elif meanwhile == "another setting":
            (drawer / ".claude/settings.json").write_text(json.dumps({"env": {"ANTHROPIC_API_KEY": "fixture-gone-key"}, "model": "his"}))
        elif meanwhile == "removed from Avibe":
            service.migration_project_roots = lambda: (good,)
        elif meanwhile == "its own sign-in":
            config.agents["claude"].mode = "direct"
        else:
            [copy] = [copy for copy in service.migration_journal.completed()["retained_native_ids"].values() if "clean_in" in copy]
            config.sources = [source for source in config.sources if source.id != copy["source_id"]]
        service.store.save(config)
        left = (drawer / ".claude/settings.json").read_bytes()
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)
        return left

    left = asyncio.run(scene())
    if meanwhile == "another setting":
        assert json.loads(mine.read_bytes()) == {"model": "his"} or json.loads(mine.read_bytes()) == {"env": {}, "model": "his"}
    else:
        assert mine.read_bytes() == left
    assert _owed(service) == []


@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("cut", [
    "before the first write", "while the files are written", "before the settings are saved", "while the copies are withdrawn",
])
def test_each_mark_says_which_way_is_safe(two_projects, monkeypatch, tmp_path, cut, away):
    """The engine cannot be made ready at the next start, so that start would like to go back. No key may be lost, and
    where every file still has its own he gets everything back at once, absent folder or not."""
    from core.handlers.model_hub import migration

    service, adapter, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    before = [path.read_bytes() for path in files]
    ids = [item["id"] for item in service.migration_scan()["items"]]

    def ends(*_args, **_kwargs):
        raise OSError("the process ends here")

    with monkeypatch.context() as patch:
        if cut == "before the first write":
            patch.setattr(migration, "_revert_takeover", AsyncMock())
            patch.setattr(migration, "_compare_files", ends)
        elif cut == "while the files are written":
            apply, patched = migration._apply_files, []
            patch.setattr(migration, "_revert_takeover", AsyncMock())
            patch.setattr(migration, "_apply_files", lambda record: (apply(record), patched.append(1), ends()))
        elif cut == "before the settings are saved":
            patch.setattr(migration, "_revert_takeover", AsyncMock())
            patch.setattr(service, "_save_config", ends)
        else:
            patch.setattr(migration, "_apply_files", ends)
            patch.setattr(service, "_rollback_credential", ends)
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    record = service.migration_journal.load()
    assert (bool(record.get("writing")), bool(record.get("restored"))) == {
        "before the first write": (False, False), "while the files are written": (True, False),
        "before the settings are saved": (True, False),
        "while the copies are withdrawn": (True, True),
    }[cut]
    drawer = tmp_path / "in the drawer"
    if away:
        gone.rename(drawer)
    if cut != "while the copies are withdrawn":
        monkeypatch.setattr(service, "_ensure_runtime_dependency", ends)
        monkeypatch.setattr(service, "_save_config", ends)

    async def scene():
        _new_process(service)
        with pytest.raises((ModelHubError, migration.MigrationConflictError)):
            await service.recover_runtime_intent()

    asyncio.run(scene())
    if away:
        drawer.rename(gone)
    if away and record.get("writing") and not record.get("restored"):
        # Forward only: its own key is out or in, the Hub has it, and 3.3.0 would not withdraw it either.
        record = service.migration_journal.load()
        assert record["forward_only"] and not adapter.revoked and files[1].read_bytes() != before[1]
        kept = [copy["credential_ref"] for copy in record["retained_native_ids"].values()]
        assert kept and not {each["credential_ref"] for each in record["credentials"]} & set(kept)
        assert not {pending.credential_ref for pending in service.revocations.list()} & set(kept)
    else:
        assert [path.read_bytes() for path in files] == before
        assert service.migration_journal.load() is None and not service.store.load().sources


def test_one_key_in_two_projects_is_cleaned_in_the_one_that_is_there(two_projects, monkeypatch, tmp_path):
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    for project in (good, gone):
        (project / ".claude/settings.json").write_text(_claude("fixture-one-key"))
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    (gone / ".claude/settings.json").write_text(_claude("fixture-one-key"))
    drawer = tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert b"fixture-" not in (good / ".claude/settings.json").read_bytes() and _owed(service) == [[str(gone)]]
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert b"fixture-" not in (gone / ".claude/settings.json").read_bytes() and _owed(service) == []


def test_one_key_in_two_projects_that_are_away_at_different_starts_is_cleaned_in_both(two_projects, monkeypatch, tmp_path):
    from core.handlers.model_hub import service_usage_probe

    service, _, good, gone = two_projects
    files = [project / ".claude/settings.json" for project in (good, gone)]
    for file in files:
        file.write_text(_claude("fixture-one-key"))
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    for file in files:
        file.write_text(_claude("fixture-one-key"))
    ready, drawer = service._ensure_runtime_dependency, tmp_path / "in the drawer"

    async def no_engine(*_args, **_kwargs):
        raise OSError("no engine")

    async def scene():
        good.rename(drawer)
        monkeypatch.setattr(service, "_ensure_runtime_dependency", no_engine)
        _new_process(service)
        with pytest.raises((ModelHubError, OSError)):
            await service.recover_runtime_intent()
        assert service.migration_journal.load()["forward_only"]
        drawer.rename(good)
        gone.rename(drawer)
        monkeypatch.setattr(service, "_ensure_runtime_dependency", ready)
        _new_process(service)
        await service.recover_runtime_intent()
        assert service.migration_journal.load() is None and _owed(service) == [sorted([str(good), str(gone)])]
        await asyncio.sleep(0.3)
        assert b"fixture-" not in files[0].read_bytes() and _owed(service) == [[str(gone)]]
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert not any(b"fixture-" in file.read_bytes() for file in files) and _owed(service) == []


def test_a_source_he_deletes_while_the_project_is_cleaned_leaves_its_key_in_the_file(two_projects, monkeypatch, tmp_path):
    """The Hub's copy goes with the Source, so the one in the file would be the last. The other key is cleaned."""
    from core.handlers.model_hub import migration, service_usage_probe

    _, _, _, gone = two_projects
    files = [gone / ".claude/settings.json", gone / ".claude/settings.local.json"]
    _write(files[1], _claude("fixture-second-key"))
    before = [file.read_bytes() for file in files]
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    for file, text in zip(files, before):
        file.write_bytes(text)
    drawer, clean, seen = tmp_path / "in the drawer", migration._clean_project, []
    gone.rename(drawer)

    def deleted_meanwhile(host, config, *more):
        done = clean(host, config, *more)
        if done and not seen:
            seen.append([file.read_bytes() for file in files])
            now = service.store.load()
            key = migration._stable_suffix("claude", "fixture-gone-key")
            [copy] = [copy for copy in service.migration_journal.completed()["retained_native_ids"].values()
                      if copy.get("key_fingerprint") == f"keymat_{key}"]
            now.sources = [source for source in now.sources if source.id != copy["source_id"]]
            service.store.save(now)
        return done

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert _owed(service) == [[str(gone)]] * 2
        monkeypatch.setattr(migration, "_clean_project", deleted_meanwhile)
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert not any(b"fixture-" in text for text in seen[0])  # Both were out when he deleted it.
    assert files[0].read_bytes() == before[0] and b"fixture-" not in files[1].read_bytes() and _owed(service) == []


@pytest.mark.parametrize("written_too", [False, True])
def test_a_project_that_names_a_variable_codex_uses_too_is_cleaned(two_projects, monkeypatch, tmp_path, written_too):
    from core.handlers.model_hub import service_usage_probe

    _, _, _, gone = two_projects
    _write(tmp_path / "native/.zshrc", 'export OPENAI_API_KEY="fixture-shell-key"\n')
    config = gone / "opencode.json"
    _write(config, json.dumps({
        "provider": {
            "openai": {"options": {"apiKey": "{env:OPENAI_API_KEY}"}}, "anthropic": {"options": {"apiKey": "fixture-own-key"}},
        },
        **({"providers": {"openai": {"settings": {"apiKey": "fixture-shell-key"}}}} if written_too else {}),
    }))
    before = config.read_bytes()
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    config.write_bytes(before)
    drawer = tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert [str(gone)] in _owed(service)
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert b"fixture-" not in config.read_bytes() and _owed(service) == []


def test_an_old_key_beside_his_new_one_is_offered_again(two_projects, monkeypatch, tmp_path):
    """The file is his now and is not touched, so both keys are finds, and he decides."""
    from core.handlers.model_hub import service_usage_probe

    _, _, _, gone = two_projects
    (gone / ".claude/settings.json").unlink()
    config = gone / "opencode.json"

    def text(second):
        return json.dumps({"provider": {
            "openai": {"options": {"apiKey": "fixture-old-key"}}, "anthropic": {"options": {"apiKey": second}},
        }})

    _write(config, text("fixture-second-key"))
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    drawer = tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        (drawer / "opencode.json").write_text(text("fixture-his-new-key"))
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert config.read_text() == text("fixture-his-new-key") and _owed(service) == []
    offered = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    assert sorted(item["vendor"] for item in offered) == ["anthropic", "openai"]


@pytest.mark.parametrize("home_is_a_project", [False, True])
def test_a_login_in_a_silent_folder_is_never_in_two_places(
    silent, two_projects, monkeypatch, tmp_path, home_is_a_project,
):
    """A login has one owner. Left out like a project, the file would be a second one as soon as the folder answers."""
    from core.handlers.model_hub import migration, service_usage_probe

    service, adapter, good, gone = two_projects
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.05)
    home = tmp_path / "native"
    login = home / ".claude/.credentials.json"
    _write_claude_oauth(home)
    if home_is_a_project:
        service.migration_project_roots = lambda: (good, gone, home)
    ids = [item["id"] for item in service.migration_scan()["items"]]

    def ends(*_args, **_kwargs):
        raise OSError("the process ends here")

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_revert_takeover", AsyncMock())
        patch.setattr(migration, "_compare_files", ends)
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert login.exists()
    use, used = adapter.activate_oauth_credential, []

    async def seen(credential_ref):
        used.append(login.exists())
        return await use(credential_ref)

    monkeypatch.setattr(adapter, "activate_oauth_credential", seen)
    silent.root = login.parent

    def answers():
        silent.root = None
        silent.answer()

    async def scene():
        _new_process(service)
        asyncio.get_running_loop().call_later(4, answers)  # Longer than a folder is waited for.
        await service.recover_runtime_intent()
        if service._takeover_task is not None:  # The start has not waited for the folder.
            await asyncio.wait_for(asyncio.shield(service._takeover_task), 15)

    asyncio.run(scene())
    # No file had been written yet, so all of it goes back.
    assert not used and login.exists() and "cred_oauth_migration_1" in adapter.revoked
    assert service.migration_journal.load() is None and not service.store.load().sources


def test_a_file_that_cannot_be_read_when_the_project_is_back_is_looked_at_again(two_projects, monkeypatch, tmp_path):
    from core.handlers.model_hub import service_usage_probe

    _, _, _, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    mine, drawer = gone / ".claude/settings.json", tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        (drawer / ".claude/settings.json").write_text(_claude("fixture-gone-key")[:-1])  # He is just writing it.
        drawer.rename(gone)
        await asyncio.sleep(0.5)
        assert _owed(service) == [[str(gone)]] and b"fixture-" in mine.read_bytes()
        mine.write_text(_claude("fixture-gone-key"))
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert b"fixture-" not in mine.read_bytes() and _owed(service) == []


def test_a_look_that_fails_is_not_the_last_one_and_is_said_once(two_projects, monkeypatch, tmp_path, caplog):
    """A file he saves while it is read, or a drive that goes away again in the middle."""
    from core.handlers.model_hub import migration, service_usage_probe

    _, _, _, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    drawer, clean, looks = tmp_path / "in the drawer", migration._clean_project, []
    gone.rename(drawer)

    def fails_at_first(*args):
        looks.append(1)
        if len(looks) < 4:
            raise migration.TakeoverStateError("native configuration changed")
        return clean(*args)

    async def scene():
        _new_process(service)
        monkeypatch.setattr(migration, "_clean_project", fails_at_first)
        drawer.rename(gone)
        service._settle_absent_later()
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    async def start():
        _new_process(service)
        await service.recover_runtime_intent()
        await service.stop()

    service.adapter.stop = AsyncMock()
    asyncio.run(start())
    caplog.clear()
    asyncio.run(scene())
    assert len(looks) == 4 and b"fixture-" not in (gone / ".claude/settings.json").read_bytes() and _owed(service) == []
    assert len([record for record in caplog.records if "could not look after a project" in record.message]) == 1


@pytest.mark.parametrize("bad", ["good", "gone"])
@pytest.mark.parametrize("trouble", ["read only", "fails at every look"])
def test_one_returned_project_does_not_hold_up_the_other(two_projects, monkeypatch, tmp_path, bad, trouble):
    from core.handlers.model_hub import migration, service_usage_probe

    if trouble == "read only" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("only a user of a POSIX system can be kept from writing by a mode")
    projects = dict(zip(("good", "gone"), two_projects[2:]))
    files = {name: project / ".claude/settings.json" for name, project in projects.items()}
    before = {name: file.read_bytes() for name, file in files.items()}
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    for name, project in projects.items():
        files[name].write_bytes(before[name])
        project.rename(tmp_path / f"drawer {name}")
    clean, other = migration._clean_project, next(name for name in projects if name != bad)

    def fails(host, config, project, *more):
        if trouble == "fails at every look" and project == projects[bad]:
            raise OSError("no answer")
        return clean(host, config, project, *more)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert len(_owed(service)) == 2
        monkeypatch.setattr(migration, "_clean_project", fails)
        if trouble == "read only":
            (tmp_path / f"drawer {bad}/.claude").chmod(0o555)
        for name, project in projects.items():
            (tmp_path / f"drawer {name}").rename(project)
        await asyncio.sleep(1)
        assert service._absent_task.done() is (trouble == "read only")
        await service.stop()

    service.adapter.stop = AsyncMock()
    try:
        asyncio.run(scene())
    finally:
        files[bad].parent.chmod(0o755)
    assert files[bad].read_bytes() == before[bad] and b"fixture-" not in files[other].read_bytes()
    offered = [item["source_paths"] for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    if trouble == "read only":  # We cannot clean it, so he decides.
        assert _owed(service) == [] and offered == [[str(files[bad])]]
    else:
        assert _owed(service) == [[str(projects[bad])]] and offered == []


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="only a POSIX user is kept from writing by a mode")
def test_a_key_offered_again_in_one_project_is_still_owed_in_the_other(two_projects, monkeypatch, tmp_path):
    """The first one back can only be read, so he decides there. The second is cleaned as was promised."""
    from core.handlers.model_hub import service_usage_probe

    projects = two_projects[2:]
    files = [project / ".claude/settings.json" for project in projects]
    for file in files:
        file.write_text(_claude("fixture-one-key"))
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    drawers = [tmp_path / f"drawer {index}" for index in range(2)]
    for file, project, drawer in zip(files, projects, drawers):
        file.write_text(_claude("fixture-one-key"))
        project.rename(drawer)

    def offered():
        return [item["source_paths"] for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert _owed(service) == [sorted(map(str, projects))] and offered() == []
        (drawers[0] / ".claude").chmod(0o555)
        drawers[0].rename(projects[0])
        await asyncio.sleep(0.5)
        assert _owed(service) == [[str(projects[1])]] and offered() == [[str(files[0])]]
        drawers[1].rename(projects[1])
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    try:
        asyncio.run(scene())
    finally:
        (projects[0] / ".claude").chmod(0o755)
    assert _owed(service) == [] and b"fixture-" not in files[1].read_bytes() and offered() == [[str(files[0])]]


@pytest.mark.parametrize("clean", [False, True])
def test_what_is_owed_outlives_the_next_import(two_projects, monkeypatch, tmp_path, clean):
    """The same key stands in a project that is there, too, and he imports again while the other one is away."""
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    mine, drawer = gone / ".claude/settings.json", tmp_path / "in the drawer"
    mine.write_text(_claude("fixture-gone-key"))
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert _owed(service) == [[str(gone)]]
        (good / ".claude/settings.json").write_text(_claude("fixture-gone-key"))
        (good / ".claude/settings.local.json").write_text(_claude("fixture-third-key"))
        ids = [item["id"] for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
        await service.migration_apply(ids, clean_api_keys=clean)
        assert _owed(service) == [[str(gone)]]
        drawer.rename(gone)
        service._settle_absent_later()
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert b"fixture-" not in mine.read_bytes() and _owed(service) == []
    assert (b"fixture-" in (good / ".claude/settings.json").read_bytes()) is not clean


@pytest.mark.parametrize("same_key", [False, True])
def test_an_import_beside_a_debt_that_cannot_be_read_is_finished(two_projects, monkeypatch, tmp_path, same_key):
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    gone.rename(tmp_path / "in the drawer")

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        receipt = service.migration_journal.completed()
        [identity] = [name for name, copy in receipt["retained_native_ids"].items() if copy.get("clean_in")]
        del receipt["retained_native_ids"][identity]["backend"]
        store = migration_journal.NativeTakeoverJournal(service.migration_journal.path.with_name("last-completed.json"))
        store.save(receipt)
        record = {**receipt, "phase": "exposed", "updated": {"sources": []}, "source_ids": [], "retained_native_ids": {
            identity: {key: receipt["retained_native_ids"][identity][key] for key in ("source_id", "credential_ref", "key_fingerprint")},
        } if same_key else {}}
        service.migration_journal.complete(record)
        assert _owed(service) == [[str(gone)]]
        await service.stop()

    service.adapter.stop = AsyncMock()
    asyncio.run(scene())


@pytest.mark.parametrize("wrong", [{"backend": None}, {"key_fingerprint": None}, {"backend": "of a later Avibe"}])
def test_a_debt_that_cannot_be_read_does_not_hold_up_the_others(two_projects, monkeypatch, tmp_path, wrong):
    from core.handlers.model_hub import service_usage_probe

    projects = two_projects[2:]
    files = [project / ".claude/settings.json" for project in projects]
    before = [file.read_bytes() for file in files]
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    for index, project in enumerate(projects):
        files[index].write_bytes(before[index])
        project.rename(tmp_path / f"drawer {index}")

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        receipt = service.migration_journal.completed()
        [copy] = [copy for copy in receipt["retained_native_ids"].values() if copy.get("clean_in") == [str(projects[0])]]
        for name, value in wrong.items():
            copy.pop(name)
            if value is not None:
                copy[name] = value
        receipts = migration_journal.NativeTakeoverJournal(service.migration_journal.path.with_name("last-completed.json"))
        receipts.save(receipt)
        for index, project in enumerate(projects):
            (tmp_path / f"drawer {index}").rename(project)
        await asyncio.sleep(1)
        await service.stop()

    service.adapter.stop = AsyncMock()
    asyncio.run(scene())
    assert files[0].read_bytes() == before[0] and b"fixture-" not in files[1].read_bytes()
    assert _owed(service) == [[str(projects[0])]]


def test_a_source_he_deletes_and_imports_again_without_cleaning_ends_only_its_own_debt(two_projects, monkeypatch, tmp_path):
    """What stands in the absent project is his then. The other key that is owed there is still cleaned."""
    from core.handlers.model_hub import migration, service_usage_probe

    _, _, good, gone = two_projects
    files = [gone / ".claude/settings.json", gone / ".claude/settings.local.json"]
    _write(files[1], _claude("fixture-second-key"))
    before = [file.read_bytes() for file in files]
    service = _cut_off(two_projects, monkeypatch, "prepared")
    for file, text in zip(files, before):
        file.write_bytes(text)
    drawer = tmp_path / "in the drawer"
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()  # Its next look is a minute away.
        assert _owed(service) == [[str(gone)]] * 2
        key = f"keymat_{migration._stable_suffix('claude', 'fixture-gone-key')}"
        [copy] = [copy for copy in service.migration_journal.completed()["retained_native_ids"].values()
                  if copy.get("key_fingerprint") == key]
        await service.delete_source(copy["source_id"])
        (good / ".claude/settings.local.json").write_text(_claude("fixture-gone-key"))
        ids = [item["id"] for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
        await service.migration_apply(ids, clean_api_keys=False)
        assert _owed(service) == [[str(gone)]]
        monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
        drawer.rename(gone)
        service._settle_absent_later()
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert files[0].read_bytes() == before[0] and b"fixture-" not in files[1].read_bytes() and _owed(service) == []


def test_a_way_back_that_was_nearly_done_is_done_and_never_turned_round(two_projects, monkeypatch, tmp_path):
    """The files have their keys again and the Hub's copies are gone. Forward from here would delete the last ones."""
    from core.handlers.model_hub import migration

    service, adapter, good, gone = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    before = (good / ".claude/settings.json").read_bytes()
    with monkeypatch.context() as patch:
        apply = migration._apply_files

        def fails(record):
            apply(record)
            raise OSError("the import fails")

        def ends(*_args, **_kwargs):
            raise OSError("the process ends here")

        patch.setattr(migration, "_apply_files", fails)
        patch.setattr(service, "_reconcile_native_auth", ends)
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply(ids, clean_api_keys=True))
    assert service.migration_journal.load()["phase"] == "reverting" and len(adapter.revoked) == 2
    gone.rename(tmp_path / "in the drawer")

    async def scene():
        _new_process(service)
        with pytest.raises(migration.MigrationConflictError):  # Said once: it has been brought back.
            await service.recover_runtime_intent()

    asyncio.run(scene())
    assert (good / ".claude/settings.json").read_bytes() == before and not service.store.load().sources
    assert service.migration_journal.load() is None and not service.migration_blocked_backends


@pytest.mark.parametrize("files", [
    {".claude/settings.json": _claude("fixture-one"), ".claude/settings.local.json": _claude("fixture-two")},
    {"opencode.json": json.dumps({"provider": {
        "openai": {"options": {"apiKey": "fixture-one"}}, "anthropic": {"options": {"apiKey": "fixture-two"}},
    }})},
])
def test_all_keys_of_an_absent_project_are_cleaned_without_a_look_into_the_keychain(two_projects, monkeypatch, tmp_path, files):
    from core.handlers.model_hub import migration, service_usage_probe

    _, _, _, gone = two_projects
    (gone / ".claude/settings.json").unlink()
    for name, text in files.items():
        _write(gone / name, text)
    service = _cut_off(two_projects, monkeypatch, "prepared")
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    for name, text in files.items():
        (gone / name).write_text(text)
    drawer, read, secrets = tmp_path / "in the drawer", migration.read_native_oauth, []
    gone.rename(drawer)

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        assert _owed(service) == [[str(gone)]] * 2
        monkeypatch.setattr(migration, "read_native_oauth", lambda backend, **more: (
            secrets.append(more.get("allow_secret")), read(backend, **more),
        )[1])
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    assert not any(b"fixture-" in (gone / name).read_bytes() for name in files) and _owed(service) == []
    assert not any(secrets)


def test_a_variable_the_absent_project_may_name_stays_in_the_shell_start_file(two_projects, monkeypatch, tmp_path):
    """Its key is in the Hub and no longer offered, until the project is back."""
    from core.handlers.model_hub import service_usage_probe

    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)
    _, _, good, gone = two_projects
    shell = tmp_path / "native/.zshrc"
    line = 'export OPENAI_API_KEY="fixture-shell-key"\n'
    _write(shell, line)
    service = _cut_off(two_projects, monkeypatch, "prepared")
    assert "fixture-" not in shell.read_text()
    gone.rename(tmp_path / "in the drawer")

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        await service.stop()

    service.adapter.stop = AsyncMock()
    asyncio.run(scene())
    assert shell.read_text() == line and len(service.store.load().sources) == 3
    assert b"fixture-" not in (good / ".claude/settings.json").read_bytes()
    assert not [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    (tmp_path / "in the drawer").rename(gone)

    async def back():
        _new_process(service)
        service._settle_absent_later()
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(back())
    [found] = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    assert found["source_paths"] == [str(shell)] and _owed(service) == []


def test_a_line_waits_for_every_project_that_was_away_at_one_start_or_another(two_projects, monkeypatch, tmp_path):
    from core.handlers.model_hub import service_usage_probe

    _, _, good, gone = two_projects
    shell, drawer = tmp_path / "native/.zshrc", tmp_path / "in the drawer"
    _write(shell, 'export OPENAI_API_KEY="fixture-shell-key"\n')
    for project in (good, gone):
        _write(project / "opencode.json", json.dumps({"provider": {"openai": {"options": {"apiKey": "{env:OPENAI_API_KEY}"}}}}))
    service = _cut_off(two_projects, monkeypatch, "prepared")

    def waits():
        kept = (service.migration_journal.load() or service.migration_journal.completed())["retained_native_ids"].values()
        return [copy["listed_with"] for copy in kept if "listed_with" in copy]

    async def start():
        _new_process(service)
        await service.recover_runtime_intent()

    good.rename(drawer)
    with monkeypatch.context() as patch:
        patch.setattr(service, "_ensure_runtime_dependency", AsyncMock(side_effect=OSError("no engine")))
        with pytest.raises(ModelHubError):
            asyncio.run(start())
    assert waits() == [[str(good)]] * 2  # For Codex and for OpenCode.
    drawer.rename(good)
    gone.rename(drawer)
    monkeypatch.setattr(service_usage_probe, "_ABSENT_LOOK_S", 0.05)

    async def scene():
        await start()
        assert service.migration_journal.load() is None and len(waits()) == 2 and all(str(gone) in each for each in waits())
        drawer.rename(gone)
        await asyncio.wait_for(asyncio.shield(service._absent_task), 15)

    asyncio.run(scene())
    found = [item for item in service.migration_scan()["items"] if item["proposed_action"] == "import"]
    assert waits() == [] and str(shell) in {path for item in found for path in item["source_paths"]}


def test_a_project_that_is_there_is_cleaned_also_where_it_names_a_shell_variable(two_projects, monkeypatch, tmp_path):
    """Only the start file of the shell gets its line back, not every file that names the variable."""
    _, _, good, gone = two_projects
    shell, config = tmp_path / "native/.zshrc", good / "opencode.json"
    line = 'export OPENAI_API_KEY="fixture-shell-key"\n'
    _write(shell, line)
    _write(config, json.dumps({"provider": {
        "openai": {"options": {"apiKey": "{env:OPENAI_API_KEY}"}}, "anthropic": {"options": {"apiKey": "fixture-own-key"}},
    }}))
    service = _cut_off(two_projects, monkeypatch, "prepared")
    gone.rename(tmp_path / "in the drawer")

    async def scene():
        _new_process(service)
        await service.recover_runtime_intent()
        await service.stop()

    service.adapter.stop = AsyncMock()
    asyncio.run(scene())
    assert shell.read_text() == line and "fixture-" not in config.read_text() and "{env:" not in config.read_text()
    assert _owed(service) == [[str(gone)]]


@pytest.mark.asyncio
async def test_an_import_whose_project_falls_silent_behind_the_keys_is_finished(silent, two_projects, monkeypatch):
    from core.handlers.model_hub import migration

    service, _, good, gone = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    real = migration._apply_files

    def then_silent(record):
        real(record)
        silent.root = gone

    monkeypatch.setattr(migration, "_apply_files", then_silent)
    assert (await service.migration_apply(ids, clean_api_keys=True))["applied"] == 2
    assert not service.migration_blocked_backends and len(service.store.load().sources) == 2 and _owed(service) == []


@pytest.mark.asyncio
async def test_a_project_that_falls_silent_between_two_looks_is_left_out_by_the_next(silent, two_projects, monkeypatch):
    from core.handlers.model_hub import migration, service_usage_probe

    service, _, good, gone = two_projects
    ids = [item["id"] for item in service.migration_scan()["items"]]
    real, checks = migration._check_applied_files, []

    def silent_now(record):
        checks.append(1)
        silent.root = gone if len(checks) == 1 else silent.root
        real(record)

    monkeypatch.setattr(migration, "_check_applied_files", silent_now)
    monkeypatch.setattr(service_usage_probe, "_TAKEOVER_RETRY_S", 0.2)
    with pytest.raises(ModelHubError) as refused:
        await service.migration_apply(ids, clean_api_keys=True)
    assert (refused.value.code, refused.value.status) == ("migration_recovery_pending", 409)
    await asyncio.wait_for(asyncio.shield(service._takeover_task), 15)  # The project is silent all the while.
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
    service._takeover_stopped, service._absent_wake = asyncio.Event(), asyncio.Event()
    service._resume_runtime_later = lambda: None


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
