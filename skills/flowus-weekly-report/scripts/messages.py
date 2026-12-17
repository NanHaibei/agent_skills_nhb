"""Emit dated visible messages as private JSONL. Python 3.10+, standard library."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timezone
from collections import Counter
from contextlib import closing


def date(value):
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("include timezone")
    return instant


def json_messages(path, source):
    with path.open() as stream:
        for line in stream:
            try:
                obj = json.loads(line)
                kind = obj.get("type")
                if source == "codex":
                    msg = obj.get("payload", {})
                    if kind != "response_item" or msg.get("type") != "message":
                        continue
                    role = msg.get("role")
                elif source == "copilot":
                    if kind not in ("user.message", "assistant.message"):
                        continue
                    msg, role = obj["data"], kind.split(".")[0]
                else:
                    msg, role = obj.get("message", {}), kind
                if role not in ("user", "assistant"):
                    continue
                body = msg.get("content", "")
                if isinstance(body, list):
                    body = "\n".join(item["text"] for item in body
                                     if item.get("type") in ("text", "input_text", "output_text"))
                if body and isinstance(body, str):
                    yield date(obj["timestamp"]), role, body
            except (ValueError, KeyError, TypeError, AttributeError):
                print("Skipped malformed event", path, file=sys.stderr)


def varint(blob, pos):
    result = 0
    for shift in range(0, 70, 7):
        byte = blob[pos]
        pos += 1
        result |= (byte & 127) << shift
        if byte < 128:
            return result, pos
    raise ValueError("invalid varint")


def fields(blob):
    pos = 0
    while pos < len(blob):
        tag, pos = varint(blob, pos)
        wire = tag % 8
        if wire == 0:
            value, pos = varint(blob, pos)
        else:
            if wire == 2:
                size, pos = varint(blob, pos)
            else:
                size = {1: 8, 5: 4}[wire]
            value = blob[pos:pos + size]
            pos += size
            if pos > len(blob):
                raise ValueError("truncated field")
        yield tag // 8, value


def antigravity(path):
    # Known SQLite layout only. Never infer message content from arbitrary blobs.
    wal = Path(str(path) + "-wal")
    option = "mode=ro" if wal.exists() and wal.stat().st_size else "immutable=1"
    with closing(sqlite3.connect(path.as_uri() + "?" + option, uri=True)) as db:
        for kind, meta, payload in db.execute(
                "SELECT step_type,metadata,step_payload FROM steps "
                "WHERE step_type IN (14,15) ORDER BY idx"):
            try:
                stamp = dict(fields(dict(fields(meta))[1]))
                instant = datetime.fromtimestamp(stamp[1], timezone.utc).replace(
                    microsecond=stamp.get(2, 0) // 1000)
                key, field, role = (19, 2, "user") if kind == 14 else (20, 1, "assistant")
                message = dict(fields(dict(fields(payload))[key]))
                if message.get(field):
                    yield instant, role, message[field].decode()
            except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
                print("Unsupported step", path, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=date)
    parser.add_argument("end", type=date)
    args = parser.parse_args()
    if args.start >= args.end:
        parser.error("require start < end")
    home = Path.home()
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    roots = [(codex / sub, "codex") for sub in ("sessions", "archived_sessions")]
    roots += [(home / ".copilot/session-state", "copilot"),
              (home / ".claude/projects", "claude")]
    roots.extend((p, "antigravity") for p in home.glob(".gemini/antigravity*/conversations"))
    for root, source in roots:
        if not root.is_dir():
            print("Absent or unavailable", root, file=sys.stderr)
            continue
        counts = Counter()
        pattern = {"antigravity": "*.db", "copilot": "events.jsonl"}.get(source, "*.jsonl")
        for path in sorted(root.rglob(pattern)):
            try:
                rows = antigravity(path) if source == "antigravity" else json_messages(path, source)
                for when, role, body in rows:
                    if args.start <= when < args.end:
                        counts[role] += 1
                        print(json.dumps([when.astimezone(args.start.tzinfo).isoformat(),
                                          source, str(path), role, body], ensure_ascii=False))
            except (OSError, sqlite3.Error, UnicodeError) as error:
                print("Unreadable", path, error, file=sys.stderr)
        print(root, dict(counts), file=sys.stderr)


if __name__ == "__main__":
    main()
