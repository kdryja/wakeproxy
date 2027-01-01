"""MQTT: the config section, the state message, Home Assistant discovery and commands, with a
fake client in place of a broker."""
import asyncio
import json

import pytest

from helpers import make
from wakeproxy import config, mqtt


class FakeClient:
    def __init__(self):
        self.sent, self.subscribed = [], []

    async def publish(self, topic, payload=None, qos=0, retain=False):
        self.sent.append((topic, payload, retain))

    async def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def last(self, topic):
        payloads = [p for t, p, _ in self.sent if t == topic]
        return json.loads(payloads[-1]) if payloads else None


ROUTES = [{"name": "llm", "upstream": "http://pc:11434"}]
SOURCES = [{"type": "helpers:Objector", "name": "Desk"}]


def bridge(**mqtt_conf):
    ctl, clock, m = make({"routes": ROUTES, "sources": SOURCES,
                          "mqtt": {"host": "broker", "history_name": "Home Assistant", **mqtt_conf}})
    b = mqtt.Bridge(ctl, ctl.cfg.mqtt)
    b.client = FakeClient()
    return b, ctl, clock, m


def test_config():
    ctl, _, _ = make({"mqtt": {"host": "broker"}})
    c = ctl.cfg.mqtt
    assert (c.host, c.port, c.topic, c.id, c.discovery_prefix, c.history_name) == \
        ("broker", 1883, "wakeproxy", "testpc", "homeassistant", "MQTT")
    assert make({"mqtt": {}})[0].cfg.mqtt is None and make()[0].cfg.mqtt is None
    for bad, message in (({"host": "b", "topic": "a/#"}, "topic"), ({"host": "b", "id": "My PC"}, "id"),
                         ({"host": "b", "colour": 1}, "unknown"), ({"port": 1883}, "host")):
        with pytest.raises(config.ConfigError, match=message):
            make({"mqtt": bad})


def test_state_message():
    async def go():
        b, ctl, clock, m = bridge()
        assert mqtt.snapshot(ctl)["state"] is None             # not checked yet
        await ctl.monitor_tick(0)
        await ctl.monitor_tick(1)
        s = mqtt.snapshot(ctl)
        assert (s["state"], s["power"], s["auto_off"], s["shutdown_at"]) == ("off", "OFF", "OFF", None)
        assert s["services"] == {"llm": "OFF"} and s["kept_on_by"] == "nothing"
        assert await ctl.wake({"client": "t"})
        await ctl.monitor_tick(0)                              # pc_up follows the checks
        s = mqtt.snapshot(ctl)
        assert (s["state"], s["power"], s["auto_off"]) == ("on", "ON", "ON")
        assert s["shutdown_at"] == mqtt.iso(ctl.deadline()) and s["shutdown_at"].endswith("+00:00")
        ctl.hold("backup", "api", "nightly backup", until=clock() + 600)
        s = mqtt.snapshot(ctl)
        assert s["shutdown_at"] is None and s["kept_on_by"] == "backup: nightly backup"
        assert s["holds"][0]["until"] == mqtt.iso(clock() + 600)
        assert s["sources"]["Desk"]["summary"] == "objector"
        ctl.state["waiting"] = {"since": clock(), "route": "llm", "trigger": {"client": "t"}}
        assert mqtt.snapshot(ctl)["state"] == "on" and mqtt.snapshot(ctl)["power"] == "ON"
        ctl.state["waiting"] = None
    asyncio.run(go())


def test_times_in_text_become_clock_times():
    assert mqtt.text("off at {time:0}") == "off at " + mqtt.clock_time(0)
    assert len(mqtt.text("x" * 400)) == 255


def test_discovery():
    b, ctl, _, _ = bridge()
    d = b.discovery()
    ids = {conf["unique_id"] for conf in d.values()}
    for key in ("state", "power", "shutdown_at", "kept_on_by", "auto_off", "wake", "shutdown",
                "force_shutdown", "extend_15", "extend_60", "shorten_5", "idle_timer", "off_in",
                "last_command", "service_llm", "source_desk"):
        assert f"wakeproxy_testpc_{key}" in ids
    assert all(t.startswith("homeassistant/") and t.endswith("/config") for t in d)
    conf = d["homeassistant/button/testpc/extend_60/config"]
    assert conf["command_topic"] == "wakeproxy/testpc/command/extend" and conf["payload_press"] == "60"
    assert conf["device"]["name"] == "TestPC" and conf["availability_topic"] == "wakeproxy/testpc/availability"
    assert d["homeassistant/binary_sensor/testpc/service_llm/config"]["value_template"] == \
        '{{ value_json.services["llm"] }}'
    assert bridge(discovery_prefix="")[0].discovery() == {}


def test_announce_removes_entities_that_are_gone():
    async def go():
        b, ctl, _, _ = bridge()
        old = "homeassistant/sensor/testpc/source_gone/config"
        ctl.history.put("mqtt_discovery", [old])
        await b.announce()
        assert (old, b"", True) in b.client.sent
        assert old not in ctl.history.get("mqtt_discovery")
        assert "homeassistant/sensor/testpc/state/config" in ctl.history.get("mqtt_discovery")
    asyncio.run(go())


def test_commands():
    async def go():
        b, ctl, clock, m = bridge()
        await ctl.monitor_tick(0)
        await ctl.monitor_tick(1)

        async def cmd(name, payload=""):
            await b.on_message(f"wakeproxy/testpc/command/{name}", payload.encode())
            return b.client.last("wakeproxy/testpc/result")

        r = await cmd("extend", "15")
        assert not r["ok"] and r["text"] == "Not done: TestPC is off"
        r = await cmd("wake")
        assert r["ok"] and r["text"] == "Waking TestPC"
        await asyncio.gather(*ctl.tasks)
        await ctl.monitor_tick(0)
        assert m.on and ctl.state["woken_by_me"] and ctl.state["pc_up"]

        before = ctl.deadline()
        assert (await cmd("extend", "15"))["ok"] and ctl.deadline() == before + 900
        assert (await cmd("off_in", "30.0"))["ok"] and ctl.deadline() == clock() + 1800
        assert (await cmd("idle_timer"))["ok"] and ctl.state["override"] is None
        assert (await cmd("off_in", "30"))["ok"] and ctl.state["override"] is not None
        assert (await cmd("idle_timer", "PRESS"))["ok"] and ctl.state["override"] is None   # what HA sends
        assert (await cmd("shorten", "abc"))["text"].startswith("Not done: expected a number")
        r = await cmd("auto_off", "OFF")
        assert r["ok"] and r["text"] == "Keeping TestPC on" and not ctl.state["woken_by_me"]
        assert not (await cmd("extend"))["ok"]                    # no timer is running
        assert (await cmd("auto_off", "ON"))["ok"] and ctl.state["woken_by_me"]
        assert (await cmd("auto_off", "maybe"))["text"] == "Not done: expected ON or OFF"
        assert (await cmd("reboot"))["text"] == "Not done: unknown command 'reboot'"

        ctl.hold("backup", "api", "nightly backup", until=clock() + 600)
        r = await cmd("shutdown")
        assert not r["ok"] and "kept on by: backup: nightly backup" in r["text"] and m.on
        assert (await cmd("force_shutdown"))["ok"] and m.calls[-1] == "shutdown-force"

        events = [e for e in ctl.history.events(0) if e["kind"] in ("timer", "auto_off", "shutdown")]
        assert events and all(e["by"] == "Home Assistant" for e in events)
        shutdown = next(e for e in events if e["kind"] == "shutdown")
        assert shutdown["reason"] == "shut down over MQTT" and shutdown["forced"]
        wake = next(e for e in ctl.history.events(0) if e["kind"] == "wake")
        assert wake["trigger"] == {"client": "Home Assistant", "route": "MQTT", "path": ""}
        state = b.client.last("wakeproxy/testpc/state")
        assert state["state"] == "shutting down"
        assert all(retain for t, _, retain in b.client.sent if t.endswith(("/state", "/result")))
    asyncio.run(go())


def test_home_assistant_restart_announces_again():
    async def go():
        b, ctl, _, _ = bridge()
        await b.on_message("homeassistant/status", b"online")
        topics = [t for t, _, _ in b.client.sent]
        assert "homeassistant/switch/testpc/auto_off/config" in topics and "wakeproxy/testpc/state" in topics
        b.client.sent.clear()
        await b.on_message("homeassistant/status", b"offline")
        assert b.client.sent == []
    asyncio.run(go())


def test_connected_subscribes_and_says_online():
    async def go():
        b, ctl, _, _ = bridge()
        await b.connected()
        assert b.client.subscribed == ["wakeproxy/testpc/command/+", "homeassistant/status"]
        assert b.client.sent[0] == ("wakeproxy/testpc/availability", "online", True)
    asyncio.run(go())
