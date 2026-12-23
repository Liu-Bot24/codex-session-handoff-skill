import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_create_handoff import SCRIPT_PATH, complete, load_create_handoff_module


class Acceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "handoffs-home"
        self.env = dict(os.environ, CODEX_HOME=str(self.root), SESSION_HANDOFF_HOME=str(self.home))
        self.module = load_create_handoff_module()

    def run_cli(self, *args, turns=None, fails=False):
        cmd = [sys.executable, "-B", str(SCRIPT_PATH), "--json", "--project-root", str(self.root),
               "--session-id", "fixture", *args]
        if turns is not None:
            cmd += ["--review-input", "-"]
        r = subprocess.run(cmd, env=self.env, input=json.dumps(turns).encode(), capture_output=True)
        self.assertEqual(r.returncode, int(fails), r.stderr)
        return json.loads(r.stdout) if not fails else None

    def finish(self, result):
        from unittest.mock import patch
        with patch.dict(os.environ, self.env):
            return complete(self.module, result)

    def test_no_early_publish_or_index_regression(self):
        first = self.run_cli("--title", "done")
        self.assertFalse((self.home / "registry.jsonl").exists())
        self.finish(first)
        old = (self.home / "index.json").read_bytes()
        second = self.run_cli("--title", "new", "--parent-handoff-id", first["handoff_id"])
        folder = Path(second["handoff_dir"])
        self.assertFalse((folder / "next-session-prompt.md").exists())
        self.run_cli("--publish", str(folder), fails=True)
        self.assertEqual(old, (self.home / "index.json").read_bytes())
        self.finish(second)
        self.assertEqual(self.run_cli("--check", str(folder))["status"], "verified")
        self.run_cli("--publish", str(folder))
        self.assertEqual(len((self.home / "registry.jsonl").read_text().splitlines()), 2)

    def test_user_review(self):
        turns = [{"turn": i + 1, "text": s} for i, s in enumerate([
            "只在本轮使用。", "单次使用。", "<heartbeat>必须修改</heartbeat>",
            '<send_user_message_question_reply>[{"question":"必须继续","answer":"先停"}]</send_user_message_question_reply>',
            "好的",
        ])]
        d = self.run_cli(turns=turns)
        folder = Path(d["handoff_dir"])
        path = folder / "review.json"
        review = json.loads(path.read_text())
        self.assertNotIn(turns[0]["text"], path.read_text(encoding="utf8"))
        a,b,c = review["candidates"]
        self.assertIn("expiry", a["tags"])
        self.assertEqual(c["tags"], ["stop","latest"])
        self.assertEqual(c["turn"], 4)
        with self.assertRaises(ValueError):
            self.finish(d)
        review = json.loads(path.read_text(encoding="utf8"))
        a,b,c = review["candidates"]
        a.update(decision="temporary",note="limited to one operation")
        b.update(same_as=1)
        c.update(decision="keep",note="halt further steps")
        review.update(state="stopped",next_action="wait for new request")
        path.write_text(json.dumps(review), encoding="utf8")
        self.run_cli("--publish", str(folder))
        review["candidates"].pop()
        path.write_text(json.dumps(review), encoding="utf8")
        self.run_cli("--check", str(folder), fails=True)

    def test_local_projection_is_default_and_partial(self):
        path = self.root / "thread_history_1.sqlite"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE thread_items (thread_id,item_type,rollout_ordinal,item_json,created_at_ms)")
            for key in ("fixture", "other"):
                db.execute("INSERT INTO thread_items VALUES (?, 'userMessage', 1, ?, 1000)",
                           (key,json.dumps({"content":[{"type":"text","text":"I meant the alternate choice"}]})))
        db.close()
        before = path.read_bytes()
        self.assertEqual(self.run_cli("--title","manual","--manual-review")["reviewed_count"],0)
        d = self.run_cli("--title","local")
        self.assertEqual((d["reviewed_count"], d["coverage"]), (1,"partial"))
        self.assertIn("1970",d["first_at"])
        self.assertEqual(before,path.read_bytes())

    def test_sources_and_protocol_drift(self):
        a = self.run_cli("--title","source-a")
        self.finish(a)
        protocol = self.home / "protocol" / "NEW_SESSION_PROTOCOL.md"
        protocol.write_text("local edits",encoding="utf8")
        b = self.run_cli("--title","source-b","--refresh-protocol")
        self.assertEqual(protocol.read_text(), "local edits")
        self.assertTrue(b["protocol_drift"])
        self.finish(b)
        self.run_cli("--title","broken",turns=[dict(turn=1,text="resume "+a["handoff_id"])],fails=True)
        c = self.run_cli("--title","merged","--source-handoff-id",a["handoff_id"],
                         "--source-handoff-id", b["handoff_id"])
        self.assertIsNone(c["manifest"]["parent_handoff_id"])
        self.finish(c)
        self.run_cli("--title","bad","--source-handoff-id","absent",fails=True)

    def test_legacy_is_read_only(self):
        folder = self.root / "legacy"
        folder.mkdir()
        (folder / "manifest.json").write_text('{"schema_version":1}', encoding="utf8")
        for name in ["START_HERE",*self.module.DOCUMENTS]:
            (folder / (name+".md")).write_text("No pending TODO here.",encoding="utf8")
        self.assertEqual(self.run_cli("--check",str(folder))["status"], "legacy")
        self.run_cli("--publish",str(folder),fails=True)
        (folder / "ledger.md").write_text("- [ ] TODO")
        self.run_cli("--check",str(folder),fails=True)

    def test_review_distinguishes_question_trigger_and_intent(self):
        d = self.run_cli(turns=[
            {"turn": 1, "text": "只在本轮分享数据"},
            {"turn": 2, "text": "我不需要做任何操作，是吗？"},
            {"turn": 3, "text": "请用 $session-handoff 做交接。"},
        ])
        folder = Path(d["handoff_dir"])
        path = folder / "review.json"
        data = json.loads(path.read_text(encoding="utf8"))
        self.assertEqual(data["candidates"][-1]["turn"], 2)
        self.assertEqual(data["candidates"][-1]["tags"], ["latest"])
        for row in data["candidates"]:
            row.update(decision="irrelevant")
        path.write_text(json.dumps(data),encoding="utf8")
        self.finish(d)

    def test_question_and_instruction_in_separate_sentences(self):
        d = self.run_cli(turns=[
            {"turn": 1, "text": "我无需继续了，对吗？请说明当前进展。"},
            {"turn": 2, "text": "先停下。已经处理到哪了？"},
            {"turn": 3, "text": "[$session-handoff](skill://session-handoff)"},
        ])
        rows = json.loads((Path(d["handoff_dir"])/"review.json").read_text(encoding="utf8"))
        self.assertEqual([(c["turn"],c["tags"]) for c in rows["candidates"]], [(2, ["stop","latest"])])
