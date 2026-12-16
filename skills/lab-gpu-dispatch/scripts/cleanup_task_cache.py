"""Preview one task on lab35. Applying requires a task_sync receipt."""

import argparse
import json
from pathlib import Path

from pool_status import TERMINAL
from task_sync import Task, cleanup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("id")
    parser.add_argument("--host", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--receipt", type=Path)
    args = parser.parse_args()
    task = Task(args.host, args.id)
    if task.status() not in TERMINAL:
        parser.error("task not terminal")
    if args.apply and not args.receipt:
        parser.error("supply verified.json from task_sync")
    result = cleanup(task, args.receipt) if args.apply else task.node("preview")
    print(json.dumps({"id": args.id, "applied": args.apply, "directories": result}))


if __name__ == "__main__":
    main()
