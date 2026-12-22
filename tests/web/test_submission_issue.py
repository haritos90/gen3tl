"""A submission issue read from GitHub and applied to a checkout."""

import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import submission_support
import test_prcheck
from submission_support import form
from gen3tl.catalog.po import read
from gen3tl.cli import main as cli
from gen3tl.profile.profile import Profile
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

    def test_a_passing_review_is_reported_with_and_without_a_commit(self):
        self.checkout()
        for options in ((), ("--commit",)):
            with self.subTest(options=options):
                self.git("checkout", "-q", "--", ".")
                self.reviews.clear()
                self.assertEqual(self.submit(self.body(), *options), 0)
                self.assertEqual(self.reviews, [("HEAD", self.out / "check")])
                self.assertEqual(self.printed("report"), [str(self.out / "check/report.md")])
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD").split(), ["translation/po/map.po"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_failed_review_refuses_the_submission_and_keeps_the_report(self):
        self.checkout()
        base = self.head()

        def failing(args):
            self.review(args)
            folder = self.reviews[-1][1]
            (folder / "report.md").write_text(
                "| test/xx | s0000100 | map.po | 1 / 2 | 90 / 60 | error: line too wide<br>[before](a.png) |\n"
                "\n## Project checks\n\n- check po: passed; QA: 0 errors\n", encoding="utf-8")
            (folder / "a.png").write_bytes(b"preview")
            print("errors       1 errors")
            return 1

        with patch.dict(cli.COMMANDS, {"check pr": failing}):
            for options in ((), ("--commit",)):
                with self.subTest(options=options):
                    self.assertEqual(self.submit(self.body(), *options), 1)
                    self.assertEqual((self.head(), self.git("status", "--porcelain")), (base, ""))
                    self.assertEqual(self.printed("error"), ["check pr fails on the changed catalog"])
                    comment = self.answer("comment.md")
                    self.assertIn("cannot be applied: check pr fails on the changed catalog.\n\n```text\n"
                                  "s0000100: line too wide (lines 1 / 2; width 90 / 60 px)\nerrors", comment)
                    self.assertFalse((self.out / "commit.txt").exists())
                    self.assertEqual((self.out / "check/a.png").read_bytes(), b"preview")
                    self.assertIn("s0000100", self.answer("check/report.md"))

    def test_a_missing_report_refuses_the_submission(self):
        self.checkout()
        with patch.dict(cli.COMMANDS, {"check pr": lambda args: 0}):
            self.assertEqual(self.submit(self.body(), "--commit"), 1)
        self.assertEqual(self.printed("error"), ["check pr writes no review report"])
        self.assertEqual(self.git("status", "--porcelain"), "")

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

class MeasuredSubmissionTest(submission_support.Checkout, unittest.TestCase):
    """Submissions measured by the real `check pr`."""

    def setUp(self):
        project = test_prcheck.PrCheckTest()
        self.addCleanup(project.doCleanups)
        project.setUp()
        self.root, self.profile, self.catalog = project.root, project.profile, project.po / "map.po"
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        self.out = Path(out.name).resolve()

    def submit(self, translation):
        entry = {"id": "s0000200", "base": "Другой текст", "translation": translation}
        body = form(json.dumps({"language": "ru", "profile": "test", "entries": [entry]}, ensure_ascii=False))
        issue = {"number": 5, "body": body, "user": {"login": "contributor"}}
        with patch.object(submissionissue, "read_issue", return_value=issue), \
                patch.object(Profile, "by_name", return_value=self.profile), \
                patch.object(Profile, "load_rom", side_effect=AssertionError("ROM access forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as log:
            status = cli.main(["--project-root", str(self.root), "web", "submission", "--issue", "5",
                               "--repository", "account/game", "--out", str(self.out)])
        return status, log.getvalue()

    def test_a_fitting_line_is_applied(self):
        status, log = self.submit("Да")
        self.assertEqual(status, 0, log)
        self.assertIn(f"report       {self.out / 'check/report.md'}\n", log)
        self.assertEqual(self.git("diff", "--name-only").split(), ["translation/po/map.po"])

    def test_an_overflowing_line_is_refused_by_name(self):
        before = self.catalog.read_bytes()
        status, log = self.submit("Оченьдлиннаястрокабезпробелов")
        self.assertEqual(status, 1, log)
        self.assertEqual(self.catalog.read_bytes(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        comment = (self.out / "comment.md").read_text(encoding="utf-8")
        self.assertIn("check pr fails on the changed catalog", comment)
        self.assertEqual(comment.count("s0000200: line too wide"), 1, comment)
        self.assertNotIn(str(self.out), comment)
        self.assertEqual(len(list((self.out / "check").glob("*.png"))), 2)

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
