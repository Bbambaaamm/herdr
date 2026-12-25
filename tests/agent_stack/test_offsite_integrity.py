"""Exercise the real scripts with a private fake remote, never live credentials."""
import hashlib
import io
import importlib.machinery
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[2] / "agent-stack/bin"


class OffsiteIntegrity(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.state = self.home / ".local/state/agent-stack"
        self.out = self.home / "backups/hermes-offsite"
        self.zips = self.home / "backups/hermes"
        self.remote = self.home / "remote"
        self.marker = self.state / "offsite-last-upload.txt"
        self.rclone = self.home / ".local/bin/rclone"
        for directory in (self.state / "stamps", self.out, self.zips, self.remote, self.rclone.parent):
            directory.mkdir(parents=True)
        self.rclone.write_text("""#!/bin/bash
set -eu
case "$1" in
  listremotes) echo hermes-gdrive: ;;
  lsd) echo 'credential-must-not-leak' >&2; exit 1 ;;
  copyto) cp "$2" "$FAKE_REMOTE/${3##*/}" ;;
  cat)
    cat "$FAKE_REMOTE/${2##*/}"
    if [[ "$2" == *.meta && "$MODE" == corrupt ]]; then echo x; fi
    if [[ "$2" == *.enc && "$MODE" == partial ]]; then exit 1; fi
    ;;
  *) exit 2 ;;
esac
""")
        self.rclone.chmod(0o700)
        self.now = datetime.now(timezone.utc)
        self.stamp = self.now.strftime("%Y%m%d-%H%M%S")
        self.enc = self.out / f"hermes-offsite-full-{self.stamp}.tar.gz.enc"
        self.meta = self.out / f"hermes-offsite-full-{self.stamp}.meta"
        self.enc.write_bytes(b"fixture")
        self.meta.write_text(
            f"encrypted_file={self.enc.name}\n"
            f"encrypted_sha256={hashlib.sha256(self.enc.read_bytes()).hexdigest()}\n"
            f"encrypted_bytes={self.enc.stat().st_size}\n"
            f"source_backup=hermes-backup-auto-{self.stamp}.zip\n"
        )
        env = patch.dict(os.environ, {"HERMES_OFFSITE_REMOTE_NAME": "hermes-gdrive",
                                      "HERMES_OFFSITE_REMOTE_DIR": "quantlab-staging-01"})
        env.start()
        self.addCleanup(env.stop)
        loader = importlib.machinery.SourceFileLoader("test_maintenance_dr", str(BIN / "hermes-maintenance"))
        self.m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        with patch.object(Path, "mkdir"), patch.object(os, "chmod"), patch.object(os, "umask"):
            loader.exec_module(self.m)
        self.m.HOME = self.home
        self.m.STATE = self.state
        self.m.STAMPS = self.state / "stamps"
        self.m.LOG = self.state / "maintenance.log"
        self.m.ENV = dict(os.environ)

    def script(self, name, mode="normal"):
        script = (BIN / name).read_text().replace('AGENT_HOME="/home/agentops"', f'AGENT_HOME="{self.home}"')
        path = self.home / "agent-stack/bin" / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(script.replace('$(readlink -f /opt/herdr/current)', '$RELEASE_ROOT'))
        return subprocess.run(["bash", str(path)], env=dict(os.environ, MODE=mode, FAKE_REMOTE=str(self.remote)),
                              text=True, capture_output=True, timeout=10)

    def test_download_hashes_and_freshness(self):
        result = self.script("hermes-offsite-sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.m.offsite_posture(), "verified_fresh")
        marker = self.marker.read_text()
        self.assertIn(hashlib.sha256(self.meta.read_bytes()).hexdigest(), marker)
        old = (self.now - timedelta(days=2)).strftime("%Y%m%d-%H%M%S")
        self.marker.write_text(marker.replace(f"{self.stamp}.zip", f"{old}.zip"))
        self.assertEqual(self.m.offsite_posture(), "stale_source")
        self.marker.write_text(marker.replace("uploaded_utc=", "uploaded_utc=2099-01-01T00:00:00Z\nprevious="))
        self.assertEqual(self.m.offsite_posture(), "invalid_time")
        self.marker.write_text("uploaded_utc=2026-01-01T00:00:00Z\n")
        self.assertNotEqual(self.m.offsite_posture(), "verified_fresh")

    def test_failed_remote_readback_never_overwrites_prior_marker(self):
        self.marker.write_text("prior")
        for mode in ("corrupt", "partial"):
            with self.subTest(mode=mode):
                self.assertNotEqual(self.script("hermes-offsite-sync", mode).returncode, 0)
                self.assertEqual(self.marker.read_text(), "prior")

    def test_invalid_ciphertext_and_metadata_fail_before_transfer(self):
        original = self.meta.read_text()
        for bad in (original.replace(self.enc.name, "../unsafe"), original + "encrypted_bytes=7\n",
                    original.replace("encrypted_bytes=7", "encrypted_bytes=8")):
            self.meta.write_text(bad)
            self.assertNotEqual(self.script("hermes-offsite-sync").returncode, 0)
        self.meta.write_text(original)
        self.enc.write_bytes(b"changed")
        self.assertNotEqual(self.script("hermes-offsite-sync").returncode, 0)
        self.enc.unlink()
        self.enc.symlink_to(self.meta)
        self.assertNotEqual(self.script("hermes-offsite-sync").returncode, 0)
        self.assertFalse(any(self.remote.iterdir()))
        self.assertFalse(self.marker.exists())

    def test_unavailable_remote_deduplicated_no_success_stamp(self):
        self.m.daily_offsite_sync()
        self.m.daily_offsite_sync()
        log = self.m.LOG.read_text()
        self.assertEqual(log.count("remote_unavailable"), 1)
        self.assertNotIn("credential-must-not-leak", log)
        self.assertFalse((self.m.STAMPS / "offsite-sync").exists())

    def prepare_fixture(self):
        (self.home / ".config").mkdir()
        (self.home / ".config/hermes-offsite.key").write_text("synthetic-fixture")
        source = self.zips / f"hermes-backup-auto-{self.stamp}.zip"
        with zipfile.ZipFile(source, "w") as backup:
            backup.writestr("fixture.bin", os.urandom(1024 * 1024 + 4096))
        # Model an immutable release separate from the changing backup tree.
        release = self.home / "release"
        release.mkdir()
        (release / "RELEASE.json").write_text('{"tag":"fixture","commit":"fixture"}')
        (release / "MANIFEST.sha256").write_text("fixture")
        self.meta.unlink()
        self.enc.unlink()
        for i in range(4):
            (self.out / f"hermes-offsite-full-20260101-00000{i}.meta").write_text("keep")
        script = (BIN / "hermes-offsite-prepare").read_text().replace(
            'AGENT_HOME="/home/agentops"', f'AGENT_HOME="{self.home}"'
        ).replace("$(readlink -f /opt/herdr/current)", "$RELEASE_ROOT")
        path = release / "agent-stack/bin/hermes-offsite-prepare"
        path.parent.mkdir(parents=True)
        path.write_text(script)
        return path, source

    def test_streamed_prepare_decrypts_and_preserves_prior_copies(self):
        path, source = self.prepare_fixture()
        result = subprocess.run(["bash", str(path)], text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list(self.out.glob("*.meta"))), 5)
        self.assertEqual(len(list(self.out.glob("*.enc"))), 1)
        self.assertFalse(any(self.out.glob("*.tar.gz")))
        self.assertFalse(any(self.out.glob(".prepare-*")))
        data = dict(line.split("=", 1) for line in result.stdout.splitlines())
        ciphertext = self.out / data["encrypted_file"]
        decrypted = subprocess.run([
            "openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
            "-in", str(ciphertext), "-pass", f"file:{self.home}/.config/hermes-offsite.key",
        ], capture_output=True, timeout=15, check=True).stdout
        self.assertEqual(hashlib.sha256(decrypted).hexdigest(), data["archive_sha256"])
        self.assertEqual(hashlib.sha256(ciphertext.read_bytes()).hexdigest(), data["encrypted_sha256"])
        with tarfile.open(fileobj=io.BytesIO(decrypted), mode="r:gz") as archive:
            restored = archive.extractfile(source.name).read()
            self.assertEqual(hashlib.sha256(restored).hexdigest(), data["source_backup_sha256"])
            self.assertEqual(restored, source.read_bytes())
            self.assertEqual(archive.extractfile("./MANIFEST.sha256").read(), b"fixture")

    def test_failed_encryption_leaves_no_published_package(self):
        path, source = self.prepare_fixture()
        tool = self.home / "openssl"
        tool.write_text("#!/bin/sh\ncat >/dev/null\necho 'No space left on device' >&2\nexit 1\n")
        tool.chmod(0o700)
        before = sorted(self.out.iterdir())
        result = subprocess.run(["bash", str(path)], env=dict(os.environ, PATH=f"{self.home}:{os.environ['PATH']}"),
                                text=True, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No space left", result.stderr)
        self.assertEqual(sorted(self.out.iterdir()), before)
        self.assertTrue(source.exists())
