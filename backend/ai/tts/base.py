"""Text-to-speech provider abstraction."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import AsyncIterator

# Mono / 16-bit linear PCM, shared by both providers so turns concatenate.
TTS_CHANNELS = 1
TTS_SAMPLE_WIDTH = 2


@dataclass(frozen=True)
class TTSTurnEnd:
    """Marker emitted once a turn's audio has been fully delivered."""

    index: int
    chars: int = 0
    audio_ms: float = 0.0


class TTSSession(ABC):
    """One duplex session: ``start()`` -> (``push_text()``/``flush()``/``clear()``)* -> ``close()``, with ``audio()`` consumed concurrently throughout."""

    @property
    @abstractmethod
    def sample_rate(self) -> int:
        """Rate of the linear16 PCM this session emits, fixed at connect. Only the provider knows it, so anything framing audio must read it here."""

    @abstractmethod
    async def start(self) -> None:
        """Open the connection. Must be awaited before the first push."""

    @abstractmethod
    async def push_text(self, text: str) -> None:
        """Queue ``text`` for synthesis. Never blocks on playback."""

    @abstractmethod
    async def flush(self) -> None:
        """Ask the provider to emit audio for everything buffered so far."""

    @abstractmethod
    async def clear(self) -> None:
        """Discard buffered text without emitting audio (barge-in)."""

    @abstractmethod
    async def audio(self) -> AsyncIterator[bytes | TTSTurnEnd]:
        """Yield linear16 PCM chunks plus a ``TTSTurnEnd`` per turn, until close."""

    @abstractmethod
    async def close(self) -> None:
        """End the session and release the connection."""


class TTSProvider(ABC):
    """Abstract base class for text-to-speech providers."""

    @abstractmethod
    def session(self) -> TTSSession:
        """Return a NEW, unstarted session. One per conversation: both providers bind voice and media settings at connect and cannot change them after."""


class TTSStreamProvider(TTSProvider):
    """Tier marker: a provider whose session synthesizes while text arrives.

    Both tiers satisfy the same TTSSession contract; the difference is
    WHEN synthesis starts. Stream providers overlap audio with the LLM
    stream (time-to-first-audio before the turn's text is complete),
    while base-tier providers synthesize once per flush. The tier exists
    so selection code and future callers can reason about latency
    explicitly via isinstance(provider, TTSStreamProvider).
    """

    pass
