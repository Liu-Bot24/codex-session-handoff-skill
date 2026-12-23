#!/usr/bin/env python3
"""Prepare, verify or inspect a local AI session handoff."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from urllib.parse import urlsplit
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
from handoff_review import collect, inspect_files, review_key, source_references

REFERENCE_ROOT = SKILL_ROOT / "references"
DEFAULT_HOME = "~/.handoffs"
SESSION_ID_ENV_CANDIDATES = (
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CODEX_CONVERSATION_ID",
    "OPENAI_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "AI_SESSION_ID",
)


def run(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def slug(value: str, fallback: str, max_length: int = 48) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = re.sub(r"-{2,}", "-", value).strip("-._")
    return value[:max_length] or fallback


def short_hash(value: str, length: int = 12) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def get_session_id(cli_value: str | None) -> str | None:
    if cli_value:
        return cli_value.strip()
    for name in SESSION_ID_ENV_CANDIDATES:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return None


def find_git_root(project_root: Path) -> Path | None:
    code, out, _ = run(["git", "rev-parse", "--show-toplevel"], project_root)
    if code == 0 and out:
        return Path(out).resolve()
    return None


def git_value(args: list[str], cwd: Path) -> str | None:
    code, out, _ = run(["git", *args], cwd)
    if code == 0 and out:
        return out
    return None


def detect_profile(project_root: Path, explicit: str) -> str:
    if explicit != "auto":
        return explicit
    if find_git_root(project_root):
        return "code"
    markers = (
        "package.json",
        "pyproject.toml",
        "Cargo.toml",
        "go.mod",
        "Gemfile",
        "pom.xml",
        "build.gradle",
        "Makefile",
    )
    if any((project_root / marker).exists() for marker in markers):
        return "code"
    return "general"


def project_info(project_root: Path, title: str | None, profile: str) -> dict[str, Any]:
    git_root = find_git_root(project_root)
    if git_root:
        origin = git_value(["config", "--get", "remote.origin.url"], git_root)
        if origin and "://" in origin:
            parsed = urlsplit(origin)
            origin = f"{parsed.scheme}://{parsed.hostname}{parsed.path}"
        branch = git_value(["branch", "--show-current"], git_root)
        top = str(git_root)
        basis = "|".join(x for x in (origin, top) if x)
        fingerprint_kind = "git-remote" if origin else "git-local"
        fingerprint = short_hash(basis)
        short_name = slug(title or Path(top).name, "project")
        return {
            "profile": profile,
            "project_short_name": short_name,
            "project_fingerprint": fingerprint,
            "project_fingerprint_kind": fingerprint_kind,
            "source_root": str(project_root),
            "git_root": top,
            "git_remote_origin": origin,
            "git_branch": branch,
        }

    marker_names = []
    for marker in ("package.json", "pyproject.toml", "README.md", "AGENTS.md", ".env.example"):
        if (project_root / marker).exists():
            marker_names.append(marker)
    basis = "|".join([str(project_root), *marker_names, title or ""])
    short_name = slug(title or project_root.name, "work")
    return {
        "profile": profile,
        "project_short_name": short_name,
        "project_fingerprint": short_hash(basis),
        "project_fingerprint_kind": "local-markers",
        "source_root": str(project_root),
        "git_root": None,
        "git_remote_origin": None,
        "git_branch": None,
    }


def install_protocol(handoff_home: Path, refresh: bool = False) -> None:
    protocol_dst = handoff_home / "protocol"
    profiles_dst = protocol_dst / "profiles"
    protocol_dst.mkdir(parents=True, exist_ok=True)
    profiles_dst.mkdir(parents=True, exist_ok=True)

    for src in (REFERENCE_ROOT / "protocol").glob("*.md"):
        dst = protocol_dst / src.name
        if not dst.exists():
            shutil.copyfile(src, dst)
        elif refresh and src.read_bytes() != dst.read_bytes():
            proposal = dst.with_suffix(".proposed.md")
            if not proposal.exists():
                shutil.copyfile(src, proposal)
    for src in (REFERENCE_ROOT / "profiles").glob("*.md"):
        dst = profiles_dst / src.name
        if not dst.exists():
            shutil.copyfile(src, dst)
        elif refresh and src.read_bytes() != dst.read_bytes():
            proposal = dst.with_suffix(".proposed.md")
            if not proposal.exists():
                shutil.copyfile(src, proposal)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def int_value(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def find_registry_entry(rows: list[dict[str, Any]], handoff_id: str) -> dict[str, Any] | None:
    for row in reversed(rows):
        if row.get("handoff_id") == handoff_id:
            return row
    return None


def resolve_lineage(args: argparse.Namespace, handoff_home: Path, handoff_id: str) -> dict[str, Any]:
    registry_rows = read_jsonl(handoff_home / "registry.jsonl")
    explicit_lineage = getattr(args, "lineage_id", None)
    explicit_lineage = slug(explicit_lineage, "lineage", 64) if explicit_lineage else None
    parent_handoff_id = getattr(args, "parent_handoff_id", None) or None

    parent_entry = None
    if parent_handoff_id:
        parent_entry = find_registry_entry(registry_rows, parent_handoff_id)
        if parent_entry is None:
            raise ValueError(f"parent handoff id not found in registry: {parent_handoff_id}")
        if not parent_entry.get("lineage_id"):
            raise ValueError(f"parent handoff is missing lineage_id: {parent_handoff_id}")

    if parent_entry:
        parent_lineage = parent_entry.get("lineage_id") or parent_entry.get("handoff_id")
        if explicit_lineage and explicit_lineage != parent_lineage:
            raise ValueError(
                f"lineage id {explicit_lineage!r} does not match parent lineage {parent_lineage!r}"
            )
        return {
            "lineage_id": parent_lineage,
            "parent_handoff_id": parent_handoff_id,
            "sequence": int_value(parent_entry.get("sequence"), 1) + 1,
        }

    if explicit_lineage:
        previous = sorted(
            [
                (int_value(row.get("sequence"), 1), row.get("handoff_id"))
                for row in registry_rows
                if row.get("lineage_id") == explicit_lineage
            ],
            key=lambda item: item[0],
        )
        last_sequence = previous[-1][0] if previous else 0
        last_handoff_id = previous[-1][1] if previous else None
        return {
            "lineage_id": explicit_lineage,
            "parent_handoff_id": last_handoff_id,
            "sequence": last_sequence + 1,
        }

    return {
        "lineage_id": f"lin-{short_hash(handoff_id, 16)}",
        "parent_handoff_id": None,
        "sequence": 1,
    }


def sorted_lineage_rows(rows: list[dict[str, Any]], lineage_id: str) -> list[dict[str, Any]]:
    return sorted(
        [row for row in rows if row.get("lineage_id") == lineage_id],
        key=lambda row: (int_value(row.get("sequence"), 1), row.get("created_at") or ""),
    )


def update_index(handoff_home: Path) -> None:
    index_path = handoff_home / "index.json"
    rows = read_jsonl(handoff_home / "registry.jsonl")
    index: dict[str, Any] = {"schema_version": 1, "lineages": {}, "projects": {}}

    for row in rows:
        handoff_id = row.get("handoff_id")
        project_fingerprint = row.get("project_fingerprint")
        if not handoff_id or not project_fingerprint:
            continue
        lineage_id = row.get("lineage_id")
        if not lineage_id:
            continue
        sequence = int_value(row.get("sequence"), 1)
        lineage_rows = sorted_lineage_rows(rows, lineage_id)
        index["lineages"][lineage_id] = {
            "lineage_id": lineage_id,
            "latest_handoff_id": handoff_id,
            "latest_handoff_dir": row.get("handoff_dir"),
            "handoff_ids": [lineage_row["handoff_id"] for lineage_row in lineage_rows if lineage_row.get("handoff_id")],
            "parent_handoff_id": row.get("parent_handoff_id"),
            "sequence": sequence,
            "project_fingerprint": project_fingerprint,
            "project_short_name": row.get("project_short_name"),
            "title": row.get("title"),
            "updated_at": row.get("created_at"),
        }

        project = index["projects"].setdefault(
            project_fingerprint,
            {
                "project_fingerprint": project_fingerprint,
                "project_short_name": row.get("project_short_name"),
                "lineage_ids": [],
            },
        )
        if lineage_id not in project["lineage_ids"]:
            project["lineage_ids"].append(lineage_id)
        project["latest_handoff_id"] = handoff_id
        project["latest_lineage_id"] = lineage_id
        project["updated_at"] = row.get("created_at")
        index["updated_at"] = row.get("created_at")

    atomic_write(index_path, json_dump(index))


def write_text(path: Path, text: str) -> None:
    path.write_text(text.rstrip() + "\n", encoding="utf-8")


def json_dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)


def template_start_here(manifest: dict[str, Any]) -> str:
    return f"""# Start Here

Handoff ID: {manifest["handoff_id"]}
Created at: {manifest["created_at"]}
Agent: {manifest["agent"]}
Profile: {manifest["profile"]}
Project: {manifest["project_short_name"]}
Source root at handoff: `{manifest["source_root"]}`
Lineage: `{manifest["lineage_id"]}`
Sequence: {manifest["sequence"]}
Parent handoff: `{manifest["parent_handoff_id"] or "none"}`

## Read Order

1. `{manifest["protocol_paths"]["new_session"]}`
2. `{manifest["protocol_paths"]["profile"]}`
3. `manifest.json`
4. `handoff.md`
5. `ledger.md`
6. `brief.md`
7. `access.md`
8. `secret-decisions.md`
9. verification.md
10. review.json — check scope, evidence, exceptions and state before acting.
11. resume-v2.md — supplement the home protocol. If in conflict, report the conflict.

Check status=verified in manifest.json. Match active constraints to the next action.
Continue this chain with --parent-handoff-id {manifest["handoff_id"]}

Follow the resume rules first. Check the current project and access before continuing.
"""


DOCUMENTS = {
    "handoff": "当前任务、已完成与待办、停止条件、在跑任务及其核验方式。",
    "brief": "长期目标、现行规则、用户纠正、例外与反例。注明来源、授权范围和失效条件。",
    "ledger": "关键决定及其理由、被取代的方案、跨会话依赖、研究或产物的位置和版本。",
    "access": "所需权限、安全入口及缺口。只记录引用。",
    "secret-decisions": "凭据处理决定和待确认项。只记录引用。",
    "verification": "检查时间、对象、结果和失效条件。写出判断达标的具体场景、原有样例或对照基准、尚未核实的差异。",
}


def template_prompt(manifest, handoff_dir, review):
    instruction = {
        "ongoing": "核对当前授权和已有进度，按有效范围继续。",
        "waiting": "等待条件满足。先核实解除条件的依据，条件未满足时只说明现状。",
        "stopped": "任务已叫停。只说明现状，收到新的明确指令后再恢复。",
        "complete": "任务已完成。说明结果，新的事项按新请求处理。",
    }[review["state"]]
    return f"""请从 {handoff_dir} 的 START_HERE.md 接手，依次阅读所列材料（含 {manifest["protocol_paths"]["profile"]}）。
核对 review.json 里的有效决定、受限子项和证据。历史授权只供追溯。{instruction}"""


def create_handoff(args: argparse.Namespace) -> dict[str, Any]:
    handoff_home = Path(os.environ.get("SESSION_HANDOFF_HOME", DEFAULT_HOME)).expanduser().resolve()
    handoff_home.mkdir(parents=True, exist_ok=True)
    try:
        handoff_home.chmod(0o700)
    except OSError:
        pass

    install_protocol(handoff_home, refresh=args.refresh_protocol)

    project_root = Path(args.project_root).expanduser().resolve()
    profile = detect_profile(project_root, args.profile)
    info = project_info(project_root, args.title, profile)
    session_id = get_session_id(args.session_id)
    session_short = slug(session_id or "", "none", 24) if session_id else f"anon{random.randint(0, 0xFFFFFF):06x}"
    agent = slug(args.agent, "agent", 24)
    now = dt.datetime.now().astimezone()
    timestamp = now.strftime("%Y%m%d-%H%M%S")
    project_part = slug(info["project_short_name"], "work", 40)
    handoff_id = f"{timestamp}-{agent}-{project_part}-{session_short}"
    lineage = resolve_lineage(args, handoff_home, handoff_id)
    handoff_dir = handoff_home / "handoffs" / now.strftime("%Y") / now.strftime("%m") / handoff_id
    registry = read_jsonl(handoff_home / "registry.jsonl")
    mode = "manual" if getattr(args, "manual_review", False) else agent
    review = collect(session_id, getattr(args, "review_input", None), mode,
                     [row.get("handoff_id") for row in registry])
    extra = getattr(args, "source_handoff_id", []) or []
    parent = lineage["parent_handoff_id"]
    sources = ([parent] if parent else []) + extra
    if len(set(sources)) != len(sources):
        raise ValueError("duplicate source or parent")
    reason = getattr(args, "independent_reason", None)
    if set(review["referenced_ids"]) - set(sources) and not (reason or "").strip():
        raise ValueError("resume references detected: specify parent, additional sources or --independent-reason")
    review["references"] = []
    for source in sources:
        folder = check_source(registry, source)
        review["references"].extend(source_references(folder, source))
    if handoff_dir.exists():
        raise FileExistsError(handoff_dir)
    handoff_dir.mkdir(parents=True, exist_ok=False)

    manifest: dict[str, Any] = {
        "schema_version": 2,
        "status": "draft",
        "review_key": review_key(review),
        "source_handoff_ids": extra,
        "independent_reason": reason,
        "handoff_id": handoff_id,
        "created_at": now.isoformat(timespec="seconds"),
        "agent": agent,
        "current_session_id": session_id,
        "source_session_id": session_id,
        "title": args.title,
        "profile": profile,
        "lineage_id": lineage["lineage_id"],
        "parent_handoff_id": lineage["parent_handoff_id"],
        "sequence": lineage["sequence"],
        "handoff_home": str(handoff_home),
        "handoff_dir": str(handoff_dir),
        "protocol_paths": {
            "new_session": str(handoff_home / "protocol" / "NEW_SESSION_PROTOCOL.md"),
            "secret_transfer": str(handoff_home / "protocol" / "SECRET_TRANSFER_PROTOCOL.md"),
            "profile": str(handoff_home / "protocol" / "profiles" / f"{profile}.md"),
        },
        "resume_policy": "Read resume rules, read this handoff, verify the current directory is the same project or task, then bind it as PROJECT_ROOT if it matches.",
        **info,
    }

    write_text(handoff_dir / "manifest.json", json_dump(manifest))
    write_text(handoff_dir / "START_HERE.md", template_start_here(manifest))
    for stem, hint in DOCUMENTS.items():
        write_text(handoff_dir / f"{stem}.md", f"# {stem}\n\nTODO: {hint}")
    write_text(handoff_dir / "review.json", json_dump(review))
    shutil.copyfile(REFERENCE_ROOT / "resume-v2.md", handoff_dir / "resume-v2.md")
    return dict(ok=True, status="draft", handoff_home=str(handoff_home),
                handoff_dir=str(handoff_dir), handoff_id=handoff_id, profile=profile,
                manifest=manifest, review_origin=review["origin"], reviewed_count=review["reviewed_count"],
                history=review["history"], coverage="partial", first_at=review["first_at"], last_at=review["last_at"],
                candidates=len(review["candidates"]), protocol_drift=protocol_drift(handoff_home))


def protocol_drift(home):
    result = []
    for src in REFERENCE_ROOT.glob("*/*.md"):
        target = home / "protocol" / ("profiles" if src.parent.name == "profiles" else "") / src.name
        if not target.is_file() or target.read_text(encoding="utf-8-sig").strip() != src.read_text(encoding="utf-8-sig").strip():
            result.append(str(target))
    return result


def atomic_write(path, text):
    staging = path.with_name(path.name + f".{os.getpid()}.tmp")
    write_text(staging, text)
    staging.replace(path)


@contextmanager
def publish_lock(home):
    # OS locks are released even if the publisher crashes.
    with (home / ".publish.lock").open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def check_source(rows, source):
    row = find_registry_entry(rows, source)
    if not row:
        raise ValueError("unknown source handoff")
    folder = Path(row["handoff_dir"])
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8-sig"))
    if manifest["handoff_id"] != source or manifest.get("status", "verified") != "verified":
        raise ValueError("source is not a verified snapshot")
    inspect_files(folder, manifest)
    return folder


def inspect_snapshot(folder, publish=False):
    folder = Path(folder).expanduser().resolve()
    path = folder / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    review = inspect_files(folder, manifest)
    if manifest["schema_version"] == 1:
        if publish:
            raise ValueError("legacy snapshots are read-only")
        return dict(ok=True, status="legacy", handoff_dir=str(folder))
    home = Path(manifest["handoff_home"]).resolve()
    hid = manifest["handoff_id"]
    if folder.name != hid or folder.parents[2] != home / "handoffs" or Path(manifest["handoff_dir"]).resolve() != folder:
        raise ValueError("unexpected handoff directory")
    if not (folder / "resume-v2.md").is_file():
        raise ValueError("missing resume supplement")
    if publish and home != Path(os.environ.get("SESSION_HANDOFF_HOME", DEFAULT_HOME)).expanduser().resolve():
        raise ValueError("set SESSION_HANDOFF_HOME to the draft's home")
    decision_key = hashlib.sha256(json_dump(review).encode()).hexdigest()
    if manifest.get("decision_key", decision_key) != decision_key:
        raise ValueError("review changed after publication: create a new draft")
    if not publish:
        if manifest["status"] != "verified" or not (folder / "next-session-prompt.md").is_file():
            raise ValueError("unpublished draft")
        if not find_registry_entry(read_jsonl(home / "registry.jsonl"), hid):
            raise ValueError("missing registry entry")
        if "decision_key" in manifest:
            prompt = (folder / "next-session-prompt.md").read_text(encoding="utf-8-sig")
            if prompt.strip() != template_prompt(manifest, folder, review).strip():
                raise ValueError("resume prompt no longer matches the verified state")
        return dict(ok=True, status="verified", handoff_dir=str(folder), protocol_drift=protocol_drift(home))

    if manifest["status"] == "draft" and review["origin"] == "local":
        current = collect(manifest["source_session_id"], None, "codex", [])
        if current["fingerprint"] != review["fingerprint"]:
            raise ValueError("user turns changed since draft: create a fresh draft and review new decisions")
    with publish_lock(home):
        registry = home / "registry.jsonl"
        rows = read_jsonl(registry)
        parent = manifest["parent_handoff_id"]
        for source in ([parent] if parent else []) + manifest["source_handoff_ids"]:
            check_source(rows, source)
        if not find_registry_entry(rows, hid):
            previous = sorted_lineage_rows(rows, manifest["lineage_id"])
            tip = previous[-1] if previous else {}
            if tip.get("handoff_id") != parent or int_value(tip.get("sequence"), 0) + 1 != manifest["sequence"]:
                raise ValueError("lineage advanced or parent mismatch: review the new tip before publishing")
            manifest["decision_key"] = decision_key
            manifest["status"] = "verified"
            atomic_write(path, json_dump(manifest))
            entry = {key: value for key, value in manifest.items()
                     if key not in ("git_remote_origin", "protocol_paths", "review_key", "decision_key", "independent_reason")}
            with registry.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        update_index(home)
        prompt = template_prompt(manifest, folder, review)
        atomic_write(folder / "next-session-prompt.md", prompt)
    return dict(ok=True, status="verified", handoff_dir=str(folder), handoff_id=hid,
                next_session_prompt=prompt, protocol_drift=protocol_drift(home))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--publish", metavar="DIR")
    action.add_argument("--check", metavar="DIR")
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--local-review", action="store_true", help="Read the current Codex thread (default with a Codex thread ID)")
    review.add_argument("--manual-review", action="store_true", help="Use only the manually reviewed conversation")
    review.add_argument("--review-input", choices=["-"], help="Read pre-handoff user turns from stdin")
    parser.add_argument("--source-handoff-id", action="append", default=[])
    parser.add_argument("--independent-reason")
    parser.add_argument("--agent", default="codex", help="Agent name for human-readable ids.")
    parser.add_argument("--project-root", default=os.getcwd(), help="Source project/work root.")
    parser.add_argument("--title", default=None, help="Short human-readable title.")
    parser.add_argument("--session-id", default=None, help="Stable host session id, if available.")
    parser.add_argument("--lineage-id", default=None, help="Existing lineage id for a continuing workstream.")
    parser.add_argument("--parent-handoff-id", default=None, help="Previous handoff id when continuing a chain.")
    parser.add_argument("--profile", choices=("auto", "code", "general"), default="auto")
    parser.add_argument("--refresh-protocol", action="store_true", help="Write proposals for changed protocols without overwriting local files.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON only.")
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        if args.publish or args.check:
            result = inspect_snapshot(args.publish or args.check, bool(args.publish))
        else:
            result = create_handoff(args)
    except FileExistsError as exc:
        print(f"error: handoff directory already exists: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(result["status"], result["handoff_dir"])
        if result.get("protocol_drift"):
            print("Local protocol differs from the bundled version. Review before merging.")
        if result["status"] == "draft":
            print("Partial review:", result["review_origin"], result["reviewed_count"], "messages", result["first_at"], result["last_at"])
            if result["history"]:
                print("History:", result["history"])
            print("Complete the files and review.json, then --publish DIR.")
        elif result.get("next_session_prompt"):
            print(result["next_session_prompt"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
