"""A real one-second MKV carrying every kind of ad metadata, built with ffmpeg and mkvmerge in a
tmp dir (the one place the suite runs those tools: `test_metaads.py`, `test_consolidate_strip_metadata.py`).
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path

TOOLS = ("ffmpeg", "mkvmerge", "mkvpropedit", "mkvextract")
MISSING = [t for t in TOOLS if shutil.which(t) is None]

GLOBAL_TAGS = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>COMMENT</Name><String>GalaxyRG - Hello Bitches(:</String></Simple>
    <Simple><Name>ARTIST</Name><String>UnknOwN</String></Simple>
    <Simple><Name>GROUP</Name><String>HHWEB</String></Simple>
    <Simple><Name>FILENAME</Name><String>BEN.THE.MEN.TORRENTS.jpg</String></Simple>
    <Simple><Name>MIMETYPE</Name><String>image/jpeg</String></Simple>
    <Simple><Name>CONSOLIDATED_SUBS</Name><String>v2</String></Simple>
    <Simple><Name>NORMALIZED_AUDIO</Name><String>v1</String></Simple>
    <Simple><Name>SOURCE</Name><String>WEB-DL</String></Simple>
    <Simple><Name>IMDB</Name><String>tt0000001</String></Simple>
  </Tag>
  <Tag>
    <Targets><TargetTypeValue>70</TargetTypeValue></Targets>
    <Simple><Name>TITLE</Name><String>A Collection</String></Simple>
    <Simple><Name>SOFTWARE</Name><String>Some Muxer</String></Simple>
  </Tag>
</Tags>
"""

VIDEO_TAGS = """<?xml version="1.0" encoding="UTF-8"?>
<Tags>
  <Tag>
    <Targets><TargetTypeValue>50</TargetTypeValue></Targets>
    <Simple><Name>HANDLER_NAME</Name><String>Ups.2010.1080p.BrRip.x264.BOKUTOX.YIFY.mkv.264#trackID=1</String></Simple>
    <Simple><Name>VIDEOAI</Name><String>keep me</String></Simple>
  </Tag>
</Tags>
"""

CHAPTERS = """<?xml version="1.0" encoding="UTF-8"?>
<Chapters>
  <EditionEntry>
    <EditionFlagDefault>1</EditionFlagDefault>
    <EditionUID>111</EditionUID>
    <ChapterAtom>
      <ChapterUID>1001</ChapterUID>
      <ChapterTimeStart>00:00:00.000000000</ChapterTimeStart>
      <ChapterTimeEnd>00:00:00.500000000</ChapterTimeEnd>
      <ChapterFlagHidden>0</ChapterFlagHidden>
      <ChapterFlagEnabled>1</ChapterFlagEnabled>
      <ChapterDisplay><ChapterString>Intro</ChapterString><ChapterLanguage>eng</ChapterLanguage></ChapterDisplay>
    </ChapterAtom>
    <ChapterAtom>
      <ChapterUID>1002</ChapterUID>
      <ChapterTimeStart>00:00:00.500000000</ChapterTimeStart>
      <ChapterTimeEnd>00:00:01.000000000</ChapterTimeEnd>
      <ChapterFlagHidden>1</ChapterFlagHidden>
      <ChapterFlagEnabled>1</ChapterFlagEnabled>
      <ChapterDisplay><ChapterString>www.torrentgalaxy.to</ChapterString><ChapterLanguage>eng</ChapterLanguage></ChapterDisplay>
      <ChapterAtom>
        <ChapterUID>1003</ChapterUID>
        <ChapterTimeStart>00:00:00.700000000</ChapterTimeStart>
        <ChapterTimeEnd>00:00:00.900000000</ChapterTimeEnd>
        <ChapterFlagHidden>0</ChapterFlagHidden>
        <ChapterFlagEnabled>1</ChapterFlagEnabled>
        <ChapterDisplay><ChapterString>A part</ChapterString><ChapterLanguage>eng</ChapterLanguage></ChapterDisplay>
      </ChapterAtom>
    </ChapterAtom>
  </EditionEntry>
</Chapters>
"""

SRT = "1\n00:00:00,000 --> 00:00:00,500\nHello there.\n"


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True, timeout=60)


def build(dst: Path) -> Path:
    """`dst/tiny.mkv`: H.264 video and AAC audio (1 s), two SRT subtitles, a container title, track
    names, a font, an image and a text attachment, global tags (with CONSOLIDATED_SUBS and
    NORMALIZED_AUDIO), a track tag and three chapters (one nested, one named like a URL, with end times
    and flags). mkvmerge adds the statistics tags itself."""
    dst.mkdir(parents=True, exist_ok=True)
    base = dst / "base.mkv"
    _run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=duration=1:size=64x48:rate=10",
          "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "libx264", "-preset",
          "ultrafast", "-c:a", "aac", "-shortest", str(base)])
    files = {"global.xml": GLOBAL_TAGS, "video.xml": VIDEO_TAGS, "chapters.xml": CHAPTERS,
             "main.srt": SRT, "team.srt": SRT, "OpenSans.ttf": "\x00\x01\x00\x00" + "F" * 200,
             "mkvking.png": "PNG" + "I" * 300, "release.nfo": "released by a group " * 10}
    for name, text in files.items():
        (dst / name).write_text(text)
    out = dst / "tiny.mkv"
    _run(["mkvmerge", "-o", str(out), "--title", "PSArips.com | Napoleon.2023",
          "--track-name", "0:KONTRAST", "--track-name", "1:GalaxyRG - The.Intern",
          "--tags", f"0:{dst / 'video.xml'}", "--global-tags", str(dst / "global.xml"),
          "--chapters", str(dst / "chapters.xml"),
          "--attachment-mime-type", "font/ttf", "--attach-file", str(dst / "OpenSans.ttf"),
          "--attachment-mime-type", "image/png", "--attach-file", str(dst / "mkvking.png"),
          "--attachment-mime-type", "text/plain", "--attach-file", str(dst / "release.nfo"),
          str(base),
          "--language", "0:eng", "--track-name", "0:English (SDH)", str(dst / "main.srt"),
          "--language", "0:eng", "--track-name", "0:Subs by YIFY", str(dst / "team.srt")])
    return out


class SlowEditor:
    """A slow stand-in for `mkvpropedit`, put first on PATH: when it runs it writes its pid to a `ready` file, pauses,
    does the REAL edit with the arguments it was given, and writes the real editor's exit status to an `exited` file.
    The tests that deliver a signal while the editor child is running wait for `ready`, and look at `exited` to see
    whether the child was left to finish (a child killed by the signal never writes it).

    With `trace` (a file) the stand-in also appends `TOOL editor started` / `TOOL editor exited N` to it, and stand-ins for
    `mkvmerge` and `mkvextract` append `TOOL mkvmerge -J` / `TOOL mkvextract tags|chapters|attachments` before they run the
    real tool: the file then shows, in order, every read the program made before and after the edit."""

    def __init__(self, directory: Path, pause: float = 0.8, trace: Path | None = None) -> None:
        self.bin = directory / "bin"
        self.bin.mkdir()
        self.ready, self.exited = directory / "ready", directory / "exited"
        real = shutil.which("mkvpropedit")
        say = (lambda text: f'echo "{text}" >> "{trace}"\n') if trace else (lambda text: "")
        script = self.bin / "mkvpropedit"
        script.write_text(
            "#!/bin/sh\n"
            f'echo $$ > "{self.ready}.tmp" && mv "{self.ready}.tmp" "{self.ready}"\n'
            + say("TOOL editor started")
            + f"sleep {pause}\n"
            f'"{real}" "$@"\n'
            "status=$?\n"
            + say("TOOL editor exited $status")
            + f'echo $status > "{self.exited}.tmp" && mv "{self.exited}.tmp" "{self.exited}"\n'
            "exit $status\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        if trace:
            for tool, argument in (("mkvmerge", "$1"), ("mkvextract", "$2")):
                wrapper = self.bin / tool
                wrapper.write_text(f'#!/bin/sh\necho "TOOL {tool} {argument}" >> "{trace}"\nexec "{shutil.which(tool)}" "$@"\n')
                wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    @property
    def path(self) -> str:
        """The value of PATH that finds this stand-in before the real editor."""
        return f"{self.bin}{os.pathsep}{os.environ['PATH']}"

    def wait_ready(self, timeout: float = 30.0) -> int:
        """The pid of the running stand-in, once it says it is running."""
        end = time.monotonic() + timeout
        while not self.ready.exists():
            if time.monotonic() > end:
                raise TimeoutError("the stand-in editor never started")
            time.sleep(0.005)
        return int(self.ready.read_text())

    def exit_status(self) -> int | None:
        """The real editor's exit status, or None while the stand-in has not got that far."""
        return int(self.exited.read_text()) if self.exited.exists() else None


class GrowingEditor(SlowEditor):
    """A stand-in for `mkvpropedit` as MKVToolNix 65 misbehaves (issue #3338): it APPENDS to the file it is given, `repeat`
    times at `every` seconds when asked to, and then waits for `wait` seconds, doing no edit. Only a watchdog ends it before
    that; `exited` is only written if it ran to its end."""

    def __init__(self, directory: Path, grow_by: int = 4, repeat: bool = False, every: float = 0.01, wait: int = 30) -> None:
        self.bin = directory / "bin"
        self.bin.mkdir()
        self.ready, self.exited = directory / "ready", directory / "exited"
        grow = f'printf "{"x" * grow_by}" >> "$1"\n'
        body = (f"while :; do\n{grow}sleep {every}\ndone\n" if repeat else f"{grow}sleep {wait}\n")
        script = self.bin / "mkvpropedit"
        script.write_text(
            "#!/bin/sh\n"
            f'echo $$ > "{self.ready}.tmp" && mv "{self.ready}.tmp" "{self.ready}"\n'
            + body
            + f'echo 0 > "{self.exited}"\n')
        script.chmod(script.stat().st_mode | stat.S_IXUSR)


def signal_the_run_while_the_editor_runs(editor: SlowEditor, events: list, compete=None) -> threading.Thread:
    """A thread that waits until the stand-in editor says it is RUNNING and then sends SIGTERM to this process and to
    the editor (what a signal to the whole group does), looks at whether the editor is still running a moment later,
    and, with `compete` (a function that tries for the per-file lock and says whether it got it), tries for the lock.
    The thread blocks the signals itself, so that the one sent to the process can only be delivered to the main thread."""
    def work() -> None:
        try:
            pid = editor.wait_ready()
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
            events.append("editor running")
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(pid, signal.SIGTERM)
            events.append("signals sent")
            time.sleep(0.1)                                    # the main thread has had every chance to act on it
            events.append(("editor has exited", editor.exit_status() is not None))
            if compete is not None:
                events.append(("competing runner got the file", compete()))
        except BaseException as exc:                           # a failure of this thread must fail the test, not hang it
            events.append(("helper failed", repr(exc)))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread

