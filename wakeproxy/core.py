"""The controller: holds, the idle timer, waking and shutting down, on/off tracking.

Everything that needs the machine takes a *hold*. The machine stays on while any hold is active,
and is shut down `idle_minutes` after the last one ends, but only if wakeproxy woke it (or a timer
was set on the status page). Taking a hold while the machine is off wakes it first.
"""
import asyncio
import logging
import time

from aiohttp import ClientSession

from . import plugins
from .config import ConfigError

log = logging.getLogger("wakeproxy")


class ActionRefused(Exception):
    """A control from the status page or MQTT that can't be done now. The text says why;
    `status` is the HTTP status the status page answers with."""

    def __init__(self, text, status=409):
        super().__init__(text)
        self.status = status


class PluginContext:
    """What a plugin sees of wakeproxy. Sources use all of it; the others mostly `http`."""

    def __init__(self, ctl, name):
        self.ctl, self.name = ctl, name

    http = property(lambda self: self.ctl.http)                    # shared aiohttp ClientSession
    pc_up = property(lambda self: bool(self.ctl.state["pc_up"]))
    managed = property(lambda self: self.ctl.state["woken_by_me"])  # wakeproxy will shut it down
    waking = property(lambda self: self.ctl.state["waking"] is not None)
    shutting_down = property(lambda self: self.ctl.state["shutting_down"] is not None)
    store = property(lambda self: self.ctl.state["stores"].setdefault(self.name, {}))  # kept across restarts
    idle_seconds = property(lambda self: self.ctl.cfg.idle_seconds)

    def now(self):
        return self.ctl.clock()

    def hold(self, key, label, detail=None, until=None, grace=True):
        """Keep the machine on. Calling it again with the same key updates the hold."""
        return self.ctl.hold(self.name, key, label, detail, until, grace)

    def release(self, key=None):
        """End one hold of this source, or all of them."""
        return self.ctl.release(self.name, key)

    def wake(self, text, ready=None):
        """Wake the machine in the background; `ready`: a route name to wait for."""
        self.ctl.wake_soon({"client": self.name, "route": None, "path": text}, ready)

    def event(self, text, level="info"):
        """A line in the history ("info" or "warn")."""
        self.ctl.history.event("note", source=self.name, text=text, level=level)

    def save(self):
        """Store `store` now (it is also stored whenever other state changes)."""
        self.ctl.save_state()


class Controller:
    wake_poll = 3.0          # seconds between readiness checks during a wake
    wake_gap = 2.0           # seconds between the sends at the start of a wake (wake_packets)
    monitor_interval = 15.0  # seconds between on/off checks
    watchdog_interval = 15.0

    def __init__(self, cfg, history, clock=time.time):
        self.cfg, self.history, self.clock = cfg, history, clock
        self.state = {"woken_by_me": False, "last_activity": 0.0,
                      # shutdown time set on the status page; replaces the idle deadline until
                      # activity pushes the idle deadline past it
                      "override": None,
                      "pc_up": None,            # None until the first check
                      "pc_on_at": 0.0,          # when the machine came on (off -> on)
                      "waking": None,           # {"since", "trigger"} while a wake is running
                      "waiting": None,          # {"since", "route", "trigger"} waiting for a service on an up machine
                      "last_wol": 0.0,
                      "shutting_down": None,    # when the shutdown was sent
                      "stores": {},             # source name -> its saved dict
                      "started": clock()}
        self.holds = {}       # (source, key) -> {"source", "key", "label", "detail", "since", "until", "grace", "persist"}
        self.services = {}    # route name -> {"up", "checked"}
        self.health_cache = {}
        self._last_service_down = {}   # route name -> last service_down event timestamp
        self.route_by_name = {r.name: r for r in cfg.routes}
        self.route_by_host = {h: r for r in cfg.routes for h in r.hosts}
        self.http = None
        self.lock = None
        self.tasks = set()
        self.power_on = self.power_off = None
        self.checks, self.sources = [], []

    # --- plugins ---------------------------------------------------------------------------

    def build_plugins(self):
        """Create every configured plugin; raises ConfigError for a bad entry."""
        registry = plugins.builtin_plugins()
        registry.update(plugins.load_plugin_paths(self.cfg.plugin_paths))
        self.power_on = self._make(registry, "power_on", self.cfg.power_on)
        # A lost magic packet otherwise means waiting out the whole wake_timeout: repeat-safe
        # wakes are sent a few times at the start and again while the machine has not answered.
        safe = bool(getattr(self.power_on, "repeat_safe", False))
        self.wake_packets = self.cfg.wake_packets or (3 if safe else 1)
        self.wake_resend = self.cfg.wake_resend if self.cfg.wake_resend is not None else (30 if safe else 0)
        self.power_off = self._make(registry, "power_off", self.cfg.power_off)
        self.checks = [self._make(registry, "check", c) for c in self.cfg.checks]
        self.sources = []
        for c in self.cfg.sources:
            if c.route is not None and c.route not in self.route_by_name:
                raise ConfigError(f"{c.where}.route: no route named '{c.route}'")
            src = self._make(registry, "source", c)
            src.route = c.route
            self.sources.append(src)
        names = [s.name for s in self.sources]
        if len(set(names)) != len(names):
            raise ConfigError("config.sources: two sources have the same name; give one a 'name'")
        if set(names) & set(self.route_by_name):
            raise ConfigError("config.sources: a source has the same name as a route")

    def _make(self, registry, kind, conf):
        try:
            cls = plugins.resolve(kind, conf.type, registry)
        except (LookupError, ImportError, AttributeError, TypeError) as e:
            raise ConfigError(f"{conf.where}: {e}")
        name = conf.name or getattr(cls, "title", None) or cls.type
        try:
            return cls(PluginContext(self, name), **conf.options)
        except TypeError as e:
            raise ConfigError(f"{conf.where} ({conf.type}): {e}")
        except ValueError as e:
            raise ConfigError(f"{conf.where} ({conf.type}): {e}")

    # --- holds and the idle timer -----------------------------------------------------------

    def hold(self, source, key, label, detail=None, until=None, grace=True, persist=False):
        """Keep the machine on. `until`: the hold ends by itself then. `grace`: when it ends,
        the idle timer starts over (False: the timer carries on where it was, so whatever took
        the hold is asked again right away). `persist`: survives a restart."""
        k = (source, str(key))
        h = self.holds.get(k)
        if h is None:
            h = self.holds[k] = {"source": source, "key": str(key), "since": self.clock()}
        h.update(label=label, detail=detail, until=until, grace=grace, persist=persist)
        if persist:
            self.save_state()
        return h

    def release(self, source, key=None):
        gone = [k for k in self.holds if k[0] == source and (key is None or k[1] == str(key))]
        for k in gone:
            h = self.holds.pop(k)
            if h["grace"]:
                self.touch()
            elif h["persist"]:
                self.save_state()
        return len(gone)

    def active_holds(self):
        now = self.clock()
        return sorted((h for h in self.holds.values() if not h["until"] or h["until"] > now),
                      key=lambda h: h["since"])

    def expire_holds(self):
        now = self.clock()
        for h in [h for h in self.holds.values() if h["until"] and h["until"] <= now]:
            self.release(h["source"], h["key"])

    def touch(self):
        """Activity: the idle timer starts over."""
        now = self.clock()
        self.state["last_activity"] = now
        if self.state["override"] and self.state["override"] < now + self.cfg.idle_seconds:
            self.state["override"] = None
        self.save_state()

    def deadline(self):
        return self.state["override"] or self.state["last_activity"] + self.cfg.idle_seconds

    def save_state(self):
        keep = {k: self.state[k] for k in ("woken_by_me", "last_activity", "override", "stores")}
        keep["holds"] = [h for h in self.holds.values() if h["persist"]]
        self.history.put("state", keep)

    def load_state(self):
        # Survive restarts: otherwise a restart forgets that wakeproxy woke the machine, and it
        # is never shut down.
        saved = self.history.get("state") or {}
        for h in saved.pop("holds", []):
            if not h["until"] or h["until"] > self.clock():
                self.holds[(h["source"], h["key"])] = h
        for k in ("woken_by_me", "last_activity", "override", "stores"):
            if k in saved:
                self.state[k] = saved[k]
        if self.state["woken_by_me"]:   # give a running machine at least 5 minutes after a restart
            self.state["last_activity"] = max(self.state["last_activity"],
                                              self.clock() - self.cfg.idle_seconds + 300)

    # --- the machine ------------------------------------------------------------------------

    def match(self, host, path):
        """The route for a request and the path to forward, and whether it was picked by hostname.
        A hostname match comes first and keeps the path as it is (for web apps with absolute
        paths); otherwise the path prefix decides and is stripped."""
        route = self.route_by_host.get((host or "").split(":")[0].lower())
        if route:
            return route, path, True
        route = self.route_for(path)
        if route is None:
            return None, path, False
        return route, path[len(route.prefix):] or "/", False

    def route_for(self, path):
        default = None
        for r in self.cfg.routes:
            if r.prefix is None:
                continue
            if not r.prefix:
                default = r
            elif path == r.prefix or path.startswith(r.prefix + "/"):
                return r
        return default

    async def route_alive(self, route):
        try:
            async with self.http.get(route.upstream + route.health, timeout=3) as r:
                if route.cache_health and r.status == 200:
                    body = await r.read()
                    entry = {"body": body.decode(errors="replace"), "content_type": r.content_type}
                    if self.health_cache.get(route.name) != entry:
                        self.health_cache[route.name] = entry
                        self.history.put("health:" + route.name, entry)
                return r.status < 500
        except Exception:
            return False

    def cached_health(self, route):
        if route.name not in self.health_cache:
            self.health_cache[route.name] = self.history.get("health:" + route.name)
        return self.health_cache[route.name]

    async def machine_up(self):
        for c in self.checks:
            try:
                if await c.check():
                    return True
            except Exception:
                log.debug("check %s failed", c.type, exc_info=True)
        return False

    async def ready(self, route_name):
        route = self.route_by_name.get(route_name) if route_name else None
        return await (self.route_alive(route) if route else self.machine_up())

    async def wake(self, trigger, ready=None):
        """Wake the machine if needed and wait until it answers: the route named `ready`, or the
        up checks. `trigger` ({"client", "route", "path"}) goes into the history and gets
        "woke": 1 when a wake was sent. Returns whether it is ready."""
        async with self.lock:                  # one waker at a time
            if await self.ready(ready):
                return True
            started = self.clock()
            info = {k: trigger.get(k) for k in ("client", "route", "path")}
            # Check live whether the machine itself is already on: a service being down on a
            # running machine is not a reason to send Wake-on-LAN.
            if ready and await self.machine_up():
                return await self._wait_for_service(ready, info, started)
            log.info("waking %s for %s", self.cfg.name, info)
            self.state["pc_up"] = False
            self.state["waking"] = {"since": started, "trigger": info}
            trigger["woke"] = 1
            error, sent = None, 0
            for i in range(self.wake_packets):
                if i:
                    await asyncio.sleep(self.wake_gap)
                failure = await self._send_wake()
                if failure is None:
                    sent += 1
                else:
                    error = failure
            if sent:
                error = None                   # one send that worked is enough
            self.history.event("wake", trigger=info, pc_was_up=False, wol_sent=sent > 0, error=error,
                               packets=sent)
            last_sent = self.clock()
            self.state["woken_by_me"] = True
            self.state["last_wol"] = started
            self.touch()
            try:
                while self.clock() < started + self.cfg.wake_timeout:
                    await asyncio.sleep(self.wake_poll)
                    if await self.ready(ready):
                        log.info("%s is up", ready or self.cfg.name)
                        self.history.event("wake_ok", seconds=round(self.clock() - started),
                                           route=ready or self.cfg.name, packets=sent)
                        self.touch()
                        return True
                    if self.wake_resend and self.clock() - last_sent >= self.wake_resend:
                        if ready and await self.machine_up():
                            last_sent = self.clock()
                            continue
                        last_sent = self.clock()
                        if await self._send_wake() is None:
                            sent += 1
                log.warning("%s did not answer within %ss", ready or self.cfg.name, self.cfg.wake_timeout)
                self.history.event("wake_failed", seconds=self.cfg.wake_timeout, route=ready or self.cfg.name,
                                   packets=sent)
                return False
            finally:
                self.state["waking"] = None

    async def _wait_for_service(self, route_name, info, started):
        """The machine is confirmed up, only `route_name` is not answering. Never send WoL:
        if the machine just came on (within `wake_timeout`), wait for the service to finish
        starting; otherwise fail right away so callers don't hang for `wake_timeout`."""
        was_off = self.state["pc_up"] is False
        self.state["pc_up"] = True
        self.services[route_name] = {"up": False, "checked": started}
        if was_off:
            self.state["pc_on_at"] = started
        boot_since = max(self.state["pc_on_at"], self.state["last_wol"])
        boot_deadline = boot_since + self.cfg.wake_timeout if boot_since else 0.0
        if started >= boot_deadline:
            log.warning("%s is not answering (%s is already on; no wake sent)", route_name, self.cfg.name)
            self._record_service_down(route_name, info, started)
            return False
        log.info("%s is already on; waiting for %s for %s", self.cfg.name, route_name, info)
        self.state["waiting"] = {"since": started, "route": route_name, "trigger": info}
        self.history.event("service_wait", trigger=info, route=route_name)
        try:
            while self.clock() < boot_deadline:
                await asyncio.sleep(self.wake_poll)
                if await self.ready(route_name):
                    log.info("%s is up", route_name)
                    self.services[route_name] = {"up": True, "checked": self.clock()}
                    self.history.event("service_ready", seconds=round(self.clock() - started),
                                       route=route_name)
                    self.touch()
                    return True
            waited = round(self.clock() - started)
            log.warning("%s did not answer within %ss (%s is already on)", route_name, waited, self.cfg.name)
            self._record_service_down(route_name, info, self.clock(), waited=waited)
            return False
        finally:
            self.state["waiting"] = None

    def _record_service_down(self, route_name, info, now, waited=None):
        """Record a service_down event, at most once per minute per route while callers retry."""
        if waited is None and now - self._last_service_down.get(route_name, -1e9) < 60:
            return
        self._last_service_down[route_name] = now
        self.history.event("service_down", trigger=info, route=route_name, waited=waited)

    async def _send_wake(self):
        """Send the wake once; returns the error text, or None when it was sent."""
        try:
            await self.power_on.power_on()
            return None
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:300]
            log.warning("wake failed: %s", error)
            return error

    def wake_soon(self, trigger, ready=None):
        if not self.state["waking"] and not self.state["waiting"]:
            self.spawn(self.wake(trigger, ready))

    async def shutdown(self, reason, force=False, by=None):
        log.warning("shutting %s down (%s)", self.cfg.name, reason)
        error = None
        try:
            await self.power_off.power_off(force)
        except Exception as e:
            error = f"{e}"[:300] or type(e).__name__
        self.history.event("shutdown", reason=reason, forced=force, by=by, ok=error is None, error=error)
        if error is None:
            self.state.update(woken_by_me=False, override=None, shutting_down=self.clock())
        else:
            log.warning("shutdown failed: %s", error)
            self.state["override"] = None
            self.state["last_activity"] = self.clock() - self.cfg.idle_seconds + 300   # retry in 5 min
        self.save_state()
        return error

    # --- controls (the status page and MQTT) -------------------------------------------------
    # Each raises ActionRefused when it can't be done; `by` is who asked, for the history.

    def set_timer(self, action, minutes, by):
        """"set": shut down in `minutes` (also puts the machine under management); "extend" /
        "shorten": move the shutdown time; "reset": back to the idle timer."""
        st, now = self.state, self.clock()
        if not st["pc_up"]:
            raise ActionRefused(f"{self.cfg.name} is off")
        if not 0 <= minutes <= 24 * 60:
            raise ActionRefused("minutes must be between 0 and 1440", 400)
        if action == "set":
            st["woken_by_me"] = True
            st["override"] = now + max(minutes, 1) * 60
        elif not st["woken_by_me"]:
            raise ActionRefused("no timer is running")
        elif action == "extend":
            st["override"] = max(self.deadline(), now) + minutes * 60
        elif action == "shorten":
            st["override"] = max(now + 60, self.deadline() - minutes * 60)
        elif action == "reset":
            st["override"] = None
        else:
            raise ActionRefused("unknown action", 400)
        self.save_state()
        self.history.event("timer", action=action, minutes=minutes, by=by, deadline=self.deadline())

    def set_auto_off(self, on, by):
        """On: shut down when idle (the idle timer starts now). Off: keep the machine on."""
        if on and not self.state["pc_up"]:
            raise ActionRefused(f"{self.cfg.name} is off")
        self.state.update(woken_by_me=on, override=None)
        if on:
            self.state["last_activity"] = self.clock()
        self.save_state()
        self.history.event("auto_off", on=on, by=by)

    async def shutdown_now(self, by, reason, force=False):
        """Shut down at once. Refused while something holds the machine, unless `force`
        (which also forces the shutdown, as the person asking has accepted that)."""
        if not self.state["pc_up"]:
            raise ActionRefused(f"{self.cfg.name} is off")
        held = self.active_holds()
        if held and not force:
            raise ActionRefused("kept on by: " + "; ".join(f"{h['source']}: {h['label']}" for h in held))
        error = await self.shutdown(reason, force=force, by=by)
        if error:
            raise ActionRefused(error, 502)

    def wake_now(self, by, via):
        """Wake in the background; `via` ("status page", "MQTT") goes into the history."""
        if self.state["pc_up"]:
            raise ActionRefused(f"{self.cfg.name} is already on")
        self.wake_soon({"client": by, "route": via, "path": ""})

    # --- loops ------------------------------------------------------------------------------

    async def watchdog_tick(self):
        self.expire_holds()
        st = self.state
        if not st["woken_by_me"] or not st["pc_up"] or st["shutting_down"] or st["waking"] or st["waiting"]:
            return
        if self.active_holds() or self.clock() < self.deadline():
            return
        for src in self.sources:              # last chance to object, e.g. someone at the machine
            await src.before_shutdown()
        if self.active_holds():
            return
        force = any(src.force_shutdown for src in self.sources)
        if st["override"]:
            await self.shutdown("timer set on the status page ran out", force=force)
        else:
            await self.shutdown("idle for %s minutes" % round(self.cfg.idle_seconds / 60), force=force)

    async def monitor_tick(self, misses):
        """Tracks whether the machine and its services are up and records on/off changes.
        Returns the number of failed checks in a row."""
        now = self.clock()
        up = await self.machine_up()
        misses = 0 if up else misses + 1
        was = self.state["pc_up"]
        # two misses in a row before calling it off, so a hiccup doesn't count
        new = up or (False if was is None or misses >= 2 else was)
        if was is None:
            self.history.event("proxy_start", pc_up=new, managed=self.state["woken_by_me"])
            if not new:
                self.state["woken_by_me"], self.state["override"] = False, None
                self.save_state()
        elif new and not was:
            self.state["pc_on_at"] = now
            by = ("wakeproxy" if now - self.state["last_wol"] < self.cfg.wake_timeout + 120
                  else "outside wakeproxy")
            self.history.event("pc_on", by=by)
        elif was and not new:
            by = ("wakeproxy" if self.state["shutting_down"] and now - self.state["shutting_down"] < 900
                  else "outside wakeproxy")
            self.history.event("pc_off", by=by)
            for src in self.sources:
                try:
                    src.on_machine_off(by)
                except Exception:
                    log.exception("source %s", src.name)
            self.state.update(woken_by_me=False, override=None, shutting_down=None, pc_on_at=0.0)
            self.save_state()
        self.state["pc_up"] = new

        if self.state["shutting_down"] and new and now - self.state["shutting_down"] > 600:
            self.history.event("shutdown_incomplete", minutes=10)
            self.state["shutting_down"] = None

        for route in self.cfg.routes:
            self.services[route.name] = {"up": new and await self.route_alive(route), "checked": now}
        return misses

    async def _loop(self, what, interval, step):
        while True:
            try:
                await step()
            except Exception:
                log.exception(what)
            await asyncio.sleep(interval() if callable(interval) else interval)

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def start(self):
        self.lock = asyncio.Lock()
        self.http = ClientSession()
        self.load_state()
        misses = 0

        async def monitor():
            nonlocal misses
            misses = await self.monitor_tick(misses)

        async def prune():
            self.history.prune(self.cfg.request_days, self.cfg.event_days)

        self.spawn(self._loop("watchdog", self.watchdog_interval, self.watchdog_tick))
        self.spawn(self._loop("monitor", self.monitor_interval, monitor))
        self.spawn(self._loop("prune", 3600, prune))
        for src in self.sources:
            self.spawn(self._loop("source " + src.name, src.interval, src.poll))

    async def stop(self):
        for t in list(self.tasks):
            t.cancel()
        for p in [self.power_on, self.power_off, *self.checks, *self.sources]:
            try:
                await p.close()
            except Exception:
                pass
        if self.http:
            await self.http.close()

    # --- status -----------------------------------------------------------------------------

    def status(self):
        managed, held = self.state["woken_by_me"], self.active_holds()
        return {
            "now": self.clock(),
            "started": self.state["started"],
            "machine": {"name": self.cfg.name, "wake": self.power_on.describe(),
                        "shutdown": self.power_off.describe()},
            "pc": {"up": self.state["pc_up"], "waking": self.state["waking"],
                   "waiting": self.state["waiting"],
                   "shutting_down": self.state["shutting_down"]},
            "managed": managed,
            "timer": {"deadline": self.deadline() if managed and not held else None,
                      "override": self.state["override"] if managed else None,
                      "last_activity": self.state["last_activity"] or None},
            "holds": [{k: h[k] for k in ("source", "label", "detail", "since", "until")} for h in held],
            "services": [{"name": r.name, "upstream": r.upstream, "hosts": r.hosts,
                          **self.services.get(r.name, {"up": None, "checked": None})}
                         for r in self.cfg.routes],
            "sources": [{"name": s.name, "type": s.type, "wakes": s.wakes, "route": s.route, **s.status()}
                        for s in self.sources],
            "config": {"idle_seconds": self.cfg.idle_seconds, "wake_timeout": self.cfg.wake_timeout,
                       "history_days": self.cfg.request_days,
                       "wake_sources": [s.name for s in self.sources if getattr(s, "wakes", True)]},
        }
