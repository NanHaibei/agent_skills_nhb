"""Run on lab35, in a project-managed service. One original run directory per task."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from pool_status import DEFAULT_PLATFORM, TERMINAL, Client

NODE = Path(__file__).with_name("task_node.py")
SSH = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=7",
    "-o",
    "IdentityAgent=none",
    "-o",
    "IdentitiesOnly=yes",
    "-o",
    "ServerAliveInterval=15",
]


class Task:
    def __init__(self, host, tid):
        if not re.fullmatch("[a-f0-9]{32}", tid):
            raise ValueError("invalid task ID")
        self.host, self.tid = host, tid
        self.cfg = json.loads((DEFAULT_PLATFORM / "config.local.json").read_text())[
            "hosts"
        ][host]
        self.source = Path(self.cfg["root"]) / "runs" / tid
        token = (DEFAULT_PLATFORM / ".runtime/token").read_text().strip()
        self.client = Client("http://127.0.0.1:18735", token, 15)
        self.ssh = (
            []
            if self.cfg.get("local")
            else SSH + ["-i", str(Path(self.cfg["identity_file"]).expanduser())]
        )

    def status(self):
        t = self.client.request("/tasks/" + self.tid)
        if t["id"] != self.tid or t["spec"]["host"] != self.host:
            raise ValueError("task or host mismatch")
        return t["state"]

    def node(self, action, verified=None):
        cmd = ["python3", "-c", NODE.read_text()]
        if self.ssh:
            cmd = self.ssh + [self.cfg["ssh"], shlex.join(cmd)]
        payload = {
            "root": self.cfg["root"],
            "id": self.tid,
            "action": action,
            "verified": verified,
        }
        return json.loads(
            subprocess.check_output(
                cmd, input=json.dumps(payload), text=True, timeout=300
            )
        )

    def transfer(self, dest, names, final, verify_only=False):
        if not names:
            return
        src = str(self.source) + "/"
        args = [
            "rsync",
            "-t",
            "--partial-dir=.rsync-partial",
            "--bwlimit=30000",
            "--protect-args",
            "--from0",
            "--files-from=-",
            "--timeout=120",
        ]
        if self.ssh:
            args += ["-e", shlex.join(self.ssh)]
            src = self.cfg["ssh"] + ":" + src
        if final:
            args += ["--checksum"]
        args += [src, str(dest) + "/"]
        data = b"".join(os.fsencode(n) + b"\0" for n in names)
        if not verify_only:
            subprocess.run(args, input=data, check=True, timeout=3600)
        if final and subprocess.check_output(
            args[:1] + ["-ni"] + args[1:], input=data, timeout=3600
        ):
            raise RuntimeError("final rsync checksum mismatch")


def atomic(path, data):
    import tempfile

    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def valid_paths(dest, files):
    for name in files:
        p = dest / name
        if (
            not p.is_relative_to(dest)
            or ".." in p.parts
            or Path(name).is_absolute()
            or p.resolve() != p
        ):
            raise ValueError("unsafe output path")


def digest(path):
    with path.open("rb") as f:
        h = hashlib.sha256()
        for chunk in iter(lambda: f.read(1024**2), b""):
            h.update(chunk)
        return h.hexdigest()


def sync(task, dest, ledger, previous, final):
    files = task.node("final" if final else "inventory")
    valid_paths(dest, files)
    if final and not files:
        raise RuntimeError("empty output, retain caches for diagnosis")
    names = [
        n
        for n, v in files.items()
        if final
        or previous.get(n) == v
        or n.endswith((".log", ".txt", ".jsonl", ".csv"))
    ]
    # Keep growing binary checkpoints away from readers until two samples agree.
    models = tuple(
        n
        for n in names
        if n.endswith((".pt", ".pth", ".ckpt", ".safetensors", ".onnx"))
    )
    if final:
        task.transfer(dest, names, True)
        if task.node("final") != files:
            raise RuntimeError("source changed during final sync")
        hashes = {n: digest(dest / n) for n in models}
        atomic(
            ledger / "verified.json",
            {
                "host": task.host,
                "id": task.tid,
                "dest": str(dest),
                "time": time.time(),
                "files": files,
                "sha256": hashes,
            },
        )
    else:
        task.transfer(dest, [n for n in names if n not in models], False)
        changed = [
            n
            for n in models
            if previous.get(n) == files[n]
            and (
                not (dest / n).exists()
                or (dest / n).stat().st_size != files[n][0]
                or int((dest / n).stat().st_mtime) != files[n][1] // 10**9
            )
        ]
        if changed:
            from tempfile import TemporaryDirectory

            with TemporaryDirectory(dir=dest, prefix=".sync-") as tmp:
                task.transfer(Path(tmp), changed, False)
                after = task.node("inventory")
                for n in changed:
                    if (
                        after.get(n) == files[n]
                        and (Path(tmp) / n).stat().st_size == files[n][0]
                    ):
                        (dest / n).parent.mkdir(parents=True, exist_ok=True)
                        os.replace(Path(tmp) / n, dest / n)
    return files


def cleanup(task, receipt, just_verified=False):
    data = json.loads(receipt.read_text())
    if (data["host"], data["id"]) != (
        task.host,
        task.tid,
    ) or task.status() not in TERMINAL:
        raise ValueError("wrong receipt or nonterminal state")
    dest = Path(data["dest"])
    if not dest.is_absolute() or dest.resolve() != dest or not data["files"]:
        raise ValueError("invalid receipt destination")
    valid_paths(dest, data["files"])
    for n, v in data["files"].items():
        if (dest / n).stat().st_size != v[0]:
            raise RuntimeError("incomplete destination")
    valid_paths(dest, data["sha256"])
    for n, h in data["sha256"].items():
        if digest(dest / n) != h:
            raise RuntimeError("model checksum mismatch")
    # Verify even same-length config/log changes when replaying an old receipt.
    if not just_verified:
        task.transfer(dest, list(data["files"]), True, verify_only=True)
    return task.node("clean", data["files"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id")
    parser.add_argument("--host", required=True)
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--max-hours", type=float, required=True)
    parser.add_argument("--cleanup", action="store_true")
    a = parser.parse_args()
    if not (
        a.interval > 0
        and 0 < a.max_hours < 1e6
        and a.dest.is_absolute()
        and a.ledger.is_absolute()
    ):
        parser.error("positive interval and runtime, absolute paths required")
    task = Task(a.host, a.id)
    task.status()
    dest = a.dest.resolve()
    ledger = a.ledger.resolve() / task.tid
    if (
        dest == Path("/")
        or dest == Path.home()
        or dest == ledger
        or dest in ledger.parents
        or ledger in dest.parents
        or (
            not task.ssh
            and (
                task.source == dest
                or dest in task.source.parents
                or task.source in dest.parents
            )
        )
    ):
        parser.error("use distinct task-specific directories")
    ledger.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)
    # Different tasks must not race on one output directory.
    target_lock = os.open(dest, os.O_DIRECTORY | os.O_RDONLY)
    fcntl.flock(target_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with (
        (ledger / "controller.lock").open("a") as lock,
        (ledger / "events.jsonl").open("a") as log,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = {}
        failures = 0
        end = time.monotonic() + a.max_hours * 3600
        while time.monotonic() < end:
            event = {
                "time": time.time(),
                "pid": os.getpid(),
                "id": task.tid,
                "host": task.host,
                "dest": str(dest),
            }
            try:
                state = event["state"] = task.status()
                if state in ("RUNNING", *TERMINAL):
                    previous = sync(task, dest, ledger, previous, state in TERMINAL)
                    event["last_sync"] = time.time()
                    if state in TERMINAL:
                        event["verified"] = True
                        if a.cleanup and state == "SUCCEEDED":
                            event["cleanup"] = cleanup(
                                task, ledger / "verified.json", just_verified=True
                            )
                        return
                failures = 0
            except (
                OSError,
                RuntimeError,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                failures += 1
                event["error"] = str(exc)[-600:]
                if failures >= 3 or event.get("verified"):
                    raise
            finally:
                print(json.dumps(event), file=log, flush=True)
            time.sleep(a.interval)
        raise TimeoutError("controller budget exhausted, task unchanged")


if __name__ == "__main__":
    main()
