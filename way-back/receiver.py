"""Goes into the installed copy as ``sitecustomize.py``: every notification is written down instead of sent. Nothing leaves the machine."""
import json
import os
import time

if os.environ.get("AVIBE_HOME"):
    try:
        import httpx
        import pywebpush
    except ImportError:
        pass
    else:
        _post = httpx.Client.post

        def _write(record):
            with open(os.path.join(os.environ["AVIBE_HOME"], "..", "pushes.jsonl"), "a", encoding="utf-8") as out:
                out.write(json.dumps({"at": time.time(), **record}) + "\n")

        def webpush(subscription_info, data=None, ttl=0, headers=None, **_):
            _write({"to": subscription_info["endpoint"], "data": json.loads(data), "ttl": ttl, "headers": dict(headers or {})})

        def post(self, url, **more):
            if str(url).startswith("https://avibe.bot/api/push/"):
                _write({"badge": str(url)})
                return httpx.Response(201, json={}, request=httpx.Request("POST", url))
            return _post(self, url, **more)

        pywebpush.webpush, httpx.Client.post = webpush, post
