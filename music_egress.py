"""Routes for reaching YouTube when the server's own IP is blocked.

The server's own connection is always tried first. While YouTube blocks it,
yt-dlp requests go through local wireproxy (Cloudflare WARP) HTTP proxies in
the configured order. A blocked proxy route is restarted for a new exit IP a
few times before it is skipped. Stream URLs are bound to the IP that resolved
them, so FFmpeg must fetch the audio through the same route.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import discord

from music_config import (
    PROJECT_DIR,
    WIREPROXY_PATH,
    YOUTUBE_CIRCUIT_BREAKER_SECONDS,
    YOUTUBE_FALLBACK_MAX_RECONNECTS,
    YOUTUBE_FALLBACK_WIREPROXY_CONFIGS,
    logger,
)
from music_models import STREAM_PROXY_INFO_KEY

WARP_TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
ROUTE_READY_TIMEOUT_SECONDS = 20.0
ROUTE_READY_CHECK_TIMEOUT_SECONDS = 5.0
ROUTE_STOP_TIMEOUT_SECONDS = 5.0
ROUTE_PID_DIR = PROJECT_DIR / "logs"


def read_wireproxy_http_proxy(config_path: Path) -> str:
    section = ""
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().casefold()
            continue
        if section != "http" or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key.casefold() == "bindaddress" and value:
            return f"http://{value}"
    raise ValueError(f"{config_path} has no [http] BindAddress.")


def with_proxy(options: dict, proxy: str | None) -> dict:
    if proxy is None:
        return options
    return {**options, "proxy": proxy}


def stamp_stream_proxy(info: dict, proxy: str | None) -> None:
    info[STREAM_PROXY_INFO_KEY] = proxy
    for entry in info.get("entries") or []:
        if isinstance(entry, dict):
            stamp_stream_proxy(entry, proxy)


def check_route_exit_ip(proxy: str, timeout: float) -> str | None:
    """Return the exit IP once the proxy reaches the internet, else None."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    )
    try:
        with opener.open(WARP_TRACE_URL, timeout=timeout) as response:
            body = response.read(4096).decode("utf-8", errors="replace")
    except Exception:
        return None
    for line in body.splitlines():
        if line.startswith("ip="):
            return line[3:].strip() or "unknown"
    return "unknown"


@dataclass
class EgressRoute:
    name: str
    proxy: str | None = None
    config_path: Path | None = None
    blocked_until: float = 0.0
    reconnects: int = 0
    process: subprocess.Popen | None = field(default=None, repr=False)

    @property
    def managed(self) -> bool:
        return self.config_path is not None


class YouTubeEgress:
    def __init__(
        self,
        fallback_routes: list[EgressRoute],
        *,
        wireproxy_path: Path = WIREPROXY_PATH,
        block_seconds: float = YOUTUBE_CIRCUIT_BREAKER_SECONDS,
        max_reconnects: int = YOUTUBE_FALLBACK_MAX_RECONNECTS,
        clock: Callable[[], float] = time.monotonic,
        exit_ip_check: Callable[[str, float], str | None] = check_route_exit_ip,
    ) -> None:
        self.routes = [EgressRoute("direct"), *fallback_routes]
        self.wireproxy_path = wireproxy_path
        self.block_seconds = block_seconds
        self.max_reconnects = max_reconnects
        self.clock = clock
        self.exit_ip_check = exit_ip_check
        self.lock = asyncio.Lock()

    @classmethod
    def from_config(cls) -> YouTubeEgress:
        routes: list[EgressRoute] = []
        for config_path in YOUTUBE_FALLBACK_WIREPROXY_CONFIGS:
            try:
                proxy = read_wireproxy_http_proxy(config_path)
            except (OSError, ValueError) as error:
                logger.error("Ignoring YouTube fallback route %s: %s", config_path, error)
                continue
            routes.append(EgressRoute(config_path.stem, proxy, config_path))
        if routes and not WIREPROXY_PATH.is_file():
            logger.error(
                "wireproxy was not found at %s; YouTube fallback routes are disabled",
                WIREPROXY_PATH,
            )
            routes = []
        if routes:
            logger.info(
                "YouTube fallback routes: %s",
                ", ".join(f"{route.name}={route.proxy}" for route in routes),
            )
        return cls(routes)

    @property
    def has_fallback(self) -> bool:
        return len(self.routes) > 1

    def next_route(self) -> EgressRoute | None:
        now = self.clock()
        for route in self.routes:
            if route.blocked_until <= now:
                return route
        return None

    def retry_after_seconds(self) -> int:
        now = self.clock()
        remaining = min(route.blocked_until for route in self.routes) - now
        return max(1, int(remaining + 0.999))

    async def acquire(self) -> EgressRoute | None:
        async with self.lock:
            while (route := self.next_route()) is not None:
                if not route.managed or self._is_running(route):
                    return route
                if await self._start(route):
                    return route
                route.blocked_until = self.clock() + self.block_seconds
                logger.error(
                    "YouTube fallback route %s could not start; skipping it for %s seconds",
                    route.name,
                    self.block_seconds,
                )
            return None

    async def report_block(self, route: EgressRoute, error: BaseException) -> None:
        reason = str(error).splitlines()[0][:200] if str(error) else type(error).__name__
        async with self.lock:
            if route.managed and route.reconnects < self.max_reconnects:
                route.reconnects += 1
                logger.warning(
                    "YouTube blocked route %s; reconnecting for a new exit IP (%s/%s): %s",
                    route.name,
                    route.reconnects,
                    self.max_reconnects,
                    reason,
                )
                await self._stop(route)
                if await self._start(route):
                    return
            route.blocked_until = self.clock() + self.block_seconds
            route.reconnects = 0
            logger.error(
                "YouTube blocked route %s; skipping it for %s seconds: %s",
                route.name,
                self.block_seconds,
                reason,
            )

    def report_success(self, route: EgressRoute) -> None:
        route.reconnects = 0

    def stop_all(self) -> None:
        for route in self.routes:
            if route.managed:
                self._terminate(route)

    @staticmethod
    def _is_running(route: EgressRoute) -> bool:
        return route.process is not None and route.process.poll() is None

    def _pid_file(self, route: EgressRoute) -> Path:
        return ROUTE_PID_DIR / f"wireproxy-{route.name}.pid"

    def _kill_stale_process(self, route: EgressRoute) -> None:
        # A previous bot process may have died without stopping its proxy,
        # which would still hold the proxy port.
        pid_file = self._pid_file(route)
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError):
            return
        if b"wireproxy" not in cmdline or str(route.config_path).encode() not in cmdline:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + ROUTE_STOP_TIMEOUT_SECONDS
        while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
            time.sleep(0.1)

    def _spawn(self, route: EgressRoute) -> None:
        assert route.config_path is not None
        self._kill_stale_process(route)
        route.process = subprocess.Popen(
            [str(self.wireproxy_path), "-s", "-c", str(route.config_path)],
            cwd=str(route.config_path.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ROUTE_PID_DIR.mkdir(parents=True, exist_ok=True)
            self._pid_file(route).write_text(str(route.process.pid), encoding="utf-8")
        except OSError as error:
            logger.warning("Could not record wireproxy pid for %s: %s", route.name, error)

    async def _start(self, route: EgressRoute) -> bool:
        assert route.proxy is not None
        try:
            await asyncio.to_thread(self._spawn, route)
        except OSError as error:
            logger.error("Could not start wireproxy for %s: %s", route.name, error)
            route.process = None
            return False

        deadline = time.monotonic() + ROUTE_READY_TIMEOUT_SECONDS
        while time.monotonic() < deadline and self._is_running(route):
            exit_ip = await asyncio.to_thread(
                self.exit_ip_check,
                route.proxy,
                ROUTE_READY_CHECK_TIMEOUT_SECONDS,
            )
            if exit_ip:
                logger.info(
                    "YouTube fallback route %s ready: exit_ip=%s",
                    route.name,
                    exit_ip,
                )
                return True
            await asyncio.sleep(1.0)

        logger.error("YouTube fallback route %s did not become ready", route.name)
        await self._stop(route)
        return False

    async def _stop(self, route: EgressRoute) -> None:
        await asyncio.to_thread(self._terminate, route)

    def _terminate(self, route: EgressRoute) -> None:
        process = route.process
        route.process = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=ROUTE_STOP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        try:
            self._pid_file(route).unlink()
        except OSError:
            pass


class ProxiedFFmpegOpusAudio(discord.FFmpegOpusAudio):
    """FFmpegOpusAudio that fetches the stream through an HTTP proxy.

    FFmpeg 4.x ignores the -http_proxy option for https inputs but honours
    the http_proxy environment variable, and discord.py has no env argument.
    """

    def __init__(self, source: str, *, http_proxy: str, **kwargs: Any) -> None:
        self._http_proxy = http_proxy
        super().__init__(source, **kwargs)

    def _spawn_process(self, args: Any, **subprocess_kwargs: Any) -> subprocess.Popen:
        env = dict(subprocess_kwargs.pop("env", None) or os.environ)
        env["http_proxy"] = self._http_proxy
        return super()._spawn_process(args, env=env, **subprocess_kwargs)
