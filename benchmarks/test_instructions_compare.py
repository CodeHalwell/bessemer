"""The performance gate must never zero another profiler's counters."""

import importlib.util
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

SPEC = importlib.util.spec_from_file_location(
    "instructions_compare", Path(__file__).parent / "profile/instructions_compare.py"
)
compare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(compare)


class InstructionsCompareTests(unittest.TestCase):
    def start_server(self, *args, stderr, **kwargs):
        stderr.write(b"INFO worker started pid=456\n")
        stderr.flush()
        self.server = Mock(pid=123)
        return self.server

    def test_startup_failure_survives_an_already_exited_process_group(self):
        server = Mock(pid=123)
        with (
            patch.object(compare.subprocess, "Popen", return_value=server),
            patch.object(
                compare,
                "wait_ready",
                side_effect=RuntimeError("server exited before ready"),
            ),
            patch.object(
                compare.os, "killpg", side_effect=ProcessLookupError
            ) as killpg,
            patch.object(compare.sys, "stderr", io.StringIO()),
            self.assertRaisesRegex(RuntimeError, "server exited before ready"),
        ):
            compare.measure("python", "json", "bessemer", 100, 10)
        killpg.assert_called_once_with(123, compare.signal.SIGTERM)
        server.wait.assert_called_once_with(60)

    def test_timeout_reaps_after_the_group_disappears_before_sigkill(self):
        server = Mock(pid=123)
        server.wait.side_effect = [
            compare.subprocess.TimeoutExpired("valgrind", 60),
            0,
        ]
        with patch.object(
            compare.os, "killpg", side_effect=[None, ProcessLookupError]
        ) as killpg:
            compare.stop_server(server)
        self.assertEqual(
            killpg.call_args_list,
            [call(123, compare.signal.SIGTERM), call(123, compare.signal.SIGKILL)],
        )
        self.assertEqual(server.wait.call_args_list, [call(60), call()])

    def test_measure_uses_one_private_prefix_for_worker_zero_and_dump(self):
        commands = []

        def control(*args):
            commands.append(args)
            prefix = args[0].removeprefix("--vgdb-prefix=")
            if args[-1] == "dump":
                directory = Path(prefix).parent
                (directory / "callgrind.out.456.1").write_text("summary: 123000\n")
                (directory / "callgrind.out.123.1").write_text("summary: 200000\n")

        with (
            patch.object(
                compare.subprocess, "Popen", side_effect=self.start_server
            ) as popen,
            patch.object(compare, "wait_ready"),
            patch.object(compare, "drive"),
            patch.object(compare, "callgrind_control", side_effect=control),
            patch.object(compare.os, "killpg"),
            patch.object(compare.time, "sleep"),
        ):
            self.assertEqual(
                compare.measure("python", "json", "bessemer", 100, 10), 1230
            )
        self.assertEqual(
            [args[1:] for args in commands], [("456", "zero"), ("456", "dump")]
        )
        self.assertEqual(commands[0][0], commands[1][0])
        self.assertTrue(commands[0][0].startswith("--vgdb-prefix="))
        self.assertIn(commands[0][0], popen.call_args.args[0])
        command = popen.call_args.args[0]
        self.assertEqual(
            command[command.index("--startup-timeout") + 1],
            str(compare.STARTUP_TIMEOUT),
        )

    def test_failed_zero_or_dump_aborts_and_stops_the_server(self):
        def control(command, **kwargs):
            self.assertEqual(command[0], "vgdb")
            self.assertIn("--pid=456", command)
            code = 1 if failure in command else 0
            result = subprocess.CompletedProcess(command, code)
            if kwargs.get("check"):
                result.check_returncode()
            return result

        for failure in ("zero", "dump"):
            with (
                self.subTest(failure=failure),
                patch.object(
                    compare.subprocess, "Popen", side_effect=self.start_server
                ),
                patch.object(compare, "wait_ready"),
                patch.object(compare, "drive") as drive,
                patch.object(compare, "stop_server") as stop,
                patch.object(compare.subprocess, "run", side_effect=control),
                patch.object(compare.sys, "stderr", io.StringIO()),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    compare.measure("python", "json", "asyncio", 100, 10)
                self.assertEqual(drive.call_count, 1 if failure == "zero" else 2)
                stop.assert_called_once_with(self.server)

    def test_missing_ambiguous_or_incomplete_worker_dump_is_rejected(self):
        with tempfile.TemporaryDirectory() as output:
            directory = Path(output)
            log = directory / "server.log"
            log.write_text("worker started pid=456\n")
            (directory / "callgrind.out.123.1").write_text("summary: 200000\n")
            (directory / "callgrind.out.456").write_text("summary: 300000\n")
            with self.assertRaisesRegex(RuntimeError, "one numbered dump"):
                compare.worker_instructions(directory)
            worker = directory / "callgrind.out.456.1"
            worker.write_text("summary:\n")
            with self.assertRaisesRegex(RuntimeError, "invalid instruction count"):
                compare.worker_instructions(directory)
            worker.write_text("summary: 123000\n")
            (directory / "callgrind.out.456.2").write_text("summary: 600000\n")
            with self.assertRaisesRegex(RuntimeError, "one numbered dump"):
                compare.worker_instructions(directory)
            log.write_text("worker started pid=456\nworker started pid=789\n")
            with self.assertRaisesRegex(RuntimeError, "one worker"):
                compare.worker_instructions(directory)
