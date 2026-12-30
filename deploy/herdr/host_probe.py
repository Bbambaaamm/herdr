#!/usr/bin/env python3
"""Read-only host inventory probe (Python standard library only).

The probe collects physical facts over an authorized transport.  It performs no
writes except a short-lived temporary file in each explicitly requested writable
probe path, which it removes immediately.  It never runs a shell command built
from untrusted input and never reads credentials or task payloads.

The collector may pipe this file to a remote ``python3 -``; the remote process
only needs the standard library.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCHEMA = "herdr-host-probe-1"
_DF_FIELDS = ("filesystem", "fstype", "total_bytes", "used_bytes", "available_bytes", "mount")
_INODE_FIELDS = ("mount", "inodes_total", "inodes_used", "inodes_free")


def _run(argv: list[str], timeout: int = 15) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr
    except (OSError, subprocess.SubprocessError) as error:
        return 127, "", str(error)


def _int(value: str) -> int:
    return int(value.strip())


def parse_df(output: str) -> list[dict[str, Any]]:
    """Parse ``df -P -B1 -T`` output into structured rows."""
    rows: list[dict[str, Any]] = []
    for line in output.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 6)
        if len(parts) != 7:
            continue
        filesystem, fstype, size, used, available, _use, mount = parts
        try:
            rows.append(
                {
                    "filesystem": filesystem,
                    "fstype": fstype,
                    "total_bytes": _int(size),
                    "used_bytes": _int(used),
                    "available_bytes": _int(available),
                    "mount": mount,
                }
            )
        except ValueError:
            continue
    return rows


def parse_df_inodes(output: str) -> dict[str, dict[str, int]]:
    """Parse ``df -P -B1 -i`` output into a mount-point index."""
    result: dict[str, dict[str, int]] = {}
    for line in output.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 5)
        if len(parts) != 6:
            continue
        filesystem, inodes_total, inodes_used, inodes_free, _use, mount = parts
        try:
            counts = {
                "inodes_total": _int(inodes_total),
                "inodes_used": _int(inodes_used),
                "inodes_free": _int(inodes_free),
            }
            # vfat /boot/efi and efivarfs report 0/0/0 with no usable
            # inode accounting. Preserve the disk but mark this dimension
            # unknown. A real volume with zero *free* inodes stays full.
            if any(counts.values()):
                result[mount] = counts
            else:
                result.pop(mount, None)
        except ValueError:
            continue
    return result


def parse_meminfo(text: str) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        parts = raw.strip().split()
        if not parts:
            continue
        try:
            values[key.strip()] = int(parts[0]) * 1024
        except ValueError:
            continue
    return values


def parse_loadavg(text: str) -> tuple[float, float, float]:
    parts = text.split()
    if len(parts) < 3:
        raise ValueError("loadavg_too_short")
    return float(parts[0]), float(parts[1]), float(parts[2])


def parse_lscpu(output: str) -> tuple[int, str]:
    logical = None
    model = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("CPU(s):"):
            try:
                logical = int(stripped.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif stripped.startswith("Model name:"):
            model = stripped.split(":", 1)[1].strip()
    if logical is None:
        raise ValueError("lscpu_cpu_s_missing")
    return logical, model


def parse_proc_cpuinfo(output: str) -> tuple[int, str]:
    logical = sum(
        1
        for line in output.splitlines()
        if re.match(r"^\s*processor\s*:", line, flags=re.IGNORECASE)
    )
    model = ""
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("model name"):
            model = stripped.split(":", 1)[1].strip()
            break
    if logical == 0:
        raise ValueError("proc_cpuinfo_no_processors")
    return logical, model


def parse_ipv4(output: str) -> list[str]:
    addresses: list[str] = []
    for line in output.splitlines():
        match = re.search(r"\binet\s+([0-9.]+)/\d+", line)
        if match:
            addresses.append(match.group(1))
    # de-duplicate while preserving order
    return list(dict.fromkeys(addresses))


def writable_probe(path: str) -> tuple[bool, str | None]:
    if not path.startswith("/") or ".." in Path(path).parts:
        return False, "unsafe_probe_path"
    absolute = os.path.abspath(path)
    if os.path.realpath(absolute) != absolute:
        # A symlinked probe path or ancestor can point at a different
        # filesystem than the recorded path implies.  Refuse it rather than
        # let placement credit the wrong device.
        return False, "writable_probe_symlink_path"
    temporary: str | None = None
    try:
        if not os.path.isdir(path):
            return False, "probe_path_not_a_directory"
        if not os.access(path, os.W_OK | os.X_OK):
            return False, "probe_path_not_writable"
        descriptor, temporary = tempfile.mkstemp(
            prefix=".herdr-probe-", dir=path, text=True
        )
        try:
            os.write(descriptor, b"herdr-probe\n")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.unlink(temporary)
        temporary = None
        return True, None
    except OSError as error:
        return False, str(error)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def compute_measurement_id(payload: dict[str, Any]) -> str:
    body = {key: value for key, value in payload.items() if key != "measurement_id"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def _filesystem_identity(path: str) -> tuple[int | None, int | None]:
    try:
        stat = os.stat(path)
        filesystem = os.statvfs(path)
        return stat.st_dev, getattr(filesystem, "f_fsid", None)
    except OSError:
        return None, None


def probe(probe_paths: list[str]) -> dict[str, Any]:
    started = time.time()
    errors: list[str] = []
    warnings: list[str] = []
    collected_at_epoch = int(time.time())
    collected_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))

    hostname = platform.node()
    returncode, output, error = _run(["hostname"])
    if returncode == 0 and output.strip():
        hostname = output.strip()
    else:
        errors.append("hostname_unreadable")

    machine_id = ""
    try:
        machine_id = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
    except OSError as error:
        errors.append(f"machine_id_unreadable:{error}")
    if not machine_id:
        errors.append("machine_id_missing")

    returncode, output, error = _run(["df", "-P", "-B1", "-T"])
    if returncode != 0:
        errors.append(f"df_failed:{error.strip()}")
        disks_raw: list[dict[str, Any]] = []
    else:
        disks_raw = parse_df(output)
    returncode, output, error = _run(["df", "-P", "-B1", "-i"])
    inodes: dict[str, dict[str, int]] = {}
    if returncode != 0:
        errors.append(f"df_inodes_failed:{error.strip()}")
    else:
        inodes = parse_df_inodes(output)

    disks: list[dict[str, Any]] = []
    for row in disks_raw:
        inode = inodes.get(row["mount"])
        device, fsid = _filesystem_identity(row["mount"])
        disks.append(
            {
                "mount": row["mount"],
                "source": row["filesystem"],
                "fstype": row["fstype"],
                "total_bytes": row["total_bytes"],
                "used_bytes": row["used_bytes"],
                "available_bytes": row["available_bytes"],
                "inodes_total": inode["inodes_total"] if inode else 0,
                "inodes_used": inode["inodes_used"] if inode else 0,
                "inodes_free": inode["inodes_free"] if inode else 0,
                "inode_known": inode is not None,
                "device": device,
                "fsid": fsid,
            }
        )
    if not disks:
        errors.append("no_disks")

    meminfo: dict[str, int] = {}
    try:
        meminfo = parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
    except OSError as error:
        errors.append(f"meminfo_unreadable:{error}")
    for key in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached", "SwapTotal", "SwapFree"):
        if key not in meminfo:
            errors.append(f"meminfo_missing:{key}")
    memory = {
        "total_bytes": meminfo.get("MemTotal", 0),
        "available_bytes": meminfo.get("MemAvailable", 0),
        "free_bytes": meminfo.get("MemFree", 0),
        "buffers_cache_bytes": meminfo.get("Buffers", 0) + meminfo.get("Cached", 0),
        "swap_total_bytes": meminfo.get("SwapTotal", 0),
        "swap_free_bytes": meminfo.get("SwapFree", 0),
    }
    if memory["total_bytes"] <= 0:
        errors.append("memory_total_invalid")

    try:
        load1, load5, load15 = parse_loadavg(Path("/proc/loadavg").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        errors.append(f"loadavg_unreadable:{error}")
        load1 = load5 = load15 = 0.0

    logical = 0
    model = ""
    returncode, output, error = _run(["lscpu"])
    if returncode == 0:
        try:
            logical, model = parse_lscpu(output)
        except ValueError:
            warnings.append("lscpu_incomplete")
    if logical <= 0:
        returncode, output, error = _run(["cat", "/proc/cpuinfo"])
        if returncode == 0:
            try:
                logical, model = parse_proc_cpuinfo(output)
            except ValueError:
                errors.append("cpu_logical_cores_unavailable")
    if logical <= 0:
        errors.append("cpu_logical_cores_unavailable")
    cpu = {
        "logical_cores": logical,
        "model": model or "unknown",
        "load1": load1,
        "load5": load5,
        "load15": load15,
    }

    returncode, output, error = _run(["ip", "-4", "-o", "addr", "show"])
    if returncode != 0:
        errors.append(f"ipv4_unreadable:{error.strip()}")
        ipv4: list[str] = []
        network_known = False
    else:
        ipv4 = parse_ipv4(output)
        network_known = True

    writable: list[dict[str, Any]] = []
    writable_errors: dict[str, str] = {}
    for path in probe_paths:
        ok, reason = writable_probe(path)
        writable.append({"path": path, "writable": ok})
        if not ok and reason:
            writable_errors[path] = reason

    payload: dict[str, Any] = {
        "schema_version": SCHEMA,
        "collected_at": collected_at,
        "collected_at_epoch": collected_at_epoch,
        "hostname": hostname,
        "machine_id": machine_id,
        "cpu": cpu,
        "memory": memory,
        "disks": disks,
        "writable": writable,
        "writable_errors": writable_errors,
        "ipv4": ipv4,
        "network_known": network_known,
        "probe_ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "elapsed_seconds": round(time.time() - started, 3),
    }
    payload["measurement_id"] = compute_measurement_id(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--probe-paths",
        required=True,
        help="base64-encoded JSON list of absolute writable probe paths",
    )
    args = parser.parse_args(argv)
    try:
        paths = json.loads(base64.b64decode(args.probe_paths, validate=True).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        print(json.dumps({"error": f"invalid_probe_paths:{error}"}, sort_keys=True))
        return 2
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        print(json.dumps({"error": "probe_paths_must_be_a_string_list"}, sort_keys=True))
        return 2
    if not paths:
        print(json.dumps({"error": "probe_paths_must_be_nonempty"}, sort_keys=True))
        return 2
    print(json.dumps(probe(paths), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
