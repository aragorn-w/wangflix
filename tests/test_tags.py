"""media_stack.tags: stamping an idempotency marker into an MKV's global tags without disturbing
any other tag. The real-tools tests run on a tiny MKV built in tmp with mkvmerge (skipped when the
Matroska tools are missing); the failure test fakes the one subprocess call."""

import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack.probe import _has_tag, probe
from media_stack.tags import set_consolidated_tag, set_global_tag, set_normalized_tag

MKV_TOOLS = ("mkvmerge", "mkvpropedit", "mkvextract")
needs_tools = pytest.mark.skipif(
    any(shutil.which(t) is None for t in MKV_TOOLS), reason="missing Matroska tools")
needs_ffprobe = pytest.mark.skipif(shutil.which("ffprobe") is None, reason="missing ffprobe")

GLOBAL_TAGS = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>COMMENT</Name><String>a &amp; b &lt;c&gt;</String>
      <Simple><Name>INNER</Name><String>nested</String></Simple>
    </Simple>
    <Simple><Name>consolidated_subs</Name><String>v0</String></Simple>
  </Tag>
  <Tag>
    <Targets><TargetTypeValue>70</TargetTypeValue></Targets>
    <Simple><Name>TITLE</Name><String>A Collection</String></Simple>
  </Tag>
</Tags>
"""

TWO_GROUPS = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>COMMENT</Name><String>x</String></Simple>
  </Tag>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>CONSOLIDATED_SUBS</Name><String>v0</String></Simple>
  </Tag>
</Tags>
"""

MOVIE_GROUP = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue><TargetType>MOVIE</TargetType></Targets>
    <Simple><Name>COMMENT</Name><String>x</String></Simple>
  </Tag>
</Tags>
"""

TRACK_TAGS = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>HANDLER_NAME</Name><String>track handler</String></Simple>
  </Tag>
</Tags>
"""

SRT = "1\n00:00:00,000 --> 00:00:00,500\nHello there.\n"


@pytest.fixture
def scratch_dir(tmp_path, monkeypatch):
    """The directory `tempfile` uses, so a test can see that no temp file is left in it."""
    d = tmp_path / "scratch"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def _build(dst: Path, *args: str) -> Path:
    """`dst/tiny.mkv`: one SRT subtitle track, plus mkvmerge's own per-track statistics tags."""
    (dst / "main.srt").write_text(SRT)
    out = dst / "tiny.mkv"
    subprocess.run(["mkvmerge", "-o", str(out), *args, str(dst / "main.srt")],
                   check=True, capture_output=True, timeout=60)
    return out


def _tags(path: Path) -> list[ET.Element]:
    r = subprocess.run(["mkvextract", str(path), "tags", "-"], capture_output=True, timeout=60)
    return ET.fromstring(r.stdout).findall("Tag") if r.stdout.strip() else []


def _canon(e: ET.Element) -> tuple:
    return (e.tag, (e.text or "").strip(), tuple(_canon(c) for c in e))


def _split(tags: list[ET.Element]) -> tuple[list[ET.Element], list[ET.Element]]:
    """(tags with a TrackUID, tags without)."""
    track = [t for t in tags if t.find("Targets/TrackUID") is not None]
    return track, [t for t in tags if t not in track]


def _level(tag: ET.Element) -> str:
    return (tag.findtext("Targets/TargetTypeValue") or "50").strip()  # 50 is the default when omitted


@needs_tools
def test_stamping_keeps_track_tags_and_other_global_tags_intact(tmp_path, scratch_dir):
    (tmp_path / "global.xml").write_text(GLOBAL_TAGS)
    (tmp_path / "track.xml").write_text(TRACK_TAGS)
    mkv = _build(tmp_path, "--global-tags", str(tmp_path / "global.xml"),
                 "--tags", f"0:{tmp_path / 'track.xml'}")
    track_before, plain_before = _split(_tags(mkv))
    assert track_before and {_level(t) for t in plain_before} == {"50", "70"}
    sibling = tmp_path / "tiny.mkv.tags.xml"
    sibling.write_text("not ours")

    assert set_consolidated_tag(mkv, 1)
    assert set_consolidated_tag(mkv, 2)
    assert set_normalized_tag(mkv, 1)

    track_after, plain_after = _split(_tags(mkv))
    assert [_canon(t) for t in track_after] == [_canon(t) for t in track_before]

    level50 = [t for t in plain_after if _level(t) == "50"]
    assert len(level50) == 1
    simples = level50[0].findall("Simple")
    assert [(s.findtext("Name"), s.findtext("String")) for s in simples] == [
        ("COMMENT", "a & b <c>"), ("CONSOLIDATED_SUBS", "v2"), ("NORMALIZED_AUDIO", "v1")]
    assert [(c.findtext("Name"), c.findtext("String")) for c in simples[0].findall("Simple")] == [
        ("INNER", "nested")]

    track_names = {s.findtext("Name") for t in track_after for s in t.iter("Simple")}
    assert {"HANDLER_NAME", "BPS", "DURATION"} <= track_names
    plain_names = {s.findtext("Name") for t in plain_after for s in t.iter("Simple")}
    assert not track_names & plain_names

    level70_before = [t for t in plain_before if _level(t) == "70"]
    level70_after = [t for t in plain_after if _level(t) == "70"]
    assert [_canon(t) for t in level70_after] == [_canon(t) for t in level70_before]

    assert list(scratch_dir.iterdir()) == []
    assert sibling.read_text() == "not ours"


@needs_tools
def test_stamping_drops_a_global_group_that_only_held_the_marker(tmp_path):
    (tmp_path / "global.xml").write_text(TWO_GROUPS)
    mkv = _build(tmp_path, "--disable-track-statistics-tags", "--global-tags", str(tmp_path / "global.xml"))
    assert len(_tags(mkv)) == 2

    assert set_consolidated_tag(mkv, 1)

    (tag,) = _tags(mkv)
    assert [(s.findtext("Name"), s.findtext("String")) for s in tag.findall("Simple")] == [
        ("COMMENT", "x"), ("CONSOLIDATED_SUBS", "v1")]


@needs_tools
@needs_ffprobe
def test_marker_is_not_put_in_a_group_with_a_target_type(tmp_path):
    """ffmpeg reads a key in a `TargetType` group as `MOVIE/NAME`, which the pipeline's `_has_tag` would not match."""
    (tmp_path / "global.xml").write_text(MOVIE_GROUP)
    mkv = _build(tmp_path, "--disable-track-statistics-tags", "--global-tags", str(tmp_path / "global.xml"))
    (movie_before,) = _tags(mkv)
    assert movie_before.findtext("Targets/TargetType") == "MOVIE"

    assert set_consolidated_tag(mkv, 1)

    info = probe(mkv)
    assert info is not None and _has_tag(info, "CONSOLIDATED_SUBS", 1)
    assert info["format"]["tags"]["CONSOLIDATED_SUBS"] == "v1"
    movie, plain = _tags(mkv)
    assert _canon(movie) == _canon(movie_before)
    assert plain.findtext("Targets/TargetType") is None
    assert [(s.findtext("Name"), s.findtext("String")) for s in plain.findall("Simple")] == [
        ("CONSOLIDATED_SUBS", "v1")]


@needs_tools
def test_stamping_a_file_without_any_tags_adds_one_global_tag(tmp_path):
    mkv = _build(tmp_path, "--disable-track-statistics-tags")
    assert _tags(mkv) == []

    assert set_global_tag(mkv, "NORMALIZED_AUDIO", "v1")

    (tag,) = _tags(mkv)
    assert _level(tag) == "50"
    assert [(s.findtext("Name"), s.findtext("String")) for s in tag.findall("Simple")] == [
        ("NORMALIZED_AUDIO", "v1")]


@pytest.mark.parametrize("code", [2, -15])  # an error, and mkvextract killed by SIGTERM
def test_mkvextract_failure_returns_false_without_editing(tmp_path, scratch_dir, code):
    mkv = tmp_path / "tiny.mkv"
    mkv.write_bytes(b"not a real mkv")
    failed = subprocess.CompletedProcess([], code, stdout=b"", stderr=b"")
    with patch("subprocess.run", return_value=failed) as run:
        assert set_global_tag(mkv, "NORMALIZED_AUDIO", "v1") is False
    assert [c.args[0][0] for c in run.call_args_list] == ["mkvextract"]
    assert list(scratch_dir.iterdir()) == []
