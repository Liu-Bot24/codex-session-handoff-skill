"""Review user decisions without copying transcript text to disk."""
from datetime import datetime
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from handoff_history import local_messages


RULES = {
    "correction": r"我(?:之前|刚才|原来|早就|已经).{0,22}(?:说|提|强调|让|告诉)|不是让|你又|反复说|重新强调|搞错|理解错|说过|我指的是|你记住|我让你|纠正|i already (?:said|told)|i meant",
    "boundary": r"不要再|不要动|别动|不要一起|只做|只改|只处理|仅修改|不能只|不能仅|不能用|绝不|必须|严禁|不允许|一律|只允许|只保留|只用于|不能把|除非|do not (?:touch|delete)|must not|never ",
    "exception": r"例外|特殊情况|哪怕|即使|不代表|同样.{0,16}不同|相同.{0,24}(?:不同|不一样)|同一.{0,24}(?:不同|不一样|多个)|不一定|有些.{0,22}有些|except(?:ion)?\b|even if",
    "expiry": r"(?:只|仅)(?:在|限于|针对)?(?:这|本|当|此|该)(?:个)?(?:次|轮|一轮|阶段|会话)|单次|(?:用完|结束|完成)(?:后|就).{0,10}(?:清|移除|删除|撤销|失效)|仅限|只限|仅这|就这一次|仅本次|仅当次|只在这|只针对|这一次|临时用|作废|不再适用|以后都|今后|下次再|this time only|from now on",
    "evidence": r"(?:原来|原有|上次|那几|这几|之前|对照|按照|参考).{0,16}(?:标准|规范|样例|基准|方案)|(?:比如说|以.{1,18}为准)|(?:之前|上次|以前|已经|此前|之前的).{0,32}(?:调研|调查|审计|研究|实测|验证|报告|结论|参考)|(?:参考|调查|研究).{0,20}(?:项目|结果|文件|文档)|prior (?:research|report)",
    "approval": (
        r"(?:审(?:核|阅|查|过|完)?|看过|看完|过目|确认|批准|同意|点头|验收|签字)"
        r"(?:通过|好|完|过|了)?(?:以|之)?(?:后|前)?[，, ]?(?:我|你)?(?:再|才|方可)"
        r"|(?:等|待|需要|须|未经|(?<!已)经)(?:我|用户|客户|负责人)?(?:先)?(?:审核|审阅|确认|批准|同意|验收|过目|允许|看完)"
        r"|(?:我|用户|客户|负责人).{0,4}(?:确认|批准|同意|审核|授权)(?:之|以)?前"
        r"|先.{0,12}?给我看|(?:先|重新)问(?:过)?我|(?:事先|先)征得.{0,5}(?:同意|许可)"
        r"|(?:wait for|pending|subject to|requires?|until|without|after|before) (?:my |user |your )?"
        r"(?:approval|confirmation|review|sign.off|permission|(?:I |me to )(?:review|approve|confirm))\b"
        r"|(?:show|send) (?:it |this )?(?:to )?me first|ask me first"
    ),
    "stop": r"(?:不用|无须|无需|不需要)(?:再|你|继续|做|执行|处理)|(?:撤销|撤回|收回)(?:.{0,8})(?:权限|授权|许可)|先不(?:做|执行|处理|动)|cancel (?:this|it)|\bstop (?:now|working|here)\b|以后再说|先停|暂停|停一下|停下来|就到这里|先搁置|先放一放|先把.{1,10}放着|暂时不要|到此为止|不要继续|停止(?:执行|操作|工作|处理|任务|运行|[。！!，,]|$)|取消任务|先别|hold off",
}
PATTERNS = {k: re.compile(v, re.I) for k, v in RULES.items()}
GENERATED = re.compile(r"^\s*(?:<(?:heartbeat|codex_delegation|environment_context|subagent_notification|turn_aborted|permissions|automated_message|automation_reminder)\b|# AGENTS\.md instructions|Automation:)", re.I)
PLACEHOLDER = re.compile(r"(?im)^\s*(?:[-*]\s*(?:\[[ x]\]\s*)?|\|\s*)?TODO(?:\s*$|\s*[:：|])")


TRIGGER_ONLY = re.compile(
    r"(?i)^(?:请|帮我|麻烦|现在|给我|用|使用|\s|\$|session-handoff|为|做|创建|生成|准备|"
    r"这个|当前|的|会话|交接|快照|文档|迁移|提示词|一下|session|[，。,.！!]|"
    r"please|create|make|a|handoff|snapshot|this|for)+$"
)


def user_messages(session_id, external, agent):
    if external:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        if not isinstance(data, list):
            raise ValueError("expected a JSON array of user turns")
        return "stdin", data, {}
    if agent == "manual":
        return "manual: use available conversation", [], {}
    if agent != "codex" or not session_id:
        return "manual: no Codex session id", [], {}
    home = Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser().resolve()
    info, rows = local_messages(home, session_id)
    return "local", rows, info


def collect(session_id, external, agent, known):
    origin, messages, history = user_messages(session_id, external, agent)
    candidates, resumptions, turns = [], set(), set()
    stamps, intents, locators = [], [], {}
    digest = hashlib.sha256()
    last_intent = 0
    previous = 0
    for row in messages:
        turn, text = row["turn"], row["text"]
        if type(turn) is not int or turn <= previous or not isinstance(text, str):
            raise ValueError("user turns require increasing positive turn numbers and text")
        previous = turn
        # Host UI context can precede a real request or a structured answer.
        text = re.sub(r'(?s)<([\w.-]+)\b[^>]*\bsource="ambient-ui-state"[^>]*>.*?</\1>', "", text).strip()
        if GENERATED.match(text) and not text.startswith("# AGENTS.md instructions"):
            continue
        if "# My request:" in text:
            text = text.rsplit("# My request:", 1)[1]
        if text.strip().startswith("<send_user_message_question_reply>"):
            try:
                payload = json.loads(text.split(">", 1)[1].split("</send_user_message_question_reply>", 1)[0])
                text = "\n".join(a["answer"] for a in payload)
            except (KeyError, TypeError, ValueError):
                continue
        if GENERATED.match(text):
            continue
        text = re.sub(r"(?s)\x60\x60\x60.*?\x60\x60\x60|<[^>]+_context>.*?</[^>]+_context>", "", text).strip()
        if not text:
            continue
        turns.add(turn)
        locators[turn] = row["source"] if origin == "local" else f"input:{turn}"
        digest.update(json.dumps([turn, text], ensure_ascii=False).encode())
        if isinstance(row.get("timestamp"), str):
            try:
                stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                stamps.append(stamp.isoformat())
            except ValueError:
                pass
        if re.search(r"接手|接管|恢复|交接|resume|pick up", text, re.I):
            resumptions.update(k for k in known if k and k in text)
        intent = re.sub(r"\[\$?session-handoff\]\([^)]+\)", "session-handoff", text, flags=re.I).strip()
        trigger = re.search(r"(?i)交接|迁移会话|handoff", intent) and TRIGGER_ONLY.fullmatch(intent)
        if trigger:
            continue
        # A release can itself mention a former restriction. Keep other clauses intact.
        control = re.sub(r"(?:不用|无需|不必|不需要|没有必要)(?:再)?等我(?:审核|确认|批准|同意|看完)", "", text)
        control = re.sub(r"(?:从来)?(?:没有|没)说(?:过)?(?:让你)?暂停|(?:不要|不用|不需要)(?:我|你)?暂停|(?:已经|曾经)叫停过", "", control)
        tags = [tag for tag, pat in PATTERNS.items() if pat.search(text)]
        for tag in ("stop", "approval"):
            if tag not in tags:
                continue
            clauses = re.findall(r"[^。！？!?\n]+[。！？!?]*", control)
            if not any(PATTERNS[tag].search(c)
                       and (not re.search(r"(?:吗|么|[?？])[。！？!?\s]*$", c)
                            or PATTERNS[tag].search(re.split(r"[，,]", c)[0])
                            and re.search(r"[，,]\s*(?:你明白|你知道|现在|目前|接下来|已经)", c))
                       for c in clauses):
                tags.remove(tag)
        if not re.fullmatch(r"(?i)(?:好的?|明白|行|谢谢|ok|yes|thanks)[。！!. ]*", text):
            last_intent = turn
            if not re.search(r"(?:吗|么|[?？])[。！？!?\s]*$", text):
                intents.append(turn)
        if tags:
            candidates.append(dict(turn=turn, tags=tags, decision="", note=""))
    if last_intent:
        if candidates and candidates[-1]["turn"] == last_intent:
            candidates[-1]["tags"].append("latest")
        else:
            candidates.append(dict(turn=last_intent, tags=["latest"], decision="", note=""))
    for candidate in candidates:
        candidate["source"] = locators[candidate["turn"]]
    return dict(origin=origin, history=history, decisions_at=intents, fingerprint=digest.hexdigest(),
                coverage="partial", first_at=stamps[0] if stamps else None,
                last_at=stamps[-1] if stamps else None, timestamp_count=len(stamps),
                reviewed_count=len(turns), last_turn=max(turns, default=0),
                referenced_ids=sorted(resumptions), candidates=candidates, coverage_note="",
                state="", next_action="", scope="", verification="", lineage_note="")


# Carry source locations, not prior document contents, into the draft.
FILE_NAME = re.compile(r"(?<![a-z0-9_.-])((?:[a-z0-9_][a-z0-9_.-]*|[\w][\w.-]*)\.(?:md|pdf|docx|xlsx|pptx))(?![a-z0-9_-]|\.[a-z0-9])", re.I)
INTERNAL = {"brief.md", "ledger.md", "start_here.md", "handoff.md", "verification.md",
            "access.md", "secret-decisions.md", "next-session-prompt.md", "resume-v2.md"}


def file_keys(text):
    for match in FILE_NAME.finditer(text):
        name = match[1]
        # Bare Latin names can follow CJK prose with no separating space.
        latin = re.search(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*\.[a-zA-Z0-9]+$", name)
        if latin and latin.start() and (latin[0].casefold() in INTERNAL
                or re.match(r"(?:\d{4,}[-_]|[A-Z]{4,})", latin[0])
                or name[:latin.start()].endswith(("见", "读", "查", "看", "阅", "参考", "详", "照", "为", "用"))):
            name = latin[0]
        name = name.casefold()
        if name not in INTERNAL:
            yield hashlib.sha256(name.encode()).hexdigest()


def source_references(folder, source):
    seen = set()
    for doc in ("brief.md", "handoff.md", "verification.md", "ledger.md"):
        lines = (folder / doc).read_text(encoding="utf-8-sig").splitlines()
        for line, text in enumerate(lines, 1):
            for pos, key in enumerate(file_keys(text), 1):
                if key not in seen:
                    yield dict(source=source, at=f"{doc}:{line}", position=pos, key=key)
                    seen.add(key)


def verify_references(review, present):
    for ref in review.get("references", []):
        if ref["key"] in present:
            continue
        if ref.get("decision") not in ("retired", "unverified") or not filled(ref.get("note")):
            raise ValueError(f"check source {ref['source']} at {ref['at']} item {ref['position']}: "
                             "cite the document or explain why retired/unverified")


def review_key(review):
    fixed = {key: review[key] for key in ("origin", "reviewed_count", "last_turn", "referenced_ids", "coverage", "first_at", "last_at", "timestamp_count")}
    if "fingerprint" in review:
        for key in ("history", "decisions_at", "fingerprint"):
            fixed[key] = review[key]
        fixed["sources"] = [r["source"] for r in review["candidates"]]
    if "references" in review:
        fixed["references"] = [(r["source"], r["at"], r["position"], r["key"]) for r in review["references"]]
    fixed["items"] = [(r["turn"], r["tags"]) for r in review["candidates"]]
    return hashlib.sha256(json.dumps(fixed, sort_keys=True).encode()).hexdigest()


def filled(value):
    return isinstance(value, str) and value.strip().lower() not in {"", "todo", "-", "...", "待填", "tbd"}


def validate_hold(item, review):
    turn = item["turn"]
    effect = item.get("effect", "hold")
    decision = item["decision"]
    if decision == "superseded":
        later = item.get("resolved_by")
        if type(later) is not int or later <= turn or later not in review["decisions_at"]:
            raise ValueError(f"turn {turn}: cite the later user instruction in resolved_by")
    elif decision == "irrelevant":
        if effect != "misread":
            raise ValueError(f"turn {turn}: explain the false positive or mark its scope")
    elif effect == "scoped":
        if not filled(item.get("limited_to")):
            raise ValueError(f"turn {turn}: specify which subtask is on hold in limited_to")
    elif effect != "hold" or review["state"] not in ("waiting", "stopped"):
        raise ValueError(f"turn {turn}: unresolved stop or approval conflicts with task state")
    elif "stop" in item["tags"] and review["state"] != "stopped":
        raise ValueError(f"turn {turn}: keep the stop in force or document its scope")


def validate_review(review, key):
    if review_key(review) != key:
        raise ValueError("review scope or candidates changed")
    if review["state"] not in ("ongoing", "waiting", "stopped", "complete"):
        raise ValueError("set review state")
    for field in ("scope", "verification", "next_action", "lineage_note"):
        if not filled(review.get(field)):
            raise ValueError("review missing " + field)
    gaps = set(review.get("history", {}).get("issues", [])) - {"index_supplemented"}
    if (gaps or not review["reviewed_count"]) and not filled(review.get("coverage_note")):
        raise ValueError("document manual coverage and missing sources in coverage_note")
    notes = set()
    decided = set()
    for item in review["candidates"]:
        protected = "fingerprint" in review and {"approval", "stop"}.intersection(item["tags"])
        if protected:
            if item.get("same_as") is not None:
                raise ValueError("review stops and approvals individually")
            validate_hold(item, review)
        if not protected and item.get("decision") == "irrelevant" and item.get("same_as") is None:
            continue
        if item.get("same_as") is not None:
            if (item["same_as"] not in decided or item.get("note") or item.get("decision")):
                raise ValueError("same_as requires an earlier standalone decision and empty note/decision")
            continue
        note = item.get("note")
        if (item.get("decision") not in ("keep", "temporary", "superseded", "irrelevant")
                or not filled(note) or len(note.strip()) < 6 or note.strip() in notes):
            raise ValueError(f"missing distinct review decision or evidence for turn {item['turn']}")
        notes.add(note.strip())
        decided.add(item["turn"])


def inspect_files(folder, manifest):
    present = set()
    for name in ("START_HERE", "handoff", "brief", "ledger", "access", "secret-decisions", "verification"):
        text = (folder / (name + ".md")).read_text(encoding="utf-8-sig")
        if name in ("brief", "ledger", "verification", "handoff"):
            present.update(file_keys(text))
        if not text.strip() or PLACEHOLDER.search(text):
            raise ValueError("empty or unfinished: " + name + ".md")
    if manifest["schema_version"] == 2:
        review = json.loads((folder / "review.json").read_text(encoding="utf-8-sig"))
        validate_review(review, manifest["review_key"])
        verify_references(review, present)
        return review
    elif manifest["schema_version"] != 1:
        raise ValueError("unsupported manifest schema")
