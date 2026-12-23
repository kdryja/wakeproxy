"""The status page's own routes."""
import asyncio

from aiohttp.test_utils import TestClient, TestServer

from helpers import make
from wakeproxy import web


def test_page_logo_and_status():
    async def go():
        ctl, clock, m = make()
        client = TestClient(TestServer(web.make_app(ctl)))
        await client.start_server()
        r = await client.get("/")
        page = await r.text()
        assert r.status == 200 and 'href="logo.svg"' in page and 'id="machineName"' in page
        r = await client.get("/logo.svg")
        assert r.status == 200 and r.content_type == "image/svg+xml" and "<svg" in await r.text()
        r = await client.get("/api/status")
        assert (await r.json())["machine"]["name"] == "TestPC"
        r = await client.post("/api/wake", data="x")
        assert r.status == 415                       # JSON only
        r = await client.get("/api/history?days=1")
        assert r.status == 200 and "events" in await r.json()
        await client.close()
    asyncio.run(go())


def test_controls():
    async def go():
        ctl, clock, m = make()
        client = TestClient(TestServer(web.make_app(ctl)))
        await client.start_server()
        await ctl.monitor_tick(0)
        await ctl.monitor_tick(1)
        r = await client.post("/api/timer", json={"action": "extend", "minutes": 15})
        assert r.status == 409 and (await r.json())["error"] == "TestPC is off"
        r = await client.post("/api/wake", json={})
        assert r.status == 200
        await asyncio.gather(*ctl.tasks)
        await ctl.monitor_tick(0)
        assert (await client.post("/api/wake", json={})).status == 409          # already on
        r = await client.post("/api/timer", json={"action": "set", "minutes": 30})
        assert r.status == 200 and (await r.json())["timer"]["deadline"] == clock() + 1800
        r = await client.post("/api/timer", json={"action": "spin", "minutes": 1})
        assert r.status == 400
        r = await client.post("/api/timer", json={"action": "set", "minutes": "soon"})
        assert r.status == 400
        r = await client.post("/api/auto-off", json={"auto_off": False})
        assert r.status == 200 and not (await r.json())["managed"]
        ctl.hold("backup", "api", "nightly backup", until=clock() + 600)
        r = await client.post("/api/shutdown", json={})
        assert r.status == 409 and "backup: nightly backup" in (await r.json())["error"]
        r = await client.post("/api/shutdown", json={"force": True})
        assert r.status == 200 and m.calls[-1] == "shutdown-force"
        await client.close()
    asyncio.run(go())


def test_status_controls_use_forwarded_identity_without_changing_access_rules(monkeypatch):
    from ipaddress import ip_network
    from wakeproxy import client as identity

    monkeypatch.setattr(identity, "_client_names", {"192.0.2.7": "caller"})

    async def go():
        ctl, clock, m = make()
        ctl.cfg.proxy_trusted_proxies = [ip_network("127.0.0.1")]
        ctl.cfg.proxy_forwarded_header = "X-Real-IP"
        client = TestClient(TestServer(web.make_app(ctl)))
        await client.start_server()
        try:
            r = await client.post("/api/wake", json={}, headers={"X-Real-IP": "192.0.2.7", "Forwarded": "for=203.0.113.99"})
            assert r.status == 200
            await asyncio.gather(*ctl.tasks)
            [event] = [e for e in ctl.history.events(0) if e["kind"] == "wake"]
            assert event["trigger"]["client"] == "caller"
        finally:
            await client.close()
    asyncio.run(go())
