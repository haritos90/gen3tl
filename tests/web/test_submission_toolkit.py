import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_roots import TEST_ROOT
from submission_support import Checkout, form
from gen3tl.catalog.po import PoEntry, read, write
from gen3tl.check import commitmsg
from gen3tl.cli import main as cli
from gen3tl.lang import langpack
from gen3tl.profile.profile import Profile
from gen3tl.web import editorfonts, exportenvelope, sitecatalog, submissionissue

SITE_EXPORT = TEST_ROOT / "fixtures" / "site-export.json"

class ToolkitSubmission(Checkout):
    """The command in a toolkit tree: a checkout without projects."""

    def submit(self, export, *options):
        issue = {"number": 9, "body": form(export), "user": {"login": "contributor"}}
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        self.out = Path(out.name).resolve()
        with contextlib.chdir(self.root), patch.object(submissionissue, "read_issue", return_value=issue), \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as self.log:
            return cli.main(["web", "submission", "--issue", "9", "--out", str(self.out), *options])

    def answer(self, name):
        return (self.out / name).read_text(encoding="utf-8")

    def printed(self, label):
        lead = f"{label:<12} "
        return [text.removeprefix(lead) for text in self.log.getvalue().splitlines() if text.startswith(lead)]

class ToolkitSiteSubmissionTest(ToolkitSubmission, unittest.TestCase):
    """A site catalog submission in a toolkit tree: no projects.toml, web/i18n under the root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        web = self.root / "web"
        self.i18n = web / "i18n"
        self.i18n.mkdir(parents=True)
        (web / "js").mkdir()
        (web / "index.html").write_text('<p data-ui="Patch"></p><p data-ui="Home"></p>', encoding="utf-8")
        (web / "js/pick.js").write_text('t("Loading {game}…")', encoding="utf-8")
        self.entries = [PoEntry("site:Patch", "Patch", "Патч", extracted=["index.html"]),
                        PoEntry("site:Loading {game}…", "Loading {game}…", "", extracted=["js/pick.js"]),
                        PoEntry("site:Home", "Home", "Дом", extracted=["index.html"])]
        self.site = self.catalog("xx", self.entries)
        self.before = self.site.read_bytes()
        for name, value in (("CATALOGS", self.i18n), ("WEB", web)):
            self.enterContext(patch.object(sitecatalog, name, value))
        self.enterContext(patch.object(cli.web, "_fixture_data", return_value=[]))

    def catalog(self, code, entries):
        target = self.i18n / f"{code}.po"
        write(target, entries, {"Project-Id-Version": "site", "Language": code, "Content-Type": "text/plain; charset=UTF-8"})
        return target

    def test_check_mode_describes_the_site_export_and_writes_nothing(self):
        self.checkout()
        self.assertEqual(self.submit(SITE_EXPORT.read_text(encoding="utf-8"), "--check"), 0)
        self.assertEqual((self.printed("status"), self.printed("project"), self.printed("file")),
                         (["checked"], ["site/xx"], ["web/i18n/xx.po"]))
        for part in ("Site interface texts submitted with the editor in #9.", "- Site catalog: `web/i18n/xx.po`"):
            self.assertIn(part, self.answer("summary.md"))
        self.assertEqual(self.site.read_bytes(), self.before)

    def test_a_site_export_is_committed_after_the_catalog_check(self):
        self.checkout()
        self.assertEqual(self.submit(SITE_EXPORT.read_text(encoding="utf-8"), "--commit"), 0)
        _, entries = read(self.site)
        self.assertEqual([(e.msgid, e.msgstr) for e in entries],
                         [("Patch", "Патч"), ("Loading {game}…", "Загрузка {game}…"), ("Home", "Главная")])
        self.assertEqual(self.git("show", "--format=%s", "--name-only", "HEAD").split("\n\n"),
                         ["fix(site): apply editor submission (#9)", "web/i18n/xx.po\n"])
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_sync_that_changes_another_catalog_refuses_the_submission(self):
        other = self.catalog("yy", self.entries[:1])
        self.checkout()
        before = other.read_bytes()
        self.assertEqual(self.submit(SITE_EXPORT.read_text(encoding="utf-8"), "--commit"), 1)
        self.assertEqual(self.printed("error"),
                         ["web site-catalog --sync would change more than the submitted catalog"])
        self.assertEqual(self.printed("output"), ["web/i18n/xx.po", "web/i18n/yy.po"])
        self.assertEqual((self.site.read_bytes(), other.read_bytes()), (self.before, before))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_game_export_is_refused_in_the_toolkit(self):
        self.checkout()
        export = {"profile": "test-1.0", "language": "xx", "entries": [{"id": "a", "translation": "b"}]}
        self.assertEqual(self.submit(json.dumps(export)), 1)
        self.assertIn("test-1.0/xx is not a translation project of this repository", self.answer("comment.md"))

    def test_web_import_dry_run_runs_without_a_project(self):
        export = self.root / "site-export.json"
        export.write_text(SITE_EXPORT.read_text(encoding="utf-8"), encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as log:
                status = cli.main(["web", "import", str(export), "--dry-run"])
        finally:
            os.chdir(previous)
        self.assertEqual(status, 0, log.getvalue())
        self.assertIn("planned", log.getvalue())

    def test_web_import_of_a_game_export_without_a_project_is_refused(self):
        export = self.root / "game-export.json"
        export.write_text(json.dumps({"profile": "test-1.0", "language": "xx", "entries": []}), encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as log:
                status = cli.main(["web", "import", str(export), "--dry-run"])
        finally:
            os.chdir(previous)
        self.assertEqual(status, 1)
        self.assertIn("needs a translation project", log.getvalue())

class ToolkitPackSubmissionTest(ToolkitSubmission, unittest.TestCase):
    """A glyph export without game texts, imported into the language pack."""

    ART = ("# test art\n"
           "glyph Б width 6\n"
           "______\n______\n______\n#####s\n#sssss\n#s____\n####s_\n#sss#s\n"
           "#s__#s\n#s__#s\n####ss\nsssss_\n______\n______\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        fonts = self.root / "assets/lang/xx/fonts"
        fonts.mkdir(parents=True)
        (self.root / "assets/lang/xx/charmap.tsv").write_text("char\tbyte\tsource\nБ\t40\tglyph\n",
                                                              encoding="utf-8")
        self.art = fonts / "main.txt"
        self.art.write_text(self.ART, encoding="utf-8")
        self.original = self.art.read_text(encoding="utf-8")
        fake = Profile({"rom": {"sha1": "ab" * 20},
                        "font": [{"name": "font0", "glyphs": 0, "widths": 0, "count": 256}],
                        "font_style": {"style": "main", "cell_height": 14}}, self.root / "test-1.0.toml")
        for target, name, value in ((Profile, "by_name", lambda name: fake), (editorfonts, "TOOLKIT_ROOT", self.root),
                                    (langpack, "TOOLKIT_ROOT", self.root)):
            self.enterContext(patch.object(target, name, value))
        self.checkout()

    def export(self):
        """An editor export whose glyph record redraws one shadow pixel away."""
        from gen3tl.web.editorfonts import art_rows, parse_art
        glyph = parse_art(self.art.read_text(encoding="utf-8"), 14, 0)["Б"]
        rows = art_rows(glyph, 0, 14)
        changed = list(rows)
        at = next(i for i, row in enumerate(rows) if "s" in row)
        changed[at] = changed[at][::-1].replace("s", "_", 1)[::-1]   # missing shadows are allowed
        return json.dumps({"profile": "test-1.0", "language": "xx", "entries": [],
                           "glyphs": [{"style": "main", "char": "Б", "width": glyph.width,
                                       "rows": changed, "base": {"width": glyph.width, "rows": rows}}]})

    def test_a_glyph_export_is_committed_to_the_pack_art(self):
        self.assertEqual(self.submit(self.export(), "--check"), 0)
        self.assertEqual(self.printed("glyphs"), ["1 glyphs"])
        self.assertEqual(self.art.read_text(encoding="utf-8"), self.original)
        self.assertEqual(self.submit(self.export(), "--commit"), 0)
        self.assertNotEqual(self.art.read_text(encoding="utf-8"), self.original)
        self.assertEqual(self.printed("file"), ["assets/lang/xx/fonts/main.txt"])
        self.assertEqual(self.git("show", "--format=", "--name-only", "HEAD"), "assets/lang/xx/fonts/main.txt\n")
        message = self.git("log", "-1", "--format=%B")
        self.assertEqual(commitmsg.problems(message), [])
        self.assertTrue(message.startswith("fix(lang): apply editor submission (#9)\n\n"
                                           "Language pack edits submitted with the editor in #9.\n\n"
                                           "- Project: `test-1.0/xx`\n- Glyph redraws: 1, written to the pack art\n"))
        self.assertTrue(message.rstrip().endswith("\n- Closes #9"))

    def test_a_versioned_glyph_export_reaches_the_pack(self):
        doc = {**json.loads(self.export()), "version": exportenvelope.VERSION}
        self.assertEqual(self.submit(json.dumps(doc)), 0)
        self.assertNotEqual(self.art.read_text(encoding="utf-8"), self.original)

    def test_a_glyph_export_the_import_refuses_changes_no_file(self):
        doc = json.loads(self.export())
        doc["glyphs"][0]["base"]["width"] += 1
        self.assertEqual(self.submit(json.dumps(doc), "--commit"), 1)
        self.assertEqual(self.printed("error"), ["web import (dry run) refuses the export"])
        self.assertTrue(self.printed("output"))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_pack_export_names_plain_identifiers(self):
        doc = {**json.loads(self.export()), "language": "../xx"}
        self.assertEqual(self.submit(json.dumps(doc)), 1)
        self.assertIn("no valid profile and language", self.answer("comment.md"))

    def test_a_pack_export_cannot_bypass_envelope_validation(self):
        original = json.loads(self.export())
        major, minor, patch_version = map(int, exportenvelope.VERSION.split("."))
        unsupported = f"{major + 1}.0.0"
        cases = [(dict(original, version=unsupported), unsupported, "unsupported major version")]
        for version in (None, f"{major}.{minor + 1}.{patch_version}"):
            doc = {key: value for key, value in original.items() if key != "language"}
            if version:
                doc["version"] = version
            cases.append((doc, version or exportenvelope.VERSION, "missing required field: language"))
        for doc, version, reason in cases:
            with self.subTest(version=version, reason=reason):
                self.assertEqual(self.submit(json.dumps(doc)), 1)
                self.assertEqual(self.art.read_text(encoding="utf-8"), self.original)
                self.assertIn(f'version "{version}"; supported {exportenvelope.VERSION}: {reason}', self.answer("comment.md"))
