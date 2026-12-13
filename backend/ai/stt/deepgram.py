import asyncio
import contextlib
import json
import time
from typing import AsyncIterator
from urllib.parse import urlencode

import websockets
from websockets.exceptions import ConnectionClosed

from ..voice import log as voicelog
from ..config import get_model_config_for
from ..credentials import get_provider_key
from .base import STTStreamProvider

DEEPGRAM_WS_URL = "wss://api.deepgram.com/v1/listen"
CHUNK_SIZE = 4096


class DeepgramSTTProvider(STTStreamProvider):
    """
    Supports both batch and  streaming transcription. For raw PCM16
    input, the encoding is declared via URL query parameters.
    """

    def _build_url(self, language: str, raw_pcm: bool) -> str:
        """Build the Deepgram WebSocket URL (model, language, endpointing, etc.)."""
        from urllib.parse import urlencode

        stt_config = get_model_config_for("stt")
        stt_model = stt_config[2] if stt_config[1] == "deepgram" else "nova-3"
        params = {
            "model": stt_model,
            "language": language,
            "interim_results": "true",
            "endpointing": "300",
            "smart_format": "true",
        }
        if raw_pcm:
            params.update({
                "encoding": "linear16",
                "sample_rate": "16000",
                "channels": "1",
            })
        return f"{DEEPGRAM_WS_URL}?{urlencode(params)}"

    async def preconnect(self, language: str = "es", raw_pcm: bool = True):
        """Open a Deepgram WebSocket ahead of time so the connect cost overlaps
        the client wait / TTS handshake. Returns the open socket (caller owns close)."""
        import websockets

        api_key = get_provider_key("deepgram")
        url = self._build_url(language, raw_pcm)
        headers = {"Authorization": f"Token {api_key}"}
        ws = websockets.connect(url, additional_headers=headers)
        conn = await ws.__aenter__()
        # Keep Deepgram alive during the idle period before audio arrives:
        # send a KeepAlive so the 10s no-audio timeout doesn't fire.
        try:
            await conn.send(json.dumps({"type": "KeepAlive"}))
        except Exception:
            pass
        # Keep a reference to the context manager for close (stored on the conn).
        conn._cm = ws
        return conn

    async def transcribe(
        self,
        audio_data: bytes,
        language: str = "es",
        content_type: str = "audio/wav",
        raw_pcm: bool = False,
        preopened_ws=None,
    ) -> str:
        """
            content_type: MIME type of the audio. When ``audio/x-raw`` or
                ``raw_pcm=True``, the raw PCM16 16 kHz mono encoding is
                declared via URL query parameters; otherwise Deepgram
                auto-detects from the container header.
            raw_pcm: When True, declare encoding/sample_rate/channels in the
                URL query parameters (for raw PCM16 without a container
                header).
        """
        async def chunk_iter() -> AsyncIterator[bytes]:
            for i in range(0, len(audio_data), CHUNK_SIZE):
                yield audio_data[i:i + CHUNK_SIZE]

        return await self._run_websocket(
            chunk_iter(),
            language=language,
            raw_pcm=raw_pcm or content_type == "audio/x-raw",
            preopened_ws=preopened_ws,
        )

    async def transcribe_stream(
        self,
        chunks: AsyncIterator[bytes],
        language: str = "es",
        preopened_ws=None,
    ) -> str:
        """
        Args:
            chunks: Async iterator yielding raw PCM16 bytes (16 kHz mono).
            language: ISO 639-1 language code.
        """
        return await self._run_websocket(
            chunks,
            language=language,
            raw_pcm=True,
            preopened_ws=preopened_ws,
        )

    async def _run_websocket(
        self,
        chunks: AsyncIterator[bytes],
        language: str,
        raw_pcm: bool,
        preopened_ws=None,
    ) -> str:
        """Shared WebSocket session: connect, forward, close.

        Returns the final transcript (latest final/interim hypothesis)
        once the socket closes.
        """
        url = self._build_url(language, raw_pcm)
        voicelog.debug(f"connecting {url}", source="stt")
        # [stt-dbg] empty-transcript hunt: always-on connect trace.
        print(f"[stt-dbg] connect {url}")

        t_start = time.perf_counter()
        transcript = ""
        error_description: str | None = None
        self.timing = {}

        if preopened_ws is not None:
            ws = preopened_ws
            t_conn = time.perf_counter()
            voicelog.debug("using pre-opened socket", source="stt")
        else:
            import websockets

            api_key = get_provider_key("deepgram")
            headers = {"Authorization": f"Token {api_key}"}
            cm = websockets.connect(url, additional_headers=headers)
            ws = await cm.__aenter__()
            ws._cm = cm
            t_conn = time.perf_counter()
            voicelog.debug(f"connected  connect={(t_conn - t_start) * 1000:.1f}ms", source="stt")

        try:
            # Forward each incoming chunk to the socket as it arrives.
            chunk_count = 0
            total_bytes = 0
            async for chunk in chunks:
                if chunk:
                    await ws.send(chunk)
                    chunk_count += 1
                    total_bytes += len(chunk)
            # Anchor for finalization: the instant the last audio frame left.
            t_fwd_end = time.perf_counter()
            voicelog.debug(
                f"forwarded {chunk_count} chunks / {total_bytes} bytes", source="stt"
            )
            print(f"[stt-dbg] forwarded {chunk_count} chunks / {total_bytes} bytes")

            # Signal that no more audio will be sent. Deepgram's documented
            # close message is CloseStream (not "Close").
            await ws.send(json.dumps({"type": "CloseStream"}))
            voicelog.debug("CloseStream sent", source="stt")

            # Collect results until the connection closes. Deepgram may
            # finalize a segment mid-utterance (endpointing fires on a
            # natural pause) and then start a new segment if the user keeps
            # talking. The full transcription is the CONCATENATION of all
            # final segments, not the last one (that bug lost "Créame una
            # tarea..." from multi-segment utterances).
            #
            # After CloseStream, Deepgram flushes the queued results (possibly
            # several: mid-pause segment finals + the final one). The LAST
            # final lands only after Deepgram's ASR pipeline has processed its
            # tail buffer. If the client bursts audio (a ~1s pre-roll dumped
            # at once), that tail grows to ~1s and the final arrives late; a
            # fixed settle below the backlog then returns "" — measured live.
            # The client now replays its pre-roll at realtime pace, so the
            # backlog stays small (~0.1-0.3s) and one quiet window is enough.
            # Earlier gate variants broke multi-segment utterances (speech_final
            # fires on EVERY segment boundary), so the settle is unconditional.
            # Any result after CloseStream is the last word regardless; waiting
            # on server-close used to cost the full backlog (~1s) every turn.
            # Fallback settle in case Deepgram never sends a Metadata frame (older
            # API behavior). Long enough to cover the endpointing window (600ms)
            # plus transport latency, short enough to keep the turn snappy.
            SETTLE_S = 0.7
            final_segments: list[str] = []
            last_interim = ""
            t_first_final = None
            t_results_end = time.perf_counter()
            while True:
                try:
                    message = await asyncio.wait_for(ws.recv(), timeout=SETTLE_S)
                except asyncio.TimeoutError:
                    break  # results settled: no more text is coming
                except ConnectionClosed:
                    break  # server closed the connection
                data = json.loads(message)
                msg_type = data.get("type")
                if msg_type == "Error":
                    error_description = (
                        data.get("description")
                        or data.get("variant")
                        or "unknown error"
                    )
                    voicelog.log(
                        f"stt ! Deepgram error variant={data.get('variant')} "
                        f"description={data.get('description')}"
                    )
                    continue
                voicelog.debug(
                    f"recv type={msg_type} is_final={data.get('is_final')} "
                    f"speech_final={data.get('speech_final')}",
                    source="stt",
                )
                # [stt-dbg] empty-transcript hunt: trace every Deepgram frame.
                if msg_type in ("Results", "Transcript"):
                    dbg_alts = data.get("channel", {}).get("alternatives", [])
                    dbg_text = (dbg_alts[0].get("transcript", "") if dbg_alts else "").strip()
                    print(
                        f"[stt-dbg] Results is_final={data.get('is_final')} "
                        f"speech_final={data.get('speech_final')} "
                        f"from_endpoint={data.get('from_endpoint')} "
                        f"duration={data.get('duration')} "
                        f"transcript={dbg_text[:100]!r}"
                    )
                else:
                    print(f"[stt-dbg] {msg_type} {str(data)[:140]}")
                if msg_type == "Metadata":
                    # Metadata is Deepgram's end-of-stream marker: every
                    # result has been flushed, so stop waiting.
                    t_results_end = time.perf_counter()
                    break
                if msg_type not in ("Results", "Transcript"):
                    continue
                alternatives = data.get("channel", {}).get("alternatives", [])
                if not alternatives:
                    continue
                text = alternatives[0].get("transcript", "").strip()
                if not text:
                    continue
                if data.get("is_final"):
                    if t_first_final is None:
                        t_first_final = time.perf_counter()
                        voicelog.debug(
                            f"first_final +{(t_first_final - t_fwd_end) * 1000:.1f}ms after last frame",
                            source="stt",
                        )
                    final_segments.append(text)
                    transcript = " ".join(final_segments)
                else:
                    last_interim = text
                voicelog.debug(f"transcript={transcript!r}", source="stt")
            t_results_end = time.perf_counter()

            # A Deepgram error event with no recovered speech is a FAILED
            # attempt, not an empty success. Raising here lets the configured
            # fallback provider try the same audio; returning "" silently
            # produced empty chat prompts and empty wake replies (S10).
            if error_description and not final_segments and not last_interim:
                voicelog.log(f"stt ! failing attempt ({error_description})")
                raise RuntimeError(
                    f"Deepgram returned an error instead of a transcript: "
                    f"{error_description}"
                )

        finally:
            with contextlib.suppress(Exception):
                await ws.close()
        # Fall back to the last interim hypothesis when no final was received.
        if not final_segments and last_interim:
            transcript = last_interim
        # Phase costs, not a single latency: Deepgram transcribes while the user
        # speaks, so ``listen`` spans the utterance. What the user actually waits
        # on is ``connect`` plus ``finalize``; the caller reads these from here.
        self.timing = {
            "connect": (t_conn - t_start) * 1000,
            "listen": (t_fwd_end - t_conn) * 1000,
            "finalize": (t_results_end - t_fwd_end) * 1000,
            "wall": (time.perf_counter() - t_start) * 1000,
        }
        voicelog.debug(
            f"session closed  chunks={chunk_count} bytes={total_bytes} "
            f"finals={len(final_segments)} transcript={transcript!r}",
            source="stt",
        )
        # [stt-dbg] empty-transcript hunt: session outcome in one line.
        print(
            f"[stt-dbg] done bytes_fwd={total_bytes} finals={len(final_segments)} "
            f"last_interim={last_interim[:60]!r} transcript={transcript[:100]!r} "
            f"error={error_description!r}"
        )
        return transcript
