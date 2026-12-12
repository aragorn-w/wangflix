"""Tests for media_stack.probe: ffprobe wrappers and stream metadata helpers (subprocess.run mocked)."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack.probe import (
    aac_layout_unknown, already_normalized, already_processed, audio_stream_duration,
    closed_caption_video_indices, duration_shortfall, file_key, keyframe_count, parse_duration,
    primary_audio_stream, probe, probe_duration, real_video_streams, stream_duration,
    stream_end_times,
)


def test_file_key_returns_size_mtime(tmp_path):
    p = tmp_path / "x.mkv"
    p.write_bytes(b"X" * 1234)
    size, mtime = file_key(p)
    assert size == 1234
    assert mtime > 0


def _tagged(**tags):
    return {"format": {"tags": tags}}


@pytest.mark.parametrize("tags, expected", [
    ({"CONSOLIDATED_SUBS": "v2"}, True),
    ({"CONSOLIDATED_SUBS": "v1"}, False),  # v1 is not current
    ({}, False),
], ids=["v2", "v1-is-not-current", "missing-tag"])
def test_already_processed(tags, expected):
    assert already_processed(_tagged(**tags)) is expected


@pytest.mark.parametrize("tags, expected", [({"NORMALIZED_AUDIO": "v1"}, True), ({}, False)],
                         ids=["v1", "missing-tag"])
def test_already_normalized(tags, expected):
    assert already_normalized(_tagged(**tags)) is expected


@pytest.mark.parametrize("streams, expected_index", [
    ([{"codec_type": "video"},
      {"codec_type": "audio", "index": 1, "disposition": {}},
      {"codec_type": "audio", "index": 2, "disposition": {"default": 1}}], 2),
    ([{"codec_type": "audio", "index": 1, "disposition": {}},
      {"codec_type": "audio", "index": 2, "disposition": {}}], 1),
    ([{"codec_type": "video"}], None),
], ids=["prefers-default", "falls-back-to-first", "none-when-no-audio"])
def test_primary_audio_stream(streams, expected_index):
    a = primary_audio_stream({"streams": streams})
    assert (a["index"] if a is not None else None) == expected_index


@pytest.mark.parametrize("stream, expected", [
    ({"codec_name": "aac", "channels": 6, "channel_layout": "unknown"}, True),
    ({"codec_name": "aac", "channels": 6, "channel_layout": ""}, True),
    ({"codec_name": "aac", "channels": 6}, True),
    ({"codec_name": "aac", "channels": 6, "channel_layout": None}, True),
    ({"codec_name": "aac", "channels": 6, "channel_layout": " Unknown "}, True),
    ({"codec_name": "aac", "channels": 6, "channel_layout": "5.1"}, False),
    ({"codec_name": "aac", "channels": 6, "channel_layout": "5.1(side)"}, False),
    ({"codec_name": "aac", "channels": 7, "channel_layout": "unknown"}, False),
    ({"codec_name": "aac", "channels": 8, "channel_layout": "unknown"}, False),
    ({"codec_name": "aac", "channels": 3, "channel_layout": "unknown"}, False),
    ({"codec_name": "aac", "channels": 2, "channel_layout": "unknown"}, False),
    ({"codec_name": "aac", "channels": 1}, False),
    ({"codec_name": "aac"}, False),
    ({"codec_name": "eac3", "channels": 6, "channel_layout": "unknown"}, False),
    ({"codec_name": "ac3", "channels": 6}, False),
], ids=["unknown", "empty", "missing", "none", "unknown-mixed-case", "5.1", "5.1-side",
        "7ch-unknown", "8ch-unknown", "3ch-unknown", "stereo-unknown", "mono-missing",
        "no-channels", "eac3", "ac3"])
def test_aac_layout_unknown(stream, expected):
    assert aac_layout_unknown(stream) is expected


def _ffprobe_returns(payload, rc=0):
    return MagicMock(returncode=rc, stdout=json.dumps(payload), stderr="")


@pytest.mark.parametrize("run_kwargs, expected", [
    pytest.param({"return_value": MagicMock(returncode=1, stdout="", stderr="ffprobe error")}, None,
                 id="nonzero-exit-is-none"),
    pytest.param({"return_value": _ffprobe_returns({"streams": [{"codec_type": "video"}], "format": {}})},
                 {"streams": [{"codec_type": "video"}], "format": {}}, id="success-returns-dict"),
    pytest.param({"side_effect": Exception("boom")}, None, id="exception-is-none"),
])
def test_probe(run_kwargs, expected):
    with patch("media_stack.probe.subprocess.run", **run_kwargs):
        assert probe(Path("/fake.mkv")) == expected


# --- real_video_streams -----------------------------------------------------
# A still-image cover-art track muxed as a bare video stream (no attached_pic) stalls
# Jellyfin Android TV at 0ms; both muxing steps must agree to drop it.

def _v(index, codec, **disp):
    return {"index": index, "codec_type": "video", "codec_name": codec,
            "disposition": disp}


@pytest.mark.parametrize("streams, kept", [
    pytest.param([_v(0, "hevc")], [0], id="keeps-motion-video"),
    pytest.param([_v(0, "hevc"), _v(1, "mjpeg")], [0], id="drops-unflagged-still-image"),  # the 0ms stall
    pytest.param([_v(0, "hevc"), _v(1, "mjpeg", attached_pic=1)], [0], id="drops-flagged-attached-pic"),
])
def test_real_video_streams(streams, kept):
    assert [s["index"] for s in real_video_streams(streams)] == kept


# --- parse_duration / probe_duration (bounded fallback for a missing duration) ---

@pytest.mark.parametrize("value,expected", [
    ("1234.5", 1234.5), ("N/A", None), ("0", None),
])
def test_parse_duration_accepts_only_finite_positive_numbers(value, expected):
    assert parse_duration(value) == expected


_COVER = {"index": 0, "codec_type": "video", "duration": "5.0"}  # durations come from AUDIO streams only


def test_probe_duration_prefers_the_container_value_and_bounds_the_call():
    with patch("media_stack.probe.subprocess.run",
               return_value=_ffprobe_returns({"format": {"duration": "800.5"},
                                              "streams": [{"codec_type": "audio", "duration": "799"}]})) as run:
        assert probe_duration(Path("/v.mkv")) == 800.5
    argv = run.call_args.args[0]
    assert argv[0] == "ffprobe" and "format=duration:stream=index,codec_type,duration" in argv
    assert run.call_args.kwargs["timeout"] == 30


@pytest.mark.parametrize("payload, rc, expected", [
    pytest.param({"format": {"duration": "N/A"}, "streams": [{}, {"codec_type": "audio", "duration": "799"}]},
                 0, 799.0, id="falls-back-to-a-stream-value"),
    pytest.param({"format": {"duration": "N/A"},
                  "streams": [_COVER, {"index": 1, "codec_type": "audio", "duration": "1400.0"}]},
                 0, 1400.0, id="ignores-a-cover-art-video-stream-uses-the-audio-one"),
    pytest.param({}, 1, None, id="none-on-nonzero-exit"),
])
def test_probe_duration_value(payload, rc, expected):
    with patch("media_stack.probe.subprocess.run", return_value=_ffprobe_returns(payload, rc)):
        assert probe_duration(Path("/v.mkv")) == expected


def test_probe_duration_none_on_timeout_or_garbage():
    with patch("media_stack.probe.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 30)):
        assert probe_duration(Path("/v.mkv")) is None
    with patch("media_stack.probe.subprocess.run",
               return_value=MagicMock(returncode=0, stdout="not json", stderr="")):
        assert probe_duration(Path("/v.mkv")) is None


def test_probe_duration_prefers_the_scanned_audio_stream():
    payload = {"format": {}, "streams": [
        {"index": 1, "codec_type": "audio", "duration": "100"},
        {"index": 2, "codec_type": "audio", "duration": "200"}]}
    with patch("media_stack.probe.subprocess.run", return_value=_ffprobe_returns(payload)):
        assert probe_duration(Path("/v.mkv"), audio_index=2) == 200.0
        assert probe_duration(Path("/v.mkv")) == 100.0
        assert probe_duration(Path("/v.mkv"), audio_index=9) == 100.0  # no such stream: any audio


@pytest.mark.parametrize("streams,expected", [
    ([_COVER], None),
    ([{"codec_type": "audio", "duration": "N/A"}, {"codec_type": "audio", "duration": "70"}], 70.0),
    ([{"codec_type": "subtitle", "duration": "70"}], None),
])
def test_audio_stream_duration_takes_only_audio_streams(streams, expected):
    assert audio_stream_duration(streams) == expected


# --- allowed_indices: a commentary audio stream is never a source ---

_COMMENTARY = {"index": 2, "codec_type": "audio", "duration": "90.0"}
_PROGRAM_NO_DURATION = {"index": 1, "codec_type": "audio"}


def test_audio_stream_duration_skips_streams_outside_allowed_indices():
    streams = [_PROGRAM_NO_DURATION, _COMMENTARY]
    assert audio_stream_duration(streams, preferred_index=1) == 90.0           # unrestricted: the old hole
    assert audio_stream_duration(streams, preferred_index=1, allowed_indices={1}) is None
    assert audio_stream_duration(streams, preferred_index=1, allowed_indices=set()) is None


def test_probe_duration_restriction_still_allows_the_container_value():
    payload = {"format": {"duration": "900"}, "streams": [_PROGRAM_NO_DURATION, _COMMENTARY]}
    with patch("media_stack.probe.subprocess.run", return_value=_ffprobe_returns(payload)):
        assert probe_duration(Path("/v.mkv"), audio_index=1, allowed_indices={1}) == 900.0


# --- duration_shortfall: a processed output must not run shorter than its source ---

def _dur(seconds):
    return {"format": {"duration": seconds}}


@pytest.mark.parametrize("src, out", [
    ("1320.0", "1320.0"),       # equal
    ("1320.0", "1307.0"),       # 13 s short: inside 1% of a 22-minute episode
    ("9000.0", "8911.0"),       # 89 s short: inside 1% of a 2.5-hour film
], ids=["equal", "within-one-percent", "long-film-within-one-percent"])
def test_duration_shortfall_accepts_equal_longer_and_within_tolerance(src, out):
    logged = []
    assert duration_shortfall(_dur(src), _dur(out), logged.append) is None
    assert logged == []


@pytest.mark.parametrize("src, out", [
    ("1320.0", "169.0"),        # Family Guy S19E01: 22 min in, 2:49 out
    ("1380.0", "438.0"),        # Solar Opposites S04E01: 23 min in, 7:18 out
    ("1320.0", "1306.0"),       # 14 s short: just over 1% of 22 minutes
], ids=["family-guy", "solar-opposites", "just-over-one-percent"])
def test_duration_shortfall_rejects_a_short_output(src, out):
    reason = duration_shortfall(_dur(src), _dur(out), lambda m: None)
    assert reason is not None and f"{float(out):.1f}s" in reason


@pytest.mark.parametrize("src_info", [
    {}, _dur("N/A"), _dur("0"),
], ids=["no-format", "n-a", "zero"])
def test_duration_shortfall_skips_when_the_source_duration_is_unknown(src_info):
    logged = []
    assert duration_shortfall(src_info, _dur("5.0"), logged.append) is None
    assert len(logged) == 1 and "SKIPPED" in logged[0]


@pytest.mark.parametrize("out_info", [
    {}, _dur("N/A"),
], ids=["no-format", "n-a"])
def test_duration_shortfall_fails_when_only_the_output_duration_is_unreadable(out_info):
    reason = duration_shortfall(_dur("1320.0"), out_info, lambda m: None)
    assert reason is not None and "unreadable" in reason


@pytest.mark.parametrize("src_info, out_info, who", [
    (None, _dur("1320.0"), "source"),
    (_dur("1320.0"), None, "output"),
    ({"format": {}}, None, "output"),     # an unknown source duration never excuses an unprobeable output
], ids=["source-probe-failed", "output-probe-failed", "output-probe-failed-source-duration-unknown"])
def test_duration_shortfall_fails_when_a_file_cannot_be_probed_at_all(src_info, out_info, who):
    reason = duration_shortfall(src_info, out_info, lambda m: None)
    assert reason == f"{who} could not be probed"


# --- duration_shortfall(source_duration=...): a cue past the last frame stretches the source container ---

def test_duration_shortfall_takes_the_source_duration_over_a_container_stretched_by_a_late_cue():
    """The real shape: the last subtitle cue ran past the video, the source container says 718.4 s,
    the video ends at 706.8 s and the remux without that cue is 707.7 s."""
    src, out = _media(718.381, 706.77), _media(707.7, 706.77)
    logged = []
    assert duration_shortfall(src, out, logged.append, source_duration=706.8) is None
    assert logged == []
    reason = duration_shortfall(src, out, lambda m: None)           # without it, the false alarm
    assert reason == "output is 707.7s, source 718.4s (over 7.2s shorter)"


def test_duration_shortfall_still_rejects_an_output_shorter_than_the_given_source_duration():
    reason = duration_shortfall(_media(718.381, 706.77), _media(690.0, 690.0), lambda m: None,
                                source_duration=706.8)
    assert reason == "output is 690.0s, source 706.8s (over 7.1s shorter)"


def test_duration_shortfall_computes_its_slack_from_the_given_source_duration():
    """The container says 5000 s (1% = 50 s of slack); the media is 100 s long (2 s of slack)."""
    src = _media(5000, 100)
    assert duration_shortfall(src, _media(98.5, 98.5), lambda m: None, source_duration=100.0) is None
    reason = duration_shortfall(src, _media(97.5, 97.5), lambda m: None, source_duration=100.0)
    assert reason == "output is 97.5s, source 100.0s (over 2.0s shorter)"


def test_duration_shortfall_checks_the_audio_against_the_given_source_duration():
    src = _media(718.381, 706.77)
    assert duration_shortfall(src, _media(707.7, 706.77), lambda m: None, source_duration=706.8) is None
    reason = duration_shortfall(src, _media(707.7, 600.0), lambda m: None, source_duration=706.8)
    assert reason is not None and reason.startswith("audio stream 1 ends at 600.0s")


def test_duration_shortfall_compares_against_the_given_duration_even_when_the_source_container_has_none():
    logged = []
    assert duration_shortfall(_dur("N/A"), _dur("700"), logged.append, source_duration=706.8) is None
    assert logged == []
    assert duration_shortfall(_dur("N/A"), _dur("100"), logged.append, source_duration=706.8) is not None


@pytest.mark.parametrize("source_duration", [None, 0.0, -5.0, float("nan"), float("inf"), True],
                         ids=["none", "zero", "negative", "nan", "inf", "bool"])
def test_duration_shortfall_ignores_a_source_duration_that_is_not_a_positive_number(source_duration):
    """Anything but a finite number above zero leaves the container's duration in charge (the
    default is None: every other caller)."""
    reason = duration_shortfall(_dur("1320.0"), _dur("169.0"), lambda m: None, source_duration=source_duration)
    assert reason == "output is 169.0s, source 1320.0s (over 13.2s shorter)"


# --- stream_duration and the audio check inside duration_shortfall: a container duration comes
# --- from the longest stream (the video), so an audio track cut short must be caught separately ---

@pytest.mark.parametrize("stream, expected", [
    ({"duration": "7436.19"}, 7436.19),
    ({"duration": "N/A", "tags": {"DURATION": "02:03:56.193000000"}}, 7436.193),
    ({"tags": {"DURATION-eng": "00:23:41.5"}}, 1421.5),
    ({"tags": {"DURATION": "100:00:00"}}, 360000.0),
    ({"duration": "100.0", "tags": {"DURATION": "00:00:50"}}, 50.0),   # the tag wins over the field
    ({"duration": "100.0", "tags": {"DURATION": "garbage"}}, 100.0),
], ids=["field", "tag", "tag-with-language", "three-digit-hours", "tag-beats-field",
        "field-when-tag-unusable"])
def test_stream_duration_reads_the_matroska_tag_then_the_field(stream, expected):
    assert stream_duration(stream) == pytest.approx(expected)


@pytest.mark.parametrize("stream", [
    {}, {"duration": "N/A"}, {"duration": "0"}, {"tags": None}, {"tags": []},
    {"tags": {"DURATION": "garbage"}}, {"tags": {"DURATION": "00:00:00.000000000"}},
    {"tags": {"DURATION": 5}}, {"tags": {"BPS": "00:10:00"}}, {"tags": {"DURATION": "9" * 5000 + ":00:00"}},
], ids=["empty", "n-a", "zero", "tags-none", "tags-list", "garbage", "zero-tag", "non-string",
        "other-tag", "huge-hours"])
def test_stream_duration_is_none_for_missing_or_garbage_values(stream):
    assert stream_duration(stream) is None


def _media(container, *audio):
    """probe()-shaped dict: a video stream plus audio streams given as duration seconds (None: unknown)."""
    streams = [{"index": 0, "codec_type": "video"}]
    for i, d in enumerate(audio, start=1):
        s = {"index": i, "codec_type": "audio"}
        if d is not None:
            s["duration"] = str(d)
        streams.append(s)
    return {"format": {"duration": str(container)}, "streams": streams}


def test_duration_shortfall_rejects_an_audio_track_cut_short_of_the_video():
    logged = []
    reason = duration_shortfall(_media(7000, 7000), _media(7000, 6700), logged.append)
    assert reason == ("audio stream 1 ends at 6700.0s but the file runs 7000.0s, "
                      "and no source audio track was that short")
    assert logged == []


def test_duration_shortfall_reads_audio_durations_from_matroska_tags():
    def tagged(container, tag):
        info = _media(container, None)
        info["streams"][1]["tags"] = {"DURATION-eng": tag}
        return info

    reason = duration_shortfall(tagged(7000, "01:56:40.0"), tagged(7000, "01:51:40.0"), lambda m: None)
    assert reason is not None and "audio stream 1 ends at 6700.0s" in reason


def test_duration_shortfall_accepts_a_source_track_that_was_already_short():
    assert duration_shortfall(_media(7000, 6400), _media(7000, 6400), lambda m: None) is None


def test_duration_shortfall_accepts_a_short_track_matching_a_short_source_track_beside_a_full_one():
    src = _media(7000, 7000, 6400)       # main audio is full, commentary was already short
    out = _media(7000, 6400, 7000)       # output reorders the tracks
    assert duration_shortfall(src, out, lambda m: None) is None


def test_duration_shortfall_rejects_a_short_track_when_the_source_only_had_full_ones():
    assert duration_shortfall(_media(7000, 7000, 7000), _media(7000, 7000, 6400), lambda m: None) is not None


def test_duration_shortfall_rejects_a_cut_track_that_a_differently_short_source_track_would_excuse():
    # 6400 s is short, but not within the 70 s slack of the cut 6700 s track
    assert duration_shortfall(_media(7000, 7000, 6400), _media(7000, 6700, 6400), lambda m: None) is not None


def test_duration_shortfall_does_not_let_the_container_and_audio_checks_spend_the_slack_twice():
    # 100 s source; output container 1.5 s short (allowed), its audio 3 s short of the source runtime
    assert duration_shortfall(_media(100, 100), _media(98.5, 97), lambda m: None) is not None


def test_stream_duration_prefers_the_bare_tag_over_a_stale_language_tag():
    assert stream_duration({"tags": {"DURATION-eng": "00:00:03", "DURATION": "00:00:12"}}) == 12.0


def test_duration_shortfall_accepts_an_audio_track_within_slack_of_the_container_end():
    # slack is max(2 s, 1% of 7000 s) = 70 s
    assert duration_shortfall(_media(7000, 7000), _media(7000, 6931), lambda m: None) is None
    assert duration_shortfall(_media(7000, 7000), _media(7000, 6929), lambda m: None) is not None


def test_duration_shortfall_skips_the_audio_check_when_source_audio_durations_are_unknown():
    logged = []
    assert duration_shortfall(_media(7000, None), _media(7000, 5000), logged.append) is None
    assert logged == ["audio duration check SKIPPED: source audio durations unknown"]


def test_duration_shortfall_passes_silently_for_a_source_without_audio():
    logged = []
    assert duration_shortfall(_media(7000), _media(7000, 5000), logged.append) is None
    assert logged == []


def test_duration_shortfall_ignores_output_audio_tracks_with_unknown_duration():
    assert duration_shortfall(_media(7000, 7000), _media(7000, None), lambda m: None) is None


def test_duration_shortfall_reports_the_container_shortfall_before_the_audio_check():
    reason = duration_shortfall(_media(7000, 7000), _media(5000, 4000), lambda m: None)
    assert reason is not None and reason.startswith("output is 5000.0s")


# --- closed_caption_video_indices: ffprobe 4.4's JSON `closed_captions` reads 0 on files that
# --- have them, so the human-readable banner line is what gets parsed ---

_H264_CC = ("  Stream #0:0: Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080, "
            "Closed Captions, SAR 1:1 DAR 16:9, 23.98 fps, 23.98 tbr, 1k tbn, 47.95 tbc (default)")
_H264_PLAIN = ("  Stream #0:0: Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080, "
               "SAR 1:1 DAR 16:9, 23.98 fps, 23.98 tbr, 1k tbn, 47.95 tbc (default)")
_AUDIO = "  Stream #0:1(eng): Audio: aac (LC), 48000 Hz, stereo, fltp (default)"


def _banner(*stream_lines):
    text = "Input #0, matroska,webm, from '/v.mkv':\n  Duration: 00:22:00.00\n" + "\n".join(stream_lines)
    return MagicMock(returncode=0, stdout="", stderr=text + "\n")


@pytest.mark.parametrize("lines, expected", [
    pytest.param([_H264_CC, _AUDIO], [0], id="h264-with-captions"),
    pytest.param([_H264_PLAIN, _AUDIO], [], id="h264-without-captions"),
    pytest.param([_H264_CC.replace("h264 (High)", "hevc (Main 10)"), _AUDIO], [],
                 id="hevc-with-captions-is-never-returned"),
    pytest.param([_H264_CC.replace("Stream #0:0:", "Stream #0:0(eng):"), _AUDIO], [0],
                 id="language-tag-variant"),
    pytest.param([_H264_CC.replace("Stream #0:0:", "Stream #0:1[0x1011]:"), _AUDIO], [1],
                 id="hex-id-variant"),
    pytest.param([_H264_CC.replace("Stream #0:0:", "Stream #0:2[0x1011](eng):"), _AUDIO], [2],
                 id="hex-id-and-language-variant"),
    pytest.param([_H264_PLAIN, _H264_CC.replace("Stream #0:0:", "Stream #0:3:")], [3],
                 id="absolute-index-of-the-second-video"),
    pytest.param(["  Stream #0:4(eng): Subtitle: subrip (default) Closed Captions"], [],
                 id="non-video-stream-is-ignored"),
])
def test_closed_caption_video_indices_parses_the_banner(lines, expected):
    with patch("media_stack.probe.subprocess.run", return_value=_banner(*lines)) as run:
        assert closed_caption_video_indices(Path("/v.mkv")) == expected
    argv = run.call_args.args[0]
    assert argv[:2] == ["ffprobe", "-hide_banner"] and argv[-1] == "/v.mkv"
    assert run.call_args.kwargs["timeout"] == 60


@pytest.mark.parametrize("run_kwargs", [
    pytest.param({"return_value": MagicMock(returncode=1, stdout="", stderr=_H264_CC)},
                 id="nonzero-exit"),
    pytest.param({"side_effect": subprocess.TimeoutExpired("ffprobe", 60)}, id="timeout"),
    pytest.param({"side_effect": FileNotFoundError("ffprobe")}, id="missing-binary"),
    pytest.param({"return_value": MagicMock(returncode=0, stdout="", stderr=None)},
                 id="no-stderr"),
])
def test_closed_caption_video_indices_is_empty_on_any_failure(run_kwargs):
    with patch("media_stack.probe.subprocess.run", **run_kwargs):
        assert closed_caption_video_indices(Path("/v.mkv")) == []


# --- keyframe_count: guards the caption strip (open-GOP streams can lose their keyframes) ---

def test_keyframe_count_counts_the_lines_that_start_with_k_and_reads_the_whole_file():
    out = "K_\n__\n__\nK_\n__\nKD\n__\n"
    with patch("media_stack.probe.subprocess.run",
               return_value=MagicMock(returncode=0, stdout=out, stderr="")) as run:
        assert keyframe_count(Path("/v.mkv"), "v:0") == 3
    argv = run.call_args.args[0]
    assert argv == ["ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "packet=flags", "-of", "csv=p=0", "/v.mkv"]
    assert run.call_args.kwargs["timeout"] == 3600


def test_keyframe_count_is_zero_for_a_stream_without_keyframes():
    with patch("media_stack.probe.subprocess.run",
               return_value=MagicMock(returncode=0, stdout="__\n__\n", stderr="")):
        assert keyframe_count(Path("/v.mkv"), "0") == 0


@pytest.mark.parametrize("run_kwargs", [
    pytest.param({"return_value": MagicMock(returncode=1, stdout="K_\n", stderr="boom")},
                 id="nonzero-exit"),
    pytest.param({"side_effect": subprocess.TimeoutExpired("ffprobe", 3600)}, id="timeout"),
    pytest.param({"side_effect": Exception("boom")}, id="exception"),
])
def test_keyframe_count_is_none_on_any_failure(run_kwargs):
    with patch("media_stack.probe.subprocess.run", **run_kwargs):
        assert keyframe_count(Path("/v.mkv"), "v:0") is None


# --- stream_end_times: where a stream really ends, from its packets (not the container or a DURATION tag) ---

def _packets(*pairs):
    """ffprobe's `-show_entries packet=pts_time,duration_time` JSON: (pts, duration) seconds, None
    leaving the field out."""
    return json.dumps({"packets": [
        {k: f"{v:.6f}" for k, v in (("pts_time", p), ("duration_time", d)) if v is not None}
        for p, d in pairs]})


def _stream_of(argv):
    return int(argv[argv.index("-select_streams") + 1])


def _ffprobe_packets(by_stream, calls=None):
    """A `subprocess.run` stub answering by the stream in argv: `by_stream[index]` is the JSON text, or a
    function of whether `-read_intervals` was passed (the tail window or the whole read)."""
    def run(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        out = by_stream[_stream_of(argv)]
        if callable(out):
            out = out("-read_intervals" in argv)
        return MagicMock(returncode=0, stdout=out, stderr="")
    return run


def test_stream_end_times_reads_only_the_tail_of_each_stream_and_takes_the_largest_packet_end():
    calls = []
    packets = {0: _packets((700.0, 0.0417), (706.7, 0.0417), (706.72, None), (706.6, 0.0417)),   # B-frames: not in order
               1: _packets((705.0, 0.021), (706.752, 0.021))}
    with patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets(packets, calls)):
        ends = stream_end_times(Path("/v.mkv"), [0, 1], approx_end=718.381)

    assert ends == pytest.approx({0: 706.7417, 1: 706.773})
    assert [c[0] for c in calls] == [
        ["ffprobe", "-v", "error", "-select_streams", str(i), "-read_intervals", "598.381%",
         "-show_entries", "packet=pts_time,duration_time", "-of", "json", "/v.mkv"] for i in (0, 1)]
    assert all(c[1]["stdin"] == subprocess.DEVNULL and c[1]["timeout"] == 60 for c in calls)


def test_stream_end_times_is_pts_based_so_a_stream_that_starts_late_ends_where_its_packets_end():
    """A stream that begins at 10 s and holds 15 s of audio ends at 25 s; a length would say 15."""
    packets = {1: _packets((10.0, 0.021), (24.98, 0.021))}
    with patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets(packets)):
        assert stream_end_times(Path("/v.mkv"), [1], approx_end=25.0) == pytest.approx({1: 25.001})


def test_stream_end_times_skips_packets_without_a_usable_pts_and_counts_a_missing_duration_as_zero():
    raw = json.dumps({"packets": [{"duration_time": "9.0"}, {"pts_time": "N/A", "duration_time": "9.0"},
                                  {"pts_time": "12.5", "duration_time": "N/A"}, {"pts_time": "12.0"}, "junk"]})
    with patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets({0: raw})):
        assert stream_end_times(Path("/v.mkv"), [0], approx_end=20.0) == {0: 12.5}


def test_stream_end_times_reads_the_stream_whole_when_the_tail_window_holds_no_packet():
    """The container is much longer than the stream (a cue far past the last frame): the window starts
    after the stream's end, so that stream, and only that one, is read again from the start."""
    calls = []
    packets = {0: lambda windowed: _packets() if windowed else _packets((0.0, 0.04), (299.99, 0.04)),
               1: _packets((299.9, 0.02))}
    with patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets(packets, calls)):
        ends = stream_end_times(Path("/v.mkv"), [0, 1], approx_end=900.0)

    assert ends == pytest.approx({0: 300.03, 1: 299.92})
    assert [(_stream_of(c[0]), "-read_intervals" in c[0], c[1]["timeout"]) for c in calls] == [
        (0, True, 60), (0, False, 600), (1, True, 60)]
    assert calls[0][0][calls[0][0].index("-read_intervals") + 1] == "780.000%"


def test_stream_end_times_uses_the_container_duration_from_probe_when_no_approximate_end_is_given():
    calls = []
    with patch("media_stack.probe.probe", return_value={"format": {"duration": "718.381"}}) as pr, \
            patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets({0: _packets((706.0, 0.5))}, calls)):
        assert stream_end_times(Path("/v.mkv"), [0]) == {0: 706.5}
    pr.assert_called_once_with(Path("/v.mkv"))
    assert calls[0][0][calls[0][0].index("-read_intervals") + 1] == "598.381%"


@pytest.mark.parametrize("approx_end, probed", [
    pytest.param(None, None, id="no-duration-and-probe-failed"),
    pytest.param(None, {"format": {"duration": "N/A"}}, id="unknown-duration"),
    pytest.param(60.0, None, id="short-file"),          # its start would be negative: the window is the whole file
])
def test_stream_end_times_reads_the_whole_stream_once_when_there_is_no_tail_to_pick(approx_end, probed):
    calls = []
    with patch("media_stack.probe.probe", return_value=probed), \
            patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets({0: _packets((50.0, 0.5))}, calls)):
        assert stream_end_times(Path("/v.mkv"), [0], approx_end=approx_end) == {0: 50.5}
    assert [("-read_intervals" in c[0], c[1]["timeout"]) for c in calls] == [(False, 600)]


def test_stream_end_times_is_none_for_a_stream_with_no_packet_even_in_the_whole_read():
    calls = []
    packets = {0: _packets((1.0, 0.1)), 1: _packets()}
    with patch("media_stack.probe.subprocess.run", side_effect=_ffprobe_packets(packets, calls)):
        assert stream_end_times(Path("/v.mkv"), [0, 1], approx_end=500.0) is None
    assert [("-read_intervals" in c[0]) for c in calls if _stream_of(c[0]) == 1] == [True, False]


@pytest.mark.parametrize("run_kwargs", [
    pytest.param({"return_value": MagicMock(returncode=1, stdout=_packets((1.0, 0.1)), stderr="boom")},
                 id="nonzero-exit"),
    pytest.param({"return_value": MagicMock(returncode=0, stdout="not json", stderr="")}, id="garbage"),
    pytest.param({"return_value": MagicMock(returncode=0, stdout="[]", stderr="")}, id="not-an-object"),
    pytest.param({"side_effect": subprocess.TimeoutExpired("ffprobe", 60)}, id="timeout"),
    pytest.param({"side_effect": Exception("boom")}, id="exception"),
])
def test_stream_end_times_is_none_when_ffprobe_fails(run_kwargs):
    with patch("media_stack.probe.subprocess.run", **run_kwargs):
        assert stream_end_times(Path("/v.mkv"), [0], approx_end=500.0) is None


def test_stream_end_times_is_none_when_one_of_two_streams_fails_and_never_a_partial_answer():
    def run(argv, **kwargs):
        if _stream_of(argv) == 1:
            return MagicMock(returncode=1, stdout="", stderr="boom")
        return MagicMock(returncode=0, stdout=_packets((1.0, 0.1)), stderr="")

    with patch("media_stack.probe.subprocess.run", side_effect=run):
        assert stream_end_times(Path("/v.mkv"), [0, 1], approx_end=500.0) is None


def test_stream_end_times_with_no_streams_asks_ffprobe_nothing():
    with patch("media_stack.probe.subprocess.run") as run, patch("media_stack.probe.probe") as pr:
        assert stream_end_times(Path("/v.mkv"), []) == {}
    run.assert_not_called()
    pr.assert_not_called()
