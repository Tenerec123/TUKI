"""Direct tests for voice_agent_logic's turn orchestration (R7).

The wake client contract this pins, end to end with scripted STT/LLM/TTS:
sentences flowing to TTS in order, the wire emitting pcm_start + raw PCM
(markers never on the wire), the wake-word strip reaching history, lazy
history loading per route decision, and the per-turn save.
"""

import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.ai.tts.base import TTSTurnEnd
from backend.ai.voice import agent as va


class _PCMStream:
    async def __anext__(self):
        raise StopAsyncIteration

    def __aiter__(self):
        return self


class _ScriptedSTT:
    def __init__(self, transcript: str):
        self._transcript = transcript

    async def transcribe(self, audio, **kwargs):
        return self._transcript

    async def transcribe_stream(self, chunks, **kwargs):
        return self._transcript


class _RecordingTTS:
    """Records pushes; emits scripted audio once enough pushes arrived."""

    def __init__(self, audio_items, wait_for=1):
        self.pushes: list[str] = []
        self.flushes = 0
        self.closed = 0
        self._audio_items = audio_items
        self._wait_for = wait_for
        self.sample_rate = 24000

    async def start(self):
        pass

    async def push_text(self, text):
        self.pushes.append(text)

    async def flush(self):
        self.flushes += 1

    async def clear(self):
        pass

    async def close(self):
        self.closed += 1

    def report(self):
        pass

    async def audio(self):
        while len(self.pushes) < self._wait_for:
            await asyncio.sleep(0.005)
        for item in self._audio_items:
            yield item
        return
        yield  # unreachable: makes this an async generator


def _turn(monkeypatch, transcript, agent_tokens, audio_items=None, wait_for=1):
    """Run one full scripted voice turn.

    Returns (tts, saved_rows, yielded_items, history_calls).
    """
    from backend.ai import stt as stt_pkg

    monkeypatch.setattr(stt_pkg, "get_available_stt_providers", lambda: ["deepgram"])
    monkeypatch.setattr(
        stt_pkg, "get_model_config_for",
        lambda usage: ["stt", "deepgram", "nova-2", None],
    )
    monkeypatch.setattr(va, "get_stt_provider", lambda name=None: _ScriptedSTT(transcript))
    # The race's Jev arm always concedes: these tests pin the LLM/prefab
    # flows, not the race (that lives in test_voice_router.py).
    monkeypatch.setattr(va, "classify_with_jev", lambda transcript, info: "other")

    history_calls: list[bool] = []

    def fake_history():
        history_calls.append(True)
        return ([{"role": "system", "content": "s"}], -1)

    monkeypatch.setattr(va, "get_history", fake_history)

    saved: list = []
    monkeypatch.setattr(va, "_save_voice_turn", lambda rows: saved.append(rows))

    async def fake_agent(**kwargs):
        messages = kwargs.get("messages")
        if messages is not None:
            messages.append({"role": "assistant", "content": "respuesta del agente"})
        await asyncio.sleep(0.02)
        for token in agent_tokens:
            yield token

    monkeypatch.setattr(va, "openai_agent", fake_agent)

    tts = _RecordingTTS(audio_items or [], wait_for=wait_for)
    monkeypatch.setattr(
        va, "get_tts_provider",
        lambda: type("P", (), {"session": staticmethod(lambda: tts)})(),
    )

    async def collect():
        return [item async for item in va.voice_agent_logic(_PCMStream())]

    items = asyncio.run(asyncio.wait_for(collect(), timeout=5.0))
    return tts, saved, items, history_calls


def test_prefab_turn_skips_history_and_llm(monkeypatch):
    tts, saved, items, history_calls = _turn(
        monkeypatch,
        transcript="que hora es",
        agent_tokens=[{"type": "agent", "content": "respuesta"}],
    )
    assert tts.pushes and tts.pushes[0].startswith("Son las")
    assert "respuesta" not in tts.pushes, "the LLM must not run for a prefab turn"
    assert history_calls == [], "a prefab turn must not touch history"
    assert items == []
    # Prefab turns DO persist (transcript + spoken reply), so the next turn
    # has the context; the LLM rows just never exist.
    rows = saved[0]
    assert rows[0].type == "prompt" and rows[0].text == "que hora es"
    agent_texts = [row.text for row in rows[1:] if row.type == "agent"]
    assert agent_texts and agent_texts[0].startswith("Son las")


def test_llm_sentences_flow_to_tts_in_order(monkeypatch):
    tts, _, _, history_calls = _turn(
        monkeypatch,
        transcript="contame tu dia",
        agent_tokens=[
            {"type": "agent", "content": "Hola."},
            {"type": "agent", "content": " ¿Cómo estás?"},
            {"type": "finish", "content": ""},
        ],
        wait_for=2,
    )
    assert tts.pushes == ["Hola.", "¿Cómo estás?"]
    assert tts.flushes >= 2, "each pushed sentence requests its audio"
    assert history_calls == [True]


def test_wire_contract_pcm_start_then_raw_pcm_never_markers(monkeypatch):
    pcm_a = b"\x01\x00\x02\x00"
    pcm_b = b"\x03\x00"
    tts, _, items, _ = _turn(
        monkeypatch,
        transcript="contame tu dia",
        agent_tokens=[{"type": "agent", "content": "Hola."}],
        audio_items=[pcm_a, TTSTurnEnd(index=1, chars=4, audio_ms=10.0), pcm_b],
    )
    assert items == [
        {"type": "pcm_start", "sample_rate": 24000},
        pcm_a,
        pcm_b,
    ], "pcm_start once, raw chunks after it, markers never on the wire"
    assert not any(isinstance(item, TTSTurnEnd) for item in items)


def test_wake_word_is_stripped_from_history_and_save(monkeypatch):
    tts, saved, _, _ = _turn(
        monkeypatch,
        transcript="alexa pon una tarea",
        agent_tokens=[{"type": "agent", "content": "Listo."}],
    )
    assert saved, "the turn must persist"
    rows = saved[0]
    assert rows[0].type == "prompt"
    assert rows[0].text == "pon una tarea", "the wake word must never persist"
    agent_texts = [row.text for row in rows[1:] if row.type == "agent"]
    assert "respuesta del agente" in agent_texts
    assert all("alexa" not in (row.text or "") for row in rows)


def test_empty_turn_saves_nothing_and_yields_end(monkeypatch):
    tts, saved, items, history_calls = _turn(
        monkeypatch,
        transcript="alexa",
        agent_tokens=[{"type": "agent", "content": "respuesta"}],
    )
    assert items == [{"type": "end"}]
    assert saved == [], "an empty turn is not persisted"
    assert history_calls == [], "an empty turn loads no history"
    assert tts.closed == 1, "the pre-STT socket must be torn down exactly once"
