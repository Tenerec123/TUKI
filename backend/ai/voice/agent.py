"""The voice turn orchestration: PCM in, PCM out, one class per utterance.

VoiceTurn owns every arm of a turn — the pre-STT TTS handshake, the STT
pass, the route decision (regex fast path, then a Jev-vs-LLM race), the
LLM-to-TTS producer and the PCM consumer — so the pieces the old closure
soup shared by capture are explicit attributes instead. History and
turn-log printing live in their own modules (history.py, reporting.py).
"""

import asyncio
import contextlib
import time
from typing import AsyncIterable, AsyncIterator

from ...schemas import MessageBase
from ..chat import _db_format_new_messages
from ..stt import get_stt_provider, transcribe_stream_with_fallback
from ..agent import openai_agent
from .fast_path import classify_with_jev, prefab_reply, regex_fast_path
from ..config import get_model_config_for
from ..tools import ORCHESTRATOR_TOOL_SCHEMAS
from ..tts import get_tts_provider, TTSTurnEnd
from ..tts.sanitize import MarkdownSanitizer, sanitize_chunk_report, sanitize_stream_report
from . import log as voicelog
from .history import get_history, save_voice_turn
from .reporting import print_empty_turn, print_voice_summary

_WAKE_TOKENS = ("alexa", "rexa")


def _strip_wake_word(transcript: str) -> str:
    """Drop a leading wake-word token from the transcript.

    Defense in depth: the client no longer ships its pre-roll ring (the wake
    word lives there), but a user speaking over the wake word, or a frame
    captured while the socket was connecting, can still put "alexa" first.
    A wake word alone is not a command, so stripping it here also routes
    wake-word-only detections to the empty-turn path.
    """
    parts = transcript.strip().split()
    if not parts:
        return transcript
    first = parts[0].strip(".,;:!?¿¡").lower()
    if first in _WAKE_TOKENS:
        return " ".join(parts[1:]).strip()
    return transcript


class VoiceTurn:
    """One utterance's lifecycle: owns the TTS session, the race arms and the teardown."""

    def __init__(self, client_meta: dict | None = None) -> None:
        self.perf: dict = {"t_req": time.perf_counter()}
        self.stats: dict = {"turns": 0, "audio_ms": 0.0, "bytes": 0}
        # The router fills client_meta DURING streaming (the end frame), so
        # it is read after STT, never here.
        self.client_meta = client_meta or {}
        self.transcription = ""
        self.quick: str | None = None
        self.jev_task: asyncio.Task | None = None
        self.race_resolved = False
        self.messages: list = []
        self.base_len = 0
        self.conv_id = -1
        self._provider = None
        # Open the TTS socket NOW, in parallel with STT: the handshake costs
        # ~0.5s and does not depend on the transcript, so overlapping it with
        # STT hides it from the user's wait instead of adding it at the end.
        self.session = get_tts_provider().session()
        self.sanitizer = MarkdownSanitizer()
        self.connect_task = asyncio.create_task(self.session.start())
        self.perf["t_connect"] = time.perf_counter()

    # ── lifecycle ──────────────────────────────────────────────────────

    async def run(self, stream: AsyncIterable[bytes]) -> AsyncIterator[dict | bytes]:
        """The turn, top to bottom; see voice_agent_logic for the yields."""
        await self._transcribe(stream)
        self._record_speech()
        quick = await self._route()

        if quick == "":
            # Empty fastpath (wake turn): no model, no history, nothing saved.
            await self._teardown()
            print_empty_turn(self.perf)
            yield {"type": "end"}
            return

        if quick is None:
            # Stage 2 — the race: Jev starts first and flies while the history
            # loads from the DB; the LLM starts right after. Whoever is ready
            # first wins, resolved at the first spoken unit inside the producer.
            self.jev_task = asyncio.create_task(
                asyncio.to_thread(classify_with_jev, self.transcription, self.perf)
            )
            self.messages, self.conv_id = await asyncio.to_thread(get_history)
            self.base_len = len(self.messages)
            self.messages.append({'role': 'user', 'content': self.transcription})

        producer_task = asyncio.create_task(self._produce())
        try:
            async for frame in self._consume_pcm():
                yield frame
        finally:
            producer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await producer_task
            await self._teardown()
            await self._persist()
            print_voice_summary(self.perf, self.stats, self.session)

    # ── pieces ─────────────────────────────────────────────────────────

    async def _transcribe(self, stream: AsyncIterable[bytes]) -> None:
        """Real-time streaming STT: raw PCM16 in, transcript out."""
        try:
            self._provider = get_stt_provider()
            self.perf["t_stt"] = time.perf_counter()
            self.transcription = await transcribe_stream_with_fallback(
                stream,
                selected_provider=self._provider,
                language="es",
            )
        except BaseException:
            # The socket was opened before STT; when STT itself raises (S11:
            # every provider failed or none is configured) the error must not
            # leave the handshake task or the session running. Same teardown
            # as an empty turn, then re-raise unchanged for the route's error
            # frame.
            await self._teardown()
            raise

    def _record_speech(self) -> None:
        """Freeze the STT timings and strip the wake word — defense in
        depth: it must never reach the route or the LLM."""
        self.transcription = _strip_wake_word(self.transcription)
        self.perf["eos"] = time.perf_counter()
        self.perf["stt"] = (self.perf["eos"] - self.perf["t_stt"]) * 1000
        self.perf["transcript"] = self.transcription
        # Surface the Deepgram provider's phase timings (connect/listen/finalize)
        # instead of an always-empty dict, so the turn log reports real values.
        self.perf["stt_timing"] = getattr(self._provider, "timing", {}) or {}
        # The handshake overlapped STT if it finished before the user stopped talking.
        self.perf["connect_overlapped"] = self.connect_task.done()
        # Perceived timeline: anchor at t_client_stop minus client-reported lag
        # (true end of speech). The router fills it when the end frame arrives.
        self.perf["t_client_stop"] = self.client_meta.get("t_client_stop")
        self.perf["client_lag_ms"] = self.client_meta.get("client_lag_ms", 0)

    async def _route(self) -> str | None:
        """Stage 1 — the regex fast path: written time/weather questions and
        the empty case, decided locally, network-free, in a fraction of a
        millisecond."""
        self.perf["t_route_start"] = time.perf_counter()
        self.quick = await regex_fast_path(self.transcription, self.perf)
        self.perf["intent_ms"] = (time.perf_counter() - self.perf["t_route_start"]) * 1000
        if self.quick not in ("", None):
            self.perf["fast_path"] = True
            self.perf["say_text"] = self.quick
        return self.quick

    async def push_turn(self, text: str) -> None:
        """Send one turn's text and ask for its audio.

        The connect is awaited lazily on the FIRST push only, so the handshake
        overlaps STT and the LLM's time-to-first-token.
        """
        if not text.strip():
            return
        if not self.perf.get("t_connected"):
            await self.connect_task
            self.perf["t_connected"] = time.perf_counter()
        await self.session.push_text(text)
        await self.session.flush()

    async def _teardown(self) -> None:
        """Tear the turn's arms down; safe to call more than once.

        The LLM may yield nothing and leave the handshake pending; close()
        can't kill it (it sees no _ws yet), so cancel it first or the started
        Deepgram socket/pump leaks. Nobody else owns the Jev arm either:
        cancel it on every exit path or a disconnect leaves the call running
        detached.
        """
        self.connect_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self.connect_task
        if self.jev_task is not None:
            self.jev_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.jev_task
        with contextlib.suppress(Exception):
            await self.session.close()

    # ── the race ────────────────────────────────────────────────────────

    async def _resolve_race(self) -> str | None:
        """Resolve the Jev-vs-LLM race at the first spoken unit.

        Returns the winning prefab reply when Jev decided first, or None when
        the LLM unit that triggered this call should be spoken instead.
        """
        self.race_resolved = True
        if self.jev_task is None:
            return None
        self.perf["intent_ms"] = (time.perf_counter() - self.perf["t_route_start"]) * 1000
        if not self.jev_task.done():
            # A first LLM unit is already here: the LLM won the race.
            self.jev_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.jev_task
            return None
        return await prefab_reply(self.jev_task.result())

    async def _race_gate(self, agent_gen) -> str | None:
        """Race gate before the first spoken unit (no-op once resolved)."""
        if self.race_resolved or self.jev_task is None:
            return None
        winner = await self._resolve_race()
        if winner is None:
            return None
        # Jev won: abort the LLM stream and drop its buffered text so the
        # tail flush below cannot double-speak over the prefab.
        with contextlib.suppress(Exception):
            await agent_gen.aclose()
        with contextlib.suppress(Exception):
            self.sanitizer.flush()
        self.perf["fast_path"] = True
        self.perf["say_text"] = winner
        return winner

    # ── producer & consumer ─────────────────────────────────────────────

    async def _produce(self) -> None:
        """Consume LLM tokens, sanitizing and pushing each complete sentence."""
        pending: list[str] = []
        t_agent = time.perf_counter()
        agent_gen = None
        try:
            if self.quick is not None:
                # Prefab fast path: the reply was already built upstream.
                await self.push_turn(self.quick)
                return
            orchestrator = get_model_config_for('orchestrator')
            agent_gen = openai_agent(
                messages=self.messages,
                model=orchestrator[2],
                provider=orchestrator[1],
                thinking_process=orchestrator[3],
                max_rounds=10,
                tool_schemas=ORCHESTRATOR_TOOL_SCHEMAS,
                conv_id=self.conv_id,
            )
            async for token in agent_gen:
                if isinstance(token, str):
                    # The agent yields the literal string 'ERROR_TOKEN' on failure.
                    voicelog.log(f"agent ! stream error token: {token}")
                    break
                if token.get("type") == "finish":
                    break
                if token.get("type") == "inference_end":
                    pending = self.sanitizer.release()
                    sanitize_chunk_report(self.sanitizer, force=True)
                    for unit in pending:
                        winner = await self._race_gate(agent_gen)
                        if winner is not None:
                            await self.push_turn(winner)
                            break
                        await self.push_turn(unit)
                    continue
                if token.get("type") != "agent":
                    continue  # tool_call / tool_result carry no spoken content
                if "first_text" not in self.perf:
                    self.perf["first_text"] = time.perf_counter()
                    self.perf["first_text_ms"] = (self.perf["first_text"] - t_agent) * 1000
                pending = self.sanitizer.push(token.get("content", ""))
                sanitize_chunk_report(self.sanitizer)
                for unit in pending:
                    winner = await self._race_gate(agent_gen)
                    if winner is not None:
                        await self.push_turn(winner)
                        break
                    await self.push_turn(unit)
        except Exception as exc:
            voicelog.log(f"agent ! error: {exc}")
        finally:
            try:
                pending = self.sanitizer.flush()
                sanitize_chunk_report(self.sanitizer, force=True)
                sanitize_stream_report(self.sanitizer)
                winner = await self._race_gate(agent_gen)
                if winner is not None:
                    await self.push_turn(winner)
                else:
                    for unit in pending:
                        await self.push_turn(unit)
            except Exception as exc:
                voicelog.log(f"agent ! tail flush error: {exc}")
            finally:
                await self._teardown()

    async def _consume_pcm(self) -> AsyncIterator[dict | bytes]:
        """Yield the wire frames: pcm_start once, then raw PCM16.

        TTSTurnEnd markers are accounting only and never reach the wire.
        """
        sent_pcm_start = False
        async for item in self.session.audio():
            if isinstance(item, TTSTurnEnd):
                self.stats["turns"] += 1
                # Per-turn detail is folded into the end-of-turn block.
                t_first_push = getattr(self.session, "t_first_push", None)
                if self.stats["turns"] == 1:
                    self.stats["p1_audio"] = item.audio_ms
                    if t_first_push is not None and getattr(self.session, "first_audio_s", None):
                        try:
                            self.stats["ttfb"] = (self.session.first_audio_s - t_first_push) * 1000
                        except Exception:
                            self.stats["ttfb"] = -1.0
                continue
            if isinstance(item, bytes):
                if not sent_pcm_start:
                    rate = self.session.sample_rate
                    yield {"type": "pcm_start", "sample_rate": rate}
                    sent_pcm_start = True
                nbytes = len(item)
                rate = self.session.sample_rate
                if rate > 0:
                    audio_ms = nbytes / 2 / rate * 1000
                else:
                    audio_ms = 0.0
                self.stats["bytes"] += nbytes
                self.stats["audio_ms"] += audio_ms
                if self.stats.get("first_audio") is None:
                    self.stats["first_audio"] = time.perf_counter()
                yield item
                continue

    async def _persist(self) -> None:
        """Persist the turn's rows; runs after teardown so a cancelled
        producer cannot interrupt the write.

        Persist even when the stream ended early (error/disconnect): the
        transcript is what was said, and messages[base_len:] carries
        everything the agent did (text + tool call/result records). The
        transform ignores the 'user' row, so base_len may sit before it.
        """
        if self.perf.get("fast_path"):
            say_text = self.perf.get("say_text", "")
            agent_rows = [MessageBase(type="agent", text=say_text)] if say_text.strip() else []
        else:
            agent_rows = _db_format_new_messages(self.messages[self.base_len:])
        new_rows = [MessageBase(type='prompt', text=self.transcription), *agent_rows]
        await asyncio.to_thread(save_voice_turn, new_rows)


async def voice_agent_logic(
    stream: AsyncIterable[bytes],
    client_meta: dict | None = None,
) -> AsyncIterator[dict | bytes]:
    """Stream the agent's reply as raw PCM16.

    Pipeline: STT (utterance) -> route decision (regex fast path, then a
    Jev-vs-LLM race) -> LLM streaming (openai_agent) -> markdown sanitizer
    -> sentence splitter -> duplex TTS session.

    Yields one dict {"type":"pcm_start","sample_rate":<int>} before the first
    PCM chunk, then raw PCM16 bytes; an empty turn yields {"type": "end"}
    instead. TTSTurnEnd markers are accounting only and never reach the wire.

    ``client_meta`` optionally carries the timestamp (perf_counter) at which the
    client stopped talking (the router records it when the end frame arrives,
    after the client's VAD trailing silence) and the client-reported lag. When
    present, the turn log's ``total``/``speech->audio`` measure the perceived
    timeline as ``t_client_stop - client_lag_ms/1000`` (true end of speech).
    """
    turn = VoiceTurn(client_meta)
    async for item in turn.run(stream):
        yield item
