"""Read-only inventory and guarded cache disposal on a lab node. Sent via stdin."""

import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
from pathlib import Path

CACHE = (
    ".cache/cuda",
    ".cache/warp",
    ".cache/triton",
    ".cache/inductor",
    ".cache/torchinductor",
    ".nv/ComputeCache",
)
EXCLUDE = {
    ".cache",
    ".nv",
    ".cancel",
    ".rsync-partial",
    ".ssh",
    ".netrc",
    ".env",
    ".git",
    ".swanlab",
    ".aws",
    "__pycache__",
}


def safe_cache_file(name):
    # Unknown content is retained, even if an application put it in a cache.
    return bool(
        re.fullmatch(r"[a-fA-F0-9]{16,128}(?:\.[0-9]+)?", name)
        or name.endswith(
            (
                ".cubin",
                ".ptx",
                ".fatbin",
                ".ttir",
                ".ttgir",
                ".llir",
                ".o",
                ".so",
                ".pyc",
                ".sass",
                ".hsaco",
                ".nvvm",
                ".ltoir",
            )
        )
    )


def check_stopped(tid, run):
    def docker(*args):
        return subprocess.check_output(["docker", *args], text=True, timeout=15).strip()

    name = "lab-job-" + tid
    ids = docker("ps", "-aq", "--filter", "name=^/" + name + "$").splitlines()
    if ids:
        if len(ids) != 1:
            raise RuntimeError("ambiguous container")
        fmt = '{{.State.Status}} {{index .Config.Labels "io.lab-platform.task"}} {{index .Config.Labels "io.lab-platform.owner"}}'
        if docker("inspect", "--format", fmt, ids[0]) != f"exited {tid} {os.getuid()}":
            raise RuntimeError("container not confirmed stopped and owned")
    # Also reject other running containers mounting this output.
    running = docker("ps", "-q").splitlines()
    if running:
        for row in docker(
            "inspect", "--format", "{{json .Mounts}}", *running
        ).splitlines():
            for m in json.loads(row):
                if m.get("Source"):
                    src = Path(m["Source"]).resolve()
                    if src == run or src in run.parents or run in src.parents:
                        raise RuntimeError("active mount")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or proc.name == str(os.getpid()):
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            for fd in (proc / "fd").iterdir():
                try:
                    if os.readlink(fd).startswith(str(run) + "/"):
                        raise RuntimeError("open task file")
                except FileNotFoundError:
                    continue
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


def inventory(run):
    files = {}

    def fail(exc):
        raise exc

    for root, dirs, names in os.walk(run, onerror=fail):
        dirs[:] = [
            n for n in dirs if n not in EXCLUDE and not (Path(root) / n).is_symlink()
        ]
        for name in names:
            if (
                name in EXCLUDE
                or name.startswith(".env.")
                or name in ("credentials.json", "id_rsa", "id_ed25519")
                or name.endswith((".partial", ".tmp", ".key", ".pem"))
            ):
                continue
            p = Path(root) / name
            st = p.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                files[str(p.relative_to(run))] = [st.st_size, st.st_mtime_ns, st.st_ino]
    return files


def unlink_idle(fd, name, expected):
    # /proc can hide unrelated processes. A Linux write lease also excludes
    # readers and writers invisible to this process. Unsupported FS: retain.
    if not hasattr(fcntl, "F_SETLEASE"):
        return False
    try:
        handle = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
    except OSError:
        return False
    try:
        if not os.path.samestat(os.fstat(handle), expected):
            return False
        try:
            fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_WRLCK)
        except OSError:
            return False
        now = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if now.st_nlink != 1 or not os.path.samestat(now, expected):
            return False
        os.unlink(name, dir_fd=fd)
        return True
    finally:
        os.close(handle)


def clean(run, apply):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    result = {}

    def walk(fd, stats):
        for name in os.listdir(fd):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if st.st_uid != os.getuid() or st.st_dev != device:
                stats["skipped"] += 1
            elif stat.S_ISDIR(st.st_mode):
                child = os.open(name, flags, dir_fd=fd)
                try:
                    walk(child, stats)
                finally:
                    os.close(child)
            elif (
                stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and safe_cache_file(name)
            ):
                if apply and not unlink_idle(fd, name, st):
                    stats["skipped"] += 1
                    continue
                stats["files"] += 1
                stats["bytes"] += st.st_blocks * 512
            else:
                stats["skipped"] += 1

    device = run.stat().st_dev
    for rel in CACHE:
        fd = os.open(run, flags)
        stats = result[rel] = {"files": 0, "bytes": 0, "skipped": 0}
        try:
            for component in rel.split("/"):
                child = os.open(component, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                st = os.fstat(fd)
                if st.st_uid != os.getuid() or st.st_dev != device:
                    raise RuntimeError("unexpected cache owner/device")
            walk(fd, stats)
        except FileNotFoundError:
            stats["missing"] = True
        finally:
            os.close(fd)
    return result


def main(req):
    root, tid, action = Path(req["root"]), req["id"], req["action"]
    run = root / "runs" / tid
    if (
        not re.fullmatch("[0-9a-f]{32}", tid)
        or run.resolve() != run
        or not run.is_dir()
    ):
        raise ValueError("missing or unsafe task directory")
    if run.stat().st_uid != os.getuid() or run.stat().st_dev != root.stat().st_dev:
        raise ValueError("unexpected task owner/device")
    if action == "inventory":
        return inventory(run)
    if action == "preview":
        return clean(run, False)
    if action not in ("final", "clean") or (root / "locks").resolve() != root / "locks":
        raise ValueError("invalid action or lock directory")
    with os.fdopen(
        os.open(root / "locks" / (tid + ".lock"), os.O_RDWR | os.O_NOFOLLOW), "r+"
    ) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_stopped(tid, run)
        files = inventory(run)
        if action == "final":
            return files
        if not files or files != req.get("verified"):
            raise RuntimeError("verified output inventory missing or changed")
        return clean(run, True)


if __name__ == "__main__":
    signal.signal(signal.SIGIO, signal.SIG_IGN)
    print(json.dumps(main(json.load(sys.stdin))))
