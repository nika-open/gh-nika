#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Hermetic tests for the gh-nika download lane: a fake gh and uname on a
closed PATH, real release archives and SHA256SUMS. Nothing reaches the
network."""

import hashlib
import io
import pathlib
import random
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "gh-nika"
BASH = shutil.which("bash")
REAL_TOOLS = (
    "cat", "chmod", "cp", "grep", "gzip", "mkdir", "mktemp", "mv", "rm", "sed", "sha256sum",
    "shasum", "tar",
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
if [ "$1" = --version ]; then
  echo "gh version $FAKE_GH_VERSION (2026-12-03)"
  echo "https://github.com/cli/cli/releases/latest"
  exit 0
fi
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


OLD_ENGINE = b"#!/bin/sh\necho \"old cached nika\"\n"


def archive_bytes(padding=b""):
    members = (
        ("nika", b"#!/bin/sh\necho \"nika 0.126.1 argv: $*\"\nexit 0\n" + padding, 0o755),
        ("completions/nika.bash", b"# completions of 0.126.1\n", 0o644),
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, body, mode in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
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

    def run_script(self, attest_rc=0, gh_version="2.106.1", tag=TAG, refresh=False):
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.tmp),
            "TMPDIR": str(self.tmp),
            "GH_NIKA_DIR": str(self.cache),
            "GH_LOG": str(self.gh_log),
            "FAKE_TAG": tag,
            "FAKE_GH_VERSION": gh_version,
            "FAKE_RELEASE_DIR": str(self.release),
            "FAKE_ATTEST_RC": str(attest_rc),
        }
        if refresh:
            env["GH_NIKA_REFRESH"] = "1"
        return subprocess.run(
            [BASH, str(SCRIPT), "check", "flow.nika", "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def gh_calls(self):
        return self.gh_log.read_text().splitlines() if self.gh_log.exists() else []

    def downloads(self):
        return [call for call in self.gh_calls() if call.startswith("release ")]

    def cache_old_engine(self):
        self.cache.mkdir()
        (self.cache / "nika").write_bytes(OLD_ENGINE)
        (self.cache / "nika").chmod(0o755)

    def leftovers(self):
        known = {"bin", "release", "cache", "gh.log"}
        stray = sorted(p.name for p in self.tmp.iterdir() if p.name not in known)
        if self.cache.exists():
            stray += sorted(f"cache/{p.name}" for p in self.cache.iterdir()
                            if p.name not in {"nika", "completions"})
        return stray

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
        self.assertEqual(
            (self.cache / "completions" / "nika.bash").read_text(), "# completions of 0.126.1\n"
        )
        self.assertEqual(self.leftovers(), [])

    def test_gh_older_than_2_68_is_refused_before_any_download(self):
        for version in ("2.45.0", "2.67.1", "1.99.9"):
            with self.subTest(gh=version):
                result = self.run_script(gh_version=version)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(
                    result.stderr,
                    f"gh-nika needs gh 2.68.0 or later to verify the engine (found {version});"
                    " upgrade gh\n",
                )
                self.assertEqual(self.downloads(), [])
                self.assertFalse(self.cache.exists())

    def test_gh_2_68_and_later_fetch(self):
        for version in ("2.68.0", "2.102.0", "3.0.0"):
            with self.subTest(gh=version):
                if self.cache.exists():
                    shutil.rmtree(self.cache)
                result = self.run_script(gh_version=version)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "nika 0.126.1 argv: check flow.nika --json\n")

    def test_an_unreadable_gh_version_is_refused(self):
        result = self.run_script(gh_version="DEV")
        self.assertEqual(result.returncode, 1)
        self.assertIn("(found an unreadable version); upgrade gh", result.stderr)
        self.assertEqual(self.downloads(), [])

    def test_a_cached_engine_runs_without_asking_gh(self):
        self.cache_old_engine()
        result = self.run_script(gh_version="2.45.0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "old cached nika\n")
        self.assertEqual(self.gh_calls(), [])

    def test_a_refused_refresh_keeps_the_cached_engine(self):
        self.cache_old_engine()
        result = self.run_script(attest_rc=1, refresh=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("did not verify", result.stderr)
        self.assertEqual((self.cache / "nika").read_bytes(), OLD_ENGINE)
        self.assertEqual(self.leftovers(), [])

    def test_a_refresh_with_an_old_gh_keeps_the_cached_engine(self):
        self.cache_old_engine()
        result = self.run_script(gh_version="2.45.0", refresh=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.downloads(), [])
        self.assertEqual((self.cache / "nika").read_bytes(), OLD_ENGINE)

    def test_a_verified_refresh_replaces_the_cached_engine(self):
        self.cache_old_engine()
        result = self.run_script(refresh=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "nika 0.126.1 argv: check flow.nika --json\n")
        self.assertEqual(self.leftovers(), [])

    def test_an_archive_that_breaks_while_unpacking_keeps_the_cached_engine(self):
        # Incompressible bytes after the script, so the cut falls inside `nika`.
        padding = random.Random(7).randbytes(256 * 1024)
        data = archive_bytes(padding)[: 128 * 1024]
        (self.release / ASSET).write_bytes(data)
        self.sums.write_text(f"{hashlib.sha256(data).hexdigest()}  {ASSET}\n")
        self.cache_old_engine()
        result = self.run_script(refresh=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"gh-nika: {ASSET}: build provenance verified", result.stderr)
        self.assertEqual((self.cache / "nika").read_bytes(), OLD_ENGINE)
        self.assertEqual(self.leftovers(), [])

    def test_an_unexpected_release_tag_is_refused_before_any_download(self):
        for tag in ("v0.127.0-rc.1", "latest", "v0.126.1 x"):
            with self.subTest(tag=tag):
                result = self.run_script(tag=tag)
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"gh-nika: unexpected release tag '{tag}'", result.stderr)
                self.assertFalse(any(c.startswith("release download") for c in self.gh_calls()))
                self.assertFalse((self.cache / "nika").exists())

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
        self.assertEqual(self.leftovers(), [])

    def test_checksum_mismatch_refuses_before_the_attestation(self):
        self.sums.write_text(f"{hashlib.sha256(b'other').hexdigest()}  {ASSET}\n")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(c.startswith("attestation ") for c in self.gh_calls()))
        self.assertFalse((self.cache / "nika").exists())


if __name__ == "__main__":
    unittest.main()
