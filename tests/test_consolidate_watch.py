"""`consolidate-watch.sh` sidecar-arrival block (run under bash, `log`/`trigger` stubbed): sidecar -> video mapping.

Up to 3 trailing lang/forced/sdh/generated/dub tags are peeled off the stem; a video named exactly like the
remaining stem wins, but only if `find_sidecar_subs` (or `find_dub_sidecars`) would give it the sidecar.
"""

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from media_stack.subtitles import find_dub_sidecars, find_sidecar_subs  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / "consolidate-watch.sh"


def _sidecar_block() -> str:
    text = SCRIPT.read_text()
    m = re.search(r'^ +dir=\$\(dirname "\$path"\)\n.*?^ {12}fi\n', text, re.S | re.M)
    assert m, "sidecar-arrival block not found in consolidate-watch.sh"
    return m.group(0)


def _triggered(tmp_path: Path, sidecar: str, videos: list[str]) -> list[str]:
    """Names of the videos the watcher would trigger for `sidecar` arriving
    in a directory that contains `videos` (empty list = no trigger)."""
    for v in videos:
        (tmp_path / v).write_bytes(b"\x1a\x45\xdf\xa3")
    script = ('log() { :; }\n'
              'trigger() { printf "%s\\n" "$1"; }\n'
              'path="$1"; event=close_write\n' + _sidecar_block())
    r = subprocess.run(["bash", "-c", script, "_", str(tmp_path / sidecar)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return [Path(line).name for line in r.stdout.splitlines()]


def test_existing_tag_peeling_is_unchanged(tmp_path):
    for sidecar in ("Show.S01E01.en.srt", "Show.S01E01.en.forced.srt", "Show.S01E01.srt",
                    "Show.S01E01.eng.sdh.srt"):
        assert _triggered(tmp_path, sidecar, ["Show.S01E01.mkv"]) == ["Show.S01E01.mkv"], sidecar


def test_a_sidecar_with_tags_but_no_english_one_triggers_nothing(tmp_path):
    """`find_sidecar_subs` ignores these for `Show.mkv` (no English tag), so the watcher must not fire."""
    for sidecar in ("Show.hi.srt", "Show.forced.srt", "Show.generated.srt", "Show.dub.srt"):
        assert _triggered(tmp_path, sidecar, ["Show.mkv"]) == [], sidecar


# Every case below is also checked against `find_sidecar_subs`'s own acceptance rule.
CROSS_CHECK_CASES = [
    # (sidecar, videos present, expected video or None)
    ("Show.S01E01.en.generated.srt", ["Show.S01E01.mkv"], "Show.S01E01.mkv"),
    ("Show.S01E01.en.dub.srt", ["Show.S01E01.mkv"], "Show.S01E01.mkv"),
    ("Show.S01E01.eng.dub.srt", ["Show.S01E01.mp4"], "Show.S01E01.mp4"),
    ("Show.dub.srt", ["Show.mkv"], None),
    ("Show.S01E01.en.srt", ["Show.S01E01.mp4"], "Show.S01E01.mp4"),
    ("Show.S01E01.en.srt", ["Other.mkv"], None),
    ("Show.Hi.srt", ["Show.mkv", "Show.Hi.mkv"], "Show.Hi.mkv"),
    ("Show.en.forced.srt", ["Show.mkv"], "Show.mkv"),
    ("Show.S01E01.en-us.srt", ["Show.S01E01.mkv", "Show.S01E01.mp4"], "Show.S01E01.mkv"),
    # Regional and spelled-out English: find_sidecar_subs takes ANY tag that
    # starts with "en", so the watcher must peel and accept the same ones.
    ("Show.en-ca.srt", ["Show.mkv"], "Show.mkv"),
    ("Show.english.srt", ["Show.mkv"], "Show.mkv"),
    ("Show.fr.srt", ["Show.mkv"], None),
]


@pytest.mark.parametrize("sidecar, videos, expected", CROSS_CHECK_CASES)
def test_the_watchers_choice_agrees_with_find_sidecar_subs(tmp_path, sidecar, videos, expected):
    """The triggered video must be one `find_sidecar_subs` hands this sidecar (longest stem wins),
    and nothing is triggered when none would use it."""
    (tmp_path / sidecar).write_text("x")
    chosen = _triggered(tmp_path, sidecar, videos)
    accepting = [v for v in videos
                 if (tmp_path / sidecar) in [*(p for p, _, _ in find_sidecar_subs(tmp_path / v)),
                                             *find_dub_sidecars(tmp_path / v)]]
    assert chosen == ([expected] if expected else [])
    if accepting:
        # longest stem first; for the same stem the watcher tries mkv before mp4
        best = max(accepting, key=lambda v: (len(Path(v).stem), v.endswith(".mkv")))
        assert chosen == [best]
    else:
        assert chosen == []


def test_watcher_start_deletes_only_day_old_debounce_markers(tmp_path):
    line = re.search(r'^find "\$STATE_DEBOUNCE_DIR".*$', SCRIPT.read_text(), re.M)
    assert line, "debounce marker cleanup not found in consolidate-watch.sh"
    old, fresh = tmp_path / "old", tmp_path / "fresh"
    old.touch()
    fresh.touch()
    os.utime(old, (time.time() - 2 * 86400,) * 2)
    subprocess.run(["bash", "-c", line.group(0)], env={**os.environ, "STATE_DEBOUNCE_DIR": str(tmp_path)},
                   check=True, timeout=30)
    assert not old.exists() and fresh.exists()
