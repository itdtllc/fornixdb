"""What clients send in the wrong form: read as meant, or refused in a sentence
before the tool runs. And no line on stdin ends the server."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fornixdb import errlog
from fornixdb.adapters.mcp_server import TOOLS, FornixMCP

# These use the camera, the screen or a model: never run by a sweep.
SENSES = {"look", "see", "feel", "recaption"}


class TestArguments(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = FornixMCP(db_path=Path(self.tmp.name) / "m.db", shared=False)

    def tearDown(self):
        self.srv.store.close()
        self.tmp.cleanup()

    def _call(self, name, /, **args):
        r = self.srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": name, "arguments": args}})["result"]
        return r["isError"], r["content"][0]["text"]

    def _topics(self, mid):
        return [r[0] for r in self.srv.store.conn.execute(
            "SELECT t.name FROM topic t JOIN memory_topic m ON m.topic_id = t.id "
            "WHERE m.memory_id = ? ORDER BY t.name", (mid,))]

    def test_wrong_type_is_refused_before_the_tool_runs(self):
        for tool in TOOLS:
            if tool["name"] in SENSES:
                continue
            props = tool["inputSchema"]["properties"]
            for arg, schema in props.items():
                if arg == "large":
                    continue
                bad = [True] if schema["type"] == "string" else [{"x": 1}]
                if schema["type"] == "object":
                    bad = [7]
                if (schema.get("items") or {}).get("type") == "object":
                    bad = [True]            # one object alone is read as a list of one
                given = {r: [] if props[r]["type"] == "array" else "1"
                         for r in tool["inputSchema"].get("required", ())}
                for value in bad:
                    with self.subTest(tool=tool["name"], arg=arg, value=value), \
                            mock.patch.object(self.srv, tool["name"],
                                              side_effect=AssertionError("it ran")) as ran:
                        ran.__signature__ = inspect.signature(
                            getattr(FornixMCP, tool["name"]).__get__(self.srv))
                        err, text = self._call(tool["name"], **{**given, arg: value})
                        self.assertTrue(err)
                        self.assertIn(f"{tool['name']}: {arg}", text)
                        self.assertIn(" must be ", text)
        self.assertEqual(errlog.recent(errlog.path_for(self.srv._db_path)), [])

    def test_the_right_value_in_another_form(self):
        with mock.patch.object(FornixMCP, "look", autospec=True, return_value="x") as look:
            self._call("look", remember="false")
            self.assertIs(look.call_args.kwargs["remember"], False)
            self._call("look", remember="True", source=None)
            self.assertEqual(look.call_args.kwargs, {"remember": True})
            for word, meant in (("off", False), (1.0, True), (0, False), ("on", True)):
                self._call("look", remember=word)
                self.assertIs(look.call_args.kwargs["remember"], meant)
            look.reset_mock()
            self.assertTrue(self._call("look", source=["camera"])[0])
            look.assert_not_called()        # no picture for a call that is refused
        self._call("remember", title="apple", content="apples are stored in the cellar")
        for limit in ("5", 5.0, None, ""):
            err, text = self._call("recall_memory", query="apples", limit=limit)
            self.assertFalse(err, text)
            self.assertIn("cellar", text)
        for i in range(3):
            self._call("remember", title=f"apple {i}", content=f"apples, crate {i}: " + "x" * 90)
        short = self._call("recall_memory", query="apples", max_chars=150)[1]
        self.assertIn("raise max_chars", short)
        whole = self._call("recall_memory", query="apples", max_chars=None)[1]
        self.assertNotIn("raise max_chars", whole)      # null there means no limit
        self.assertFalse(self._call("show_memory", ref=1)[0])
        for limit in (10 ** 30, 1.5, "many", float("nan")):
            self.assertTrue(self._call("recall_memory", query="apples", limit=limit)[0])

    def test_topics_as_text_are_topics_not_letters(self):
        self._call("remember", title="a", content="first fact", topics="garden, tools")
        self.assertEqual(self._topics(1), ["garden", "tools"])
        self._call("remember", title="b", content="second fact", topics=["garden", None, "roof"])
        self.assertEqual(self._topics(2), ["garden", "roof"])
        self._call("remember_many", items={"title": "c", "content": "third fact",
                                           "topics": '["roof", "gutter"]'})
        self.assertEqual(self._topics(3), ["gutter", "roof"])
        err, text = self._call("update_task", task="paint", action="add",
                               steps="sand, then prime")
        self.assertFalse(err, text)
        self.assertIn("sand, then prime", text)

    def test_one_wrong_entry_stores_none(self):
        err, text = self._call("remember_many", items=[
            {"title": "a", "content": "good"}, {"title": "b", "content": {"x": 1}}])
        self.assertTrue(err)
        self.assertIn("items, entry 2, content must be text", text)
        n = self.srv.store.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
        self.assertEqual(n, 0)

    def test_yes_is_no_size_to_shrink_to(self):
        """`true` would be read as 1 MB, and shrinking forgets for good."""
        with mock.patch("fornixdb.budget.shrink") as shrink:
            self.assertTrue(self._call("shrink_memory", target_mb=True)[0])
            self.assertTrue(self._call("shrink_memory", target_mb=10 ** 400)[0])
            shrink.assert_not_called()

    def test_nested_without_end_is_an_answer(self):
        deep = []
        for _ in range(5000):
            deep = [deep]
        r = self.srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "show_memory", "arguments": {"ref": deep}}})
        self.assertIn("nested too deep", r["error"]["message"])

    def test_half_an_emoji_is_stored(self):
        err, text = self._call("remember", title="t\ud83d", content="cut off \ud83d")
        self.assertFalse(err, text)
        self.assertIn("cut off", self._call("show_memory", ref="1")[1])

    def test_no_line_ends_the_server(self):
        deep = b"[" * 200_000
        lines = [b'{"id":1,"method":"ping","x":"\xff\xfe"}', deep, b"hello",
                 b'{"id":' + b"9" * 6000 + b',"method":"ping"}',
                 b'{"id":2,"method":"tools/call","params":{"name":"show_memory",'
                 b'"arguments":{"ref":' + b"[" * 900 + b"]" * 900 + b"}}}",
                 b'{"jsonrpc":"2.0","id":3,"method":"ping"}']
        root = Path(__file__).resolve().parent.parent
        r = subprocess.run(
            [sys.executable, "-m", "fornixdb.adapters.mcp_server", "--no-shared",
             "--db", str(Path(self.tmp.name) / "s.db")],
            input=b"\n".join(lines) + b"\n", capture_output=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(root)})
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        said = [json.loads(x) for x in r.stdout.splitlines()]
        self.assertEqual([m["id"] for m in said], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
