"""The central's acknowledge (0x0A): LOG and keep-alive must get one.

A fake central on localhost answers frames like the real one, or stays
silent, so the client's reaction to a missing acknowledge can be checked.

Run with:
    pytest tests/test_ack.py -v
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components" / "teletask"))

import client as client_mod  # noqa: E402
from client import (  # noqa: E402
    CMD_KEEP_ALIVE,
    CMD_LOG,
    CMD_SET,
    FunctionCode,
    TeletaskClient,
    TeletaskNoAckError,
    TeletaskNotConnectedError,
)


class FakeCentral:
    """Acknowledges every frame, unless its command is in ``silent``."""

    def __init__(self, *, silent: set[int] | None = None, ack_delay: float = 0.0) -> None:
        self.silent = silent or set()
        self.ack_delay = ack_delay
        self.received: list[tuple[float, bytes]] = []
        self.acked: list[tuple[float, bytes]] = []
        self.writers: list[asyncio.StreamWriter] = []
        self.server: asyncio.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in self.writers:
            writer.close()
        self.server.close()

    def commands(self) -> list[int]:
        return [frame[2] for _, frame in self.received]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.append(writer)
        buf = b""
        while data := await reader.read(1024):
            buf += data
            while len(buf) >= 2 and len(buf) >= buf[1] + 1:
                total = buf[1] + 1
                frame, buf = buf[:total], buf[total:]
                self.received.append((time.monotonic(), frame))
                if frame[2] in self.silent:
                    continue
                if self.ack_delay:
                    await asyncio.sleep(self.ack_delay)
                writer.write(b"\x0a")
                await writer.drain()
                self.acked.append((time.monotonic(), frame))


@pytest.fixture
def short_ack(monkeypatch):
    monkeypatch.setattr(client_mod, "ACK_TIMEOUT", 0.3)
    monkeypatch.setattr(client_mod, "HANDSHAKE_TIMEOUT", 0.3)


async def _connected(central: FakeCentral, disconnects: list | None = None) -> TeletaskClient:
    port = await central.start()
    client = TeletaskClient(
        "127.0.0.1", port, lambda _: None,
        (lambda: disconnects.append(True)) if disconnects is not None else None,
    )
    assert await client.connect()
    return client


async def test_handshake_waits_for_its_acknowledge():
    central = FakeCentral()
    client = await _connected(central)
    try:
        assert central.commands() == [CMD_KEEP_ALIVE]
        assert len(central.acked) == 1
    finally:
        await client.disconnect()
        await central.stop()


async def test_handshake_without_acknowledge_is_a_failed_connect(short_ack):
    central = FakeCentral(silent={CMD_KEEP_ALIVE})
    port = await central.start()
    disconnects: list = []
    client = TeletaskClient("127.0.0.1", port, lambda _: None, lambda: disconnects.append(True))
    try:
        assert await client.connect() is False
        assert not client.connected
        assert "no acknowledge" in client.last_error
        # A failed connect, not a lost connection: the hub's retry loop owns it.
        assert disconnects == []
    finally:
        await central.stop()


async def test_log_subscribe_with_acknowledge():
    central = FakeCentral()
    client = await _connected(central)
    try:
        await client.log_subscribe(FunctionCode.RELAY)
        assert central.commands() == [CMD_KEEP_ALIVE, CMD_LOG]
        assert client.connected
    finally:
        await client.disconnect()
        await central.stop()


async def test_log_without_acknowledge_drops_the_connection(short_ack):
    central = FakeCentral(silent={CMD_LOG})
    disconnects: list = []
    client = await _connected(central, disconnects)
    try:
        with pytest.raises(TeletaskNoAckError):
            await client.log_subscribe(FunctionCode.RELAY)
        await asyncio.sleep(0.1)  # the receive loop sees the socket close
        assert not client.connected
        assert disconnects == [True]
        assert client.last_error == "no acknowledge for LOG RELAY"
    finally:
        await central.stop()


async def test_log_while_disconnected_raises():
    client = TeletaskClient("127.0.0.1", 1, lambda _: None)
    with pytest.raises(TeletaskNotConnectedError):
        await client.log_subscribe(FunctionCode.RELAY)


async def test_keep_alive_without_acknowledge_drops_the_connection(short_ack, monkeypatch):
    monkeypatch.setattr(client_mod, "KEEP_ALIVE_INTERVAL", 0.05)
    central = FakeCentral()
    disconnects: list = []
    client = await _connected(central, disconnects)
    try:
        central.silent.add(CMD_KEEP_ALIVE)  # the handshake was acknowledged
        for _ in range(50):
            if disconnects:
                break
            await asyncio.sleep(0.05)
        assert disconnects == [True]
        assert client.last_error == "no acknowledge for KEEP_ALIVE"
    finally:
        await central.stop()


async def test_no_frame_is_written_between_a_log_and_its_acknowledge():
    """Else that frame's acknowledge could be counted for the LOG."""
    central = FakeCentral(ack_delay=0.2)
    client = await _connected(central)
    try:
        log = asyncio.create_task(client.log_subscribe(FunctionCode.RELAY))
        await asyncio.sleep(0.05)  # the LOG is on the wire, its ack is pending
        await client.set_state(FunctionCode.RELAY, 1, 255)
        await log
        await asyncio.sleep(0.3)
        log_acked = next(t for t, f in central.acked if f[2] == CMD_LOG)
        set_received = next(t for t, f in central.received if f[2] == CMD_SET)
        assert set_received >= log_acked
    finally:
        await client.disconnect()
        await central.stop()


async def test_lost_connection_ends_the_wait_at_once():
    central = FakeCentral(silent={CMD_LOG})
    client = await _connected(central)
    try:
        log = asyncio.create_task(client.log_subscribe(FunctionCode.RELAY))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        client._handle_disconnect()
        with pytest.raises(TeletaskNotConnectedError):
            await log
        assert time.monotonic() - started < 0.5  # not the 2 s timeout
    finally:
        await central.stop()
