#!/usr/bin/env python3
"""MiniMax image API to OpenAI-compatible HTTP gateway (standard library only)."""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_BASE_URL = "https://api.minimax.cn"
DEFAULT_MODEL = "image-01"
KNOWN_MODELS = ("image-01", "image-01-live")

ASPECTS = [
    ("1:1", 1024, 1024), ("16:9", 1280, 720), ("4:3", 1152, 864),
    ("3:2", 1248, 832), ("2:3", 832, 1248), ("3:4", 864, 1152),
    ("9:16", 720, 1280), ("21:9", 1344, 576),
]

ERR_HTTP = {1002: 429, 1004: 401, 1008: 402, 1026: 400, 2013: 400, 2049: 401}

TRUTHY = ("1", "true", "yes", "on")


def _read(path):
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig") as f:
                return f.read().strip()
    except OSError:
        pass
    return ""


def load_key():
    env_key = (os.environ.get("MINIMAX_API_KEY") or "").strip()
    if env_key:
        return env_key, "MINIMAX_API_KEY"
    key_file = (os.environ.get("MINIMAX_KEY_FILE") or "").strip()
    if key_file:
        key = _read(key_file)
        if key:
            return key, "MINIMAX_KEY_FILE"
    return "", None


def base_url():
    raw = os.environ.get("MINIMAX_BASE_URL") or os.environ.get("MINIMAX_BASE") or DEFAULT_BASE_URL
    return raw.rstrip("/")


def default_model():
    return (os.environ.get("MINIMAX_DEFAULT_MODEL") or "").strip() or DEFAULT_MODEL


def allow_passthrough():
    return (os.environ.get("MINIMAX_ALLOW_MODEL_PASSTHROUGH") or "").strip().lower() in TRUTHY


def upstream_timeout():
    try:
        value = float(os.environ.get("UPSTREAM_TIMEOUT", "180"))
        return value if value > 0 else 180.0
    except ValueError:
        return 180.0


def _redact(text, key):
    if not text:
        return ""
    if key:
        return text.replace(key, "***")
    return text


def to_aspect(size, model="image-01"):
    if not size:
        return {"aspect_ratio": "1:1"}
    m = re.match(r"^\s*(\d+)\s*[xX*]\s*(\d+)\s*$", str(size))
    if not m:
        r = re.match(r"^\s*(\d+)\s*:\s*(\d+)\s*$", str(size))
        if r:
            want = "%s:%s" % (r.group(1), r.group(2))
            hit = next((a[0] for a in ASPECTS if a[0] == want), None)
            return {"aspect_ratio": hit or "1:1"}
        return {"aspect_ratio": "1:1"}
    w, h = int(m.group(1)), int(m.group(2))
    if model != "image-01-live" and 512 <= w <= 2048 and 512 <= h <= 2048 and w % 8 == 0 and h % 8 == 0:
        return {"width": w, "height": h}
    target = w / h
    best = min(ASPECTS, key=lambda a: abs(a[1] / a[2] - target))
    return {"aspect_ratio": best[0]}


def norm_model(model):
    raw = (model or "").strip() if isinstance(model, str) else ""
    m = raw.lower()
    if m in ("image-01-live", "minimax-image-01-live", "live"):
        return "image-01-live"
    if m == "image-01":
        return "image-01"
    if raw and allow_passthrough():
        return raw
    return default_model()


def as_data_url(value):
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    if v.startswith("data:image/") or v.startswith(("http://", "https://")):
        return v
    if os.path.isfile(v):
        try:
            ext = os.path.splitext(v)[1].lower().lstrip(".") or "png"
            mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp"}.get(ext, "png")
            with open(v, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            return "data:image/%s;base64,%s" % (mime, b64)
        except OSError:
            return None
    return None


def to_minimax(payload):
    raw_n = payload.get("n")
    if raw_n is None or raw_n == "":
        n = 1
    elif isinstance(raw_n, bool):
        raise ValueError("n must be an integer")
    else:
        try:
            n = int(raw_n)
        except (TypeError, ValueError):
            raise ValueError("n must be an integer") from None
    n = max(1, min(9, n))

    prompt = payload.get("prompt")
    body = {
        "model": norm_model(payload.get("model")),
        "prompt": prompt.strip() if isinstance(prompt, str) else prompt,
        "n": n,
        "response_format": "base64" if payload.get("response_format") == "b64_json" else "url",
    }
    body.update(to_aspect(payload.get("size"), body["model"]))
    for k in ("seed", "prompt_optimizer", "aigc_watermark", "style"):
        if payload.get(k) is not None:
            body[k] = payload[k]

    ref = payload.get("subject_reference")
    if not ref:
        for key in ("images", "reference_images", "image", "reference_image", "image_url"):
            val = payload.get(key)
            vals = val if isinstance(val, list) else [val]
            got = [u for u in (as_data_url(v) for v in vals) if u]
            if got:
                ref = [{"type": "character", "image_file": u} for u in got]
                break
    if ref:
        body["subject_reference"] = ref
    return body


def call_minimax(body, key, timeout=None):
    url = base_url() + "/v1/image_generation"
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    started = time.monotonic()
    timeout = upstream_timeout() if timeout is None else timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            snippet = _redact(raw[:300], key)
            return status, None, "Upstream HTTP %d: %s" % (status, snippet)
        elapsed = time.monotonic() - started
        sys.stderr.write("[%s] upstream POST /v1/image_generation -> HTTP %d (%.2fs)\n" % (
            time.strftime("%H:%M:%S"), status, elapsed))
        return status, data if isinstance(data, dict) else None, None
    except Exception as e:  # noqa: BLE001
        msg = _redact("%s: %s" % (e.__class__.__name__, e), key)
        return None, None, "Upstream connection failed: %s" % msg

    elapsed = time.monotonic() - started
    sys.stderr.write("[%s] upstream POST /v1/image_generation -> HTTP %d (%.2fs)\n" % (
        time.strftime("%H:%M:%S"), status, elapsed))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return status, None, "Upstream returned non-JSON response"
    if not isinstance(data, dict):
        return status, None, "Upstream returned non-object JSON response"
    return status, data, None


def to_openai(data, body):
    br = data.get("base_resp") or {}
    code = br.get("status_code", 0)
    if code != 0:
        try:
            http_code = int(ERR_HTTP.get(int(code), 400))
        except (TypeError, ValueError):
            http_code, code = 400, 400
        return http_code, {
            "error": {
                "message": br.get("status_msg") or "MiniMax error %s" % code,
                "type": "minimax_error",
                "code": code,
            }
        }

    d = data.get("data") or {}
    if not isinstance(d, dict):
        d = {}
    fmt = body.get("response_format", "url")
    if fmt in ("base64", "b64_json"):
        items = [{"b64_json": b} for b in (d.get("image_base64") or [])]
    else:
        items = [{"url": u} for u in (d.get("image_urls") or [])]

    meta = data.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    return 200, {
        "created": int(time.time()),
        "data": items,
        "model": body.get("model"),
        "minimax": {
            "id": data.get("id"),
            "success_count": meta.get("success_count"),
            "failed_count": meta.get("failed_count"),
        },
    }


def models_payload():
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {"id": "image-01", "object": "model", "created": now, "owned_by": "minimax"},
            {"id": "image-01-live", "object": "model", "created": now, "owned_by": "minimax"},
        ],
    }


class GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "minimax-image-gateway/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}, None
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}, "Request body is not valid UTF-8 JSON"
        if not isinstance(obj, dict):
            return {}, "Request body must be a JSON object"
        return obj, None

    def do_OPTIONS(self):
        self._send(204, {})

    def do_GET(self):
        try:
            path = self.path.split("?")[0].rstrip("/")
            if path in ("/v1/models", "/models"):
                return self._send(200, models_payload())
            if path in ("/health", "/"):
                key, src = load_key()
                return self._send(200, {
                    "ok": True,
                    "upstream": base_url(),
                    "key_loaded": bool(key),
                    "key_source": src,
                    "endpoints": [
                        "/v1/models", "/v1/images/generations", "/v1/images/edits",
                        "/minimax/raw", "/health",
                    ],
                })
            self._send(404, {"error": {"message": "Unknown path", "type": "not_found"}})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._send_safe_error(500, "Gateway internal error: %s" % e.__class__.__name__)

    def do_POST(self):
        try:
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            self._send_safe_error(500, "Gateway internal error: %s" % e.__class__.__name__)

    def _send_safe_error(self, code, message):
        try:
            self._send(code, {"error": {"message": message, "type": "gateway_error"}})
        except Exception:  # noqa: BLE001
            pass

    def _handle_post(self):
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/v1/images/generations", "/v1/images/edits", "/images/generations", "/minimax/raw"):
            return self._send(404, {"error": {"message": "Unknown path", "type": "not_found"}})

        payload, body_err = self._body()
        if body_err:
            return self._send(400, {"error": {"message": body_err, "type": "invalid_request_error"}})

        key, _src = load_key()
        if not key:
            return self._send(500, {"error": {
                "message": "MiniMax API key is not configured. Set MINIMAX_API_KEY or MINIMAX_KEY_FILE.",
                "type": "gateway_not_configured",
            }})

        if path == "/minimax/raw":
            body = payload
            if not body.get("model"):
                body = dict(body, model=default_model())
            if body.get("response_format") not in ("url", "base64", "b64_json"):
                body = dict(body, response_format="url")
        else:
            prompt = payload.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                return self._send(400, {"error": {
                    "message": "prompt must be a non-empty string",
                    "type": "invalid_request_error",
                }})
            try:
                body = to_minimax(payload)
            except ValueError as e:
                return self._send(400, {"error": {
                    "message": str(e),
                    "type": "invalid_request_error",
                }})

        up_status, data, err = call_minimax(body, key)
        if err:
            return self._send(502, {"error": {"message": err, "type": "upstream_error"}})

        code, out = to_openai(data, body)
        if "error" in out and isinstance(out["error"], dict):
            out["error"]["message"] = _redact(str(out["error"].get("message", "")), key)
        if up_status and up_status >= 400 and code == 200:
            up_err = data.get("error") if isinstance(data, dict) else None
            msg = None
            if isinstance(up_err, dict) and up_err.get("message"):
                msg = str(up_err["message"])
            elif up_err:
                msg = str(up_err)
            msg = msg or "Upstream returned HTTP %d" % up_status
            msg = _redact(msg, key)
            out = {"error": {"message": msg, "type": "upstream_error", "code": up_status}}
            return self._send(up_status, out)
        self._send(code, out)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="MiniMax image API to OpenAI-compatible gateway")
    parser.add_argument("--host", default=None, help="Bind host (default: HOST env or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: PORT env or 8787)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    host = args.host or os.environ.get("HOST") or "127.0.0.1"
    port = args.port if args.port is not None else int(os.environ.get("PORT", "8787"))

    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.stderr.write(
            "WARNING: Gateway has no caller authentication. Binding to %s risks "
            "unauthenticated public/network exposure; restrict access accordingly.\n" % host
        )
        sys.stderr.flush()

    key, src = load_key()
    print("MiniMax image -> OpenAI gateway")
    print("  Listen   : http://%s:%d/v1" % (host, port))
    print("  Upstream : %s" % base_url())
    print("  API key  : %s" % ("loaded from %s" % src if key else "NOT configured (set MINIMAX_API_KEY or MINIMAX_KEY_FILE)"))
    sys.stdout.flush()

    server = GatewayHTTPServer((host, port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
