"""Release tags are reserved on, and verified against, the tested commit."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/release_tag.sh"


@unittest.skipUnless(shutil.which("bash") and shutil.which("git"), "needs Bash and Git")
class ReleaseTagTests(unittest.TestCase):
    def test_conflicting_missing_and_annotated_tags(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = dict(
                os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull
            )
            env.update(
                GIT_AUTHOR_NAME="fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
            )

            def run(*args, check=True):
                return subprocess.run(
                    args, cwd=root, env=env, capture_output=True, text=True, check=check
                )

            run("git", "init", "-q")
            remote = root / "remote.git"
            run("git", "init", "-q", "--bare", str(remote))
            run("git", "remote", "add", "origin", str(remote))
            run("git", "commit", "-q", "--allow-empty", "-m", "older build")
            run("git", "tag", "v1")
            run("git", "push", "origin", "refs/tags/v1")
            run("git", "commit", "-q", "--allow-empty", "-m", "tested build")
            for mode in ("verify", "reserve"):
                self.assertNotEqual(
                    run("bash", str(SCRIPT), mode, "v1", check=False).returncode, 0
                )
            self.assertNotEqual(
                run("bash", str(SCRIPT), "verify", "v2", check=False).returncode, 0
            )
            run("bash", str(SCRIPT), "reserve", "v2")
            run("bash", str(SCRIPT), "verify", "v2")
            run("git", "tag", "-a", "v3", "-m", "annotated")
            run("git", "push", "origin", "refs/tags/v3")
            run("bash", str(SCRIPT), "verify", "v3")
