"""mkvmerge orchestration: the consolidate-subs full mux and the normalize-audio cue-index remux.

mkvmerge, not ffmpeg, writes the final container: ffmpeg's matroska muxer wrote zero-cue
files that broke seeking and Intro Skipper.

Cleanup mode (`cleanup_flags` given): mkvmerge auto-picks a default per track type when the
source has none, so omitting `--default-track` does NOT mean "unchanged". Every kept
video/audio/subtitle track therefore carries an explicit `--default-track` (and every kept
subtitle an explicit `--forced-track`; video/audio only when their entry has a "forced" key).
`--audio-tracks` is a selector, not a reorder.
"""

from __future__ import annotations

import json
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

# "(generated)" lets a Whisper transcript be told apart from a real subtitle later.
ENG_TRACK_NAME = "English"
ENG_GENERATED_TRACK_NAME = "English (generated)"
# Subtitle that follows the English dub audio (the main track translates the Japanese).
ENG_DUB_TRACK_NAME = "English (dub)"
FORCED_TRACK_NAME = "Forced"


def remux_timeout_s(size_bytes: int) -> int:
    """mkvmerge wall-clock budget: 30-min floor plus 1 s per 15 MB."""
    return int(max(1800, size_bytes / 1e6 / 15 + 1200))


def remux(
    src: Path,
    dst: Path,
    video_indices: list[int],
    audio_indices: list[int],
    eng_srt: Path | None,
    forced_srt: Path | None,
    keep_subtitle_indices: list[int] | None = None,
    cleanup_flags: dict[int, dict[str, bool]] | None = None,
    eng_track_name: str = ENG_TRACK_NAME,
    kept_source_subs: dict[int, dict[str, bool]] | None = None,
    dub_srt: Path | None = None,
) -> tuple[bool, str]:
    """Build a new MKV from `src`; returns `(success, detail)`.

    Full path (`cleanup_flags` None): only the given video/audio indices are kept, source
    subtitles are dropped, and `eng_srt` is attached as default, then an optional `dub_srt`
    ("English (dub)", not default) and an optional `forced_srt`. `kept_source_subs`
    ({track id: {"default", "forced"}}, full path only) stream-copies those source subtitles
    ahead of `eng_srt` instead of `--no-subtitles`. Cleanup mode: see the module docstring.
    """
    cmd = ["mkvmerge", "--quiet", "--output", str(dst)]
    if video_indices:
        cmd += ["--video-tracks", ",".join(str(i) for i in video_indices)]
        if cleanup_flags is not None:
            for i in video_indices:
                d = cleanup_flags.get(i, {})
                cmd += ["--default-track", f"{i}:{'yes' if d.get('default') else 'no'}"]
                if "forced" in d:
                    cmd += ["--forced-track", f"{i}:{'yes' if d['forced'] else 'no'}"]
        else:
            # The default may have been on a dropped alt-cut video track.
            for i in video_indices:
                cmd += ["--default-track", f"{i}:yes"]
    if audio_indices:
        cmd += ["--audio-tracks", ",".join(str(i) for i in audio_indices)]
        if cleanup_flags is not None:
            for i in audio_indices:
                d = cleanup_flags.get(i, {})
                cmd += ["--default-track", f"{i}:{'yes' if d.get('default') else 'no'}"]
                if "forced" in d:
                    cmd += ["--forced-track", f"{i}:{'yes' if d['forced'] else 'no'}"]
        else:
            # Only the first (primary) audio track is default; >1 is invalid Matroska.
            for pos, i in enumerate(audio_indices):
                cmd += ["--default-track", f"{i}:{'yes' if pos == 0 else 'no'}"]
    else:
        cmd += ["--no-audio"]
    if keep_subtitle_indices and (eng_srt is None or cleanup_flags is not None):
        # With an external `eng_srt` (upgrade path) explicit flags are required.
        cmd += ["--subtitle-tracks", ",".join(str(i) for i in keep_subtitle_indices)]
        if cleanup_flags is not None:
            for i in keep_subtitle_indices:
                d = cleanup_flags.get(i, {})
                cmd += ["--default-track", f"{i}:{'yes' if d.get('default') else 'no'}"]
                cmd += ["--forced-track", f"{i}:{'yes' if d.get('forced') else 'no'}"]
    elif kept_source_subs and eng_srt is not None and cleanup_flags is None:
        cmd += ["--subtitle-tracks", ",".join(str(i) for i in kept_source_subs)]
        for i, d in kept_source_subs.items():
            cmd += ["--default-track", f"{i}:{'yes' if d.get('default') else 'no'}",
                    "--forced-track", f"{i}:{'yes' if d.get('forced') else 'no'}"]
    else:
        cmd += ["--no-subtitles"]
    cmd += [str(src)]
    if eng_srt is not None:
        cmd += ["--language", "0:eng",
                "--track-name", f"0:{eng_track_name}",
                "--default-track", "0:yes",
                "--forced-track", "0:no",
                str(eng_srt)]
        if dub_srt:
            cmd += ["--language", "0:eng",
                    "--track-name", f"0:{ENG_DUB_TRACK_NAME}",
                    "--default-track", "0:no",
                    "--forced-track", "0:no",
                    str(dub_srt)]
        if forced_srt:
            cmd += ["--language", "0:eng",
                    "--track-name", f"0:{FORCED_TRACK_NAME}",
                    "--default-track", "0:no",
                    "--forced-track", "0:yes",
                    str(forced_srt)]
    timeout = remux_timeout_s(src.stat().st_size)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "mkvmerge timeout"
    # mkvmerge: 0=ok, 1=warnings (output is still valid), 2=hard error; a signal is negative
    if r.returncode not in (0, 1):
        msg = (r.stderr or r.stdout or "").strip().splitlines()[-1] \
            if (r.stderr or r.stdout) else ""
        return False, msg[:300]
    if not dst.exists() or dst.stat().st_size < 1_000_000:
        return False, "output too small"
    return True, "ok"


def mkvmerge_remux_simple(src: Path, dst: Path) -> None:
    """Re-mux to give an ffmpeg-written file a cue index. Raises RuntimeError on failure."""
    cmd = ["mkvmerge", "--quiet", "--output", str(dst), str(src)]
    timeout = remux_timeout_s(src.stat().st_size)
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode not in (0, 1):  # 1 = warnings-only, output still valid; a signal is negative
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
        raise RuntimeError(f"mkvmerge remux failed: {tail[0][:200]}")
    if not dst.exists() or dst.stat().st_size < 100_000:
        raise RuntimeError("mkvmerge output too small")


def add_dub_subtitle(src: Path, dst: Path, srt: Path) -> tuple[bool, str]:
    """Copy `src` unchanged (every track, attachment, chapter and global tag, none of their
    flags touched) plus `srt` as a new "English (dub)" subtitle that is neither default nor
    forced; returns `(success, detail)`."""
    cmd = ["mkvmerge", "--quiet", "--output", str(dst), str(src),
           "--language", "0:eng", "--track-name", f"0:{ENG_DUB_TRACK_NAME}",
           "--default-track", "0:no", "--forced-track", "0:no", str(srt)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=remux_timeout_s(src.stat().st_size))
    except subprocess.TimeoutExpired:
        return False, "mkvmerge timeout"
    if r.returncode not in (0, 1):  # 1 = warnings-only, output still valid; a signal is negative
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
        return False, tail[0][:300]
    if not dst.exists() or dst.stat().st_size < 1_000_000:
        return False, "output too small"
    return True, "ok"


# mkvmerge identify property -> option, for the flags (beyond default, forced and enabled) that
# a replaced subtitle track keeps. ffprobe 4.4 shows none of these, nor the BCP 47 language.
SUB_EXTRA_FLAG_OPTIONS = {
    "flag_hearing_impaired": "--hearing-impaired-flag",
    "flag_visual_impaired": "--visual-impaired-flag",
    "flag_text_descriptions": "--text-descriptions-flag",
    "flag_original": "--original-flag",
    "flag_commentary": "--commentary-flag",
}
_IDENTIFY_KINDS = {"video": "video", "audio": "audio", "subtitles": "subtitle"}


def identify(path: Path) -> dict | None:
    """`mkvmerge -J` of `path` (tracks with their Matroska properties, attachments, chapters,
    global tags); None on any failure."""
    try:
        r = subprocess.run(["mkvmerge", "-J", str(path)], capture_output=True, text=True, timeout=120)
        if r.returncode not in (0, 1):  # 1 = warnings-only, the JSON is still valid; a signal is negative
            return None
        data = json.loads(r.stdout)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


# Tags that mkvmerge writes for every track itself and recomputes for the new one.
STATISTICS_TAGS = frozenset({"BPS", "DURATION", "NUMBER_OF_FRAMES", "NUMBER_OF_BYTES",
                             "_STATISTICS_WRITING_APP", "_STATISTICS_WRITING_DATE_UTC", "_STATISTICS_TAGS"})
_NON_TRACK_UIDS = ("EditionUID", "ChapterUID", "AttachmentUID")
_TARGET_UIDS = ("TrackUID", *_NON_TRACK_UIDS)


def _read_tag_elements(path: Path) -> list[ET.Element] | None:
    """The `<Tag>` elements of `mkvextract PATH tags -` (none for a file without tags); None if
    `mkvextract` or the XML fails."""
    try:
        r = subprocess.run(["mkvextract", str(path), "tags", "-"], capture_output=True, timeout=120)
        if r.returncode not in (0, 1):  # 1 = warnings only; a signal gives a negative code
            return None
        root = ET.fromstring(r.stdout) if r.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ET.ParseError):
        return None
    return root.findall("Tag") if root is not None else []


def _track_uids(tag: ET.Element) -> list[int]:
    return [int(e.text) for e in tag.findall("Targets/TrackUID") if e.text and e.text.strip().isdigit()]


def read_track_tags(path: Path) -> dict[int, list[ET.Element]] | None:
    """The tags of an MKV that target tracks, by track UID, as `<Tag>` elements stripped of their
    UID targets and of mkvmerge's statistics tags (a tag with nothing else left is left out);
    None if `mkvextract` or the XML fails. A tag that targets several tracks is listed under each.
    `mkvmerge -J` counts statistics tags written by other muxers, so it cannot be compared."""
    tags = _read_tag_elements(path)
    if tags is None:
        return None
    out: dict[int, list[ET.Element]] = {}
    for tag in tags:
        uids = _track_uids(tag)
        if not uids:
            continue
        for uid in uids:
            copy = ET.fromstring(ET.tostring(tag))
            for simple in copy.findall("Simple"):
                if (simple.findtext("Name") or "") in STATISTICS_TAGS:
                    copy.remove(simple)
            targets = copy.find("Targets")
            if targets is not None:
                for e in [e for e in targets if e.tag in _TARGET_UIDS]:
                    targets.remove(e)
            if copy.find("Simple") is not None:
                out.setdefault(uid, []).append(copy)
    return out


def shared_tag_track_uids(path: Path) -> set[int] | None:
    """The UIDs of the tracks with a tag whose targets also name a chapter, an edition or an
    attachment. `read_track_tags` hands such a tag over as a plain track tag, so a replacement
    track would get it without the other target and nothing would notice; a caller that replaces
    tracks leaves those alone. None if `mkvextract` or the XML fails."""
    tags = _read_tag_elements(path)
    if tags is None:
        return None
    return {uid for tag in tags if any(tag.findall(f"Targets/{kind}") for kind in _NON_TRACK_UIDS)
            for uid in _track_uids(tag)}


def _simple_signature(simple: ET.Element) -> tuple:
    return (simple.findtext("Name") or "", simple.findtext("String") or "", simple.findtext("Binary") or "",
            tuple(sorted(_simple_signature(c) for c in simple.findall("Simple"))))


def tag_signature(tags: list[ET.Element]) -> tuple:
    """What a track's tags say, ignoring how they are grouped into `<Tag>` targets and their
    language elements: the sorted names, values and nested tags."""
    return tuple(sorted(_simple_signature(s) for tag in tags for s in tag.findall("Simple")))


def write_tags_file(tags: list[ET.Element], dst: Path) -> None:
    """A Matroska tags XML file holding `tags`, for `--tags 0:FILE` of an external track."""
    root = ET.Element("Tags")
    root.extend(tags)
    dst.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))


def extract_webvtt(src: Path, track_id: int, dst: Path) -> bool:
    """Write mkvmerge track `track_id` (`S_TEXT/WEBVTT`) of `src` to `dst` as a .vtt file with its
    cue identifiers, settings, NOTE and STYLE blocks. ffmpeg cannot do this: ffprobe 4.4 calls the
    codec "unknown", and where it knows it, converting to SRT drops the cue settings."""
    try:
        r = subprocess.run(["mkvextract", str(src), "tracks", f"{track_id}:{dst}"],
                           capture_output=True, timeout=remux_timeout_s(src.stat().st_size))
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode in (0, 1) and dst.is_file() and dst.stat().st_size > 0


class SubtitleReplacement(NamedTuple):
    """A new text subtitle file (SRT, WebVTT, or ASS for an ASS/SSA track: mkvmerge reads the
    format from the content) that takes the place of one source subtitle track, keeping its
    properties. `language` is the BCP 47 tag (`en-GB` stays `en-GB`); `extra_flags` are the
    SUB_EXTRA_FLAG_OPTIONS keys set on the source track; `tags_file`, if any, is the track's tags
    (`write_tags_file`), which mkvmerge does not carry over to a track from another file."""
    text_file: Path
    language: str
    name: str | None
    default: bool
    forced: bool
    extra_flags: tuple[str, ...] = ()
    enabled: bool = True
    tags_file: Path | None = None


class TrackPlan(NamedTuple):
    """One source track, in source order. `id` is the mkvmerge track ID; `kind` is "video",
    "audio" or "subtitle"; `forced` matters for a subtitle only (video and audio keep the flag
    mkvmerge copies). With `replacement` set the track is replaced by that file."""
    id: int
    kind: str
    default: bool
    forced: bool = False
    replacement: SubtitleReplacement | None = None


def plan_from_identify(identified: dict, new_files: dict[int, Path],
                       tag_files: dict[int, Path] | None = None) -> list[TrackPlan]:
    """A `TrackPlan` per track of an `identify()` result; the subtitle tracks in `new_files`
    (track ID -> SRT, WebVTT or ASS file) are replaced and keep their language, name, flags and,
    for those in `tag_files`, their tags. ValueError for a track that is not video, audio or
    subtitles."""
    plan = []
    for t in identified["tracks"]:
        p = t.get("properties") or {}
        kind = _IDENTIFY_KINDS.get(t.get("type"))
        if kind is None:
            raise ValueError(f"unsupported track type {t.get('type')!r}")
        replacement = None
        if t["id"] in new_files:
            replacement = SubtitleReplacement(
                new_files[t["id"]], p.get("language_ietf") or p.get("language") or "und",
                p.get("track_name"), bool(p.get("default_track")), bool(p.get("forced_track")),
                tuple(k for k in SUB_EXTRA_FLAG_OPTIONS if p.get(k)), bool(p.get("enabled_track", True)),
                (tag_files or {}).get(t["id"]))
        plan.append(TrackPlan(t["id"], kind, bool(p.get("default_track")),
                              bool(p.get("forced_track")), replacement))
    return plan


def replace_subtitle_tracks(src: Path, dst: Path, tracks: list[TrackPlan]) -> tuple[bool, str]:
    """Copy `src` to `dst` with each subtitle track that has a `replacement` swapped for its
    file; `(success, detail)`. Every other track is stream-copied and every track keeps its place
    (`--track-order`), so the output lists the same tracks as the source. Chapters, attachments
    and global tags (CONSOLIDATED_SUBS, NORMALIZED_AUDIO) are copied by mkvmerge's defaults, and
    so are the tags of every copied track; a replaced track gets its own from `tags_file`.
    Each copied track gets an explicit `--default-track` (mkvmerge picks a default per type when
    the source has none, so omitting the flag is not "unchanged") and each copied subtitle an
    explicit `--forced-track`. The new file is declared UTF-8 instead of left to the locale."""
    kept_subs = [t.id for t in tracks if t.kind == "subtitle" and t.replacement is None]
    flags: list[str] = []
    order: list[str] = []
    external: list[str] = []
    files = 0   # external files so far; mkvmerge's file ID 0 is `src`
    for t in tracks:
        r = t.replacement
        if r is None:
            order.append(f"0:{t.id}")
            flags += ["--default-track", f"{t.id}:{'yes' if t.default else 'no'}"]
            if t.kind == "subtitle":
                flags += ["--forced-track", f"{t.id}:{'yes' if t.forced else 'no'}"]
            continue
        files += 1
        order.append(f"{files}:0")
        external += ["--language", f"0:{r.language}", "--sub-charset", "0:UTF-8"]
        if r.name is not None:
            external += ["--track-name", f"0:{r.name}"]
        external += ["--default-track", f"0:{'yes' if r.default else 'no'}",
                     "--forced-track", f"0:{'yes' if r.forced else 'no'}"]
        if not r.enabled:
            external += ["--track-enabled-flag", "0:no"]
        for key in r.extra_flags:
            external += [SUB_EXTRA_FLAG_OPTIONS[key], "0:yes"]
        if r.tags_file is not None:
            external += ["--tags", f"0:{r.tags_file}"]
        external += [str(r.text_file)]
    cmd = ["mkvmerge", "--quiet", "--output", str(dst)]
    cmd += ["--subtitle-tracks", ",".join(str(i) for i in kept_subs)] if kept_subs else ["--no-subtitles"]
    cmd += [*flags, "--track-order", ",".join(order), str(src), *external]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=remux_timeout_s(src.stat().st_size))
    except subprocess.TimeoutExpired:
        return False, "mkvmerge timeout"
    if res.returncode not in (0, 1):  # 1 = warnings-only, output still valid; a signal is negative
        tail = (res.stderr or res.stdout or "").strip().splitlines()[-1:] or [""]
        return False, tail[0][:300]
    if not dst.exists() or dst.stat().st_size < 1_000_000:
        return False, "output too small"
    return True, "ok"
