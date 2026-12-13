"""The voice turn orchestration: PCM in, PCM out, one class per utterance.

VoiceTurn owns every arm of a turn — the pre-STT TTS handshake, the STT
pass, the route decision (regex fast path, then a Jev-vs-LLM race), the
LLM-to-TTS producer and the PCM consumer — so the pieces the old closure
soup shared by capture are explicit attributes instead. History and
turn-log printing live in their own modules (history.py, reporting.py).
"""

import asyncio
import contextlib
import io
import time
import wave
from typing import AsyncIterable, AsyncIterator

from ...schemas import MessageBase
from ..chat import _db_format_new_messages
from ..stt import preconnect_stt, transcribe_stream_with_fallback
from ..agent import openai_agent
from .fast_path import route_fast_path
from ..config import get_model_config_for, AUDIO_SYSTEM_PROMPT
from ..tools import ORCHESTRATOR_TOOL_SCHEMAS
from ..tts import TTSSession, get_tts_provider, iter_wav_turns, TTSTurnEnd
from ..tts.sanitize import MarkdownSanitizer, sanitize_chunk_report, sanitize_stream_report
from . import log as voicelog
from .history import get_history, save_voice_turn
from .reporting import print_empty_turn, print_voice_summary

_WAKE_TOKENS = ("alexa", "rexa")
_RACE_CAP_S = 1.5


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


def _wav_duration_ms(wav_bytes: bytes) -> float:
    """Return the playable duration of a WAV payload in ms.

    Reads the container header only, so the cost does not depend on payload length.
    """
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
            return reader.getnframes() / reader.getframerate() * 1000
    except Exception:
        return 0.0


async def _race_llm_vs_jev(
    agent_iter: AsyncIterator[dict | str],
    route_task: asyncio.Task[str | None],
    cap_s: float = _RACE_CAP_S,
) -> tuple[list, str | None, str]:
    """Pull orchestrator tokens while Jev classifies, then resolve the race.

    The producer used to await the router first, so every non-time/weather
    turn paid Jev's round-trip before the LLM even connected. Here the
    stream is pulled immediately — TTFT and the first sentence overlap the
    classification — but every pulled token is HELD in a buffer: nothing is
    pushed, and the stream is never stepped past a ``tool_call`` yield while
    the race is open (the real agent executes tools one ``__anext__`` after
    yielding the call), so no tool side effect can land before the router
    has had its say.

    Returns ``(buffered, quick, outcome)``:

    - ``"jev"``: the router answered within the cap. ``quick`` is its result
      (prefab sentence, or None for "other"). With a prefab the stream is
      discarded and closed: the pending ``__anext__`` is cancelled, then
      ``aclose()`` runs the generator's finally blocks, so tools never
      execute. With None the stream stays live at its current position and
      ``buffered`` must be replayed before continuing it; an in-flight
      ``__anext__`` is drained to completion — never cancelled, because
      cancellation would kill the generator.
    - ``"cap"``: the cap expired without an answer. ``quick`` is None, the
      stream is live, and ``route_task`` keeps running detached (it never
      raises, so cancelling it buys nothing).
    - ``"llm"``: the stream ended (StopAsyncIteration, ``finish``, or the
      ERROR_TOKEN string) before Jev answered. ``buffered`` holds the
      complete tail: a finished LLM reply is strictly faster than waiting
      for a prefab, so Jev loses.

    A router exception degrades to ``quick=None`` / ``"jev"``: a router
    failure must never kill the turn.
    """
    buffered: list = []
    deadline = time.perf_counter() + cap_s
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return buffered, None, "cap"
        tok_task = asyncio.ensure_future(agent_iter.__anext__())
        waiters = {tok_task} if route_task.done() else {tok_task, route_task}
        done, _ = await asyncio.wait(
            waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
        )
        if route_task in done and tok_task not in done:
            # Jev answered mid-pull: decide now.
            try:
                quick = route_task.result()
            except Exception:
                quick = None
            if quick is not None:
                # Prefab win: discard the stream. The in-flight pull is
                # cancelled (it never steps past a tool_call yield) and the
                # generator closed so its finally blocks run.
                tok_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await tok_task
                with contextlib.suppress(Exception):
                    await agent_iter.aclose()
                return buffered, quick, "jev"
            # "other": the LLM stands. Drain the in-flight token instead of
            # cancelling it — cancellation would kill the generator.
            try:
                buffered.append(await tok_task)
            except StopAsyncIteration:
                pass
            return buffered, None, "jev"
        if tok_task not in done:
            # Cap expired with the next token still in flight: the cap is a
            # heuristic, not a hard deadline, so drain it — never cancel.
            try:
                buffered.append(await tok_task)
            except StopAsyncIteration:
                return buffered, None, "llm"
            return buffered, None, "cap"
        # The token arrived first.
        try:
            token = tok_task.result()
        except StopAsyncIteration:
            return buffered, None, "llm"
        buffered.append(token)
        if isinstance(token, str) or token.get("type") == "finish":
            return buffered, None, "llm"
        if token.get("type") == "tool_call" and not route_task.done():
            # Execution is one __anext__ away: hold the stream and let Jev
            # decide first. Never execute a tool while the race is open.
            done2, _ = await asyncio.wait(
                {route_task}, timeout=max(0.0, deadline - time.perf_counter())
            )
            if route_task in done2:
                try:
                    quick = route_task.result()
                except Exception:
                    quick = None
                if quick is not None:
                    with contextlib.suppress(Exception):
                        await agent_iter.aclose()
                    return buffered, quick, "jev"
                return buffered, None, "jev"
            return buffered, None, "cap"
        if route_task.done() and tok_task in done:
            # The route resolved while a benign token (text/inference_end)
            # was in flight; decide now, with no pull pending.
            try:
                quick = route_task.result()
            except Exception:
                quick = None
            if quick is not None:
                with contextlib.suppress(Exception):
                    await agent_iter.aclose()
                return buffered, quick, "jev"
            return buffered, None, "jev"
        # Benign token buffered; keep racing.


async def _replay_then_live(
    agent_iter: AsyncIterator[dict | str],
    buffered: list,
) -> AsyncIterator[dict | str]:
    """Yield the race's buffered tokens, then the agent's remaining stream."""
    for token in buffered:
        yield token
    async for token in agent_iter:
        yield token


class VoiceTurn:
    """One utterance's lifecycle: owns the TTS session, the race arms and the teardown."""

    def __init__(
        self,
        client_meta: dict | None = None,
        preopened_stt=None,
        preopened_tts_session=None,
        streaming_path: bool = False,
    ) -> None:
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
        self.stt_timing: dict = {}
        self.streaming_path = streaming_path
        self.preopened_stt = preopened_stt
        self.preopened_ws = preopened_stt

        # Open the TTS socket NOW, in parallel with STT: the handshake costs
        # ~0.5s and does not depend on the transcript, so overlapping it with
        # STT hides it from the user's wait instead of adding it at the end.
        if preopened_tts_session is not None:
            self.session = preopened_tts_session
            self.connect_task = None  # already started
            self.perf["t_connect"] = time.perf_counter()
            self.perf["t_connected_early"] = True
        else:
            self.session = get_tts_provider().session()
            self.connect_task = asyncio.create_task(self.session.start())
            self.perf["t_connect"] = time.perf_counter()
        self.sanitizer = MarkdownSanitizer(clause_split=True)

    # ── lifecycle ──────────────────────────────────────────────────────

    async def run(self, stream: AsyncIterable[bytes]) -> AsyncIterator[dict | bytes]:
        """The turn, top to bottom; see voice_agent_logic for the yields."""
        # Real-time streaming STT: the Deepgram WebSocket opens first, then each
        # raw PCM16 (16 kHz mono) chunk is forwarded as it arrives.
        perf = self.perf
        stats = self.stats
        session = self.session
        sanitizer = self.sanitizer

        # Pre-open the STT socket in parallel with the TTS handshake so the
        # connect cost (0.4-1.9s) overlaps the client wait / STT listen instead
        # of being pure latency. Only Deepgram supports pre-open; other providers
        # (and fakes) fall back to opening their own socket.
        stt_preconnect_task = None
        preopened_ws = self.preopened_stt
        if preopened_ws is None:
            stt_preconnect_task = asyncio.create_task(preconnect_stt(language="es"))

        try:
            perf["t_stt"] = time.perf_counter()
            if stt_preconnect_task is not None:
                try:
                    preopened_ws = await stt_preconnect_task
                except Exception:
                    preopened_ws = None
            transcription = await transcribe_stream_with_fallback(
                stream,
                language="es",
                preopened_ws=preopened_ws,
                timing=self.stt_timing,
            )
        except BaseException:
            # The socket was opened before STT; when STT itself raises the
            # error must not leave the handshake task or the session running.
            if stt_preconnect_task is not None and not stt_preconnect_task.done():
                stt_preconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stt_preconnect_task
            if self.connect_task is not None:
                self.connect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self.connect_task
            with contextlib.suppress(Exception):
                await session.close()
            if preopened_ws is not None:
                with contextlib.suppress(Exception):
                    await preopened_ws.close()
            raise
        # Defense in depth: never let the wake word reach the router or the LLM.
        transcription = _strip_wake_word(transcription)
        perf["eos"] = time.perf_counter()
        perf["stt"] = (perf["eos"] - perf["t_stt"]) * 1000
        perf["transcript"] = transcription
        perf["stt_timing"] = self.stt_timing
        # The handshake overlapped STT if it finished before the user stopped talking.
        perf["connect_overlapped"] = (self.connect_task.done() if self.connect_task is not None else True)
        # Perceived timeline: anchor at t_client_stop minus client-reported lag
        # (true end of speech). The router fills it when the end frame arrives.
        meta = self.client_meta or {}
        perf["t_client_stop"] = meta.get("t_client_stop")
        perf["client_lag_ms"] = meta.get("client_lag_ms", 0)

        self.transcription = transcription

        if not transcription.strip():
            # Empty turn: tear down and yield end.
            if stt_preconnect_task is not None and not stt_preconnect_task.done():
                stt_preconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await stt_preconnect_task
            if self.connect_task is not None:
                self.connect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self.connect_task
            with contextlib.suppress(Exception):
                await session.close()
            if preopened_ws is not None:
                with contextlib.suppress(Exception):
                    await preopened_ws.close()
            print_empty_turn(perf)
            if self.streaming_path:
                yield {"type": "end"}
            return

        self._record_speech()
        quick = await self._route()

        if quick == "":
            # Empty fastpath (wake turn): no model, no history, nothing saved.
            await self._teardown()
            print_empty_turn(perf)
            yield {"type": "end"}
            return

        if quick is None:
            # Stage 2 — the race: Jev starts first and flies while the history
            # loads from the DB; the LLM starts right after. Whoever is ready
            # first wins, resolved at the first spoken unit inside the producer.
            self.messages, self.conv_id = await asyncio.to_thread(get_history)
            self.base_len = len(self.messages)
            self.messages.append({'role': 'user', 'content': self.transcription})

        perf["t_route_start"] = time.perf_counter()
        route_task = asyncio.create_task(route_fast_path(self.transcription, perf))

        producer_task = asyncio.create_task(self._produce(route_task))
        try:
            async for frame in self._consume_pcm():
                yield frame
        finally:
            producer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await producer_task
            await self._teardown()
            await self._persist()
            print_voice_summary(perf, stats, session)

    # ── pieces ─────────────────────────────────────────────────────────

    def _record_speech(self) -> None:
        """Freeze the STT timings and strip the wake word — defense in
        depth: it must never reach the route or the LLM."""
        self.transcription = _strip_wake_word(self.transcription)
        self.perf["eos"] = time.perf_counter()
        self.perf["stt"] = (self.perf["eos"] - self.perf["t_stt"]) * 1000
        self.perf["transcript"] = self.transcription
        self.perf["stt_timing"] = self.stt_timing
        self.perf["connect_overlapped"] = (self.connect_task.done() if self.connect_task is not None else True)
        self.perf["t_client_stop"] = self.client_meta.get("t_client_stop")
        self.perf["client_lag_ms"] = self.client_meta.get("client_lag_ms", 0)

    async def _route(self) -> str | None:
        """Stage 1 — the regex fast path: written time/weather questions and
        the empty case, decided locally, network-free, in a fraction of a
        millisecond."""
        self.perf["t_route_start"] = time.perf_counter()
        self.quick = await route_fast_path(self.transcription, self.perf)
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
            if self.connect_task is not None:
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
        if self.connect_task is not None:
            self.connect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.connect_task
        if self.jev_task is not None:
            self.jev_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.jev_task
        with contextlib.suppress(Exception):
            await self.session.close()

    # ── producer & consumer ─────────────────────────────────────────────

    async def _produce(self, route_task: asyncio.Task) -> None:
        """Consume LLM tokens, sanitizing and pushing each complete sentence."""
        pending: list[str] = []
        t_agent = time.perf_counter()
        try:
            # Fast path checked INSIDE try: returning before it would skip the
            # finally below and leave session.audio() waiting forever.
            # The iterator is created BEFORE the race: calling the async
            # generator only builds it (the body, including the client
            # connect, runs on the first pull inside the race), so the LLM's
            # TTFT overlaps Jev's classification instead of queueing behind
            # it. Side effect: get_model_config_for now also runs on prefab
            # turns — one single-row read, ms-scale.
            orchestrator = get_model_config_for('orchestrator')
            agent_iter = openai_agent(
                messages=self.messages,
                model=orchestrator[2],
                provider=orchestrator[1],
                thinking_process=orchestrator[3],
                max_rounds=10,
                tool_schemas=ORCHESTRATOR_TOOL_SCHEMAS,
                conv_id=self.conv_id,
            )
            buffered, quick, race_outcome = await _race_llm_vs_jev(agent_iter, route_task)
            self.perf["intent_ms"] = (time.perf_counter() - self.perf["t_route_start"]) * 1000
            self.perf["race"] = race_outcome
            if quick is not None:
                self.perf["fast_path"] = True
                self.perf["say_text"] = quick
                await self.push_turn(quick)
                return
            # Known approximation: perf["first_text"] is stamped at replay
            # time below, slightly after the token truly arrived (it sat in
            # the race buffer first).
            _pushed_text_this_round = False
            async for token in _replay_then_live(agent_iter, buffered):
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
                        await self.push_turn(unit)
                        _pushed_text_this_round = True
                    continue
                if token.get("type") != "agent":
                    # Fallback ack: if the LLM is about to execute tools without
                    # having spoken anything, send a short ack so the user knows
                    # something is happening. The prompt asks for this, but the
                    # model sometimes skips it in early rounds.
                    if token.get("type") == "tool_call" and not _pushed_text_this_round:
                        await self.push_turn("Un momento.")
                        _pushed_text_this_round = True
                    continue  # tool_call / tool_result carry no spoken content
                if "first_text" not in self.perf:
                    self.perf["first_text"] = time.perf_counter()
                    self.perf["first_text_ms"] = (self.perf["first_text"] - t_agent) * 1000
                pending = self.sanitizer.push(token.get("content", ""))
                sanitize_chunk_report(self.sanitizer)
                for unit in pending:
                    await self.push_turn(unit)
                    _pushed_text_this_round = True
        except Exception as exc:
            voicelog.log(f"agent ! error: {exc}")
        finally:
            try:
                pending = self.sanitizer.flush()
                sanitize_chunk_report(self.sanitizer, force=True)
                sanitize_stream_report(self.sanitizer)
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
        if self.streaming_path:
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
        else:
            async for wav_bytes in iter_wav_turns(self.session):
                audio_ms = _wav_duration_ms(wav_bytes)
                nbytes = len(wav_bytes)
                self.stats["turns"] += 1
                self.stats["audio_ms"] += audio_ms
                self.stats["bytes"] += nbytes
                if self.stats["turns"] == 1:
                    self.stats["first_audio"] = time.perf_counter()
                    self.stats["p1_audio"] = audio_ms
                    t_first_push = getattr(self.session, "t_first_push", None)
                    if t_first_push is not None and getattr(self.session, "first_audio_s", None):
                        try:
                            self.stats["ttfb"] = (self.session.first_audio_s - t_first_push) * 1000
                        except Exception:
                            self.stats["ttfb"] = -1.0
                yield wav_bytes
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
    streaming_path: bool = False,
    client_meta: dict | None = None,
    preopened_stt=None,
    preopened_tts_session=None,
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
    turn = VoiceTurn(client_meta, preopened_stt, preopened_tts_session, streaming_path)
    async for item in turn.run(stream):
        yield item