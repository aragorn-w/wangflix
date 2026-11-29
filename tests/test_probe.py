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
