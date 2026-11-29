"""ffprobe wrappers: `probe()` returns None on failure, `ffprobe_strict()` raises."""

from __future__ import annotations

import json
import math
import re
import subprocess
from collections.abc import Callable, Collection
from pathlib import Path

from media_stack.config import (
    OUTPUT_DURATION_SLACK_FRAC, OUTPUT_DURATION_SLACK_S, PIPELINE_VERSION,
    STILL_IMAGE_VIDEO_CODECS,
)


CONSOLIDATED_TAG = "CONSOLIDATED_SUBS"
NORMALIZED_TAG = "NORMALIZED_AUDIO"


def file_key(p: Path) -> tuple[int, int]:
    """State-file cache key."""
    st = p.stat()
    return st.st_size, int(st.st_mtime)


def probe(p: Path) -> dict | None:
    """Parsed ffprobe JSON, or None on any failure."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_streams", "-show_format", str(p)],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            return None
        return json.loads(r.stdout)
    except Exception:
        return None


# `Stream #0:1[0x1011](eng): Video: h264 (High), ..., 1920x1080, Closed Captions, SAR ...`
_VIDEO_STREAM_LINE = re.compile(
    r"^\s*Stream #0:(\d+)(?:\[[^\]]*\])?(?:\([^)]*\))?:\s*Video:\s*(\w+)")


def closed_caption_video_indices(p: Path) -> list[int]:
    """Absolute stream indices of H.264 video streams that carry CEA-608/708 closed captions
    in their bitstream (SEI NAL units); [] on any failure. Only h264: stripping SEI from HEVC
    would also drop its HDR metadata.

    The banner is parsed because ffprobe 4.4's JSON `closed_captions` field reads 0 even on
    files that have them, while the human-readable stream line says "Closed Captions"."""
    try:
        r = subprocess.run(
            ["ffprobe", "-hide_banner", "-i", str(p)],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0:
            return []
        found = []
        for line in (r.stderr or "").splitlines():
            m = _VIDEO_STREAM_LINE.match(line)
            if m and m.group(2) == "h264" and "Closed Captions" in line:
                found.append(int(m.group(1)))
        return found
    except Exception:
        return []


def keyframe_count(p: Path, stream_spec: str) -> int | None:
    """Number of keyframe packets in the stream `stream_spec` selects (an ffprobe
    `-select_streams` value such as `2` or `v:0`), None on any failure. It reads the whole
    file, hence the long timeout. Guards the caption strip: dropping every SEI NAL unit also
    drops the H.264 recovery-point SEI that marks keyframes in an open-GOP stream."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", stream_spec,
             "-show_entries", "packet=flags", "-of", "csv=p=0", str(p)],
            capture_output=True, text=True, timeout=3600,
        )
        if r.returncode != 0:
            return None
        return sum(1 for line in r.stdout.splitlines() if line.startswith("K"))
    except Exception:
        return None


def parse_duration(value: object) -> float | None:
    """Finite seconds > 0 from an ffprobe field ("N/A", zero, garbage: None)."""
    if isinstance(value, bool):  # float(True) == 1.0 would pass for a duration
        return None
    try:
        d = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return d if math.isfinite(d) and d > 0 else None


# Matroska statistics tag value, e.g. `02:03:56.193000000` (hours may have more than 2 digits).
_TAG_DURATION = re.compile(r"^(\d{1,5}):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$")


def stream_duration(stream: dict) -> float | None:
    """Finite seconds > 0 for one stream: its Matroska statistics tag (`DURATION` or
    `DURATION-<lang>`, written by the muxer from the packets), else its `duration` field;
    None when neither is usable. The tag wins because ffprobe can fill an MKV stream's field
    with the container runtime, which would hide a cut-short track."""
    tags = stream.get("tags")
    if not isinstance(tags, dict):
        tags = {}
    keys = [k for k in tags if isinstance(k, str) and k.upper().split("-")[0] == "DURATION"]
    keys.sort(key=lambda k: k.upper() != "DURATION")  # a bare tag beats a stale DURATION-<lang>
    for key in keys:
        value = tags[key]
        m = _TAG_DURATION.match(value.strip()) if isinstance(value, str) else None
        if m:
            d = parse_duration(int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]))
            if d is not None:
                return d
    return parse_duration(stream.get("duration"))


def _audio_durations(info: dict) -> list[tuple[object, float | None]]:
    """(stream index, `stream_duration`) of every audio stream in a `probe()` result."""
    streams = info.get("streams")
    if not isinstance(streams, list):
        return []
    return [(s.get("index"), stream_duration(s))
            for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]


def duration_shortfall(
    src_info: dict | None, out_info: dict | None, log: Callable[[str], None],
) -> str | None:
    """Why `out_info` may not replace `src_info` (both `probe()` results), else None: either
    file unprobeable, or the output's container duration shorter than the source's by more than
    the config slack (a remux that stopped early once replaced full episodes). A readable source
    with an unknown or zero duration skips the check (logged); an output with none fails it.
    Then an audio check: an output audio track that ends early relative to the output's own
    runtime fails unless some source audio track was already that short, within the slack (stream mapping is not
    positional, so tracks are not paired); unknown stream durations are ignored."""
    if src_info is None:
        return "source could not be probed"
    if out_info is None:
        return "output could not be probed"
    src = parse_duration((src_info.get("format") or {}).get("duration"))
    if src is None:
        log("duration check SKIPPED: source duration unknown")
        return None
    out = parse_duration((out_info.get("format") or {}).get("duration"))
    if out is None:
        return f"output duration unreadable (source is {src:.1f}s)"
    slack = max(OUTPUT_DURATION_SLACK_S, OUTPUT_DURATION_SLACK_FRAC * src)
    if out < src - slack:
        return f"output is {out:.1f}s, source {src:.1f}s (over {slack:.1f}s shorter)"
    src_tracks = _audio_durations(src_info)
    src_audio = [d for _, d in src_tracks if d is not None]
    if not src_audio:
        if src_tracks:  # a source with no audio at all has nothing to compare, silently
            log("audio duration check SKIPPED: source audio durations unknown")
        return None
    for idx, d in _audio_durations(out_info):
        if d is not None and d < max(src, out) - slack and not any(abs(s - d) <= slack for s in src_audio):
            return (f"audio stream {idx} ends at {d:.1f}s but the file runs {out:.1f}s, "
                    "and no source audio track was that short")
    return None


def audio_stream_duration(
    streams: object, preferred_index: int | None = None,
    allowed_indices: Collection[int] | None = None,
) -> float | None:
    """Duration from an AUDIO stream only (a cover-art video stream's 5 s says nothing about
    the feature), preferring `preferred_index`. `allowed_indices` (the non-commentary audio)
    keeps a short commentary track from standing in."""
    if not isinstance(streams, list):
        return None
    audio = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    if allowed_indices is not None:
        audio = [s for s in audio if s.get("index") in allowed_indices]
    audio.sort(key=lambda s: s.get("index") != preferred_index)  # stable: preferred first
    for s in audio:
        d = parse_duration(s.get("duration"))
        if d is not None:
            return d
    return None


def probe_duration(
    p: Path, audio_index: int | None = None, allowed_indices: Collection[int] | None = None,
) -> float | None:
    """Fallback when `probe()` had no usable duration: container, else an audio stream's."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=index,codec_type,duration",
             "-of", "json", str(p)],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout)
        d = parse_duration((data.get("format") or {}).get("duration"))
        if d is not None:
            return d
        return audio_stream_duration(data.get("streams"), audio_index, allowed_indices)
    except Exception:
        return None


def ffprobe_strict(path: Path) -> dict:
    """ffprobe JSON; raises RuntimeError on failure."""
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def _has_tag(info: dict, tag: str, version: int) -> bool:
    tags = (info.get("format") or {}).get("tags") or {}
    want = f"v{version}"
    return any(k.upper() == tag and str(v) == want for k, v in tags.items())


def already_processed(info: dict) -> bool:
    """Carries CONSOLIDATED_SUBS=v<PIPELINE_VERSION>."""
    return _has_tag(info, CONSOLIDATED_TAG, PIPELINE_VERSION)


def already_normalized(info: dict, audio_version: int = 1) -> bool:
    """Carries NORMALIZED_AUDIO=v<audio_version>."""
    return _has_tag(info, NORMALIZED_TAG, audio_version)


def primary_audio_stream(info: dict) -> dict | None:
    """Default-flagged audio stream, else the first."""
    audio = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if not audio:
        return None
    for s in audio:
        if (s.get("disposition") or {}).get("default"):
            return s
    return audio[0]


def aac_layout_unknown(stream: dict) -> bool:
    """6-channel AAC with no channel layout: ffmpeg 4.4's encoder wrote a program config
    element (ASC channel config 0) for 5.1(side), and Apple's player cannot play that audio.
    Exactly 6 channels: render_normalized turns only that case into a standard layout, so
    re-encoding a 7 or 8 channel PCE track would only add a lossy generation per run."""
    if stream.get("codec_name") != "aac":
        return False
    if int(stream.get("channels") or 0) != 6:
        return False
    return (stream.get("channel_layout") or "").strip().lower() in ("", "unknown")


def real_video_streams(streams: list[dict]) -> list[dict]:
    """Drops `attached_pic` cover art and still-image codecs muxed as bare video streams:
    players bind to such a thumbnail and stall at 0s, so every muxing step must drop them."""
    return [
        s for s in streams
        if s.get("codec_type") == "video"
        and not (s.get("disposition") or {}).get("attached_pic")
        and s.get("codec_name") not in STILL_IMAGE_VIDEO_CODECS
    ]
