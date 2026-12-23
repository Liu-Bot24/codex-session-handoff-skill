import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_create_handoff import load_create_handoff_module


class SourceAndDecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.log = self.home / "sessions" / "one.jsonl"
        self.log.parent.mkdir()
        self.m = load_create_handoff_module()
        env = patch.dict(os.environ, CODEX_HOME=str(self.home), CODEX_THREAD_ID="one",
                         SESSION_HANDOFF_HOME=str(self.home / "drafts"))
        env.start()
        self.addCleanup(env.stop)
        self.db = sqlite3.connect(self.home / "thread_history_1.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE thread_items (thread_id,item_type,rollout_ordinal,item_json,created_at_ms)")
        state = sqlite3.connect(self.home / "state_5.sqlite")
        with state:
            state.execute("CREATE TABLE threads (id,rollout_path)")
            state.execute("INSERT INTO threads VALUES (?,?)", ("one", str(self.log)))
        state.close()

    @staticmethod
    def item(number, text):
        return {"type": "UserMessage", "id": str(number), "content": [{"type": "text", "text": text}]}

    def index(self, number, text):
        with self.db:
            self.db.execute("INSERT INTO thread_items VALUES (?, 'userMessage', ?, ?, ?)",
                            ("one", number, json.dumps(self.item(number, text)), 1000 * number))

    def log_messages(self, pairs, sid="one"):
        header = {"type": "session_meta", "payload": {"id": sid}}
        rows = [header]
        for n, text in pairs:
            rows.append(dict(type="event_msg", timestamp=f"1970-01-01T00:00:{n:02d}.000Z",
                             payload=dict(type="item_completed", item=self.item(n, text))))
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf8")

    def draft(self, *flags):
        args = self.m.parse_args(["--project-root", str(self.home), *flags])
        folder = Path(self.m.create_handoff(args)["handoff_dir"])
        for name in self.m.DOCUMENTS:
            (folder / (name + ".md")).write_text("Complete fixture", encoding="utf8")
        review = json.loads((folder / "review.json").read_text(encoding="utf8"))
        review.update(scope="Sample only", verification="Read records", next_action="Await review",
                      lineage_note="Standalone test", state="ongoing")
        return folder, review

    def publish(self, folder, review):
        (folder / "review.json").write_text(json.dumps(review), encoding="utf8")
        return self.m.inspect_snapshot(folder, True)

    def test_read_only_merge_keeps_order_and_real_repetitions(self):
        self.index(1, "请先给我看。")
        self.index(3, "再核对进度。")
        self.log_messages([(1, "请先给我看。"), (2, "请先给我看。"), (3, "再核对进度。"), (4, "做交接")])
        before = self.log.read_bytes()
        folder, data = self.draft()
        self.assertEqual(data["history"], dict(index=2, rollout=4, merged=4, issues=["index_supplemented"]))
        self.assertEqual([(r["turn"], r["source"]) for r in data["candidates"]],
                         [(1, "index:1"), (2, "rollout:3"), (3, "index:2")])
        self.assertNotIn("再核对进度", json.dumps(data, ensure_ascii=False))
        self.assertEqual(before, self.log.read_bytes())

    def test_compressed_log_without_index_rows(self):
        try:
            import zstandard
        except ImportError:
            self.skipTest("optional zstandard unavailable")
        self.log_messages([(1, "Wait for my approval."), (2, "Show the result.")])
        self.log.with_suffix(".jsonl.zst").write_bytes(zstandard.ZstdCompressor().compress(self.log.read_bytes()))
        self.log.rename(self.log.with_suffix(".original"))
        _, review = self.draft()
        self.assertEqual(review["history"]["issues"], ["index_unavailable"])
        self.assertIn("approval", review["candidates"][0]["tags"])
        self.assertEqual(review["reviewed_count"], 2)

    def test_foreign_identity_rejected_and_gap_must_be_explained(self):
        self.index(1, "先做样例")
        self.log_messages([(2, "先停下")], "another")
        folder, review = self.draft()
        self.assertEqual(review["reviewed_count"], 1)
        self.assertEqual(review["history"]["issues"], ["rollout_unavailable"])
        review["candidates"][0].update(decision="keep", note="Finish example")
        with self.assertRaisesRegex(ValueError, "coverage_note"):
            self.publish(folder, review)
        review.update(coverage_note="Only the index is available.")
        self.publish(folder, review)

    def test_manual_and_missing_sources_never_imply_coverage(self):
        folder, data = self.draft()
        self.assertEqual(data["history"]["issues"], ["index_unavailable", "rollout_unavailable"])
        self.assertEqual(data["reviewed_count"], 0)
        with self.assertRaisesRegex(ValueError, "coverage_note"):
            self.publish(folder, data)
        self.index(1, "先停下")
        _, manual = self.draft("--title", "alternative", "--manual-review")
        self.assertEqual(manual["reviewed_count"], 0)

    def test_guard_survives_later_topics_and_requires_waiting(self):
        self.log_messages([(1, "我审过之后再说。"), (2, "进度如何？"), (3, "请做交接。")])
        folder, data = self.draft()
        data.update(coverage_note="Read the rollout directly")
        gate, followup = data["candidates"]
        self.assertEqual(gate["tags"], ["approval"])
        followup.update(decision="irrelevant")
        gate.update(decision="keep", note="Approval pending")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.publish(folder, data)
        gate.update(decision="superseded", resolved_by=2)
        with self.assertRaisesRegex(ValueError, "later user"):
            self.publish(folder, data)
        gate.update(decision="keep")
        gate.pop("resolved_by")
        data.update(state="waiting")
        result = self.publish(folder, data)
        self.assertIn("等待", result["next_session_prompt"])
        self.assertEqual(self.m.inspect_snapshot(folder)["status"], "verified")

    def test_stop_cannot_be_silently_dismissed_or_aliased(self):
        self.log_messages([(1, "只保留原件。"), (2, "先停下。")])
        folder, data = self.draft()
        data.update(coverage_note="Log only")
        keep, stop = data["candidates"]
        keep.update(decision="keep", note="Retain originals")
        stop.update(same_as=1)
        with self.assertRaisesRegex(ValueError, "individually"):
            self.publish(folder, data)
        stop.pop("same_as")
        for decision in ("irrelevant", "temporary", "superseded", "keep"):
            stop.update(decision=decision, note="No restart yet")
            with self.assertRaises(ValueError):
                self.publish(folder, data)
        self.assertFalse((folder / "next-session-prompt.md").exists())
        data.update(state="stopped", next_action="Await a new request")
        self.assertIn("已叫停", self.publish(folder, data)["next_session_prompt"])
        prompt = folder / "next-session-prompt.md"
        original = prompt.read_text(encoding="utf8")
        prompt.write_text("Continue working", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "resume prompt"):
            self.m.inspect_snapshot(folder)
        prompt.write_text(original, encoding="utf8")
        data["state"] = "waiting"
        data["candidates"][1].update(effect="scoped", limited_to="example")
        (folder / "review.json").write_text(json.dumps(data), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "review changed"):
            self.m.inspect_snapshot(folder)

    def test_scoped_stop_allows_other_work(self):
        self.index(1, "先停下导出，校对继续。")
        folder, data = self.draft()
        data.update(coverage_note="Checked index", next_action="Proofread")
        stop, = data["candidates"]
        stop.update(decision="keep", effect="scoped", note="Pause export only")
        with self.assertRaisesRegex(ValueError, "limited_to"):
            self.publish(folder, data)
        stop.update(limited_to="export")
        self.publish(folder, data)

    def test_later_release_requires_evidence(self):
        self.log_messages([(1, "等我确认。"), (2, "好的"), (3, "我同意了，开始吧。")])
        folder, data = self.draft()
        data.update(coverage_note="Log only")
        hold, resume = data["candidates"]
        hold.update(decision="superseded", note="Approved at turn 3")
        resume.update(decision="keep", note="Proceed with the approved action")
        for bad in (1, 2, 4):
            hold.update(resolved_by=bad)
            with self.assertRaisesRegex(ValueError, "later user"):
                self.publish(folder, data)
        hold.update(resolved_by=3)
        self.publish(folder, data)

    def test_changed_thread_does_not_publish_stale_draft(self):
        self.index(1, "Continue editing")
        folder, data = self.draft()
        data.update(coverage_note="Checked index")
        data["candidates"][0].update(decision="keep", note="Continue editing")
        self.index(2, "先停下")
        with self.assertRaisesRegex(ValueError, "changed since draft"):
            self.publish(folder, data)
        self.assertFalse((self.home / "drafts" / "registry.jsonl").exists())

    def test_prior_references_need_locations_or_a_disposition(self):
        old, previous = self.draft("--manual-review", "--title", "old")
        previous.update(coverage_note="Read the original materials")
        (old / "brief.md").write_text("See alpha.md, beta.md and gamma.pdf.", encoding="utf8")
        self.publish(old, previous)
        new, data = self.draft("--manual-review", "--title", "new", "--parent-handoff-id", old.name)
        data.update(coverage_note="Read previous packet")
        self.assertEqual([r["position"] for r in data["references"]], [1, 2, 3])
        self.assertNotIn("alpha.md", json.dumps(data))
        (new / "ledger.md").write_text("Use alpha.md and beta.md.", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "brief.md:1 item 3"):
            self.publish(new, data)
        data["references"][2].update(decision="retired", note="The PDF was replaced by the new guide.")
        self.publish(new, data)
        self.assertEqual(self.m.inspect_snapshot(new)["status"], "verified")

    def test_archived_thread_without_index_or_state_row(self):
        path = self.home / "archived_sessions"
        path.mkdir()
        self.log_messages([(1, "请先给我看。")], sid="archived-thread")
        self.log.rename(path / "rollout-test-archived-thread.jsonl")
        _, review = self.draft("--session-id", "archived-thread")
        self.assertEqual(review["history"]["merged"], 1)
        self.assertIn("approval", review["candidates"][0]["tags"])

    def test_source_filenames_with_mixed_punctuation(self):
        from handoff_review import file_keys
        a = list(file_keys("先读README.md。其他参考见brief.md，见 01-规则.md、02-检查表.md。"))
        b = list(file_keys("README.md, 01-规则.md, 02-检查表.md."))
        self.assertEqual(len(set(a)), 3)
        self.assertEqual(a, b)
        self.assertEqual(list(file_keys("原始清单详见本地AUDIT_LOG.md，后续见brief.md")),
                         list(file_keys("AUDIT_LOG.md")))
        self.assertEqual(list(file_keys("执行新来件20260601-follow-up.md")),
                         list(file_keys("20260601-follow-up.md")))

    def test_control_signals_distinguish_context_release_and_question(self):
        lines = [
            "先做给我看。", "需要我确认吗？", "已经审核通过，现在可以安装。",
            "请确认后端是否启动。", "之前我没有说让你暂停。", "不用再等我确认了。",
            "等我确认再做，你明白吗？", "Ask me first.", "I meant the other choice.",
            '<in-app-browser-context source="ambient-ui-state">暂停</in-app-browser-context>已准备。',
            "先停下。还有哪些没完成？", "Show me first.", "Wait for me to approve.",
            "我看完后发现有几个问题。", "先停一下，现在什么情况？",
            "这个先放一放。", "先把这个放着吧。", "停止。",
        ]
        for n, text in enumerate(lines, 1):
            self.index(n, text)
        _, data = self.draft()
        for tag, expected in (("approval", [1, 7, 8, 12, 13]), ("stop", [11, 15, 16, 17, 18]), ("correction", [9])):
            self.assertEqual([row["turn"] for row in data["candidates"] if tag in row["tags"]], expected)
