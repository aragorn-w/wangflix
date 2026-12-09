"""Behavior tests for ops/remount-media-disks.sh.

The script remounts fstab-known media disks that dropped off the bus, pages Telegram only for an
incident older than REMOUNT_PAGE_AFTER_S, and sends one follow-up when a paged disk is back.

Strategy: stage a minimal repo (the real script and lib/paths.sh, a stub `media_stack` package
whose Telegram client records to a file) under tmp_path, with a real temporary fstab read by the
real `findmnt` (REMOUNT_FSTAB) and PATH shims for `sudo`, `mount`, `mountpoint` and `hostname`.
Which targets count as "mounted" is a set of marker files the `mountpoint` shim reads and the
`mount` shim writes. Nothing touches /etc, a real mount, the network or the real var/ tree.
"""

import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "ops" / "remount-media-disks.sh"
CRONTAB = REPO_ROOT / "ops" / "cron.d" / "media-stack.crontab"

_SHIMS = {
    "sudo": '#!/bin/bash\necho "sudo $*" >> "$FAKE/calls.log"\n[ "$1" = -n ] && shift\nexec "$@"\n',
    "mount": (
        '#!/bin/bash\n'
        'echo "mount $*" >> "$FAKE/calls.log"\n'
        'key=$(printf %s "$1" | md5sum | cut -d" " -f1)\n'
        'if [ -e "$FAKE/fail/$key" ]; then cat "$FAKE/fail/$key" >&2; exit 32; fi\n'
        # util-linux exits 0 for a `nofail` entry whose device is absent: nothing gets mounted
        'if [ -e "$FAKE/noop/$key" ]; then echo "mount: $1: skipped" >&2; exit 0; fi\n'
        ': > "$FAKE/mounted/$key"\n'
    ),
    "mountpoint": (
        '#!/bin/bash\n'
        'shift_opts() { while [ "${1#-}" != "$1" ]; do shift; done; echo "$1"; }\n'
        'p=$(shift_opts "$@")\n'
        'key=$(printf %s "$p" | md5sum | cut -d" " -f1)\n'
        # a probe that hangs (exec, so the timeout kills the sleep itself and not just a wrapper)
        '[ -e "$FAKE/hang/$key" ] && exec sleep 30\n'
        # util-linux: 1 is a failure (usage, permissions, a missing path, a system error)
        '[ -e "$FAKE/probe-rc/$key" ] && exit "$(cat "$FAKE/probe-rc/$key")"\n'
        # util-linux: 0 is a mountpoint, 32 is "not a mountpoint"
        '[ -e "$FAKE/mounted/$key" ] && exit 0\n'
        'exit 32\n'
    ),
    "hostname": "#!/bin/bash\necho testhost\n",
    "find": (
        '#!/bin/bash\n'
        'if [ -e "$FAKE/find-fail" ]; then echo "find: cannot read the directory" >&2; exit 1; fi\n'
        'exec /usr/bin/find "$@"\n'
    ),
}

# Records every send attempt; fails while $FAKE/tg-fail exists. Stands in for the real client.
_STUB_TELEGRAM = '''
import os
from pathlib import Path


def credentials(log=None):
    return "token", "chat"


def send(token, chat, text, *, timeout=30):
    fake = Path(os.environ["FAKE"])
    with open(fake / "tg-attempts.log", "a") as f:
        f.write(text + "\\n")
    if (fake / "tg-fail").exists():
        return False
    if (fake / "tg-lock-state").exists():  # make the state dir unwritable right after delivery
        os.chmod((fake / "tg-lock-state").read_text().strip(), 0o500)
    with open(fake / "tg-sent.log", "a") as f:
        f.write(text + "\\n")
    return True
'''

_CONTROL_VARS = (
    "MEDIA_STACK_ROOT", "MEDIA_ROOT", "VAR_DIR", "VAR_LOG", "VAR_RUN", "VAR_STATE", "VAR_REVIEWS",
    "REMOUNT_FSTAB", "REMOUNT_PAGE_AFTER_S", "REMOUNT_FSTAB_TIMEOUT_S", "REMOUNT_PYTHON",
    "PYTHONPATH",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ENV",
)


def _key(path) -> str:
    """Per-path file name shared by the shims, the fake mount table and the script's state files."""
    return hashlib.md5(str(path).encode()).hexdigest()


class World:
    """A staged repo, fake mount table and fstab. `d1`, `d2` are branches; `pool` is MEDIA_ROOT."""

    def __init__(self, tmp_path: Path, *, real_telegram: bool = False):
        self.root = tmp_path / "repo"
        self.fake = tmp_path / "fake"
        self.d1, self.d2, self.d3 = (tmp_path / "mnt" / n for n in ("d1", "d2", "d3"))
        self.pool = tmp_path / "mnt" / "pool"
        for d in (self.d1, self.d2, self.d3, self.pool):
            d.mkdir(parents=True)
        for sub in ("mounted", "fail", "noop", "hang", "probe-rc"):
            (self.fake / sub).mkdir(parents=True)
        (self.root / "ops").mkdir(parents=True)
        (self.root / "lib").mkdir()
        shutil.copy(SCRIPT, self.root / "ops" / SCRIPT.name)
        shutil.copy(REPO_ROOT / "lib" / "paths.sh", self.root / "lib" / "paths.sh")
        (self.root / ".env").write_text("")
        if real_telegram:
            shutil.copytree(REPO_ROOT / "media_stack", self.root / "media_stack",
                            ignore=shutil.ignore_patterns("__pycache__"))
        else:
            clients = self.root / "media_stack" / "clients"
            clients.mkdir(parents=True)
            (self.root / "media_stack" / "__init__.py").write_text("")
            (clients / "__init__.py").write_text("")
            (clients / "telegram.py").write_text(_STUB_TELEGRAM)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in _SHIMS.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.fstab = tmp_path / "fstab"
        self.use_fstab()
        self.env_extra: dict[str, str] = {}

    # fstab variants -------------------------------------------------------------------------
    def use_fstab(self, *, pool_source=None, pool_fstype="fuse.mergerfs", branch_entries=None,
                  pool_entry=True):
        src = pool_source or f"{self.d1}=RW:{self.d2}"
        entries = branch_entries if branch_entries is not None else [self.d1, self.d2]
        lines = [f"UUID=0000-{i} {d} ext4 defaults,nofail 0 2" for i, d in enumerate(entries)]
        if pool_entry:
            lines.append(f"{src} {self.pool} {pool_fstype} defaults,nofail 0 0")
        self.fstab.write_text("\n".join(lines) + "\n")

    # mount table ----------------------------------------------------------------------------
    def mount(self, *paths):
        for p in paths:
            (self.fake / "mounted" / _key(p)).touch()

    def unmount(self, *paths):
        for p in paths:
            (self.fake / "mounted" / _key(p)).unlink(missing_ok=True)

    def is_mounted(self, p) -> bool:
        return (self.fake / "mounted" / _key(p)).exists()

    def fail_mount(self, p, text="mount: special device does not exist."):
        (self.fake / "fail" / _key(p)).write_text(text + "\n")

    def heal(self, p):
        (self.fake / "fail" / _key(p)).unlink()

    def noop_mount(self, p):
        (self.fake / "noop" / _key(p)).touch()

    def hang_probe(self, p):
        (self.fake / "hang" / _key(p)).touch()

    def fail_probe(self, p, rc=1):
        """Make the `mountpoint` probe of p exit rc, as it does on a failure (never 0 or 32)."""
        (self.fake / "probe-rc" / _key(p)).write_text(f"{rc}\n")

    def heal_probe(self, p):
        (self.fake / "probe-rc" / _key(p)).unlink()

    # observations ---------------------------------------------------------------------------
    def _lines(self, name):
        f = self.fake / name
        return f.read_text().splitlines() if f.exists() else []

    @property
    def calls(self):
        # The script runs `sudo -n timeout -k K N <cmd>` (timeout under sudo, so it can kill the
        # root helper); drop the timeout prefix so assertions read as the command itself.
        return [re.sub(r"^sudo -n timeout -k \d+ \d+ ", "sudo -n ", c)
                for c in self._lines("calls.log")]

    @property
    def mount_calls(self):
        return [c for c in self.calls if c.startswith("sudo -n mount ")]

    @property
    def sent(self):
        return self._lines("tg-sent.log")

    @property
    def attempts(self):
        return self._lines("tg-attempts.log")

    @property
    def state_dir(self) -> Path:
        return self.root / "var" / "run" / "remount-media-disks"

    def state(self, p) -> Path:
        return self.state_dir / _key(p)

    def reset_calls(self):
        (self.fake / "calls.log").unlink(missing_ok=True)

    def state_lines(self, p):
        return self.state(p).read_text().splitlines()

    def backdate(self, p, seconds):
        lines = self.state_lines(p)
        lines[0] = str(int(time.time()) - seconds)
        self.state(p).write_text("\n".join(lines) + "\n")

    # run ------------------------------------------------------------------------------------
    def run(self, **env):
        e = {k: v for k, v in os.environ.items() if k not in _CONTROL_VARS}
        e.update({
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE": str(self.fake),
            "MEDIA_ROOT": str(self.pool),
            "REMOUNT_FSTAB": str(self.fstab),
            "REMOUNT_PYTHON": sys.executable,
        })
        e.update(self.env_extra)
        e.update(env)
        return subprocess.run(["bash", str(self.root / "ops" / SCRIPT.name)], cwd=self.root,
                              capture_output=True, text=True, timeout=30, env=e)


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def test_all_mounted_is_silent_and_never_mounts(w):
    w.mount(w.d1, w.d2, w.pool)
    r = w.run()
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert w.calls == []
    assert not w.state_dir.exists()


def test_unmounted_branch_is_remounted_by_path_and_leaves_no_state(w):
    w.mount(w.d1, w.pool)
    r = w.run()
    assert r.returncode == 0, r.stdout
    assert w.mount_calls == [f"sudo -n mount {w.d2}"]
    assert w.is_mounted(w.d2)
    assert f"{w.d2}: mounted" in r.stdout
    assert not w.state(w.d2).exists()
    assert w.attempts == []
    # a second run finds everything mounted and is quiet again
    w.reset_calls()
    r2 = w.run()
    assert (r2.returncode, r2.stdout) == (0, "")
    assert w.mount_calls == []


def test_branches_are_mounted_before_the_pool_and_a_mode_suffix_is_stripped(w):
    r = w.run()  # nothing mounted
    assert r.returncode == 0, r.stdout
    assert w.mount_calls == [f"sudo -n mount {w.d1}", f"sudo -n mount {w.d2}",
                             f"sudo -n mount {w.pool}"]  # d1 is listed as `<d1>=RW` in fstab


def test_a_non_empty_bare_mountpoint_is_never_mounted_over(w):
    w.mount(w.d1, w.pool)
    (w.d2 / "stray.mkv").write_text("written while unmounted")
    r = w.run()
    assert r.returncode == 1
    assert w.mount_calls == []
    assert "not empty, refusing to mount over it" in r.stdout
    assert "stray.mkv" in r.stdout
    assert "not empty" in w.state_lines(w.d2)[2]
    assert not w.is_mounted(w.d2)


def test_failure_under_the_threshold_is_logged_but_not_paged(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2, "mount: /x: special device does not exist.")
    r = w.run()
    assert r.returncode == 1
    assert w.mount_calls == [f"sudo -n mount {w.d2}"]
    assert "mount exited 32: mount: /x: special device does not exist" in r.stdout
    lines = w.state_lines(w.d2)
    assert lines[1] == "0" and "special device does not exist" in lines[2]
    assert w.attempts == []
    # still retried (and still quiet on Telegram) on the next run
    r2 = w.run()
    assert r2.returncode == 1
    assert len(w.mount_calls) == 2
    assert w.attempts == []


def test_failure_past_the_threshold_pages_exactly_once(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2, 'mount: it said "no" and $(touch pwned); `id`')
    w.run()
    assert w.sent == []
    w.backdate(w.d2, 15 * 60)
    r = w.run()
    assert r.returncode == 1
    # argv, not source: quotes and shell metacharacters arrive verbatim
    assert w.sent == [f'testhost: media disk {w.d2} is not mounted and could not be remounted '
                      f'for 15 min: mount exited 32: mount: it said "no" and $(touch pwned); `id`. '
                      f'Library items on it will not play.']
    assert w.state_lines(w.d2)[1] == "1"
    assert not (w.root / "pwned").exists()
    w.run()
    w.run()
    assert len(w.sent) == 1  # no duplicate while the incident continues


def test_recovery_after_a_page_sends_one_follow_up_and_clears_state(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.run(REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1
    w.heal(w.d2)
    r = w.run(REMOUNT_PAGE_AFTER_S="0")
    assert r.returncode == 0, r.stdout
    assert w.sent[1:] == ["testhost: media disk " + str(w.d2) + " is mounted again."]
    assert not w.state(w.d2).exists()
    w.run()
    assert len(w.sent) == 2


def test_a_disk_mounted_by_someone_else_after_a_page_also_gets_the_follow_up(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.run(REMOUNT_PAGE_AFTER_S="0")
    w.mount(w.d2)
    calls_before = len(w.calls)
    r = w.run()
    assert r.returncode == 0
    assert len(w.calls) == calls_before  # nothing to mount
    assert w.sent[1:] == [f"testhost: media disk {w.d2} is mounted again."]
    assert not w.state(w.d2).exists()


def test_recovery_before_any_page_is_silent_on_telegram(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.run()
    w.heal(w.d2)
    r = w.run()
    assert r.returncode == 0
    assert "mounted again before any page" in r.stdout
    assert w.attempts == []
    assert not w.state(w.d2).exists()


def test_a_failed_page_is_retried_on_the_next_run(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    (w.fake / "tg-fail").touch()
    r = w.run(REMOUNT_PAGE_AFTER_S="0")
    assert "telegram send failed" in r.stdout
    assert len(w.attempts) == 1 and w.sent == []
    assert w.state_lines(w.d2)[1] == "0"  # not marked paged
    (w.fake / "tg-fail").unlink()
    w.run(REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1
    w.run(REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1


def test_a_failed_follow_up_is_retried_and_state_kept_until_delivered(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.run(REMOUNT_PAGE_AFTER_S="0")
    w.heal(w.d2)
    (w.fake / "tg-fail").touch()
    r = w.run()
    assert r.returncode == 0
    assert "follow-up not delivered" in r.stdout
    assert w.state(w.d2).exists()
    (w.fake / "tg-fail").unlink()
    w.run()
    assert w.sent[1:] == [f"testhost: media disk {w.d2} is mounted again."]
    assert not w.state(w.d2).exists()


def test_missing_telegram_credentials_keep_the_incident_unpaged(tmp_path):
    w = World(tmp_path, real_telegram=True)  # the real media_stack.clients.telegram
    empty_env = tmp_path / "telegram.env"
    empty_env.write_text("")
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    r = w.run(REMOUNT_PAGE_AFTER_S="0", TELEGRAM_ENV=str(empty_env))
    assert r.returncode == 1
    assert "telegram credentials missing" in r.stdout
    assert w.state_lines(w.d2)[1] == "0"


def test_an_unusable_python_is_a_logged_send_failure(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    r = w.run(REMOUNT_PAGE_AFTER_S="0", REMOUNT_PYTHON=str(w.root / "no-such-python"))
    assert r.returncode == 1
    assert "is not executable" in r.stdout
    assert w.state_lines(w.d2)[1] == "0"


def test_a_pool_without_its_own_fstab_entry_does_nothing(w):
    w.use_fstab(pool_entry=False)
    r = w.run()  # nothing mounted anywhere
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    assert w.calls == []


def test_a_non_mergerfs_pool_only_targets_the_pool_itself(w):
    w.use_fstab(pool_fstype="ext4", pool_source="UUID=0000-pool")
    r = w.run()  # d1 and d2 are unmounted but are not this pool's branches
    assert r.returncode == 0, r.stdout
    assert w.mount_calls == [f"sudo -n mount {w.pool}"]


def test_a_branch_without_its_own_fstab_entry_is_left_alone(w):
    w.use_fstab(pool_source=f"{w.d1}:{w.d3}", branch_entries=[w.d1])
    w.mount(w.d1, w.pool)  # d3 is a plain directory, not a mountpoint fstab knows
    r = w.run()
    assert (r.returncode, r.stdout) == (0, "")
    assert w.calls == []


def test_a_glob_branch_is_skipped_and_logged_once(w):
    w.use_fstab(pool_source=f"{w.d1}:{w.d2}:{w.d1.parent}/gl*")
    w.mount(w.d1, w.d2, w.pool)
    r = w.run()
    assert r.returncode == 0
    assert "skipping branch" in r.stdout and "gl*" in r.stdout
    assert w.mount_calls == []
    r2 = w.run()
    assert (r2.returncode, r2.stdout) == (0, "")


def test_a_second_instance_exits_quietly_while_the_lock_is_held(w):
    w.run()  # creates the lock file under VAR_RUN
    w.unmount(w.d1, w.d2, w.pool)
    w.reset_calls()
    with open(w.root / "var" / "run" / "remount-media-disks.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = w.run()
    assert (r.returncode, r.stdout) == (0, "")
    assert w.calls == []


def test_mount_exiting_zero_without_mounting_is_an_incident_not_a_recovery(w):
    w.mount(w.d1, w.pool)
    w.noop_mount(w.d2)  # nofail + absent device: mount exits 0 and mounts nothing
    r = w.run()
    assert r.returncode == 1
    assert "mount exited 0 but nothing was mounted (device absent? nofail): mount:" in r.stdout
    assert f"{w.d2}: mounted" not in r.stdout
    assert "nothing was mounted" in w.state_lines(w.d2)[2]
    assert w.attempts == []  # under the threshold
    w.run(REMOUNT_PAGE_AFTER_S="0")
    w.run(REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1 and "nothing was mounted" in w.sent[0]
    assert not any("mounted again" in m for m in w.sent)
    assert w.state_lines(w.d2)[1] == "1"
    # the device comes back for real: only now is there a follow-up
    (w.fake / "noop" / _key(w.d2)).unlink()
    r = w.run()
    assert r.returncode == 0
    assert w.sent[1:] == [f"testhost: media disk {w.d2} is mounted again."]


def test_a_failing_emptiness_check_refuses_to_mount(w):
    w.mount(w.d1, w.pool)
    (w.fake / "find-fail").touch()
    r = w.run()
    assert r.returncode == 1
    assert w.mount_calls == []
    assert ("could not check that the mountpoint directory is empty: "
            "find: cannot read the directory") in r.stdout
    assert "could not check" in w.state_lines(w.d2)[2]
    (w.fake / "find-fail").unlink()
    assert w.run().returncode == 0  # a working check lets the mount through
    assert w.mount_calls == [f"sudo -n mount {w.d2}"]


def test_a_hung_mountpoint_probe_is_a_failure_and_never_followed_by_a_mount(w):
    w.mount(w.d1, w.pool)
    w.hang_probe(w.d2)
    r = w.run(REMOUNT_PROBE_TIMEOUT_S="1")
    assert r.returncode == 1
    assert w.calls == []  # neither the emptiness check nor a mount
    assert f"{w.d2}: mountpoint check timed out" in r.stdout
    assert w.state_lines(w.d2)[2] == "mountpoint check timed out"
    assert w.attempts == []
    w.run(REMOUNT_PROBE_TIMEOUT_S="1", REMOUNT_PAGE_AFTER_S="0")
    w.run(REMOUNT_PROBE_TIMEOUT_S="1", REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1 and "mountpoint check timed out" in w.sent[0]
    assert w.calls == []


@pytest.mark.parametrize("rc", [1, 2])
def test_a_failing_mountpoint_probe_is_an_unknown_state_never_followed_by_a_mount(w, rc):
    w.mount(w.d1, w.pool)
    w.fail_probe(w.d2, rc)  # not 32: the probe itself failed, so d2 may well be mounted
    r = w.run()
    assert r.returncode == 1
    assert w.calls == []  # neither the emptiness check nor a mount
    assert f"{w.d2}: mountpoint check failed (exited {rc})" in r.stdout
    assert "not mounted" not in r.stdout
    assert w.state_lines(w.d2)[2] == f"mountpoint check failed (exited {rc})"
    assert w.attempts == []  # under the threshold
    w.run(REMOUNT_PAGE_AFTER_S="0")
    w.run(REMOUNT_PAGE_AFTER_S="0")
    assert len(w.sent) == 1 and f"mountpoint check failed (exited {rc})" in w.sent[0]
    assert w.state_lines(w.d2)[1] == "1"
    assert w.calls == []
    # the probe works again and reports "not a mountpoint" (32): now the remount goes ahead
    w.heal_probe(w.d2)
    r = w.run()
    assert r.returncode == 0, r.stdout
    assert w.mount_calls == [f"sudo -n mount {w.d2}"]
    assert w.sent[1:] == [f"testhost: media disk {w.d2} is mounted again."]
    assert not w.state(w.d2).exists()


def test_the_inhibit_file_stops_everything_and_is_noticed_once(w):
    inhibit = w.root / "var" / "run" / "remount-media-disks.inhibit"
    inhibit.parent.mkdir(parents=True)
    inhibit.touch()
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    r = w.run(REMOUNT_PAGE_AFTER_S="0")
    assert r.returncode == 0
    assert len(r.stdout.splitlines()) == 1 and "inhibited" in r.stdout
    assert w.calls == [] and w.attempts == []
    assert not w.state(w.d2).exists()
    assert w.run(REMOUNT_PAGE_AFTER_S="0").stdout == ""  # noticed once, then quiet
    inhibit.unlink()
    w.heal(w.d2)
    r = w.run()
    assert r.returncode == 0
    assert w.mount_calls == [f"sudo -n mount {w.d2}"]  # back in action
    assert not (w.state_dir / "inhibited").exists()
    w.unmount(w.d2)
    inhibit.touch()
    assert "inhibited" in w.run().stdout  # a new inhibit is noticed again
    assert len(w.mount_calls) == 1


@pytest.mark.parametrize("columns", ["FSTYPE,SOURCE", "TARGET"])
def test_a_hung_fstab_lookup_for_media_root_ends_the_run_and_frees_the_lock(w, columns):
    # Only the two lookups that canonicalize MEDIA_ROOT can hang (the per-target check in
    # handle_target uses --nocanonicalize); every other findmnt call reaches the real one.
    shim = w.bin / "findmnt"
    shim.write_text(
        '#!/bin/bash\n'
        'prev=""\n'
        'for a in "$@"; do\n'
        '  [ "$prev" = -o ] && [ "$a" = "$HANG_COLUMNS" ] && exec sleep 60\n'
        '  prev=$a\n'
        'done\n'
        'exec /usr/bin/findmnt "$@"\n'
    )
    shim.chmod(0o755)
    start = time.monotonic()
    r = w.run(REMOUNT_FSTAB_TIMEOUT_S="1", HANG_COLUMNS=columns)
    assert time.monotonic() - start < 40
    assert r.returncode == 1
    assert [ln.split(" remount-media-disks: ", 1)[1] for ln in r.stdout.splitlines()] == [
        "fstab lookup for MEDIA_ROOT timed out"]
    assert w.calls == [] and w.attempts == []  # nothing else was done
    assert not w.state_dir.exists()
    # the lock is free (a leftover child would keep fd 9 and with it the lock)
    with open(w.root / "var" / "run" / "remount-media-disks.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    # the next cron run retries from scratch
    shim.unlink()
    r = w.run()
    assert r.returncode == 0, r.stdout
    assert w.mount_calls == [f"sudo -n mount {w.d1}", f"sudo -n mount {w.d2}",
                             f"sudo -n mount {w.pool}"]


def test_state_files_of_look_alike_paths_do_not_collide(w):
    a = w.d1.parent / "media_disk"
    b = w.d1.parent / "media" / "disk"
    a.mkdir()
    b.mkdir(parents=True)
    w.use_fstab(pool_source=f"{a}:{b}", branch_entries=[a, b])
    w.mount(w.pool)
    w.fail_mount(a, "mount: first")
    w.fail_mount(b, "mount: second")
    r = w.run()
    assert r.returncode == 1
    assert w.state(a) != w.state(b)
    assert "first" in w.state_lines(a)[2] and "second" in w.state_lines(b)[2]
    assert w.state_lines(a)[3] == str(a) and w.state_lines(b)[3] == str(b)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unwritable_state_dir_never_pages(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.state_dir.mkdir(parents=True)
    w.state_dir.chmod(0o500)
    try:
        for _ in range(2):
            r = w.run(REMOUNT_PAGE_AFTER_S="0")
            assert r.returncode == 1
            assert "could not write" in r.stdout
    finally:
        w.state_dir.chmod(0o700)
    assert w.attempts == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_delivered_page_that_cannot_be_recorded_is_logged_loudly(w):
    w.mount(w.d1, w.pool)
    w.fail_mount(w.d2)
    w.state_dir.mkdir(parents=True)
    (w.fake / "tg-lock-state").write_text(str(w.state_dir))  # the stub locks it after sending
    try:
        r = w.run(REMOUNT_PAGE_AFTER_S="0")
    finally:
        w.state_dir.chmod(0o700)
    assert len(w.sent) == 1
    assert "ALERT page delivered but not recorded" in r.stdout


def test_the_script_is_executable_and_free_of_host_specific_values():
    assert SCRIPT.read_text().startswith("#!/bin/bash\n")
    assert os.access(SCRIPT, os.X_OK)
    text = SCRIPT.read_text()
    assert "/mnt/" not in text  # the fstab, not this script, names the disks
    assert not {"\u2014", "\u2013"} & set(text)  # no em or en dashes


def test_cron_entry_runs_every_two_minutes_with_its_own_log():
    lines = [ln for ln in CRONTAB.read_text().splitlines()
             if "remount-media-disks.sh" in ln and not ln.startswith("#")]
    assert lines == ["*/2 * * * * $HOME/media-stack/ops/remount-media-disks.sh "
                     ">> $HOME/media-stack/var/log/remount-media-disks.log 2>&1"]
