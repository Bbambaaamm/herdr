"""Explicit systemd entrypoints; no work at import."""
import os
from pathlib import Path
from monitoring.endpoint import application
from monitoring.collector import collect

def factory():
    # This endpoint is operator-only; never grant project viewers its datasource.
    credentials = Path(os.environ['CREDENTIALS_DIRECTORY'])
    return application('/var/lib/agent-platform/snapshot.json', ('majak','quantlab'), quota_cache='/var/lib/herdr-quota/snapshot.json', token_sha256=(credentials/'token-sha256').read_text().strip(), allow_shared_quota=True)

if __name__ == '__main__':
    collect('/home/agentops/.local/bin/agy','/var/lib/herdr-quota/snapshot.json')
