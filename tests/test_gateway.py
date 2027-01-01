"""Offline unit tests for gateway.py using a local mock HTTP upstream."""

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GATEWAY_SCRIPT = REPO_ROOT / "gateway.py"
FAKE_KEY = "dummy-test-key"


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_request(method, url, body=None, timeout=5, raw_body=None):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    data = raw_body
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif raw_body is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, parsed.path + ("?" + parsed.query if parsed.query else ""), body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, raw, json.loads(raw.decode("utf-8")) if raw else {}
    finally:
        conn.close()


class MockUpstreamHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _reply(self, status, payload, raw=None):
        body = raw if raw is not None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        body = json.loads(raw.decode("utf-8")) if raw else {}
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "auth": self.headers.get("Authorization"),
            "body": body,
        })

        mode = self.server.mode
        n = int(body.get("n") or 1) if str(body.get("n") or "1").isdigit() else 1
        if mode == "ok_b64":
            self._reply(200, {
                "id": "mock-task-1",
                "data": {"image_base64": ["ZmFrZS1pbWFnZS0x", "ZmFrZS1pbWFnZS0y"][:max(1, min(n, 2))]},
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "metadata": {"success_count": 1, "failed_count": 0},
            })
        elif mode == "ok_url":
            self._reply(200, {
                "id": "mock-task-2",
                "data": {"image_urls": ["https://example.invalid/mock-image.png"]},
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "metadata": {"success_count": 1, "failed_count": 0},
            })
        elif mode == "http_400":
            self._reply(400, {
                "base_resp": {"status_code": 1026, "status_msg": "mock bad request"},
            })
        elif mode == "http_500_json":
            self._reply(500, {
                "error": {"message": "mock internal failure without base_resp"},
            })
        elif mode == "http_500_text":
            self._reply(500, None, raw=b"upstream crashed with non-json body")
        elif mode == "biz_error_401":
            self._reply(200, {
                "base_resp": {"status_code": 1004, "status_msg": "invalid api key upstream"},
            })
        else:
            self._reply(200, {
                "base_resp": {"status_code": 0, "status_msg": "success"},
                "data": {},
            })


class GatewayTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock_server = ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        cls.mock_server.daemon_threads = True
        cls.mock_server.mode = "ok_b64"
        cls.mock_server.requests = []
        cls.mock_thread = threading.Thread(target=cls.mock_server.serve_forever, daemon=True)
        cls.mock_thread.start()
        cls.upstream_url = "http://127.0.0.1:%d" % cls.mock_server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.mock_server.shutdown()
        cls.mock_server.server_close()
        cls.mock_thread.join(timeout=5)

    def setUp(self):
        self.mock_server.mode = "ok_b64"
        self.mock_server.requests.clear()
        self.procs = []
        self.tmpdirs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        for d in self.tmpdirs:
            d.cleanup()

    def start_gateway(self, extra_env=None, args=None, omit_key=False):
        port = free_port()
        tmp = tempfile.TemporaryDirectory()
        self.tmpdirs.append(tmp)
        log_path = Path(tmp.name) / "gateway.log"
        log_file = open(log_path, "wb")

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["MINIMAX_BASE_URL"] = self.upstream_url
        env["UPSTREAM_TIMEOUT"] = "3"
        env.pop("MINIMAX_KEY_FILE", None)
        env.pop("MINIMAX_DEFAULT_MODEL", None)
        env.pop("MINIMAX_ALLOW_MODEL_PASSTHROUGH", None)
        if omit_key:
            env.pop("MINIMAX_API_KEY", None)
        else:
            env["MINIMAX_API_KEY"] = FAKE_KEY
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v

        cmd = [sys.executable, "-B", str(GATEWAY_SCRIPT), "--port", str(port)]
        if args:
            cmd.extend(args)
        proc = subprocess.Popen(cmd, cwd=tmp.name, env=env, stdout=log_file, stderr=log_file)
        log_file.close()
        self.procs.append(proc)

        base = "http://127.0.0.1:%d" % port
        deadline = time.time() + 6
        while time.time() < deadline:
            if proc.poll() is not None:
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
                self.fail("Gateway exited early (%s):\n%s" % (proc.returncode, log_text))
            try:
                code, _, data = http_request("GET", base + "/health", timeout=1)
                if code == 200 and data.get("ok"):
                    return base, log_path
            except OSError:
                pass
            time.sleep(0.05)
        self.fail("Gateway did not become ready within timeout")
        return None

    def test_generation_b64_and_forwarded_fields(self):
        base, _ = self.start_gateway()
        code, _, resp = http_request("POST", base + "/v1/images/generations", body={
            "model": "image-01",
            "prompt": "  a small red circle  ",
            "n": 2,
            "size": "1024x1024",
            "response_format": "b64_json",
            "seed": 123,
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["model"], "image-01")
        self.assertEqual(len(resp["data"]), 2)
        self.assertEqual(resp["data"][0]["b64_json"], "ZmFrZS1pbWFnZS0x")
        self.assertIn("created", resp)

        self.assertEqual(len(self.mock_server.requests), 1)
        up = self.mock_server.requests[0]
        self.assertEqual(up["method"], "POST")
        self.assertEqual(up["path"], "/v1/image_generation")
        self.assertEqual(up["auth"], "Bearer " + FAKE_KEY)
        self.assertEqual(up["body"]["model"], "image-01")
        self.assertEqual(up["body"]["prompt"], "a small red circle")
        self.assertEqual(up["body"]["n"], 2)
        self.assertEqual(up["body"]["response_format"], "base64")
        self.assertEqual(up["body"]["width"], 1024)
        self.assertEqual(up["body"]["height"], 1024)
        self.assertEqual(up["body"]["seed"], 123)
        self.assertNotIn("size", up["body"])

    def test_generation_url_aspect_and_subject_reference(self):
        self.mock_server.mode = "ok_url"
        base, _ = self.start_gateway()
        code, _, resp = http_request("POST", base + "/v1/images/generations", body={
            "model": "image-01",
            "prompt": "a blue square",
            "size": "9:16",
            "image_url": "https://example.invalid/ref.png",
        })
        self.assertEqual(code, 200)
        self.assertEqual(resp["data"], [{"url": "https://example.invalid/mock-image.png"}])
        up_body = self.mock_server.requests[0]["body"]
        self.assertEqual(up_body["response_format"], "url")
        self.assertEqual(up_body["aspect_ratio"], "9:16")
        self.assertNotIn("width", up_body)
        self.assertEqual(up_body["subject_reference"], [
            {"type": "character", "image_file": "https://example.invalid/ref.png"}
        ])

    def test_model_mapping_rules_and_passthrough(self):
        base, _ = self.start_gateway()
        for client_model, expected in (
            ("gpt-image-1", "image-01"),
            ("unknown-model", "image-01"),
            ("live", "image-01-live"),
            ("MiniMax-Image-01-Live", "image-01-live"),
        ):
            code, _, _ = http_request("POST", base + "/v1/images/generations", body={
                "model": client_model, "prompt": "test", "size": "1024x1024",
            })
            self.assertEqual(code, 200)
            self.assertEqual(self.mock_server.requests[-1]["body"]["model"], expected)

        # image-01-live never sends width/height
        http_request("POST", base + "/v1/images/generations", body={
            "model": "image-01-live", "prompt": "test", "size": "1024x1024",
        })
        live_body = self.mock_server.requests[-1]["body"]
        self.assertEqual(live_body["model"], "image-01-live")
        self.assertIn("aspect_ratio", live_body)
        self.assertNotIn("width", live_body)

        # MINIMAX_DEFAULT_MODEL + CLI --port priority over PORT env
        env_port = str(free_port())
        base2, _ = self.start_gateway(
            extra_env={"MINIMAX_DEFAULT_MODEL": "image-01-live", "PORT": env_port},
        )
        http_request("POST", base2 + "/v1/images/generations", body={
            "model": "gpt-image-1", "prompt": "test",
        })
        self.assertEqual(self.mock_server.requests[-1]["body"]["model"], "image-01-live")

        # MINIMAX_ALLOW_MODEL_PASSTHROUGH=1
        base3, _ = self.start_gateway(extra_env={"MINIMAX_ALLOW_MODEL_PASSTHROUGH": "1"})
        http_request("POST", base3 + "/v1/images/generations", body={
            "model": "my-future-image-model", "prompt": "test",
        })
        self.assertEqual(self.mock_server.requests[-1]["body"]["model"], "my-future-image-model")

    def test_models_health_and_auth_not_required(self):
        base, _ = self.start_gateway()
        code, _, models = http_request("GET", base + "/v1/models")
        self.assertEqual(code, 200)
        self.assertEqual(models["object"], "list")
        ids = {m["id"] for m in models["data"]}
        self.assertEqual(ids, {"image-01", "image-01-live"})

        code, raw, health = http_request("GET", base + "/health")
        self.assertEqual(code, 200)
        self.assertTrue(health["key_loaded"])
        self.assertEqual(health["key_source"], "MINIMAX_API_KEY")
        self.assertNotIn(FAKE_KEY, raw.decode("utf-8"))

        code, _, _ = http_request("GET", base + "/nonexistent")
        self.assertEqual(code, 404)

    def test_upstream_errors_and_recovery(self):
        base, _ = self.start_gateway()
        for mode, expected_status in (
            ("http_400", 400),
            ("http_500_json", 500),
            ("http_500_text", 502),
            ("biz_error_401", 401),
        ):
            self.mock_server.mode = mode
            code, raw, body = http_request("POST", base + "/v1/images/generations", body={
                "model": "image-01", "prompt": "trigger error",
            })
            self.assertEqual(code, expected_status, "mode=%s" % mode)
            self.assertIsInstance(body.get("error"), dict)
            self.assertNotIn(FAKE_KEY, raw.decode("utf-8"))

        self.mock_server.mode = "ok_b64"
        code, _, resp = http_request("POST", base + "/v1/images/generations", body={
            "model": "image-01", "prompt": "after error", "response_format": "b64_json",
        })
        self.assertEqual(code, 200)
        self.assertTrue(resp["data"])

    def test_invalid_inputs_do_not_kill_server(self):
        base, _ = self.start_gateway()
        for bad_body in ({"model": "image-01"}, {"prompt": "   "}, {"prompt": 123}, {"prompt": "ok", "n": "abc"}):
            code, _, body = http_request("POST", base + "/v1/images/generations", body=bad_body)
            self.assertEqual(code, 400)
            self.assertEqual(body["error"]["type"], "invalid_request_error")

        code, _, body = http_request("POST", base + "/v1/images/generations", raw_body=b"{not json")
        self.assertEqual(code, 400)
        self.assertEqual(body["error"]["type"], "invalid_request_error")
        self.assertEqual(self.mock_server.requests, [])

        code, _, _ = http_request("POST", base + "/v1/images/generations", body={
            "prompt": "still alive",
        })
        self.assertEqual(code, 200)

    def test_missing_key_and_explicit_key_file(self):
        base, _ = self.start_gateway(omit_key=True)
        code, raw, body = http_request("POST", base + "/v1/images/generations", body={
            "prompt": "no key configured",
        })
        self.assertEqual(code, 500)
        self.assertEqual(body["error"]["type"], "gateway_not_configured")
        self.assertEqual(self.mock_server.requests, [])

        tmp = tempfile.TemporaryDirectory()
        self.tmpdirs.append(tmp)
        key_path = Path(tmp.name) / "key.txt"
        key_path.write_text("dummy-file-key\n", encoding="utf-8")
        base2, _ = self.start_gateway(omit_key=True, extra_env={"MINIMAX_KEY_FILE": str(key_path)})
        code, _, _ = http_request("POST", base2 + "/v1/images/generations", body={"prompt": "use file key"})
        self.assertEqual(code, 200)
        self.assertEqual(self.mock_server.requests[-1]["auth"], "Bearer dummy-file-key")

    def test_upstream_connection_refused_fast_error(self):
        closed_port = free_port()
        base, _ = self.start_gateway(extra_env={
            "MINIMAX_BASE_URL": "http://127.0.0.1:%d" % closed_port,
            "UPSTREAM_TIMEOUT": "2",
        })
        start = time.time()
        code, raw, body = http_request("POST", base + "/v1/images/generations", body={
            "prompt": "unreachable upstream",
        }, timeout=6)
        elapsed = time.time() - start
        self.assertEqual(code, 502)
        self.assertEqual(body["error"]["type"], "upstream_error")
        self.assertNotIn(FAKE_KEY, raw.decode("utf-8"))
        self.assertLess(elapsed, 4.0)


if __name__ == "__main__":
    unittest.main()
