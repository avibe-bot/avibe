"""Lets tests/agent_core/tools/test_jobs_windows.py run inside a virtual environment: its "shell" is Python, and there ``python.exe`` is two
processes, where a PowerShell is one. An environment made inside of one sees nothing of its packages."""
from pathlib import Path

p = Path("tests/agent_core/tools/test_jobs_windows.py")
s = p.read_text(encoding="utf-8")


def rep(old, new, count):
    global s
    assert s.count(old) == count, (old, s.count(old))
    s = s.replace(old, new)


rep('f"    host = LocalJobHost(r\'{tmp_path / \'jobs\'}\', shell=Shell(sys.executable))\\n"', 'f"    host = LocalJobHost(r\'{tmp_path / \'jobs\'}\', shell=Shell({REAL!r}))\\n"', 2)
rep("Shell(sys.executable)", "Shell(REAL)", 2)
rep("import psutil\nimport pytest\n", "import psutil\nimport pytest\n\nfrom vibe.runtime import _windows_venv_base\n\nREAL = str(_windows_venv_base(Path(sys.executable)))\n", 1)
rep("cwd=REPO, capture_output=True, text=True, timeout=90,", "cwd=REPO, capture_output=True, text=True, timeout=90,\n        env={**os.environ, 'PYTHONPATH': os.pathsep.join(filter(None, sys.path))},", 1)
p.write_text(s, encoding="utf-8")
