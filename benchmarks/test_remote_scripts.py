"""Remote benchmark operations are scoped to the current run."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REMOTE = Path(__file__).resolve().parent / "compare" / "remote"


class RemoteScriptsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "commands"
        self.log.touch()
        self.env = dict(
            os.environ,
            PATH=f"{self.bin}:{os.environ['PATH']}",
            LOG=str(self.log),
            HOME=str(self.root),
            BENCH_HOME=str(self.root / "bench"),
            PREFIX="bessemer-bench",
            PROJECT="fixture",
            OUT_DIR=str(self.root / "results"),
            TRANSPORT="ssh",
        )

    def command(self, name, body):
        target = self.bin / name
        target.write_text(
            '#!/bin/bash\nset -eu\nprintf "%s\\n" "$*" >> "$LOG"\n' + body
        )
        target.chmod(0o755)

    def script(self, name, *arguments):
        return subprocess.run(
            ["bash", str(REMOTE / name), *arguments],
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
        )

    def test_failed_gcp_setup_preserves_existing_resources(self):
        self.command(
            "gcloud",
            'case "$*" in *"instances create"*) exit 1;; esac',
        )
        self.assertNotEqual(self.script("gcp.sh", "all").returncode, 0)
        self.assertNotIn(" delete ", self.log.read_text())

    def test_partial_gcp_setup_deletes_only_its_own_server(self):
        self.command(
            "gcloud",
            """case "$*" in
            *"create bessemer-bench-server"*) for arg in "$@"; do
              case "$arg" in purpose=*,run=*) echo "${arg##*run=}" > "$HOME/run";; esac
            done;;
            *"create bessemer-bench-client"*) exit 1;;
            *"instances describe"*) cat "$HOME/run";;
            esac""",
        )
        self.assertNotEqual(self.script("gcp.sh", "all").returncode, 0)
        deletes = [
            line for line in self.log.read_text().splitlines() if " delete " in line
        ]
        self.assertEqual(len(deletes), 1)
        self.assertIn("delete bessemer-bench-server --zone", deletes[0])

    def test_explicit_down_preserves_a_reused_policy(self):
        owner = "a" * 32
        self.command(
            "gcloud",
            f"""case "$*" in
            *"instances list"*"name=bessemer-bench-server"*) printf 'bessemer-bench-server\tbessemer-bench\t%s\n' {owner};;
            *"instances list"*"name=bessemer-bench-client"*) printf 'bessemer-bench-client\tbessemer-bench\t%s\n' {owner};;
            *"instances describe"*) echo {owner};;
            *"resource-policies describe"*) echo existing-policy;;
            esac""",
        )
        result = self.script("gcp.sh", "down")
        self.assertEqual(result.returncode, 0, result.stderr)
        deletes = [
            line for line in self.log.read_text().splitlines() if " delete " in line
        ]
        self.assertEqual(len(deletes), 2)
        self.assertTrue(all("instances delete" in line for line in deletes))

    def test_explicit_down_reports_old_instances_without_ownership_labels(self):
        self.command("gcloud", "printf 'bessemer-bench-server\tbessemer-bench\n'")
        result = self.script("gcp.sh", "down")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot establish ownership", result.stderr)
        self.assertNotIn(" delete ", self.log.read_text())

    def test_explicit_down_can_retry_policy_deletion_after_both_vms_are_gone(self):
        owner = "a" * 32
        self.command(
            "gcloud",
            f"""case "$*" in
            *"resource-policies list"*) printf 'bessemer-bench-placement\tbessemer-bench-%s\n' {owner};;
            *"resource-policies describe"*) echo bessemer-bench-{owner};;
            esac""",
        )
        pending = self.script("gcp.sh", "down")
        self.assertNotEqual(pending.returncode, 0)
        self.assertIn(f"down {owner}", pending.stderr)
        self.assertNotIn(" delete ", self.log.read_text())

        wrong_owner = self.script("gcp.sh", "down", "b" * 32)
        self.assertNotEqual(wrong_owner.returncode, 0)
        self.assertNotIn(" delete ", self.log.read_text())

        retry = self.script("gcp.sh", "down", owner)
        self.assertEqual(retry.returncode, 0, retry.stderr)
        deletions = [
            line for line in self.log.read_text().splitlines() if " delete " in line
        ]
        self.assertEqual(len(deletions), 1)
        self.assertIn("resource-policies delete bessemer-bench-placement", deletions[0])

    def test_policy_only_retry_preserves_a_policy_whose_owner_changed(self):
        owner = "a" * 32
        replacement = "b" * 32
        self.command(
            "gcloud",
            f"""case "$*" in
            *"resource-policies list"*) printf 'bessemer-bench-placement\tbessemer-bench-%s\n' {owner};;
            *"resource-policies describe"*) echo bessemer-bench-{replacement};;
            esac""",
        )
        result = self.script("gcp.sh", "down", owner)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ownership changed", result.stderr)
        self.assertNotIn(" delete ", self.log.read_text())

    def test_empty_down_is_idempotent_and_reports_inventory_errors(self):
        for list_result in (0, 1):
            with self.subTest(list_result=list_result):
                self.command(
                    "gcloud",
                    f'case "$*" in *"resource-policies list"*) exit {list_result};; esac',
                )
                result = self.script("gcp.sh", "down")
                self.assertEqual(result.returncode, list_result)
                self.assertNotIn(" delete ", self.log.read_text())

    def test_runner_only_uses_its_own_remote_workspaces(self):
        self.command(
            "git", 'case "$*" in *--show-toplevel*) pwd;; *--short*) echo abc;; esac'
        )
        self.command("scp", ":")
        self.command(
            "ssh",
            """case "$*" in
            *"server mktemp"*) echo /tmp/bessemer.0123456789;;
            *"client mktemp"*) echo /tmp/bessemer.9876543210;;
            *"bootstrap.sh client"*) exit 2;;
            esac""",
        )
        result = self.script(
            "run_two_machines.sh", "server", "client", "127.0.0.1", self.env["OUT_DIR"]
        )
        self.assertNotEqual(result.returncode, 0)
        commands = self.log.read_text()
        self.assertNotIn("~/bessemer", commands)
        for host, suffix in (("server", "0123456789"), ("client", "9876543210")):
            workspace = "/tmp/bessemer." + suffix
            self.assertIn(f"{host}:{workspace}/source.tar.gz", commands)
            self.assertIn(f"rm -rf -- '{workspace}'", commands)

    def test_bootstrap_installs_only_the_wheel_it_just_built(self):
        bench = self.root / "bench"
        old = bench / "wheels"
        old.mkdir(parents=True)
        (old / "bessemer-old.whl").touch()
        venv = bench / "venv" / "bin"
        venv.mkdir(parents=True)
        for name in ("sudo", "cargo", "python3", "pip"):
            self.command(name, ":")
        self.command("maturin", 'touch "${!#}/bessemer-current.whl"')
        for name in ("pip", "maturin"):
            (venv / name).symlink_to(self.bin / name)
        result = self.script("bootstrap.sh", "server")
        self.assertEqual(result.returncode, 0, result.stderr)
        install = next(
            line
            for line in self.log.read_text().splitlines()
            if "--force-reinstall" in line
        )
        self.assertTrue(install.endswith("/bessemer-current.whl"), install)
        self.assertNotIn("bessemer-old", install)

    def test_failed_server_bootstrap_waits_for_client_before_cleanup(self):
        self.command(
            "git", 'case "$*" in *--show-toplevel*) pwd;; *--short*) echo abc;; esac'
        )
        self.command("scp", ":")
        self.command(
            "ssh",
            """case "$*" in
            *"server mktemp"*) echo /tmp/bessemer.0123456789;;
            *"client mktemp"*) echo /tmp/bessemer.9876543210;;
            *"bootstrap.sh server"*) exit 1;;
            *"bootstrap.sh client"*) sleep 0.25; echo client-finished >> "$LOG";;
            esac""",
        )
        result = self.script(
            "run_two_machines.sh", "server", "client", "127.0.0.1", self.env["OUT_DIR"]
        )
        self.assertNotEqual(result.returncode, 0)
        commands = self.log.read_text()
        self.assertIn("client-finished", commands)
        self.assertLess(commands.index("client-finished"), commands.index("rm -rf"))
