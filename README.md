# MiniMax Image OpenAI Gateway

A small HTTP proxy that exposes the MiniMax image generation API (`POST /v1/image_generation`) through an OpenAI-compatible endpoint (`POST /v1/images/generations`). Any OpenAI-compatible client that supports a custom Base URL can call MiniMax image models through it.

The server uses **only the Python standard library** (`http.server`, `urllib.request`) and requires no third-party packages. Tests also use only the standard library.

## Supported endpoints

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/images/generations` | OpenAI-compatible image generation (primary endpoint) |
| `POST` | `/images/generations` | Alias of `/v1/images/generations` |
| `POST` | `/v1/images/edits` | Alias of `/v1/images/generations`; reference images are passed via image fields described below (MiniMax image-to-image / subject reference, not OpenAI multipart edits) |
| `POST` | `/minimax/raw` | Debug passthrough: body is sent directly to MiniMax `/v1/image_generation` (if `model` is omitted, the default model is filled in; `response_format` defaults to `url`) |
| `GET` | `/v1/models`, `/models` | Returns the list of MiniMax image model IDs (`image-01`, `image-01-live`) |
| `GET` | `/health`, `/` | Health check: reports `ok`, `upstream`, `key_loaded`, `key_source` (variable/file source label only, never key material or fingerprint) |
| `OPTIONS` | any | CORS preflight (HTTP 204) |

All non-`OPTIONS` responses are JSON. CORS headers allow any origin (`Access-Control-Allow-Origin: *`).

## Requirements and installation

- Python 3.10+ (CI runs on 3.10 and 3.12).
- No dependencies to install. `requirements.txt` documents this explicitly.

Clone or download the repository, then run `gateway.py` directly.

## Configuration

Environment variables (can also be set in a shell profile or process supervisor):

| Variable | Default | Description |
|---|---|---|
| `MINIMAX_API_KEY` | *(unset)* | MiniMax API key. Highest priority. |
| `MINIMAX_KEY_FILE` | *(unset)* | Path to a UTF-8 text file containing the API key. Used only when `MINIMAX_API_KEY` is empty. Only this explicit path is read — the gateway never reads a home-directory or script-directory key file implicitly. |
| `MINIMAX_BASE_URL` | `https://api.minimax.cn` | MiniMax upstream base URL (scheme and host). `MINIMAX_BASE` is also accepted as a fallback alias. |
| `MINIMAX_DEFAULT_MODEL` | `image-01` | Model sent upstream when the client's model name is not recognized and passthrough is off. |
| `MINIMAX_ALLOW_MODEL_PASSTHROUGH` | *(off)* | Set to `1` (or `true`/`yes`) to pass through unknown model names verbatim instead of replacing them with the default model. |
| `HOST` | `127.0.0.1` | Bind address. `--host` CLI flag takes precedence. |
| `PORT` | `8787` | Bind port. `--port` CLI flag takes precedence. |
| `UPSTREAM_TIMEOUT` | `180` | Upstream request timeout in seconds. |

Key lookup order is strictly `MINIMAX_API_KEY` → `MINIMAX_KEY_FILE`. If neither yields a key, startup prints a notice on the console, `/health` reports `key_loaded: false`, and generation requests return HTTP 500 with error type `gateway_not_configured`.

### Starting the server

Linux / macOS:

```sh
export MINIMAX_API_KEY="your-real-minimax-api-key"
python -B gateway.py --port 8787
```

Windows PowerShell:

```powershell
$env:MINIMAX_API_KEY = "your-real-minimax-api-key"
python -B gateway.py --port 8787
```

Or with a key file:

```sh
MINIMAX_KEY_FILE=/path/to/key.txt python -B gateway.py
```

## Client configuration

In an OpenAI-compatible client, set:

- **Base URL**: `http://127.0.0.1:8787/v1`
- **API Key**: any non-empty placeholder (the gateway does not check caller API keys; it uses its own configured MiniMax key)
- **Model**: `image-01` or `image-01-live` (other model names follow the mapping rules below)

Example with `curl`:

```sh
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"model":"image-01","prompt":"a lighthouse at dusk","size":"1024x1024","response_format":"b64_json"}'
```

## Request and response mapping

### Model mapping (`model`)

1. Whitelist and aliases (case-insensitive):
   - `image-01` (any case) → `image-01`
   - `image-01-live`, `minimax-image-01-live`, or `live` (any case) → `image-01-live`
2. Any other non-empty model name:
   - if `MINIMAX_ALLOW_MODEL_PASSTHROUGH` is enabled, sent upstream as-is;
   - otherwise replaced with `MINIMAX_DEFAULT_MODEL` (default `image-01`).
3. Missing or blank model → `MINIMAX_DEFAULT_MODEL`.

### Fields sent to MiniMax `/v1/image_generation`

| OpenAI input | MiniMax field | Rule |
|---|---|---|
| `prompt` | `prompt` | Trimmed; must be a non-empty string (otherwise HTTP 400 `invalid_request_error`) |
| `model` | `model` | Mapping rules above |
| `n` | `n` | Integer clamped to `1..9` (default `1`); non-integer values return HTTP 400 |
| `response_format` | `response_format` | `"b64_json"` → `"base64"`; anything else (including `"url"`) → `"url"` |
| `size` | `width`/`height` or `aspect_ratio` | See size rules below |
| `seed`, `prompt_optimizer`, `aigc_watermark`, `style` | same name | Passed through unchanged when present and not `null` |

`size` conversion (`to_aspect`):

- Missing or empty → `{"aspect_ratio": "1:1"}`.
- `WxH` (also accepts `W*H` or spaces, e.g. `1024x1024`):
  - if the resolved model is **not** `image-01-live` and both `w` and `h` are in `512..2048` and multiples of `8` → `{"width": w, "height": h}`;
  - otherwise → closest supported aspect ratio by width/height ratio: `1:1`, `16:9`, `4:3`, `3:2`, `2:3`, `3:4`, `9:16`, `21:9`.
- `W:H` ratio string (e.g. `9:16`): exact match in the supported list → that ratio; otherwise `1:1`. This exists because `image-01-live` only accepts `aspect_ratio`, not `width`/`height`.

Reference images (image-to-image / subject reference):

- If `subject_reference` is non-empty, it is passed through as-is (expected to already be in MiniMax format).
- Otherwise the gateway checks `images`, `reference_images`, `image`, `reference_image`, `image_url` (in that order; each may be a string or an array of strings). Each item can be:
  - a `data:image/...` URL (kept as-is),
  - an `http://` or `https://` URL (kept as-is),
  - a readable local file path (read from disk and base64-encoded into a `data:image/<mime>;base64,...` URL).
- Matched items become `subject_reference: [{"type": "character", "image_file": ...}, ...]`.

### Upstream response → OpenAI response

- MiniMax `data.image_urls` (when `response_format` is `url`) → `data: [{"url": "..."}]`.
- MiniMax `data.image_base64` (when `response_format` is `base64`/`b64_json`) → `data: [{"b64_json": "..."}]`. The gateway does not download URLs or decode base64 itself; it forwards the strings.
- Extra response fields: `created` (Unix timestamp), `model` (resolved upstream model), and a non-standard `minimax` object (`id`, `success_count`, `failed_count`) for diagnostics.

Error mapping:

- MiniMax `base_resp.status_code != 0` → JSON `{"error": {"message": ..., "type": "minimax_error", "code": ...}}` with HTTP status:

  | MiniMax code | HTTP status | Typical meaning |
  |---|---|---|
  | `1002` | 429 | Rate limit / QPS |
  | `1004` | 401 | Authentication failure |
  | `1008` | 402 | Insufficient balance |
  | `1026` | 400 | Sensitive / invalid content or parameter |
  | `2013` | 400 | Invalid parameter (e.g. `width`/`height` on `image-01-live`) |
  | `2049` | 401 | Invalid API key |
  | other non-zero | 400 | Fallback |

- Upstream returns HTTP 4xx/5xx without a non-zero `base_resp.status_code` → gateway returns the upstream HTTP status with an OpenAI-style `error` object (`type: "upstream_error"`).
- Upstream unreachable, times out, or returns non-JSON / non-object responses → HTTP 502 `{"error": {"message": ..., "type": "upstream_error"}}`. Upstream errors never crash the gateway; it keeps serving subsequent requests.
- Missing gateway key → HTTP 500 `gateway_not_configured`.
- Empty/invalid `prompt`, invalid `n`, or malformed JSON → HTTP 400 `invalid_request_error`.

## Security notes

- **Default bind is `127.0.0.1`** (loopback only). If you set `HOST` or `--host` to a non-loopback address such as `0.0.0.0`, the gateway prints a warning on stderr because it has no built-in caller authentication.
- **The gateway does not validate caller API keys.** Anyone who can reach the listening port can generate images using your configured MiniMax key (consuming your quota). Do not expose it directly to the public Internet; use firewall rules or an authenticated reverse proxy if remote access is needed.
- **Reference-image fields can read local files.** Passing a local filesystem path in `image` / `image_url` / `images` etc. causes the gateway process to read and upload that file to the MiniMax upstream. This is a further reason to keep the port restricted to trusted local users.
- **No implicit key files.** The gateway only reads keys from `MINIMAX_API_KEY` or the exact file named by `MINIMAX_KEY_FILE`.
- **Logs and error bodies.** The server logs request lines and upstream status/latency to stderr — never `Authorization` headers or image base64 bodies. API keys are redacted from upstream error messages before returning them to clients.
- CORS is open (`*`), which is convenient for local browser tools; keep the loopback bind unless you understand the exposure.

## Testing

```sh
PYTHONDONTWRITEBYTECODE=1 python -B -m unittest discover -s tests -v
```

On Windows PowerShell:

```powershell
$env:PYTHONDONTWRITEBYTECODE = "1"
python -B -m unittest discover -s tests -v
```

- Tests start a **local mock HTTP upstream** on `127.0.0.1` (ephemeral port) and launch real `gateway.py` subprocesses pointing `MINIMAX_BASE_URL` at it, using the fake key `"dummy-test-key"`.
- Tests make **no external network calls and consume no MiniMax API quota**.
- **Live end-to-end verification against the real MiniMax upstream has not been run for this packaged release**; behavior against the real API follows the upstream contract described in this README and may vary with upstream changes.

## Continuous integration

The GitHub Actions workflow is stored at `ci/test.yml` (Ubuntu latest, Python 3.10 and 3.12, running `python -B -m unittest discover -s tests`).

GitHub only discovers workflows inside `.github/workflows/`. After publishing to GitHub, copy it into place to enable CI:

```sh
mkdir -p .github/workflows
cp ci/test.yml .github/workflows/test.yml
```

## Disclaimer and license

This is an independent open-source tool. It is not affiliated with, endorsed by, or sponsored by MiniMax or OpenAI. All trademarks belong to their respective owners.

Licensed under the MIT License — see [LICENSE](LICENSE).

---

## Process Watchdog

`watchdog.py` is a standard-library-only supervisor for `gateway.py`. It probes `http://127.0.0.1:<port>/health` and, after a configurable number of consecutive failed checks, terminates leftover processes listening on that port and starts the gateway script again. It uses no third-party packages and opens no listening port of its own.

### How it works

- Probe: HTTP `GET http://127.0.0.1:<port>/health` with a timeout. A check passes only on HTTP `200`; non-200 responses, connection errors, and timeouts count as failures.
- State machine: the first check runs immediately, and later checks are spaced by `--interval` seconds. A passing check resets the consecutive-failure counter to `0`. Reaching `--fails` consecutive failures runs one cleanup and start cycle, then resets the counter to `0`.
- Cleanup: only processes **listening** on the target TCP port are selected, and the watchdog's own PID is always excluded. Non-listening connections (`ESTABLISHED`, `TIME_WAIT`, and so on) are ignored.
  - Windows: parses `netstat -ano` lines in state `LISTENING` and runs `taskkill /F /PID <pid>`.
  - POSIX (Linux, macOS, BSD): runs `lsof -nP -iTCP:<port> -sTCP:LISTEN -t` and sends `SIGTERM` via `os.kill`. `lsof` must be installed. If `lsof` is missing or exits with an unexpected status, the error is logged and the start step still runs.
- Start: runs `[sys.executable, script_path]` with the working directory set to the script directory and `PORT` in the child environment set to the watchdog port. Standard input/output/error are detached (`DEVNULL` by default; `start_gateway()` also accepts `log_path`). On Windows it passes `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` creation flags. The bundled `gateway.py` reads `PORT` from its environment, so it binds the same port the watchdog probes. Custom scripts passed with `--script` must also honor `PORT`.

### CLI flags and environment variables

Precedence: CLI flags > environment variables > built-in defaults.

| CLI flag | Environment variable | Default | Description |
|---|---|---|---|
| `--script PATH` | `WD_GATEWAY_SCRIPT` | `gateway.py` beside `watchdog.py` | Gateway script to start on restart |
| `--port PORT` | `GWPORT` | `8787` | Port to probe and clean up; passed to the child as `PORT` (the watchdog default does not read `PORT` itself) |
| `--interval SECONDS` | `WD_INTERVAL` | `60` | Seconds between checks (must be `> 0`) |
| `--fails N` | `WD_FAILS` | `3` | Consecutive failures before restart (must be `>= 1`) |
| `--timeout SECONDS` | `WD_TIMEOUT` | `4` | Health check timeout in seconds (must be `> 0`) |
| `--once` | *(none)* | off | Run one health check and exit |
| `-h`, `--help` | *(none)* | — | Print help and exit |

Values outside the allowed ranges exit with status code `2`.

### Usage

Foreground daemon (Ctrl+C to stop, logs to the console):

```sh
python -B watchdog.py
python -B watchdog.py --port 8787 --interval 60 --fails 3
```

Background daemon examples:

```sh
# Linux / macOS
nohup python -B watchdog.py --port 8787 --interval 60 --fails 3 > watchdog.log 2>&1 &
```

```powershell
# Windows PowerShell (hidden window)
Start-Process -WindowStyle Hidden -FilePath python -ArgumentList '-B','watchdog.py' -WorkingDirectory (Get-Location)
```

### `--once` for cron / Task Scheduler

`--once` runs a single health check and exits immediately. It never sleeps, loops, kills processes, or starts the gateway.

- Exit code `0`: the health endpoint returned HTTP `200`.
- Exit code `1`: the health endpoint failed (non-200, unreachable, timeout, or exception).

Cron example (runs every minute):

```cron
* * * * * cd /path/to/repo && /usr/bin/python3 -B watchdog.py --once >> watchdog-once.log 2>&1
```

Use `--once` when cron, Task Scheduler, systemd timers, or a monitoring system handles scheduling and restart policy. Use the long-running daemon mode when you want the watchdog itself to restart the gateway automatically.

### Safety boundaries and secret redaction

- **Use a dedicated port.** The watchdog kills processes listening on `--port` / `GWPORT`. Only point it at a port dedicated to this gateway, never a port shared with other applications. Port-to-PID lookup followed by termination also has a small inherent race window if listeners change in between.
- **Termination method.** Windows uses `taskkill /F` (forced). POSIX sends `SIGTERM` (graceful), not `SIGKILL`.
- **Log redaction.** Log messages and exception strings go through `redact()`, which replaces values of environment variables whose names contain `API_KEY`, `SECRET`, `TOKEN`, `PASSWORD`, or `PRIVATE_KEY` (length 4 or more) with `[REDACTED]`, and also masks `Bearer` tokens and `sk-` prefixed keys. Environment variable values are never printed. The gateway child inherits the environment normally, so `MINIMAX_API_KEY` still reaches `gateway.py`.
- **Offline tests.** `tests/test_watchdog.py` uses mocks for network, process lookup, kill, and start operations and is already covered by the existing CI command `python -B -m unittest discover -s tests`.
