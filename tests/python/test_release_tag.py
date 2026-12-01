"""Release tags are reserved on, and verified against, the tested commit."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/release_tag.sh"


def git_bash():
    if os.name != "nt":
        return "bash"
    # A bare bash.exe on Windows PATH can be the WSL launcher. Locate the
    # shell from the same Git for Windows installation that created the tags.
    git_core = Path(subprocess.check_output(["git", "--exec-path"], text=True).strip())
    for parent in git_core.parents:
        shell = parent / "bin" / "bash.exe"
        if shell.is_file():
            return str(shell)
    raise RuntimeError(f"cannot locate Git for Windows Bash from {git_core}")


@unittest.skipUnless(
    shutil.which("git") and (os.name == "nt" or shutil.which("bash")),
    "needs Bash and Git",
)
class ReleaseTagTests(unittest.TestCase):
    def test_conflicting_missing_and_annotated_tags(self):
        shell = git_bash()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copyfile(SCRIPT, root / "release_tag.sh")
            config = root / "gitconfig"
            config.touch()
            env = dict(
                os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=config.as_posix()
            )
            env.update(
                GIT_AUTHOR_NAME="fixture",
                GIT_AUTHOR_EMAIL="fixture@example.invalid",
                GIT_COMMITTER_NAME="fixture",
                GIT_COMMITTER_EMAIL="fixture@example.invalid",
            )

            def run(*args, check=True):
                result = subprocess.run(
                    args, cwd=root, env=env, capture_output=True, text=True, check=False
                )
                if check:
                    self.assertEqual(
                        result.returncode,
                        0,
                        f"{args!r}\n{result.stdout}\n{result.stderr}",
                    )
                return result

            def tag(mode, name, check=True):
                return run(shell, "./release_tag.sh", mode, name, check=check)

            run("git", "init", "-q")
            run("git", "init", "-q", "--bare", "remote.git")
            run("git", "remote", "add", "origin", "remote.git")
            run("git", "commit", "-q", "--allow-empty", "-m", "older build")
            run("git", "tag", "v1")
            run("git", "push", "origin", "refs/tags/v1")
            run("git", "commit", "-q", "--allow-empty", "-m", "tested build")
            for mode in ("verify", "reserve"):
                self.assertNotEqual(tag(mode, "v1", check=False).returncode, 0)
            self.assertNotEqual(tag("verify", "v2", check=False).returncode, 0)
            tag("reserve", "v2")
            tag("verify", "v2")
            run("git", "tag", "-a", "v3", "-m", "annotated")
            run("git", "push", "origin", "refs/tags/v3")
            tag("verify", "v3")
