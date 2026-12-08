"""Bounded projection of an explicitly collected agy usage --json response."""
import json
import math
from datetime import datetime

BUCKETS={'gemini-weekly':('gemini','weekly'),'gemini-5h':('gemini','5h'),'3p-weekly':('claude_gpt_shared','weekly'),'3p-5h':('claude_gpt_shared','5h')}

def render_quota(raw):
    if len(raw)>65536: raise ValueError('quota size')
    d=json.loads(raw)
    if d['status']!='SUCCESS' or d['command']['name']!='usage': raise ValueError('quota unavailable')
    seen=set(); lines=['# TYPE herdr_antigravity_quota_remaining_ratio gauge']; resets=[]
    for group in d['command']['data']['groups']:
        for b in group['buckets']:
            key=b['id']; provider,window=BUCKETS[key]; v=b['remaining_fraction']
            if key in seen or b['window']!=window or type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=1: raise ValueError('invalid bucket')
            seen.add(key); tags=f'group="{provider}",window="{window}"'; lines.append(f'herdr_antigravity_quota_remaining_ratio{{{tags}}} {v}')
            dt=datetime.fromisoformat(b['reset_time'])
            if dt.tzinfo is None: raise ValueError('timezone required')
            stamp=dt.timestamp()
            if stamp>0: resets.append(f'herdr_antigravity_quota_reset_timestamp_seconds{{{tags}}} {stamp}')
    if seen!=set(BUCKETS): raise ValueError('incomplete quota')
    return '\n'.join(lines+['# TYPE herdr_antigravity_quota_reset_timestamp_seconds gauge']+resets)+'\n'
