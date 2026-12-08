"""One-shot quota collection; explicit invocation only, no inference."""
import json
import math
import subprocess
import time
from monitoring.quota import render_quota
from agent_platform_dashboard.production_io import publication, publish, read


def collect(executable, destination, *, now=time.time, runner=subprocess.run):
    if not executable.startswith('/') or not destination.endswith('/snapshot.json'):
        raise ValueError('explicit absolute paths required')
    result = runner([executable, 'usage', '--json'], stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, check=True)
    raw = result.stdout
    render_quota(raw)
    # Persist only the validated metric projection, not account metadata.
    data = json.dumps({'observed_at': int(now()), 'metrics': render_quota(raw)}).encode()
    with publication(destination) as target:
        publish(target, data)


def cached_metrics(path, now):
    data = json.loads(read(path, 16384))
    if set(data) != {'observed_at', 'metrics'} or type(data['observed_at']) is not int or not 0 <= now-data['observed_at'] <= 90:
        raise ValueError('quota unavailable')
    # Revalidate cached projection against exact allowed series and numeric grammar.
    import re
    lines = data['metrics'].splitlines()
    pattern = r'herdr_antigravity_quota_(remaining_ratio|reset_timestamp_seconds)\{group="(gemini|claude_gpt_shared)",window="(weekly|5h)"\} ([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)'
    seen=set(); ratios=set()
    for line in lines:
        if line in ('# TYPE herdr_antigravity_quota_remaining_ratio gauge','# TYPE herdr_antigravity_quota_reset_timestamp_seconds gauge'):
            continue
        m=re.fullmatch(pattern,line)
        if not m or m.groups()[:3] in seen: raise ValueError('invalid cached metrics')
        kind,group,window,value=m.groups(); seen.add((kind,group,window))
        if not math.isfinite(float(value)): raise ValueError('invalid numeric value')
        if kind=='remaining_ratio':
            if not 0<=float(value)<=1: raise ValueError('invalid ratio')
            ratios.add((group,window))
    if len(ratios)!=4: raise ValueError('incomplete quota')
    return '\n'.join(lines)+'\n'
