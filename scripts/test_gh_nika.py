#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hermetic tests for the gh-nika download lane: a fake gh and uname on a
closed PATH, real release archives and SHA256SUMS. Nothing reaches the
network."""

import hashlib
import io
import pathlib
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "gh-nika"
BASH = shutil.which("bash")
REAL_TOOLS = (
    "cat", "chmod", "cp", "grep", "gzip", "mkdir", "mktemp", "rm", "sha256sum", "shasum", "tar",
)
TAG = "v0.126.1"
ASSET = "nika-linux-x64-0.126.1.tar.gz"

FAKE_UNAME = """#!/bin/sh
case "$1" in
  -s) echo Linux ;;
  -m) echo x86_64 ;;
  *) exit 2 ;;
esac
"""

FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$GH_LOG"
case "$1 $2" in
  "release view") echo "$FAKE_TAG" ;;
  "release download")
    pattern=""
    dir=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --pattern) pattern="$2"; shift ;;
        --dir) dir="$2"; shift ;;
      esac
      shift
    done
    cp "$FAKE_RELEASE_DIR/$pattern" "$dir/$pattern" ;;
  "attestation verify")
    echo "fake attestation report" >&2
    exit "${FAKE_ATTEST_RC:-0}" ;;
  *) exit 64 ;;
esac
"""


def archive_bytes():
    body = b"#!/bin/sh\necho \"nika 0.126.1 argv: $*\"\n"
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("nika")
        info.mode = 0o755
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return buffer.getvalue()


class DownloadLane(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="gh-nika-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for tool in REAL_TOOLS:
            found = shutil.which(tool)
            if found:
                (self.bin / tool).symlink_to(found)
        for name, body in (("uname", FAKE_UNAME), ("gh", FAKE_GH)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.release = self.tmp / "release"
        self.release.mkdir()
        data = archive_bytes()
        (self.release / ASSET).write_bytes(data)
        self.sums = self.release / "SHA256SUMS"
        self.sums.write_text(f"{hashlib.sha256(data).hexdigest()}  {ASSET}\n")
        self.cache = self.tmp / "cache"
        self.gh_log = self.tmp / "gh.log"

    def run_script(self, attest_rc=0):
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "GH_NIKA_DIR": str(self.cache),
            "GH_LOG": str(self.gh_log),
            "FAKE_TAG": TAG,
            "FAKE_RELEASE_DIR": str(self.release),
            "FAKE_ATTEST_RC": str(attest_rc),
        }
        return subprocess.run(
            [BASH, str(SCRIPT), "check", "flow.nika", "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []

    def test_verified_archive_installs_and_receives_argv(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "nika 0.126.1 argv: check flow.nika --json\n")
        attest = [call for call in self.gh_calls() if call.startswith("attestation ")]
        self.assertEqual(len(attest), 1)
        self.assertRegex(
            attest[0],
            rf"^attestation verify \S+/{ASSET} --repo nika-open/nika "
            r"--signer-workflow nika-open/nika/\.github/workflows/release\.yml "
            rf"--source-ref refs/tags/{TAG} --deny-self-hosted-runners$",
        )
        self.assertIn(f"gh-nika: {ASSET}: build provenance verified", result.stderr)
        self.assertNotIn("fake attestation report", result.stderr)
        self.assertTrue((self.cache / "nika").is_file())

    def test_refused_attestation_installs_nothing(self):
        result = self.run_script(attest_rc=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("fake attestation report", result.stderr)
        self.assertIn(
            f"gh-nika: the build provenance of {ASSET} did not verify for {TAG}"
            " — refusing to install",
            result.stderr,
        )
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.cache / "nika").exists())

    def test_checksum_mismatch_refuses_before_the_attestation(self):
        self.sums.write_text(f"{hashlib.sha256(b'other').hexdigest()}  {ASSET}\n")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(c.startswith("attestation ") for c in self.gh_calls()))
        self.assertFalse((self.cache / "nika").exists())


if __name__ == "__main__":
    unittest.main()
