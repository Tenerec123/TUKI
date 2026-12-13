"""Per-turn voice reporting: one readable block per turn, durations in seconds."""

import contextlib
import time

from ..tts import TTSSession
from . import log as voicelog


def _perceived_anchor(perf: dict) -> float:
    t_client_stop = perf.get("t_client_stop")
    if t_client_stop is not None:
        lag_s = perf.get("client_lag_ms", 0) or 0
        try:
            lag_s = float(lag_s) / 1000.0
        except (TypeError, ValueError):
            lag_s = 0.0
        return t_client_stop - lag_s
    return perf["t_req"]


def print_empty_turn(perf: dict) -> None:
    """One-line block for a turn that produced no speech."""
    anchor = _perceived_anchor(perf)
    lag_ms = perf.get("client_lag_ms", 0) or 0
    try:
        lag_s = float(lag_ms) / 1000.0
    except (TypeError, ValueError):
        lag_s = 0.0
    voicelog.log("---- turn ----")
    voicelog.log('heard    ""')
    if lag_s:
        voicelog.log(f"vad      client wait {lag_s:.2f}s  [silence + queue drain]")
    voicelog.log(f"total    {time.perf_counter() - anchor:.2f}s  (empty transcript)")


def print_voice_summary(perf: dict, stats: dict, session: TTSSession) -> None:
    """Emit the per-turn block: one line per step, top-down, all durations in seconds.

    ``perf`` durations are milliseconds except the raw perf_counter anchors
    (``t_req``/``t_client_stop``/``first_audio``), which are seconds. The
    perceived timeline anchors at ``t_client_stop`` (when the user stopped
    talking) when the router provides it, else at ``t_req``.
    """
    t_end = time.perf_counter()
    first = stats.get("first_audio")
    anchor = _perceived_anchor(perf)
    speech_to_audio = (first - anchor) if first is not None else None
    timing = perf.get("stt_timing", {})
    hidden = "yes" if perf.get("connect_overlapped") else "no"

    lag_ms = perf.get("client_lag_ms", 0) or 0
    try:
        lag_s = float(lag_ms) / 1000.0
    except (TypeError, ValueError):
        lag_s = 0.0

    voicelog.log("---- turn ----")
    voicelog.log(f'heard    "{perf.get("transcript", "")}"')
    if lag_s:
        voicelog.log(f"vad      client wait {lag_s:.2f}s  [silence + queue drain]")
    voicelog.log(
        f"stt      {perf['stt'] / 1000:.2f}s  "
        f"[connect {timing.get('connect', 0.0) / 1000:.2f} | "
        f"listen {timing.get('listen', 0.0) / 1000:.2f} | "
        f"finalize {timing.get('finalize', 0.0) / 1000:.2f}]"
    )

    if perf.get("fast_path"):
        confidence = perf.get("confidence")
        conf_s = "?" if confidence is None else f"{confidence:.2f}"
        voicelog.log(
            f"intent   {perf.get('intent', '?')}  conf {conf_s}  "
            f"(+{perf.get('intent_ms', -1.0) / 1000:.2f}s)"
        )
    else:
        voicelog.log(
            f"agent    first text +{perf.get('first_text_ms', -1.0) / 1000:.2f}s  "
            f"[connect ready: {hidden}]"
        )

    voicelog.log(
        f"tts      open {getattr(session, 'connect_ms', 0.0) / 1000:.2f}s  "
        f"[hidden under stt: {hidden}]  ttfb {stats.get('ttfb', -1.0) / 1000:.2f}s"
    )

    if perf.get("fast_path"):
        voicelog.log(
            f'said     "{perf.get("say_text", "")}"  '
            f"audio {stats.get('audio_ms', 0.0) / 1000:.2f}s"
        )
    else:
        voicelog.log(
            f"said     (llm) {int(stats.get('turns', 0))} turn(s)  "
            f"audio {stats.get('audio_ms', 0.0) / 1000:.2f}s"
        )

    s2a = "n/a" if speech_to_audio is None else f"{speech_to_audio:.2f}s"
    voicelog.log(f"total    {t_end - anchor:.2f}s  speech->audio {s2a}")
    with contextlib.suppress(Exception):
        session.report()
