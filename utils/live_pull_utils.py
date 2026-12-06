"""The steps every `uv run <store> pull` shares: bring a live copy the Studio's dashboard edits into git, from the laptop, over the dashboard's API
(no SSH). Each command reads the live copy, compares it with origin/main, shows the diff, and on a yes writes the files on a new branch in its own
worktree, commits through the pre-commit hook, checks the description with pr-refs, and opens a pull request. Nothing on the Studio changes."""

import difflib
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import httpx
from dotenv import load_dotenv

from dashboard.settings import DASHBOARD_PORT
from pr_references.references import Reference, TextAnchor

PROJECT_DIR = Path(__file__).resolve().parent.parent
STUDIO_HOST_VARIABLE = "STUDIO_HOST"
REQUEST_TIMEOUT_SECONDS = 10.0
BASE = "origin/main"


class PullRefused(Exception):
    pass


class PullRequestDraft(NamedTuple):
    branch_prefix: str
    files: dict[Path, str]  # path in the repository → its new text
    title: str
    commit_message: str
    body: Callable[[Path], str]  # given the worktree holding the written files, so its references point at real lines


def studio_host_or_exit(command: str, studio: str | None) -> str:
    load_dotenv(PROJECT_DIR / ".env")
    studio_host = studio or os.environ.get(STUDIO_HOST_VARIABLE)
    if not studio_host:
        sys.exit(f"{command}: name the Studio with --studio, such as --studio 192.168.1.162, or set {STUDIO_HOST_VARIABLE} in .env")
    return studio_host


def studio_reader(studio_host: str) -> httpx.Client:
    return httpx.Client(base_url=dashboard_url(studio_host), timeout=REQUEST_TIMEOUT_SECONDS)


def dashboard_url(studio_host: str) -> str:
    return f"http://{studio_host}:{DASHBOARD_PORT}"


def studio_json(client: httpx.Client, path: str) -> list | dict:
    response = client.get(path)
    response.raise_for_status()
    return response.json()


def fetch_main() -> None:
    git_in(PROJECT_DIR, "fetch", "--quiet", "origin")


def text_on_main(path: Path) -> str | None:
    shown = subprocess.run(["git", "-C", str(PROJECT_DIR), "show", f"{BASE}:{path}"], capture_output=True, text=True)
    return shown.stdout if shown.returncode == 0 else None


def file_diff(path: Path, before: str | None, after: str) -> str:
    before_lines = before.splitlines(keepends=True) if before else []
    return "".join(difflib.unified_diff(before_lines, after.splitlines(keepends=True), f"a/{path}", f"b/{path}"))


def confirmed(assume_yes: bool) -> bool:
    return assume_yes or input("Open a pull request with these changes? [y/N] ").strip().lower() == "y"


def open_pull_request(draft: PullRequestDraft) -> str:
    branch = f"{draft.branch_prefix}-{datetime.now():%Y%m%d-%H%M%S}"
    worktree = worktrees_dir() / branch
    git_in(PROJECT_DIR, "worktree", "add", "--quiet", "-b", branch, str(worktree), BASE)
    try:
        url = commit_and_publish(draft, worktree, branch)
    except subprocess.CalledProcessError as error:
        raise PullRefused(f"{' '.join(error.cmd[:4])} failed (above); the change is left in {worktree} on branch {branch} to fix or delete") from error
    git_in(PROJECT_DIR, "worktree", "remove", str(worktree))
    return url


def commit_and_publish(draft: PullRequestDraft, worktree: Path, branch: str) -> str:
    subprocess.run([str(worktree / "scripts" / "dev_setup.sh")], cwd=worktree, check=True)
    for path, text in draft.files.items():
        (worktree / path).parent.mkdir(parents=True, exist_ok=True)
        (worktree / path).write_text(text)
    git_in(worktree, "add", *(str(path) for path in draft.files))
    subprocess.run(["git", "-C", str(worktree), "commit", "--quiet", "-m", draft.commit_message], check=True)
    return publish(worktree, branch, draft.body(worktree), draft.title)


def publish(worktree: Path, branch: str, body: str, title: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as body_file:
        body_file.write(body)
    for check in ("check", "lint"):
        subprocess.run(["uv", "run", "pr-refs", check, body_file.name], cwd=worktree, check=True)
    git_in(worktree, "push", "--quiet", "-u", "origin", branch)
    created = subprocess.run(["gh", "pr", "create", "--base", "main", "--head", branch, "--title", title, "--body-file", body_file.name], cwd=worktree, check=True, capture_output=True, text=True)
    return created.stdout.strip()


def worktrees_dir() -> Path:
    """Beside the main checkout, wherever this command runs from: ~/code/home_assistant-worktrees for ~/code/home_assistant."""
    main_checkout = Path(git_in(PROJECT_DIR, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    return main_checkout.parent / f"{main_checkout.name}-worktrees"


def git_in(directory: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True).stdout.strip()


def line_reference(path: Path, text: str, lines: list[str]) -> str:
    """A pr-refs reference to the first line holding the text, which must not contain a double quote."""
    line_number = next(number for number, line in enumerate(lines, start=1) if text in line)
    return Reference(TextAnchor(path, text), line_number, line_number).render()
