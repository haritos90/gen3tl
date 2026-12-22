"""A submission issue read from GitHub and applied to a checkout."""

import contextlib
import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

import submission_support
from submission_support import form
from gen3tl.catalog.po import read
from gen3tl.cli import main as cli
from gen3tl.web import submissionissue

class SubmissionIssueTest(submission_support.SubmissionProject, unittest.TestCase):
    ENTRY = {"id": "s0000100", "base": "Old text", "translation": "New text"}

    def body(self, **extra):
        return form(self.export([self.ENTRY], **extra))

    def head(self):
        return self.git("rev-parse", "HEAD").strip()

    def refused(self, *args, **options):
        """The error of a command that starts no application."""
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertNotEqual(self.submit(*args, **options), 0)
        self.assertFalse(self.out.exists())
        self.assertEqual((self.po / "map.po").read_bytes(), self.original)
        return errors.getvalue().splitlines()[0].removeprefix("error").strip()

    def test_commit_holds_the_files_of_the_submission_and_closes_the_issue(self):
        self.glossary()
        self.checkout()
        base = self.head()
        self.assertEqual(self.submit(form(self.export([self.ENTRY], terms=[self.GYM])), "--commit"), 0)
        self.assertEqual(self.printed("commit"), [self.head()])
        self.assertEqual(self.git("rev-parse", "HEAD^").strip(), base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("log", "-1", "--format=%an <%ae>%n%B").strip(),
                         "maintainer <maintainer@example.invalid>\n"
                         "fix(translation): apply editor submission (#5)\n\n"
                         "- Project: test/xx\n- Entries: 1\n- Terms: 1\n- Closes #5")
        self.assertEqual(sorted(self.git("show", "--format=", "--name-only", "HEAD").split()),
                         sorted(self.printed("file")))
        self.assertIn("translation/term-index.tsv", self.printed("file"))
        self.assertEqual(self.index_rows(), [("term:gym", "s0000400", "Stadium")])

    def test_without_commit_the_changes_stay_in_the_working_tree(self):
        self.checkout()
        base = self.head()
        self.assertEqual(self.submit(self.body()), 0)
        self.assertEqual((self.head(), self.printed("commit")), (base, []))
        self.assertEqual(self.git("status", "--porcelain"), " M translation/po/map.po\n")
        self.assertEqual(self.printed("message"), [str(self.out / "commit.txt")])

    def test_commit_needs_a_clean_working_tree(self):
        self.checkout()
        stray = self.root / "remark.txt"
        stray.write_text("draft\n")
        self.assertEqual(self.refused(self.body(), "--commit"),
                         "--commit needs a clean working tree; uncommitted: remark.txt")
        self.reader.assert_not_called()
        self.assertEqual(self.submit(self.body()), 0)

    def test_a_refused_submission_changes_and_commits_nothing(self):
        self.checkout()
        base = self.head()
        body = form(self.export([{**self.ENTRY, "base": "Stale"}]))
        self.assertEqual(self.submit(body, "--commit"), 1)
        self.assertEqual((self.head(), self.git("status", "--porcelain")), (base, ""))
        self.assertIn("base differs", self.answer("comment.md"))

    def test_a_failed_check_leaves_a_clean_tree(self):
        self.checkout()
        base = self.head()
        with patch.dict(cli.COMMANDS, {"check po": lambda args: 1}):
            self.assertEqual(self.submit(self.body(), "--commit"), 1)
        self.assertEqual((self.head(), self.git("status", "--porcelain")), (base, ""))

    def test_a_failed_commit_keeps_the_applied_changes(self):
        self.checkout()
        hook = self.root / ".git/hooks/commit-msg"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
        hook.chmod(0o755)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.submit(self.body(), "--commit"), 1)
        self.assertIn("git commit failed: refused; the applied changes stay in the working tree", errors.getvalue())
        self.assertEqual(read(self.po / "map.po")[1][0].msgstr, "New text")

    def test_the_repository_comes_from_the_origin_remote(self):
        self.checkout()
        for address in ("https://github.com/account/game", "https://github.com/account/game.git",
                        "https://token@github.com/account/game.git", "git@github.com:account/game.git",
                        "ssh://git@github.com/account/game.git"):
            with self.subTest(address=address):
                self.git("remote", "set-url", "origin", address)
                self.assertEqual(self.submit(self.body(), "--check"), 0)
                self.reader.assert_called_once_with("account/game", 5)
        self.assertEqual(self.submit(self.body(), "--check", "--repository", "other/game"), 0)
        self.reader.assert_called_once_with("other/game", 5)

    def test_another_origin_needs_the_repository(self):
        self.checkout("https://example.invalid/account/game.git")
        for change in ((), ("remote", "remove", "origin")):
            if change:
                self.git(*change)
            self.assertEqual(self.refused(self.body()), "--repository ACCOUNT/NAME required: "
                                                        "the origin remote is no github.com address")
        self.assertIn("ACCOUNT/NAME required, not game", self.refused(self.body(), "--repository", "game"))

    def test_only_a_readable_issue_is_applied(self):
        self.checkout()
        for fields, reason in (({"pull_request": {"url": "u"}},
                                "account/game#5 is a pull request; name the number of a submission issue"),
                               ({"number": 6}, "account/game#5: the issue cannot be read (the answer holds no such issue)"),
                               ({"user": None}, "account/game#5: the issue names no author")):
            with self.subTest(reason=reason):
                self.assertEqual(self.refused(self.body(), **fields), reason)

    def test_options_that_exclude_each_other_are_refused(self):
        self.checkout()
        self.assertIn("--check only validates", self.refused(self.body(), "--check", "--commit"))
        self.assertIn("positive issue number", self.refused(self.body(), "--issue", "0"))

    def test_the_default_directory_is_new_and_printed(self):
        directory = self.out.parent / "new"
        directory.mkdir()
        command = lambda *argv: (0, "")   # noqa: E731
        issue = lambda *args: {"number": 5, "body": "", "user": {"login": "contributor"}}   # noqa: E731
        from gen3tl.project import Registry
        with patch("tempfile.mkdtemp", return_value=str(directory)), \
                contextlib.redirect_stdout(io.StringIO()) as self.log:
            self.assertEqual(submissionissue.run(5, Registry(self.root, "", "", ()), command,
                                                 repository="account/game", read=issue), 1)
        self.assertEqual(self.printed("out"), [str(directory)])
        self.assertTrue((directory / "comment.md").is_file())

class ReadIssueTest(unittest.TestCase):
    """The request to GitHub, its answer given by the test."""

    def ask(self, answer, **environment):
        with patch.dict(os.environ, environment), patch("urllib.request.urlopen", side_effect=answer) as opened:
            for name in {"GH_TOKEN", "GITHUB_TOKEN"} - set(environment):
                os.environ.pop(name, None)
            try:
                return submissionissue.read_issue("account/game", 5), opened.call_args.args[0]
            except ValueError as exc:
                return str(exc), opened.call_args.args[0]

    def test_the_request_names_the_issue_and_carries_the_token(self):
        answer = lambda *args, **options: io.BytesIO(json.dumps({"number": 5}).encode())   # noqa: E731
        for environment, header in (({}, None), ({"GH_TOKEN": "a"}, "Bearer a"), ({"GITHUB_TOKEN": "b"}, "Bearer b")):
            with self.subTest(environment=environment):
                issue, request = self.ask(answer, **environment)
                self.assertEqual(issue, {"number": 5})
                self.assertEqual(request.full_url, "https://api.github.com/repos/account/game/issues/5")
                self.assertEqual(request.get_header("Authorization"), header)

    def test_an_unreadable_issue_states_why(self):
        missing = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO())
        self.addCleanup(missing.close)
        for answer, reason in ((missing, "HTTP Error 404: Not Found"),
                               (lambda *args, **options: io.BytesIO(b"<html>"), "Expecting value")):
            with self.subTest(reason=reason):
                text, _ = self.ask(answer)
                self.assertTrue(text.startswith(f"account/game#5: the issue cannot be read ({reason}"), text)
