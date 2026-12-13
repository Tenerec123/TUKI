"""Debug instrumentation for the voice-agent path (empty-transcript hunt).

Every WebSocket turn's raw audio is dumped to a WAV file and summarized in
one log line, so a "No STT provider produced a transcript" turn can be
diagnosed from the logs plus the dumped audio alone: if the mic sent
garbage, the stats line and the WAV show it; if the audio is fine, the
suspect moves to the STT session itself.

Temporary aid - remove (or gate) once the satellite pipeline is stable.
"""

import array
import struct
import time
from pathlib import Path

DUMP_DIR = Path("/app/voice_debug")
MAX_FILES = 20          # oldest dumps pruned; each turn is well under 1 MB
SAMPLE_RATE = 16000     # the WS voice contract: PCM16 mono 16 kHz


def audio_stats(pcm: bytes) -> str:
    """One-line signal summary of a PCM16 mono turn.

    A failing mic line is visible instantly: DC-offset garbage shows a
    lopsided ``head`` hex pattern, near-zero crossings and a fat RMS;
    healthy speech shows thousands of crossings per second.
    """
    n = len(pcm) // 2
    if not n:
        return "0 samples (empty)"
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    step = max(1, n // 4096)          # subsample long turns; stats only
    peak = 0
    acc = 0
    zc = 0
    count = 0
    prev = samples[0] >= 0
    for i in range(0, n, step):
        v = samples[i]
        magnitude = -v if v < 0 else v
        if magnitude > peak:
            peak = magnitude
        acc += v * v
        sign = v >= 0
        if sign != prev:
            zc += 1
            prev = sign
        count += 1
    rms = int((acc / count) ** 0.5) if count else 0
    secs = n / SAMPLE_RATE
    zc_per_s = int(zc / secs) if secs > 0 else 0
    return f"{secs:.2f}s peak={peak} rms={rms} zc/s={zc_per_s} head={pcm[:16].hex()}"


def dump_turn_audio(pcm: bytes, tag: str = "turn") -> str:
    """Write the turn's PCM16 mono as a WAV under DUMP_DIR; return the path.

    Best-effort by design: any failure returns a short error string - a
    debug aid must never break the voice path.
    """
    try:
        DUMP_DIR.mkdir(parents=True, exist_ok=True)
        files = sorted(DUMP_DIR.glob("turn_*.wav"))
        for old in files[: max(0, len(files) - MAX_FILES + 1)]:
            old.unlink(missing_ok=True)
        path = DUMP_DIR / time.strftime(f"turn_%Y%m%d_%H%M%S_{tag}.wav")
        wav_header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1,
            SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b"data", len(pcm),
        )
        path.write_bytes(wav_header + pcm)
        return str(path)
    except Exception as exc:
        return f"<dump failed: {exc}>"
