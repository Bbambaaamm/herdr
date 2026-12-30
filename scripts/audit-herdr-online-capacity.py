"""One-shot #126 read-only attribution. Never an admission or cleanup receipt.

The operator may run a reviewed, independently pinned root-owned copy with
/usr/bin/python3 -I -S -B. There are no arguments, input files, credentials,
Docker socket access, shell commands or changes to permissions or services.
A non-admin run gives partial observations, with unknown fields kept explicit.
"""
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

GIB = 1024 ** 3
PREVIOUS_OPERATION = 13_750_319_291  # Historical comparator only.
TARGETS = {
    "docker": "/var/lib/docker",
    "containerd": "/var/lib/containerd",
    "database": "/var/lib/postgresql",
    "logs": "/var/log",
    "service_state": "/var/lib/herdr",
    "releases_and_support": "/opt/herdr",
    "operator_home": "/home/quantadmin",
    "development_home": "/home/agentops",
}
LEGACY_NAMES = (
    "herdr-hermes-build-audit-20261111",
    "herdr-hermes-build-rc7-repro-20261116",
    "herdr-hermes-build-rc7-isolated-20261116",
)


def filesystem(path):
    try:
        info = os.statvfs(path)
        return dict(device=os.stat(path).st_dev,
                    free_bytes=info.f_bfree * info.f_frsize,
                    available_bytes=info.f_bavail * info.f_frsize,
                    available_inodes=info.f_favail)
    except OSError:
        return None


def allocation(path, root_device, deadline):
    # Never reinterpret du's partial stdout (inaccessible subtree) as a total.
    try:
        with ExitStack() as held:
            # Open each component relative to a pinned directory descriptor.
            # A moved tree or symlink must not redirect administrator reads.
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open("/", flags)
            held.callback(os.close, fd)
            for part in Path(path).parts[1:]:
                if part in (".", ".."):
                    return {"state": "OUTSIDE_SCOPE"}
                fd = os.open(part, flags, dir_fd=fd)
                held.callback(os.close, fd)
                if os.fstat(fd).st_dev != root_device:
                    return {"state": "OUTSIDE_SCOPE"}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"state": "TIME_LIMIT"}
            result = subprocess.run(
                ["/usr/bin/du", "-x", "-s", "-B1", "--", f"/proc/self/fd/{fd}/."],
                pass_fds=(fd,),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=min(remaining, 20), check=False, env={"LC_ALL": "C"},
            )
            count = result.stdout.partition(b"\t")[0]
            if result.returncode or not count.isdigit():
                return {"state": "INCOMPLETE"}
            return {"state": "OBSERVED", "allocated_bytes": int(count)}
    except FileNotFoundError as error:
        return {"state": "ABSENT" if error.filename != "/usr/bin/du" else "INCOMPLETE"}
    except subprocess.TimeoutExpired:
        return {"state": "TIME_LIMIT"}
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            return {"state": "OUTSIDE_SCOPE"}
        return {"state": "INACCESSIBLE"}


def open_unlinked(root_device, deadline, proc=Path("/proc")):
    # Count allocated blocks once per inode, without reading names or contents.
    seen = set()
    total = 0
    partial = False
    try:
        for pid in proc.iterdir():
            if not pid.name.isdecimal():
                continue
            if time.monotonic() >= deadline:
                partial = True
                break
            try:
                for fd in (pid / "fd").iterdir():
                    if time.monotonic() >= deadline:
                        partial = True
                        break
                    try:
                        info = fd.stat()
                    except FileNotFoundError:
                        continue
                    identity = (info.st_dev, info.st_ino)
                    if (info.st_dev == root_device and stat.S_ISREG(info.st_mode)
                            and not info.st_nlink and identity not in seen):
                        seen.add(identity)
                        total += info.st_blocks * 512
            except FileNotFoundError:
                continue
            except OSError:
                partial = True
    except OSError:
        partial = True
    return dict(visible_bytes=total, visible_inodes=len(seen),
                scope="PARTIAL" if partial or os.geteuid() else "VISIBLE_PROC")


def report():
    started = int(time.time())
    deadline = time.monotonic() + 90
    mounts = {path: filesystem(path) for path in ("/", "/run", "/tmp")}
    root = mounts["/"]
    device = root["device"] if root else None
    held = open_unlinked(device, time.monotonic() + 5)
    directories = {key: allocation(path, device, deadline) for key, path in TARGETS.items()}
    # Missing old build paths can invalidate the pinned all-or-nothing scanner.
    legacy = [allocation("/home/agentops/tmp/" + name, device, deadline) for name in LEGACY_NAMES]
    latest = filesystem("/")
    comparable = root and latest and latest["device"] == device
    gaps = {name: max(0, required - latest["available_bytes"]) if comparable else None
            for name, required in (("historical_comparison", PREVIOUS_OPERATION),
                                   ("interim_16_gib", 16 * GIB),
                                   ("planning_25_gib", 25 * GIB))}
    return dict(schema="herdr-online-attribution-1", started=started, ended=int(time.time()),
                coverage="ADMIN_OBSERVATION" if os.geteuid() == 0 else "PARTIAL",
                filesystem_samples=mounts, root_after=latest, gaps_bytes=gaps,
                directories=directories, legacy_builds_within_development_home=legacy,
                deleted_open=held, writer_quota="UNKNOWN", actual_operation="NOT_RUN",
                cleanup_authorized=False, admission_authorized=False)


if __name__ == "__main__":
    if len(sys.argv) != 1:
        sys.exit("No arguments accepted")
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        sys.exit("Use /usr/bin/python3 -I -S -B")
    os.nice(10)
    print(json.dumps(report(), sort_keys=True))
