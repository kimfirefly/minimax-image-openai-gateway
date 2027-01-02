#!/usr/bin/env python3
"""Process watchdog for gateway.py (Python standard library only).

Periodically probes the gateway health endpoint on 127.0.0.1. After a
configurable number of consecutive failed probes, it terminates processes
still listening on the gateway port and starts the gateway script again.

Usage:
    python -B watchdog.py
    python -B watchdog.py --once
    python -B watchdog.py --script path/to/gateway.py --port 8787 --interval 60 --fails 3

Exit codes:
    0  daemon loop finished (max_cycles reached) or --once probe was healthy
    1  --once probe was unhealthy (no kill or start is performed in --once mode)
    2  invalid command-line arguments
"""

import argparse
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PORT = 8787
DEFAULT_INTERVAL = 60.0
DEFAULT_FAILS = 3
DEFAULT_TIMEOUT = 4.0

SECRET_NAMES = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PRIVATE_KEY")
REDACTED = "[REDACTED]"

logger = logging.getLogger("watchdog")


def sensitive_values(env=None, extra=()):
    source = os.environ if env is None else env
    values = set()
    for name, value in source.items():
        if not isinstance(value, str) or len(value) < 4:
            continue
        upper = name.upper()
        if any(part in upper for part in SECRET_NAMES):
            values.add(value)
    for value in extra:
        if value:
            values.add(str(value))
    return sorted(values, key=len, reverse=True)


BEARER_RE = re.compile(r"(?i)(bearer\s+)[^\s,;\"']+")
SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")


def redact(text, env=None, extra=()):
    result = str(text)
    for secret in sensitive_values(env=env, extra=extra):
        result = result.replace(secret, REDACTED)
    result = BEARER_RE.sub(lambda m: m.group(1) + REDACTED, result)
    return SK_KEY_RE.sub(REDACTED, result)


@dataclass
class WatchdogConfig:
    port: int = DEFAULT_PORT
    interval: float = DEFAULT_INTERVAL
    fails: int = DEFAULT_FAILS
    script: str = os.path.join(HERE, "gateway.py")
    timeout: float = DEFAULT_TIMEOUT

    @property
    def url(self):
        return "http://127.0.0.1:%d/health" % self.port


def build_parser(env=None):
    source = os.environ if env is None else env
    default_script = source.get("WD_GATEWAY_SCRIPT") or os.path.join(HERE, "gateway.py")
    parser = argparse.ArgumentParser(
        description="Watchdog for gateway.py: restart the gateway after consecutive health check failures."
    )
    parser.add_argument(
        "--script",
        default=str(default_script),
        help="Gateway script path (env WD_GATEWAY_SCRIPT; default: gateway.py next to watchdog.py)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=str(source.get("GWPORT") or DEFAULT_PORT),
        help="Gateway port to probe and clean up (env GWPORT; default: 8787)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=str(source.get("WD_INTERVAL") or int(DEFAULT_INTERVAL)),
        help="Seconds between health checks (env WD_INTERVAL; default: 60)",
    )
    parser.add_argument(
        "--fails",
        type=int,
        default=str(source.get("WD_FAILS") or DEFAULT_FAILS),
        help="Consecutive failures before restarting (env WD_FAILS; default: 3)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=str(source.get("WD_TIMEOUT") or DEFAULT_TIMEOUT),
        help="Per-request health check timeout in seconds (env WD_TIMEOUT; default: 4)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one health check and exit: 0 if healthy, 1 if unhealthy; never kills or starts processes",
    )
    return parser


def parse_args(argv=None, env=None):
    parser = build_parser(env=env)
    args = parser.parse_args(argv)
    if args.port < 1 or args.port > 65535:
        parser.error("--port must be between 1 and 65535")
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")
    if args.fails < 1:
        parser.error("--fails must be at least 1")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    return args


def config_from_args(args):
    return WatchdogConfig(
        port=args.port,
        interval=args.interval,
        fails=args.fails,
        script=args.script,
        timeout=args.timeout,
    )


def health_check(url, timeout=DEFAULT_TIMEOUT):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            return status == 200
    except Exception as exc:
        logger.debug(redact("health check error: %s" % exc))
        return False


def run_command(cmd, run_fn=None):
    if run_fn is not None:
        return run_fn(cmd)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=15,
        errors="replace",
        check=False,
    )


def find_listener_pids(port, platform=None, run_fn=None):
    plat = sys.platform if platform is None else platform
    me = os.getpid()
    pids = set()
    if plat == "win32":
        proc = run_command(["netstat", "-ano"], run_fn=run_fn)
        for line in (proc.stdout or "").splitlines():
            parts = line.split()
            if len(parts) < 5 or parts[0].upper() != "TCP":
                continue
            if parts[3].upper() != "LISTENING":
                continue
            try:
                local_port = int(parts[1].rsplit(":", 1)[1])
                pid = int(parts[4])
            except (IndexError, ValueError):
                continue
            if local_port == int(port) and pid > 0 and pid != me:
                pids.add(pid)
    else:
        try:
            proc = run_command(
                ["lsof", "-nP", "-iTCP:%d" % int(port), "-sTCP:LISTEN", "-t"],
                run_fn=run_fn,
            )
        except OSError as exc:
            raise RuntimeError("lsof is required to list listeners on this platform: %s" % exc) from exc
        if proc.returncode not in (0, 1):
            raise RuntimeError("lsof exited with status %s" % proc.returncode)
        for token in (proc.stdout or "").split():
            try:
                pid = int(token)
            except ValueError:
                continue
            if pid > 0 and pid != me:
                pids.add(pid)
    return sorted(pids)


def terminate_pids(pids, platform=None, run_fn=None, os_kill=None):
    plat = sys.platform if platform is None else platform
    do_kill = os.kill if os_kill is None else os_kill
    me = os.getpid()
    killed = []
    for pid in sorted({int(p) for p in pids}):
        if pid <= 0 or pid == me:
            continue
        if plat == "win32":
            try:
                res = run_command(["taskkill", "/F", "/PID", str(pid)], run_fn=run_fn)
            except Exception as exc:
                logger.warning(redact("taskkill failed for pid %d: %s" % (pid, exc)))
                continue
            if res.returncode == 0:
                killed.append(pid)
        else:
            try:
                do_kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue
            except OSError as exc:
                logger.warning(redact("could not signal pid %d: %s" % (pid, exc)))
                continue
            killed.append(pid)
    return killed


def find_and_kill_listeners(port, platform=None, run_fn=None, os_kill=None):
    pids = find_listener_pids(port, platform=platform, run_fn=run_fn)
    return terminate_pids(pids, platform=platform, run_fn=run_fn, os_kill=os_kill)


def start_gateway(script_path, port=DEFAULT_PORT, log_path=None, popen=None):
    script = os.path.abspath(str(script_path))
    if not os.path.isfile(script):
        raise FileNotFoundError("gateway script not found: %s" % script)
    spawn = subprocess.Popen if popen is None else popen
    env = dict(os.environ)
    env["PORT"] = str(int(port))
    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    out_handle = None
    out_target = subprocess.DEVNULL
    try:
        if log_path:
            out_handle = open(log_path, "ab")
            out_target = out_handle
        kwargs = dict(
            cwd=os.path.dirname(script),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_target,
            stderr=subprocess.STDOUT,
            close_fds=True,
            creationflags=creationflags,
        )
        if sys.platform != "win32":
            kwargs["start_new_session"] = True
        return spawn([sys.executable, script], **kwargs)
    finally:
        if out_handle is not None:
            out_handle.close()


def restart_gateway(script_path, port=DEFAULT_PORT, kill_fn=None, start_fn=None):
    do_kill = find_and_kill_listeners if kill_fn is None else kill_fn
    do_start = start_gateway if start_fn is None else start_fn
    killed = do_kill(port)
    proc = do_start(script_path, port)
    return killed, proc


def watchdog_loop(config, sleep_fn=None, check_fn=None, kill_fn=None, start_fn=None, max_cycles=None):
    do_sleep = time.sleep if sleep_fn is None else sleep_fn
    if check_fn is None:
        check = lambda url: health_check(url, timeout=config.timeout)
    else:
        check = check_fn
    do_kill = find_and_kill_listeners if kill_fn is None else kill_fn
    do_start = start_gateway if start_fn is None else start_fn

    failures = 0
    restarts = 0
    cycles = 0
    last_ok = None
    logger.info(
        "watchdog started: url=%s interval=%ss fails=%s script=%s",
        config.url, config.interval, config.fails, config.script,
    )
    while max_cycles is None or cycles < max_cycles:
        if cycles > 0:
            do_sleep(config.interval)
        cycles += 1
        try:
            ok = bool(check(config.url))
        except Exception as exc:
            logger.warning(redact("health check raised an error: %s" % exc))
            ok = False
        last_ok = ok
        if ok:
            if failures:
                logger.info("recovered after %d consecutive failures" % failures)
            failures = 0
            continue

        failures += 1
        logger.warning("health check failed (%d/%d)" % (failures, config.fails))
        if failures >= config.fails:
            logger.warning("failure threshold reached; restarting gateway on port %d" % config.port)
            try:
                do_kill(config.port)
            except Exception as exc:
                logger.error(redact("listener cleanup failed: %s" % exc))
            try:
                do_start(config.script, config.port)
                restarts += 1
            except Exception as exc:
                logger.error(redact("gateway start failed: %s" % exc))
            failures = 0

    return {
        "cycles": cycles,
        "consecutive_failures": failures,
        "restarts": restarts,
        "healthy": bool(last_ok),
    }


def main(argv=None):
    args = parse_args(argv)
    config = config_from_args(args)
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        stream = sys.stdout if sys.stdout is not None else sys.stderr
        if stream is not None:
            handler = logging.StreamHandler(stream)
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
        else:
            logger.addHandler(logging.NullHandler())
    logger.propagate = False

    if args.once:
        try:
            ok = health_check(config.url, timeout=config.timeout)
        except Exception as exc:
            logger.warning("health check error: %s" % redact(exc))
            ok = False
        if ok:
            logger.info("healthy: %s" % config.url)
            return 0
        logger.warning("unhealthy: %s" % config.url)
        return 1

    try:
        watchdog_loop(config)
    except KeyboardInterrupt:
        logger.info("watchdog stopped by keyboard interrupt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
