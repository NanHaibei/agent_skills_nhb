"""Run with lab-platform's Python on lab35. No submission without --submit."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

import yaml
from pool_status import DEFAULT_PLATFORM, Client, active_tasks, parse_args, summarize
from task_sync import SSH, atomic


def check(client, spec, args, cfg):
    host = spec["host"]
    report = client.request("/hosts/" + host + "/refresh", refresh=True)
    options = parse_args(
        [
            "--workload",
            args.workload,
            "--disk-gib",
            str(args.disk_gib),
            "--cpus",
            str(spec.get("cpus", 2)),
            "--memory-gib",
            str(memory(spec.get("memory", "8g"))),
            "--min-free-mib",
            str(args.min_free_mib),
        ]
    )
    tasks, _ = active_tasks(client, options)
    pool = summarize([report], tasks, options, time.time())
    candidates = {
        str(alias): g["uuid"]
        for g in pool["candidates"]
        for alias in [g["index"], g["uuid"]]
    }
    chosen = [candidates.get(str(x)) for x in spec["gpus"]]
    if not chosen or None in chosen or len(set(chosen)) != len(chosen):
        raise RuntimeError(
            "GPU unavailable, duplicated, stale or over budget; inspect pool_status"
        )
    # Reject if Docker is unreachable or an actual platform container still owns a GPU.
    cmd = [
        "docker",
        "ps",
        "--filter",
        "label=io.lab-platform.task",
        "--format",
        '{{.Label "io.lab-platform.gpus"}}',
    ]
    if not cfg.get("local"):
        import shlex

        cmd = SSH + ["-i", cfg["identity_file"], cfg["ssh"], shlex.join(cmd)]
    for line in subprocess.check_output(cmd, timeout=20, text=True).splitlines():
        if set(json.loads(line)) & set(chosen):
            raise RuntimeError("live Docker reservation")
    return chosen


def memory(s):
    if not re.fullmatch("[1-9][0-9]*[mMgG]", s):
        raise ValueError("bad memory")
    return int(s[:-1]) / (1024 if s[-1].lower() == "m" else 1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("spec", type=Path)
    p.add_argument("--workload", choices=["eval", "train"], required=True)
    p.add_argument("--disk-gib", type=float, required=True)
    p.add_argument("--min-free-mib", type=float, required=True)
    p.add_argument(
        "--record", type=Path, help="New per-attempt journal, required for --submit"
    )
    p.add_argument("--submit", action="store_true")
    a = p.parse_args()
    spec = yaml.safe_load(a.spec.read_text())
    host = spec["host"]
    cfg = json.loads((DEFAULT_PLATFORM / "config.local.json").read_text())["hosts"][
        host
    ]
    if not re.search(r"@sha256:[0-9a-f]{64}$", spec["image"]) or a.disk_gib <= 0:
        p.error("pin the image digest and budget peak disk growth")
    if any(os.environ.get(k) for k in ("LAB_URL", "LAB_TOKEN", "LAB_TOKEN_FILE")):
        p.error("use the default local platform without CLI overrides")
    runtime = DEFAULT_PLATFORM / ".runtime"
    client = Client(
        "http://127.0.0.1:18735", (runtime / "token").read_text().strip(), 30
    )
    assets = set(spec.get("assets", []))

    # A per-host preparation lock applies only to cold submissions.
    def cold():
        if not assets:
            return set()
        return assets - {
            e["id"] for e in client.request("/hosts/" + host + "/cache") if e["ready"]
        }

    missing = cold()
    if not a.submit:
        print(
            json.dumps({"gpus": check(client, spec, a, cfg), "cold": sorted(missing)})
        )
        return
    if not a.record or not a.record.is_absolute():
        p.error("specify a new absolute --record")
    with (runtime / ("prepare-" + host + ".lock")).open("a") as lock:
        if missing:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            missing = cold()
            if missing:
                for t in active_tasks(client, parse_args([]))[0]:
                    if (
                        t["spec"]["host"] == host
                        and t["state"] in ("UNKNOWN", "PREPARING")
                        and missing.intersection(t["spec"].get("assets", []))
                    ):
                        raise RuntimeError("cold asset preparation in progress")
        chosen = check(client, spec, a, cfg)
        record = {
            "host": host,
            "gpus": chosen,
            "name": spec["name"],
            "time": time.time(),
            "state": "SUBMISSION_UNCONFIRMED",
        }
        with a.record.open("x") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        spec["gpus"] = chosen
        # Reuse the platform client, sending exactly the validated in-memory spec.
        import httpx

        with httpx.Client(trust_env=False, timeout=120) as local:
            result = local.post(
                client.url + "/api/tasks",
                json=spec,
                headers={"Authorization": "Bearer " + client.token},
            )
            result.raise_for_status()
            t = result.json()
        record.update(id=t["id"], state=t["state"])
        atomic(a.record, record)
        print(json.dumps(record), flush=True)
        # After submission the PREPARING record itself protects the next cold request.


if __name__ == "__main__":
    main()
