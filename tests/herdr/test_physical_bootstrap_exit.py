"""A teardown receipt must refer to the originally observed Linux process."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from herdr.policy_launch import process_start_ticks

pytestmark = pytest.mark.skipif(not hasattr(os, 'pidfd_open'), reason='Linux pidfd required')
source = Path(__file__).resolve().parents[2] / 'scripts/probe-herdr-physical-bootstrap.py'
spec = importlib.util.spec_from_file_location('physical_bootstrap', source)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.mark.parametrize('status', [0, 7])
def test_exited_peer_requires_normal_supervisor_exit(status):
    with subprocess.Popen([sys.executable, '-c', f'import sys; sys.stdin.read(); sys.exit({status})'],
                          stdin=subprocess.PIPE) as child:
        ticks = process_start_ticks(child.pid)
        try:
            with pytest.raises(RuntimeError, match='identity changed'):
                probe.pin_continuation_peer(SimpleNamespace(peer_pid=child.pid, process_start_ticks=ticks + 1))
            peer = probe.pin_continuation_peer(SimpleNamespace(peer_pid=child.pid, process_start_ticks=ticks))
            try:
                if status:
                    with pytest.raises(RuntimeError, match='exited unsuccessfully'):
                        probe.finish_bootstrap(child, peer)
                else:
                    probe.finish_bootstrap(child, peer)
            finally:
                os.close(peer)
        finally:
            child.kill()


def test_completed_supervisor_with_live_peer_is_rejected():
    with subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.PIPE) as supervisor:
        peer = os.pidfd_open(os.getpid())
        try:
            with pytest.raises(RuntimeError, match='peer still running'):
                probe.finish_bootstrap(supervisor, peer)
        finally:
            os.close(peer)
