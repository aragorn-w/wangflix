"""Idempotency tags in MKV global tags: CONSOLIDATED_SUBS=v<n> and NORMALIZED_AUDIO=v<n>."""

from __future__ import annotations

import os
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from media_stack.mux import _TARGET_UIDS, _read_tag_elements, write_tags_file


def set_global_tag(path: Path, name: str, value: str) -> bool:
    """Set `<name>=<value>` as a global tag, keeping every other tag as it is. `mkvpropedit
    --tags global:` replaces every tag without a TrackUID, so those are read back whole (targets
    and nested tags included) and written again with `name` replaced in the first plain level-50
    tag (no UID, no TargetType) or in a new one; tags with a TrackUID are left to mkvpropedit.
    Failure is non-fatal (False): idempotency falls back to the state file."""
    tags = _read_tag_elements(path)
    if tags is None:
        return False
    kept = [t for t in tags if t.find("Targets/TrackUID") is None]

    def is_plain_global(tag: ET.Element) -> bool:
        # ffmpeg prefixes a key with a TargetType ("MOVIE/NAME"), which `probe._has_tag` would miss.
        level = (tag.findtext("Targets/TargetTypeValue") or "50").strip()
        return (level == "50" and not (tag.findtext("Targets/TargetType") or "").strip()
                and not any(tag.find(f"Targets/{u}") is not None for u in _TARGET_UIDS))

    plain = [t for t in kept if is_plain_global(t)]
    for tag in plain:
        marks = [s for s in tag.findall("Simple") if (s.findtext("Name") or "").casefold() == name.casefold()]
        for simple in marks:
            tag.remove(simple)
        if marks and tag is not plain[0] and tag.find("Simple") is None:
            kept.remove(tag)  # a Tag needs at least one Simple
    if plain:
        target = plain[0]
    else:
        target = ET.Element("Tag")
        ET.SubElement(ET.SubElement(target, "Targets"), "TargetTypeValue").text = "50"
        kept.append(target)
    simple = ET.SubElement(target, "Simple")
    ET.SubElement(simple, "Name").text = name
    ET.SubElement(simple, "String").text = value

    try:
        fd, tmp = tempfile.mkstemp(suffix=".tags.xml")
    except OSError:
        return False
    os.close(fd)
    xml_path = Path(tmp)
    try:
        write_tags_file(kept, xml_path)
        r = subprocess.run(
            ["mkvpropedit", str(path), "--tags", f"global:{xml_path}"],
            capture_output=True, text=True, timeout=60,
        )
        return r.returncode == 0
    except Exception:
        return False
    finally:
        xml_path.unlink(missing_ok=True)


def set_consolidated_tag(path: Path, version: int) -> bool:
    """Stamp CONSOLIDATED_SUBS."""
    return set_global_tag(path, "CONSOLIDATED_SUBS", f"v{version}")


def set_normalized_tag(path: Path, version: int) -> bool:
    """Stamp NORMALIZED_AUDIO."""
    return set_global_tag(path, "NORMALIZED_AUDIO", f"v{version}")
