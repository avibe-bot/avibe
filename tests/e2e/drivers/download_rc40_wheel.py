"""Download a GitHub Actions workflow artifact by run id & name using GITHUB_TOKEN."""
from __future__ import annotations

import json
import os
import urllib.request
import zipfile
from pathlib import Path


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req.headers.pop("Authorization", None)
            new_req.unredirected_hdrs.pop("Authorization", None)
        return new_req


def main() -> int:
    run_id = os.environ["WHEEL_RUN_ID"].strip()
    art_name = os.environ["WHEEL_ARTIFACT"].strip()
    tok = os.environ["GH_TOKEN"].strip()
    out_dir = Path("/tmp/rc40-wheel")
    out_dir.mkdir(parents=True, exist_ok=True)
    hdrs = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "rc40-row7",
    }
    opener = urllib.request.build_opener(_StripAuthRedirectHandler)
    list_url = f"https://api.github.com/repos/avibe-bot/avibe/actions/runs/{run_id}/artifacts?per_page=100"
    with opener.open(urllib.request.Request(list_url, headers=hdrs), timeout=30) as resp:
        arts = json.loads(resp.read().decode("utf-8"))["artifacts"]
    match = [a for a in arts if a.get("name") == art_name and not a.get("expired")]
    if not match:
        raise RuntimeError(f"Artifact {art_name!r} not found in run {run_id}: {[a.get('name') for a in arts]}")
    dl_url = match[0]["archive_download_url"]
    zip_path = out_dir / "artifact.zip"
    with opener.open(urllib.request.Request(dl_url, headers=hdrs), timeout=120) as resp, zip_path.open("wb") as fh:
        while chunk := resp.read(1024 * 1024):
            fh.write(chunk)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(out_dir)
    print(f"Extracted {art_name} from run {run_id} into {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
