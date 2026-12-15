"""Offline textfile projection; no listener, no runtime calls, no credentials."""
import collections
import math
from agent_platform_dashboard.production_contract import decode, project

def label(value):
    return '"' + str(value).replace(chr(92), chr(92)*2).replace(chr(10), chr(92)+'n').replace('"', chr(92)+'"') + '"'

def render(raw, profiles, now):
    snapshot = decode(raw)
    age = now - snapshot['generated_at']
    if not 0 <= age <= 90:
        raise ValueError('snapshot stale or future')
    data = project(snapshot, tuple(profiles), now)
    lines = ['# TYPE herdr_snapshot_age_seconds gauge', f'herdr_snapshot_age_seconds {age}', '# TYPE herdr_source_available gauge']
    tasks = []
    metrics = collections.defaultdict(list)
    for s in data['sources']:
        tags = f'project={label(s["profile"])},source={label(s["kind"])}'
        lines.append(f'herdr_source_available{{{tags}}} {int(s["status"] == "available")}')
        if s['status'] != 'available':
            continue
        if s['kind'] == 'herdr':
            for r in s['rows']:
                metrics['herdr_agent_observed_state'].append((f'project={label(s["profile"])},agent={label(r["agent"])},state={label(r["status"])}', 1))
        if s['kind'] == 'codex':
            for r in s['rows']:
                if r['used_percent'] is not None and r['window_minutes'] is not None:
                    metrics['herdr_provider_quota_remaining_ratio'].append((f'project={label(s["profile"])},provider="codex",window_minutes={label(r["window_minutes"])}', 1-r['used_percent']/100))
        if s['kind'] == 'router':
            groups = collections.defaultdict(list)
            for r in s['rows']:
                groups[r['provider']].append(r)
            for provider, rows in sorted(groups.items()):
                tags = f'project={label(s["profile"])},provider={label(provider)}'
                for field, name, scale in [('input_tokens','herdr_snapshot_input_tokens',1),('output_tokens','herdr_snapshot_output_tokens',1),('cost_microusd','herdr_snapshot_cost_usd',1000000),('requests','herdr_snapshot_requests',1)]:
                    if all(r[field] is not None for r in rows):
                        metrics[name].append((tags, sum(r[field] for r in rows)/scale))
        if s['kind'] == 'queue'  and s['status'] == 'available':
            counts = collections.Counter(r['status'] for r in s['rows'])
            for status in ('blocked', 'done', 'failed', 'pending', 'running'):
                count = counts[status]
                tasks.append(f'herdr_snapshot_queue_records{{project={label(s["profile"])},status={label(status)}}} {count}')
    for name, samples in sorted(metrics.items()):
        lines.append(f'# TYPE {name} gauge')
        unique = {}
        for tags, value in samples:
            if not math.isfinite(value) or tags in unique and unique[tags] != value: raise ValueError('invalid duplicate series')
            unique[tags] = value
        lines.extend(f'{name}{{{tags}}} {value}' for tags, value in unique.items())
    return '\n'.join(lines + ['# TYPE herdr_snapshot_queue_records gauge'] + tasks) + '\n'
