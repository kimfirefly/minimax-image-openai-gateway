# MiniMax Image OpenAI Gateway（中文说明）

这是一个轻量级本地 HTTP 协议转换网关：把 MiniMax 图像生成接口（`POST /v1/image_generation`）包装成 OpenAI 兼容接口（`POST /v1/images/generations`），让支持自定义 `Base URL` 的 OpenAI 客户端可以直接调用 MiniMax 生图模型。

服务端**只用 Python 标准库**（`http.server`、`urllib.request`），零第三方依赖；测试同样只用标准库。

## 支持的端点

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/v1/images/generations` | 主接口，OpenAI 兼容生图 |
| `POST` | `/images/generations` | 上一个路径的别名 |
| `POST` | `/v1/images/edits` | 与 `/v1/images/generations` 同一处理逻辑；通过下文的参考图字段走 MiniMax 图生图/主体参考（不是 OpenAI multipart 文件上传接口） |
| `POST` | `/minimax/raw` | 调试用直通：请求体直接发给 MiniMax `/v1/image_generation`（缺 `model` 时补默认模型，`response_format` 缺省补 `url`） |
| `GET` | `/v1/models`、`/models` | 返回模型列表：`image-01`、`image-01-live` |
| `GET` | `/health`、`/` | 健康检查：返回 `ok`、`upstream`、`key_loaded`、`key_source`（只显示来源标签如 `MINIMAX_API_KEY`，绝不返回密钥或密钥指纹） |
| `OPTIONS` | 任意路径 | CORS 预检（HTTP 204） |

除 `OPTIONS` 外均返回 JSON。响应带 `Access-Control-Allow-Origin: *`。

## 环境与安装

- 建议 Python 3.10 及以上（CI 测试 3.10、3.12）。
- 无需安装依赖包；`requirements.txt` 中也注明了纯标准库。

克隆或下载本仓库后直接运行 `gateway.py`。

## 环境变量与启动参数

| 环境变量 / 参数 | 默认值 | 说明 |
|---|---|---|
| `MINIMAX_API_KEY` | 未设置 | MiniMax API 密钥，优先级最高 |
| `MINIMAX_KEY_FILE` | 未设置 | 存放密钥的 UTF-8 文本文件路径；仅当 `MINIMAX_API_KEY` 为空时读取。**只认这两个显式来源**，不会隐式读取家目录或脚本同目录的残留密钥文件 |
| `MINIMAX_BASE_URL` | `https://api.minimax.cn` | MiniMax 上游基础地址；兼容旧别名 `MINIMAX_BASE` |
| `MINIMAX_DEFAULT_MODEL` | `image-01` | 客户端模型名不在白名单且未开启透传时使用的默认模型 |
| `MINIMAX_ALLOW_MODEL_PASSTHROUGH` | 关闭 | 设为 `1`（或 `true`/`yes`）时，未知模型名原样透传给上游 |
| `HOST` | `127.0.0.1` | 监听地址；CLI `--host` 优先于环境变量 |
| `PORT` | `8787` | 监听端口；CLI `--port` 优先于环境变量 |
| `UPSTREAM_TIMEOUT` | `180` | 调用上游的超时时间（秒） |

### 启动示例

Linux / macOS：

```sh
export MINIMAX_API_KEY="你的真实MiniMax密钥"
python -B gateway.py --port 8787
```

Windows PowerShell：

```powershell
$env:MINIMAX_API_KEY = "你的真实MiniMax密钥"
python -B gateway.py --port 8787
```

使用密钥文件：

```sh
MINIMAX_KEY_FILE=/path/to/key.txt python -B gateway.py
```

启动时若未找到密钥，控制台会提示；此时 `/health` 的 `key_loaded` 为 `false`，生图请求会返回 HTTP 500、类型为 `gateway_not_configured` 的 JSON，不会读取其它默认路径。

## 客户端配置

在支持自定义 OpenAI 接口地址的客户端里填：

- **Base URL**：`http://127.0.0.1:8787/v1`
- **API Key**：随便填一个非空占位字符串即可（网关自身不校验调用方的 Key，它使用自己配置的 MiniMax 真密钥去请求上游）
- **模型名**：建议填 `image-01` 或 `image-01-live`；填其它名字的映射规则见下文

`curl` 示例：

```sh
curl -s http://127.0.0.1:8787/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"model":"image-01","prompt":"黄昏中的灯塔","size":"1024x1024","response_format":"b64_json"}'
```

## 请求与响应转换规则

### 模型映射

1. 白名单与别名（大小写不敏感）：
   - `image-01` → `image-01`
   - `image-01-live`、`minimax-image-01-live`、`live` → `image-01-live`
2. 其它非空模型名：
   - 若 `MINIMAX_ALLOW_MODEL_PASSTHROUGH=1`：原样透传；
   - 否则替换为 `MINIMAX_DEFAULT_MODEL`（默认 `image-01`）。
3. 未传或空白模型名 → `MINIMAX_DEFAULT_MODEL`。

### 发往 MiniMax 的请求字段

| OpenAI 输入 | MiniMax 字段 | 规则 |
|---|---|---|
| `prompt` | `prompt` | 去掉首尾空白；必须为非空字符串，否则返回 HTTP 400 `invalid_request_error` |
| `model` | `model` | 按上面的映射规则 |
| `n` | `n` | 转整数并限制在 `1..9`（缺省 `1`）；非整数返回 HTTP 400 |
| `response_format` | `response_format` | `"b64_json"` → `"base64"`；其它值（含 `"url"` 或未传）→ `"url"` |
| `size` | `width`/`height` 或 `aspect_ratio` | 见下方尺寸规则 |
| `seed`、`prompt_optimizer`、`aigc_watermark`、`style` | 同名字段 | 存在且非 `null` 时原样透传 |

`size` 映射规则：

- 空或未传 → `{"aspect_ratio": "1:1"}`。
- `WxH` 格式（兼容 `W*H` 和空格，如 `1024x1024`）：
  - 解析后的模型**不是** `image-01-live`，且宽、高都在 `512..2048` 之间且为 `8` 的倍数 → `{"width": w, "height": h}`；
  - 否则按宽高比最接近的官方画幅给 `aspect_ratio`：`1:1`、`16:9`、`4:3`、`3:2`、`2:3`、`3:4`、`9:16`、`21:9`。
- `W:H` 比例字符串（如 `9:16`）：命中上述官方比例则使用该比例，否则 `1:1`。（因为 `image-01-live` 只接受 `aspect_ratio`，传宽高会被上游报 2013 参数错误。）

参考图（图生图 / 主体参考）：

- 若 `subject_reference` 非空，原样透传（调用方需自己保证是 MiniMax 格式）。
- 否则依次检查 `images`、`reference_images`、`image`、`reference_image`、`image_url`（字符串或字符串数组）。每个元素支持：
  - `data:image/...`（原样保留）；
  - `http://` 或 `https://` URL（原样保留）；
  - 本地可读文件路径（网关读取文件并 base64 编码成 `data:image/<mime>;base64,...`）。
- 收集到的地址转成 `subject_reference: [{"type": "character", "image_file": ...}, ...]`。

### 上游响应 → OpenAI 响应

- `response_format` 为 `url` 时：上游 `data.image_urls` → `data: [{"url": "..."}]`。
- `response_format` 为 `base64` 时：上游 `data.image_base64` → `data: [{"b64_json": "..."}]`。网关本身不下载图片 URL、也不解码 base64，只转发字符串。
- 附加字段：`created`（当前 Unix 时间戳）、`model`（实际发往上游的模型名）、非标准诊断字段 `minimax`（含 `id`、`success_count`、`failed_count`，客户端一般会忽略）。

错误映射：

- MiniMax `base_resp.status_code != 0` → 返回 `{"error": {"message": ..., "type": "minimax_error", "code": ...}}`，HTTP 状态码映射：

  | MiniMax 错误码 | HTTP 状态码 |
  |---|---|
  | `1002` | 429 |
  | `1004` | 401 |
  | `1008` | 402 |
  | `1026` | 400 |
  | `2013` | 400 |
  | `2049` | 401 |
  | 其它非零码 | 400 |

- 上游返回 HTTP 4xx/5xx，但响应体没有非零 `base_resp.status_code` → 网关返回上游的 HTTP 状态码和 OpenAI 风格 `error` JSON（`type: "upstream_error"`）。
- 上游连不上、超时、或返回非 JSON / 非对象 JSON → HTTP 502 `{"error": {"message": ..., "type": "upstream_error"}}`。上游异常不会导致网关进程退出，后续请求照常处理。
- 网关未配置密钥 → HTTP 500 `gateway_not_configured`。
- `prompt` 为空或类型不对、`n` 非整数、请求体不是合法 JSON → HTTP 400 `invalid_request_error`。

## 安全注意事项

- **默认只监听 `127.0.0.1` 本机回环。** 如果把 `HOST` 或 `--host` 改成 `0.0.0.0` 等非回环地址，启动时会在 stderr 打印未鉴权暴露风险警告。
- **网关不校验调用方 API Key。** 任何能访问该端口的人都能用你配置的 MiniMax 密钥生图、消耗你的额度。**请勿直接暴露公网**；确需远程访问时请用防火墙或带鉴权的反向代理保护。
- **参考图字段能读取服务器本地文件。** 在 `image` / `image_url` / `images` 等字段传本地文件路径会让网关读取并上传该文件到上游。这也是必须限制端口只给可信本机用户使用的另一个原因。
- **无隐式读盘取密钥。** 只从 `MINIMAX_API_KEY` 或 `MINIMAX_KEY_FILE` 指定的文件读取密钥。
- **日志与错误体不含密钥。** 日志只打印请求行、上游状态码与耗时，不打印 `Authorization` 请求头，也不打印完整图片 base64；返回给客户端的上游错误信息会把密钥替换为 `***`。
- CORS 为开放配置（`*`），方便本地网页工具调用；在非本机场景请自行加反向代理限制。

## 测试

Linux / macOS：

```sh
PYTHONDONTWRITEBYTECODE=1 python -B -m unittest discover -s tests -v
```

Windows PowerShell：

```powershell
$env:PYTHONDONTWRITEBYTECODE = "1"
python -B -m unittest discover -s tests -v
```

- 测试在 `127.0.0.1` 上启动**本地 mock HTTP 上游**（系统分配空闲端口），并启动真实的 `gateway.py` 子进程把 `MINIMAX_BASE_URL` 指向 mock，密钥用假串 `"dummy-test-key"`。
- 测试**不访问任何外网地址，也不消耗 MiniMax API 额度**。
- **本次打包未针对真实 MiniMax 上游做端到端联调验证**；对真实接口的表现以 MiniMax 官方实际返回为准。

## CI 说明

GitHub Actions 工作流文件放在 `ci/test.yml`（Ubuntu 最新环境，Python 3.10 / 3.12，执行 `python -B -m unittest discover -s tests`）。

GitHub 只会识别 `.github/workflows/` 下的工作流。推送到 GitHub 后，执行以下命令即可启用 CI：

```sh
mkdir -p .github/workflows
cp ci/test.yml .github/workflows/test.yml
```

## 声明与许可证

本项目为独立开源工具，与 MiniMax 或 OpenAI 均无隶属、官方认可或赞助关系。相关商标归各自所有者所有。

采用 MIT 许可证，详见 [LICENSE](LICENSE)。

---

## 进程守护（watchdog.py）

`watchdog.py` 是为 `gateway.py` 配套的纯标准库守护进程。它周期性探测 `http://127.0.0.1:<端口>/health`；当连续探活失败达到阈值时，清理仍在监听该端口的残留进程并重新拉起网关脚本。它不依赖第三方库，自身也不监听任何端口。

### 工作原理

- **探活**：向 `http://127.0.0.1:<port>/health` 发送带超时的 HTTP `GET`。只有返回 HTTP `200` 才算健康；非 200、连接拒绝、超时或抛异常都计为失败。
- **计数与状态机**：启动后立即做第 1 次探测，之后每次间隔 `--interval` 秒。任意一次成功都会把连续失败计数清零；连续失败达到 `--fails` 次时执行一次「清理监听进程 + 启动网关」，随后计数重置为 `0` 并重新累计。
- **清理逻辑**：只选中正在监听目标 TCP 端口的进程，并且始终排除 watchdog 自身的进程号。非监听状态的连接（如 `ESTABLISHED`、`TIME_WAIT`）一律忽略。
  - Windows：解析 `netstat -ano` 输出中状态为 `LISTENING` 的行，执行 `taskkill` 强制结束对应 PID。
  - POSIX（Linux、macOS、BSD）：执行 `lsof -nP` 加监听过滤参数查找监听 PID，再用 `os.kill` 发送 `SIGTERM`。机器上需要安装 `lsof`；若 `lsof` 缺失或退出码异常，错误会写入日志（已脱敏），随后的启动步骤仍会执行。
- **启动子进程**：执行命令列表 `[sys.executable, script_path]`，即当前 Python 解释器加脚本路径，不依赖 `pyw` 或固定启动器。子进程工作目录为脚本所在目录，环境变量 `PORT` 被设为 watchdog 端口；标准输入输出默认重定向到空设备（Python API 调用 `start_gateway` 时可传 `log_path` 指定日志文件）。Windows 下子进程带有 `DETACHED_PROCESS`、`CREATE_NEW_PROCESS_GROUP`、`CREATE_NO_WINDOW` 标志。仓内 `gateway.py` 会读取 `PORT` 环境变量，因此绑定端口与探活端口一致；用 `--script` 指定其他脚本时，该脚本也需要支持读取 `PORT`。

### 命令行参数与环境变量

优先级：CLI 参数高于环境变量，环境变量高于默认值。

| CLI 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--script PATH` | `WD_GATEWAY_SCRIPT` | `watchdog.py` 同目录的 `gateway.py` | 重启时启动的网关脚本路径 |
| `--port PORT` | `GWPORT` | `8787` | 探活和清理的目标端口；同时作为 `PORT` 传给子进程（watchdog 默认值不读 `PORT` 环境变量） |
| `--interval SECONDS` | `WD_INTERVAL` | `60` | 探活间隔秒数（须大于 0） |
| `--fails N` | `WD_FAILS` | `3` | 触发重启的连续失败次数（须不小于 1） |
| `--timeout SECONDS` | `WD_TIMEOUT` | `4` | 单次探活超时秒数（须大于 0） |
| `--once` | 无 | 关闭 | 只做一次探活并退出 |
| `-h`、`--help` | 无 | — | 打印帮助并退出 |

端口不在 `1..65535` 或数值参数不满足上述范围时，程序以退出码 `2` 退出。

### 使用方式

前台常驻（按 Ctrl+C 停止，日志打印到控制台）：

```sh
python -B watchdog.py
python -B watchdog.py --port 8787 --interval 60 --fails 3
```

后台常驻示例：

```sh
# Linux / macOS
nohup python -B watchdog.py --port 8787 --interval 60 --fails 3 > watchdog.log 2>&1 &
```

```powershell
# Windows PowerShell（隐藏窗口运行）
Start-Process -WindowStyle Hidden -FilePath python -ArgumentList '-B','watchdog.py' -WorkingDirectory (Get-Location)
```

### 用于 cron / 计划任务的 `--once` 模式

`--once` 只执行一次健康检查并立即退出，不睡眠、不循环、不杀进程、不启动网关。

- 退出码 `0`：健康检查返回 HTTP `200`。
- 退出码 `1`：健康检查失败（非 200、连不上、超时或异常）。

cron 示例（每分钟一次，由外部调度器决定告警或处理策略）：

```cron
* * * * * cd /path/to/repo && /usr/bin/python3 -B watchdog.py --once >> watchdog-once.log 2>&1
```

如果希望由 cron、Windows 任务计划程序或监控系统接管调度与告警，使用 `--once`；如果希望由守护进程自动完成清理和重启，使用常驻模式。

### 安全边界与日志脱敏

- **端口必须专用。** 守护进程会结束占用 `--port` / `GWPORT` 监听端口的进程，请务必确认该端口只给本网关使用，不要指向共享端口或其他业务端口。先查 PID 再结束进程之间也存在极短的端口变化时间窗口。
- **结束方式差异。** Windows 使用 `taskkill /F` 强制结束；POSIX 发送 `SIGTERM` 优雅终止信号，不发送 `SIGKILL`。
- **不输出密钥明文。** 日志与异常文本都会经过 `redact()` 处理：环境变量名含 `API_KEY`、`SECRET`、`TOKEN`、`PASSWORD`、`PRIVATE_KEY` 且值长度不少于 4 个字符的值会被替换为 `[REDACTED]`，同时也会遮蔽 `Bearer` 令牌和 `sk-` 开头的密钥串。watchdog 从不打印环境变量的值；子进程正常继承环境变量，因此 `MINIMAX_API_KEY` 仍能正常传给 `gateway.py`。
- **离线单测。** `tests/test_watchdog.py` 对网络、进程查询、杀进程和启动全部使用 mock，现有 CI 命令 `python -B -m unittest discover -s tests` 会自动运行它。
