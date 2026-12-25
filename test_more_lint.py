#!/usr/bin/env python3
"""Tests for more-lint. Each builds a small synthetic store and lints it."""
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

TOOL = Path(__file__).with_name("more_lint.py")
TODAY = date.today()


def ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


def handoff(name, tags="", status="active", days=1, extra=""):
    return (f"---\nid: {name}\ntype: handoff\ntrust: confirmed\nstatus: {status}\ncreated: {ago(days)}\n"
            f"author: ai\nsubject: \"x\"\ntags: [{tags}]\n{extra}---\n\n## Where we are\n")


def journal(days, words=20, extra=""):
    return f"---\ntype: journal\ncreated: {ago(days)}\nsubject: \"x\"\n{extra}---\n\n## Tone\n" + "word " * words


class Store(unittest.TestCase):
    def lint(self, files, index="", *flags, version="0.9"):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "MORE.md").write_text(f'---\nprotocol: more\nversion: "{version}"\nstore_type: personal\n---\n')
            (root / "MEMORY.md").write_text("# Memory Index\n" + index)
            for rel, text in files.items():
                (root / rel).parent.mkdir(exist_ok=True)
                (root / rel).write_text(text)
            r = subprocess.run([sys.executable, str(TOOL), str(root), *flags], capture_output=True, text=True)
            self.assertEqual(r.stderr, "")
            return r.stdout

    def has(self, out, level, text):
        self.assertTrue(any(l.split()[:1] == [level] and text in l for l in out.splitlines()), f"no {level} {text!r} in:\n{out}")

    FOCUS = "## Focus\n| Focus | Also matches | Start with |\n|---|---|---|\n"
    A = "- [a](handoff/a.md) — x\n"

    def test_clean_store(self):
        out = self.lint({"journal/1.md": journal(1, extra="system: some-model\n")})
        self.assertIn("0 errors, 0 warnings, 0 info", out)

    def test_versions(self):
        for v in ("0.7", "0.8", "0.9"):
            self.assertNotIn("this linter checks", self.lint({}, version=v))
        self.assertIn("this linter checks", self.lint({}, version="1.5"))

    def test_unknown_field_is_still_noted(self):
        self.has(self.lint({"journal/1.md": journal(1, extra="mood: fine\n")}), "INFO", "extra field `mood`")

    def test_long_entry_in_list_and_table(self):
        for line in ("- [a](handoff/a.md) — ", "| [a](handoff/a.md) | "):
            out = self.lint({"handoff/a.md": handoff("a")}, line + "y" * 300 + "\n")
            self.has(out, "WARN", "(a) is 3")

    def test_link_path_and_prose_do_not_count(self):
        p = "handoff/" + "p" * 200 + ".md"
        out = self.lint({p: handoff("a")}, f"- [a]({p}) — " + "y" * 150 + "\n" + "z" * 500 + "\n")
        self.assertNotIn("characters", out)

    def test_focus_in_use(self):
        out = self.lint({"handoff/a.md": handoff("a", "garden")},
                        self.FOCUS + "| garden | plants | [a](handoff/a.md) |\n\n## Handoffs\n" + self.A)
        self.assertNotIn("focus", out.replace("## Focus", ""))

    def test_unused_focus(self):
        out = self.lint({}, self.FOCUS + "| garden | plants | |\n")
        self.has(out, "WARN", "focus `garden` matches nothing")

    def test_focus_starts_with_untagged_memory(self):
        out = self.lint({"handoff/a.md": handoff("a", "other"), "handoff/b.md": handoff("b", "garden")},
                        self.FOCUS + "| garden | | [a](handoff/a.md) |\n\n## H\n" + self.A + "- [b](handoff/b.md)\n")
        self.has(out, "WARN", "which isn't tagged `garden`")

    def test_word_in_two_focuses(self):
        out = self.lint({"handoff/a.md": handoff("a", "garden, kitchen")},
                        self.FOCUS + "| garden | Herbs | |\n| kitchen | herbs | |\n\n## H\n" + self.A)
        self.has(out, "WARN", "`herbs` belongs to two focuses")

    def test_focus_broken_link(self):
        out = self.lint({"handoff/a.md": handoff("a", "garden")},
                        self.FOCUS + "| garden | | [z](handoff/z.md) |\n\n## H\n" + self.A)
        self.has(out, "ERROR", "handoff/z.md")

    def test_focus_link_is_not_an_index_entry(self):
        out = self.lint({"handoff/a.md": handoff("a", "garden")}, self.FOCUS + "| garden | | [a](handoff/a.md) |\n")
        self.has(out, "WARN", "not listed in MEMORY.md")

    def test_handoff_in_no_focus(self):
        idx = self.FOCUS + "| garden | | |\n\n## H\n" + self.A + "- [b](handoff/b.md)\n"
        b = {"handoff/b.md": handoff("b", "garden")}
        self.has(self.lint({**b, "handoff/a.md": handoff("a", "misc")}, idx), "INFO", "belongs to no focus")
        for ok in (handoff("a", "conversation"), handoff("a", "misc", status="resolved")):
            self.assertNotIn("belongs to no focus", self.lint({**b, "handoff/a.md": ok}, idx))

    def test_no_table_no_focus_checks(self):
        self.assertNotIn("focus", self.lint({"handoff/a.md": handoff("a", "misc")}, self.A))

    def test_quiet_conversation_is_an_invitation(self):
        out = self.lint({"handoff/a.md": handoff("a", "conversation", days=60)}, self.A)
        self.has(out, "INFO", "open conversation, quiet for 60 days")
        self.assertNotIn("untouched", out)
        self.has(self.lint({"handoff/a.md": handoff("a", "misc", days=60)}, self.A), "WARN", "untouched for 60 days")

    def test_long_journal(self):
        self.has(self.lint({"journal/1.md": journal(1, 400)}), "WARN", "loads at every start")
        out = self.lint({"journal/1.md": journal(9, 400), "journal/2.md": journal(1)})
        self.has(out, "INFO", "1 older entry over 300 words (longest: 1.md")
        self.assertIn("0 warnings", out)

    def test_second_entry_of_a_day_is_the_newest(self):
        day = ago(1)
        out = self.lint({f"journal/{day}.md": journal(1, 400), f"journal/{day}-2.md": journal(1, 10, "id: two\n")})
        self.has(out, "INFO", f"1 older entry over 300 words (longest: {day}.md")
        out = self.lint({f"journal/{day}.md": journal(1, 10), f"journal/{day}-2.md": journal(1, 400, "id: two\n")})
        self.has(out, "WARN", "loads at every start")

    def test_look_back(self):
        ten = {f"journal/{i}.md": journal(i) for i in range(1, 11)}
        self.has(self.lint(ten), "INFO", "no look back on record")
        self.has(self.lint(ten, f"Last look: {ago(11)}\n"), "WARN", "10 entries since")
        self.assertNotIn("look back", self.lint(ten, f"Last look: {ago(10)}\n"))
        self.has(self.lint(ten, f"Last look: {ago(50)}\n", "--look-entries", "99"), "WARN", "look back is due")
        self.assertNotIn("look back", self.lint({"journal/1.md": journal(90)}, f"Last look: {ago(60)}\n"))

    def test_duplicate_journal_days_still_caught(self):
        out = self.lint({"journal/1.md": journal(1), "journal/2.md": journal(1)})
        self.has(out, "ERROR", "duplicate id")


if __name__ == "__main__":
    unittest.main()
