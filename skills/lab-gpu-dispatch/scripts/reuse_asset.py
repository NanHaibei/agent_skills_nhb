"""Prepare an immutable code or compiler seed asset. Preview unless --register."""

import argparse
import fcntl
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from pool_status import DEFAULT_PLATFORM
from task_sync import digest

PRIVATE = {
    ".git",
    ".env",
    ".netrc",
    ".ssh",
    ".swanlab",
    ".aws",
    ".runtime",
    ".deployment-private",
    ".venv",
    ".pytest_cache",
    "__pycache__",
    "node_modules",
    ".lab-ready",
    ".rsync-partial",
    "credentials.json",
    "secrets",
    "id_rsa",
    "id_ed25519",
}


def identify(src, scope):
    records = []
    for p in sorted(src.rglob("*")):
        if (
            p.is_symlink()
            or p.name in PRIVATE
            or p.name.startswith(".env.")
            or p.suffix in (".key", ".pem", ".pyc")
            or not (p.is_file() or p.is_dir())
        ):
            raise ValueError(
                "export a clean, standalone directory first: " + str(p.relative_to(src))
            )
        if p.is_file():
            records.append(
                (str(p.relative_to(src)), p.stat().st_mode & 0o777, digest(p))
            )
    if not records:
        raise ValueError("empty export")
    return hashlib.sha256(json.dumps([scope, records]).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--kind", choices=["code", "compiler"], required=True)
    parser.add_argument(
        "--scope", help="Exact GPU/driver/image/toolchain/code/flags fingerprint"
    )
    parser.add_argument("--register", action="store_true")
    a = parser.parse_args()
    src, store = a.source.resolve(), a.store.resolve()
    if not src.is_dir() or src == store or src in store.parents:
        parser.error("store must be outside the source")
    if a.kind == "compiler" and not a.scope:
        parser.error("compiler seeds require --scope")
    key = identify(src, a.scope)
    name = "shared-" + a.kind
    target = store / key
    print(
        json.dumps(
            {"asset_id": name + "--" + key[:40], "sha256": key, "source": str(target)}
        )
    )
    if not a.register:
        return
    roots = json.loads((DEFAULT_PLATFORM / "config.local.json").read_text())[
        "source_roots"
    ]
    if not any(Path(r).resolve() in target.parents for r in roots):
        parser.error("store outside allowed roots")
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (store / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=store) as tmp:
                ready = shutil.copytree(src, Path(tmp) / "ready", symlinks=True)
                if identify(ready, a.scope) != key:
                    raise RuntimeError("source changed")
                ready.rename(target)
        if target.is_symlink() or identify(target, a.scope) != key:
            raise RuntimeError("existing snapshot differs")
        subprocess.run(
            [DEFAULT_PLATFORM / ".venv/bin/lab", "asset-add", name, key[:40], target],
            check=True,
            timeout=600,
            stdout=subprocess.DEVNULL,
        )
        print("registered", name + "--" + key[:40])


if __name__ == "__main__":
    main()
