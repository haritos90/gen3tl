"""A submission issue on GitHub: read, applied to the checkout, checked and committed."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ..core.terminal import CommandError, line
from . import sitecatalog, submission
from .submission import Invalid, Submission

API = "https://api.github.com/repos/{repository}/issues/{number}"
REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
ORIGIN = re.compile(r"(?:https://(?:[^/@]+@)?github\.com/|(?:ssh://)?git@github\.com[:/])"
                    r"([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?")
TAIL = 40   # lines of a failed check shown
TEXTS = ("comment.md", "commit.txt", "summary.md", "check/report.md")


class Failed(Invalid):
    """Changes a check refuses, with the output of the check."""

    def __init__(self, reason: str, log: str, findings=()):
        super().__init__(reason)
        self.log = "\n".join([*findings, *log.rstrip("\n").split("\n")[-TAIL:]])


class Kept:
    """The bytes of the files an application may change, for their restoration."""

    def __init__(self, paths):
        self.paths = paths   # lists the files as they are now
        self.before = self._read()

    def _read(self) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in self.paths() if path.is_file()}

    def changed(self) -> list[Path]:
        now = self._read()
        return sorted(path for path in now.keys() | self.before.keys() if now.get(path) != self.before.get(path))

    def restore(self) -> None:
        for path in self.changed():
            if path in self.before:
                path.write_bytes(self.before[path])
            else:
                path.unlink()


def _git(root: Path, *args: str) -> str:
    run = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if run.returncode:
        raise ValueError(f"git {args[0]} failed: {(run.stderr or run.stdout).strip()}")
    return run.stdout


def origin(root: Path) -> str | None:
    """The github.com repository of the origin remote, None for another address."""
    try:
        url = _git(root, "remote", "get-url", "origin").strip()
    except ValueError:
        return None
    match = ORIGIN.fullmatch(url)
    return match.group(1) if match else None


def read_issue(repository: str, number: int) -> dict:
    """An issue as the GitHub REST API answers it."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "gen3tl-submission"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(API.format(repository=repository, number=number), headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{repository}#{number}: the issue cannot be read ({exc})") from None


def _issue(repository: str, number: int, read) -> tuple[str, str]:
    """The body and the author of a submission issue."""
    name = f"{repository}#{number}"
    issue = (read or read_issue)(repository, number)
    if not isinstance(issue, dict) or issue.get("number") != number:
        raise ValueError(f"{name}: the issue cannot be read (the answer holds no such issue)")
    if issue.get("pull_request") is not None:
        raise ValueError(f"{name} is a pull request; name the number of a submission issue")
    login = (issue.get("user") or {}).get("login")
    if not isinstance(login, str) or not login:
        raise ValueError(f"{name}: the issue names no author")
    body = issue.get("body")
    return body if isinstance(body, str) else "", login


def _passed(command, reason: str, *argv) -> str:
    """The output of a toolkit command, its failure as a refusal."""
    status, log = command(*argv)
    if status:
        raise Failed(reason, log)
    return log


def _verify_site(result: Submission, registry, command, kept: Kept) -> None:
    """The catalog check of a site submission."""
    with tempfile.TemporaryDirectory() as data:
        if registry.projects:   # rendering the catalog checks it
            _passed(command, "the site catalog check (web site-catalog) fails on the changed catalog",
                    "web", "site-catalog", "--data", data)
            return
        _passed(command, "the site catalog check (web site-catalog --sync) fails",
                "web", "site-catalog", "--sync", "--data", data)
    changed = [path.resolve().relative_to(registry.root) for path in kept.changed()]
    if set(changed) - set(result.files):
        raise Failed("web site-catalog --sync would change more than the submitted catalog",
                     "\n".join(path.as_posix() for path in changed))


def _reviewed(result: Submission) -> bool:
    """Whether a maintainer reads the review report before the commit."""
    return bool(result.engine_rules or result.note_changes)


def _verify_game(result: Submission, registry, command, out: Path) -> None:
    """The catalog check of a game submission, its term index and its review report."""
    game = ("--profile", result.profile, "--lang", result.language)
    _passed(command, "check po fails on the changed catalog", *game, "check", "po")
    if result.index:
        _passed(command, "lang index fails on the changed catalog", *game, "lang", "index")
    status, log = command(*game, "check", "pr", "--base", "HEAD", "--out", out / "check")
    if status and not _reviewed(result):
        from ..catalog import keys
        from ..check.prcheck import failures
        from ..profile.profile import Profile
        key = keys.load(Profile.by_name(result.profile).sha1, registry.root).key
        raise Failed("check pr fails on the changed catalog", log, failures(out / "check", key))
    report = out / "check/report.md"
    if not report.is_file() or not report.stat().st_size:
        raise Failed("check pr writes no review report", log)


def _pack_only(doc: dict) -> bool:
    """Whether an export holds language pack edits alone."""
    return (doc["profile"] != sitecatalog.SITE and not any(doc.get(key) for key in ("entries", "terms", "pictures"))
            and any(doc.get(key) for key in ("glyphs", "keyboard")))


def _apply_pack(export: Path, doc: dict, registry, command, check: bool) -> Submission:
    """Import the glyph and keyboard edits of an export into the language pack."""
    from ..project.manifest import IDENTIFIER
    from .editorfonts import pack_root
    profile, language = doc["profile"], doc["language"]
    if not all(IDENTIFIER.fullmatch(name) for name in (profile, language)):
        raise Invalid("the export names no valid profile and language")
    packs = pack_root(None).resolve()
    if not packs.is_relative_to(registry.root):
        raise Invalid("the language packs are not part of this repository")
    argv = ("--profile", profile, "--lang", language, "web", "import", export)
    _passed(command, "web import (dry run) refuses the export", *argv, "--dry-run")
    keyboard = doc.get("keyboard") or {}
    result = Submission(profile, language, hashlib.sha256(export.read_bytes()).hexdigest(),
                        remarks=submission.remarks(doc), glyphs=len(doc.get("glyphs") or []),
                        keys=len(keyboard.get("rows") or {}) + (keyboard.get("pages") is not None))
    if check:
        return result
    kept = Kept(lambda: packs.rglob("*"))
    try:
        log = _passed(command, "web import refuses the export", *argv)
        changed = kept.changed()
        result.files = [path.relative_to(registry.root) for path in changed]
        if not changed:
            raise Failed("web import wrote no pack files", log)
        if not all(path.is_relative_to(packs / language) for path in changed):
            raise Failed("web import would change more than the submitted pack",
                         "\n".join(path.as_posix() for path in result.files))
    except BaseException:
        kept.restore()
        raise
    return result


def _apply(export: Path, body: str, author: str, registry, command, out: Path, check: bool) -> Submission:
    """Validate the export, write its changes and check them; a failure restores every file."""
    doc = submission.parse(export.read_bytes())
    if not registry.projects and _pack_only(doc):   # the toolkit's own submissions
        return _apply_pack(export, doc, registry, command, check)
    links = submission.picture_links(body)
    stamp = {"author": author, "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    result = submission.apply(export, registry, True, links, **stamp)
    if check:
        return result
    site = result.profile == sitecatalog.SITE
    planned = [registry.root / path for path in result.files]
    kept = Kept((lambda: sitecatalog.catalogs().values()) if site else lambda: planned)
    try:
        result = submission.apply(export, registry, False, links, **stamp)
        if site:
            _verify_site(result, registry, command, kept)
        else:
            _verify_game(result, registry, command, out)
    except BaseException:
        kept.restore()
        raise
    return result


def _refuse(exc: ValueError, root: Path, out: Path) -> int:
    """Write and print why the submission is refused."""
    from .notechanges import Refused
    inert, failed = isinstance(exc, Refused), isinstance(exc, Failed)
    reason = str(exc) if inert else str(exc).rstrip(".")
    comment = out / "comment.md"
    text = submission.check_refusal(reason, exc.log) if failed else submission.refusal(reason, inert)
    for folder in (root, out):   # the issue shows no local folder
        text = text.replace(f"{folder}{os.sep}", "")
    comment.write_text(text, encoding="utf-8")
    line("status", "invalid")
    for entry in exc.log.split("\n") if failed else ():
        line("output", entry)
    line("comment", comment)
    line("error", " ".join(reason.split()) if inert else reason)
    return 1


def _describe(result: Submission, check: bool) -> None:
    """Print what the submission changes."""
    line("status", "checked" if check else "applied")
    if result.glyphs or result.keys:
        line("glyphs", f"{result.glyphs} glyphs")
        line("keyboard", f"{result.keys} changes")
    else:
        line("changed", f"{len(result.changed)} entries")
    if result.terms:
        line("terms", f"{len(result.terms)} terms")
        line("renamed", f"{result.renamed} lines")
    if result.pictures:
        line("pictures", f"{len(result.pictures)} pictures")
    if result.engine_rules:
        line("rules", len(result.engine_rules))
    if result.note_changes:
        line("note proposals", len(result.note_changes))
    line("project", f"{result.profile}/{result.language}")
    for path in result.files:
        line("file", path.as_posix())


def run(number: int, registry, command, *, repository: str | None = None, out: Path | None = None,
        check: bool = False, commit: bool = False, read=None, fetch=None) -> int:
    """Apply the submission of issue `number`, its texts under `out`.

    `command` runs a toolkit command and returns its status and output. `read` answers an issue and `fetch`
    an attached export in place of GitHub.
    """
    root = registry.root
    repository = repository or origin(root)
    if repository is None:
        raise CommandError("--repository ACCOUNT/NAME required: the origin remote is no github.com address")
    if not REPOSITORY.fullmatch(repository):
        raise CommandError(f"--repository: ACCOUNT/NAME required, not {repository}")
    if commit and (dirty := _git(root, "status", "--porcelain").splitlines()):
        raise ValueError(f"--commit needs a clean working tree; uncommitted: {', '.join(x[3:] for x in dirty[:5])}"
                         + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else ""))
    body, author = _issue(repository, number, read)
    out = Path(out).resolve() if out else Path(tempfile.mkdtemp(prefix="gen3tl-submission-")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    for name in TEXTS:   # an earlier run may have left them
        (out / name).unlink(missing_ok=True)
    line("repository", repository)
    line("issue", f"#{number}")
    line("out", out)
    export = out / "export.json"
    try:
        export.write_bytes(submission.document(body, fetch))
        result = _apply(export, body, author, registry, command, out, check)
    except ValueError as exc:
        return _refuse(exc, root, out)
    message = out / "commit.txt"
    message.write_text(submission.commit_message(number, result), encoding="utf-8")
    (out / "summary.md").write_text(submission.summary(number, result), encoding="utf-8")
    _describe(result, check)
    line("summary", out / "summary.md")
    line("message", message)
    if check:
        return 0
    if result.profile != sitecatalog.SITE and not (result.glyphs or result.keys):
        line("report", out / "check/report.md")
    if _reviewed(result):
        line("commit", f"verify the report first, then commit with {message}")
    elif commit:
        try:
            _git(root, "add", "--", *(path.as_posix() for path in result.files))
            _git(root, "commit", "-q", "-F", str(message))
        except ValueError as exc:
            raise ValueError(f"{exc}; the applied changes stay in the working tree") from None
        line("commit", _git(root, "rev-parse", "HEAD").strip())
    return 0
