"""The model that writes the histories, and the one that reads them aloud, on the user's own key.

Writing can run on any provider that speaks the OpenAI API: set TEXT_API_BASE (and TEXT_API_KEY) and
the app talks to that one instead, for example Google's Gemini endpoint, whose free tier costs
nothing. Those providers serve Chat Completions rather than OpenAI's newer Responses API, so the
request is shaped to whichever the configured endpoint understands. Narration is OpenAI-only: it
needs the Realtime API, which the compatible endpoints do not implement.

Narration uses gpt-realtime-2.1-mini over the Realtime API because every Speech-API model (tts-1, tts-1-hd,
gpt-4o-mini-tts) shuts down on 6 Jan 2027. The model returns 24 kHz PCM, which we encode to MP3 so the
app's /api/tts/{key}.mp3 route and player stay exactly as they were.
"""

import asyncio
import base64
import logging
import os

import lameenc
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

# Overridable from .env so a newer model, or another provider, can be tried without a code change.
TEXT_MODEL = os.environ.get("OPENAI_TEXT_MODEL") or "gpt-6-sol"
TEXT_API_BASE = (os.environ.get("TEXT_API_BASE") or "").strip()  # empty means OpenAI itself
TEXT_API_KEY = (os.environ.get("TEXT_API_KEY") or "").strip()  # empty means use the OpenAI key
VOICE_MODEL = os.environ.get("OPENAI_VOICE_MODEL") or "gpt-realtime-2.1-mini"
VOICES = ("marin", "cedar", "alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse")
DEFAULT_VOICE = "marin"
SAMPLE_RATE = 24000
CHUNK_CHARS = 1400  # one realtime response per chunk keeps each reading short and faithful

NARRATOR = (
    "You are the narrator of NVM, an app that tells the history of Indian streets. "
    "Read the user's text aloud exactly as written, word for word, in order, in English. "
    "Do not add, skip, summarise, translate, comment or greet. Pronounce Indian names naturally. "
    "Speak warmly and unhurriedly, like a documentary narrator, with a brief pause at each full stop."
)


def text_provider() -> str:
    """Who writes the histories, for logs and error messages."""
    if not TEXT_API_BASE:
        return "OpenAI"
    host = TEXT_API_BASE.split("//")[-1].split("/")[0]
    return "Google" if "googleapis.com" in host else host


def text_models() -> list[str]:
    """OPENAI_TEXT_MODEL may list several models, best first: "gemini-3.8-flash,gemini-flash-lite-latest"."""
    return [m.strip() for m in TEXT_MODEL.split(",") if m.strip()] or ["gpt-6-sol"]


def _is_busy(exc: Exception) -> bool:
    """A model that is overloaded or out of quota just now: worth trying the next one, not worth failing on."""
    msg = str(exc).lower()
    status = getattr(exc, "status_code", None)
    return status in (429, 500, 503) or any(w in msg for w in ("high demand", "unavailable", "overloaded", "resource_exhausted", "exceeded your current quota"))


async def _generate_with(client: AsyncOpenAI, model: str, system: str, prompt: str) -> str:
    if TEXT_API_BASE:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        )
        return (resp.choices[0].message.content or "") if resp.choices else ""
    resp = await client.responses.create(model=model, instructions=system, input=prompt)
    return resp.output_text


async def generate_text(api_key: str, system: str, prompt: str) -> str:
    key = TEXT_API_KEY or api_key
    client = AsyncOpenAI(api_key=key, base_url=TEXT_API_BASE) if TEXT_API_BASE else AsyncOpenAI(api_key=key)
    models = text_models()
    for i, model in enumerate(models):
        try:
            return await _generate_with(client, model, system, prompt)
        except Exception as exc:
            if i + 1 < len(models) and _is_busy(exc):
                logger.warning("%s is busy (%s); trying %s", model, str(exc)[:120], models[i + 1])
                continue
            raise
    raise RuntimeError("no text model configured")


def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for sentence in text.replace("\n", " ").split(". "):
        piece = sentence if sentence.endswith(".") else sentence + "."
        if cur and len(cur) + len(piece) + 1 > CHUNK_CHARS:
            out.append(cur.strip())
            cur = ""
        cur += " " + piece
    if cur.strip():
        out.append(cur.strip())
    return out


def _pcm_to_mp3(pcm: bytes) -> bytes:
    enc = lameenc.Encoder()
    enc.set_bit_rate(64)
    enc.set_in_sample_rate(SAMPLE_RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    return bytes(enc.encode(pcm) + enc.flush())


async def synthesize_mp3(api_key: str, text: str, voice: str = DEFAULT_VOICE) -> bytes:
    client = AsyncOpenAI(api_key=api_key)
    pcm = bytearray()
    async with client.realtime.connect(model=VOICE_MODEL) as conn:
        await conn.session.update(
            session={
                "type": "realtime",
                "output_modalities": ["audio"],
                "instructions": NARRATOR,
                "audio": {"output": {"voice": voice, "format": {"type": "audio/pcm", "rate": SAMPLE_RATE}}},
            }
        )
        for chunk in _chunks(text):
            await conn.conversation.item.create(item={"type": "message", "role": "user", "content": [{"type": "input_text", "text": chunk}]})
            await conn.response.create()
            async for event in conn:
                if event.type == "response.output_audio.delta":
                    pcm += base64.b64decode(event.delta)
                elif event.type == "response.done":
                    break
                elif event.type == "error":
                    raise RuntimeError(getattr(event.error, "message", "realtime error"))
    if not pcm:
        raise RuntimeError("no audio returned")
    return await asyncio.to_thread(_pcm_to_mp3, bytes(pcm))
