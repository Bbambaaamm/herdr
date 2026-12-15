#!/usr/bin/env python3
"""Read the H1 operator proposal; publishing is confined to the installed root operator."""
import hashlib
from pathlib import Path
import sys

if __name__ == "__main__":
    if len(sys.argv) != 1:
        sys.exit("This command accepts no arguments")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from herdr.h1_outer_case import operator_request, prepare_authority
    from herdr.security import canonical_json_bytes

    try:
        # Check the protected SDK publication and private issuer before loading
        # any external operator package. This entry point has no publish mode.
        operator_request()
        sys.path.append("/opt/agent-platform/herdr-offline-03414499dd0d1986")
        body = canonical_json_bytes(prepare_authority())
        print(body.decode())
        print("H1_AUTHORITY_SHA256=" + hashlib.sha256(body).hexdigest())
    except (ValueError, KeyError, OSError, RuntimeError, ImportError) as exc:
        print(f"H1_OPERATOR_REQUEST=BLOCKED {exc}", file=sys.stderr)
        sys.exit(78)
