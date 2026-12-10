"""ASR-based English-subtitle verification for `sub-fallback.py` and `consolidate-subs.py`.

Subliminal can return the WRONG episode's subtitle, a foreign file can be named
`.en.srt`, and an UNTAGGED audio stream may not be English. This module runs speech
recognition on a window of the file's own English audio and compares it with the
candidate (`overlap()`); `media_stack.sublang` catches the language case, this catches
the wrong-episode case. `faster_whisper` is imported lazily.

Whole-file transcription (`transcribe_to_srt`) tries, in order: a remote ASR dispatcher over
SSH (`ASR_REMOTE_HOST`), local Cohere Transcribe 2 Nano on CPU (`ASR_LOCAL_MODEL`; `torch` and
`transformers` are imported lazily, only here), then faster-whisper. The window checks
(`asr_window`, `detect_language`) stay on faster-whisper. Playback never skips or aborts the
remote tier (that would move the work onto the local CPU); it only rate-limits the upload.

Playback-aware extraction: `_extract_wav` calls an optional `should_abort` before
spawning ffmpeg and every `_ABORT_POLL_S` while it runs; on a hit it kills ffmpeg,
deletes the partial wav and raises `ExtractionInterrupted` (caller waits, retries).

CLI mode (`python3 -m media_stack.subverify transcribe <video> <audio_index> <model>
<threads>`): `sub-fallback.py` runs the full-file transcription as a subprocess for an
external wall-clock timeout. The child builds its own Jellyfin gate from the parent's
`JELLYFIN_URL`/`JELLYFIN_API_KEY` (a missing key is never "idle"). `SUB_FALLBACK_MAX_WAIT_MIN`
is the candidate's REMAINING cumulative allowance, checked after every poll. On every exit
the seconds spent waiting go to `CHILD_PLAYBACK_WAIT_REPORT_FILENAME` in `TMPDIR` so the
parent can deduct them; a successful run also writes which engine produced the SRT and why
the earlier tiers were not used to `CHILD_ASR_REPORT_FILENAME`. Exit codes: 0 success (SRT on
stdout), 1 failure, 2 playback wait exceeded (parent ends the run), 3 no `JELLYFIN_API_KEY`.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Callable

from media_stack.audio import is_commentary_audio
from media_stack.envconfig import env_float
from media_stack.lang import is_english_tag

if TYPE_CHECKING:
    import numpy as np

# 4+ letters only for `word_ratio`: short function words would inflate overlap.
_WORD_RE = re.compile(r"[a-z']+")
_MIN_OVERLAP_WORD_LEN = 4

_ALL_WORDS_RE = re.compile(r"[a-z']+")

_CUE_TIME_RE = re.compile(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)")

_ABORT_POLL_S = 5

CHILD_PLAYBACK_WAIT_REPORT_FILENAME = "child_playback_wait_spent_s.txt"
CHILD_ASR_REPORT_FILENAME = "child_asr_report.json"


class ExtractionInterrupted(Exception):
    """`should_abort()` fired; the partial wav is deleted, retry from scratch."""


def english_audio_stream(probe_info: dict) -> int | None:
    """Audio stream index to run ASR against, commentary tracks excluded:
      1. explicitly tagged English; the `default`-flagged one wins, else the first.
      2. untagged / `und`, first match: UNVERIFIED (`sub-fallback.py` requires a passing
         `detect_language` first).
      3. `None`: all confidently non-English; skip rather than score it as a mismatch.
    """
    audio = [s for s in probe_info.get("streams", []) if s.get("codec_type") == "audio"]
    candidates = [s for s in audio if not is_commentary_audio(s)]
    if not candidates:
        return None
    explicit = [s for s in candidates
                if is_english_tag((s.get("tags") or {}).get("language"))]
    if explicit:
        default = next(
            (s for s in explicit if (s.get("disposition") or {}).get("default")), None)
        return (default or explicit[0])["index"]
    for s in candidates:
        lang = ((s.get("tags") or {}).get("language") or "").strip().lower()
        if lang in ("", "und"):
            return s["index"]
    return None


def is_audio_explicitly_english(probe_info: dict, audio_index: int) -> bool:
    """Stream at `audio_index` has an explicit English tag (tier 1 above)."""
    for s in probe_info.get("streams", []):
        if s.get("codec_type") == "audio" and s.get("index") == audio_index:
            return is_english_tag((s.get("tags") or {}).get("language"))
    return False


def _extract_wav(video: Path, audio_index: int, start_s: float | None,
                  dur_s: float | None, *, workdir: Path | None = None,
                  should_abort: Callable[[], bool] | None = None) -> Path:
    """16 kHz mono wav of `audio_index` in a fresh temp file (`None` start/dur = whole
    file); the caller deletes it. In-process callers must pass `workdir` (per-candidate
    local disk); `None` (tempfile default, honors `TMPDIR`) is for CLI mode only.
    `should_abort` raises `ExtractionInterrupted`."""
    if should_abort is not None and should_abort():
        raise ExtractionInterrupted(
            f"playback active/unknown; not starting extraction: {video}")

    fd, wav_name = tempfile.mkstemp(suffix=".wav", prefix="subverify_", dir=workdir)
    os.close(fd)
    wav = Path(wav_name)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_s is not None:
        cmd += ["-ss", str(start_s)]
    if dur_s is not None:
        cmd += ["-t", str(dur_s)]
    cmd += ["-i", str(video), "-map", f"0:{audio_index}",
            "-ac", "1", "-ar", "16000", str(wav)]
    timeout = max(120, int(dur_s) + 60) if dur_s is not None else 1800
    deadline = time.monotonic() + timeout

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stdout = stderr = ""
    try:
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=_ABORT_POLL_S)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError(
                        f"ffmpeg audio extract timed out after {timeout}s: {video}")
                if should_abort is not None and should_abort():
                    proc.terminate()
                    try:
                        proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                    raise ExtractionInterrupted(
                        f"playback active/unknown; aborted extraction: {video}")
        if proc.returncode != 0 or not wav.exists() or wav.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg audio extract failed ({video}, stream {audio_index}): "
                               f"{(stderr or '').strip()[:300]}")
    except BaseException:
        # Single cleanup point: no temp wav survives any failure path.
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        wav.unlink(missing_ok=True)
        raise

    return wav


_MODEL_CACHE: dict[tuple[str, int], object] = {}


def _get_model(model: str, threads: int):
    """Cached `WhisperModel` by (name, threads); loading is expensive."""
    key = (model, threads)
    cached = _MODEL_CACHE.get(key)
    if cached is not None:
        return cached
    from faster_whisper import WhisperModel  # lazy: heavy import, only needed to transcribe
    inst = WhisperModel(model, device="cpu", compute_type="int8", cpu_threads=threads)
    _MODEL_CACHE[key] = inst
    return inst


def _wav_samples(wav: Path):
    """Float32 samples in [-1, 1] of a mono 16 kHz s16 wav (what `_extract_wav` writes).
    faster-whisper's own decoder passes PyAV a kwarg PyAV 19 removed, so hand it an array."""
    import numpy as np  # lazy: faster-whisper's dependency, only needed to transcribe
    with wave.open(str(wav), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
            raise RuntimeError(
                f"unexpected wav format (want mono s16 16 kHz): {wav}: "
                f"{w.getnchannels()} ch, {w.getsampwidth()} B, {w.getframerate()} Hz")
        frames = w.readframes(w.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def asr_window(video: Path, audio_index: int, start_s: float | None, dur_s: float | None,
                model: str, threads: int, workdir: Path, *,
                should_abort: Callable[[], bool] | None = None) -> str:
    """Transcribe a window with faster-whisper, forcing English (use `detect_language`
    for a stream's real language). The temp wav is always removed."""
    wav = _extract_wav(video, audio_index, start_s, dur_s,
                       workdir=workdir, should_abort=should_abort)
    try:
        whisper = _get_model(model, threads)
        segments, _ = whisper.transcribe(
            _wav_samples(wav), language="en", vad_filter=True,
            condition_on_previous_text=False,
        )
        return " ".join(seg.text for seg in segments)
    finally:
        wav.unlink(missing_ok=True)


def detect_language(video: Path, audio_index: int, start_s: float, dur_s: float,
                     model: str, threads: int, workdir: Path, *,
                     should_abort: Callable[[], bool] | None = None) -> tuple[str, float]:
    """Whisper language-ID `(code, probability)` on a window, to vet an untagged/`und`
    stream. `model` must be multilingual (`WHISPER_LID_MODEL`, default `small`)."""
    wav = _extract_wav(video, audio_index, start_s, dur_s,
                       workdir=workdir, should_abort=should_abort)
    try:
        whisper = _get_model(model, threads)
        _, info = whisper.transcribe(_wav_samples(wav), vad_filter=True)
        return info.language, info.language_probability
    finally:
        wav.unlink(missing_ok=True)


def _srt_timestamp(seconds: float) -> str:
    """Seconds -> `HH:MM:SS,mmm`, rounding total ms first so `1.9996` carries to `00:00:02,000`."""
    total_ms = int(round(seconds * 1000))
    hours, rem_ms = divmod(total_ms, 3_600_000)
    minutes, rem_ms = divmod(rem_ms, 60_000)
    secs, millis = divmod(rem_ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


# Whisper's per-segment output is lowercase, unpunctuated and up to ~43 s: a punctuated
# prompt plus word timestamps fixes the text, and cues are rebuilt from the words.
_WHISPER_INITIAL_PROMPT = "Hello. Welcome back, everyone! How are you? I'm fine, thanks."
_CUE_MAX_CHARS = 84          # whole cue (two lines of up to 42)
_CUE_LINE_CHARS = 42
_CUE_MAX_SECONDS = 7.0
_CUE_SENTENCE_SPLIT_MIN_SECONDS = 1.0   # don't split at "." before this
_REPEAT_COLLAPSE_AT = 4      # a word repeated this many times in a row ...
_REPEAT_KEEP = 2             # ... is cut down to this many (ASR loop)
_SENTENCE_END_RE = re.compile(r"""[.!?]["')\]]*$""")
_REPEAT_KEY_RE = re.compile(r"[^\w']")

_Word = tuple[str, float, float]   # (text, start_s, end_s)


def _repeat_key(text: str) -> str:
    return _REPEAT_KEY_RE.sub("", text.lower())


def _collapse_repeats(words: list[_Word]) -> list[_Word]:
    """Cut `_REPEAT_COLLAPSE_AT`+ identical words (ignoring case/punctuation) to
    `_REPEAT_KEEP`: Whisper's loop over silence. Shorter runs ("no no no") stay."""
    out: list[_Word] = []
    i = 0
    while i < len(words):
        key = _repeat_key(words[i][0])
        j = i + 1
        if key:
            while j < len(words) and _repeat_key(words[j][0]) == key:
                j += 1
        run = words[i:j]
        out.extend(run[:_REPEAT_KEEP] if key and len(run) >= _REPEAT_COLLAPSE_AT else run)
        i = j
    return out


def _wrap_two_lines(words: list[str]) -> list[str] | None:
    """One line if it fits, else the most even two-line split; `None` if none fits."""
    whole = " ".join(words)
    if len(whole) <= _CUE_LINE_CHARS:
        return [whole]
    best: list[str] | None = None
    best_width = _CUE_LINE_CHARS + 1
    for k in range(1, len(words)):
        a, b = " ".join(words[:k]), " ".join(words[k:])
        width = max(len(a), len(b))
        if width <= _CUE_LINE_CHARS and width < best_width:
            best, best_width = [a, b], width
    return best


def _build_cues(words: list[_Word]) -> list[tuple[float, float, str]]:
    """Timed `words` -> cues `(start_s, end_s, text)`: split at sentence end after
    `_CUE_SENTENCE_SPLIT_MIN_SECONDS`, and BEFORE a word that would exceed the char,
    second or two-line limits. Repeat loops collapse first."""
    cleaned = [(t.strip(), s, e) for t, s, e in words]
    cleaned = _collapse_repeats([w for w in cleaned if w[0]])
    cues: list[tuple[float, float, str]] = []
    cur: list[_Word] = []

    def flush() -> None:
        if not cur:
            return
        texts = [w[0] for w in cur]
        text = "\n".join(_wrap_two_lines(texts) or [" ".join(texts)])
        start = cur[0][1]
        # Clamp: one badly aligned word could outlast the limit.
        end = min(max(cur[-1][2], start), start + _CUE_MAX_SECONDS)
        cues.append((start, end, text))
        cur.clear()

    for text, start, end in cleaned:
        if cur:
            candidate = [w[0] for w in cur] + [text]
            if (len(" ".join(candidate)) > _CUE_MAX_CHARS
                    or end - cur[0][1] > _CUE_MAX_SECONDS
                    or _wrap_two_lines(candidate) is None):
                flush()
        cur.append((text, start, end))
        if (_SENTENCE_END_RE.search(text)
                and end - cur[0][1] >= _CUE_SENTENCE_SPLIT_MIN_SECONDS):
            flush()
    flush()
    return cues


def _segment_words(seg) -> list[_Word]:
    """Timed words; with none from the aligner, spread the text over the span by characters."""
    words = getattr(seg, "words", None)
    if words:
        return [(w.word, w.start, w.end) for w in words]
    parts = (getattr(seg, "text", "") or "").split()
    total = sum(len(p) for p in parts)
    if not total:
        return []
    span = max(seg.end - seg.start, 0.0)
    out: list[_Word] = []
    pos = seg.start
    for p in parts:
        nxt = pos + span * len(p) / total
        out.append((p, pos, nxt))
        pos = nxt
    return out


# Whole-file transcription tiers: remote dispatcher, local Nano, faster-whisper.
DEFAULT_ASR_REMOTE_MODEL = "cohere-transcribe-2"
DEFAULT_ASR_REMOTE_TIMEOUT_MIN = 20.0
DEFAULT_ASR_LOCAL_MODEL = "CohereLabs/cohere-transcribe-2.0-nano"
_ASR_REMOTE_TIMEOUT_MIN_LIMIT = 1440.0
_NOTE_MAX_CHARS = 200

_SAMPLE_RATE = 16000          # what `_extract_wav` writes
_NANO_WINDOW_S = 120.0        # bounds Nano's memory: peak RSS about 4.9 GB at this size
_NANO_CUT_SEARCH_S = 5.0      # cuts land in the quietest frame of this much audio before the limit
_NANO_FRAME = 1600            # 100 ms


@dataclass(frozen=True)
class AsrSettings:
    """Which whole-file tiers run before faster-whisper. The defaults (no remote host, no Nano
    model) mean faster-whisper only."""
    remote_host: str = ""
    remote_model: str = DEFAULT_ASR_REMOTE_MODEL
    remote_timeout_s: float = DEFAULT_ASR_REMOTE_TIMEOUT_MIN * 60
    local_model: str = ""


def _asr_settings_from_env(env: dict[str, str]) -> AsrSettings:
    """`ASR_*` settings. `ASR_LOCAL_MODEL` unset means the default model; set to empty turns Nano off."""
    local = env.get("ASR_LOCAL_MODEL")
    timeout_min = env_float(
        env, "ASR_REMOTE_TIMEOUT_MIN", DEFAULT_ASR_REMOTE_TIMEOUT_MIN,
        _ASR_REMOTE_TIMEOUT_MIN_LIMIT, log=lambda msg: print(msg, file=sys.stderr))
    return AsrSettings(
        remote_host=env.get("ASR_REMOTE_HOST", "").strip(),
        remote_model=env.get("ASR_REMOTE_MODEL", "").strip() or DEFAULT_ASR_REMOTE_MODEL,
        remote_timeout_s=timeout_min * 60,
        local_model=DEFAULT_ASR_LOCAL_MODEL if local is None else local.strip(),
    )


def _short(text: str) -> str:
    return " ".join(text.split())[:_NOTE_MAX_CHARS]


def _usable_srt(text: str) -> str | None:
    """`text` parsed fully as SRT, then recomposed from the cues that have text and a positive
    duration (standard ` --> ` timestamps, renumbered); `None` if it does not parse or no cue
    is left. Callers count cues in the returned text, so it must not be the raw input."""
    import srt  # lazy, like `_wav_samples`
    try:
        kept = [cue for cue in srt.parse(text) if cue.content.strip() and cue.end > cue.start]
    except (srt.SRTParseError, ValueError, OverflowError):
        return None
    return srt.compose(kept) if kept else None


_REMOTE_MAX_SRT_BYTES = 8 * 1024 * 1024   # the bound the subtitle content gate applies downstream
_REMOTE_STDERR_BYTES = 4096


# While playback is active the upload is paced to about 8 Mbps: it shares a 100 Mbps uplink with
# Jellyfin streams. Idle, it runs at full speed.
_REMOTE_PLAYBACK_BYTES_PER_S = 1024 * 1024
_REMOTE_CHUNK_BYTES = 64 * 1024
_REMOTE_WRITER_JOIN_S = 5.0
_pace_sleep = time.sleep     # the writer's only sleep; a seam for tests


def _upload_wav(src: BinaryIO, stdin: BinaryIO, throttle: threading.Event,
                uploaded: threading.Event) -> None:
    """Writer thread: copy `src` to `stdin` in `_REMOTE_CHUNK_BYTES` pieces, sleeping after each
    one while `throttle` is set so the rate stays under `_REMOTE_PLAYBACK_BYTES_PER_S` (a flag
    change applies from the next chunk), then close both. `uploaded` is set only once every
    chunk was written and flushed and `stdin.close()` succeeded: the whole wav reached ssh's
    stdin pipe (whether the remote command read all of it is the dispatcher's to check). A read or write error (a write fails once ssh has exited or been killed) ends the
    upload quietly with `uploaded` unset."""
    try:
        with src:
            while chunk := src.read(_REMOTE_CHUNK_BYTES):
                stdin.write(chunk)
                stdin.flush()
                if throttle.is_set():
                    _pace_sleep(len(chunk) / _REMOTE_PLAYBACK_BYTES_PER_S)
        stdin.close()
        uploaded.set()
    except OSError:
        pass
    finally:
        try:
            stdin.close()
        except OSError:
            pass


def _set_throttle(throttle: threading.Event, should_abort: Callable[[], bool]) -> None:
    if should_abort():
        throttle.set()
    else:
        throttle.clear()


def _remote_transcribe(wav: Path, host: str, model: str, timeout_s: float,
                       should_abort: Callable[[], bool] | None = None
                       ) -> tuple[str | None, str]:
    """Send `wav` to the SSH forced-command dispatcher `host` (`ssh host model=M lang=en wait=0`,
    wav on stdin, SRT on stdout) and return `(srt, note)`: the SRT recomposed from its usable
    cues (`_usable_srt`). `srt` is `None` whenever the result is not usable (non-zero exit,
    timeout, ssh failure, output over `_REMOTE_MAX_SRT_BYTES` or not a parseable SRT with a
    usable cue, or the whole wav was not uploaded: a result on a truncated upload is discarded
    even with exit 0); the caller then transcribes locally. Playback never skips or aborts this tier,
    since the local tiers are worse during playback. Instead, while `should_abort()` is true
    (polled every `_ABORT_POLL_S` until the upload ends) the upload, which shares the uplink with
    Jellyfin, is paced to `_REMOTE_PLAYBACK_BYTES_PER_S`. `wait=0` asks the dispatcher to exit
    75 at once, before reading the upload, when it is busy (job lock held or no idle GPU) instead
    of queueing, so a busy server costs seconds and the local tiers take over."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
           "--", host, f"model={model}", "lang=en", "wait=0"]
    throttle = threading.Event()
    uploaded = threading.Event()
    if should_abort is not None:
        _set_throttle(throttle, should_abort)
    temps: list[Path] = []
    proc: subprocess.Popen | None = None
    writer: threading.Thread | None = None
    try:
        for suffix in (".srt", ".err"):
            fd, name = tempfile.mkstemp(suffix=suffix, prefix="subverify_remote_", dir=wav.parent)
            os.close(fd)
            temps.append(Path(name))
        out_path, err_path = temps
        src: BinaryIO | None = None
        try:
            src = open(wav, "rb")
            with open(out_path, "wb") as out_fh, open(err_path, "wb") as err_fh:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=out_fh, stderr=err_fh)
        except OSError as exc:
            if src is not None:
                src.close()
            return None, _short(f"ssh failed to start: {exc}")
        assert proc.stdin is not None
        thread = threading.Thread(target=_upload_wav, args=(src, proc.stdin, throttle, uploaded),
                                  name="subverify-upload", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            src.close()
            try:
                proc.stdin.close()
            except OSError:
                pass
            return None, "upload thread failed to start"
        writer = thread
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                rc = proc.wait(timeout=max(0.0, min(_ABORT_POLL_S, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if out_path.stat().st_size > _REMOTE_MAX_SRT_BYTES:
                    return None, "output over 8 MiB"
                if time.monotonic() >= deadline:
                    return None, f"timeout after {timeout_s:g}s"
                if should_abort is not None and writer.is_alive():
                    _set_throttle(throttle, should_abort)
        with open(err_path, "rb") as err_in:
            err_text = err_in.read(_REMOTE_STDERR_BYTES).decode(errors="replace")
        err_line = next((ln.strip() for ln in err_text.splitlines() if ln.strip()), "")
        if rc != 0:
            return None, _short(f"rc {rc}: {err_line}") if err_line else f"rc {rc}"
        # ssh exited, so the pipe's read end is closed: the writer finishes or hits EPIPE promptly.
        writer.join(timeout=_REMOTE_WRITER_JOIN_S)
        if not uploaded.is_set():
            return None, "upload incomplete"
        if out_path.stat().st_size > _REMOTE_MAX_SRT_BYTES:
            return None, "output over 8 MiB"
        usable = _usable_srt(out_path.read_text(encoding="utf-8", errors="replace"))
        if usable is None:
            return None, "rc 0 but output is not a usable SRT"
        # A warning on exit 0 (for example "subtitles may be incomplete") stays in the note, which
        # the caller records: the transcript is still used, as the local tiers can drop words too.
        return usable, _short(f"ok, {err_line}") if err_line else "ok"
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        if writer is not None:
            # Killing ssh closed the pipe's read end, so a blocked write fails and the writer exits.
            writer.join(timeout=_REMOTE_WRITER_JOIN_S)
        for path in temps:
            path.unlink(missing_ok=True)


def _nano_windows(samples: np.ndarray, window_s: float = _NANO_WINDOW_S,
                  search_s: float = _NANO_CUT_SEARCH_S) -> list[tuple[int, int]]:
    """Contiguous `(start, end)` sample ranges of at most `window_s` seconds. Each cut sits at
    the centre of the quietest 100 ms frame (lowest mean square) within `search_s` before the
    limit, so a window rarely ends mid-word; the last runs to the end."""
    import numpy as np  # lazy, like `_wav_samples`
    step = int(window_s * _SAMPLE_RATE)
    search = int(search_s * _SAMPLE_RATE)
    n = len(samples)
    pos = 0
    out: list[tuple[int, int]] = []
    while n - pos > step:
        lo, hi = pos + step - search, pos + step
        frames = samples[lo:hi][: (hi - lo) // _NANO_FRAME * _NANO_FRAME].reshape(-1, _NANO_FRAME)
        quietest = int(np.argmin((frames * frames).mean(axis=1)))
        cut = lo + quietest * _NANO_FRAME + _NANO_FRAME // 2
        out.append((pos, cut))
        pos = cut
    if n > pos:
        out.append((pos, n))
    return out


_NANO_CACHE: dict[str, tuple[Any, Any]] = {}


def _get_nano(model_id: str) -> tuple[Any, Any]:
    """Cached `(processor, model)` by model id; loading is expensive."""
    cached = _NANO_CACHE.get(model_id)
    if cached is not None:
        return cached
    import torch  # lazy: only the Nano tier needs torch and transformers
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor
    pair = (AutoProcessor.from_pretrained(model_id),
            AutoModelForSpeechSeq2Seq.from_pretrained(model_id, dtype=torch.float32).eval())
    _NANO_CACHE[model_id] = pair
    return pair


def _nano_words(samples: np.ndarray, model_id: str, threads: int) -> list[_Word]:
    """Timed words from Cohere Transcribe 2 Nano on CPU, one `_nano_windows` window at a time."""
    import torch
    torch.set_num_threads(threads)
    proc, model = _get_nano(model_id)
    words: list[_Word] = []
    for start, end in _nano_windows(samples):
        inputs = proc.apply_transcription_request(
            samples[start:end], language="en", transcript_mode="clean",
        ).to(model.device, dtype=model.dtype)
        with torch.inference_mode():
            out = model.generate(
                **{k: v for k, v in inputs.items() if k != "audio_chunk_index"},
                return_alignment_logits=True)
        text = proc.decode(out.sequences, skip_special_tokens=True)
        aligned = proc.align_word_timestamps(
            text, out.alignment_logits, inputs["attention_mask"], language="en",
            audio_chunk_index=inputs["audio_chunk_index"])
        if isinstance(aligned, list):
            aligned = aligned[0]
        offset = start / _SAMPLE_RATE
        for chunk in aligned["chunks"]:
            first, last = chunk["timestamp"]
            words.append((chunk["text"], first + offset,
                          (first if last is None else last) + offset))
    return words


def _whisper_words(samples: np.ndarray, model: str, threads: int) -> list[_Word]:
    """Timed words from faster-whisper (the last-resort tier)."""
    whisper = _get_model(model, threads)
    segments, _ = whisper.transcribe(
        samples, language="en", vad_filter=True,
        condition_on_previous_text=False,
        initial_prompt=_WHISPER_INITIAL_PROMPT, word_timestamps=True,
    )
    words: list[_Word] = []
    for seg in segments:
        words.extend(_segment_words(seg))
    return words


def _srt_from_words(words: list[_Word]) -> str:
    return "\n".join(
        f"{n}\n{_srt_timestamp(start)} --> {_srt_timestamp(end)}\n{text}\n"
        for n, (start, end, text) in enumerate(_build_cues(words), 1)
    )


def transcribe_to_srt(video: Path, audio_index: int, model: str, threads: int, *,
                      should_abort: Callable[[], bool] | None = None,
                      asr: AsrSettings | None = None,
                      report: dict[str, str] | None = None) -> str:
    """Whole-stream transcription as an SRT document. Slow: run via CLI mode.

    Tiers, each falling through to the next: the remote dispatcher (its SRT, recomposed
    from the usable cues), local Nano (`asr.local_model`), faster-whisper (`model`). A Nano failure of any kind
    is recorded, not raised. `report` is filled with `engine`, `remote` and `nano`: what
    produced the result and why the earlier tiers did not."""
    asr = asr or AsrSettings()
    report = report if report is not None else {}
    report.clear()
    wav = _extract_wav(video, audio_index, None, None, should_abort=should_abort)
    try:
        if asr.remote_host:
            srt, report["remote"] = _remote_transcribe(
                wav, asr.remote_host, asr.remote_model, asr.remote_timeout_s, should_abort)
            if srt is not None:
                report["engine"] = f"remote:{asr.remote_model}"
                report["nano"] = "not tried"
                return srt
        else:
            report["remote"] = "not configured"
        samples = _wav_samples(wav)
        words: list[_Word] | None = None
        if asr.local_model:
            try:
                nano = _nano_words(samples, asr.local_model, threads)
            except Exception as exc:
                report["nano"] = _short(f"{type(exc).__name__}: {exc}")
            else:
                if nano:
                    words = nano
                    report["engine"] = f"nano:{asr.local_model}"
                    report["nano"] = "ok"
                else:
                    report["nano"] = "no words"
        else:
            report["nano"] = "not configured"
        if words is None:
            words = _whisper_words(samples, model, threads)
            report["engine"] = f"whisper:{model}"
        return _srt_from_words(words)
    finally:
        wav.unlink(missing_ok=True)


def _words(text: str) -> set[str]:
    """Distinct lowercased 4+ letter words."""
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) >= _MIN_OVERLAP_WORD_LEN}


def _all_words(text: str) -> list[str]:
    """Every lowercased word in order."""
    return _ALL_WORDS_RE.findall(text.lower())


def _bigram_set(words: list[str]) -> set[tuple[str, str]]:
    return set(zip(words, words[1:]))


def _parse_srt_timestamp(ts: str) -> float:
    h, m, s = ts.replace(".", ",").split(":")
    secs, _, millis = s.partition(",")
    return int(h) * 3600 + int(m) * 60 + int(secs) + (int(millis or 0) / 1000 if millis else 0)


# Seconds either side of an ASR window searched for sidecar cues (timing drift).
OVERLAP_PAD_S = 30.0


def _sidecar_cues(srt_text: str) -> list[tuple[float, str]]:
    """`(start_s, text)` per timed cue."""
    cues = []
    for block in re.split(r"\n\s*\n", srt_text):
        m = _CUE_TIME_RE.search(block)
        if not m:
            continue
        lines = [ln for ln in block.splitlines() if "-->" not in ln]
        cues.append((_parse_srt_timestamp(m.group(1)), " ".join(lines)))
    return cues


def _match_ratios(asr_text: str, window_text: str) -> tuple[float, float, int]:
    """`overlap()`'s `(word_ratio, bigram_ratio, asr_word_count)`."""
    asr_words = _words(asr_text)
    window_words = _words(window_text)
    word_ratio = (len(asr_words & window_words) / len(asr_words)) if asr_words else 0.0

    asr_bigrams = _bigram_set(_all_words(asr_text))
    window_bigrams = _bigram_set(_all_words(window_text))
    bigram_ratio = (len(asr_bigrams & window_bigrams) / len(asr_bigrams)) if asr_bigrams else 0.0

    return word_ratio, bigram_ratio, len(asr_words)


def overlap(asr_text: str, srt_text: str, start_s: float, dur_s: float
           ) -> tuple[float, float, int]:
    """ASR text vs sidecar cues in `[start_s - 30, start_s + dur_s + 30]`:
    `(word_ratio, bigram_ratio, asr_word_count)`.
      - `word_ratio`: share of the ASR's distinct 4+-letter words found in the window.
      - `bigram_ratio`: share of ASR ordered word pairs (all words) found. A wrong
        episode shares vocabulary (names, catchphrases) but not pairs.
      - `asr_word_count`: vocabulary behind `word_ratio`; a high ratio over few words proves nothing.

    Calibration (small.en, 150 s, 9 right vs 18 wrong same-show pairings): word_ratio
    right 0.88-0.98, wrong up to 0.31; bigram_ratio right 0.77-0.94, wrong 0.01-0.09.
    """
    window_text = " ".join(
        text for cue_start, text in _sidecar_cues(srt_text)
        if start_s - OVERLAP_PAD_S <= cue_start <= start_s + dur_s + OVERLAP_PAD_S)
    return _match_ratios(asr_text, window_text)


# Acceptance thresholds for `overlap()` (calibration there); BOTH ratios required.
MIN_WORD_RATIO = 0.60
MIN_BIGRAM_RATIO = 0.40
MIN_ASR_WORDS = 15


# Verifying a real sidecar against an embedded GENERATED track, itself an ASR transcript
# standing in for the ASR text. Read in DISJOINT windows (middle of each third) so one
# shared passage cannot count as several matches.
UPGRADE_WINDOW_COUNT = 3
UPGRADE_WINDOW_S = 300.0
UPGRADE_MIN_PASSING_WINDOWS = 2
UPGRADE_FFPROBE_TIMEOUT_S = 60.0

_MARKUP_RE = re.compile(r"\{[^}]*\}|<[^>]+>")
_ESCAPE_RE = re.compile(r"\\[Nnh]")


def _decode_ffprobe_data(dump: str) -> bytes:
    """Bytes of an ffprobe `-show_data` hexdump (`%08x: ` + 40-char hex field + ASCII)."""
    out = bytearray()
    for line in dump.split("\n"):
        hexpart = line[10:50].replace(" ", "")
        if not hexpart:
            continue
        try:
            out += bytes.fromhex(hexpart)
        except ValueError:
            continue
    return bytes(out)


def _packet_text(data: bytes, codec: str) -> str:
    """Packet dialogue without markup; ASS cut to its text field (after the 8th comma)."""
    text = data.decode("utf-8", errors="replace")
    if codec == "ass":
        text = text.split(",", 8)[-1]
    return " ".join(_ESCAPE_RE.sub(" ", _MARKUP_RE.sub("", text)).split())


def embedded_text_window(video: Path, stream_index: int, codec: str,
                         start_s: float, dur_s: float,
                         timeout_s: float = UPGRADE_FFPROBE_TIMEOUT_S) -> str | None:
    """Dialogue of embedded text stream in `[start_s, start_s + dur_s)` via ffprobe; `None`
    when unreadable or the codec is not `subrip`/`ass`.

    Interval is `start%end` (absolute), not `start%+dur`: ffprobe measures `+dur` from the
    first packet it reads, so a seek landing in a quiet stretch silently moves the window.
    Packets before `start` that the seek drags in are dropped by `pts_time`."""
    if codec not in ("subrip", "ass"):
        return None
    end_s = start_s + dur_s
    cmd = ["ffprobe", "-v", "error", "-read_intervals", f"{start_s:.3f}%{end_s:.3f}",
           "-select_streams", str(stream_index), "-show_packets", "-show_data",
           "-of", "json", str(video)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        if r.returncode != 0:
            return None
        packets = json.loads(r.stdout).get("packets")
    except (subprocess.SubprocessError, OSError, ValueError, AttributeError):
        return None
    if not isinstance(packets, list):
        return None
    texts = []
    for p in packets:
        if not isinstance(p, dict) or not isinstance(p.get("data"), str):
            continue
        try:
            pts = float(p["pts_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (start_s <= pts < end_s):  # half-open: a boundary packet is in one window only
            continue
        t = _packet_text(_decode_ffprobe_data(p["data"]), codec)
        if t:
            texts.append(t)
    return " ".join(texts)


def upgrade_windows(duration_s: float) -> list[tuple[float, float]]:
    """Disjoint `(start_s, dur_s)` windows at the middle of each equal third; empty for a
    non-positive or non-finite duration."""
    if not (isinstance(duration_s, (int, float)) and math.isfinite(duration_s)) or duration_s <= 0:
        return []
    third = duration_s / UPGRADE_WINDOW_COUNT
    dur = min(UPGRADE_WINDOW_S, third)
    return [(third * i + (third - dur) / 2, dur) for i in range(UPGRADE_WINDOW_COUNT)]


def generated_track_windows(video: Path, stream: dict, duration_s: float
                            ) -> list[tuple[float, float, str]] | None:
    """Generated track `(start_s, dur_s, text)` per window; `None` if any is unreadable
    (a partial read is not evidence)."""
    windows = []
    for start, dur in upgrade_windows(duration_s):
        text = embedded_text_window(video, stream["index"], stream.get("codec_name") or "",
                                    start, dur)
        if text is None:
            return None
        windows.append((start, dur, text))
    return windows


def sidecar_ranges(windows: list[tuple[float, float, str]]) -> list[tuple[float, float]]:
    """Half-open `[lo, hi)` sidecar ranges: `OVERLAP_PAD_S` either side, capped at half
    the gap to the neighbour so ranges never overlap. Windows disjoint, in order."""
    ranges = []
    for i, (start, dur, _text) in enumerate(windows):
        end = start + dur
        lo = start - OVERLAP_PAD_S
        hi = end + OVERLAP_PAD_S
        if i > 0:
            prev_end = windows[i - 1][0] + windows[i - 1][1]
            lo = start - min(OVERLAP_PAD_S, max(0.0, start - prev_end) / 2)
        if i < len(windows) - 1:
            hi = end + min(OVERLAP_PAD_S, max(0.0, windows[i + 1][0] - end) / 2)
        ranges.append((lo, hi))
    return ranges


def judge_sidecar_against_windows(windows: list[tuple[float, float, str]], srt_text: str
                                  ) -> tuple[bool, str, int, int]:
    """Is `srt_text` the right episode's subtitle? A window is USABLE with >=
    `MIN_ASR_WORDS` generated words and PASSES at `MIN_WORD_RATIO` AND
    `MIN_BIGRAM_RATIO`; `UPGRADE_MIN_PASSING_WINDOWS` passes accept. Too little text
    is a refusal, never a pass. Evidence is disjoint: an overlapping window is not
    counted and each sidecar cue backs at most one window.

    Returns `(ok, reason, usable, evidence)`. `evidence` counts windows where BOTH
    sides have >= `MIN_ASR_WORDS` words; only those support a NEGATIVE ("wrong
    episode") verdict, so a correct but partial sidecar is undecided, not wrong."""
    if not windows:
        return False, "no verification windows (unknown duration)", 0, 0
    kept: list[tuple[float, float, str]] = []
    notes = []
    last_end = -math.inf
    for start, dur, gen_text in sorted(windows, key=lambda w: w[0]):
        if start < last_end - 1e-6:
            notes.append(f"{start:.0f}s: overlaps the window before it, not counted")
            continue
        last_end = start + dur
        kept.append((start, dur, gen_text))

    cues = _sidecar_cues(srt_text)
    ranges = sidecar_ranges(kept)
    assigned: set[int] = set()
    passing = usable = evidence = 0
    for (start, _dur, gen_text), (lo, hi) in zip(kept, ranges):
        mine = []
        for n, (cue_start, cue_text) in enumerate(cues):
            if n not in assigned and lo <= cue_start < hi:
                assigned.add(n)  # a cue backs one window only
                mine.append(cue_text)
        window_text = " ".join(mine)
        word_ratio, bigram_ratio, nwords = _match_ratios(gen_text, window_text)
        sidecar_words = len(_words(window_text))
        notes.append(f"{start:.0f}s: {nwords} words, word {word_ratio:.2f}, bigram {bigram_ratio:.2f}"
                     f", sidecar {sidecar_words} words")
        if nwords < MIN_ASR_WORDS:
            continue
        usable += 1
        if sidecar_words >= MIN_ASR_WORDS:
            evidence += 1
        if word_ratio >= MIN_WORD_RATIO and bigram_ratio >= MIN_BIGRAM_RATIO:
            passing += 1
    ok = passing >= UPGRADE_MIN_PASSING_WINDOWS
    return ok, (f"{passing} of {usable} usable window(s) match, "
                f"{UPGRADE_MIN_PASSING_WINDOWS} needed ({'; '.join(notes)})"), usable, evidence


def _cli_transcribe(argv: list[str]) -> int:
    import argparse

    from media_stack.clients.jellyfin import JellyfinClient
    from media_stack.paths import MEDIA_LAN_IP, MEDIA_STACK_ROOT, load_env_file

    ap = argparse.ArgumentParser(prog="python3 -m media_stack.subverify transcribe")
    ap.add_argument("video")
    ap.add_argument("audio_index", type=int)
    ap.add_argument("model")
    ap.add_argument("threads", type=int)
    ns = ap.parse_args(argv)

    env = {**load_env_file(MEDIA_STACK_ROOT / ".env"), **os.environ}
    jellyfin_key = env.get("JELLYFIN_API_KEY", "")
    jellyfin_url = env.get("JELLYFIN_URL") or f"http://{MEDIA_LAN_IP}:8096"
    if not jellyfin_key:
        # Never treat "no key" as idle (fail open).
        print("JELLYFIN_API_KEY is not set; refusing to extract blinded to "
              "Jellyfin playback state (a missing key is NOT treated as idle)",
              file=sys.stderr)
        return 3
    raw_max_wait = env.get("SUB_FALLBACK_MAX_WAIT_MIN")
    max_wait_min = 30.0
    # 24h bound as in the parent's `env_float`: `1e308 * 60` overflows to inf.
    max_wait_min_limit = 1440.0
    if raw_max_wait:
        # Unlike the parent's `env_float`, `0` is ACCEPTED: an exhausted allowance
        # means "no waiting", not the 30-minute default.
        try:
            parsed = float(raw_max_wait)
        except ValueError:
            print(f"SUB_FALLBACK_MAX_WAIT_MIN={raw_max_wait!r} is not a valid "
                  f"number; using default 30", file=sys.stderr)
        else:
            if math.isfinite(parsed) and 0 <= parsed <= max_wait_min_limit:
                max_wait_min = parsed
            else:
                print(f"SUB_FALLBACK_MAX_WAIT_MIN={raw_max_wait!r} must be a "
                      f"finite, non-negative number <= {max_wait_min_limit:g}; "
                      f"using default 30", file=sys.stderr)
    jellyfin = JellyfinClient(jellyfin_url)
    asr = _asr_settings_from_env(env)
    asr_report: dict[str, str] = {}

    def _busy() -> bool:
        sessions = jellyfin.now_playing_sessions(jellyfin_key)
        return sessions is None or len(sessions) > 0

    remaining_s = max_wait_min * 60   # cumulative across retries
    spent_s = 0.0                     # reported to the parent on every exit
    workdir = env.get("TMPDIR")

    def _report_spent() -> None:
        if not workdir:
            return
        try:
            (Path(workdir) / CHILD_PLAYBACK_WAIT_REPORT_FILENAME).write_text(
                f"{spent_s:.3f}")
        except OSError:
            pass

    def _write_asr_report() -> None:
        if not workdir:
            return
        try:
            (Path(workdir) / CHILD_ASR_REPORT_FILENAME).write_text(json.dumps(asr_report))
        except OSError:
            pass

    try:
        while True:
            try:
                srt = transcribe_to_srt(Path(ns.video), ns.audio_index, ns.model, ns.threads,
                                        should_abort=_busy, asr=asr, report=asr_report)
                _write_asr_report()
                sys.stdout.write(srt)
                return 0
            except ExtractionInterrupted:
                t0 = time.monotonic()
                while True:
                    busy = _busy()
                    elapsed = time.monotonic() - t0
                    # After EVERY poll: an idle last poll must not mask an exhausted budget.
                    if elapsed >= remaining_s:
                        spent_s += elapsed
                        print("playback wait exceeded SUB_FALLBACK_MAX_WAIT_MIN "
                              "(cumulative across every retry this transcription has made)",
                              file=sys.stderr)
                        return 2
                    if not busy:
                        break
                    time.sleep(_ABORT_POLL_S)
                this_wait = time.monotonic() - t0
                remaining_s -= this_wait
                spent_s += this_wait
                continue
            except Exception as exc:
                print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
                return 1
    finally:
        _report_spent()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "transcribe":
        raise SystemExit(_cli_transcribe(sys.argv[2:]))
    print("usage: python3 -m media_stack.subverify transcribe "
          "<video> <audio_index> <model> <threads>", file=sys.stderr)
    raise SystemExit(2)
