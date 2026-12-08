"""Offline-testable metrics WSGI endpoint; no server or collection at import."""
import time
from agent_platform_dashboard.production_io import read
from agent_platform_dashboard.production_contract import MAX_BYTES
from monitoring.snapshot_exporter import render
from monitoring.quota import render_quota

def application(snapshot_path, profiles, quota_reader=None, now=time.time, quota_cache=None):
    def app(env,start):
        status='200 OK'; body=b''
        if env.get('REQUEST_METHOD')!='GET' or env.get('PATH_INFO')!='/metrics' or env.get('QUERY_STRING'):
            status='404 Not Found'
        else:
            try:
                current=int(now()); body=render(read(snapshot_path,MAX_BYTES),profiles,current).encode()
                if quota_reader is not None or quota_cache is not None:
                    try:
                        if quota_cache is not None:
                            from monitoring.collector import cached_metrics
                            quota = cached_metrics(quota_cache, current)
                        else:
                            raw, observed=quota_reader()
                            if not 0<=current-observed<=90: raise ValueError('stale quota')
                            quota = render_quota(raw)
                        body+=quota.encode()+b'herdr_antigravity_quota_available 1\n'
                    except (ValueError,KeyError,TypeError,OSError,OverflowError):
                        body+=b'herdr_antigravity_quota_available 0\n'
            except (ValueError,OSError,TypeError,KeyError):
                status='503 Service Unavailable'; body=b''
        start(status,[('Content-Type','text/plain; version=0.0.4; charset=utf-8'),('Cache-Control','no-store'),('Content-Length',str(len(body)))])
        return [body]
    return app
