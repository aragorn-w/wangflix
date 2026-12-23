#!/usr/bin/env python3
"""EBU R128 loudness normalization (-23 LUFS, LRA 7, TP -2): two-pass loudnorm, mkvmerge
re-mux, NORMALIZED_AUDIO tag, atomic rename over the original.

Usage: normalize-audio.py <file> | --scan <dir> [--jobs N] | --measure-only <file-or-dir>
       | --dry-run <file>
Exit codes: 0 ok/skip, 1 hard fail, 2 usage.
"""
from __future__ import annotations
import argparse, json, os, re, sys, time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import nullcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from media_stack.paths import (  # noqa: E402
    MEDIA_LAN_IP, MEDIA_STACK_ROOT, VAR_LOG, ensure_var_dirs, load_env_file,
)
ensure_var_dirs()
from media_stack.probe import (  # noqa: E402
    ffprobe_strict as ffprobe, aac_layout_unknown, already_normalized,
    closed_caption_video_indices, duration_shortfall, keyframe_count, primary_audio_stream,
    real_video_streams,
)
from media_stack.loudness import (  # noqa: E402
    TARGET_I, TARGET_TP,
    fast_measure_ebur128, measure_loudness, render_normalized,
)
from media_stack.mux import mkvmerge_remux_simple as mkvmerge_remux  # noqa: E402
from media_stack.tags import set_normalized_tag  # noqa: E402
from media_stack.locking import acquire_file_lock  # noqa: E402
from media_stack.fileid import Identity, file_identity  # noqa: E402
from media_stack.clients.jellyfin import JellyfinClient  # noqa: E402
from media_stack.playback import is_playing_or_unknown  # noqa: E402

LOG_FILE = VAR_LOG / "normalize-audio.log"
PIPELINE_VERSION = 1

VIDEO_EXTS = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {msg}\n"
    try:
        with open(LOG_FILE, "a") as f:
            f.write(line)
    except Exception:
        pass
    sys.stderr.write(line)


def measure_only(path: Path, fast: bool = True) -> dict:
    info = ffprobe(path)
    a = primary_audio_stream(info)
    if not a:
        return {"path": str(path), "status": "NO_AUDIO"}
    audio_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    audio_idx = audio_streams.index(a)
    measured = fast_measure_ebur128(path, audio_idx) if fast \
        else measure_loudness(path, audio_idx)
    out = {
        "path": str(path),
        "status": "OK",
        "input_i": float(measured["input_i"]),
        "input_tp": float(measured["input_tp"]),
        "input_lra": float(measured["input_lra"]),
        "channels": a.get("channels"),
        "codec": a.get("codec_name"),
        "duration": float((info.get("format") or {}).get("duration") or 0),
    }
    if not fast:
        out["target_offset"] = float(measured["target_offset"])
    return out


def process_file(path_str: str, dry_run: bool = False) -> dict:
    try:
        return _process_file_inner(path_str, dry_run=dry_run)
    except Exception as e:
        return {"path": path_str, "status": "FAIL",
                "detail": f"{type(e).__name__}: {str(e)[:160]}"}


def _process_file_inner(path_str: str, dry_run: bool) -> dict:
    src = Path(path_str)
    if not src.is_file():
        return {"path": path_str, "status": "FAIL", "detail": "not a file"}
    if src.suffix.lower() not in VIDEO_EXTS:
        return {"path": path_str, "status": "SKIP", "detail": "non-video ext"}

    # consolidate-subs sets NORMALIZE_INHERIT_LOCK_PATH to the file it holds locked;
    # acquire_file_lock trusts it only if it resolves to this same file.
    inherit_path_str = os.environ.get("NORMALIZE_INHERIT_LOCK_PATH")
    inherit_from = Path(inherit_path_str) if inherit_path_str else None

    with acquire_file_lock(src, inherit_from=inherit_from) as acquired:
        if not acquired:
            return {"path": path_str, "status": "SKIP",
                    "detail": "locked by other pipeline (consolidate or sibling normalize)"}
        return _process_file_inner_locked(src, path_str, dry_run)


def _replace_and_tag(src: Path, remux_out: Path, final_path: Path,
                     backup_path: Path) -> bool:
    """Swap `remux_out` into `final_path` (backing up `src`), then stamp the tag, under the
    destination .mkv's lock (on .mp4 -> .mkv it differs from the caller's lock on `src`).

    The backup is dropped only AFTER the tag lands: coverage is keyed on the tag, so a
    replaced-but-untagged file would be re-normalized (lossy) every sweep. A failed or
    raising tag write rolls the swap back and returns False. Raises RuntimeError if the
    destination is locked or a sibling .mkv appeared; a failed rename restores `src` first.
    """
    dest_lock = (acquire_file_lock(final_path) if final_path != src
                 else nullcontext(True))
    with dest_lock as dest_acquired:
        if final_path != src:
            if not dest_acquired:
                raise RuntimeError(
                    f"destination {final_path.name} locked by another pipeline")
            # Re-check under the lock: the earlier check can race.
            if final_path.exists():
                raise RuntimeError(f"collision: sibling .mkv appeared for {src.name}")

        os.replace(src, backup_path)
        try:
            os.replace(remux_out, final_path)
        except Exception:
            os.replace(backup_path, src)
            raise

        # An uncaught raise here would leave a replaced-but-untagged file with no rollback.
        try:
            tagged = set_normalized_tag(final_path, PIPELINE_VERSION)
        except Exception as exc:
            tagged = False
            log(f"ERROR: NORMALIZED_AUDIO tag write raised for {final_path}: "
                f"{type(exc).__name__}: {exc}")
        if not tagged:
            # Roll back, dropping the orphan output when the suffix changed.
            os.replace(backup_path, src)
            if final_path != src:
                final_path.unlink(missing_ok=True)
            return False

        backup_path.unlink(missing_ok=True)
        return True


# (client, API key), built on the first swap that needs it: dry runs, skips and the in-place
# tag edit never ask Jellyfin.
_jellyfin: tuple[JellyfinClient, str] | None = None


def _playback_busy() -> bool:
    """Fail closed: True while something plays, when Jellyfin's status is unknown (any error)
    and when no API key is configured."""
    global _jellyfin
    try:
        if _jellyfin is None:
            env = {**load_env_file(MEDIA_STACK_ROOT / ".env"), **os.environ}
            _jellyfin = (
                JellyfinClient(env.get("JELLYFIN_URL") or f"http://{MEDIA_LAN_IP}:8096"),
                env.get("JELLYFIN_API_KEY", ""))
        client, api_key = _jellyfin
        return not api_key or is_playing_or_unknown(client, api_key)
    except Exception:
        return True


def _swap_refusal(src: Path, identity: Identity | None) -> str | None:
    """Why the finished output must NOT replace `src` now, else None. A render takes minutes:
    an *arr import may have put a new file at this path, and playback may have started. Both
    checks run right before the swap, whoever started this run. The identity re-stat comes LAST:
    the Jellyfin request takes time too, and an import landing during it must be caught."""
    if _playback_busy():
        return "playback active, swap skipped"
    if identity is None or file_identity(src) != identity:
        return "source changed during normalize"
    return None


def _check_stream_regression(info: dict, new_info: dict) -> None:
    """Raise if pass 2 dropped a subtitle, audio or real-video track (video over
    `real_video_streams()`: the dropped cover art is deliberate)."""
    old_subs = sum(1 for s in info["streams"] if s.get("codec_type") == "subtitle")
    new_subs = sum(1 for s in new_info["streams"] if s.get("codec_type") == "subtitle")
    if new_subs < old_subs:
        raise RuntimeError(f"sub count regressed: {old_subs}->{new_subs}")
    old_audio = sum(1 for s in info["streams"] if s.get("codec_type") == "audio")
    new_audio = sum(1 for s in new_info["streams"] if s.get("codec_type") == "audio")
    if new_audio < old_audio:
        raise RuntimeError(f"audio count regressed: {old_audio}->{new_audio}")
    old_video = len(real_video_streams(info["streams"]))
    new_video = len(real_video_streams(new_info["streams"]))
    if new_video < old_video:
        raise RuntimeError(f"real video count regressed: {old_video}->{new_video}")


def _process_file_inner_locked(src: Path, path_str: str, dry_run: bool) -> dict:
    identity = file_identity(src)   # re-checked right before the swap
    info = ffprobe(src)
    a = primary_audio_stream(info)
    # A PCE-layout AAC primary (see aac_layout_unknown) must be re-encoded even when it is
    # tagged v1 or already on target.
    relayout = a is not None and aac_layout_unknown(a)
    # H.264 streams with embedded CEA-608/708 captions: Jellyfin's NVENC transcode passes them
    # through and iOS shows them as an always-on subtitle, so pass 2 strips them.
    cc = closed_caption_video_indices(src)
    if already_normalized(info) and not relayout and not cc:
        return {"path": path_str, "status": "SKIP", "detail": "already v1"}

    if not a:
        return {"path": path_str, "status": "SKIP", "detail": "no audio"}

    audio_streams = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    audio_idx = audio_streams.index(a)
    channels = int(a.get("channels") or 2)
    codec = a.get("codec_name", "?")
    channel_layout = a.get("channel_layout", "") or ""

    t0 = time.time()
    # Tagged v1 and only the channel layout is wrong: loudness is already on target, so skip
    # pass 1 and loudnorm and re-encode with the layout fix alone.
    relayout_only = relayout and already_normalized(info)
    copy_audio = False  # caption-only pass: stream-copy every audio track
    if relayout_only:
        if dry_run:
            return {"path": path_str, "status": "DRY", "relayout_only": True,
                    "channels": channels, "codec": codec}
        measured = None
        stats: dict = {"relayout_only": True}
    elif already_normalized(info):
        # Tagged v1, layout fine, so `cc` is non-empty (else SKIPped above): strip only.
        if dry_run:
            return {"path": path_str, "status": "DRY", "cc_only": True}
        measured = None
        copy_audio = True
        stats = {"cc_only": True}
    else:
        measured = measure_loudness(src, audio_idx)
        in_i  = float(measured["input_i"])
        in_tp = float(measured["input_tp"])
        in_lra = float(measured["input_lra"])
        offset = float(measured["target_offset"])

        if dry_run:
            return {
                "path": path_str, "status": "DRY",
                "in_i": in_i, "in_tp": in_tp, "in_lra": in_lra, "offset": offset,
                "channels": channels, "codec": codec,
                "measure_s": round(time.time() - t0, 1),
            }

        # On target (within 0.3 LU, peak OK): just tag. mkvpropedit is Matroska-only, so a
        # non-MKV input would be a permanent TAG_FAIL and goes through pass 2 instead.
        on_target = (src.suffix.lower() == ".mkv"
                     and not relayout
                     and abs(in_i - TARGET_I) < 0.3
                     and in_tp < TARGET_TP - 0.5)
        if on_target and not cc:
            ok = set_normalized_tag(src, PIPELINE_VERSION)
            return {"path": path_str,
                    "status": "TAG_ONLY" if ok else "TAG_FAIL",
                    "in_i": in_i, "in_tp": in_tp, "channels": channels,
                    "codec": codec}
        stats = {"in_i": round(in_i, 2), "in_tp": round(in_tp, 2),
                 "in_lra": round(in_lra, 2), "offset": round(offset, 2)}
        if on_target:
            # On target but captions to strip: copy the audio untouched, then tag.
            measured = None
            copy_audio = True
            stats["cc_only"] = True

    # Next to the source: /tmp shares the small root LV.
    workdir = src.parent / ".normalize-tmp"
    workdir.mkdir(exist_ok=True)
    stem_safe = re.sub(r"[^\w.-]+", "_", src.stem)[:120]
    pass2_out = workdir / f".{stem_safe}.{os.getpid()}.pass2.mkv"
    remux_out = workdir / f".{stem_safe}.{os.getpid()}.remux.mkv"

    try:
        render_normalized(src, pass2_out, None if copy_audio else audio_idx, channels,
                          measured, channel_layout, strip_cc=cc)
        mkvmerge_remux(pass2_out, remux_out)
        pass2_out.unlink(missing_ok=True)

        final_path = src.with_suffix(".mkv")
        backup_path = src.with_suffix(src.suffix + ".pre-norm.bak")

        # Refuse rather than overwrite a different sibling .mkv.
        if final_path != src and final_path.exists():
            remux_out.unlink(missing_ok=True)
            raise RuntimeError(
                f"collision: sibling .mkv exists for {src.name}; refusing to overwrite"
            )

        new_info = ffprobe(remux_out)
        _check_stream_regression(info, new_info)
        # A short remux output once replaced full episodes.
        problem = duration_shortfall(info, new_info, log)
        if problem:
            raise RuntimeError(f"duration regressed: {problem}")
        if cc and closed_caption_video_indices(remux_out):
            raise RuntimeError("closed captions survived the strip")
        if cc:
            # Dropping all SEI also drops H.264 recovery-point SEI, so an open-GOP stream can
            # lose keyframes (seeking breaks) while packet count and duration still match.
            real_v = [s["index"] for s in real_video_streams(info["streams"])]
            for idx in cc:
                if idx not in real_v:
                    continue
                before = keyframe_count(src, str(idx))
                after = keyframe_count(remux_out, f"v:{real_v.index(idx)}")
                if before is None or after is None or after < before:
                    raise RuntimeError(f"caption strip lost keyframes: {before}->{after}")

        refusal = _swap_refusal(src, identity)
        if refusal:
            log(f"{refusal}: {src}; rendered output discarded, original kept")
            return {"path": path_str, "status": "FAIL", "detail": refusal}

        if not _replace_and_tag(src, remux_out, final_path, backup_path):
            return {"path": path_str, "status": "TAG_FAIL",
                    "detail": "NORMALIZED_AUDIO tag write failed; restored original"}

    finally:
        for p in (pass2_out, remux_out):
            p.unlink(missing_ok=True)
        try:
            workdir.rmdir()
        except OSError:
            pass  # another worker still using it

    elapsed = round(time.time() - t0, 1)
    return {"path": path_str, "status": "FIXED", **stats,
            "channels": channels, "codec": codec, "elapsed_s": elapsed}


def walk_videos(root: Path):
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
            if any(part.startswith(".") for part in p.relative_to(root).parts[:-1]):
                continue
            if p.name.lower().endswith(".tmp.mkv"):
                continue
            yield p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", help="single file (default mode)")
    ap.add_argument("--scan", help="walk a directory")
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--measure-only", help="report-only loudness scan over a file or dir")
    ap.add_argument("--dry-run", action="store_true",
                    help="measure + plan, don't modify files")
    ap.add_argument("--limit", type=int, default=0,
                    help="cap number of files (debug)")
    args = ap.parse_args()

    if args.measure_only:
        root = Path(args.measure_only)
        files = [root] if root.is_file() else list(walk_videos(root))
        if args.limit:
            files = files[:args.limit]
        results = []
        if args.jobs > 1:
            with ProcessPoolExecutor(max_workers=args.jobs) as ex:
                futs = {ex.submit(measure_only, f): f for f in files}
                for fut in as_completed(futs):
                    try:
                        results.append(fut.result())
                    except Exception as e:
                        results.append({"path": str(futs[fut]), "status": "FAIL",
                                        "detail": str(e)[:160]})
        else:
            for f in files:
                try:
                    results.append(measure_only(f))
                except Exception as e:
                    results.append({"path": str(f), "status": "FAIL",
                                    "detail": str(e)[:160]})
        json.dump(results, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    if args.scan:
        files = list(walk_videos(Path(args.scan)))
        if args.limit:
            files = files[:args.limit]
        log(f"scan start: {len(files)} files, jobs={args.jobs}, dry_run={args.dry_run}")
        n_fixed = n_skip = n_fail = n_tag = 0
        if args.jobs > 1:
            with ProcessPoolExecutor(max_workers=args.jobs) as ex:
                futs = {ex.submit(process_file, str(f), args.dry_run): f
                        for f in files}
                for fut in as_completed(futs):
                    r = fut.result()
                    log(f"{r.get('status'):8s} {r.get('path')} -- "
                        f"{ {k: v for k, v in r.items() if k not in ('path','status')} }")
                    s = r.get("status")
                    if s == "FIXED": n_fixed += 1
                    elif s == "TAG_ONLY": n_tag += 1
                    elif s in ("SKIP", "DRY"): n_skip += 1
                    else: n_fail += 1
        else:
            for f in files:
                r = process_file(str(f), args.dry_run)
                log(f"{r.get('status'):8s} {r.get('path')} -- "
                    f"{ {k: v for k, v in r.items() if k not in ('path','status')} }")
                s = r.get("status")
                if s == "FIXED": n_fixed += 1
                elif s == "TAG_ONLY": n_tag += 1
                elif s in ("SKIP", "DRY"): n_skip += 1
                else: n_fail += 1
        log(f"scan end: fixed={n_fixed} tag_only={n_tag} skip={n_skip} fail={n_fail}")
        sys.exit(0 if n_fail == 0 else 1)

    if args.path:
        r = process_file(args.path, args.dry_run)
        log(f"{r.get('status'):8s} {r.get('path')} -- "
            f"{ {k: v for k, v in r.items() if k not in ('path','status')} }")
        sys.exit(0 if r.get("status") in ("FIXED", "SKIP", "TAG_ONLY", "DRY") else 1)

    ap.print_help()
    sys.exit(2)


if __name__ == "__main__":
    main()
