"""Voice worker: python -m telephony_bridge."""

import asyncio
import logging
import os

import django
from django.core.exceptions import ImproperlyConfigured
from google import genai


async def serve() -> None:
    # Django modellari django.setup() tugagach yuklanadi.
    from .gemini import GeminiLive  # noqa: PLC0415
    from .server import PhoneServer  # noqa: PLC0415

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise ImproperlyConfigured("GEMINI_API_KEY ni loyiha .env fayliga kiriting.")

    client = genai.Client(api_key=api_key, vertexai=False)
    live = GeminiLive(
        client,
        os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.8-live"),
        int(os.environ.get("VAD_SILENCE_MS", "500")),
    )
    server = PhoneServer(live, max_calls=int(os.environ.get("VOICE_MAX_CALLS", "20")))
    agi_port = int(os.environ.get("FASTAGI_PORT", "4573"))
    audio_port = int(os.environ.get("AUDIOSOCKET_PORT", "9092"))

    async with (
        client.aio,
        await asyncio.start_server(server.register, "127.0.0.1", agi_port, limit=4096) as agi,
        await asyncio.start_server(server.handle_audio, "127.0.0.1", audio_port) as audio,
    ):
        logging.getLogger("call_operator").info(
            "Ovoz worker ishga tushdi. FastAGI: %s, AudioSocket: %s", agi_port, audio_port
        )
        await asyncio.gather(agi.serve_forever(), audio.serve_forever())


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.dev")
    django.setup()
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    except (ImproperlyConfigured, OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
