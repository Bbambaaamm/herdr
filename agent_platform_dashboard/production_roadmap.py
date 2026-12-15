"""Read-only, operator-published A–G evidence projection, not release authority."""
import os
import stat
from . import production_contract as c

SOURCE_URL = "https://github.com/Bbambaaamm/herdr/issues/53#issuecomment-7728384201"
PATH = "/etc/agent-platform/herdr-roadmap-scorecard.json"
MAX_BYTES = 16384
MAX_AGE = 36 * 3600
STAGES = "ABCDEFG"
STATES = {"PASS", "FAIL", "BLOCKED", "NOT_RUN", "UNKNOWN"}
IDS = tuple(f"{stage}{i}" for stage in STAGES for i in range(1, 6))


def decode(data, now):
    raw = c.parse(data, MAX_BYTES)
    c.keys(raw, "version observed_at main_sha source_url source_sha256 checks")
    c.need(type(raw["version"]) is int and raw["version"] == 1
           and raw["source_url"] == SOURCE_URL and c.number(now)
           and c.number(raw["observed_at"]) and 0 <= now - raw["observed_at"] <= MAX_AGE
           and c.hex_id(raw["main_sha"], (40,)) and c.hex_id(raw["source_sha256"]))
    c.need(type(raw["checks"]) is list and len(raw["checks"]) == len(IDS))
    values = {}
    for check in raw["checks"]:
        c.keys(check, "id status")
        key, status = check["id"], check["status"]
        c.need(type(key) is str and key in IDS and key not in values
               and type(status) is str and status in STATES)
        values[key] = status
    c.need(set(values) == set(IDS))
    stages = [{"stage": s, "passed": sum(values[f"{s}{i}"] == "PASS" for i in range(1, 6)),
               "checks": [values[f"{s}{i}"] for i in range(1, 6)]} for s in STAGES]
    return {"status": "operator_published", "observed_at": raw["observed_at"],
            "main_sha": raw["main_sha"], "source_sha256": raw["source_sha256"],
            "stages": stages, "passed": sum(s["passed"] for s in stages), "total": len(IDS)}


def read_protected():
    # The optional fixed path must be provisioned by the operator. Reject
    # symlink or writable ancestry; no arbitrary path from config or browser.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in ("etc", "agent-platform"):
            info = os.fstat(fd)
            c.need(info.st_uid == 0 and not info.st_mode & 0o022)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        c.need(info.st_uid == 0 and not info.st_mode & 0o022)
        source = os.open("herdr-roadmap-scorecard.json", os.O_RDONLY | os.O_NOFOLLOW
                         | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
        try:
            before = os.fstat(source)
            c.need(stat.S_ISREG(before.st_mode) and before.st_uid == 0
                   and not before.st_mode & 0o022 and before.st_size <= MAX_BYTES)
            with os.fdopen(os.dup(source), "rb") as stream:
                data = stream.read(MAX_BYTES + 1)
            after = os.fstat(source)
            c.need(len(data) <= MAX_BYTES and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                   == (after.st_size, after.st_mtime_ns, after.st_ctime_ns))
            return data
        finally:
            os.close(source)
    finally:
        os.close(fd)


def project(now):
    try:
        return decode(read_protected(), now)
    except (OSError, ValueError, TypeError, RecursionError):
        return {"status": "unknown"}


def from_github_comment(data, current_main, now):
    """Derive the projection from a fresh authenticated GitHub API response.

    The caller MUST retrieve the response from the fixed authenticated endpoint;
    this parser does not authenticate arbitrary files or authorize publication.
    The comment's update time, not fetch time, bounds freshness.
    """
    import hashlib
    import json
    import re
    from datetime import datetime

    raw = c.parse(data, 131072)
    c.need(type(raw) is dict and type(raw.get("user")) is dict
           and raw.get("id") == 7728384201
           and raw.get("html_url") == SOURCE_URL
           and raw.get("issue_url") == "https://api.github.com/repos/Bbambaaamm/herdr/issues/53"
           and raw["user"].get("id") == 182025914
           and raw["user"].get("login") == "Bbambaaamm")
    body = raw.get("body")
    updated = raw.get("updated_at")
    c.need(type(body) is str and body.startswith("<!-- herdr-ag-scorecard-v1 -->\n")
           and type(updated) is str and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", updated)
           and c.hex_id(current_main, (40,)))
    stamp = int(datetime.fromisoformat(updated.replace("Z", "+00:00")).timestamp())
    heads = re.findall(r"\bMain ([0-9a-f]{40});", body)
    c.need(heads == [current_main])
    rows = []
    for line in body.splitlines():
        # A gate row may include source links, but never execute or render them.
        match = re.match(r"^\| ([A-G][1-5]) \| [^|]+ \| ([A-Z_]+)(?:[ \u2014|])", line)
        if match:
            rows.append({"id": match[1], "status": match[2]})
    claims = re.findall(r"\bCurrent: (\d+)/35 = ", body)
    c.need(len(claims) == 1 and int(claims[0]) == sum(row["status"] == "PASS" for row in rows))
    result = dict(version=1, observed_at=stamp, main_sha=current_main, source_url=SOURCE_URL,
                  source_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(), checks=rows)
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    decode(encoded, now)
    return encoded
