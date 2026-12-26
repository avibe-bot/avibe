"""Unit tests for vibe.project_agents_md — AGENTS.md read fallback + the
CLAUDE.md symlink reconciliation that backs the workbench editor."""

import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from vibe.project_agents_md import read_agents_md, save_agents_md


# --- read_agents_md -------------------------------------------------------


def test_read_empty_dir_returns_empty(tmp_path: Path):
    result = read_agents_md(tmp_path)
    assert result == {
        "content": "",
        "source": "none",
        "symlinked": False,
        "claude_is_regular_file": False,
    }


def test_read_falls_back_to_claude(tmp_path: Path):
    (tmp_path / "CLAUDE.md").write_text("from claude", encoding="utf-8")
    result = read_agents_md(tmp_path)
    assert result["content"] == "from claude"
    assert result["source"] == "claude"
    assert result["claude_is_regular_file"] is True
    assert result["symlinked"] is False


def test_read_prefers_agents_over_claude(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("from agents", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("from claude", encoding="utf-8")
    result = read_agents_md(tmp_path)
    assert result["content"] == "from agents"
    assert result["source"] == "agents"


# --- save_agents_md: symlink ON ------------------------------------------


@pytest.mark.skipif(os.name == 'nt', reason='existing Windows files are deliberately rewritten in place')
@pytest.mark.parametrize('stop', ['opened', 'first_chunk', 'flushed', 'synced', 'mode', 'closed', 'before_swap', 'after_swap'])
def test_exit_during_save_leaves_whole_linked_instructions(tmp_path, stop):
    """Exit without Python cleanup, including after opening the old truncating writer."""
    target = tmp_path / 'shared' / 'rules'
    target.parent.mkdir()
    target.write_bytes(b'old rules')
    target.chmod(0o640)
    link = tmp_path / 'AGENTS.md'
    link.symlink_to('shared/rules')
    claude = tmp_path / 'CLAUDE.md'
    claude.write_bytes(b'legacy')
    result = subprocess.run([sys.executable, '-c', r'''
import os, sys
from contextlib import contextmanager
from pathlib import Path
from vibe.project_agents_md import save_agents_md

folder, stop = Path(sys.argv[1]), sys.argv[2]
def cut(point):
    if point == stop:
        os._exit(71)

path_open, fdopen = Path.open, os.fdopen
sync, chmod, replace = os.fsync, os.fchmod, os.replace

def open_path(path, mode='r', *args, **kwargs):
    handle = path_open(path, mode, *args, **kwargs)
    if 'w' in mode:
        cut('opened')
    return handle

@contextmanager
def staged(fd, mode):
    with fdopen(fd, mode) as handle:
        cut('opened')
        class Writer:
            def write(self, data):
                written = handle.write(data)
                cut('first_chunk')
                return written
            def flush(self):
                handle.flush()
                cut('flushed')
            fileno = handle.fileno
        yield Writer()
    cut('closed')

def swap(source, destination):
    cut('before_swap')
    replace(source, destination)
    cut('after_swap')

Path.open, os.fdopen, os.replace = open_path, staged, swap
os.fsync = lambda fd: (sync(fd), cut('synced'))[0]
os.fchmod = lambda fd, mode: (chmod(fd, mode), cut('mode'))[0]
save_agents_md(folder, 'a' * (1024 * 1024) + 'tail', True)
''', str(tmp_path), stop], capture_output=True, timeout=30)
    assert result.returncode == 71, result.stderr
    assert link.is_symlink() and os.readlink(link) == 'shared/rules'
    expected = b'a' * (1024 * 1024) + b'tail' if stop == 'after_swap' else b'old rules'
    assert target.read_bytes() == expected
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert claude.read_bytes() == b'legacy' and not claude.is_symlink()
    save_agents_md(tmp_path, 'next', True)
    assert target.read_bytes() == b'next' and link.is_symlink()
    assert claude.is_symlink() and claude.read_bytes() == b'next'


@pytest.mark.skipif(os.name == 'nt', reason='creating a link may need elevation')
def test_read_reverse_link_has_one_text_and_no_separate_claude(tmp_path):
    (tmp_path / 'CLAUDE.md').write_text('shared')
    (tmp_path / 'AGENTS.md').symlink_to('CLAUDE.md')
    assert read_agents_md(tmp_path) == {
        'source': 'agents', 'content': 'shared', 'symlinked': True, 'claude_is_regular_file': False,
    }


@pytest.mark.skipif(os.name == 'nt', reason='creating a link may need elevation')
@pytest.mark.parametrize('toggle', [True, False])
@pytest.mark.parametrize('kind', ['relative', 'absolute', 'chain', 'loop', 'chain-loop', 'through-link'])
def test_save_preserves_reverse_links_and_repairs_the_old_loop(tmp_path, toggle, kind):
    agents, claude = tmp_path / 'AGENTS.md', tmp_path / 'CLAUDE.md'
    if kind.startswith('chain'):
        (tmp_path / 'via').symlink_to('CLAUDE.md')
        agents.symlink_to('via')
    else:
        agents.symlink_to(claude if kind == 'absolute' else 'CLAUDE.md')
    original = os.readlink(agents)
    if kind.endswith('loop'):
        claude.symlink_to('AGENTS.md')
        assert read_agents_md(tmp_path)['content'] == ''
    else:
        if kind == 'through-link':
            claude.symlink_to('shared')
        claude.write_text('old')
    result = save_agents_md(tmp_path, 'saved', toggle)
    assert agents.read_text() == claude.read_text() == 'saved'
    assert not result['migrated']
    for answer in (result, read_agents_md(tmp_path)):
        assert answer['symlinked'] and not answer['claude_is_regular_file']
    if kind.endswith('loop'):
        assert not agents.is_symlink() and os.readlink(claude) == 'AGENTS.md'
    else:
        assert os.readlink(agents) == original
        assert claude.is_symlink() == (kind == 'through-link')


@pytest.mark.skipif(os.name == 'nt', reason='creating a link may need elevation')
@pytest.mark.parametrize('change', ['different-bytes', 'same-bytes-through-claude'])
def test_migration_rechecks_the_independent_copy_at_publication(tmp_path, monkeypatch, change):
    from core.agent_core.tools.write import FileChanged

    agents, claude = tmp_path / 'AGENTS.md', tmp_path / 'CLAUDE.md'
    claude.write_text('saved')
    link = os.symlink

    def retarget(*args, **kwargs):
        link(*args, **kwargs)
        if change == 'different-bytes':
            agents.write_text('other')
        else:
            agents.unlink()
            link('CLAUDE.md', agents)

    monkeypatch.setattr(os, 'symlink', retarget)
    with pytest.raises(FileChanged):
        save_agents_md(tmp_path, 'saved', True)
    assert not claude.is_symlink() and claude.read_text() == 'saved'
    assert agents.read_text() == ('other' if change == 'different-bytes' else 'saved')
    assert not list(tmp_path.glob('.*.tmp'))


def test_save_creates_symlink_on_empty_dir(tmp_path: Path):
    result = save_agents_md(tmp_path, "hello", symlink=True)
    agents = tmp_path / "AGENTS.md"
    claude = tmp_path / "CLAUDE.md"
    assert agents.read_text(encoding="utf-8") == "hello"
    assert claude.is_symlink()
    assert os.readlink(claude) == "AGENTS.md"  # relative, sibling target
    assert claude.read_text(encoding="utf-8") == "hello"  # resolves to AGENTS.md
    assert result["symlinked"] is True
    assert result["migrated"] is False
    assert result["symlink_error"] is None


def test_save_migrates_real_claude_file(tmp_path: Path):
    # A pre-existing real CLAUDE.md: its content was read into the editor, so
    # saving with symlink on replaces it with a link and reports migrated.
    (tmp_path / "CLAUDE.md").write_text("legacy claude", encoding="utf-8")
    result = save_agents_md(tmp_path, "unified", symlink=True)
    claude = tmp_path / "CLAUDE.md"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "unified"
    assert claude.is_symlink()
    assert claude.read_text(encoding="utf-8") == "unified"
    assert result["migrated"] is True
    assert result["claude_is_regular_file"] is False


def test_save_symlink_is_idempotent(tmp_path: Path):
    save_agents_md(tmp_path, "v1", symlink=True)
    result = save_agents_md(tmp_path, "v2", symlink=True)
    claude = tmp_path / "CLAUDE.md"
    assert claude.is_symlink()
    assert claude.read_text(encoding="utf-8") == "v2"
    assert result["symlinked"] is True
    assert result["migrated"] is False  # already linked, not a fresh migration


def test_save_repoints_foreign_symlink(tmp_path: Path):
    # CLAUDE.md symlinked to something else gets re-pointed at AGENTS.md.
    (tmp_path / "other.md").write_text("other", encoding="utf-8")
    os.symlink("other.md", tmp_path / "CLAUDE.md")
    result = save_agents_md(tmp_path, "content", symlink=True)
    claude = tmp_path / "CLAUDE.md"
    assert os.readlink(claude) == "AGENTS.md"
    assert result["symlinked"] is True
    assert result["migrated"] is False  # it was a symlink, not a real file


# --- save_agents_md: symlink OFF -----------------------------------------


def test_save_off_removes_managed_symlink(tmp_path: Path):
    save_agents_md(tmp_path, "x", symlink=True)
    assert (tmp_path / "CLAUDE.md").is_symlink()
    result = save_agents_md(tmp_path, "x", symlink=False)
    assert not (tmp_path / "CLAUDE.md").exists()
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "x"
    assert result["symlinked"] is False


def test_save_off_never_deletes_real_claude(tmp_path: Path):
    (tmp_path / "CLAUDE.md").write_text("keep me", encoding="utf-8")
    result = save_agents_md(tmp_path, "agents body", symlink=False)
    claude = tmp_path / "CLAUDE.md"
    assert claude.is_file() and not claude.is_symlink()
    assert claude.read_text(encoding="utf-8") == "keep me"  # untouched
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "agents body"
    assert result["claude_is_regular_file"] is True
    assert result["symlinked"] is False


def test_save_off_keeps_foreign_symlink(tmp_path: Path):
    # Toggling off must not delete a CLAUDE.md symlink pointing somewhere else —
    # only the CLAUDE.md -> AGENTS.md link this feature manages.
    (tmp_path / "other.md").write_text("shared instructions", encoding="utf-8")
    os.symlink("other.md", tmp_path / "CLAUDE.md")
    result = save_agents_md(tmp_path, "agents body", symlink=False)
    claude = tmp_path / "CLAUDE.md"
    assert claude.is_symlink()
    assert os.readlink(claude) == "other.md"  # foreign link untouched
    assert result["symlinked"] is False


def test_save_preserves_claude_when_symlink_fails(tmp_path: Path, monkeypatch):
    # If os.symlink fails (e.g. unprivileged Windows), the original CLAUDE.md
    # must survive and no temp artifact should be left behind.
    (tmp_path / "CLAUDE.md").write_text("keep me on failure", encoding="utf-8")

    def _boom(*_args, **_kwargs):
        raise OSError("operation not permitted")

    monkeypatch.setattr(os, "symlink", _boom)
    result = save_agents_md(tmp_path, "new agents body", symlink=True)
    claude = tmp_path / "CLAUDE.md"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "new agents body"
    assert claude.is_file() and not claude.is_symlink()  # original preserved
    assert claude.read_text(encoding="utf-8") == "keep me on failure"
    assert result["symlink_error"] is not None
    assert result["symlinked"] is False
    assert result["migrated"] is False
    assert not (tmp_path / "CLAUDE.md.vrtmp").exists()  # temp cleaned up
