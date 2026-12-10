"""Cross-language contract for the server's retired-origin cleanup responses."""

import json
from pathlib import Path
import re

from vibe import instance_address_responses


def test_e3_cleanup_names_the_web_databases_even_when_listing_is_unavailable():
    root = Path(__file__).resolve().parents[1]
    src = root / "ui" / "src"
    public = root / "ui" / "public"
    sources = (*src.rglob("*.ts"), *src.rglob("*.tsx"), *public.rglob("*.js"))
    # The stores pass their file-local DB_NAME to open(); include direct literal
    # opens too. The UI sources, not the fallback being tested, supply the names.
    names = re.compile(r'''(?:\bconst\s+DB_NAME\s*=\s*|\bindexedDB\.open\(\s*)['"]([^'"]+)['"]''')
    databases = {
        name for source in sources if ".test." not in source.name
        for name in names.findall(source.read_text(encoding="utf-8"))
    }
    assert databases >= {"avibe-local-store", "avibe-local-snapshots", "avibe-voice-takes"}
    for script in (instance_address_responses.CLEANING_SCRIPT, instance_address_responses.REPLACEMENT_WORKER):
        assert all(json.dumps(name) in script for name in databases)
