"""Offline unit tests for watchdog.py (all kill, start, and network calls mocked)."""

import io
import os
import signal
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import watchdog  # noqa: E402

FAKE_KEY = "sk-fakeminimax987654abcdef"


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class QuietTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(watchdog, "logger", mock.MagicMock())
        patcher.start()
        self.addCleanup(patcher.stop)


class CliAndConfigTests(QuietTestCase):
    def test_defaults(self):
        args = watchdog.parse_args([], env={})
        self.assertEqual(args.port, 8787)
        self.assertEqual(args.interval, 60.0)
        self.assertEqual(args.fails, 3)
        self.assertFalse(args.once)
        self.assertEqual(Path(args.script).name, "gateway.py")
        cfg = watchdog.config_from_args(args)
        self.assertEqual(cfg.url, "http://127.0.0.1:8787/health")

    def test_env_overrides_defaults(self):
        env = {
            "GWPORT": "9101",
            "WD_INTERVAL": "15",
            "WD_FAILS": "5",
            "WD_GATEWAY_SCRIPT": "other_gateway.py",
        }
        args = watchdog.parse_args([], env=env)
        self.assertEqual(args.port, 9101)
        self.assertEqual(args.interval, 15.0)
        self.assertEqual(args.fails, 5)
        self.assertEqual(args.script, "other_gateway.py")

    def test_cli_overrides_env(self):
        env = {"GWPORT": "9101", "WD_INTERVAL": "15", "WD_FAILS": "5"}
        args = watchdog.parse_args(
            ["--port", "9202", "--interval", "2.5", "--fails", "4", "--script", "cli.py", "--once"],
            env=env,
        )
        self.assertEqual(args.port, 9202)
        self.assertEqual(args.interval, 2.5)
        self.assertEqual(args.fails, 4)
        self.assertEqual(args.script, "cli.py")
        self.assertTrue(args.once)

    def test_invalid_values_rejected(self):
        for argv in (["--port", "0"], ["--fails", "0"], ["--interval", "0"], ["--timeout", "-1"]):
            with self.subTest(argv=argv):
                with mock.patch("sys.stderr", new=io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        watchdog.parse_args(argv, env={})
                self.assertEqual(ctx.exception.code, 2)


class HealthCheckTests(QuietTestCase):
    def test_200_returns_true_and_forwards_timeout(self):
        with mock.patch.object(watchdog.urllib.request, "urlopen", return_value=FakeResponse(200)) as m_open:
            self.assertTrue(watchdog.health_check("http://127.0.0.1:8787/health", timeout=7.5))
            m_open.assert_called_once_with("http://127.0.0.1:8787/health", timeout=7.5)

    def test_non_200_returns_false(self):
        for status in (201, 301, 500, 503):
            with self.subTest(status=status):
                with mock.patch.object(watchdog.urllib.request, "urlopen", return_value=FakeResponse(status)):
                    self.assertFalse(watchdog.health_check("http://127.0.0.1:8787/health", timeout=1))

    def test_url_error_timeout_and_http_error_return_false(self):
        url = "http://127.0.0.1:8787/health"
        http_err = urllib.error.HTTPError(url, 503, "Service Unavailable", hdrs=None, fp=io.BytesIO(b""))
        for exc in (urllib.error.URLError("refused"), TimeoutError("timed out"), http_err, OSError("reset")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(watchdog.urllib.request, "urlopen", side_effect=exc):
                    self.assertFalse(watchdog.health_check(url, timeout=2))

    def test_health_check_exception_log_redacted(self):
        fake_logger = mock.MagicMock()
        with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": FAKE_KEY}, clear=False):
            with mock.patch.object(watchdog, "logger", fake_logger):
                with mock.patch.object(watchdog.urllib.request, "urlopen", side_effect=RuntimeError("bad " + FAKE_KEY)):
                    self.assertFalse(watchdog.health_check("http://127.0.0.1:8787/health"))
        logged = " ".join(str(c) for c in fake_logger.debug.call_args_list)
        self.assertIn(watchdog.REDACTED, logged)
        self.assertNotIn(FAKE_KEY, logged)


class ProcessCleanupTests(QuietTestCase):
    NETSTAT = "\n".join([
        "Active Connections",
        "  Proto  Local Address          Foreign Address        State           PID",
        "  TCP    127.0.0.1:8787         0.0.0.0:0              LISTENING       1111",
        "  TCP    0.0.0.0:8787           0.0.0.0:0              LISTENING       2222",
        "  TCP    [::1]:8787             [::]:0                 LISTENING       2222",
        "  TCP    127.0.0.1:8788         0.0.0.0:0              LISTENING       3333",
        "  TCP    127.0.0.1:54321        127.0.0.1:8787         TIME_WAIT       4444",
        "  TCP    127.0.0.1:54322        127.0.0.1:8787         ESTABLISHED     5555",
        "  TCP    127.0.0.1:8787         0.0.0.0:0              LISTENING       4242",
        "  UDP    127.0.0.1:8787         *:*                                    6666",
        "  malformed line",
    ])

    def test_windows_netstat_parsing_filters_port_state_and_self(self):
        fake_run = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=self.NETSTAT))
        with mock.patch.object(sys, "platform", "win32"), mock.patch("os.getpid", return_value=4242):
            pids = watchdog.find_listener_pids(8787, run_fn=fake_run)
        self.assertEqual(pids, [1111, 2222])
        self.assertEqual(fake_run.call_args.args[0], ["netstat", "-ano"])

    def test_windows_kill_uses_taskkill_and_never_self(self):
        fake_run = mock.Mock(side_effect=[
            SimpleNamespace(returncode=0, stdout=self.NETSTAT),
            SimpleNamespace(returncode=0, stdout=""),
            SimpleNamespace(returncode=0, stdout=""),
        ])
        with mock.patch.object(sys, "platform", "win32"), mock.patch("os.getpid", return_value=4242):
            with mock.patch.object(watchdog.os, "kill") as mock_os_kill:
                killed = watchdog.find_and_kill_listeners(8787, run_fn=fake_run)
        self.assertEqual(killed, [1111, 2222])
        mock_os_kill.assert_not_called()
        taskkill_cmds = [c.args[0] for c in fake_run.call_args_list[1:]]
        self.assertEqual(taskkill_cmds, [
            ["taskkill", "/F", "/PID", "1111"],
            ["taskkill", "/F", "/PID", "2222"],
        ])

    def test_windows_terminate_skips_zero_negative_and_self(self):
        fake_run = mock.Mock()
        with mock.patch.object(sys, "platform", "win32"), mock.patch("os.getpid", return_value=4242):
            self.assertEqual(watchdog.terminate_pids([0, -1, 4242], run_fn=fake_run), [])
        fake_run.assert_not_called()

    def test_posix_lsof_parsing_and_os_kill(self):
        fake_run = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout="2222\n3333\n4242\nbad\n"))
        os_kill = mock.Mock()
        with mock.patch.object(sys, "platform", "linux"), mock.patch("os.getpid", return_value=4242):
            pids = watchdog.find_listener_pids(8787, run_fn=fake_run)
            killed = watchdog.find_and_kill_listeners(8787, run_fn=mock.Mock(
                return_value=SimpleNamespace(returncode=0, stdout="2222\n3333\n")
            ), os_kill=os_kill)
        self.assertEqual(pids, [2222, 3333])
        self.assertEqual(killed, [2222, 3333])
        lsof_cmd = fake_run.call_args.args[0]
        self.assertEqual(lsof_cmd[0], "lsof")
        self.assertIn("-sTCP:LISTEN", lsof_cmd)
        self.assertIn("-iTCP:8787", lsof_cmd)
        self.assertEqual(os_kill.call_args_list, [mock.call(2222, signal.SIGTERM), mock.call(3333, signal.SIGTERM)])

    def test_posix_lsof_no_match_and_failure_modes(self):
        with mock.patch.object(sys, "platform", "darwin"), mock.patch("os.getpid", return_value=4242):
            self.assertEqual(watchdog.find_listener_pids(8787, run_fn=lambda cmd: SimpleNamespace(returncode=1, stdout="")), [])
            self.assertEqual(watchdog.find_listener_pids(8787, run_fn=lambda cmd: SimpleNamespace(returncode=0, stdout="4242\n")), [])
            with self.assertRaises(RuntimeError):
                watchdog.find_listener_pids(8787, run_fn=lambda cmd: SimpleNamespace(returncode=2, stdout=""))
            def missing_lsof(cmd):
                raise FileNotFoundError("lsof not found")
            with self.assertRaises(RuntimeError):
                watchdog.find_listener_pids(8787, run_fn=missing_lsof)

    def test_posix_missing_process_is_not_fatal(self):
        os_kill = mock.Mock(side_effect=[ProcessLookupError("gone"), PermissionError("denied")])
        with mock.patch.object(sys, "platform", "linux"), mock.patch("os.getpid", return_value=4242):
            with mock.patch.object(watchdog, "logger", mock.MagicMock()):
                killed = watchdog.terminate_pids([1111, 2222], os_kill=os_kill)
        self.assertEqual(killed, [])


class StateMachineTests(QuietTestCase):
    def make_cfg(self, **kw):
        base = dict(port=8787, interval=0.01, fails=3, script="dummy_gateway.py")
        base.update(kw)
        return watchdog.WatchdogConfig(**base)

    def run_seq(self, seq, **cfg_kw):
        cfg = self.make_cfg(**cfg_kw)
        check = mock.Mock(side_effect=seq)
        kill = mock.Mock(return_value=[])
        start = mock.Mock()
        sleep = mock.Mock()
        summary = watchdog.watchdog_loop(
            cfg, sleep_fn=sleep, check_fn=check, kill_fn=kill, start_fn=start, max_cycles=len(seq)
        )
        return summary, check, kill, start, sleep

    def test_below_threshold_does_not_restart(self):
        summary, check, kill, start, sleep = self.run_seq([False, False], fails=3)
        self.assertEqual(kill.call_count, 0)
        self.assertEqual(start.call_count, 0)
        self.assertEqual(summary["consecutive_failures"], 2)
        self.assertEqual(summary["restarts"], 0)
        self.assertEqual(sleep.call_count, 1)
        sleep.assert_called_with(0.01)

    def test_threshold_triggers_exactly_one_restart_and_resets_counter(self):
        summary, _, kill, start, _ = self.run_seq([False, False, False, False], fails=3)
        self.assertEqual(kill.call_count, 1)
        self.assertEqual(start.call_count, 1)
        self.assertEqual(summary["restarts"], 1)
        self.assertEqual(summary["consecutive_failures"], 1)
        _, _, k3, s3, _ = self.run_seq([False, False, False], fails=3)
        self.assertEqual((k3.call_count, s3.call_count), (1, 1))

    def test_repeated_cycles_trigger_repeated_restarts(self):
        summary, _, kill, start, _ = self.run_seq([False] * 6, fails=2)
        self.assertEqual(kill.call_count, 3)
        self.assertEqual(start.call_count, 3)
        self.assertEqual(summary["restarts"], 3)

    def test_recovery_resets_failure_counter(self):
        summary, _, kill, start, _ = self.run_seq([False, False, True, False, False], fails=3)
        self.assertEqual(kill.call_count, 0)
        self.assertEqual(start.call_count, 0)
        self.assertEqual(summary["consecutive_failures"], 2)
        summary2, _, kill2, start2, _ = self.run_seq([False, False, True, False, False, False], fails=3)
        self.assertEqual(kill2.call_count, 1)
        self.assertEqual(start2.call_count, 1)
        self.assertEqual(summary2["restarts"], 1)

    def test_zero_max_cycles_does_nothing(self):
        summary = watchdog.watchdog_loop(self.make_cfg(), check_fn=mock.Mock(), max_cycles=0)
        self.assertEqual(summary["cycles"], 0)

    def test_check_exception_and_kill_exception_still_attempt_start(self):
        cfg = self.make_cfg(fails=1)
        kill = mock.Mock(side_effect=RuntimeError("netstat boom"))
        start = mock.Mock(return_value="ok")
        check = mock.Mock(side_effect=[RuntimeError("probe boom"), True])
        with mock.patch.object(watchdog, "logger", mock.MagicMock()):
            summary = watchdog.watchdog_loop(cfg, sleep_fn=mock.Mock(), check_fn=check, kill_fn=kill, start_fn=start, max_cycles=2)
        self.assertEqual(kill.call_count, 1)
        self.assertEqual(start.call_count, 1)
        self.assertTrue(summary["healthy"])

    def test_redaction_of_secrets_in_loop_errors(self):
        cfg = self.make_cfg(fails=1)
        fake_logger = mock.MagicMock()
        with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": FAKE_KEY}, clear=False):
            with mock.patch.object(watchdog, "logger", fake_logger):
                watchdog.watchdog_loop(
                    cfg,
                    sleep_fn=mock.Mock(),
                    check_fn=mock.Mock(side_effect=RuntimeError("probe " + FAKE_KEY)),
                    kill_fn=mock.Mock(side_effect=RuntimeError("kill " + FAKE_KEY)),
                    start_fn=mock.Mock(side_effect=OSError("start " + FAKE_KEY)),
                    max_cycles=1,
                )
        rendered = " ".join(" ".join(str(a) for a in c.args) for c in fake_logger.method_calls if c.args)
        self.assertIn(watchdog.REDACTED, rendered)
        self.assertNotIn(FAKE_KEY, rendered)

    def test_default_check_fn_uses_config_timeout_and_restart_helper_order(self):
        cfg = self.make_cfg(timeout=1.25)
        with mock.patch.object(watchdog, "health_check", return_value=True) as m_health:
            watchdog.watchdog_loop(cfg, sleep_fn=mock.Mock(), max_cycles=1)
        m_health.assert_called_once_with("http://127.0.0.1:8787/health", timeout=1.25)

        events = []
        def fake_kill(port):
            events.append(("kill", port))
            return [123]
        def fake_start(script, port):
            events.append(("start", script, port))
            return "proc"
        killed, proc = watchdog.restart_gateway("g.py", port=9999, kill_fn=fake_kill, start_fn=fake_start)
        self.assertEqual((killed, proc), ([123], "proc"))
        self.assertEqual(events, [("kill", 9999), ("start", "g.py", 9999)])


class StartAndOnceTests(QuietTestCase):
    def test_start_gateway_command_env_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "gateway_copy.py"
            script.write_text("print('ok')\n", encoding="utf-8")
            fake_popen = mock.Mock(return_value=SimpleNamespace(pid=4321))
            expected_script = os.path.abspath(str(script))

            with mock.patch.object(sys, "platform", "win32"):
                proc = watchdog.start_gateway(str(script), port=9123, popen=fake_popen)
            self.assertEqual(proc.pid, 4321)
            args, kwargs = fake_popen.call_args
            self.assertEqual(args[0], [sys.executable, expected_script])
            self.assertEqual(len(args[0]), 2)
            self.assertEqual(kwargs["env"]["PORT"], "9123")
            self.assertNotEqual(kwargs["creationflags"], 0)

            fake_popen.reset_mock()
            with mock.patch.object(sys, "platform", "linux"):
                watchdog.start_gateway(str(script), port=9123, popen=fake_popen)
            _, kwargs = fake_popen.call_args
            self.assertEqual(kwargs["creationflags"], 0)
            self.assertTrue(kwargs["start_new_session"])

    def test_start_gateway_missing_script_raises_without_spawning(self):
        fake_popen = mock.Mock()
        missing = str(REPO_ROOT / "does_not_exist_12345.py")
        with self.assertRaises(FileNotFoundError):
            watchdog.start_gateway(missing, popen=fake_popen)
        fake_popen.assert_not_called()

    def test_once_healthy_returns_zero_without_side_effects(self):
        with mock.patch.object(watchdog, "health_check", return_value=True) as m_h:
            with mock.patch.object(watchdog, "find_and_kill_listeners") as m_k:
                with mock.patch.object(watchdog, "start_gateway") as m_s:
                    with mock.patch.object(watchdog, "watchdog_loop") as m_loop:
                        code = watchdog.main(["--once", "--port", "8899"])
        self.assertEqual(code, 0)
        m_h.assert_called_once_with("http://127.0.0.1:8899/health", timeout=4.0)
        m_k.assert_not_called()
        m_s.assert_not_called()
        m_loop.assert_not_called()

    def test_once_unhealthy_or_raising_returns_one(self):
        with mock.patch.object(watchdog, "health_check", return_value=False):
            self.assertEqual(watchdog.main(["--once"]), 1)
        with mock.patch.dict(os.environ, {"MINIMAX_API_KEY": FAKE_KEY}, clear=False):
            with mock.patch.object(watchdog, "health_check", side_effect=RuntimeError("probe " + FAKE_KEY)):
                with mock.patch.object(watchdog, "logger", mock.MagicMock()) as m_log:
                    self.assertEqual(watchdog.main(["--once"]), 1)
                rendered = " ".join(str(c) for c in m_log.method_calls)
                self.assertNotIn(FAKE_KEY, rendered)
                self.assertIn(watchdog.REDACTED, rendered)
        self.assertNotIn(FAKE_KEY, watchdog.redact("Authorization: Bearer " + FAKE_KEY, env={}))
        self.assertIn(watchdog.REDACTED, watchdog.redact("key=" + FAKE_KEY, env={}))

    def test_cli_help_subprocess_offline(self):
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        res = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "watchdog.py"), "--help"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(res.returncode, 0)
        for flag in ("--script", "--port", "--interval", "--fails", "--once"):
            self.assertIn(flag, res.stdout)


if __name__ == "__main__":
    unittest.main()
