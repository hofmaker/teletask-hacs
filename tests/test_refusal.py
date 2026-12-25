"""Connection refusal (0x0E), handshake and cleanup - no central required.

A small asyncio server plays the central. The byte sequences are the ones a
Palas (PROSOFT 5.0.272) sent on 01/12/2026:
  test period expired, or another client holds the connection:
                                02 04 0E 00 14, then a TCP reset
  still starting after reboot:  02 04 0E 03 17, then a TCP reset
  accepted:                     0A (ACK), connection stays open

Run with:
    pytest tests/test_refusal.py -v
"""
from __future__ import annotations

import asyncio
import socket
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components" / "teletask"))

import client as client_mod  # noqa: E402
from client import TeletaskClient  # noqa: E402

REFUSE_LICENSE = bytes([0x02, 0x04, 0x0E, 0x00, 0x14])
REFUSE_STARTING = bytes([0x02, 0x04, 0x0E, 0x03, 0x17])
ACK = bytes([0x0A])


class FakeCentral:
    """Answers each new connection with the next behaviour in the list."""

    def __init__(self, *behaviours: str) -> None:
        self.behaviours = list(behaviours)
        self.connections: list[asyncio.StreamWriter] = []
        self.closed = 0
        self.server: asyncio.base_events.Server | None = None
        self.port = 0

    async def __aenter__(self) -> "FakeCentral":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        for writer in self.connections:
            writer.close()
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections.append(writer)
        behaviour = self.behaviours.pop(0) if self.behaviours else "accept"
        await reader.read(3)  # the KEEP_ALIVE handshake
        if behaviour == "refuse_license":
            writer.write(REFUSE_LICENSE)
            await writer.drain()
            _reset(writer)
            return
        if behaviour == "refuse_starting":
            writer.write(REFUSE_STARTING)
            await writer.drain()
            _reset(writer)
            return
        if behaviour == "reset":
            _reset(writer)
            return
        if behaviour == "accept":
            writer.write(ACK)
            await writer.drain()
        # "accept" and "silent": keep the connection open until the client closes it.
        while await reader.read(256):
            pass
        self.closed += 1


def _reset(writer: asyncio.StreamWriter) -> None:
    """Close with a TCP RST, like the central does after a refusal."""
    sock = writer.get_extra_info("socket")
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    writer.close()


def _client(port: int, on_disconnect=None) -> TeletaskClient:
    return TeletaskClient(
        "127.0.0.1", port, lambda _: None, on_disconnect, send_checksum=False
    )


async def test_refusal_without_licence_fails_connect():
    async with FakeCentral("refuse_license") as central:
        client = _client(central.port)
        assert await client.connect() is False
        assert client.connected is False
        assert client.refusal_code == 0x00
        assert client.license_refused is True
        assert "DoIP licence" in client.last_error
        assert "3-day test period" in client.last_error
        assert "already uses the connection" in client.last_error


async def test_refusal_while_starting_is_not_a_licence_problem():
    async with FakeCentral("refuse_starting") as central:
        client = _client(central.port)
        assert await client.connect() is False
        assert client.refusal_code == 0x03
        assert client.license_refused is False
        assert "starting up" in client.last_error


async def test_reset_right_after_connect_fails_connect():
    async with FakeCentral("reset") as central:
        client = _client(central.port)
        assert await client.connect() is False
        assert client.refusal_code is None
        assert "right after connecting" in client.last_error


async def test_ack_accepts_and_clears_previous_refusal():
    async with FakeCentral("refuse_license", "accept") as central:
        client = _client(central.port)
        assert await client.connect() is False
        assert await client.connect() is True
        assert client.connected is True
        assert client.refusal_code is None
        assert client.last_error is None
        await client.disconnect()


async def test_silent_central_is_a_failed_connect(monkeypatch):
    monkeypatch.setattr(client_mod, "HANDSHAKE_TIMEOUT", 0.2)
    async with FakeCentral("silent") as central:
        client = _client(central.port)
        assert await client.connect() is False
        assert "no acknowledge" in client.last_error


async def test_new_connect_closes_the_old_socket():
    async with FakeCentral("accept", "accept") as central:
        client = _client(central.port)
        assert await client.connect() is True
        first_reader = client._reader
        assert await client.connect() is True
        assert client._reader is not first_reader
        await asyncio.sleep(0.1)
        assert central.closed == 1  # the first connection was closed, not left open
        await client.disconnect()
        await asyncio.sleep(0.1)
        assert central.closed == 2


async def test_drop_closes_socket_and_calls_back_once():
    calls: list[str | None] = []
    async with FakeCentral("accept") as central:
        client = _client(central.port, lambda: calls.append(client.last_error))
        assert await client.connect() is True
        central.connections[0].close()  # central drops the connection
        await asyncio.sleep(0.2)
        assert client.connected is False
        assert client._writer is None
        assert client._keep_alive_task is None
        assert len(calls) == 1
        assert calls[0]  # a reason is known


async def test_background_send_while_disconnected_does_not_warn(caplog):
    client = _client(1)
    with caplog.at_level("WARNING"):
        await client.groupget(1, 1)   # background traffic: debug only, no error
    assert "Cannot send" not in caplog.text


async def test_user_command_while_disconnected_raises():
    client = _client(1)
    with pytest.raises(client_mod.TeletaskNotConnectedError):
        await client.set_state(1, 1, 255)


def test_refusal_frame_in_stream_is_recorded():
    client = _client(1)
    event, consumed = client._parse_frame(bytearray(REFUSE_LICENSE))
    assert event is None
    assert consumed == len(REFUSE_LICENSE)
    assert client.license_refused is True
