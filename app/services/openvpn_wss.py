"""Loopback transport for DataGate OpenVPN profile checks over WSS."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from collections.abc import AsyncGenerator, Coroutine
from concurrent.futures import Future
from contextlib import asynccontextmanager
from threading import Thread
from typing import Any, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

logger = logging.getLogger(__name__)
_RELAY_CHUNK = 64 * 1024
_MAX_UDP_PAYLOAD = 65_507
_INLINE_BLOCK = re.compile(r"<([\w-]+)>")
_PROFILE_OPTIONS = re.compile(r"""^\s*(?:--)?(remote|proto)(?:\s+|$)([^#;]*)""", re.I)
_Datagram = tuple[bytes, tuple[str, int]]
_PumpResult = TypeVar("_PumpResult")


def validate_wss_url(value: str) -> str:
    value = value.strip()
    parsed = urlsplit(value)
    if (
        parsed.scheme != "wss"
        or not parsed.hostname
        or parsed.port == 0
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or any(char.isspace() for char in value)
    ):
        raise ValueError("OpenVPN proxy URL must use wss:// with a host and without credentials or a fragment")
    return value


def loopback_profile(config_text: str, port: int) -> tuple[str, bool]:
    """Replace the profile's remotes with one IPv4 loopback endpoint."""
    config_lines: list[str] = []
    inline_block: str | None = None
    proto = "udp"
    remote_protocols: list[str | None] = []
    for line in config_text.splitlines():
        stripped = line.strip()
        if inline_block:
            config_lines.append(line)
            if stripped.lower() == f"</{inline_block}>":
                inline_block = None
            continue
        opening = _INLINE_BLOCK.fullmatch(stripped)
        if opening:
            inline_block = opening[1].lower()
            if inline_block == "connection":
                raise ValueError("OpenVPN WSS requires a profile with top-level remote directives")
            config_lines.append(line)
            continue
        directive = stripped.split(maxsplit=1)[0].removeprefix("--").lower() if stripped else ""
        if directive in {"config", "http-proxy", "socks-proxy", "remote-random-hostname"}:
            raise ValueError(f"OpenVPN WSS does not support the {directive} directive")
        option = _PROFILE_OPTIONS.match(line)
        if not option:
            config_lines.append(line)
            continue
        args = option[2].split()
        if not args:
            raise ValueError(f"OpenVPN profile has an empty {option[1]} directive")
        if option[1].lower() == "proto":
            proto = args[0].lower()
        else:
            remote_protocols.append(args[2].lower() if len(args) > 2 else None)

    def local_proto(protocol: str) -> str:
        family = protocol.replace("tcp4", "tcp").replace("tcp6", "tcp")
        if family in {"tcp", "tcp-client"}:
            return "tcp-client"
        if family in {"udp", "udp4", "udp6"}:
            return "udp"
        raise ValueError(f"Unsupported OpenVPN WSS profile protocol: {protocol}")

    if not remote_protocols:
        raise ValueError("OpenVPN WSS profile requires a remote directive")
    protocols = {local_proto(remote_proto or proto) for remote_proto in remote_protocols}
    if len(protocols) != 1:
        raise ValueError("OpenVPN WSS profile cannot mix TCP and UDP remotes")
    transport = protocols.pop()
    return "\n".join([f"proto {transport}", f"remote 127.0.0.1 {port}", *config_lines, ""]), transport == "udp"


class OpenVpnWssBridge:
    def __init__(self, config_text: str, url: str) -> None:
        url = validate_wss_url(url)
        _, self._udp = loopback_profile(config_text, 0)
        if self._udp:
            parsed = urlsplit(url)
            query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if key != "mode"]
            query.append(("mode", "udp"))
            url = urlunsplit(parsed._replace(query=urlencode(query)))
        self._url = url
        self.last_error: str | None = None
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM if self._udp else socket.SOCK_STREAM)
        self._stop: Future[None] = Future()
        try:
            self._socket.bind(("127.0.0.1", 0))
            if not self._udp:
                self._socket.listen()
            self._socket.setblocking(False)
            self.config_text, _ = loopback_profile(config_text, self._socket.getsockname()[1])
            self._thread = Thread(target=self._run_thread, daemon=True, name="openvpn-wss")
            self._thread.start()
        except BaseException:
            self._socket.close()
            raise

    def close(self) -> None:
        if not self._stop.done():
            self._stop.set_result(None)
        self._thread.join()

    def _run_thread(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        with self._socket:
            relay = asyncio.create_task(self._serve())
            try:
                await asyncio.wait((relay, asyncio.wrap_future(self._stop)), return_when=asyncio.FIRST_COMPLETED)
            finally:
                relay.cancel()
                await asyncio.gather(relay, return_exceptions=True)

    async def _serve(self) -> None:
        loop = asyncio.get_running_loop()
        next_datagram: _Datagram | None = None
        while True:
            try:
                if self._udp:
                    datagram = next_datagram or await loop.sock_recvfrom(self._socket, _MAX_UDP_PAYLOAD)
                    next_datagram = None
                    async with self._connect() as ws:
                        next_datagram = await self._relay_udp(ws, datagram)
                else:
                    local, _ = await loop.sock_accept(self._socket)
                    with local:
                        local.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        async with self._connect() as ws:
                            await self._relay_tcp(ws, local)
            except (OSError, ValueError, WebSocketException) as exc:
                self.last_error = f"HTTP {exc.response.status_code}" if isinstance(exc, InvalidStatus) else type(exc).__name__
                logger.warning("OpenVPN WSS proxy session ended: %s", self.last_error)

    @asynccontextmanager
    async def _connect(self) -> AsyncGenerator[ClientConnection]:
        async with connect(self._url, proxy=None, compression=None, close_timeout=1) as ws:
            self.last_error = None
            try:
                yield ws
            finally:
                await ws.close()

    async def _relay_tcp(self, ws: ClientConnection, local: socket.socket) -> None:
        loop = asyncio.get_running_loop()

        async def send() -> None:
            while data := await loop.sock_recv(local, _RELAY_CHUNK):
                await ws.send(data)

        async def receive() -> None:
            async for data in ws:
                if not isinstance(data, bytes):
                    raise ValueError("Expected binary OpenVPN WebSocket data")
                await loop.sock_sendall(local, data)

        await _relay_until_closed(send(), receive())

    async def _relay_udp(self, ws: ClientConnection, datagram: _Datagram) -> _Datagram | None:
        loop = asyncio.get_running_loop()
        first_packet, peer = datagram

        async def send() -> _Datagram:
            data = first_packet
            while True:
                if data:
                    await ws.send(len(data).to_bytes(2, "big") + data)
                data, source = await loop.sock_recvfrom(self._socket, _MAX_UDP_PAYLOAD)
                if source != peer:
                    return data, source

        async def receive() -> None:
            async for data in ws:
                if not isinstance(data, bytes):
                    raise ValueError("Expected binary OpenVPN WebSocket data")
                offset = 0
                while offset < len(data):
                    if len(data) - offset < 2:
                        raise ValueError("Truncated OpenVPN UDP WebSocket frame length")
                    size = int.from_bytes(data[offset : offset + 2], "big")
                    offset += 2
                    if not 0 < size <= _MAX_UDP_PAYLOAD or size > len(data) - offset:
                        raise ValueError("Invalid OpenVPN UDP WebSocket frame length")
                    await loop.sock_sendto(self._socket, data[offset : offset + size], peer)
                    offset += size

        return await _relay_until_closed(send(), receive())


async def _relay_until_closed(
    send: Coroutine[Any, Any, _PumpResult], receive: Coroutine[Any, Any, None],
) -> _PumpResult | None:
    outgoing = asyncio.create_task(send)
    incoming = asyncio.create_task(receive)
    pumps = (outgoing, incoming)
    try:
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        if incoming in done:
            incoming.result()
        return outgoing.result() if outgoing in done else None
    except ConnectionClosed:
        return None
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
