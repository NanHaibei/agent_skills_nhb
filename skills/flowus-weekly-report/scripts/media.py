"""Prepare FlowUs append bodies and verify saved block listings offline."""
import argparse
import json
from pathlib import Path

TYPES = {"image/png": "image", "image/jpeg": "image", "image/webp": "image",
         "video/mp4": "file"}


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def prepare(plan):
    groups = {}
    seen = set()
    if not isinstance(plan, list) or not plan:
        raise ValueError("Expected a nonempty list of selected media")
    for entry in plan:
        anchor = entry["after"]
        caption = entry["caption"].strip()
        upload = read(entry["upload"])
        data = upload["data"]
        if upload["ok"] is not True or not anchor or not caption:
            raise ValueError("Check upload, anchor and caption")
        file = {k: data[k] for k in ("oss_name", "size", "content_type")}
        if not file["oss_name"] or file["size"] <= 0 or file["oss_name"] in seen:
            raise ValueError("Missing or duplicate media")
        seen.add(file["oss_name"])
        kind = TYPES[file["content_type"]]
        payload = {"type": "file", "file": file,
                   "caption": [{"type": "text", "text": {"content": caption}}]}
        groups.setdefault(anchor, []).append({"type": kind, kind: payload})
    return groups


def verify(groups, pages):
    blocks = []
    for index, path in enumerate(pages):
        page = read(path)
        if page["ok"] is not True or page["data"]["has_more"] != (index < len(pages) - 1):
            raise ValueError("Incomplete block listing or incorrect page order")
        blocks.extend(page["data"]["results"])
    ids = [b["id"] for b in blocks]
    if len(ids) != len(set(ids)):
        raise ValueError("Repeated block page")
    counts = {}
    for block in blocks:
        key = block.get(block["type"], {}).get("file", {}).get("oss_name")
        if key:
            counts[key] = counts.get(key, 0) + 1
    for anchor, group in groups.items():
        start = ids.index(anchor) + 1
        for offset, item in enumerate(group):
            kind = item["type"]
            expected = item[kind]
            file = expected["file"]
            actual = blocks[start + offset]
            content = actual.get(kind, {})
            stored = content.get("file", {})
            caption = "".join(part.get("plain_text", "") for part in content.get("caption", []))
            if (actual["type"] != kind or actual.get("in_trash")
                    or counts.get(file["oss_name"]) != 1
                    or any(stored.get(k) != file[k] for k in ("oss_name", "size"))
                    or caption != expected["caption"][0]["text"]["content"]):
                raise ValueError(f"Check media {offset + 1} after {anchor}")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("plan")
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bodies", type=Path, help="New directory for request files")
    mode.add_argument("--verify", nargs="+", help="Ordered block children JSON responses")
    args = cli.parse_args()
    try:
        groups = prepare(read(args.plan))
        if args.bodies:
            args.bodies.mkdir(mode=0o700)
            for index, (anchor, children) in enumerate(groups.items(), 1):
                body = {"after": anchor, "children": children}
                (args.bodies / f"{index}.json").write_text(
                    json.dumps(body, ensure_ascii=False), encoding="utf-8")
        else:
            verify(groups, args.verify)
            print(f"Verified {sum(map(len, groups.values()))} media blocks")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OSError) as exc:
        cli.error(str(exc))


if __name__ == "__main__":
    main()
