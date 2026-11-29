"""The status page: state, holds, sources and history, with timer and power controls.

It has no login of its own. Put it behind a reverse proxy that authenticates, and list that proxy
in `status_page.trusted_proxies`: other callers are refused (127.0.0.1 is always allowed). With
the list empty, anyone who can reach the port can use it.
"""
import inspect
from importlib import resources

from aiohttp import web

from . import events as event_text
from .core import ActionRefused

STATIC = resources.files("wakeproxy").joinpath("static")


def make_app(ctl):
    cfg = ctl.cfg

    @web.middleware
    async def guard(request, handler):
        if cfg.trusted_proxies and request.remote not in cfg.trusted_proxies and request.remote != "127.0.0.1":
            return web.json_response({"error": "only reachable through the reverse proxy"}, status=403)
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"error": "JSON only"}, status=415)
        return await handler(request)

    def user(request):
        return (cfg.user_header and request.headers.get(cfg.user_header)) or "status page"

    def answer():
        return web.json_response(ctl.status())

    async def index(request):
        return web.Response(text=STATIC.joinpath("index.html").read_text(), content_type="text/html",
                            headers={"Cache-Control": "no-cache"})

    async def logo(request):
        return web.Response(text=STATIC.joinpath("logo.svg").read_text(), content_type="image/svg+xml",
                            headers={"Cache-Control": "max-age=86400"})

    async def status(request):
        return answer()

    async def history(request):
        days = max(1, min(int(request.query.get("days", "7")), 365))
        now = ctl.clock()
        since = now - days * 86400
        h = ctl.history
        requests = h.requests(since)
        for r in requests:      # the path as the client sent it, with the route's prefix
            route = ctl.route_by_name.get(r["route"])
            r["full_path"] = ((route.prefix or "") if route else "") + (r["path"] or "")
        return web.json_response({"since": since, "now": now,
                                  "events": event_text.with_text(h.events(since), cfg.name),
                                  "requests": requests, "by_client": h.by_client(since),
                                  "sessions": h.sessions(since, now)})

    async def control(do):
        """Run a controller control; a refusal becomes {"error"} with its status."""
        try:
            result = do()
            if inspect.isawaitable(result):
                await result
        except ActionRefused as e:
            return web.json_response({"error": str(e)}, status=e.status)
        return answer()

    async def timer(request):
        body = await request.json()
        try:
            minutes = float(body.get("minutes") or 0)
        except (TypeError, ValueError):
            return web.json_response({"error": "minutes must be a number"}, status=400)
        return await control(lambda: ctl.set_timer(body.get("action"), minutes, user(request)))

    async def auto_off(request):
        on = bool((await request.json()).get("auto_off"))
        return await control(lambda: ctl.set_auto_off(on, user(request)))

    async def shutdown(request):
        force = bool((await request.json()).get("force"))
        return await control(lambda: ctl.shutdown_now(user(request), "shut down from the status page", force))

    async def wake(request):
        return await control(lambda: ctl.wake_now(user(request), "status page"))

    app = web.Application(middlewares=[guard])
    app.router.add_get("/", index)
    app.router.add_get("/logo.svg", logo)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/history", history)
    app.router.add_post("/api/timer", timer)
    app.router.add_post("/api/auto-off", auto_off)
    app.router.add_post("/api/shutdown", shutdown)
    app.router.add_post("/api/wake", wake)
    return app
