"""Read user turns for one Codex thread. Do not persist conversation text."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import sqlite3


def query(path, sql, sid):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        yield from db.execute(sql, (sid,))


def message(item, stamp, locator):
    text = item.get("message")
    if not isinstance(text, str):
        text = "\n".join(p["text"] for p in item.get("content", [])
                         if isinstance(p, dict) and isinstance(p.get("text"), str)
                         and p.get("type") in ("text", "input_text"))
    return dict(id=item.get("id"), ms=stamp, text=text.strip(), source=locator)


def index_messages(home, sid):
    sql = ("SELECT item_json, created_at_ms FROM thread_items "
           "WHERE thread_id=? AND item_type='userMessage' ORDER BY rollout_ordinal")
    rows = query(home / "thread_history_1.sqlite", sql, sid)
    return [message(json.loads(raw), ts, f"index:{n}") for n, (raw, ts) in enumerate(rows, 1)]


def rollout_path(home, sid):
    # Resolve only local session files. The metadata inside must also match.
    roots = (home / "sessions", home / "archived_sessions")
    paths = []
    try:
        row = next(query(home / "state_5.sqlite", "SELECT rollout_path FROM threads WHERE id=?", sid), None)
    except sqlite3.Error:
        row = None
    if row and row[0]:
        raw = str(row[0]).removeprefix("\\\\?\\")
        if not Path(raw).is_absolute() or raw.startswith(("\\\\", "//")):
            raise ValueError("invalid rollout path")
        paths = [Path(raw), Path(raw + ".zst")]
    elif re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid):
        for root, prefix in zip(roots, ("*/*/*/", "")):
            paths.extend(root.glob(prefix + "rollout-*-" + sid + ".jsonl*"))
            paths.extend(root.glob(prefix + "rollout-*_" + sid + ".jsonl*"))
    matches = set()
    for path in paths:
        if not path.name.endswith((".jsonl", ".jsonl.zst")):
            continue
        target = path.resolve()
        if not any(root in target.parents for root in roots):
            raise ValueError("outside session storage")
        if target.is_file():
            matches.add(target)
    if len(matches) != 1:
        raise ValueError("missing or ambiguous rollout")
    return matches.pop()


@contextmanager
def open_log(path):
    with path.open("rb") as raw:
        if path.suffix != ".zst":
            yield raw
            return
        try:
            from compression import zstd
        except ImportError:
            import zstandard
            reader = zstandard.ZstdDecompressor().stream_reader(raw)
            errors = (zstandard.ZstdError,)
        else:
            reader = zstd.open(raw, "rb")
            errors = (zstd.ZstdError,)
        try:
            with io.BufferedReader(reader) as stream:
                yield stream
        except errors as exc:
            raise ValueError("invalid compressed rollout") from exc


def rollout_messages(path, sid, issues):
    events, legacy, fallback = [], [], []
    # Avoid parsing tool payloads or allocating unbounded image records.
    limit = 8 * 1024 * 1024
    with open_log(path) as stream:
        header = json.loads(stream.readline(limit))
        if header.get("type") != "session_meta" or header["payload"].get("id") != sid:
            raise ValueError("thread identity mismatch")
        line_no = 1
        while line := stream.readline(limit):
            line_no += 1
            head = line[:2048]
            relevant = b'"compacted"' not in head[:100] and any(
                key in head for key in (b'"session_meta"', b'"user_message"', b'"UserMessage"',
                                        b'"userMessage"', b'"user"'))
            if len(line) == limit and not line.endswith(b"\n"):
                if relevant:
                    issues.add("oversized_record")
                while line and not line.endswith(b"\n"):
                    line = stream.readline(limit)
                continue
            if not relevant:
                continue
            try:
                record = json.loads(line)
                kind, payload = record["type"], record["payload"]
                if kind == "session_meta":
                    if payload.get("id") != sid:
                        raise PermissionError("mixed threads")
                    continue
                item = payload.get("item", {})
                if kind == "event_msg" and payload.get("type") == "item_completed" and (
                        item.get("type", "").lower() == "usermessage"):
                    dest = events
                elif kind == "event_msg" and payload.get("type") == "user_message":
                    dest, item = legacy, payload
                elif kind == "response_item" and payload.get("role") == "user":
                    dest, item = fallback, payload
                else:
                    continue
                stamp = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                dest.append(message(item, round(stamp.timestamp() * 1000), f"rollout:{line_no}"))
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                issues.add("invalid_record")
    # Only use model-facing inputs as a last resort. They may also contain host messages.
    if not events and not legacy and fallback:
        issues.add("response_only")
        return fallback
    return events + legacy


def local_messages(home, sid):
    issues = set()
    try:
        indexed = index_messages(home, sid)
    except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError, OSError):
        indexed = []
    if not indexed:
        issues.add("index_unavailable")
    try:
        logged = rollout_messages(rollout_path(home, sid), sid, issues)
    except ImportError:
        issues.add("zstd_unavailable")
        logged = []
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError):
        logged = []
    if not logged:
        issues.add("rollout_unavailable")

    # Match stable IDs first. Older mirror events have no ID and can round by 1 ms.
    by_id, mirrors, rows = {}, {}, []
    for row in indexed + logged:
        stamp, text, key = row["ms"], row["text"], row["id"]
        if not isinstance(stamp, (int, float)):
            issues.add("missing_timestamp")
            stamp = row["ms"] = 0
        if key and key in by_id:
            if by_id[key]["text"] == text:
                continue
            issues.add("conflicting_item")
        if stamp and row["source"].startswith("rollout:"):
            if any((t, text) in mirrors and (not key or not mirrors[t, text])
                   for t in (stamp - 1, stamp, stamp + 1)):
                continue
        mirrors[stamp, text] = key
        if key:
            by_id[key] = row
        rows.append(row)
    if indexed and logged and len(rows) > len(indexed):
        issues.add("index_supplemented")
    if all(row["ms"] for row in rows):
        rows.sort(key=lambda row: row["ms"])
    for turn, row in enumerate(rows, 1):
        row["turn"] = turn
        if row["ms"]:
            row["timestamp"] = datetime.fromtimestamp(row["ms"] / 1000, timezone.utc).isoformat()
    info = dict(index=len(indexed), rollout=len(logged), merged=len(rows), issues=sorted(issues))
    return info, rows
