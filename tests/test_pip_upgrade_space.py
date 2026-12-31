"""Exercise pip's own option precedence and site selection without installing a package."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from vibe import upgrade


@pytest.fixture
def pip_machine(tmp_path):
    # Make pip available even in uv test environments without it. No download,
    # chmod or writes to the host interpreter; only the machine facts are faked.
    import ensurepip
    wheels = list((Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"))
    if not wheels:
        pytest.importorskip("pip")
    user, system = tmp_path / "user", tmp_path / "system"
    user.mkdir()
    system.mkdir()
    (tmp_path / "sitecustomize.py").write_text('''
import os, site
from types import SimpleNamespace
from pip._internal import locations
from pip._internal.commands import install
site.ENABLE_USER_SITE = True
install.virtualenv_no_global = lambda: False
install.site_packages_writable = lambda **kwargs: os.environ["WRITABLE"] == "yes"
def scheme(dist, user, **kwargs):
    path = os.path.join(os.environ["HOME"], "user" if user else "system")
    return SimpleNamespace(purelib=path, platlib=path)
locations.get_scheme = scheme
''', encoding="utf-8")
    env = {"HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(map(str, [tmp_path, *wheels])),
           "PIP_CONFIG_FILE": os.devnull, "WRITABLE": "yes"}
    return env, user, system


@pytest.mark.skipif(os.name != "posix", reason="POSIX pip destination admission")
@pytest.mark.parametrize("args,settings,expected", [
    ([], {}, "system"), (["--user"], {}, "user"), ([], {"WRITABLE": "no"}, "user"),
    ([], {"PIP_USER": "1"}, "user"), ([], {"PIP_TARGET": "other"}, None),
])
def test_installer_selects_destination(pip_machine, tmp_path, args, settings, expected, monkeypatch):
    env, _, _ = pip_machine
    plan = upgrade.UpgradePlan([sys.executable, "-m", "pip", "install", *args, "avibe-os"], env | settings, "pip")
    # Importing pip from ensurepip's compressed wheel can take longer than the
    # live probe's budget. Test pip's selection, not the speed of the runner.
    run = subprocess.run
    replies = []

    def run_probe(command, *, timeout, **kwargs):
        result = run(command, timeout=30, **kwargs)
        replies.append(result.stdout)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", run_probe)
        destination = upgrade._pip_destination(plan, str(tmp_path))

    # A failed probe must not pass the custom-target (None) case.
    assert len(replies) == 1
    if expected is None:
        assert json.loads(replies[0]) is None
    assert destination == (tmp_path / expected if expected else None)


@pytest.mark.parametrize("destination_short", [False, True])
def test_user_install_budgets_actual_volume_not_prefix(monkeypatch, tmp_path, destination_short):
    user, prefix, scratch = (tmp_path / name for name in ("user", "prefix", "scratch"))
    for path in (user, prefix, scratch):
        path.mkdir()
    monkeypatch.setattr(upgrade.sys, "prefix", str(prefix))
    monkeypatch.setattr(upgrade.tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(upgrade, "_pip_destination", lambda *_: user)
    original = Path.stat

    def model_stat(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path in (user, prefix, scratch):
            fields = list(result)
            fields[stat.ST_DEV] = (user, prefix, scratch).index(path) + 10
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", model_stat)
    checked = []

    def space(path):
        checked.append(path)
        return SimpleNamespace(free=1 if path == (user if destination_short else prefix) else 8 * 1024**3)

    monkeypatch.setattr(upgrade, "disk_usage", space)
    plan = upgrade.UpgradePlan([sys.executable, "-m", "pip", "install"], {}, "pip")
    if destination_short:
        with pytest.raises(upgrade.UpgradeSpaceError) as exc:
            upgrade._check_package_space(plan, None)
        assert exc.value.path == str(user) and not exc.value.cache_hint_eligible
    else:
        upgrade._check_package_space(plan, None)
    assert checked == [user]


def test_unknown_destination_admits_and_reports_until_next_attempt(monkeypatch, tmp_path, capsys):
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(upgrade, "disk_usage", lambda *_: pytest.fail("unknown destination must not refuse"))
    plan = upgrade.UpgradePlan([str(tmp_path / "unavailable-python"), "-m", "pip", "install"], {}, "pip")
    with upgrade.atomic_upgrade_lock():
        probed = upgrade.record_install_locked("2.0", plan, str(tmp_path))
        assert probed.pip_destination_probed and probed.pip_destination is None
        assert upgrade.execute_upgrade_plan(probed, run=lambda cmd, **_: subprocess.CompletedProcess(cmd, 0)).returncode == 0
    monkeypatch.setattr(cli, "_render_status", lambda: "{}")
    assert cli.cmd_status() == 0
    assert json.loads(capsys.readouterr().out)["space_check"] == "skipped_unknown_pip_destination"
    with upgrade.atomic_upgrade_lock():
        upgrade.record_install_locked("2.1", upgrade.UpgradePlan(["uv"], {}, "uv"), str(tmp_path))
    assert not upgrade.last_package_space_check()
