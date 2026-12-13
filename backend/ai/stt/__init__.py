from collections.abc import AsyncIterable
import io
import wave

from .base import STTProvider, STTStreamProvider
from .openrouter import OpenRouterSTTProvider
from .deepgram import DeepgramSTTProvider
from ..config import get_model_config_for
from ..credentials import get_provider_key

class NoTranscriptError(ValueError):
    '''Raised when every configured provider fails.'''

# Registry of STT providers. Dict order is the default preference order; the
# provider configured in model_config is tried first when it is available.
_PROVIDERS = {
    "deepgram": DeepgramSTTProvider,
    "openrouter": OpenRouterSTTProvider,
}


def _is_configured(provider_name: str) -> bool:
    try:
        get_provider_key(provider_name)
    except Exception:
        return False
    return True


def get_available_stt_providers() -> list[str]:
    """Return selectable STT providers, in the default preference order."""
    return [name for name in _PROVIDERS if _is_configured(name)]

def _provider_order(provider_name: str | None) -> list[str]:
    available = get_available_stt_providers()
    if provider_name is None:
        configured = get_model_config_for("stt")[1]
        provider_name = configured if configured in available else None
    if provider_name is not None and provider_name not in _PROVIDERS:
        raise ValueError(
            f"Unknown STT provider '{provider_name}'. "
            f"Available providers: {', '.join(sorted(_PROVIDERS))}"
        )
    if provider_name is not None and provider_name not in available:
        raise ValueError(f'STT provider "{provider_name}" is not configured')
    return ([provider_name] if provider_name else []) + [
        name for name in available if name != provider_name
    ]


def get_stt_provider(provider_name: str | None = None) -> STTProvider:
    """Return a configured STT provider, honoring model selection and defaults."""
    order = _provider_order(provider_name)
    if not order:
        raise ValueError("No STT provider is configured")
    return _PROVIDERS[order[0]]()


async def preconnect_stt(provider_name: str | None = None, language: str = "es"):
    """Open the preferred provider's connection ahead of an utterance.

    Returns the open connection (the caller owns close) or None when the
    provider has nothing worth pre-opening, so callers can call this
    unconditionally. Raises like get_stt_provider when nothing is configured.
    """
    provider = get_stt_provider(provider_name)
    if not isinstance(provider, STTStreamProvider):
        return None
    return await provider.preconnect(language=language)


async def transcribe_with_fallback(
    audio_data: bytes,
    provider_name: str | None = None,
    **kwargs,
) -> str:
    """Transcribe batch audio, falling back to the next provider only on error.

    An empty/whitespace transcript is a valid result and is returned as-is;
    only an exception (network, bad key, etc.) triggers a retry with the next
    configured provider.
    """
    names = _provider_order(provider_name)

    if not names:
        raise ValueError("No STT provider is configured")

    for name in names:
        try:
            transcript = await get_stt_provider(name).transcribe(audio_data, **kwargs)
            return transcript or ""
        except Exception:
            continue

    raise NoTranscriptError(f"All the configured providers ({', '.join(names)}) failed")


async def transcribe_stream_with_fallback(
    chunks: AsyncIterable[bytes],
    provider_name: str | None = None,
    preopened_ws=None,
    timing: dict | None = None,
    **kwargs,
) -> str:
    """Transcribe live audio, degrading batch-only providers to a buffered call.

    Stream-capable providers receive the PCM16 chunks as they arrive; a
    batch-only provider is degraded generically: the source is drained into
    a buffer, wrapped in a WAV container, and transcribed in one request.

    Args:
        chunks: Raw PCM16 bytes (16 kHz mono).
        provider_name: Preferred provider; None uses the configured one.
        preopened_ws: Optional socket from preconnect_stt(); owned by this
            call and passed only to stream providers.
        timing: Optional dict filled with the successful provider's name and
            phase timings when it reports them.
        kwargs: Forwarded to the provider call (e.g. ``language``).
    """
    buffered: list[bytes] = []

    async def recording_chunks() -> AsyncIterable[bytes]:
        async for chunk in chunks:
            if chunk:
                buffered.append(chunk)
                yield chunk

    async def drain_source() -> None:
        nonlocal source_consumed
        async for chunk in chunks:
            if chunk:
                buffered.append(chunk)
        source_consumed = True

    names = _provider_order(provider_name)
    source_consumed = False
    for name in names:
        provider = get_stt_provider(name)
        try:
            if isinstance(provider, STTStreamProvider):
                stream = (
                    _buffered_chunks(buffered)
                    if source_consumed
                    else recording_chunks()
                )
                transcript = await provider.transcribe_stream(
                    stream, preopened_ws=preopened_ws, **kwargs
                )
            else:
                if not source_consumed:
                    await drain_source()
                transcript = await provider.transcribe(
                    _pcm16_wav(b"".join(buffered)),
                    content_type="audio/wav",
                    **kwargs,
                )
            if timing is not None:
                timing.clear()
                timing["provider"] = name
                timing.update(getattr(provider, "timing", {}) or {})
            return transcript or ""
        except Exception as exc:
            # [stt-dbg] empty-transcript hunt: trace provider failures.
            print(f"[stt-dbg] provider {name} raised: {type(exc).__name__}: {exc}")
            # A failed streaming provider may have stopped consuming the source.
            # Drain it so the fallback receives the complete utterance.
            if not source_consumed:
                await drain_source()

    raise NoTranscriptError(f"All the configured providers ({', '.join(names)}) failed")


async def _buffered_chunks(chunks: list[bytes]):
    for chunk in chunks:
        yield chunk


def _pcm16_wav(audio_data: bytes) -> bytes:
    """Wrap mono 16 kHz PCM16 audio in the container batch providers expect."""
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(audio_data)
    return output.getvalue()


__all__ = [
    "get_available_stt_providers",
    "get_stt_provider",
    "preconnect_stt",
    "transcribe_with_fallback",
    "transcribe_stream_with_fallback",
]
