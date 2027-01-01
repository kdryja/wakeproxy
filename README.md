<p align="center"><img src="wakeproxy/static/logo.svg" alt="wakeproxy logo" width="112"></p>

<h1 align="center">wakeproxy</h1>

<p align="center">Wakes a machine when something needs it, and shuts it down when nothing does.</p>

<p align="center">
  <a href="https://github.com/kdryja/wakeproxy/releases/latest"><img src="https://img.shields.io/github/v/release/kdryja/wakeproxy" alt="latest release"></a>
  <a href="https://github.com/kdryja/wakeproxy/actions/workflows/tests.yml"><img src="https://github.com/kdryja/wakeproxy/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="https://github.com/kdryja/wakeproxy/pkgs/container/wakeproxy"><img src="https://github.com/kdryja/wakeproxy/actions/workflows/image.yml/badge.svg" alt="image"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#quick-start-docker">Quick Start</a> ·
  <a href="#how-it-works">How It Works</a> ·
  <a href="#configuration">Configuration</a> ·
  <a href="#built-in-plugins">Plugins</a> ·
  <a href="#the-hold-api">Hold API</a> ·
  <a href="#home-assistant-and-mqtt">Home Assistant &amp; MQTT</a> ·
  <a href="#security">Security</a> ·
  <a href="#writing-a-plugin">Writing a Plugin</a> ·
  <a href="CHANGELOG.md">Changelog</a>
</p>

![The status page: what keeps the machine on, its services and sources, and a week of history](docs/screenshot.png)

Built for a GPU desktop or compute node that serves models (Ollama, LocalAI, Whisper, ComfyUI…) and media jobs (Tdarr) to a homelab, while staying off when idle. Clients talk to **wakeproxy** instead of the machine:

- **Work-triggered reverse proxy (HTTP, streaming & WebSockets):** Real work requests (chat completions, transcriptions, image generation) wake the machine if it is off, wait until the service is ready, stream responses back as they arrive, and keep the machine awake until finished.
- **Zero-wake probes:** Health checks and model-list polls never wake the machine — while it is off they receive a configurable stand-in response (e.g. the cached `/v1/models` or `/api/tags` list from when it was last up).
- **Hostname routes, browser wake page & floating widget:** Serve full web UIs like ComfyUI on their own hostname with an interactive **Wake** splash page while offline and an optional draggable countdown badge (`+30 min` / `+1 h`, active-tab presence).
- **Wake sources & Hold API:** Watch external queues (**Tdarr**, **ComfyUI** with idle model unloading) and active desktop logins (**Windows session**), or hold the machine on from any backup/training script via a simple HTTP API.
- **Home Assistant & MQTT discovery:** Exposes machine state, shutdown countdown, active holds, service health, and wake/shutdown/timer controls to Home Assistant automatically.
- **Safe idle shutdown & status dashboard:** Shuts down `idle_minutes` after the last hold ends (never shutting down a machine it didn't wake, and holding off while someone is actively signed in), with a live status page, manual timer controls, and SQLite history.

---

## Quick start (Docker)

Multi-arch images (`linux/amd64`, `linux/arm64`) are published to GHCR: `ghcr.io/kdryja/wakeproxy:latest` (latest release), `:1` or `:1.7` (major/minor track), and `:main` (latest commit).

### Docker Compose (recommended)

Grab [`compose.example.yaml`](compose.example.yaml) and [`config.example.yaml`](config.example.yaml):

```bash
curl -fsSLO https://raw.githubusercontent.com/kdryja/wakeproxy/main/compose.example.yaml
curl -fsSLO https://raw.githubusercontent.com/kdryja/wakeproxy/main/config.example.yaml
mv compose.example.yaml compose.yaml
mv config.example.yaml config.yaml   # edit for your machine, routes, and secrets
docker compose up -d
```

### Docker CLI

```bash
curl -fsSLO https://raw.githubusercontent.com/kdryja/wakeproxy/main/config.example.yaml
mv config.example.yaml config.yaml   # then edit it
docker run -d --name wakeproxy -p 8009:8009 -p 8010:8010 \
  -v "$PWD/config.yaml:/config/config.yaml:ro" \
  -v "$PWD/data:/data" \
  -v "$PWD/secrets:/secrets:ro" \
  ghcr.io/kdryja/wakeproxy:latest
```

Validate a config without starting anything:

```bash
docker run --rm -v "$PWD/config.yaml:/config/config.yaml:ro" ghcr.io/kdryja/wakeproxy:latest \
  python -m wakeproxy --check
```

Or build locally from a clone: `docker build -t wakeproxy .`

Point clients at `http://<wakeproxy>:8009` instead of the machine — for example, an OpenAI-compatible client uses `http://wakeproxy:8009/v1`, and a second service on a prefix uses `http://wakeproxy:8009/whisper`. The status dashboard listens on port `8010`.

---

## How it works

Everything that needs the machine takes a **hold**:

| Source of the hold | Held while |
|---|---|
| A request through the proxy that does work | The request runs (including streamed responses) |
| A WebSocket through the proxy, on a route with `work.websockets: true` | The connection is open |
| Browser widget presence (`browser.widget: true`) | Tab is visible with mouse/keyboard activity (`presence_minutes`, default 3) |
| A wake source plugin (e.g. `tdarr`, `comfyui`) | The source reports active/queued work |
| `windows_session` | Someone is signed in with the screen unlocked (up to `max_hours`) |
| The HTTP hold API (`/_wakeproxy/hold/<name>`) | The requested duration, or until released via `DELETE` |

The machine stays on while any hold is active. `idle_minutes` after the last hold ends, wakeproxy shuts it down — **only** if wakeproxy woke it (or a timer was explicitly set on the status page / Home Assistant). Taking a hold while the machine is off wakes it first.

Waking, shutting down, up-checks, and wake sources are all plugins configured in one YAML file.

---

## Configuration

One YAML file — [`config.example.yaml`](config.example.yaml) documents every setting and its default. `${NAME}` (and `${NAME:-default}`) expands from environment variables so secrets never live in the config file. Invalid settings fail fast at startup with the exact location, e.g. `config.sources[0] (tdarr): missing 1 required keyword-only argument: 'node'`.

### `machine`

Configures `name`, `idle_minutes` (default `10`), `wake_timeout` (default `180` s), and three plugin hooks:
- `wake`: how to power the machine on.
- `shutdown`: how to power it off.
- `up_check`: one or more checks; the machine counts as up when any answers.

**Wake retries:** A single WoL magic packet can be dropped, which would otherwise stall until `wake_timeout`. When a wake plugin is safe to repeat (`repeat_safe`, true by default for `wol` and `homeassistant` calling `wake_on_lan.send_magic_packet`), wakeproxy sends `wake_packets` (default `3`) at startup 2 s apart, then resends one every `wake_resend` seconds (default `30`) until the machine answers. Non-idempotent wake plugins (smart plugs, scripts, webhooks) default to `1` and `0` (no repeats) unless overridden.

### `routes`

Services on the machine, matched by path prefix (stripped before forwarding) or hostname. Responses stream back as they arrive with upstream headers and status codes preserved (including redirects, `Set-Cookie`, and exact URL-encoded paths/queries). Each route supports:

- `upstream` & `health`: target base URL and health check path (default `/`).
- `hosts` *(optional)*: hostnames served at their full path (unchanged) for web apps using absolute paths. Point your reverse proxy at wakeproxy for that hostname. *(If adding `hosts` to the default route, set `prefix: ""` explicitly.)*
- `timeout`: max request duration in seconds (default `600`).
- `work`: HTTP `methods` and `paths` prefixes that wake and hold the machine. WebSockets are passed through; set `websockets: true` for clients that open a WebSocket per job (e.g. Open WebUI → ComfyUI), and leave it `false` for clients that hold an idle WebSocket open. *(WebSockets opened via `hosts` never count as work.)*
- `while_off`: offline behaviour while the machine is off:
  - `cache_health: true`: replays the last successful `GET <health>` response (e.g. model lists).
  - `wake_page: true` *(with `hosts`)*: browsers visiting the hostname get a wake splash screen with a **Wake** button, live progress, and automatic reload once ready, while API clients still get the offline JSON answer. Keep behind an authenticating reverse proxy.
- `browser` *(with `hosts`)*: `widget: true` injects a lightweight Shadow DOM badge (served from the app's own origin, CSP-safe) showing the shutdown countdown, `+30 min` / `+1 h`, a **Wake** button if it went off, and a link to `status_page.public_url`. Tracks active tab presence (visible tab + input within 2 min) to hold the machine for `presence_minutes` (default `3`). Supports `position` (`bottom-right`, `bottom-left`, `bottom-center`, `top-right`, `top-left`, `top-center`) and can be dragged anywhere (saved per app in the browser, with **Reset position** in its menu).

### `sources` & top-level settings

- `sources`: wake sources (`tdarr`, `comfyui`, `windows_session`, or custom plugins). Optional `name` customises the label; optional `route` folds the source onto that route's row on the status page (e.g. `comfyui` queue on the ComfyUI route).
- `mqtt` *(optional)*: Home Assistant MQTT discovery & control topics (see [Home Assistant and MQTT](#home-assistant-and-mqtt)).
- `proxy`: `port`, `max_upload_mb`, `hold_token`, `trusted_proxies`, and `forwarded_header` (see [Client identification behind reverse proxies](#client-identification-behind-reverse-proxies)).
- `status_page`, `history`, `plugin_paths`, `log_level`: status dashboard port & allowlist, SQLite retention, custom plugin directories, and verbosity.

### Client identification behind reverse proxies

By default, wakeproxy uses the IP address of the direct socket peer for request statistics, wake events, and holds. To identify the originating client when requests arrive through a reverse proxy, list the trusted proxy addresses or CIDR networks:

```yaml
proxy:
  forwarded_header: X-Forwarded-For
  trusted_proxies:
    - 192.168.1.20
    - 172.20.0.0/28
    - "2001:db8::20"
    - "2001:db8:1::/64"
```

- Individual IPv4/IPv6 addresses and CIDR networks are supported; only connections from a configured trusted proxy are allowed to supply forwarding headers.
- Set `forwarded_header` to `X-Forwarded-For` *(default)*, `Forwarded` (RFC 7239), or `X-Real-IP`. wakeproxy evaluates **only** the selected header (no fallback to other forwarding headers).
- Chains are walked right-to-left from the socket peer and stop at the first untrusted, unknown, or malformed hop (falling back to the socket peer or last verified hop). `X-Real-IP` supplies a single address; use a chain header when multiple proxy hops need to be resolved.
- Every trusted proxy must maintain (overwrite or append to) the selected header — a proxy that blindly forwards it lets callers spoof client IPs.
- Resolved IPs are normalized (including IPv4-mapped IPv6) and passed through the existing cached reverse DNS lookup for work requests, WebSockets, the hold API, browser wake/timer actions, and (when `proxy.trusted_proxies` is set) status page controls. `status_page.user_header` still identifies authenticated users (forwarding headers cannot bypass proxy trust even if named in `user_header`), and `status_page.trusted_proxies` remains the separate status-page access allowlist.

---

## Built-in plugins

| Kind | Type | What it does | Options |
|---|---|---|---|
| `wake` | `wol` | Wake-on-LAN magic packet *(needs `network_mode: host` in Docker)* | `mac`, `broadcast`, `port` |
| `wake` | `homeassistant` | Calls a Home Assistant service (default `wake_on_lan.send_magic_packet`) | `url`, `token`, `service`, `data` |
| `wake` | `http` | HTTP request (smart plug, webhook) | `url`, `method`, `headers`, `body` |
| `wake` | `command` | Shell command inside the container | `command` |
| `shutdown` | `ssh` | Shutdown over SSH (defaults to Windows `shutdown`) | `target`, `key`, `port`, `known_hosts`, `command`, `force_command` |
| `shutdown` | `homeassistant` | Calls a Home Assistant service | `url`, `token`, `service`, `data`, `force_service`, `force_data` |
| `shutdown` | `http` | HTTP request | `url`, `method`, `headers`, `body`, `force_body` |
| `shutdown` | `command` | Shell command | `command`, `force_command` |
| `up_check` | `tcp` | TCP port accepts connections | `host`, `port` |
| `up_check` | `http` | URL answers (`status < 500`, or one of `status`) | `url`, `status` |
| `up_check` | `ssh` | SSH command exits `0` | `target`, `key`, `command` |
| `up_check` | `command` | Shell command exits `0` | `command` |
| `source` | `tdarr` | Wakes on Tdarr's queue; running jobs & queued work (up to `stuck_minutes`) keep it on; pausing the node stops wakes | `url`, `node`, `stuck_minutes`, `settle_minutes` |
| `source` | `comfyui` | Running/waiting ComfyUI jobs keep it on (never wakes); `free_after_minutes` unloads models once idle | `url`, `free_after_minutes`, `patience_minutes` |
| `source` | `windows_session` | Signed-in unlocked Windows session holds off shutdown (up to `max_hours`); locked session triggers `force` shutdown | `target`, `key`, `known_hosts`, `max_hours`, `session_command`, `lock_command` |

`force` shutdown variants run when a source reports a signed-in locked session so open applications don't block power-off.

---

## The hold API

Exposed on the proxy port (`8009`):

```bash
# Keep the machine on for 2 hours, waking it first; responds once it is up
curl -X POST http://wakeproxy:8009/_wakeproxy/hold/backup \
     -H 'Content-Type: application/json' \
     -d '{"minutes": 120, "reason": "nightly backup"}'

# Release early
curl -X DELETE http://wakeproxy:8009/_wakeproxy/hold/backup

# Current state as JSON
curl http://wakeproxy:8009/_wakeproxy/status
```

Request JSON fields:
- `minutes` (`1–1440`, default `60`) — `POST` again to renew.
- `reason` — label shown on the status page.
- `wake` (default `true`) — set `false` to hold without waking.
- `ready` — optional route name to wait for instead of just the machine.

API holds persist across wakeproxy restarts. Timestamps in JSON responses (`until`, `since`, `deadline`, …) are Unix seconds. When `proxy.hold_token` is configured, include `Authorization: Bearer <token>`.

---

## Home Assistant and MQTT

Add an `mqtt` block to connect to your MQTT broker and auto-discover the machine in Home Assistant with zero manual entity YAML:

```yaml
mqtt:
  host: 192.168.1.10
  username: wakeproxy
  password: ${MQTT_PASSWORD}
  history_name: Home Assistant
```

| Entity | Description |
|---|---|
| **State** | `off`, `waking`, `on`, or `shutting down` |
| **Power** | Binary on/off sensor |
| **Shuts down at** | Shutdown timestamp (shown in HA as *"in 8 minutes"*); empty when held or unmanaged |
| **Kept on by** | Active hold labels (matching the status page), or `nothing` |
| **Auto-off** *(switch)* | On: shut down when idle; Off: keep machine on |
| **Wake / Shut down / Shut down anyway** *(buttons)* | **Shut down** refuses while holds are active; **Shut down anyway** forces shutdown |
| **+15 min / +1 h / −5 min / Back to idle timer** *(buttons)* | Adjust the active shutdown countdown |
| **Off in** *(number)* | Shut down in *N* minutes |
| **Last command** | Result of the last button press (e.g. `"Not done: no timer is running"`) |
| **Per-route & per-source sensors** | Service reachability and live source summaries (e.g. Tdarr queue) |

> [!TIP]
> Home Assistant presses button entities without prompting — add `confirmation: true` to `tap_action` on your dashboard cards for the shutdown buttons.

Additional `mqtt` options: `port` (`1883`), `tls` (`false`), `topic` (`wakeproxy`), `id` (lowercased machine name), `discovery_prefix` (`homeassistant`; set `""` to disable HA discovery). wakeproxy automatically reconnects if the broker starts later, and removes stale route/source entities on config changes.

**Raw MQTT topics** under `<topic>/<id>` (e.g. `wakeproxy/mypc`):
- `availability`: `online` / `offline` (retained, with LWT `offline`).
- `state`: full JSON payload (retained, ISO 8601 timestamps).
- `command/<name>`: `wake`, `shutdown`, `force_shutdown`, `extend` (minutes, default `15`), `shorten` (`5`), `off_in` (`30`), `idle_timer`, `auto_off` (`ON` / `OFF`).
- `result`: `{"command", "ok", "text", "time"}` (retained).

---

## Security

> [!IMPORTANT]
> **Status page (`8010`)** has no built-in login and can shut the machine down. Always place it behind an authenticating reverse proxy (Authentik, Authelia, oauth2-proxy…) and list that proxy's IP in `status_page.trusted_proxies` (unlisted callers are refused). Set `user_header` to log who triggered each action in the history.

- **Proxy port (`8009`):** Anyone who can reach it can wake the machine. Keep it on an internal/Docker network and set `proxy.hold_token` to protect the hold API.
- **MQTT:** Anyone permitted to publish to `<topic>/<id>/command/#` can wake or shut down the machine. Use broker authentication and restrict those topics via ACLs to wakeproxy and Home Assistant.
- **SSH:** Restrict the shutdown SSH key to only the shutdown command where possible (`command=` in `authorized_keys`, or a minimal `sudoers` rule). `known_hosts` pins the host key after first contact.

---

## Writing a plugin

A plugin is a Python class defining `kind` and `type` (config keys arrive as keyword arguments). Place `.py` files in a directory listed under `plugin_paths`, or install a package and reference `type: package.module:ClassName`.

```python
from wakeproxy.plugins import Source

class Backups(Source):
    """Keeps the machine on while a backup job runs on the NAS."""
    type = "nas_backup"
    interval = 60

    def __init__(self, ctx, *, url):
        super().__init__(ctx)
        self.url = url

    async def poll(self):
        async with self.ctx.http.get(self.url) as r:
            running = (await r.json())["running"]
        if running and not self.ctx.pc_up:
            self.ctx.wake("backup is running")
        elif running:
            self.ctx.hold("job", "backup running")
        else:
            self.ctx.release()
```

```yaml
plugin_paths: [/config/plugins]
sources:
  - type: nas_backup
    url: http://nas:8080/api/backup
```

`self.ctx` (`PluginContext` in [`wakeproxy/core.py`](wakeproxy/core.py)) provides:
- `hold(key, label, detail=None, until=None, grace=True)` and `release(key=None)`
- `wake(text, ready=None)` and `event(text, level)`
- `pc_up`, `managed`, `waking`, `shutting_down`
- `store` (dict persisted across restarts) and `save()`
- `now()` and `http` (shared `aiohttp` session)

Sources can also implement `before_shutdown()` (take a hold to abort shutdown), `on_machine_off(by)`, and `status()` (`{"summary", "state", "rows", "note"}`). Format timestamps inside UI strings with `wakeproxy.plugins.at(ts)` so the status page renders them in the viewer's local time zone.

Wake, shutdown, and check plugins subclass `PowerOn`, `PowerOff`, and `Check`, implementing `power_on()`, `power_off(force)`, and `check()`. Set `repeat_safe = True` on wake plugins that can be repeated safely. See [`wakeproxy/plugins/`](wakeproxy/plugins/) for built-in examples.

---

## Development

```bash
pip install -e '.[test]'
pytest
python -m wakeproxy --config config.example.yaml --check
```

The test suite uses a fake clock, fake machine, and mock Tdarr/ComfyUI/HTTP/WebSocket/MQTT servers, so it runs completely standalone. GitHub Actions tests Python 3.11–3.13 on every push ([`tests.yml`](.github/workflows/tests.yml)), and [`image.yml`](.github/workflows/image.yml) publishes multi-arch container images (`:main` on `main`, semver + `:latest` on `v*` tags).

To regenerate the screenshot with mock data run through the real UI:

```bash
python docs/demo.py > demo.html   # open in a 1200 px wide browser window
```

## License

[MIT](LICENSE) — see [`CHANGELOG.md`](CHANGELOG.md) for release history.
