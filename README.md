<p align="center"><img src="wakeproxy/static/logo.svg" alt="wakeproxy logo" width="112"></p>

<h1 align="center">wakeproxy</h1>

<p align="center">Wakes a machine when something needs it, and shuts it down when nothing does.</p>

<p align="center">
  <a href="https://github.com/kdryja/wakeproxy/actions/workflows/tests.yml"><img src="https://github.com/kdryja/wakeproxy/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="https://github.com/kdryja/wakeproxy/pkgs/container/wakeproxy"><img src="https://github.com/kdryja/wakeproxy/actions/workflows/image.yml/badge.svg" alt="image"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license"></a>
</p>

![The status page: what keeps the machine on, its services and sources, and a week of history](docs/screenshot.png)

Made for a GPU desktop that serves models (LocalAI, Ollama, Whisper…) and media jobs (Tdarr) to a
home server, but should stay off when idle. Clients talk to wakeproxy instead of the machine:

- A **request that does work** (a chat completion, a transcription) wakes the machine if it is off,
  waits until the service answers, and is passed through. The machine stays on while it runs.
- **Probes** (model lists, health checks) never wake it. While it is off they get a stand-in answer,
  for example the model list from the last time it was up.
- **Wake sources** watch other things that need the machine: Tdarr's queue, for instance.
- Anything else, like a backup script, can **hold** the machine on through a small HTTP API.
- When nothing has needed it for a while (10 minutes by default), wakeproxy shuts it down. It never
  shuts down a machine it did not wake, and holds off while someone is signed in and using it.
- A **status page** shows what is keeping the machine on, the countdown, and the history of wakes,
  shutdowns and requests. It also has buttons to extend, shorten or cancel the timer, and to wake
  or shut down by hand.

## How it works

Everything that needs the machine takes a **hold**:

| Source of the hold | Held while |
|---|---|
| A request through the proxy that does work | the request runs |
| A websocket through the proxy, on a route with `work.websockets` | the connection is open |
| A wake source (plugin), e.g. `tdarr` | it says so (Tdarr: jobs running or work queued; ComfyUI: jobs running or waiting) |
| `windows_session` | someone is signed in with the screen unlocked (at most `max_hours`) |
| The hold API | the time given, or until released |

The machine stays on while any hold is active. `idle_minutes` after the last one ends, it is shut
down, if wakeproxy woke it (or a timer was set on the status page). Taking a hold while the machine
is off wakes it first.

Turning the machine on and off, checking whether it is up, and the wake sources are all plugins,
chosen in the config file.

## Quick start (Docker)

Images for amd64 and arm64 are on GitHub's registry: `ghcr.io/kdryja/wakeproxy:latest` (the newest
release), `:1` or `:1.0` to stay on a major or minor version, and `:main` for the newest commit.

```bash
curl -O https://raw.githubusercontent.com/kdryja/wakeproxy/main/config.example.yaml
mv config.example.yaml config.yaml      # then edit it
docker run -d --name wakeproxy -p 8009:8009 -p 8010:8010 \
  -v $PWD/config.yaml:/config/config.yaml:ro -v $PWD/data:/data -v $PWD/secrets:/secrets:ro \
  ghcr.io/kdryja/wakeproxy:latest
```

Check a config without starting anything:

```bash
docker run --rm -v $PWD/config.yaml:/config/config.yaml:ro ghcr.io/kdryja/wakeproxy:latest \
  python -m wakeproxy --check
```

Or build it yourself from a clone: `docker build -t wakeproxy .`

Then point your clients at `http://<wakeproxy>:8009` instead of the machine. For example, an
OpenAI-style client gets `http://wakeproxy:8009/v1`, and a second service on another prefix gets
`http://wakeproxy:8009/whisper`. The status page is on port 8010.

`compose.example.yaml` has the same as a Compose service.

## Configuration

One YAML file. `config.example.yaml` lists every setting with its default. `${NAME}` is replaced
by the environment variable `NAME`, so secrets can stay in the environment. A wrong setting stops
wakeproxy at startup with the place in the file, e.g.
`config.sources[0] (tdarr): missing 1 required keyword-only argument: 'node'`.

- `machine`: its `name`, `idle_minutes`, `wake_timeout`, and three plugin settings:
  - `wake`: how to turn it on;
  - `shutdown`: how to turn it off;
  - `up_check`: a list of checks; the machine is up when any of them answers.

  A wake is sent more than once when that's harmless, since a single magic packet can get
  lost and the wake would then only fail after `wake_timeout`: `wake_packets` sends at the start,
  2 s apart, then one more every `wake_resend` seconds until the machine answers. The defaults
  are 3 and 30 for a magic packet (`wol`, or `homeassistant` with `wake_on_lan.send_magic_packet`)
  and 1 and 0 (no repeats) for anything else, where repeating could toggle a switch back off.
  Setting either one applies it to whatever `wake` is.
- `routes`: the services on the machine, picked by path prefix (the prefix is stripped before
  forwarding). Answers are streamed back as they arrive, with the service's own headers. Each route has:
  - `upstream` and `health` (the URL to check);
  - `hosts` (optional): hostnames the route answers whatever the path, for web apps that use
    absolute paths. Point your reverse proxy's router for that hostname at wakeproxy; the path
    is forwarded unchanged. A route with `hosts` and no `prefix` is only reached that way;
  - `timeout`;
  - `work`: which methods and path prefixes do work, i.e. wake and hold. Websockets are passed
    through; with `websockets: true`, opening one does work too and holds the machine until it
    closes. That suits clients that open one per job (Open WebUI with ComfyUI). Leave it off for
    clients that keep one open all the time, or the machine never shuts down;
  - `while_off`: the answer to other requests while the machine is off. `cache_health` answers
    `GET <health>` with its last response. `wake_page` (with `hosts`): a browser opening a page
    gets a page with a **Wake** button that shows the progress and reloads once the service
    answers; scripts and API calls still get the offline answer. Anyone who can reach the
    hostname can press the button, so keep it behind your authenticating reverse proxy.
    Websockets opened through a hostname never count as work, since a browser tab keeps its own
    open for as long as the tab exists. Careful when adding `hosts` to the default route: give it
    `prefix: ""` explicitly, or it stops being the default.
  - `browser` (with `hosts`): `widget: true` adds a small badge to the app's pages, showing when
    the machine shuts down, with +30 min / +1 h, a Wake button if it went off, and a link to the
    status page (`status_page.public_url`). It also tells wakeproxy when someone is using the
    page (tab visible, mouse or keyboard input in the last 2 minutes), which holds the machine
    for `presence_minutes` (default 3), so a forgotten tab doesn't keep it on. `position`:
    `bottom-right` (default), `bottom-left`, `bottom-center`, `top-right`, `top-left`,
    `top-center`. Anyone can drag the badge elsewhere if it covers something; their browser
    remembers the spot per app, and **Reset position** in its menu puts it back. The badge lives in a shadow DOM and is loaded from the app's own address,
    so the app's styles and content security policy are unaffected.
- `sources`: wake sources. `name` (optional) is shown on the status page; `route` (optional)
  shows the source on that route's line instead of its own, for a source that watches the same
  service (e.g. `comfyui` on a route to ComfyUI).
- `mqtt` (optional): the state and controls over MQTT, for Home Assistant; see
  [Home Assistant and MQTT](#home-assistant-and-mqtt).
- `proxy`: `port`, `max_upload_mb`, `hold_token`, `trusted_proxies` and `forwarded_header` (see below).
- `status_page`, `history`, `plugin_paths`, `log_level`.

### Client identification behind reverse proxies

By default, WakeProxy uses the IP address of the direct connection for request statistics,
wake events and holds. To identify the original client when requests arrive through a reverse
proxy, configure the addresses of the proxies that you trust:

```yaml
proxy:
  forwarded_header: X-Forwarded-For
  trusted_proxies:
    - 192.168.1.20
    - 172.20.0.0/28
    - "2001:db8::20"
    - "2001:db8:1::/64"
```

Individual IPv4 and IPv6 addresses and CIDR networks are supported. Only connections from a
configured proxy are allowed to supply forwarding information. Set `forwarded_header` to
`X-Forwarded-For` (the default), `Forwarded` (RFC 7239), or `X-Real-IP`, depending on which header
your proxies maintain. WakeProxy evaluates only the selected header, even when other forwarding
headers are present. It follows chains from right to left, starting at the socket peer, and stops
at the first untrusted address. Unknown or invalid hops stop the traversal. An invalid `Forwarded` syntax
invalidates that chain, and missing or unusable information falls back to the connection IP
(or the last verified hop). There is no fallback to another forwarding header when the selected
header is missing or invalid. `X-Real-IP` supplies a single address; use a chain header when
multiple proxy hops need to be resolved.

Configure trusted proxies to append the actual previous connection's IP to the selected chain
or replace it at the network boundary. Every trusted proxy must maintain the selected header;
a proxy that merely passes it through may allow a caller to spoof the originating address.
Only trust networks dedicated to proxies under your control.

IP addresses are normalized (including IPv4-mapped IPv6 addresses), then WakeProxy uses its
existing cached reverse DNS lookup to display a readable hostname when available, or the IP
address otherwise. The same addresses and names are used for work requests (including WebSockets),
the hold API and browser wake and timer actions. When `proxy.trusted_proxies` is configured, the
status page controls also use this client identification. An existing `status_page.user_header`
continues to identify authenticated users in browser and status page actions. The three forwarding
headers are always subject to `proxy.forwarded_header` and the proxy trust rules, even if named
in `user_header`.
`status_page.trusted_proxies` remains the separate access-control allowlist for the status page.
Existing configurations work with the empty default, and existing SQLite history requires no
migration.

## Built-in plugins

| Kind | Type | What it does | Options |
|---|---|---|---|
| wake | `wol` | Wake-on-LAN magic packet (from Docker: `network_mode: host`) | `mac`, `broadcast`, `port` |
| wake | `homeassistant` | Calls a Home Assistant service, by default `wake_on_lan.send_magic_packet` | `url`, `token`, `service`, `data` |
| wake | `http` | An HTTP request (smart plug, webhook) | `url`, `method`, `headers`, `body` |
| wake | `command` | A shell command in the container | `command` |
| shutdown | `ssh` | A command over SSH (defaults: Windows' `shutdown`) | `target`, `key`, `port`, `known_hosts`, `command`, `force_command` |
| shutdown | `homeassistant` | A Home Assistant service | `url`, `token`, `service`, `data`, `force_service`, `force_data` |
| shutdown | `http` | An HTTP request | `url`, `method`, `headers`, `body`, `force_body` |
| shutdown | `command` | A shell command | `command`, `force_command` |
| up_check | `tcp` | A TCP port accepts connections | `host`, `port` |
| up_check | `http` | A URL answers (status < 500, or one of `status`) | `url`, `status` |
| up_check | `ssh` | A command over SSH succeeds | `target`, `key`, `command` |
| up_check | `command` | A shell command exits with 0 | `command` |
| source | `tdarr` | Tdarr's queue wakes the machine; running jobs (and queued work, for up to `stuck_minutes`) keep it on. Pausing the node in Tdarr stops the wakes | `url`, `node`, `stuck_minutes`, `settle_minutes` |
| source | `comfyui` | Running and waiting jobs in ComfyUI's queue keep the machine on; never wakes it (the queue is on the machine). `free_after_minutes` unloads ComfyUI's models once the queue has been empty that long | `url`, `free_after_minutes`, `patience_minutes` |
| source | `windows_session` | A signed-in, unlocked Windows session holds off the shutdown (for `max_hours`); a signed-in, locked one makes it forced | `target`, `key`, `known_hosts`, `max_hours`, `session_command`, `lock_command` |

The `force` variants of shutdown are used when a source reports that someone is signed in, so
programs left open cannot stop the shutdown.

## The hold API

On the proxy port:

```bash
# keep the machine on for 2 hours, waking it first; answers once it is up
curl -X POST http://wakeproxy:8009/_wakeproxy/hold/backup \
     -H 'Content-Type: application/json' -d '{"minutes": 120, "reason": "nightly backup"}'
# done early
curl -X DELETE http://wakeproxy:8009/_wakeproxy/hold/backup
# the state, as JSON
curl http://wakeproxy:8009/_wakeproxy/status
```

The JSON fields:
- `minutes` (1–1440, default 60). Post again to renew.
- `reason` (shown on the status page).
- `wake` (default `true`).
- `ready`: a route name to wait for, instead of just the machine.

API holds survive a restart of wakeproxy. Times in all JSON answers (`until`, `since`,
`deadline`…) are Unix times in seconds. With `proxy.hold_token` set, these calls need
`Authorization: Bearer <token>`.

## Home Assistant and MQTT

With an `mqtt` section, wakeproxy connects to an MQTT broker and announces the machine to Home
Assistant (MQTT discovery), so it shows up as a device with these entities and needs no setup in
Home Assistant:

| Entity | What it is |
|---|---|
| State | off, waking, on or shutting down |
| Power | on or off |
| Shuts down at | when wakeproxy will shut it down (Home Assistant shows it as "in 8 minutes"); empty while something keeps it on or wakeproxy isn't managing it |
| Kept on by | what holds it on (the holds, as on the status page), or "nothing" |
| Auto-off (switch) | on: wakeproxy shuts the machine down when idle; off: keep it on |
| Wake, Shut down, Shut down anyway (buttons) | "Shut down" is refused while something keeps the machine on; "Shut down anyway" cuts those off and forces the shutdown, like confirming on the status page |
| +15 min, +1 h, −5 min, Back to idle timer (buttons) | move the shutdown time |
| Off in (number) | shut down in this many minutes |
| Last command | what the last button did, or why it wasn't done ("Not done: no timer is running") |
| one per route | whether the service answers |
| one per source | the source's line from the status page (e.g. Tdarr's queue) |

The buttons run the same code as the status page's, with the same rules, and the history records
them under `history_name`. Home Assistant asks for no confirmation before pressing a button:
add one on the dashboard (`confirmation: true` on a button card's `tap_action`) for the shutdown
buttons.

```yaml
mqtt:
  host: 192.168.1.10
  username: wakeproxy
  password: ${MQTT_PASSWORD}
  history_name: Home Assistant
```

Other settings: `port` (1883), `tls` (`false`; `true` uses the system's certificate authorities),
`topic` (`wakeproxy`), `id` (the machine's name in lower case), `discovery_prefix`
(`homeassistant`; empty turns discovery off). wakeproxy reconnects by itself, so it can start
before the broker. Entities for a route or source taken out of the config are removed from Home
Assistant at the next start.

Without Home Assistant, use the topics directly, under `<topic>/<id>` (e.g. `wakeproxy/mypc`):
- `availability`: `online` or `offline` (retained; `offline` is also the will, sent by the broker
  if wakeproxy goes away without saying so).
- `state`: everything above as JSON, retained, sent whenever it changes. Times are ISO 8601.
- `command/<name>`: `wake`, `shutdown`, `force_shutdown`, `extend` (payload: minutes, default 15),
  `shorten` (5), `off_in` (30), `idle_timer`, `auto_off` (`ON` or `OFF`).
- `result`: what the last command did: `{"command", "ok", "text", "time"}`, retained.

## Security

- **Status page:** it has no login of its own, and it can shut the machine down. Put it behind a
  reverse proxy that authenticates (Authelia, Authentik, oauth2-proxy…), and list that proxy's
  address in `status_page.trusted_proxies`; other callers are refused. `user_header` names the
  header carrying the user name, for the history.
- **Proxy port:** anyone who can reach it can wake the machine. Keep it on an internal network,
  and set `hold_token` if the hold API should be restricted.
- **MQTT:** anyone who can publish to `<topic>/<id>/command/#` can wake and shut down the
  machine. Use a broker that requires a login, give wakeproxy its own user, and if the broker has
  ACLs, let only wakeproxy and Home Assistant use those topics.
- **SSH:** use a key that may only run the shutdown command if you can (`command=` in
  `authorized_keys`, or a sudo rule). `known_hosts` remembers the host key after the first contact.

## Writing a plugin

A plugin is a class with `kind` and `type`. Options from the config arrive as keyword arguments.
Put the file in a directory listed in `plugin_paths`, or install it as a package and use
`type: package.module:ClassName`.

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

`self.ctx` (see `wakeproxy/core.py`, `PluginContext`) gives:
- `hold(key, label, detail=None, until=None, grace=True)` and `release(key=None)`;
- `wake(text, ready=None)`;
- `event(text, level)`, for a line in the history;
- `pc_up`, `managed`, `waking`, `shutting_down`;
- `store` (a dict kept across restarts) and `save()`;
- `now()` and `http`, a shared aiohttp session.

Sources may also implement:
- `before_shutdown()`: take a hold to stop a shutdown;
- `on_machine_off(by)`;
- `status()`: the source's line in the status page's list, `{"summary", "state", "rows", "note"}`.
  The default shows `describe()`.

Times inside texts for the page (hold labels, notes, `status()`) should be written with
`wakeproxy.plugins.at(ts)`, so the page shows them in the viewer's time zone.

Wake, shutdown and check plugins subclass `PowerOn`, `PowerOff` and `Check`, implementing
`power_on()`, `power_off(force)` and `check()`. A wake plugin whose action can be repeated
harmlessly (like a magic packet) sets `repeat_safe = True` (or a property), so wakeproxy repeats
it by default. The built-ins in `wakeproxy/plugins/` are short examples of each.

## Development

```bash
pip install -e '.[test]'
pytest
```

The tests use a fake clock, a fake machine, fake Tdarr and ComfyUI servers and a fake upstream
service (HTTP and websockets), so they need nothing else running. GitHub Actions runs them on
Python 3.11 to 3.13 for every push
(`.github/workflows/tests.yml`), and `image.yml` publishes the image: `:main` for every push to
`main`, version tags for a release. To release, tag a commit `v1.2.3` and push the tag.

The screenshot is made with `python docs/demo.py > demo.html` (made-up data run through the real
code), opened in a browser 1200 px wide.

## License

MIT
