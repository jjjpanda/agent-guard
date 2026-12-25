from unittest import mock

from agent_guard.core import prose
from agent_guard.core.event import Event
from agent_guard.core.guard import decide

from .helpers import RepoCase

GOOD = {"passed": True}
BAD = {"passed": False, "problems": [{"rule": "line_ideas", "line": 2, "fix": "Split it."}]}


class PrTextTest(RepoCase):
    def setUp(self):
        super().setUp()
        self.score = self.enterContext(mock.patch.object(prose, "score", side_effect=lambda text, *_: BAD if "dense" in text else GOOD))

    def decide(self, command):
        return decide(Event("bash", command=command, cwd=str(self.repo)))

    def scored(self, command):
        self.score.reset_mock()
        self.decide(command)
        return "".join(call.args[0] for call in self.score.call_args_list).strip()

    def test_blocks_text_that_misses_and_asks_when_it_passes(self):
        found = self.decide("gh pr create --title x --body 'dense'")
        self.assertEqual((found.action, found.fix), ("deny", True))
        self.assertIn("From line 1:\n- Line 2: Split it.", found.reason)
        self.assertEqual(self.decide("gh pr create --title dense --body 'short'").action, "ask")

    def test_reads_each_way_to_give_the_text(self):
        self.write("body.md", "from; a file\n")
        self.write("sub/other.md", "other\n")
        cases = {
            'gh pr edit 3 --body "It\'s \\`x\\`; y & z"': "It's `x`; y & z",
            "gh pr edit 3 --body='a; b'": "a; b",
            "git push -q origin x && gh pr create -t x -b 'text' | tail -1": "text",
            "gh pr create --body-file body.md": "from; a file",
            "cd sub && gh pr create \\\n  -F other.md": "other",
            "D=sub; gh pr create -F \"$D/other.md\"": "other",
            "gh pr create --body \"$(cat <<'EOF'\n- it's \"one\"; `two`\nEOF\n)\" --base main": "- it's \"one\"; `two`",
            "gh pr create --body @'\nit's; here\n'@ --base main": "it's; here",
            'gh pr edit 3 --body @"\nit\'s; "here"\n"@': 'it\'s; "here"',
            "gh pr create --body-file - <<'EOF'\npiped; in\nEOF": "piped; in",
            "cat > new.md <<'EOF'\njust; made\nEOF\ngh pr create --body-file new.md": "just; made",
            "gh pr edit 3 --title x\ngh pr edit 4 --body 'later'": "later",
        }
        for command, text in cases.items():
            with self.subTest(command):
                self.assertEqual(self.scored(command), text)

    def test_reads_past_any_whitespace(self):
        for command in ("gh\tpr\tcreate --body dense", "gh\\\npr create --body dense"):
            with self.subTest(command):
                self.assertEqual(self.scored(command), "dense")

    def test_tells_the_body_file_from_others_with_its_name(self):
        self.write("body.md", "mine\n")
        self.write("my dir/body.md", "spaced\n")
        cases = {
            "cat other/body.md mybody.md body.md.bak && gh pr create -F body.md": "mine",
            "cat other/body.md && gh pr create -F 'my dir/body.md'": "spaced",
            "sed -i s/a/b/ ./body.md && gh pr create -F body.md": "",
        }
        for command, text in cases.items():
            with self.subTest(command):
                self.assertEqual(self.scored(command), text)

    def test_asks_when_the_text_is_unknown(self):
        self.write("body.md", "dense\n")
        for command in ("gh pr create --fill", "gh pr edit 3 --title dense", "gh pr create --body \"$TEXT\"", "gh pr create -F gone.md",
                        "sed -i s/dense/short/ body.md && gh pr edit 3 --body-file body.md",
                        "cat >> body.md <<'EOF'\ndense\nEOF\ngh pr edit 3 --body-file body.md",
                        "gh pr comment 3 --body dense", "gh issue create --body dense"):
            with self.subTest(command):
                self.assertEqual(self.scored(command), "")
                self.assertEqual(self.decide(command).action, "ask")

    def test_asks_when_strata_fails_or_is_off(self):
        self.score.side_effect = None
        for result in ({}, {"error": "strata took too long"}):
            self.score.return_value = result
            self.assertEqual(self.decide("gh pr create --body dense").action, "ask")
        self.score.return_value = BAD
        self.write(".agents/guard.toml", 'disable = ["prose"]\n')
        self.assertEqual(self.decide("gh pr create --body dense").action, "ask")

    def test_leaves_quoted_mentions_alone(self):
        self.assertEqual(self.scored("grep 'gh pr create --body dense' notes.md"), "")
        self.assertEqual(self.scored("cat > notes.md <<'EOF'\ngh pr create --body dense\nEOF"), "")
