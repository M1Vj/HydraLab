"""Test the release gate without contacting a publisher or creating a tag."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


CHECK = Path(__file__).with_name("check_release_tag.py").resolve()


class ReleaseTagTests(unittest.TestCase):
    def run_gate(self, metadata, tag):
        with TemporaryDirectory() as directory:
            if metadata is not None:
                Path(directory, "pyproject.toml").write_text(metadata, encoding="utf-8")
            env = dict(os.environ)
            env.pop("HYDRALAB_RELEASE_TAG", None)
            if tag is not None:
                env["HYDRALAB_RELEASE_TAG"] = tag
            return subprocess.run(
                [sys.executable, str(CHECK)], cwd=directory, env=env,
                capture_output=True, text=True, timeout=10,
            )

    def test_matching_stable_and_pre_release_versions(self):
        for version in ("1.0.0", "1.1.0rc1"):
            with self.subTest(version=version):
                result = self.run_gate(f'[project]\nversion = "{version}"\n', f"v{version}")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_wrong_or_missing_tags_fail_closed(self):
        for tag in ("v1.0.1", "1.0.0", "", None):
            with self.subTest(tag=tag):
                result = self.run_gate('[project]\nversion = "1.0.0"\n', tag)
                self.assertEqual(result.returncode, 1)
                self.assertIn("Release tag must match", result.stderr)

    def test_unreadable_or_invalid_metadata_fails_closed(self):
        for metadata in (None, "[project\n", "[project]\n", "[project]\nversion = 1\n",
                         '[project]\nversion = ""\n', '[project]\nversion = " 1.0.0"\n'):
            with self.subTest(metadata=metadata):
                result = self.run_gate(metadata, "v1.0.0")
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
