"""Retire only stale generations of each master desktop debug dependency cache."""
import json
import os
import re
import subprocess
from collections import Counter
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

MASTER = 'refs/heads/master'
HOSTS = ('macOS-ARM64', 'Windows-X64')


def candidates(rows, host, now):
    if host not in HOSTS or len({r['id'] for r in rows}) != len(rows):
        raise ValueError('Invalid host or ambiguous cache inventory')
    pattern = rf'desktop-pr-debug-v1-{host}-[0-9a-f]{{64}}-[0-9]+-[0-9]+'
    own = [r for r in rows if r['ref'] == MASTER and re.fullmatch(pattern, r['key'])]
    if not own:
        return {}
    reads = {r['id']: datetime.fromisoformat(r['last_accessed_at'].replace('Z', '+00:00')) for r in own}
    counts = Counter(reads.values())
    latest = max(reads.values())
    keepers = {i for i, t in reads.items() if t == latest}
    return {r['id']: (r, keepers) for r in own if type(r['id']) is int and r['id'] > 0 and r['version']
            and reads[r['id']] < min(latest, now - timedelta(days=1)) and counts[reads[r['id']]] == 1}


def retire(host, snapshot, still_master, remove):
    def current():
        now, rows = snapshot(host)
        return candidates(rows, host, now)

    for i, expected in current().items():
        # Recheck master and the ID, ref, key, version, access time and keeper
        # immediately before each deletion. GitHub has no conditional DELETE.
        if current().get(i) == expected:
            if not still_master():
                raise ValueError('Master advanced; leave cache cold')
            remove(i)


def main():
    if os.environ['GITHUB_EVENT_NAME'] != 'push' or os.environ['GITHUB_REF'] != MASTER:
        raise SystemExit('Not a master push')
    repo = 'repos/' + os.environ['GITHUB_REPOSITORY']
    endpoint = repo + '/actions/caches'

    def snapshot(host):
        rows = []
        page = 1
        while True:
            query = urlencode({'ref': MASTER, 'key': f'desktop-pr-debug-v1-{host}-',
                               'per_page': 100, 'page': page, 'sort': 'created_at', 'direction': 'asc'})
            response = subprocess.check_output(['gh', 'api', '--include', '-H', 'Cache-Control: no-cache',
                                                endpoint + '?' + query], text=True)
            headers, body = response.split('\n\n', 1)
            date = next(line.split(':', 1)[1].strip() for line in headers.splitlines() if line.lower().startswith('date:'))
            data = json.loads(body)
            if page == 1:
                now = parsedate_to_datetime(date)
                count = data['total_count']
            if count != data['total_count']:
                raise ValueError('Cache inventory changed during pagination')
            rows.extend(data['actions_caches'])
            if len(rows) == count:
                return now, rows
            if len(rows) > count or not data['actions_caches']:
                raise ValueError('Incomplete cache inventory')
            page += 1

    def still_master():
        tip = subprocess.check_output(['gh', 'api', repo + '/git/ref/heads/master', '--jq', '.object.sha'], text=True)
        return tip.strip() == os.environ['GITHUB_SHA']

    def remove(i):
        subprocess.run(['gh', 'api', '--method', 'DELETE', f'{endpoint}/{i}'], check=True)
        print(f'Retired stale desktop debug cache {i}.')

    if not still_master():
        raise SystemExit('Not the current master tip')
    for host in HOSTS:
        retire(host, snapshot, still_master, remove)


if __name__ == '__main__':
    main()
