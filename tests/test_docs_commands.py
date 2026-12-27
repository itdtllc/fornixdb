"""Every `fornixdb ...` command the documents show is one the program accepts.
The commands are only parsed: the program is stopped before it does anything."""

import conftest  # noqa: F401  (first: keeps every runner off this computer's real stores)
import argparse
import contextlib
import io
import re
import shlex
import unittest
from pathlib import Path
from unittest import mock

from fornixdb.cli import main

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("README.md", "INTEGRATION.md", "HOSTING.md", "SENSES.md", "BENEFITS.md")
COMMAND = re.compile(r"(?:\$ |> )?(?:fornixdb|(?:\S*python3?|py) -m fornixdb)\s+(.+)")
# a command named without its arguments, or with its choices written as a|b
SHORTHAND = re.compile(r"the following arguments are required|invalid choice: '[^']*\|")


class Stop(Exception):
    pass


def refusal(argv) -> str | None:
    """What the program's own parser says against this command, or None."""
    real, depth = argparse.ArgumentParser.parse_known_args, [0]

    def parse(self, args=None, namespace=None):
        depth[0] += 1
        try:
            got, rest = real(self, args, namespace)
        finally:
            depth[0] -= 1
        if depth[0]:
            return got, rest                    # a sub-command's own parser
        # `registry` takes a trailing note, `task` its steps, as plain words
        words = got.cmd in ("registry", "task") and not any(w.startswith("-") for w in rest)
        raise Stop("" if words else " ".join(rest))
    err = io.StringIO()
    with mock.patch.object(argparse.ArgumentParser, "parse_known_args", parse), \
            contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
        try:
            main(argv)
        except Stop as e:
            return f"unrecognized: {e}" if str(e) else None
        except SystemExit as e:
            return None if not e.code else err.getvalue().strip()
    raise AssertionError(f"ran without being parsed: {argv}")


def commands(text: str) -> set[str]:
    out = set()
    for block in re.findall(r"```\w*\n(.*?)```", text, re.S):
        out |= {line.strip() for line in block.replace("\\\n", " ").splitlines()}
    out |= {" ".join(c.split()) for c in re.findall(r"(?<!`)`([^`]+)`(?!`)", text)}
    return {m.group(1) for m in map(COMMAND.match, out) if m}


class DocsCommandsTest(unittest.TestCase):
    def test_the_check_itself(self):
        self.assertIsNone(refusal(["store", "--gist", "x"]))
        self.assertTrue(refusal(["store", "--gist", "x", "--nosuch"]))
        self.assertTrue(refusal(["nosuch"]))

    def test_every_documented_command_is_accepted(self):
        docs = [ROOT / d for d in DOCS if (ROOT / d).exists()]
        if not docs:
            self.skipTest("the documents are not beside these tests")
        bad, n = [], 0
        for doc in docs:
            for c in sorted(commands(doc.read_text(encoding="utf-8"))):
                n += 1
                why = refusal(shlex.split(c, comments=True))
                if why and not SHORTHAND.search(why):
                    bad.append(f"{doc.name}: fornixdb {c}\n    {why.splitlines()[-1][:200]}")
        self.assertGreater(n, 100)
        self.assertEqual(bad, [], "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
