"""Offline-testable metrics WSGI endpoint; no server or collection at import."""
import time
import hmac
import hashlib
import re
from agent_platform_dashboard.production_io import read
from agent_platform_dashboard.production_contract import MAX_BYTES
from monitoring.snapshot_exporter import render
from monitoring.quota import render_quota

def application(snapshot_path, profiles, quota_reader=None, now=time.time, quota_cache=None, *, token_sha256, allow_shared_quota=False):
    if not isinstance(token_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",token_sha256):
        raise ValueError("explicit token digest required")
    if (quota_reader is not None or quota_cache is not None) and allow_shared_quota is not True:
        raise ValueError("shared quota requires explicit operator grant")
    def app(env,start):
        status='200 OK'; body=b''
        header=env.get('HTTP_AUTHORIZATION')
        authorized=isinstance(header,str) and re.fullmatch(r'Bearer [A-Za-z0-9_-]{32,128}',header) and hmac.compare_digest(hashlib.sha256(header[7:].encode()).hexdigest(),token_sha256)
        if not authorized:
            status='401 Unauthorized'
        elif env.get('REQUEST_METHOD')!='GET' or env.get('PATH_INFO')!='/metrics' or env.get('QUERY_STRING'):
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
                            if type(observed) is not int or not 0<=current-observed<=90: raise ValueError('stale quota')
                            quota = render_quota(raw)
                        body+=quota.encode()+b'# TYPE herdr_antigravity_quota_available gauge\nherdr_antigravity_quota_available 1\n'
                    except (ValueError,KeyError,TypeError,OSError,OverflowError):
                        body+=b'# TYPE herdr_antigravity_quota_available gauge\nherdr_antigravity_quota_available 0\n'
            except (ValueError,OSError,TypeError,KeyError):
                status='503 Service Unavailable'; body=b''
        start(status,[('Content-Type','text/plain; version=0.0.4; charset=utf-8'),('Cache-Control','no-store'),('Content-Length',str(len(body)))]+([('WWW-Authenticate','Bearer')] if status.startswith('401') else []))
        return [body]
    return app
