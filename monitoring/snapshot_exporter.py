"""Offline textfile projection; no listener, no runtime calls, no credentials."""
import collections
import json
import time
from agent_platform_dashboard.production_contract import decode, project, PROFILES

def label(value):
    return json.dumps(str(value), ensure_ascii=False)

def render(raw, profiles, now):
    snapshot = decode(raw)
    age = now - snapshot['generated_at']
    if not 0 <= age <= 90:
        raise ValueError('snapshot stale or future')
    data = project(snapshot, tuple(profiles), now)
    lines = ['# TYPE herdr_snapshot_age_seconds gauge', f'herdr_snapshot_age_seconds {age}', '# TYPE herdr_source_available gauge']
    tasks = []
    for s in data['sources']:
        tags = f'project={label(s["profile"])},source={label(s["kind"])}'
        lines.append(f'herdr_source_available{{{tags}}} {int(s["status"] == "available")}')
        if s['kind'] == 'queue' and s['status'] == 'available':
            counts = collections.Counter(r['status'] for r in s['rows'])
            for status, count in sorted(counts.items()):
                tasks.append(f'herdr_snapshot_queue_records{{project={label(s["profile"])},status={label(status)}}} {count}')
    return '\n'.join(lines + ['# TYPE herdr_snapshot_queue_records gauge'] + tasks) + '\n'
