"""复杂任务执行引擎核心能力回归与 TDD 测试套件。"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from genericagent.core.read_before_write import ReadBeforeWriteRegistry
from genericagent.core.handler import file_patch, file_multi_patch
from genericagent.core import loop as core_loop
from genericagent.core import goal_evaluator
from genericagent.core.tool_results import budget as tool_budget


class ReadBeforeWriteLargeFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "large.py"
        self.path.write_text("\n".join(f"line_{i} = {i}" for i in range(1, 501)) + "\n", encoding="utf-8")
        self.reg = ReadBeforeWriteRegistry()

    def tearDown(self):
        self._tmp.cleanup()

    def test_partial_read_allows_patch_but_blocks_full_overwrite(self):
        self.reg.record_read(str(self.path), complete=False)
        self.assertFalse(self.reg.check_write(str(self.path), mode="overwrite").allowed)
        self.assertTrue(self.reg.check_patch(str(self.path)).allowed)

    def test_record_write_enables_consecutive_patches_without_reread(self):
        self.reg.record_read(str(self.path), complete=False)
        self.assertTrue(self.reg.check_patch(str(self.path)).allowed)
        # Simulate first patch modifying file on disk and refreshing registry
        self.path.write_text(self.path.read_text(encoding="utf-8").replace("line_10 = 10", "line_10 = 99"), encoding="utf-8")
        self.reg.record_write(str(self.path))
        self.assertTrue(self.reg.check_patch(str(self.path)).allowed)
        # External modification after our write must still be caught
        self.path.write_text("externally clobbered\n", encoding="utf-8")
        self.assertFalse(self.reg.check_patch(str(self.path)).allowed)


class FilePatchAndMultiPatchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "sample.py"
        self.path.write_text(
            "def alpha():\n    return 1\n\ndef beta():\n    return 2\n\ndef gamma():\n    return 3\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_patch_miss_includes_closest_line_hint(self):
        res = file_patch(str(self.path), "def beta():\n    return 222", "def beta():\n    return 20")
        self.assertEqual(res["status"], "error")
        self.assertIn("最接近", res["msg"])
        self.assertIn("def beta", res["msg"])

    def test_multi_patch_applies_all_hunks_atomically(self):
        res = file_multi_patch(
            str(self.path),
            [
                {"old_content": "def alpha():\n    return 1", "new_content": "def alpha():\n    return 10"},
                {"old_content": "def gamma():\n    return 3", "new_content": "def gamma():\n    return 30"},
            ],
        )
        self.assertEqual(res["status"], "success")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("return 10", text)
        self.assertIn("return 30", text)

    def test_multi_patch_rolls_back_on_partial_failure(self):
        before = self.path.read_text(encoding="utf-8")
        res = file_multi_patch(
            str(self.path),
            [
                {"old_content": "def alpha():\n    return 1", "new_content": "def alpha():\n    return 10"},
                {"old_content": "def nonexistent():\n    pass", "new_content": "def x():\n    pass"},
            ],
        )
        self.assertEqual(res["status"], "error")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)


class ToolDagAndSelfHealTest(unittest.TestCase):
    def test_interleaved_disjoint_reads_and_patches_schedule_in_one_parallel_wave(self):
        calls = [
            {"tool_name": "file_read", "args": {"path": "a.py"}, "id": "1"},
            {"tool_name": "file_patch", "args": {"path": "b.py"}, "id": "2"},
            {"tool_name": "file_read", "args": {"path": "c.py"}, "id": "3"},
            {"tool_name": "file_patch", "args": {"path": "d.py"}, "id": "4"},
        ]
        batches = core_loop._batch_tool_calls(calls)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0][0], "parallel")
        self.assertEqual(len(batches[0][1]), 4)

    def test_conflicting_same_path_calls_split_into_ordered_waves(self):
        calls = [
            {"tool_name": "file_read", "args": {"path": "same.py"}, "id": "1"},
            {"tool_name": "file_patch", "args": {"path": "same.py"}, "id": "2"},
        ]
        batches = core_loop._batch_tool_calls(calls)
        self.assertEqual(len(batches), 2)

    def test_malformed_json_trailing_comma_is_repaired_without_crash(self):
        parsed = core_loop._parse_tool_call_arguments('{"path": "a.py", "count": 10,}')
        self.assertEqual(parsed, {"path": "a.py", "count": 10})

        broken = core_loop._parse_tool_call_arguments('{"path": "a.py", "old_content": "unterminated')
        self.assertIn("_raw", broken)

    def test_raw_truncated_args_intercepted_before_tool_execution(self):
        called = []

        class StubHandler(core_loop.BaseHandler):
            parent = SimpleNamespace(task_dir=None)
            _done_hooks = []

            def do_file_patch(self, args, response):
                called.append(args)
                return core_loop.StepOutcome({"status": "ok"}, next_prompt="next")

        class StubClient:
            def __init__(self):
                self.turns = 0
                self.last_tools = "x"
                self.backend = SimpleNamespace(history=[])

            def chat(self, messages, tools):
                self.turns += 1
                if self.turns == 1:
                    tc = SimpleNamespace(
                        id="c1",
                        function=SimpleNamespace(name="file_patch", arguments='{"_raw": "broken truncated json"}'),
                    )
                    return SimpleNamespace(content="", tool_calls=[tc])
                return SimpleNamespace(content="done", tool_calls=[])

            def __call__(self, *a, **kw):
                pass

        # Wrap chat as generator
        client = StubClient()
        orig_chat = client.chat

        def gen_chat(messages, tools):
            yield ""
            return orig_chat(messages, tools)

        client.chat = gen_chat
        handler = StubHandler()
        list(core_loop.agent_runner_loop(client, "sys", "hi", handler, [], max_turns=3, verbose=False))
        self.assertEqual(called, [])

    def test_doom_loop_guard_trips_on_third_identical_failure(self):
        exec_count = [0]

        class FailingHandler(core_loop.BaseHandler):
            parent = SimpleNamespace(task_dir=None)
            _done_hooks = []

            def do_file_patch(self, args, response):
                exec_count[0] += 1
                return core_loop.StepOutcome(
                    {"status": "error", "msg": "old_content not found"},
                    next_prompt="try again",
                )

        class LoopingClient:
            def __init__(self):
                self.turns = 0
                self.last_tools = "x"
                self.seen_prompts = []
                self.backend = SimpleNamespace(history=[])

            def chat(self, messages, tools):
                self.turns += 1
                self.seen_prompts.append(messages[-1]["content"])
                yield ""
                if self.turns <= 4:
                    tc = SimpleNamespace(
                        id=f"c{self.turns}",
                        function=SimpleNamespace(
                            name="file_patch",
                            arguments=json.dumps({"path": "x.py", "old_content": "bad", "new_content": "good"}),
                        ),
                    )
                    return SimpleNamespace(content="", tool_calls=[tc])
                return SimpleNamespace(content="stopped", tool_calls=[])

        client = LoopingClient()
        handler = FailingHandler()
        list(core_loop.agent_runner_loop(client, "sys", "fix x", handler, [], max_turns=6, verbose=False))
        # Must not execute the exact same failing call 4 times blindly; circuit breaker trips by 3rd attempt
        self.assertLessEqual(exec_count[0], 2)
        self.assertTrue(any("熔断" in str(p) or "Doom-Loop" in str(p) for p in client.seen_prompts))


class EvidenceGoalAndBidirectionalPreviewTest(unittest.TestCase):
    def test_goal_evaluator_retains_tool_result_evidence(self):
        msg = {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": "Ran 12 tests in 0.4s\nFAILED (failures=1)\nAssertionError: expected 42 got 0",
                }
            ],
        }
        rendered = goal_evaluator._message_to_text(msg)
        self.assertIn("FAILED", rendered)
        self.assertIn("AssertionError", rendered)

    def test_budget_preview_preserves_head_and_tail_traceback(self):
        head = "BUILD START\n" + ("compiling module...\n" * 200)
        tail = "\nTraceback (most recent call last):\n  File 'app.py', line 99\nAssertionError: boom_tail_marker\n"
        full = head + tail
        preview = tool_budget._preview_text(full, 600)
        self.assertIn("BUILD START", preview)
        self.assertIn("boom_tail_marker", preview)

    def test_proactive_in_turn_microcompact_clears_old_large_tool_results(self):
        history = []
        for i in range(16):
            history.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "X" * 15000}]})
            history.append({"role": "assistant", "content": [{"type": "text", "text": f"step {i}"}]})
        client = SimpleNamespace(
            backend=SimpleNamespace(
                history=history,
                auto_compact_tokens=20000,
                last_usage_tokens=None,
            )
        )
        core_loop._proactive_in_turn_microcompact(client)
        self.assertEqual(history[0]["content"][0]["content"], "[old tool result cleared]")
        self.assertNotEqual(history[-2]["content"][0]["content"], "[old tool result cleared]")


if __name__ == "__main__":
    unittest.main()
