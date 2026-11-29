"""MQTT: the machine's state and controls, for Home Assistant or anything else that speaks MQTT.

wakeproxy keeps one connection to the broker. Its topics are under <topic>/<id>, e.g.
wakeproxy/mypc:

    availability     "online" / "offline", retained ("offline" is also the will the broker sends
                     if wakeproxy goes away without saying so)
    state            the state as JSON, retained, sent whenever it changes
    result           what the last command did: {"command", "ok", "text", "time"}, retained
    command/<name>   commands. Where a number of minutes is needed it is the payload, else the
                     default in brackets: wake, shutdown, force_shutdown, extend [15],
                     shorten [5], off_in [30], idle_timer, auto_off ("ON" / "OFF")

Commands run the same code as the status page's buttons, with the same rules, and the history
records them under `history_name`. With `discovery_prefix` set (default "homeassistant"),
wakeproxy also announces a device to Home Assistant, whose sensors, buttons, switch and number
then appear there without any setup.
"""
import asyncio
import contextlib
import json
import logging
import re
import ssl
import time
from datetime import datetime, timezone

import aiomqtt

from . import __version__
from .config import slug
from .core import ActionRefused

log = logging.getLogger("wakeproxy")

STATES = ["off", "waking", "on", "shutting down"]
TIMER = {"extend": ("extend", 15), "shorten": ("shorten", 5), "off_in": ("set", 30), "idle_timer": ("reset", 0)}
_TIME = re.compile(r"\{time:(\d+)\}")


def text(value, limit=255):
    """Status page text as plain text: {time:...} becomes a local clock time; at most `limit`
    characters (Home Assistant's limit for a state)."""
    s = _TIME.sub(lambda m: clock_time(int(m.group(1))), str(value or ""))
    return s if len(s) <= limit else s[:limit - 1] + "…"


def clock_time(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def onoff(value):
    return None if value is None else ("ON" if value else "OFF")


def snapshot(ctl):
    """The state message: everything the entities show."""
    st = ctl.status()
    pc = st["pc"]
    if pc["waking"]:
        state = "waking"
    elif pc["up"] is None:
        state = None                   # not checked yet
    elif pc["up"] and pc["shutting_down"]:
        state = "shutting down"
    else:
        state = "on" if pc["up"] else "off"
    holds = [{"source": h["source"], "label": text(h["label"]), "detail": text(h["detail"]) or None,
              "until": iso(h["until"])} for h in st["holds"]]
    return {
        "state": state,
        "power": onoff(pc["up"]),
        "auto_off": onoff(st["managed"]),
        "shutdown_at": iso(st["timer"]["deadline"]),
        "kept_on_by": text("; ".join(f"{h['source']}: {h['label']}" for h in holds)) or "nothing",
        "holds": holds,
        "services": {s["name"]: onoff(s["up"]) for s in st["services"]},
        "sources": {s["name"]: {"summary": text(s.get("summary")), "state": s.get("state"),
                                "note": text(s.get("note")) or None} for s in st["sources"]},
    }


class Bridge:
    publish_interval = 2.0     # seconds between checks for a changed state
    retry_max = 300            # longest wait between connection attempts, seconds

    def __init__(self, ctl, conf):
        self.ctl, self.conf = ctl, conf
        self.base = f"{conf.topic}/{conf.id}"
        self.client = None
        self.last_state = None
        self.task = None

    def topic(self, *parts):
        return "/".join((self.base, *parts))

    # --- Home Assistant discovery ---------------------------------------------------------------

    def discovery(self):
        """{config topic: config} for every entity; empty when discovery is off."""
        c, cfg = self.conf, self.ctl.cfg
        if not c.discovery_prefix:
            return {}
        device = {"identifiers": [f"wakeproxy_{c.id}"], "name": cfg.name, "manufacturer": "wakeproxy",
                  "model": "wakeproxy", "sw_version": __version__}
        if cfg.status_url:
            device["configuration_url"] = cfg.status_url
        common = {"device": device, "availability_topic": self.topic("availability"),
                  "origin": {"name": "wakeproxy", "sw_version": __version__,
                             "support_url": "https://github.com/kdryja/wakeproxy"}}
        state, command = self.topic("state"), lambda name: self.topic("command", name)
        out = {}

        def add(component, key, **conf):
            out[f"{c.discovery_prefix}/{component}/{c.id}/{key}/config"] = {
                **common, "unique_id": f"wakeproxy_{c.id}_{key}", **conf}

        def field(path):
            return "{{ value_json%s }}" % path

        add("sensor", "state", name="State", state_topic=state, value_template=field(".state"),
            device_class="enum", options=STATES, icon="mdi:desktop-tower-monitor")
        add("binary_sensor", "power", name="Power", state_topic=state, value_template=field(".power"),
            device_class="power")
        add("sensor", "shutdown_at", name="Shuts down at", state_topic=state,
            value_template=field(".shutdown_at"), device_class="timestamp", icon="mdi:timer-outline")
        add("sensor", "kept_on_by", name="Kept on by", state_topic=state, value_template=field(".kept_on_by"),
            json_attributes_topic=state, json_attributes_template="{{ {'holds': value_json.holds} | tojson }}",
            icon="mdi:lock-clock")
        add("switch", "auto_off", name="Auto-off", state_topic=state, value_template=field(".auto_off"),
            command_topic=command("auto_off"), icon="mdi:timer-off-outline")
        add("button", "wake", name="Wake", command_topic=command("wake"), icon="mdi:power")
        add("button", "shutdown", name="Shut down", command_topic=command("shutdown"), icon="mdi:power-off")
        add("button", "force_shutdown", name="Shut down anyway", command_topic=command("force_shutdown"),
            icon="mdi:power-off")
        add("button", "extend_15", name="+15 min", command_topic=command("extend"), payload_press="15",
            icon="mdi:timer-plus-outline")
        add("button", "extend_60", name="+1 h", command_topic=command("extend"), payload_press="60",
            icon="mdi:timer-plus-outline")
        add("button", "shorten_5", name="−5 min", command_topic=command("shorten"), payload_press="5",
            icon="mdi:timer-minus-outline")
        add("button", "idle_timer", name="Back to idle timer", command_topic=command("idle_timer"),
            icon="mdi:timer-refresh-outline")
        add("number", "off_in", name="Off in", command_topic=command("off_in"), min=1, max=1440, step=1,
            mode="box", unit_of_measurement="min", icon="mdi:timer-cog-outline")
        add("sensor", "last_command", name="Last command", state_topic=self.topic("result"),
            value_template=field(".text"), json_attributes_topic=self.topic("result"),
            entity_category="diagnostic", icon="mdi:message-text-outline")
        for r in cfg.routes:
            add("binary_sensor", f"service_{slug(r.name)}", name=r.name, state_topic=state,
                value_template=field(".services[%s]" % json.dumps(r.name)), device_class="connectivity")
        for s in self.ctl.sources:
            key = json.dumps(s.name)
            add("sensor", f"source_{slug(s.name)}", name=s.name, state_topic=state,
                value_template=field(".sources[%s].summary" % key), json_attributes_topic=state,
                json_attributes_template="{{ value_json.sources[%s] | tojson }}" % key,
                icon="mdi:information-outline")
        return out

    async def announce(self):
        """Publish the discovery configs, and remove entities announced before that no longer
        exist (a route or source taken out of the config)."""
        configs = self.discovery()
        before = set(self.ctl.history.get("mqtt_discovery") or [])
        for topic in sorted(before - set(configs)):
            await self.client.publish(topic, b"", qos=1, retain=True)
        for topic, conf in configs.items():
            await self.client.publish(topic, json.dumps(conf), qos=1, retain=True)
        self.ctl.history.put("mqtt_discovery", sorted(configs))

    # --- state and commands ---------------------------------------------------------------------

    async def publish_state(self, force=False):
        payload = json.dumps(snapshot(self.ctl), sort_keys=True)
        if self.client and (force or payload != self.last_state):
            await self.client.publish(self.topic("state"), payload, qos=1, retain=True)
            self.last_state = payload

    async def on_message(self, topic, payload):
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode(errors="replace")
        payload = str(payload or "").strip()
        if self.conf.discovery_prefix and topic == f"{self.conf.discovery_prefix}/status":
            if payload == "online":    # Home Assistant (re)started
                await self.announce()
                await self.publish_state(force=True)
            return
        prefix = self.topic("command") + "/"
        if topic.startswith(prefix):
            await self.command(topic[len(prefix):], payload)

    async def command(self, name, payload):
        ctl, by, machine = self.ctl, self.conf.history_name, self.ctl.cfg.name
        try:
            if name == "wake":
                ctl.wake_now(by, "MQTT")
                done = f"Waking {machine}"
            elif name in ("shutdown", "force_shutdown"):
                await ctl.shutdown_now(by, "shut down over MQTT", force=name == "force_shutdown")
                done = f"Shutdown sent to {machine}"
            elif name in TIMER:
                action, default = TIMER[name]
                # idle_timer needs no minutes, so its payload is ignored (a Home Assistant button
                # sends "PRESS")
                minutes = default if action == "reset" else self.minutes(payload, default)
                ctl.set_timer(action, minutes, by)
                done = f"{machine} shuts down at {clock_time(ctl.deadline())} unless something needs it"
            elif name == "auto_off":
                if payload.upper() not in ("ON", "OFF"):
                    raise ActionRefused("expected ON or OFF")
                ctl.set_auto_off(payload.upper() == "ON", by)
                done = (f"Auto-off: {machine} shuts down at {clock_time(ctl.deadline())} if idle"
                        if payload.upper() == "ON" else f"Keeping {machine} on")
            else:
                raise ActionRefused(f"unknown command '{name}'")
            ok, result = True, done
        except ActionRefused as e:
            ok, result = False, f"Not done: {e}"
        log.info("MQTT command %s %s: %s", name, payload, result)
        await self.client.publish(self.topic("result"), json.dumps(
            {"command": name, "ok": ok, "text": text(result), "time": iso(ctl.clock())}), qos=1, retain=True)
        await self.publish_state()

    @staticmethod
    def minutes(payload, default):
        if not payload:
            return float(default)
        try:
            return float(payload)
        except ValueError:
            raise ActionRefused(f"expected a number of minutes, got {payload[:20]!r}", 400)

    # --- connection -----------------------------------------------------------------------------

    def make_client(self):
        c = self.conf
        return aiomqtt.Client(
            c.host, c.port, username=c.username, password=c.password, identifier=f"wakeproxy-{c.id}",
            keepalive=60, will=aiomqtt.Will(self.topic("availability"), "offline", qos=1, retain=True),
            tls_context=ssl.create_default_context() if c.tls else None)

    async def connected(self):
        """Just connected: say so, listen for commands, announce the entities, send the state."""
        await self.client.publish(self.topic("availability"), "online", qos=1, retain=True)
        await self.client.subscribe(self.topic("command", "+"), qos=1)
        if self.conf.discovery_prefix:
            await self.client.subscribe(f"{self.conf.discovery_prefix}/status", qos=1)
            await self.announce()
        await self.publish_state(force=True)

    async def _publish_loop(self):
        while True:
            await asyncio.sleep(self.publish_interval)
            try:
                await self.publish_state()
            except aiomqtt.MqttError:
                raise
            except Exception:
                log.exception("MQTT state")

    async def run(self):
        """Stay connected: reconnect after a failure, waiting longer each time (up to 5 min)."""
        delay, where = 5, f"{self.conf.host}:{self.conf.port}"
        while True:
            try:
                async with self.make_client() as client:
                    self.client = client
                    try:
                        await self.connected()
                        log.info("MQTT: connected to %s as %s", where, self.base)
                        delay = 5
                        publisher = asyncio.create_task(self._publish_loop())
                        try:
                            async for message in client.messages:
                                try:
                                    await self.on_message(message.topic.value, message.payload)
                                except aiomqtt.MqttError:
                                    raise
                                except Exception:
                                    log.exception("MQTT message on %s", message.topic.value)
                        finally:
                            publisher.cancel()
                    except asyncio.CancelledError:
                        with contextlib.suppress(Exception):    # a clean goodbye, so it shows offline
                            await asyncio.wait_for(client.publish(
                                self.topic("availability"), "offline", qos=1, retain=True), 3)
                        raise
            except aiomqtt.MqttError as e:
                log.warning("MQTT: %s (%s); trying again in %s s", e, where, delay)
            finally:
                self.client = None
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.retry_max)

    def start(self):
        self.task = asyncio.create_task(self.run())
        return self.task

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.wait([self.task], timeout=5)
