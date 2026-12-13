from abc import ABC, abstractmethod
from typing import AsyncIterator


class STTProvider(ABC):
    """Abstract base class for batch speech-to-text providers."""

    @abstractmethod
    async def transcribe(
        self,
        audio_data: bytes,
        language: str = "es",
        content_type: str = "audio/wav",
    ) -> str:
        pass


class STTStreamProvider(STTProvider):
    """A batch provider that can also transcribe live audio.

    Batch-only providers subclass ``STTProvider`` directly; the stream
    fallback degrades them by draining the source into a buffer and calling
    ``transcribe``. Stream providers implement the contract below so callers
    can select them by type instead of by concrete class.
    """

    @abstractmethod
    async def transcribe_stream(
        self,
        chunks: AsyncIterator[bytes],
        language: str = "es",
        preopened_ws=None,
    ) -> str:
        """
        Args:
            chunks: Async iterator yielding raw PCM16 bytes (16 kHz mono).
            preopened_ws: A pre-connected socket from ``preconnect``, owned by
                the transcription call. Every stream provider must accept the
                kwarg; providers that do not use one simply ignore it.
        """

    async def preconnect(self, language: str = "es"):
        """Open an expensive connection ahead of an utterance, or return None.

        Returns the open connection (the caller owns close) or None when the
        provider has nothing worth pre-opening.
        """
        return None
