"""Parse iOS workflow steps with Bash without running the workflows."""

from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("ios-*.yml"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_ios_workflow_bash_syntax(path: Path) -> None:
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    workflow_shell = workflow.get("defaults", {}).get("run", {}).get("shell", "bash")
    checked = 0
    failures = []
    for job_name, job in workflow["jobs"].items():
        job_shell = job.get("defaults", {}).get("run", {}).get("shell", workflow_shell)
        for number, step in enumerate(job.get("steps", []), start=1):
            shell = step.get("shell", job_shell).split()[0]
            if "run" not in step or shell != "bash":
                continue
            name = step.get("name", step.get("id", f"step {number}"))
            # -p ignores BASH_ENV; -n parses without executing. Actions expressions stay literal.
            result = subprocess.run(["bash", "-p", "-n"], input=step["run"], text=True, capture_output=True)
            checked += 1
            # Bash can report an unterminated here-document as a warning with exit status 0.
            if result.returncode or result.stderr:
                error = result.stderr.splitlines() or [f"Bash exited {result.returncode}"]
                failures.append(f"{path.relative_to(ROOT)} / {job_name} / {name}: {error[0]}")
    print(f"{path.relative_to(ROOT)}: {checked} Bash run blocks, {len(failures)} failures")
    assert not failures, "\n".join(failures)
