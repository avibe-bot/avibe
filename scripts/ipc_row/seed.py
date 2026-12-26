"""Run with the isolated predecessor Python, before the first Desktop launch."""

from pathlib import Path
import sys

from config import paths
from config.v2_config import V2Config
from core.services.settings import default_config


def seed_workbench(port: int) -> None:
    # A partial config enters section recovery and correctly blocks Source writes.
    path = paths.get_config_path()
    if path.resolve() != Path.cwd().parent / ".avibe/config/config.json" or path.exists() or path.is_symlink():
        raise ValueError("expected_blank_home")
    config = default_config()
    config.setup_completed = True
    config.platforms.enabled = []
    config.platforms.primary = "avibe"
    config.ui.setup_host = "127.0.0.1"
    config.ui.setup_port = port
    config.save(path)
    stored = V2Config.load(path, recover=False)
    if not stored.model_hub.enabled or stored.model_hub.sources or stored.platforms.enabled:
        raise ValueError("unexpected_workbench_defaults")


if __name__ == "__main__":
    seed_workbench(int(sys.argv[1]))
