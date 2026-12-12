"""Mahalliy Asterisk FastAGI va AudioSocket ulanishlarini bog'laydi."""

import asyncio
import logging
from contextlib import suppress
from time import monotonic
from typing import Protocol
from uuid import UUID, uuid4

from django.db import DatabaseError, connections
from google.genai.errors import APIError
from websockets.exceptions import WebSocketException

from .audio import (
    CALL_ID,
    DTMF,
    HANGUP,
    PCM_8KHZ,
    AudioPlayback,
    PcmResampler,
    ProtocolError,
    packet,
    read_packet,
)
from .sales import CallSales

LOGGER = logging.getLogger("call_operator")
TIMEOUT = 5
UUID_BYTES = 16
MAX_CALL_SECONDS = 30 * 60


class LiveAudio(Protocol):
    async def run(
        self, sales: CallSales, incoming: asyncio.Queue[bytes], playback: AudioPlayback
    ) -> None: ...


def _open_sales(sales: CallSales) -> bool:
    try:
        return sales.open()
    finally:
        connections.close_all()


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with suppress(ConnectionError):
        await writer.wait_closed()


class PhoneServer:
    def __init__(self, live: LiveAudio, max_calls: int) -> None:
        self.live = live
        self.max_calls = max_calls
        self.pending: dict[UUID, tuple[str, float]] = {}
        self.active = 0

    async def register(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """FastAGI Caller ID ni olib, AudioSocket uchun bir martalik UUID qaytaradi."""
        call_id: UUID | None = None
        try:
            async with asyncio.timeout(TIMEOUT):
                fields = await self._agi_fields(reader)
                now = monotonic()
                self.pending = {key: value for key, value in self.pending.items() if value[1] > now}
                if (
                    fields.get("agi_network_script") != "call-operator"
                    or self.active + len(self.pending) >= self.max_calls
                ):
                    return
                call_id = uuid4()
                self.pending[call_id] = (fields.get("agi_callerid", ""), now + TIMEOUT)
                writer.write(f'SET VARIABLE CALL_OPERATOR_UUID "{call_id}"\n'.encode())
                await writer.drain()
                if not (await reader.readline()).startswith(b"200 result=1"):
                    self.pending.pop(call_id, None)
        except (TimeoutError, ConnectionError, ValueError):
            if call_id is not None:
                self.pending.pop(call_id, None)
        finally:
            await _close(writer)

    @staticmethod
    async def _agi_fields(reader: asyncio.StreamReader) -> dict[str, str]:
        fields: dict[str, str] = {}
        for _ in range(40):
            raw = await reader.readline()
            if raw in {b"\n", b"\r\n"}:
                return fields
            if not raw:
                break
            key, _, value = raw.decode(errors="replace").strip().partition(":")
            fields[key] = value.strip()
        raise ProtocolError("FastAGI sarlavhasi tugallanmagan.")

    async def handle_audio(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        call_id: UUID | None = None
        active = False
        try:
            kind, data = await asyncio.wait_for(read_packet(reader), TIMEOUT)
            if kind != CALL_ID or len(data) != UUID_BYTES:
                raise ProtocolError("AudioSocket UUID freymi kerak.")
            call_id = UUID(bytes=data)
            registration = self.pending.pop(call_id, None)
            if registration is None or registration[1] <= monotonic():
                raise ProtocolError("AudioSocket qo'ng'irog'i ro'yxatdan o'tmagan.")

            self.active += 1
            active = True
            sales = CallSales(call_id, registration[0])
            if not await asyncio.to_thread(_open_sales, sales):
                return
            async with asyncio.timeout(MAX_CALL_SECONDS):
                await self._bridge(reader, writer, sales)
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except (
            APIError,
            WebSocketException,
            TimeoutError,
            ValueError,
            DatabaseError,
            OSError,
            asyncio.QueueFull,
        ) as exc:
            LOGGER.warning("Ovoz sessiyasi tugadi: %s (%s)", call_id, type(exc).__name__)
        finally:
            if active:
                self.active -= 1
            if not writer.is_closing():
                writer.write(packet(HANGUP))
            await _close(writer)

    async def _bridge(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, sales: CallSales
    ) -> None:
        playback = AudioPlayback()
        incoming: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        tasks = (
            asyncio.create_task(self._read_audio(reader, incoming)),
            asyncio.create_task(playback.play(writer)),
            asyncio.create_task(self.live.run(sales, incoming, playback)),
        )
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _read_audio(reader: asyncio.StreamReader, incoming: asyncio.Queue[bytes]) -> None:
        resampler = PcmResampler(8000, 16000)
        while True:
            kind, data = await read_packet(reader)
            if kind == HANGUP:
                return
            if kind == DTMF:
                continue
            if kind != PCM_8KHZ or not data or len(data) % 2:
                raise ProtocolError("AudioSocket audio freymi yaroqsiz.")
            audio = resampler.convert(data)
            if audio:
                # Qayta ulanish vaqtida eski kadrlarning o'rniga eng yangilari saqlanadi.
                if incoming.full():
                    incoming.get_nowait()
                incoming.put_nowait(audio)
