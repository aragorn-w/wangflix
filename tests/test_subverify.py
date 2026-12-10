"""`media_stack.subverify`: ASR-based English-subtitle verification.

No real ffmpeg, whisper model or Jellyfin: `subprocess.Popen`, `subverify._get_model`
and (in CLI-mode tests) `JellyfinClient` are mocked.
"""

import itertools
import json
import os
import subprocess
import sys
import threading
import time
import wave
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
import pytest
import srt as srt_lib

from media_stack import subverify as sv
from tests._scripts import load_script


# --- english_audio_stream / is_audio_explicitly_english -----------------

def _astream(index, lang=None, codec_type="audio"):
    return {"index": index, "codec_type": codec_type,
            "tags": ({"language": lang} if lang is not None else {})}


def _stream(index, tags=None, **extra):
    return {"index": index, "codec_type": "audio", "tags": tags or {}, **extra}


@pytest.mark.parametrize("streams, expected", [
    pytest.param([_astream(1, "jpn"), _astream(2, "eng")], 2, id="prefers_explicit_english_tag"),
    pytest.param([_astream(1, "jpn"), _astream(3, None)], 3, id="falls_back_to_untagged_when_no_english"),
    pytest.param([_astream(1, "jpn"), _astream(2, "fre")], None, id="none_when_every_stream_confidently_foreign"),
    pytest.param([_stream(1, {"language": "eng", "title": "Director's Commentary"}),
                  _stream(2, {"language": "eng"})], 2, id="excludes_commentary_track_listed_first"),
    pytest.param([_stream(1, {"language": "eng"}, disposition={"visual_impaired": 1}),
                  _stream(2)], 2, id="excludes_audio_description_so_pick_falls_to_untagged_tier"),
    pytest.param([_stream(1, {"language": "eng"}),
                  _stream(2, {"language": "eng"}, disposition={"default": 1})], 2,
                 id="prefers_default_flagged_among_explicit_english"),
])
def test_english_audio_stream(streams, expected):
    result = sv.english_audio_stream({"streams": streams})
    assert result == expected
    assert (result is None) is (expected is None)


@pytest.mark.parametrize("streams, index, expected", [
    pytest.param([_astream(1, "jpn"), _astream(2, "eng")], 2, True, id="explicit_tag"),
    pytest.param([_astream(1, "jpn"), _astream(3, None)], 3, False, id="untagged"),
])
def test_is_audio_explicitly_english(streams, index, expected):
    assert sv.is_audio_explicitly_english({"streams": streams}, index) is expected


# --- overlap(): word_ratio + bigram_ratio + asr_word_count --------------

_SRT = """1
00:00:00,000 --> 00:00:03,000
Hello there, this episode begins right now.

2
00:04:50,000 --> 00:04:53,000
Something completely unrelated happens here later.

3
00:05:10,000 --> 00:05:13,000
The captain orders everyone to abandon ship immediately.

4
00:06:00,000 --> 00:06:03,000
Long after the window ends nobody mentions submarines again.
"""


def test_overlap_right_episode_passes_both_thresholds():
    asr_text = "the captain orders everyone abandon ship immediately right now"
    word_ratio, bigram_ratio, n = sv.overlap(asr_text, _SRT, start_s=300, dur_s=30)
    assert word_ratio >= 0.60
    assert bigram_ratio >= 0.40
    assert n >= 5


def test_overlap_wrong_episode_fails_threshold():
    asr_text = "purple bicycles orbit distant mountains quietly every morning"
    word_ratio, bigram_ratio, n = sv.overlap(asr_text, _SRT, start_s=300, dur_s=30)
    assert word_ratio < 0.60
    assert bigram_ratio < 0.40


# A wrong episode can share most of the right one's vocabulary in different word pairs;
# bigram_ratio must catch what word_ratio misses.
_WRONG_EPISODE_SRT = """1
00:00:00,000 --> 00:00:03,000
Peter tells homer the chicken fight starts tonight behind the bar.

2
00:00:04,000 --> 00:00:07,000
Lois warns meg that stewie brian quahog plans could ruin everything later.
"""
_WRONG_EPISODE_ASR = (
    "stewie warns everything later that brian ruin plans quahog could "
    "homer tells peter the fight chicken starts behind tonight bar lois meg"
)


def test_overlap_wrong_episode_with_shared_vocabulary_fails_on_bigram_despite_high_word_ratio():
    word_ratio, bigram_ratio, n = sv.overlap(
        _WRONG_EPISODE_ASR, _WRONG_EPISODE_SRT, start_s=0, dur_s=10)
    assert word_ratio >= 0.60   # same vocabulary
    assert bigram_ratio < 0.40  # scrambled order
    assert n >= 15


@pytest.mark.parametrize("asr_text, dur_s, expected", [
    # window = [270, 350] (start=300, dur=20); cue 4 at t=360 is outside it
    pytest.param("submarines mentioned nobody window ends long after", 20, 0.0,
                 id="excludes_cues_outside_the_padded_range"),
    # cue 2 at t=290s is before start_s=300 but within the 30s lookback pad
    pytest.param("something completely unrelated happens here later", 10, 1.0,
                 id="includes_cue_within_the_30s_pad"),
])
def test_overlap_window_padding(asr_text, dur_s, expected):
    word_ratio, _, _ = sv.overlap(asr_text, _SRT, start_s=300, dur_s=dur_s)
    assert word_ratio == expected


def test_overlap_no_asr_words_returns_zero_for_both_ratios():
    word_ratio, bigram_ratio, n = sv.overlap("", _SRT, start_s=300, dur_s=10)
    assert word_ratio == 0.0
    assert bigram_ratio == 0.0
    assert n == 0


# --- _extract_wav: Popen-based, playback-aware ---------------------------

class _FakeProc:
    """Popen stand-in; `communicate_plan` holds `("timeout",)` (raises TimeoutExpired) or `("ok", stdout, stderr)`, one per call."""

    def __init__(self, communicate_plan, returncode=0):
        self._plan = list(communicate_plan)
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self._exited = False

    def communicate(self, timeout=None):
        step = self._plan.pop(0)
        if step[0] == "timeout":
            raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=timeout)
        self._exited = True
        return step[1], step[2]

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def poll(self):
        return self.returncode if (self.terminated or self.killed or self._exited) else None


def _touch_output(cmd):
    """ffmpeg's real side effect: write to the output path (the last argv)."""
    Path(cmd[-1]).write_bytes(b"RIFF....WAVEfmt ")


class _FakePopen:
    """`Popen` replacement: writes the output file like ffmpeg (unless `touch=False`) and keeps the `cmd` and `proc` it served."""

    def __init__(self, plan=(("ok", "", ""),), returncode=0, touch=True):
        self.plan, self.returncode, self.touch = plan, returncode, touch

    def __call__(self, cmd, **kwargs):
        self.cmd = cmd
        if self.touch:
            _touch_output(cmd)
        self.proc = _FakeProc(self.plan, self.returncode)
        return self.proc


@pytest.fixture
def extract():
    """Run `_extract_wav` on /video.mkv against a fake ffmpeg; any wav it returns is removed at teardown."""
    made = []

    def run(popen, *args, **kwargs):
        with patch.object(sv.subprocess, "Popen", side_effect=popen):
            wav = sv._extract_wav(Path("/video.mkv"), *args, **kwargs)
        made.append(wav)
        return wav

    yield run
    for wav in made:
        wav.unlink(missing_ok=True)


@pytest.mark.parametrize("args, ss, t", [
    pytest.param((2, 10.0, 5.0), "10.0", "5.0", id="window"),
    pytest.param((0, None, None), None, None, id="whole_file_omits_ss_and_t"),
])
def test_extract_wav_builds_argv(extract, args, ss, t):
    popen = _FakePopen()
    assert extract(popen, *args).exists()
    cmd = popen.cmd
    assert cmd[cmd.index("-map") + 1] == f"0:{args[0]}"
    assert "/video.mkv" in cmd
    for flag, value in (("-ss", ss), ("-t", t)):
        if value is None:
            assert flag not in cmd
        else:
            assert cmd[cmd.index(flag) + 1] == value


def test_extract_wav_lands_in_given_workdir_and_is_removable(extract, tmp_path):
    """The wav lands inside the given workdir (never the system temp dir) and the caller can remove it."""
    wav = extract(_FakePopen(), 0, 1.0, 2.0, workdir=tmp_path)
    assert wav.exists()
    assert wav.parent == tmp_path
    wav.unlink()
    assert not wav.exists()


def test_extract_wav_ffmpeg_failure_raises_and_cleans_up(extract):
    with pytest.raises(RuntimeError, match="ffmpeg audio extract failed"):
        extract(_FakePopen([("ok", "", "boom")], returncode=1, touch=False), 0, 1.0, 2.0)


def test_extract_wav_checks_playback_before_ever_starting_ffmpeg():
    """A busy/unknown pre-start check raises ExtractionInterrupted without spawning ffmpeg."""
    with patch.object(sv.subprocess, "Popen") as mock_popen:
        with pytest.raises(sv.ExtractionInterrupted):
            sv._extract_wav(Path("/video.mkv"), 0, 1.0, 2.0, should_abort=lambda: True)
    mock_popen.assert_not_called()


def test_extract_wav_aborts_mid_run_terminates_and_cleans_up(extract):
    """should_abort firing after ffmpeg started terminates the running process."""
    popen = _FakePopen([("timeout",), ("ok", "", "")])
    # pass the pre-start check, fire on the first poll
    with pytest.raises(sv.ExtractionInterrupted):
        extract(popen, 0, 1.0, 2.0, should_abort=Mock(side_effect=[False, True]))
    assert popen.proc.terminated is True


def test_extract_wav_does_not_abort_when_should_abort_is_false(extract):
    extract(_FakePopen([("timeout",), ("ok", "", "")]), 0, 1.0, 2.0, should_abort=lambda: False)


def test_extract_wav_hard_deadline_kills_process_and_raises(extract):
    # plan[0]: ffmpeg still running; plan[1]: the blocking communicate() after kill().
    popen = _FakePopen([("timeout",), ("ok", "", "")], touch=False)
    # monotonic() jumps past the deadline on the first poll; repeat() tail avoids StopIteration.
    times = itertools.chain([0.0, 10_000_000.0], itertools.repeat(10_000_000.0))
    with patch.object(sv.time, "monotonic", side_effect=lambda: next(times)):
        with pytest.raises(RuntimeError, match="timed out"):
            extract(popen, 0, 1.0, 2.0, should_abort=lambda: False)


# --- _srt_timestamp: rounds TOTAL ms first, never a 4-digit ms field ----

@pytest.mark.parametrize("seconds, expected", [
    pytest.param(1.9996, "00:00:02,000", id="rounding_overflow_carries_into_seconds"),  # per-field rounding gave 00:00:01,1000
    pytest.param(3725.125, "01:02:05,125", id="ordinary_value"),
])
def test_srt_timestamp(seconds, expected):
    assert sv._srt_timestamp(seconds) == expected


# --- asr_window / transcribe_to_srt / detect_language (mocked extraction) -

_FakeSegment = SimpleNamespace


def _write_wav(path: Path, samples: list[int], rate: int = 16000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.array(samples, dtype="<i2").tobytes())
    return path


def _fake_wav(tmp_path: Path) -> Path:
    return _write_wav(tmp_path / "fake.wav", [0, 0, 0, 0])


def _model(segments=(), info=None):
    return SimpleNamespace(transcribe=lambda path, **kw: (list(segments), info))


@contextmanager
def _mocked_asr(wav, model):
    """Patch `_extract_wav` to hand back `wav` and `_get_model` to hand back `model`; yields both mocks."""
    with patch.object(sv, "_extract_wav", return_value=wav) as mock_extract, \
         patch.object(sv, "_get_model", return_value=model) as mock_get_model:
        yield mock_extract, mock_get_model


def _srt_of(tmp_path, segments):
    """`transcribe_to_srt` over fake segments; the extracted wav must be gone afterwards."""
    wav = _fake_wav(tmp_path)
    with _mocked_asr(wav, _model(segments)):
        srt = sv.transcribe_to_srt(Path("/video.mkv"), 1, "medium.en", 6)
    assert not wav.exists()
    return srt


def test_wav_samples_scales_s16_to_float32_in_unit_range(tmp_path):
    wav = _write_wav(tmp_path / "t.wav", [0, 16384, -16384, 32767, -32768])
    samples = sv._wav_samples(wav)

    assert samples.dtype == np.float32
    assert samples.tolist() == [0.0, 0.5, -0.5, 32767 / 32768, -1.0]


def test_wav_samples_rejects_a_wav_that_is_not_16_khz(tmp_path):
    wav = _write_wav(tmp_path / "t.wav", [0, 1, 2], rate=44100)
    with pytest.raises(RuntimeError) as exc:
        sv._wav_samples(wav)
    assert str(wav) in str(exc.value)


def test_asr_window_concatenates_segment_text_and_cleans_up_wav(tmp_path):
    wav = _fake_wav(tmp_path)
    model = _model([_FakeSegment(text=" hello "), _FakeSegment(text="world ")])
    with _mocked_asr(wav, model) as (mock_extract, mock_get_model):
        text = sv.asr_window(Path("/video.mkv"), 1, 300, 30, "small.en", 4, tmp_path)

    assert text == " hello  world "
    mock_extract.assert_called_once_with(
        Path("/video.mkv"), 1, 300, 30, workdir=tmp_path, should_abort=None)
    mock_get_model.assert_called_once_with("small.en", 4)
    assert not wav.exists()


def test_asr_window_forwards_should_abort_to_extract_wav(tmp_path):
    sentinel = lambda: False  # noqa: E731
    with _mocked_asr(_fake_wav(tmp_path), _model()) as (mock_extract, _):
        sv.asr_window(Path("/video.mkv"), 1, 300, 30, "small.en", 4, Path("/work"),
                     should_abort=sentinel)
    mock_extract.assert_called_once_with(
        Path("/video.mkv"), 1, 300, 30, workdir=Path("/work"), should_abort=sentinel)


def test_transcribe_to_srt_without_word_timings_still_builds_sequential_cues(tmp_path):
    """Segments with no `.words` fall back to spreading the text over the segment's span."""
    srt = _srt_of(tmp_path, [
        _FakeSegment(text=" Hello there. ", start=0.0, end=2.5),
        _FakeSegment(text="", start=2.5, end=2.6),  # empty text dropped
        _FakeSegment(text="General Kenobi.", start=3.0, end=5.0),
    ])

    assert "1\n00:00:00,000 --> 00:00:02,500\nHello there." in srt
    assert "2\n00:00:03,000 --> 00:00:05,000\nGeneral Kenobi." in srt


def test_a_30_second_segment_without_word_timings_is_cut_into_cues_of_at_most_7_seconds(tmp_path):
    """A long segment with no alignment is cut into consecutive cues of at most 7 s and two 42-character lines."""
    text_ = " ".join(f"word{i}" for i in range(60)) + "."
    srt = _srt_of(tmp_path, [_FakeSegment(text=" " + text_, start=10.0, end=40.0)])

    spans = [tuple(sv._parse_srt_timestamp(t) for t in m.groups())
             for m in sv._CUE_TIME_RE.finditer(srt)]
    assert len(spans) >= 5
    assert all(end - start <= 7.0 + 1e-6 for start, end in spans)
    assert spans[0][0] == pytest.approx(10.0) and spans[-1][1] == pytest.approx(40.0, abs=0.01)
    assert all(a[1] <= b[0] + 1e-6 for a, b in zip(spans, spans[1:]))  # consecutive, no overlap
    body_lines = [ln for ln in srt.split("\n") if ln and "-->" not in ln and not ln.isdigit()]
    assert " ".join(body_lines) == text_
    assert all(len(ln) <= 42 for ln in body_lines)


def test_transcribe_to_srt_empty_segments_yields_empty_string(tmp_path):
    assert _srt_of(tmp_path, []) == ""


def _sw(word, start, end):
    """A faster-whisper-shaped Word."""
    return SimpleNamespace(word=word, start=start, end=end, probability=0.9)


def test_transcribe_to_srt_builds_cues_from_words_not_segments(tmp_path):
    """A two-sentence segment becomes two cues split at the sentence end, timed first-word-start to last-word-end."""
    srt = _srt_of(tmp_path, [_FakeSegment(text=" Hello there. How are you?", start=0.0, end=20.0, words=[
        _sw(" Hello", 0.5, 0.9), _sw(" there.", 1.0, 1.6),
        _sw(" How", 10.0, 10.2), _sw(" are", 10.2, 10.4), _sw(" you?", 10.4, 11.0),
    ])])

    assert srt == ("1\n00:00:00,500 --> 00:00:01,600\nHello there.\n"
                   "\n"
                   "2\n00:00:10,000 --> 00:00:11,000\nHow are you?\n")


def _w(text, start, end):
    return (text, start, end)


@pytest.mark.parametrize("words, expected", [
    pytest.param(
        [_w(" Hello", 0.0, 0.4), _w(" there.", 0.5, 1.2),
         _w(" How", 1.3, 1.5), _w(" are", 1.5, 1.7), _w(" you?", 1.7, 2.2)],
        [(0.0, 1.2, "Hello there."), (1.3, 2.2, "How are you?")],
        id="splits_at_sentence_end_once_a_second_has_passed"),
    pytest.param(
        [_w("Hi.", 0.0, 0.3), _w("there", 0.4, 0.8), _w("friend.", 0.9, 1.5)],
        [(0.0, 1.5, "Hi. there friend.")],
        id="does_not_split_at_punctuation_before_one_second"),
    pytest.param(
        [_w("x" * 40, 0.0, 0.5), _w("y" * 40, 0.5, 1.0), _w("z" * 40, 1.0, 1.5)],
        [(0.0, 1.0, "x" * 40 + "\n" + "y" * 40), (1.0, 1.5, "z" * 40)],
        id="splits_when_the_text_could_not_be_wrapped_into_two_42_char_lines"),
    pytest.param(
        [_w("hello", 0.0, 9.0)],
        [(0.0, 7.0, "hello")],
        id="clamps_a_single_word_longer_than_7_seconds"),
    pytest.param(
        [_w(" ", 0.0, 0.1), _w("", 0.1, 0.2)], [],
        id="drops_blank_words_and_empty_cues"),
    pytest.param(
        [_w("Jake", i * 0.3, i * 0.3 + 0.3) for i in range(6)]
        + [_w("help", 2.0, 2.3), _w("me.", 2.4, 3.0)],
        [(0.0, 3.0, "Jake Jake help me.")],
        id="collapses_a_hallucination_loop"),
])
def test_build_cues(words, expected):
    assert sv._build_cues(words) == expected


def test_build_cues_force_splits_before_exceeding_7_seconds():
    words = [_w(f"w{i}", float(i), float(i + 1)) for i in range(10)]  # 1 s each, no punctuation
    cues = sv._build_cues(words)
    assert [(start, end) for start, end, _ in cues] == [(0.0, 7.0), (7.0, 10.0)]
    assert [len(text.split()) for _, _, text in cues] == [7, 3]


def test_build_cues_wraps_onto_two_lines_at_a_word_boundary():
    words = "The quick brown fox jumps over the lazy dog again and again today".split()
    cues = sv._build_cues([_w(w, i * 0.1, i * 0.1 + 0.1) for i, w in enumerate(words)])
    assert len(cues) == 1
    lines = cues[0][2].split("\n")
    assert len(lines) == 2
    assert all(len(line) <= 42 for line in lines)
    assert " ".join(lines) == " ".join(words)


@pytest.mark.parametrize("words, expected", [
    pytest.param(["Jake", "Jake", "Jake", "Jake", "Jake", "help", "me"],
                 ["Jake", "Jake", "help", "me"], id="cuts_a_run_of_four_or_more_to_two"),
    pytest.param(["no", "no", "no", "way"], ["no", "no", "no", "way"],
                 id="leaves_runs_shorter_than_four_alone"),
])
def test_collapse_repeats(words, expected):
    out = sv._collapse_repeats([_w(w, 0.0, 0.1) for w in words])
    assert [w[0] for w in out] == expected


def test_detect_language_returns_info_fields_and_does_not_force_a_language(tmp_path):
    """detect_language must not pass language='en' to transcribe(); forcing it would defeat detection."""
    language, probability = "fr", 0.7
    wav = _fake_wav(tmp_path)
    seen = {}

    def _transcribe(audio, **kw):
        seen.update(kw, audio=audio)
        return [], SimpleNamespace(language=language, language_probability=probability)

    with _mocked_asr(wav, SimpleNamespace(transcribe=_transcribe)) as (mock_extract, mock_get_model):
        result = sv.detect_language(Path("/video.mkv"), 1, 150.0, 30.0, "small", 4, tmp_path)

    assert result == (language, probability)
    assert "language" not in seen
    # faster-whisper's own file decoder is broken on PyAV 19, so it must get decoded samples.
    assert isinstance(seen["audio"], np.ndarray) and seen["audio"].dtype == np.float32
    mock_get_model.assert_called_once_with("small", 4)
    mock_extract.assert_called_once_with(
        Path("/video.mkv"), 1, 150.0, 30.0, workdir=tmp_path, should_abort=None)
    assert not wav.exists()


@pytest.mark.parametrize("call", [
    pytest.param(lambda: sv.asr_window(Path("/video.mkv"), 1, 300, 30, "small.en", 4, Path("/work")),
                 id="asr_window"),
    pytest.param(lambda: sv.detect_language(Path("/video.mkv"), 1, 0.0, 30.0, "small", 4, Path("/work")),
                 id="detect_language"),
])
def test_wav_is_cleaned_up_even_when_transcription_raises(tmp_path, call):
    wav = _fake_wav(tmp_path)
    model = SimpleNamespace(transcribe=lambda path, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    with _mocked_asr(wav, model):
        with pytest.raises(RuntimeError):
            call()
    assert not wav.exists()


# --- _nano_windows: where the local model's audio is cut --------------

def _noise(seconds: float, seed: int = 0):
    return (np.random.default_rng(seed).standard_normal(int(seconds * 16000)) * 0.1).astype(np.float32)


def _assert_valid_windows(windows, n, limit):
    assert windows[0][0] == 0 and windows[-1][1] == n
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    assert all(0 < end - start <= limit for start, end in windows)


def test_nano_windows_short_audio_is_one_window():
    samples = _noise(10)
    assert sv._nano_windows(samples) == [(0, len(samples))]


def test_nano_windows_audio_of_exactly_the_window_length_is_one_window():
    samples = np.zeros(int(sv._NANO_WINDOW_S * 16000), dtype=np.float32)
    assert sv._nano_windows(samples) == [(0, len(samples))]


def test_nano_windows_empty_audio_has_no_windows():
    assert sv._nano_windows(np.zeros(0, dtype=np.float32)) == []


def test_nano_windows_cut_lands_in_a_silent_gap_inside_the_search_zone():
    samples = _noise(130)
    gap = (int(117.2 * 16000), int(117.5 * 16000))     # inside 115 s to 120 s
    samples[gap[0]:gap[1]] = 0.0
    windows = sv._nano_windows(samples)

    assert len(windows) == 2
    assert gap[0] <= windows[0][1] <= gap[1]
    _assert_valid_windows(windows, len(samples), int(sv._NANO_WINDOW_S * 16000))


def test_nano_windows_ignores_silence_before_the_search_zone():
    samples = _noise(130)
    samples[int(60 * 16000):int(61 * 16000)] = 0.0     # quiet, but not within 5 s of the limit
    (_, cut), _ = sv._nano_windows(samples)
    assert int((120 - sv._NANO_CUT_SEARCH_S) * 16000) <= cut <= 120 * 16000


@pytest.mark.parametrize("seconds", [0.3, 2.0, 2.01, 4.0, 5.7, 9.3, 12.0])
def test_nano_windows_cover_the_audio_without_gaps_overlaps_or_oversize_windows(seconds):
    samples = _noise(seconds, seed=int(seconds * 100))
    windows = sv._nano_windows(samples, window_s=2.0, search_s=0.5)
    _assert_valid_windows(windows, len(samples), 2 * 16000)


# --- _nano_words: timestamps are offset by each window's start ---------

def test_nano_word_times_are_offset_by_their_windows_start_and_a_missing_end_becomes_the_start(
        monkeypatch):
    samples = np.zeros(5 * 16000, dtype=np.float32)
    windows = sv._nano_windows(samples, window_s=2.0, search_s=0.5)
    assert len(windows) >= 3 and all(start > 0 for start, _ in windows[1:])
    real_windows = sv._nano_windows
    monkeypatch.setattr(sv, "_nano_windows", lambda samples: real_windows(samples, 2.0, 0.5))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(
        set_num_threads=lambda n: None, inference_mode=nullcontext))
    inputs = {"audio_chunk_index": [0], "attention_mask": [1]}
    proc = SimpleNamespace(
        apply_transcription_request=lambda audio, **kw: SimpleNamespace(
            to=lambda *a, **kw: inputs),
        decode=lambda sequences, **kw: "w x",
        align_word_timestamps=lambda *a, **kw: [{"chunks": [
            {"text": "w", "timestamp": (1.0, 1.5)}, {"text": "x", "timestamp": (2.0, None)}]}])
    model = SimpleNamespace(
        device="cpu", dtype=None,
        generate=lambda **kw: SimpleNamespace(sequences=[[0]], alignment_logits=None))
    monkeypatch.setattr(sv, "_get_nano", lambda model_id: (proc, model))

    words = sv._nano_words(samples, "org/nano", 1)

    expected = []
    for start, _ in windows:
        off = start / 16000
        expected += [("w", 1.0 + off, 1.5 + off), ("x", 2.0 + off, 2.0 + off)]
    assert words == expected


# --- _remote_transcribe: the SSH dispatcher, with a fake `ssh` first on PATH ----

_REMOTE_SRT = "1\n00:00:00,000 --> 00:00:01,000\nHi.\n"


def _cues(text: str) -> list[tuple]:
    return [(c.start, c.end, c.content) for c in srt_lib.parse(text)]


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """Install a fake `ssh` running `body` (sh); its argv and stdin land in `tmp_path/ssh-args`
    and `tmp_path/ssh-stdin`. Returns `install(body)`. The wav's directory is `tmp_path/work`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sv, "_ABORT_POLL_S", 0.05)

    def install(body: str) -> None:
        script = bindir / "ssh"
        script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{tmp_path}/ssh-args'\n{body}\n")
        script.chmod(0o755)

    return install


def _remote_wav(tmp_path: Path) -> Path:
    return _write_wav(tmp_path / "work" / "audio.wav", [1, -2, 3, -4])


def _assert_no_remote_leftovers(tmp_path: Path, wav: Path) -> None:
    assert list(wav.parent.iterdir()) == [wav]


def test_remote_transcribe_returns_the_srt_and_sends_model_lang_host_and_the_wav(tmp_path, fake_ssh):
    fake_ssh(f"cat > '{tmp_path}/ssh-stdin'\nprintf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'")
    wav = _remote_wav(tmp_path)

    text, note = sv._remote_transcribe(wav, "gpu-box", "cohere-transcribe-2", 30.0)

    assert note == "ok" and text is not None and " --> " in text
    assert _cues(text) == _cues(_REMOTE_SRT)
    args = (tmp_path / "ssh-args").read_text().split("\n")[:-1]
    assert args == ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30",
                    "-o", "ServerAliveCountMax=4", "--", "gpu-box", "model=cohere-transcribe-2", "lang=en",
                    "wait=0"]
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_a_paused_dispatcher_is_not_usable_and_the_note_has_its_reason(tmp_path, fake_ssh):
    fake_ssh("echo 'whisper-job: paused (GPU reserved), retry later' >&2\nexit 75")
    wav = _remote_wav(tmp_path)

    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)

    assert srt is None
    assert note == "rc 75: whisper-job: paused (GPU reserved), retry later"
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_a_failure_without_stderr_still_reports_the_exit_code(tmp_path, fake_ssh):
    fake_ssh("exit 255")
    wav = _remote_wav(tmp_path)
    assert sv._remote_transcribe(wav, "gpu-box", "m", 30.0) == (None, "rc 255")
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_note_is_the_first_nonblank_stderr_line_cut_to_200_chars(tmp_path, fake_ssh):
    fake_ssh(f"printf '\\n  \\n{'x' * 300}\\nsecond line\\n' >&2\nexit 3")
    srt, note = sv._remote_transcribe(_remote_wav(tmp_path), "gpu-box", "m", 30.0)
    assert srt is None
    assert note.startswith("rc 3: xxx") and "second" not in note and len(note) <= 200


@pytest.mark.parametrize("body", [
    "", "printf 'no cues here\\n'", "printf 'garbage --> garbage\\n'",
    "printf '1\\n00:00:01,000 --> 00:00:01,000\\nHi.\\n'",
    "printf '1\\n00:00:00,000 --> 00:00:01,000\\n  \\n'"],
    ids=["empty-stdout", "text-without-cues", "arrow-outside-a-cue", "zero-length-cue", "blank-cue"])
def test_remote_transcribe_exit_0_without_a_usable_srt_is_not_usable(tmp_path, fake_ssh, body):
    fake_ssh("cat > /dev/null\n" + body)
    wav = _remote_wav(tmp_path)
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)
    assert srt is None and "not a usable SRT" in note
    _assert_no_remote_leftovers(tmp_path, wav)


@pytest.mark.parametrize("body, expected", [
    ("printf '1\\n00:00:00,000-->00:00:01,000\\nHi.\\n'", ["Hi."]),
    ("printf '7\\n00:00:00,000 --> 00:00:01,000\\nHi.\\n\\n8\\n00:00:02,000 --> 00:00:03,000\\n\\n"
     "9\\n00:00:04,000 --> 00:00:04,000\\nZero.\\n\\n10\\n00:00:05,000 --> 00:00:06,000\\nBye.\\n'",
     ["Hi.", "Bye."])], ids=["arrow-without-spaces", "empty-and-zero-length-cues-dropped"])
def test_remote_transcribe_returns_the_usable_cues_recomposed(tmp_path, fake_ssh, body, expected):
    fake_ssh("cat > /dev/null\n" + body)
    wav = _remote_wav(tmp_path)

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)

    assert note == "ok" and text is not None
    assert text.count(" --> ") == len(expected)       # what the parent counts as cues
    assert [c.content for c in srt_lib.parse(text)] == expected
    assert [c.index for c in srt_lib.parse(text)] == list(range(1, len(expected) + 1))
    _assert_no_remote_leftovers(tmp_path, wav)


@pytest.mark.parametrize("keeps_running", [False, True], ids=["exits", "keeps-running"])
def test_remote_transcribe_output_over_the_limit_is_not_usable_and_ssh_is_killed(
        tmp_path, fake_ssh, monkeypatch, keeps_running):
    monkeypatch.setattr(sv, "_REMOTE_MAX_SRT_BYTES", 100)
    tail = f"echo $$ > '{tmp_path}/ssh-pid'\nexec sleep 30" if keeps_running else ""
    drain = "" if keeps_running else "cat > /dev/null\n"       # exiting with rc 0 means the wav was read
    fake_ssh(drain + "head -c 500 /dev/zero\n" + tail)
    wav = _remote_wav(tmp_path)

    t0 = time.monotonic()
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 60.0)

    assert srt is None and "8 MiB" in note
    assert time.monotonic() - t0 < 10     # killed, not waited out (the fake sleeps 30 s)
    if keeps_running:
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "ssh-pid").read_text()), 0)
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_timeout_kills_ssh_and_cleans_up(tmp_path, fake_ssh):
    fake_ssh(f"echo $$ > '{tmp_path}/ssh-pid'\nexec sleep 30")
    wav = _remote_wav(tmp_path)

    t0 = time.monotonic()
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 0.4)

    assert (srt, note) == (None, "timeout after 0.4s")
    assert time.monotonic() - t0 < 10     # killed, not waited out (the fake sleeps 30 s)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "ssh-pid").read_text()), 0)
    _assert_no_remote_leftovers(tmp_path, wav)


_REMOTE_OK_SCRIPT = "cat > '{stdin}'\nprintf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'"


def _big_remote_wav(tmp_path: Path, samples: int = 655_360) -> Path:
    """About 1.25 MiB: over the 64 KiB pipe buffer, so a writer feeding a stalled ssh blocks."""
    return _write_wav(tmp_path / "work" / "audio.wav", [1] * samples)


@pytest.fixture
def pacing(monkeypatch):
    """Record every pacing sleep of the upload writer (and still sleep); returns the list."""
    sleeps: list[float] = []
    real_sleep = time.sleep

    def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(sv, "_pace_sleep", recording_sleep)
    return sleeps


def _upload_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "subverify-upload"]


def test_remote_transcribe_playback_active_from_the_start_still_runs_ssh_with_the_whole_wav(
        tmp_path, fake_ssh):
    fake_ssh(_REMOTE_OK_SCRIPT.format(stdin=tmp_path / "ssh-stdin"))
    wav = _write_wav(tmp_path / "work" / "audio.wav", [1, -2, 3] * 20_000)
    abort = Mock(return_value=True)

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=abort)

    assert note == "ok" and text is not None and _cues(text) == _cues(_REMOTE_SRT)
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    assert abort.call_count >= 1
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_idle_upload_is_not_paced(tmp_path, fake_ssh, pacing):
    fake_ssh(_REMOTE_OK_SCRIPT.format(stdin=tmp_path / "ssh-stdin"))
    wav = _big_remote_wav(tmp_path)

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=lambda: False)

    assert note == "ok" and text is not None
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    assert pacing == []
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_playback_throttles_the_upload_to_the_configured_rate(
        tmp_path, fake_ssh, monkeypatch, pacing):
    rate = 512 * 1024
    monkeypatch.setattr(sv, "_REMOTE_PLAYBACK_BYTES_PER_S", rate)
    fake_ssh(_REMOTE_OK_SCRIPT.format(stdin=tmp_path / "ssh-stdin"))
    wav = _write_wav(tmp_path / "work" / "audio.wav", [1] * 131_072)     # 256 KiB plus header
    size = wav.stat().st_size

    t0 = time.monotonic()
    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=lambda: True)
    elapsed = time.monotonic() - t0

    assert note == "ok" and text is not None
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    assert len(pacing) == -(-size // sv._REMOTE_CHUNK_BYTES)       # one sleep per chunk
    assert sum(pacing) == pytest.approx(size / rate)               # so the rate is the cap
    assert elapsed >= 0.9 * size / rate
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_stops_asking_about_playback_once_the_upload_is_done(
        tmp_path, fake_ssh, monkeypatch):
    monkeypatch.setattr(sv, "_ABORT_POLL_S", 0.3)
    fake_ssh("cat > /dev/null\nsleep 1\nprintf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'")
    wav = _remote_wav(tmp_path)                                    # one chunk, written at once
    abort = Mock(return_value=True)

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=abort)

    assert note == "ok" and text is not None and _cues(text) == _cues(_REMOTE_SRT)
    assert abort.call_count == 1       # only the check before ssh started
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_playback_ending_mid_upload_speeds_the_upload_up(
        tmp_path, fake_ssh, monkeypatch, pacing):
    rate = 320 * 1024                  # 0.2 s per chunk: about 4 s if it stayed throttled
    monkeypatch.setattr(sv, "_REMOTE_PLAYBACK_BYTES_PER_S", rate)
    fake_ssh(_REMOTE_OK_SCRIPT.format(stdin=tmp_path / "ssh-stdin"))
    wav = _big_remote_wav(tmp_path)
    chunks = -(-wav.stat().st_size // sv._REMOTE_CHUNK_BYTES)
    # Playing until the writer has paced its first chunk, then idle: keyed to the writer's
    # progress rather than a timer, so a slow writer start cannot skip the paced phase.
    abort = Mock(side_effect=lambda: not pacing)

    t0 = time.monotonic()
    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=abort)
    elapsed = time.monotonic() - t0

    assert note == "ok" and text is not None
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    assert 1 <= len(pacing) < chunks / 2
    assert elapsed < 0.5 * wav.stat().st_size / rate
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_ssh_exiting_without_reading_stdin_is_reported_and_the_writer_ends(
        tmp_path, fake_ssh, monkeypatch):
    fake_ssh("exit 3")
    wav = _big_remote_wav(tmp_path)
    thread_errors: list = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)

    t0 = time.monotonic()
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 60.0)

    assert (srt, note) == (None, "rc 3")
    assert time.monotonic() - t0 < 10
    assert _upload_threads() == []
    assert thread_errors == []
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_timeout_with_a_blocked_upload_returns_and_the_writer_ends(
        tmp_path, fake_ssh, monkeypatch):
    fake_ssh(f"echo $$ > '{tmp_path}/ssh-pid'\nexec sleep 30")      # never reads stdin
    wav = _big_remote_wav(tmp_path)
    thread_errors: list = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)

    t0 = time.monotonic()
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 0.4, should_abort=lambda: True)

    assert (srt, note) == (None, "timeout after 0.4s")
    assert time.monotonic() - t0 < 10     # killed, not waited out (the fake sleeps 30 s)
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "ssh-pid").read_text()), 0)
    assert _upload_threads() == []
    assert thread_errors == []
    _assert_no_remote_leftovers(tmp_path, wav)


def test_usable_srt_out_of_range_timestamp_is_not_usable():
    assert sv._usable_srt("1\n99999999999999:00:00,000 --> 99999999999999:00:01,000\nHi.\n") is None


def test_remote_transcribe_missing_ssh_binary_is_not_usable(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    wav = _remote_wav(tmp_path)
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)
    assert srt is None and note.startswith("ssh failed to start")
    _assert_no_remote_leftovers(tmp_path, wav)


# --- transcribe_to_srt: remote, then Nano, then faster-whisper ----------

_REMOTE_MODEL = sv.DEFAULT_ASR_REMOTE_MODEL
_NANO_ID = sv.DEFAULT_ASR_LOCAL_MODEL
_ALL_TIERS = sv.AsrSettings(remote_host="gpu-box", local_model=_NANO_ID)


_DEFAULT_WORDS = object()


def _tiers(tmp_path, asr, *, remote=(None, "rc 75: paused"), nano=_DEFAULT_WORDS,
           whisper=_DEFAULT_WORDS, report=None, should_abort=None):
    """Run `transcribe_to_srt` with every tier mocked (`nano`/`whisper` are `return_value` word
    lists, possibly empty, or exceptions to raise; unset gives one default word); returns
    `(srt, report, mocks)`. The wav must be gone afterwards."""
    wav = _fake_wav(tmp_path)
    report = {} if report is None else report
    mocks = {
        "_remote_transcribe": Mock(return_value=remote),
        "_nano_words": Mock(**({"side_effect": nano} if isinstance(nano, Exception)
                               else {"return_value": [("Nano.", 0.0, 0.5)] if nano is _DEFAULT_WORDS
                                     else nano})),
        "_whisper_words": Mock(**({"side_effect": whisper} if isinstance(whisper, Exception)
                                  else {"return_value": [("Whisper.", 0.0, 0.5)]
                                        if whisper is _DEFAULT_WORDS else whisper})),
    }
    with patch.object(sv, "_extract_wav", return_value=wav), \
         patch.multiple(sv, **mocks):
        srt = sv.transcribe_to_srt(Path("/video.mkv"), 1, "medium.en", 6, asr=asr, report=report,
                                   should_abort=should_abort)
    assert not wav.exists()
    return srt, report, mocks


def test_a_usable_remote_srt_is_returned_as_is_and_no_local_engine_runs(tmp_path):
    abort = Mock(return_value=False)
    srt, report, mocks = _tiers(tmp_path, _ALL_TIERS, remote=("REMOTE SRT\n", "ok"), should_abort=abort)

    assert srt == "REMOTE SRT\n"
    assert report == {"engine": f"remote:{_REMOTE_MODEL}", "remote": "ok", "nano": "not tried"}
    mocks["_nano_words"].assert_not_called()
    mocks["_whisper_words"].assert_not_called()
    wav, host, model, timeout_s, passed_abort = mocks["_remote_transcribe"].call_args[0]
    assert (host, model, timeout_s, passed_abort) == ("gpu-box", _REMOTE_MODEL, 1200.0, abort)


def test_an_unusable_remote_falls_back_to_nano(tmp_path):
    srt, report, mocks = _tiers(tmp_path, _ALL_TIERS)

    assert srt == "1\n00:00:00,000 --> 00:00:00,500\nNano.\n"
    assert report == {"engine": f"nano:{_NANO_ID}", "remote": "rc 75: paused", "nano": "ok"}
    assert mocks["_nano_words"].call_args[0][1:] == (_NANO_ID, 6)
    mocks["_whisper_words"].assert_not_called()


@pytest.mark.parametrize("error", [RuntimeError("boom"), ImportError("No module named 'torch'")])
def test_a_nano_failure_of_any_kind_falls_back_to_whisper_and_is_recorded(tmp_path, error):
    srt, report, mocks = _tiers(tmp_path, _ALL_TIERS, nano=error)

    assert srt == "1\n00:00:00,000 --> 00:00:00,500\nWhisper.\n"
    assert report["engine"] == "whisper:medium.en"
    assert report["nano"] == f"{type(error).__name__}: {error}"
    assert mocks["_whisper_words"].call_args[0][1:] == ("medium.en", 6)


def test_nano_returning_no_words_falls_back_to_whisper_and_is_recorded(tmp_path):
    srt, report, mocks = _tiers(tmp_path, _ALL_TIERS, nano=[])

    assert srt == "1\n00:00:00,000 --> 00:00:00,500\nWhisper.\n"
    assert report == {"engine": "whisper:medium.en", "remote": "rc 75: paused", "nano": "no words"}
    mocks["_whisper_words"].assert_called_once()


def test_a_long_nano_error_is_cut_to_a_short_single_line_note(tmp_path):
    _, report, _ = _tiers(tmp_path, _ALL_TIERS, nano=RuntimeError("bad\n" + "y" * 500))
    assert "\n" not in report["nano"] and len(report["nano"]) <= 200


def test_without_a_remote_host_the_remote_tier_is_not_tried(tmp_path):
    srt, report, mocks = _tiers(tmp_path, sv.AsrSettings(local_model=_NANO_ID))

    assert "Nano." in srt
    assert report["remote"] == "not configured" and report["engine"] == f"nano:{_NANO_ID}"
    mocks["_remote_transcribe"].assert_not_called()


def test_without_a_local_model_nano_is_skipped_and_whisper_runs(tmp_path):
    srt, report, mocks = _tiers(tmp_path, sv.AsrSettings(remote_host="gpu-box"))

    assert "Whisper." in srt
    assert report == {"engine": "whisper:medium.en", "remote": "rc 75: paused", "nano": "not configured"}
    mocks["_nano_words"].assert_not_called()


def test_default_settings_mean_whisper_only(tmp_path):
    _, report, mocks = _tiers(tmp_path, None)

    assert report == {"engine": "whisper:medium.en", "remote": "not configured", "nano": "not configured"}
    mocks["_remote_transcribe"].assert_not_called()
    mocks["_nano_words"].assert_not_called()


def test_a_report_passed_in_is_reset_for_each_attempt(tmp_path):
    _, report, _ = _tiers(tmp_path, _ALL_TIERS, report={"engine": "stale", "leftover": "x"})
    assert "leftover" not in report and report["engine"] != "stale"


def test_the_wav_is_removed_when_whisper_fails_too(tmp_path):
    wav = _fake_wav(tmp_path)
    with patch.object(sv, "_extract_wav", return_value=wav), \
         patch.object(sv, "_nano_words", side_effect=RuntimeError("nano")), \
         patch.object(sv, "_whisper_words", side_effect=RuntimeError("whisper")):
        with pytest.raises(RuntimeError, match="whisper"):
            sv.transcribe_to_srt(Path("/video.mkv"), 1, "medium.en", 6,
                                 asr=sv.AsrSettings(local_model=_NANO_ID))
    assert not wav.exists()


def test_playback_interrupting_the_extraction_is_not_swallowed_by_any_tier(tmp_path):
    with patch.object(sv, "_extract_wav", side_effect=sv.ExtractionInterrupted("busy")), \
         patch.object(sv, "_remote_transcribe") as remote:
        with pytest.raises(sv.ExtractionInterrupted):
            sv.transcribe_to_srt(Path("/video.mkv"), 1, "medium.en", 6, asr=_ALL_TIERS)
    remote.assert_not_called()


# --- ASR_* settings ----------------------------------------------------

def test_asr_settings_defaults():
    assert sv._asr_settings_from_env({}) == sv.AsrSettings(
        remote_host="", remote_model="cohere-transcribe-2", remote_timeout_s=1200.0,
        local_model="CohereLabs/cohere-transcribe-2.0-nano")


def test_asr_settings_explicit_values():
    env = {"ASR_REMOTE_HOST": " gpu-box ", "ASR_REMOTE_MODEL": "other-model",
           "ASR_REMOTE_TIMEOUT_MIN": "5", "ASR_LOCAL_MODEL": "org/local"}
    assert sv._asr_settings_from_env(env) == sv.AsrSettings(
        remote_host="gpu-box", remote_model="other-model", remote_timeout_s=300.0, local_model="org/local")


def test_an_empty_asr_local_model_turns_nano_off_but_unset_keeps_the_default():
    assert sv._asr_settings_from_env({"ASR_LOCAL_MODEL": ""}).local_model == ""
    assert sv._asr_settings_from_env({"ASR_LOCAL_MODEL": "  "}).local_model == ""
    assert sv._asr_settings_from_env({}).local_model == sv.DEFAULT_ASR_LOCAL_MODEL


def test_an_empty_remote_model_means_the_default():
    assert sv._asr_settings_from_env({"ASR_REMOTE_MODEL": ""}).remote_model == "cohere-transcribe-2"


@pytest.mark.parametrize("bad_value", ["nan", "inf", "abc", "0", "-3", "1441", "1e308"])
def test_a_bad_remote_timeout_warns_and_uses_the_default(bad_value, capsys):
    settings = sv._asr_settings_from_env({"ASR_REMOTE_TIMEOUT_MIN": bad_value})

    assert settings.remote_timeout_s == 1200.0
    assert "ASR_REMOTE_TIMEOUT_MIN" in capsys.readouterr().err


def test_the_upper_bound_of_the_remote_timeout_is_accepted():
    assert sv._asr_settings_from_env({"ASR_REMOTE_TIMEOUT_MIN": "1440"}).remote_timeout_s == 1440 * 60


# --- CLI mode: `python3 -m media_stack.subverify transcribe ...` --------

_SRT_HI = "1\n00:00:00,000 --> 00:00:01,000\nHi.\n"
_KEY = {"JELLYFIN_API_KEY": "testkey"}
_BUSY = [{"Id": "a", "NowPlayingItem": {}}]


def _always_interrupted():
    return Mock(side_effect=sv.ExtractionInterrupted("playback"))


def _interrupted_once_then_ok():
    return Mock(side_effect=[sv.ExtractionInterrupted("playback"), _SRT_HI])


def _run_cli(env, transcribe, sessions=None, times=None, jf_cls=None):
    """Run `_cli_transcribe` with the .env and Jellyfin mocked, plus sleep (when `sessions` scripts a wait) and monotonic (when `times` is given); returns the exit code."""
    jf_cls = MagicMock() if jf_cls is None else jf_cls
    jf_cls.return_value.now_playing_sessions = sessions or Mock(return_value=[])
    with ExitStack() as stack:
        stack.enter_context(patch("media_stack.paths.load_env_file", return_value=env))
        stack.enter_context(patch("media_stack.clients.jellyfin.JellyfinClient", jf_cls))
        stack.enter_context(patch.object(sv, "transcribe_to_srt", transcribe))
        if sessions is not None:
            stack.enter_context(patch.object(sv.time, "sleep"))
        if times is not None:
            stack.enter_context(patch.object(sv.time, "monotonic", side_effect=lambda: next(times)))
        return sv._cli_transcribe(["/video.mkv", "1", "medium.en", "6"])


def test_cli_transcribe_success_prints_srt_returns_0_and_writes_a_zero_wait_report(tmp_path, monkeypatch, capsys):
    """Seconds actually spent waiting (zero here) are written to CHILD_PLAYBACK_WAIT_REPORT_FILENAME in TMPDIR on every exit path."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    rc = _run_cli(_KEY, Mock(return_value=_SRT_HI))

    assert rc == 0
    assert "Hi." in capsys.readouterr().out
    report = tmp_path / sv.CHILD_PLAYBACK_WAIT_REPORT_FILENAME
    assert report.exists()
    assert float(report.read_text()) == 0.0


def test_cli_transcribe_retries_after_extraction_interrupted_then_succeeds():
    transcribe = _interrupted_once_then_ok()
    # First now_playing_sessions call (inside the wait loop) says busy, then clears.
    rc = _run_cli(_KEY, transcribe, Mock(side_effect=[_BUSY, []]))

    assert rc == 0
    assert transcribe.call_count == 2


def test_cli_transcribe_wait_exceeding_max_wait_returns_2_and_still_writes_the_wait_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.delenv("SUB_FALLBACK_MAX_WAIT_MIN", raising=False)
    # Jump past any max_wait_min; the repeat() tail tolerates extra monotonic() reads.
    times = itertools.chain([0.0, 0.0], itertools.repeat(10_000.0))
    # A key must be configured, or `_cli_transcribe` refuses (rc 3) before reaching the wait loop.
    rc = _run_cli({**_KEY, "SUB_FALLBACK_MAX_WAIT_MIN": "1"}, _always_interrupted(),
                  Mock(return_value=_BUSY), times)

    assert rc == 2
    assert "playback wait exceeded" in capsys.readouterr().err
    report = tmp_path / sv.CHILD_PLAYBACK_WAIT_REPORT_FILENAME
    assert report.exists()
    assert float(report.read_text()) > 0.0


@pytest.mark.parametrize("bad_value", ["nan", "abc"])
def test_cli_transcribe_rejects_invalid_max_wait_values_and_falls_back(bad_value, capsys):
    """Invalid SUB_FALLBACK_MAX_WAIT_MIN falls back to the 30 min default with a warning (`0` is valid, see below).

    An accepted "nan" would never time out (`elapsed >= nan` is always False); the finite
    `times` iterator turns that into a StopIteration failure rather than a hang.
    """
    rc = _run_cli({**_KEY, "SUB_FALLBACK_MAX_WAIT_MIN": bad_value}, _always_interrupted(),
                  Mock(return_value=_BUSY), iter([0.0, 0.0, 10_000.0]))

    assert rc == 2  # the 30-min default, which 10000s exceeds
    assert "SUB_FALLBACK_MAX_WAIT_MIN" in capsys.readouterr().err


def test_cli_transcribe_accepts_zero_as_no_waiting_allowed(capsys):
    """`0` means no waiting allowed (the parent's allowance is exhausted), not "unset" -> 30 min default."""
    rc = _run_cli({**_KEY, "SUB_FALLBACK_MAX_WAIT_MIN": "0"}, _always_interrupted(),
                  Mock(return_value=_BUSY), iter([0.0, 0.0]))

    assert rc == 2
    err = capsys.readouterr().err
    assert "playback wait exceeded" in err
    # Not the "invalid value" warning: 0 was valid and honored as given.
    assert "must be a finite" not in err
    assert "is not a valid number" not in err


def test_cli_transcribe_generic_failure_returns_1(capsys):
    rc = _run_cli(_KEY, Mock(side_effect=RuntimeError("ffmpeg exploded")))

    assert rc == 1
    assert "ffmpeg exploded" in capsys.readouterr().err


@pytest.mark.parametrize("env", [
    pytest.param({}, id="missing"),
    pytest.param({"JELLYFIN_API_KEY": ""}, id="empty_string"),
])
def test_cli_transcribe_no_jellyfin_key_refuses_and_returns_3(env, capsys):
    """A missing or empty JELLYFIN_API_KEY is never "nobody's playing": exit 3, no JellyfinClient, no extraction."""
    jf_cls, transcribe = MagicMock(), Mock()
    rc = _run_cli(env, transcribe, jf_cls=jf_cls)

    assert rc == 3
    assert "JELLYFIN_API_KEY" in capsys.readouterr().err
    jf_cls.assert_not_called()
    transcribe.assert_not_called()


def test_cli_transcribe_writes_cumulative_wait_report_after_a_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    # Three monotonic() reads: t0, the one elapsed check, the post-loop this_wait.
    rc = _run_cli({**_KEY, "SUB_FALLBACK_MAX_WAIT_MIN": "10"}, _interrupted_once_then_ok(),
                  Mock(side_effect=[[]]), iter([0.0, 25.0, 25.0]))

    assert rc == 0
    report = tmp_path / sv.CHILD_PLAYBACK_WAIT_REPORT_FILENAME
    assert float(report.read_text()) == pytest.approx(25.0)


def test_cli_transcribe_passes_the_asr_settings_and_writes_the_asr_report(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    def _transcribe(*args, report, **kwargs):
        report.update(engine="nano:org/local", remote="not configured", nano="ok")
        return _SRT_HI

    transcribe = Mock(side_effect=_transcribe)
    rc = _run_cli({**_KEY, "ASR_REMOTE_HOST": "gpu-box", "ASR_LOCAL_MODEL": ""}, transcribe)

    assert rc == 0
    asr = transcribe.call_args.kwargs["asr"]
    assert (asr.remote_host, asr.local_model) == ("gpu-box", "")
    assert json.loads((tmp_path / sv.CHILD_ASR_REPORT_FILENAME).read_text()) == {
        "engine": "nano:org/local", "remote": "not configured", "nano": "ok"}


def test_cli_transcribe_without_tmpdir_still_succeeds_without_an_asr_report(monkeypatch, capsys):
    monkeypatch.delenv("TMPDIR", raising=False)
    assert _run_cli(_KEY, Mock(return_value=_SRT_HI)) == 0
    assert "Hi." in capsys.readouterr().out


def test_cli_transcribe_failure_writes_no_asr_report(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert _run_cli(_KEY, Mock(side_effect=RuntimeError("boom"))) == 1
    assert not (tmp_path / sv.CHILD_ASR_REPORT_FILENAME).exists()


# --- reading a generated track's cues out of the container (generated -> real upgrade check) ---

def _hexdump(data: bytes) -> str:
    """ffprobe `-show_data` rendering: 16 bytes a line, `%08x: `, hex pairs padded to 40 columns, two spaces, ASCII."""
    lines = []
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        pairs = [chunk[i:i + 2].hex() for i in range(0, len(chunk), 2)]
        ascii_ = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:08x}: {' '.join(pairs):<40}  {ascii_}")
    return "\n" + "\n".join(lines) + "\n"


def _packet(pts, text, codec_data=None):
    data = text.encode("utf-8") if codec_data is None else codec_data
    return {"codec_type": "subtitle", "stream_index": 2, "pts_time": f"{pts:.6f}",
            "data": _hexdump(data)}


def _ffprobe_ok(packets):
    import json
    return SimpleNamespace(returncode=0, stdout=json.dumps({"packets": packets}), stderr="")


def test_decode_ffprobe_data_round_trips_multiline_and_odd_length_dumps():
    for raw in (b"Hello there, friend. How are you?", b"x", b"", "café ♪ ok".encode()):
        assert sv._decode_ffprobe_data(_hexdump(raw)) == raw


def test_packet_text_strips_markup_and_cuts_an_ass_block_to_its_text_field():
    assert sv._packet_text(b"<i>Hello</i> {\\an8}there\r\nfriend", "subrip") == "Hello there friend"
    ass = b"12,0,Default,,0,0,0,,Line one\\NLine {\\i1}two{\\i0}, with comma"
    assert sv._packet_text(ass, "ass") == "Line one Line two, with comma"


def test_embedded_text_window_uses_an_absolute_end_and_the_stream_index():
    with patch.object(sv.subprocess, "run", return_value=_ffprobe_ok([])) as run:
        assert sv.embedded_text_window(Path("/v.mkv"), 7, "subrip", 600.0, 300.0) == ""
    cmd = run.call_args.args[0]
    assert cmd[cmd.index("-read_intervals") + 1] == "600.000%900.000"
    assert cmd[cmd.index("-select_streams") + 1] == "7"
    assert "-show_packets" in cmd and "-show_data" in cmd
    assert run.call_args.kwargs["timeout"] == sv.UPGRADE_FFPROBE_TIMEOUT_S


def test_embedded_text_window_keeps_only_packets_inside_the_window():
    """ffprobe also returns packets before the window start; they must not leak into the text."""
    packets = [_packet(590.0, "before the window"),
               _packet(600.0, "at the start"),
               _packet(750.0, "in the middle"),
               _packet(899.9, "just inside"),
               _packet(900.0, "at the end, which belongs to the next window"),
               _packet(901.0, "after the window")]
    with patch.object(sv.subprocess, "run", return_value=_ffprobe_ok(packets)):
        text = sv.embedded_text_window(Path("/v.mkv"), 2, "subrip", 600.0, 300.0)
    assert text == "at the start in the middle just inside"


@pytest.mark.parametrize("result", [
    SimpleNamespace(returncode=1, stdout="", stderr="boom"),
    subprocess.TimeoutExpired("ffprobe", 60),
])
def test_embedded_text_window_is_none_when_ffprobe_cannot_be_read(result):
    kwargs = ({"side_effect": result} if isinstance(result, BaseException)
              else {"return_value": result})
    with patch.object(sv.subprocess, "run", **kwargs):
        assert sv.embedded_text_window(Path("/v.mkv"), 2, "subrip", 0.0, 10.0) is None


def test_embedded_text_window_does_not_run_ffprobe_for_a_codec_it_cannot_decode():
    with patch.object(sv.subprocess, "run") as run:
        assert sv.embedded_text_window(Path("/v.mkv"), 2, "hdmv_pgs_subtitle", 0.0, 10.0) is None
    run.assert_not_called()


def test_upgrade_windows_are_the_middle_of_each_third_up_to_300_s():
    assert sv.upgrade_windows(2400.0) == [(250.0, 300.0), (1050.0, 300.0), (1850.0, 300.0)]
    # a third of exactly 300 s: the whole thirds
    assert sv.upgrade_windows(900.0) == [(0.0, 300.0), (300.0, 300.0), (600.0, 300.0)]
    # a short video: the windows ARE the three thirds
    short = sv.upgrade_windows(90.0)
    assert short == [(0.0, 30.0), (30.0, 30.0), (60.0, 30.0)]


@pytest.mark.parametrize("duration", [90.0, 2400.0, 7413.7])
def test_upgrade_windows_are_pairwise_disjoint_and_inside_their_own_third(duration):
    windows = sv.upgrade_windows(duration)
    assert len(windows) == 3
    third = duration / 3
    for i, (start, dur) in enumerate(windows):
        assert 0 < dur <= sv.UPGRADE_WINDOW_S
        assert third * i - 1e-9 <= start and start + dur <= third * (i + 1) + 1e-9
        # centred in its third
        assert abs((start - third * i) - (third * (i + 1) - (start + dur))) < 1e-6
    for (s1, d1), (s2, _d2) in zip(windows, windows[1:]):
        assert s1 + d1 <= s2 + 1e-9


@pytest.mark.parametrize("dur", [0, None])
def test_upgrade_windows_are_empty_without_a_usable_duration(dur):
    assert sv.upgrade_windows(dur) == []


def test_generated_track_windows_reads_every_window_of_the_one_stream():
    seen = []

    def _fake(video, index, codec, start, dur, timeout_s=0):
        seen.append((index, codec, start, dur))
        return f"text at {start:.0f}"

    with patch.object(sv, "embedded_text_window", side_effect=_fake):
        out = sv.generated_track_windows(Path("/v.mkv"), {"index": 4, "codec_name": "subrip"}, 2400.0)
    assert out == [(250.0, 300.0, "text at 250"), (1050.0, 300.0, "text at 1050"),
                   (1850.0, 300.0, "text at 1850")]
    assert seen == [(4, "subrip", 250.0, 300.0), (4, "subrip", 1050.0, 300.0),
                    (4, "subrip", 1850.0, 300.0)]


def test_generated_track_windows_is_none_if_any_window_cannot_be_read():
    """A partial read is not evidence: two good windows and one failure is None."""
    texts = iter(["a", None, "c"])
    with patch.object(sv, "embedded_text_window", side_effect=lambda *a, **k: next(texts)):
        assert sv.generated_track_windows(Path("/v.mkv"), {"index": 2, "codec_name": "subrip"},
                                          2400.0) is None


# --- judge_sidecar_against_windows: real overlap math ---

# 150 made-up four-letter words: unrelated episodes rarely share a word pair but share most words.
_VOCAB = [a + b + c + d for a in "bdfgk" for b in "aeiou" for c in "lmnprst" for d in "aeiou"][:150]


def _dialogue(seed, n=40):
    """Deterministic pseudo-dialogue: different seeds share words but not word pairs."""
    import random
    rng = random.Random(seed)
    return [" ".join(rng.choice(_VOCAB) for _ in range(8)) for _ in range(n)]


def _srt(lines, start_s, step=3.0):
    out = []
    for i, line in enumerate(lines, 1):
        t = start_s + i * step
        out.append(f"{i}\n{sv._srt_timestamp(t)} --> {sv._srt_timestamp(t + 2)}\n{line}\n")
    return "\n".join(out)


def _window_for(seed, start_s, n=40):
    lines = _dialogue(seed, n)
    return (start_s, 300.0, " ".join(lines)), _srt(lines, start_s)


def _verdict(windows, srt_text):
    """`(ok, reason)` from `judge_sidecar_against_windows`, without the evidence counts."""
    ok, why, _usable, _evidence = sv.judge_sidecar_against_windows(windows, srt_text)
    return ok, why


def _matching_windows():
    """Three windows plus the sidecar cues that say the same thing."""
    wins, cues = zip(*(_window_for(s, st) for s, st in ((1, 600.0), (2, 1200.0), (3, 1800.0))))
    return list(wins), "\n".join(cues)


def test_score_accepts_a_sidecar_that_says_what_the_generated_track_says():
    wins, cues = _matching_windows()
    ok, why = _verdict(wins, cues)
    assert ok, why
    assert "3 of 3" in why


def test_score_accepts_two_good_windows_and_one_bad_one():
    wins, cues = _matching_windows()
    wins[1] = (1200.0, 300.0, " ".join(_dialogue(99)))  # generated text disagrees here
    ok, why = _verdict(wins, cues)
    assert ok, why
    assert "2 of 3" in why


def test_score_rejects_when_only_one_window_matches():
    wins, cues = _matching_windows()
    wins[1:] = [(1200.0, 300.0, " ".join(_dialogue(98))), (1800.0, 300.0, " ".join(_dialogue(99)))]
    ok, why = _verdict(wins, cues)
    assert not ok
    assert "1 of 3" in why


def test_score_does_not_count_windows_with_too_little_generated_text():
    """Matching cues over a handful of words prove nothing: two windows need MIN_ASR_WORDS distinct words each."""
    few = "garden kitchen mother"
    wins = [(600.0, 300.0, few), (1200.0, 300.0, few), (1800.0, 300.0, few)]
    cues = "\n".join(_srt([few], st - 2) for st in (600.0, 1200.0, 1800.0))
    ok, why = _verdict(wins, cues)
    assert not ok
    assert "0 of 0 usable" in why


# --- the sidecar side is disjoint too ---

def _one_cue(start_s, lines):
    """One SRT cue at `start_s` holding all of `lines`."""
    return (f"1\n{sv._srt_timestamp(start_s)} --> {sv._srt_timestamp(start_s + 1.5)}\n"
            + "\n".join(lines) + "\n")


def test_sidecar_ranges_split_a_modest_gap_in_half():
    windows = [(0.0, 30.0, ""), (70.0, 30.0, "")]  # a 40 s gap: 20 s each side
    assert sv.sidecar_ranges(windows) == [(-30.0, 50.0), (50.0, 130.0)]
    windows = [(0.0, 30.0, ""), (100.0, 30.0, "")]  # a 70 s gap: the full 30 s
    assert sv.sidecar_ranges(windows) == [(-30.0, 60.0), (70.0, 160.0)]


def test_one_sidecar_cue_near_a_boundary_cannot_back_two_windows():
    """One long sidecar cue at 32 s of a 100 s video backs only the window it starts in, not both ('2 of 2')."""
    lines = _dialogue(11, 8)
    first, second = " ".join(lines[:4]), " ".join(lines[4:])
    cue = _one_cue(32.0, lines)
    windows = [(s, d, t) for (s, d), t in zip(sv.upgrade_windows(100.0), (first, second, ""))]
    # overlap() alone (sub-fallback's single-window view) matches both
    for (s, d, t) in windows[:2]:
        w, b, _n = sv.overlap(t, cue, s, d)
        assert w >= sv.MIN_WORD_RATIO and b >= sv.MIN_BIGRAM_RATIO
    ok, why = _verdict(windows, cue)
    assert not ok and "1 of 2 usable" in why


def test_a_long_video_with_large_gaps_still_tolerates_the_full_30_s_of_drift():
    """Windows 500 s apart: a sidecar 29 s early still matches; 50 s early does not."""
    windows_plan = sv.upgrade_windows(2400.0)
    lines = _dialogue(13, 16)

    def _score(shift):
        wins = [(s, d, " ".join(lines) if i == 0 else "") for i, (s, d) in enumerate(windows_plan)]
        wins[1] = (wins[1][0], wins[1][1], " ".join(_dialogue(14, 16)))
        # The sidecar has the passages `shift` s earlier than the windows.
        cues = _srt(lines, windows_plan[0][0] + shift, step=1.0) + "\n\n" + \
            _srt(_dialogue(14, 16), windows_plan[1][0] + shift, step=1.0)
        return _verdict(wins, cues)

    assert _score(-29.0)[0], _score(-29.0)[1]
    assert not _score(-50.0)[0]


def test_score_refuses_when_there_are_no_windows():
    ok, why = _verdict([], "1\n00:00:01,000 --> 00:00:02,000\nhello\n")
    assert not ok and "no verification windows" in why


def _three_windows():
    """Three generated windows 800 s apart (full padding)."""
    wins, cues = zip(*(_window_for(10 + n, 250.0 + 800.0 * n) for n in range(3)))
    return list(wins), list(cues)


def test_judge_counts_evidence_only_where_both_sides_have_text():
    """`usable` = enough generated text; `evidence` = the sidecar's cues in that window also have enough distinct words."""
    wins, cues = _three_windows()
    other = [_window_for(90 + n, 250.0 + 800.0 * n)[1] for n in range(3)]   # unrelated episode

    ok, _why, usable, evidence = sv.judge_sidecar_against_windows(wins, "\n\n".join(cues))
    assert (ok, usable, evidence) == (True, 3, 3)

    # a correct but partial sidecar: only the first window has cues
    ok, why, usable, evidence = sv.judge_sidecar_against_windows(wins, cues[0])
    assert (ok, usable, evidence) == (False, 3, 1)
    assert "1 of 3 usable" in why and "sidecar 0 words" in why

    # cues in two windows, none in the third
    ok, _why, usable, evidence = sv.judge_sidecar_against_windows(wins, "\n\n".join(other[:2]))
    assert (ok, usable, evidence) == (False, 3, 2)

    # an unrelated sidecar with cues everywhere: all three windows are evidence
    ok, _why, usable, evidence = sv.judge_sidecar_against_windows(wins, "\n\n".join(other))
    assert (ok, usable, evidence) == (False, 3, 3)


def test_upgrade_thresholds_are_the_ones_sub_fallback_uses():
    name = "sub_fallback_thresholds"
    try:
        # register: the Config dataclass resolves annotations through sys.modules
        mod = load_script("sub-fallback.py", name, register=True)
    finally:
        sys.modules.pop(name, None)
    assert (mod.MIN_WORD_RATIO, mod.MIN_BIGRAM_RATIO, mod.MIN_ASR_WORDS) == (
        sv.MIN_WORD_RATIO, sv.MIN_BIGRAM_RATIO, sv.MIN_ASR_WORDS) == (0.60, 0.40, 15)


def test_remote_transcribe_a_wav_read_error_mid_upload_discards_the_result(tmp_path, fake_ssh, monkeypatch):
    fake_ssh("cat > /dev/null\nprintf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'")
    wav = _remote_wav(tmp_path)
    real_upload = sv._upload_wav

    class FailingReader:
        def __init__(self, fh):
            self._fh, self._reads = fh, 0

        def read(self, size):
            self._reads += 1
            if self._reads > 1:
                raise OSError("simulated EIO")
            return self._fh.read(size)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()

    monkeypatch.setattr(sv, "_upload_wav", lambda src, stdin, throttle, uploaded:
                        real_upload(FailingReader(src), stdin, throttle, uploaded))

    assert sv._remote_transcribe(wav, "gpu-box", "m", 30.0) == (None, "upload incomplete")
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_exit_0_after_reading_only_a_prefix_of_the_wav_is_not_accepted(
        tmp_path, fake_ssh, monkeypatch):
    fake_ssh("head -c 1000 > /dev/null\nprintf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'\nexit 0")
    wav = _big_remote_wav(tmp_path)
    assert wav.stat().st_size > 1024 * 1024
    thread_errors: list = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)

    t0 = time.monotonic()
    assert sv._remote_transcribe(wav, "gpu-box", "m", 30.0) == (None, "upload incomplete")

    assert time.monotonic() - t0 < 10
    assert _upload_threads() == []
    assert thread_errors == []
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_a_writer_thread_that_cannot_start_returns_and_ssh_is_not_left_running(
        tmp_path, fake_ssh, monkeypatch):
    fake_ssh("exec sleep 30")
    wav = _remote_wav(tmp_path)

    def cannot_start(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(sv.threading.Thread, "start", cannot_start)

    t0 = time.monotonic()
    srt, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)

    assert (srt, note) == (None, "upload thread failed to start")
    assert time.monotonic() - t0 < 10     # ssh was killed, not waited out (the fake sleeps 30 s)
    assert _upload_threads() == []
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_playback_starting_mid_upload_paces_the_rest_and_the_wav_arrives_whole(
        tmp_path, fake_ssh, monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(sv, "_pace_sleep", sleeps.append)       # records, does not sleep
    # ssh starts reading 0.6 s in, so the writer is blocked on the full pipe while the poll
    # (every 0.05 s) sees playback start; the margin covers a loaded scheduler.
    fake_ssh("sleep 0.6\n" + _REMOTE_OK_SCRIPT.format(stdin=tmp_path / "ssh-stdin"))
    wav = _big_remote_wav(tmp_path)
    abort = Mock(side_effect=[False] + [True] * 1000)       # idle before ssh starts, playing from the first poll

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0, should_abort=abort)

    assert note == "ok" and text is not None and _cues(text) == _cues(_REMOTE_SRT)
    assert (tmp_path / "ssh-stdin").read_bytes() == wav.read_bytes()
    assert abort.call_count >= 2
    assert sleeps and all(s > 0 for s in sleeps)
    _assert_no_remote_leftovers(tmp_path, wav)


def test_remote_transcribe_a_warning_on_exit_0_keeps_the_srt_and_goes_into_the_note(tmp_path, fake_ssh):
    fake_ssh("cat > /dev/null\n"
             "echo 'whisper-job: warning - one or more chunks failed; subtitles may be incomplete' >&2\n"
             "printf '%s' '1\n00:00:00,000 --> 00:00:01,000\nHi.\n'")
    wav = _remote_wav(tmp_path)

    text, note = sv._remote_transcribe(wav, "gpu-box", "m", 30.0)

    assert text is not None and _cues(text) == _cues(_REMOTE_SRT)
    assert note == "ok, whisper-job: warning - one or more chunks failed; subtitles may be incomplete"
    _assert_no_remote_leftovers(tmp_path, wav)
