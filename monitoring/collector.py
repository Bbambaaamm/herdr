"""One-shot quota collection; explicit invocation only, no inference."""
import json
import math
import subprocess
import selectors
import os
import signal
from pathlib import PurePosixPath
import time
from monitoring.quota import render_quota
from agent_platform_dashboard.production_io import publication, publish, read


def bounded_usage(executable):
    with subprocess.Popen([executable, 'usage', '--json'], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        deadline = time.monotonic() + 20
        data = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise ValueError('quota timeout')
                    chunk = os.read(proc.stdout.fileno(), min(8192, 65537-len(data)))
                    if not chunk: break
                    data.extend(chunk)
                    if len(data)>65536: raise ValueError('quota output limit')
            if proc.wait(timeout=max(0,deadline-time.monotonic())) != 0:
                raise ValueError('quota command failed')
            return bytes(data)
        finally:
            if proc.poll() is None:
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                proc.wait()


def collect(executable, destination, *, now=time.time, runner=bounded_usage):
    if any('..' in PurePosixPath(x).parts or str(PurePosixPath(x)) != x for x in (executable,destination)): raise ValueError('noncanonical path')
    if not executable.startswith('/') or not destination.startswith('/') or not destination.endswith('/snapshot.json'):
        raise ValueError('explicit absolute paths required')
    metrics = render_quota(runner(executable))
    data = json.dumps({'observed_at': int(now()), 'metrics': metrics}).encode()
    with publication(destination) as target:
        publish(target, data)


def cached_metrics(path, now):
    data = json.loads(read(path, 16384))
    if type(data) is not dict or set(data) != {'observed_at', 'metrics'} or type(data['metrics']) is not str or type(data['observed_at']) is not int or not 0 <= now-data['observed_at'] <= 90:
        raise ValueError('quota unavailable')
    # Revalidate cached projection against exact allowed series and numeric grammar.
    import re
    lines = data['metrics'].splitlines()
    pattern = r'herdr_antigravity_quota_(remaining_ratio|reset_timestamp_seconds)\{group="(gemini|claude_gpt_shared)",window="(weekly|5h)"\} ([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)'
    seen=set(); ratios=set(); headers=set()
    for line in lines:
        if line in ('# TYPE herdr_antigravity_quota_remaining_ratio gauge','# TYPE herdr_antigravity_quota_reset_timestamp_seconds gauge'):
            if line in headers: raise ValueError('duplicate type header')
            headers.add(line)
            continue
        m=re.fullmatch(pattern,line)
        if not m or m.groups()[:3] in seen: raise ValueError('invalid cached metrics')
        kind,group,window,value=m.groups(); seen.add((kind,group,window))
        if f'# TYPE herdr_antigravity_quota_{kind} gauge' not in headers: raise ValueError('missing type header')
        if not math.isfinite(float(value)): raise ValueError('invalid numeric value')
        if kind=='remaining_ratio':
            if not 0<=float(value)<=1: raise ValueError('invalid ratio')
            ratios.add((group,window))
    if len(ratios)!=4: raise ValueError('incomplete quota')
    return '\n'.join(lines)+'\n'
