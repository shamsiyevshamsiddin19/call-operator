"""AudioSocket freymlari va qo'ng'iroq uchun PCM konvertatsiyasi."""

import asyncio
from struct import Struct

import numpy as np
from numpy.typing import NDArray
from soxr import ResampleStream  # type: ignore[import-untyped]

HANGUP = 0x00
CALL_ID = 0x01
DTMF = 0x03
PCM_8KHZ = 0x10

HEADER = Struct("!BH")
FRAME_BYTES = 320
FRAME_SECONDS = 0.02
PCM_DTYPE = np.dtype("<i2")
MAX_FRAME_BYTES = 8000


class ProtocolError(ValueError):
    """Asterisk AudioSocket xabari kutilgan formatga mos kelmadi."""


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    kind, length = HEADER.unpack(await reader.readexactly(HEADER.size))
    if length > MAX_FRAME_BYTES:
        raise ProtocolError("AudioSocket payload juda katta.")
    return kind, await reader.readexactly(length)


def packet(kind: int, data: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(data)) + data


class PcmResampler:
    """Bir sessiya uchun 16-bit kichik endian PCM signalini qayta namunalaydi."""

    def __init__(self, input_rate: int, output_rate: int) -> None:
        self.stream = ResampleStream(input_rate, output_rate, 1, dtype="int16", quality="LQ")

    def convert(self, data: bytes, *, last: bool = False) -> bytes:
        pcm = np.frombuffer(data, dtype=PCM_DTYPE)
        output: NDArray[np.int16] = self.stream.resample_chunk(pcm, last=last)
        return output.astype(PCM_DTYPE, copy=False).tobytes()

    def clear(self) -> None:
        self.stream.clear()


class AudioPlayback:
    """Gemini audio javobini 20 ms kadrlar bilan Asteriskka uzatadi."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1500)
        self.resampler = PcmResampler(24000, 8000)
        self.pending = bytearray()

    def add(self, audio: bytes, *, last: bool = False) -> None:
        self.pending.extend(self.resampler.convert(audio, last=last))
        while len(self.pending) >= FRAME_BYTES:
            self.frames.put_nowait(bytes(self.pending[:FRAME_BYTES]))
            del self.pending[:FRAME_BYTES]
        if last:
            if self.pending:
                self.frames.put_nowait(bytes(self.pending).ljust(FRAME_BYTES, b"\x00"))
            self.pending.clear()
            self.resampler.clear()

    def interrupt(self) -> None:
        self.pending.clear()
        self.resampler.clear()
        while not self.frames.empty():
            self.frames.get_nowait()

    async def play(self, writer: asyncio.StreamWriter) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            await asyncio.sleep(max(0, deadline - loop.time()))
            frame = await self.frames.get()
            writer.write(packet(PCM_8KHZ, frame))
            deadline = loop.time() + FRAME_SECONDS
            await writer.drain()
