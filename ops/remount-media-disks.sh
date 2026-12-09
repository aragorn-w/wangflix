#!/bin/bash
# Cron job (every 2 minutes): remount media disks that dropped off the bus and nobody remounted.
#
# A USB power cut can drop a disk; when it re-enumerates, nothing mounts it again, so mergerfs
# keeps serving an empty branch and playback fails until someone runs `mount` by hand (ext4
# replays its journal on mount; no fsck is needed). The targets come from fstab, not from this
# script: the fstab entry for MEDIA_ROOT, when it is a mergerfs pool, lists the branch
# mountpoints in its SOURCE field. Each branch that has its own fstab entry is remounted with
# `sudo mount <mountpoint>` (fstab supplies the options), then MEDIA_ROOT itself.
#
# A mount is never put on top of a non-empty bare mountpoint directory (it would hide what was
# written there), and a directory that cannot be checked is treated as non-empty. `mount` exits 0
# for an fstab `nofail` entry whose device is absent, so a zero exit is not trusted: the target
# must be a mountpoint afterwards. Telegram is used only for an incident that outlasts
# REMOUNT_PAGE_AFTER_S (default 600) of retries, plus ONE follow-up when that disk is back; a disk
# that recovers sooner is only logged. The hourly healthcheck (media_stack/health.py probe_mounts)
# still FAILs on an unmounted branch independently.
#
# Maintenance, BEFORE unmounting a disk on purpose: `touch "$VAR_RUN/remount-media-disks.inhibit"`
# (var/run/ by default), then `flock "$VAR_RUN/remount-media-disks.lock" true` (waits for any
# in-flight run to finish), then unmount. While the inhibit file exists the job does nothing (no
# mounts, no pages) and logs one line when it first notices it. Remove the file when done.
#
# `mount`, `find`, `mountpoint` and the two fstab lookups for MEDIA_ROOT run under `timeout`
# (120 s, 60 s, 30 s, 30 s), so a hang that can be interrupted cannot hold the lock forever; a
# timeout counts as a failure. A fstab lookup that timed out ends the run with exit 1 (the next
# cron run retries). Only `mountpoint` exiting 32 (util-linux: not a mountpoint) means "not
# mounted". A probe that timed out, or exited with any other non-zero status (1: bad invocation,
# permissions, a missing path or a system error), leaves the state unknown: it is never followed
# by a mount attempt, and the incident just continues.
#
# A run where every target is mounted prints nothing. Output goes to stdout (cron appends it to
# var/log/remount-media-disks.log). Exit 0, or 1 when a target is still unmounted after this run.
#
# Env hooks (isolated tests, tests/test_remount_media_disks.py):
#   REMOUNT_FSTAB            alternative fstab file (findmnt --tab-file)
#   REMOUNT_PAGE_AFTER_S     seconds unmounted before the one page (default 600)
#   REMOUNT_PROBE_TIMEOUT_S  timeout in seconds for each `mountpoint` probe (default 30)
#   REMOUNT_FSTAB_TIMEOUT_S  timeout in seconds for each fstab lookup for MEDIA_ROOT (default 30,
#                            positive integers only)
#   REMOUNT_PYTHON           python used for the Telegram helper (default <repo>/.venv/bin/python)

set -uo pipefail

_here="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=../lib/paths.sh
. "$_here/lib/paths.sh"

PAGE_AFTER_S="${REMOUNT_PAGE_AFTER_S:-600}"
[[ $PAGE_AFTER_S =~ ^[0-9]+$ ]] || PAGE_AFTER_S=600
PYTHON="${REMOUNT_PYTHON:-$MEDIA_STACK_ROOT/.venv/bin/python}"
STATE_DIR="$VAR_RUN/remount-media-disks"
INHIBIT="$VAR_RUN/remount-media-disks.inhibit"
PROBE_TIMEOUT_S="${REMOUNT_PROBE_TIMEOUT_S:-30}"
[[ $PROBE_TIMEOUT_S =~ ^[0-9]+$ ]] || PROBE_TIMEOUT_S=30
FSTAB_TIMEOUT_S="${REMOUNT_FSTAB_TIMEOUT_S:-30}"
[[ $FSTAB_TIMEOUT_S =~ ^[1-9][0-9]*$ ]] || FSTAB_TIMEOUT_S=30
HOST=$(hostname -s 2>/dev/null || echo unknown)

tab=()
[[ -n "${REMOUNT_FSTAB:-}" ]] && tab=(--tab-file "$REMOUNT_FSTAB")

log() { printf '%s remount-media-disks: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

exec 9>"$VAR_RUN/remount-media-disks.lock" || { log "cannot open the lock file in $VAR_RUN"; exit 1; }
flock -n 9 || exit 0

if [[ -e $INHIBIT ]]; then
  if [[ ! -e $STATE_DIR/inhibited ]]; then
    { mkdir -p "$STATE_DIR" && : > "$STATE_DIR/inhibited"; } 2> /dev/null
    log "inhibited by $INHIBIT: doing nothing until it is removed"
  fi
  exit 0
fi
rm -f "$STATE_DIR/inhibited"

# Message is argv[1], never interpolated into the source. Exit 0 only on a delivered message.
TELEGRAM_PY='
import sys
from media_stack.clients import telegram

token, chat = telegram.credentials(lambda m: print(m, file=sys.stderr))
if not (token and chat):
    sys.exit("telegram credentials missing")
sys.exit(0 if telegram.send(token, chat, sys.argv[1]) else "telegram send failed")
'

notify() {
  local out
  if [[ ! -x $PYTHON ]]; then
    log "telegram: $PYTHON is not executable"
    return 1
  fi
  if out=$(PYTHONPATH="$MEDIA_STACK_ROOT" "$PYTHON" -c "$TELEGRAM_PY" "$1" 2>&1); then
    return 0
  fi
  log "telegram send failed: ${out:-no output}"
  return 1
}

# Files are named by a hash of the target path (no collisions between /a/b_c and /a/b/c).
path_key() { printf '%s' "$1" | md5sum | cut -d' ' -f1; }

# Per-target incident state: line 1 epoch first seen unmounted, line 2 "1" once paged, line 3
# the last error, line 4 the target (for humans). Globals since/paged/last_err hold the loaded
# values.
state_file() { printf '%s/%s' "$STATE_DIR" "$(path_key "$1")"; }

load_state() {
  local f
  f=$(state_file "$1")
  since="" paged=0 last_err=""
  [[ -r $f ]] || return 0
  { IFS= read -r since; IFS= read -r paged; IFS= read -r last_err; } < "$f"
  [[ $since =~ ^[0-9]+$ ]] || since=""
  [[ $paged == 1 ]] || paged=0
}

# Returns nonzero (and logs) when the state could not be written.
save_state() {
  local f
  f=$(state_file "$1")
  { mkdir -p "$STATE_DIR" \
    && printf '%s\n%s\n%s\n%s\n' "$since" "$paged" "$last_err" "$1" > "$f.tmp" \
    && mv -f "$f.tmp" "$f"; } || { log "$1: could not write $f"; return 1; }
}

# One line, at most 300 characters, no trailing period or space (it is embedded in a sentence).
squash() {
  local e
  e=$(printf '%s' "$1" | tr '\n' ' ')
  e="${e:0:300}"
  while [[ $e == *[.\ ] ]]; do e="${e%?}"; done
  printf '%s' "$e"
}

# $1 is mounted now: close its incident, with the follow-up message only if it was paged.
note_mounted() {
  local f
  f=$(state_file "$1")
  [[ -e $f ]] || return 0
  load_state "$1"
  if (( paged == 1 )); then
    if notify "$HOST: media disk $1 is mounted again."; then
      log "$1: mounted again, follow-up sent"
      rm -f "$f" || log "$1: ALERT could not clear $f, the follow-up will be sent again"
    else
      log "$1: mounted again, follow-up not delivered, will retry"
    fi
  else
    log "$1: mounted again before any page"
    rm -f "$f"
  fi
}

unmounted=0

# 0 mounted, 32 not a mountpoint (the only "not mounted"), 124 the probe timed out, anything else
# (util-linux exits 1 for bad usage, permissions, a missing path or a system error) failed: in
# both of the last two cases the state is unknown. timeout -k exits 137 when it had to SIGKILL
# the probe: that is a timeout too, never "not mounted".
probe_mounted() {
  local rc
  timeout -k 5 "$PROBE_TIMEOUT_S" mountpoint -q -- "$1"
  rc=$?
  (( rc == 137 )) && rc=124
  return "$rc"
}

rc_text() { if (( $1 == 124 || $1 == 137 )); then printf 'timed out'; else printf 'exited %s' "$1"; fi; }

# Try to bring $1 back; 0 when it is mounted afterwards, else 1 with last_err set.
attempt_remount() {
  local t="$1" first out rc
  # The bare mountpoint may be root-only. Fail closed: mount only when find itself succeeded and
  # printed nothing (any output on success, even a warning, also means "do not mount").
  first=$(sudo -n timeout -k 10 60 find -H "$t" -mindepth 1 -maxdepth 1 -print -quit 2>&1)
  rc=$?
  if (( rc != 0 )); then
    last_err="could not check that the mountpoint directory is empty: $(squash "${first:-find $(rc_text "$rc")}")"
    log "$t: $last_err"
    return 1
  fi
  if [[ -n $first ]]; then
    last_err="mountpoint directory is not empty, refusing to mount over it"
    log "$t: $last_err (found $first)"
    return 1
  fi
  log "$t: mounting"
  out=$(sudo -n timeout -k 10 120 mount "$t" 2>&1)
  rc=$?
  # util-linux mount exits 0 for a `nofail` entry whose device is absent, so check the result.
  if (( rc == 0 )) && probe_mounted "$t"; then
    log "$t: mounted"
    return 0
  fi
  if (( rc == 0 )); then
    last_err="mount exited 0 but nothing was mounted (device absent? nofail)${out:+: $(squash "$out")}"
  else
    last_err="mount $(rc_text "$rc"): $(squash "$out")"
  fi
  log "$t: $last_err"
  return 1
}

handle_target() {
  local t="$1" now elapsed prc
  probe_mounted "$t"
  prc=$?
  if (( prc == 0 )); then
    note_mounted "$t"
    return 0
  fi
  # Only act on a mountpoint fstab knows; a branch that is a plain directory is not ours.
  findmnt --fstab --nocanonicalize "${tab[@]}" -n --mountpoint "$t" > /dev/null 2>&1 || return 0

  now=$(date +%s)
  load_state "$t"
  if [[ -z $since ]]; then
    since=$now paged=0 last_err=""
    (( prc == 32 )) && log "$t: not mounted"
  fi

  if (( prc != 32 )); then
    # Not known to be unmounted: never try to mount on top of a possibly mounted target.
    if (( prc == 124 )); then
      last_err="mountpoint check timed out"
    else
      last_err="mountpoint check failed (exited $prc)"
    fi
    log "$t: $last_err"
  elif attempt_remount "$t"; then
    note_mounted "$t"
    return 0
  fi

  unmounted=1
  # Page only with the incident recorded, so a state-write failure cannot repeat the page.
  if save_state "$t" && (( paged == 0 && now - since >= PAGE_AFTER_S )); then
    elapsed=$(( now - since ))
    if notify "$HOST: media disk $t is not mounted and could not be remounted for $(( elapsed / 60 )) min: $last_err. Library items on it will not play."; then
      paged=1
      log "$t: paged"
      save_state "$t" || log "$t: ALERT page delivered but not recorded, it may be sent again"
    fi
  fi
}

# Targets: the mergerfs branches (SOURCE split on ':', mode suffix dropped), then MEDIA_ROOT.
# These lookups canonicalize MEDIA_ROOT (it may be a symlink or alias of the fstab target), which
# can stat into a hung disk, so they run under `timeout` while the singleton lock is held.
fstab_lookup() {
  timeout -k 5 "$FSTAB_TIMEOUT_S" findmnt --fstab "${tab[@]}" -n -o "$1" --mountpoint "$MEDIA_ROOT" 2> /dev/null
}

abort_fstab_timeout() {
  log "fstab lookup for MEDIA_ROOT timed out"
  exit 1
}

fstype="" fstab_source=""
fstab_line=$(fstab_lookup FSTYPE,SOURCE)
rc=$?
(( rc == 124 || rc == 137 )) && abort_fstab_timeout
read -r fstype fstab_source <<< "$fstab_line"
# The pool target as fstab spells it (MEDIA_ROOT may be a symlink or alias of it), so the exact
# per-target fstab check in handle_target matches.
pool_target=$(fstab_lookup TARGET)
rc=$?
(( rc == 124 || rc == 137 )) && abort_fstab_timeout
[[ -n $pool_target ]] || pool_target="$MEDIA_ROOT"
targets=()
if [[ $fstype == *mergerfs* ]]; then
  IFS=: read -ra branches <<< "$fstab_source"
  for b in "${branches[@]}"; do
    b="${b%%=*}"
    [[ -n $b ]] || continue
    if [[ $b == *[\*\?\[]* ]]; then
      # Logged once per branch spec so a glob in fstab does not break the quiet run.
      marker="$STATE_DIR/skip-$(path_key "$b")"
      if [[ ! -e $marker ]]; then
        { mkdir -p "$STATE_DIR" && : > "$marker"; } 2> /dev/null
        log "skipping branch $b: glob characters cannot be mounted by name"
      fi
      continue
    fi
    targets+=("$b")
  done
  targets+=("$pool_target")
elif [[ -n $fstype ]]; then
  targets=("$pool_target")
fi

for t in "${targets[@]}"; do
  handle_target "$t"
done

exit "$unmounted"
