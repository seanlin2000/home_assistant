"""The deploy protocol that runs on the Mac mini (design doc 10 §3.8).

The laptop drives it over SSH:  python -m ops.deploy apply --ref SHA | rollback | mark-good SHA | clear-maintenance | status

`apply` raises the maintenance flag (so the health check stands down), fetches and checks out the exact commit, syncs the environments if the
lock changed, runs the tests, then derives the smallest set of restarts from what changed between the old and new commits, adding a restart for
each service whose environment's installed packages the sync actually changed. The rules table is
data and `plan_actions` is pure, so the tests pin it. Nothing here talks to the laptop: the smoke test and the decision to mark the commit good
or roll back happen on the laptop side (scripts/mini.sh), which is the only place that can see both ends.
"""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

from packaging.requirements import Requirement
from packaging.version import Version
from pydantic import BaseModel

from ops import paths
from utils import launchd_utils

PROJECT_DIR = Path(__file__).resolve().parent.parent
HEALTH_AGENT = "health"
MANIFEST = PROJECT_DIR / "custom_components" / "studio_assistant" / "manifest.json"
LOCK = PROJECT_DIR / "uv.lock"
PATH_WITH_BREW = "/opt/homebrew/bin:" + os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
SERVICES_SCRIPT = PROJECT_DIR / "scripts" / "services.sh"
AGENT_UNLOAD_TIMEOUT_SECONDS = 30
AGENT_UNLOAD_POLL_SECONDS = 0.5


class Rule(BaseModel):
    prefixes: tuple[str, ...]
    actions: tuple[str, ...]
    why: str


class Environment(NamedTuple):
    folder: str
    setup_script: str
    restarts: tuple[str, ...]  # the services that run from it


# A lock change can move packages in one environment and not the other (a speech-group bump leaves .venv alone), so each is restarted only when
# its sync changed what is installed.
ENVIRONMENTS = (
    Environment(".venv", "dev_setup.sh", ("restart:mcp", "restart:harness", "restart:dashboard", "restart:voice")),  # the voice's launcher and Kokoro
    Environment(".venv-speech", "speech_env.sh", ("restart:speech", "restart:voice")),  # OmniVoice
)


# Order matters twice: rules are matched in this order, and ACTION_ORDER below decides execution order. Each service's rule must cover every file
# its running process loaded and every config file it reads; tests/test_deploy_plan.py follows each service's imports and fails on a gap.
RULES: tuple[Rule, ...] = (
    Rule(
        prefixes=("uv.lock", "pyproject.toml"),
        actions=("sync_env",),
        why="dependencies changed: sync both environments, then restart the services of each one whose installed packages changed",
    ),
    Rule(
        prefixes=(
            "assistant_mcp/",
            "web_search_mcp/",
            "calculator_mcp/",
            "weather_mcp/",
            "wikipedia_mcp/",
            "sports_mcp/",
            "broadway_mcp/",
            "movies_mcp/",
            "reddit_mcp/",
            "restaurants_mcp/",
            "subway_mcp/",
            "stocks_mcp/",
            "price_tracking_mcp/",
            "updates_mcp/",
            "newsletters_mcp/",
            "assistant_core/",
            "utils/",
            "ops/__init__.py",
            "ops/paths.py",
        ),
        actions=("restart:mcp",),
        why="tool server code changed",
    ),
    Rule(
        prefixes=("assistant_core/", "assistant_service/", "config/harness.toml", "utils/", "ops/__init__.py", "ops/paths.py"),
        actions=("restart:harness",),
        why="the harness's code or settings changed",
    ),
    Rule(prefixes=("custom_components/", *paths.VENDORED_CORE_FILES), actions=("deploy_component",), why="the component or its vendored core changed"),
    Rule(
        prefixes=("config/serving.toml", "serving/", "scripts/strata_patches/"),
        actions=("restart:llama", "restart:harness"),
        why="the engine's settings, its launcher or Strata's patches changed; the harness reads the model's budget from them",
    ),
    Rule(
        prefixes=(
            "voice/",
            "voice_server/",
            "config/voice.toml",
            "config/voices/",
            "speech_server/",
            "serving/settings.py",
            "utils/pronunciation_utils.py",
            "utils/revisioned_store_utils.py",
            "utils/spoken_sentence_utils.py",
            "utils/engine_override_utils.py",
            "utils/gguf_utils.py",
            "assistant_core/__init__.py",
            "assistant_core/models.py",
            "assistant_service/__init__.py",
            "assistant_service/settings.py",
            "config/harness.toml",
            "config/serving.toml",
            "serving/__init__.py",
            "utils/__init__.py",
            "utils/http_access_utils.py",
            "utils/snapshot_utils.py",
            "utils/text_utils.py",
        ),
        actions=("restart:voice",),
        why="the voice's code, settings or reference clip changed, or code it imports (OmniVoice reuses the speech server's parts and makes the harness's fillers ahead)",
    ),
    Rule(
        prefixes=("config/voice.toml",),
        actions=("hand_voice_to_home_assistant",),
        why="the voice may have changed engine: Home Assistant re-reads its description and drops replies cached in the old voice",
    ),
    Rule(
        prefixes=(
            "speech_server/",
            "config/speech.toml",
            "scripts/speech_env.sh",
            "music/__init__.py",
            "music/settings.py",
            "music/store.py",
            "config/music.toml",
            "utils/revisioned_store_utils.py",
            "utils/snapshot_utils.py",
            "utils/text_utils.py",
            "serving/__init__.py",
            "serving/settings.py",
            "utils/__init__.py",
            "utils/engine_override_utils.py",
            "utils/gguf_utils.py",
        ),
        actions=("restart:speech",),
        why="the speech server's code or settings changed, or code it imports",
    ),
    Rule(
        prefixes=("config/music.toml", "music/", "scripts/ha_setup.py"),
        actions=("configure_music_in_home_assistant",),
        why="what the music step writes into Home Assistant changed: the ducking, latest-episode and shuffle automations, and which players Assist sees",
    ),
    Rule(prefixes=("scripts/services.sh",), actions=("reinstall_agents",), why="launchd definitions changed"),
    Rule(
        prefixes=("impersonate/requirements.txt", "scripts/impersonate_env.sh"),
        actions=("impersonate_env",),
        why="the sandboxed curl_cffi helper's requirements changed; the helper starts afresh for each refresh and answer, so nothing restarts",
    ),
    Rule(prefixes=("docker/searxng/",), actions=("restart_searxng",), why="SearXNG configuration changed"),
    Rule(prefixes=("config/tools.toml",), actions=("restart:harness",), why="the tools the harness may call changed; it reads them at start"),
    Rule(
        prefixes=(
            "dashboard/",
            "assistant_core/",
            "assistant_service/",
            "music/",
            "utils/",
            "ops/__init__.py",
            "ops/paths.py",
            "ops/ha_client.py",
            "ops/pipeline_runs.py",
            "serving/__init__.py",
            "serving/settings.py",
            "voice_server/__init__.py",
            "voice_server/settings.py",
            "web_search_mcp/",
            "wikipedia_mcp/",
            "config/harness.toml",
            "config/serving.toml",
            "config/voice.toml",
            "config/music",
        ),
        actions=("restart:dashboard",),
        why="the exchange dashboard's code, code it imports, or a config file it reads changed",
    ),
)
ACTION_ORDER = (
    "sync_env",
    "impersonate_env",
    "reinstall_agents",
    "restart:llama",
    "restart:mcp",
    "restart:harness",
    "restart:dashboard",
    "restart:voice",
    "restart:speech",
    "hand_voice_to_home_assistant",
    "restart_searxng",
    "deploy_component",
    "configure_music_in_home_assistant",  # after deploy_component, whose Home Assistant restart the music step waits out
)
# Actions that start the engine again; before them `serving check` must pass, or launchd would keep restarting a launch that refuses.
ENGINE_STARTS = {"restart:llama", "reinstall_agents"}
SERVING_CLI = PROJECT_DIR / ".venv" / "bin" / "serving"
STRATA_SCRIPT = PROJECT_DIR / "scripts" / "strata.sh"
SERVING_CHECK_TIMEOUT_SECONDS = 300
VOICE_HANDOFF_TIMEOUT_SECONDS = 420  # the voice check inside waits up to 300 s for a voice still loading  # hashes the model (about 47 GB), then checks Strata's install
# Under Strata the deploy runs the deployed commit's own strata.sh ensure, so Strata follows that commit's pin and folder: only a check when it already
# matches, an install when the folder is empty, an update when it is at another commit. A first install runs Strata's setup and builds its engine.
STRATA_ENSURE_TIMEOUT_SECONDS = 3600
RESTARTS_COVERED_BY_REINSTALL = {"restart:llama", "restart:mcp", "restart:harness", "restart:dashboard", "restart:voice", "restart:speech"}


class Plan(BaseModel):
    actions: list[str]
    reasons: dict[str, str]  # action -> the first rule that asked for it
    changed: list[str]


def plan_actions(changed_paths: Iterable[str]) -> Plan:
    changed = sorted(set(changed_paths))
    wanted: dict[str, str] = {}
    for path in changed:
        for rule in RULES:
            if any(path == prefix or path.startswith(prefix) for prefix in rule.prefixes):
                for action in rule.actions:
                    wanted.setdefault(action, f"{path}: {rule.why}")
    return ordered_plan(wanted, changed)


def plan_after_sync(plan: Plan, changed_environments: Iterable[Environment]) -> Plan:
    """The plan with a restart for every service whose environment the sync changed; a reinstall still covers them all."""
    wanted = dict(plan.reasons)
    for environment in changed_environments:
        for action in environment.restarts:
            wanted.setdefault(action, f"{environment.folder}: the sync changed its installed packages")
    return ordered_plan(wanted, plan.changed)


def ordered_plan(wanted: dict[str, str], changed: list[str]) -> Plan:
    if "reinstall_agents" in wanted:
        wanted = {action: why for action, why in wanted.items() if action not in RESTARTS_COVERED_BY_REINSTALL}
    ordered = [action for action in ACTION_ORDER if action in wanted]
    return Plan(actions=ordered, reasons={action: wanted[action] for action in ordered}, changed=changed)


def environments_changed(before: dict[str, frozenset[str]], after: dict[str, frozenset[str]]) -> list[Environment]:
    return [environment for environment in ENVIRONMENTS if before[environment.folder] != after[environment.folder]]


def installed_packages() -> dict[str, frozenset[str]]:
    """Per environment, its dist-info folder names, which carry each installed package's name and version; empty for one not made yet."""
    return {environment.folder: frozenset(path.name for path in (PROJECT_DIR / environment.folder).glob("lib/python*/site-packages/*.dist-info")) for environment in ENVIRONMENTS}


# ---------------------------------------------------------------- preflight


def manifest_lock_mismatches(manifest_text: str, lock_text: str) -> list[str]:
    """Design doc 09 §4: the component's manifest must ask Home Assistant for the versions the venv was tested with.

    Home Assistant installs the manifest's `requirements` into its own environment; if they drift from uv.lock, the vendored assistant_core runs
    against a pydantic or ollama it was never tested with."""
    locked = {package["name"].lower(): Version(package["version"]) for package in tomllib.loads(lock_text).get("package", []) if "version" in package}
    problems = []
    for spec in json.loads(manifest_text).get("requirements", []):
        requirement = Requirement(spec)
        name = requirement.name.lower()
        if name not in locked:
            problems.append(f"{spec}: not in uv.lock")
        elif not requirement.specifier.contains(locked[name], prereleases=True):
            problems.append(f"{spec}: uv.lock has {locked[name]}")
    return problems


def check_manifest_matches_lock() -> None:
    problems = manifest_lock_mismatches(MANIFEST.read_text(), LOCK.read_text())
    if problems:
        raise SystemExit("manifest.json disagrees with uv.lock: " + "; ".join(problems))


# ---------------------------------------------------------------- shell helpers


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(PROJECT_DIR), *args], check=True, capture_output=True, text=True).stdout.strip()


def run(cmd: list[str], timeout: int = 1800) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=PROJECT_DIR, env={**os.environ, "PATH": PATH_WITH_BREW}, timeout=timeout)


def tree_is_dirty() -> bool:
    return bool(git("status", "--porcelain", "--untracked-files=no"))


def execute(action: str) -> None:
    scripts = PROJECT_DIR / "scripts"
    if action == "sync_env":
        for environment in ENVIRONMENTS:
            run([str(scripts / environment.setup_script)])
    elif action == "impersonate_env":
        run([str(scripts / "impersonate_env.sh")])
    elif action == "reinstall_agents":
        retire_agents_the_checkout_does_not_list()
        run([str(scripts / "services.sh"), "install"])
    elif action.startswith("restart:"):
        run([str(scripts / "services.sh"), "restart", action.split(":", 1)[1]])
    elif action == "restart_searxng":
        run([str(scripts / "searxng.sh"), "restart"])
    elif action == "hand_voice_to_home_assistant":
        run([str(PROJECT_DIR / ".venv" / "bin" / "voice"), "handoff"], timeout=VOICE_HANDOFF_TIMEOUT_SECONDS)
    elif action == "deploy_component":
        run([str(PROJECT_DIR / ".venv" / "bin" / "python"), str(scripts / "deploy_component.py")])
    elif action == "configure_music_in_home_assistant":
        run([str(PROJECT_DIR / ".venv" / "bin" / "python"), str(scripts / "ha_setup.py"), "--only", "music"])
    else:
        raise ValueError(f"unknown action {action}")


def retire_agents_the_checkout_does_not_list() -> None:
    """An agent a newer commit added stays loaded when a deploy goes back to a commit that never heard of it: rolling back past the speech server
    would leave it holding port 10300 against the Whisper agent the old install starts. So before installing, unload and delete every agent of
    ours that the checked-out services.sh does not list."""
    for name in sorted(installed_agent_names() - services_listed_in(SERVICES_SCRIPT.read_text())):
        target = f"gui/{os.getuid()}/{paths.LAUNCHD_PREFIX}.{name}"
        subprocess.run(["launchctl", "bootout", target], capture_output=True)
        wait_until_agent_gone(target)
        (paths.LAUNCH_AGENTS_DIR / f"{paths.LAUNCHD_PREFIX}.{name}.plist").unlink(missing_ok=True)
        print(f"retired the {name} agent, which this commit's services.sh does not list", flush=True)


def wait_until_agent_gone(target: str) -> None:
    """bootout returns while launchd still holds the job (scripts/services.sh wait_until_unloaded): a retired server that still holds its port
    when the install starts the agent taking it over leaves that agent failing to bind. A job still there after the timeout is left to the
    install, which reports what fails."""
    deadline = time.monotonic() + AGENT_UNLOAD_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if subprocess.run(["launchctl", "print", target], capture_output=True).returncode != 0:
            return
        time.sleep(AGENT_UNLOAD_POLL_SECONDS)
    print(f"{target} still unloading after {AGENT_UNLOAD_TIMEOUT_SECONDS} s; installing anyway", flush=True)


def installed_agent_names() -> set[str]:
    return {path.name.removeprefix(f"{paths.LAUNCHD_PREFIX}.").removesuffix(".plist") for path in paths.LAUNCH_AGENTS_DIR.glob(f"{paths.LAUNCHD_PREFIX}.*.plist")}


def services_listed_in(services_script: str) -> set[str]:
    listed = re.search(r"^SERVICES=\(([^)]*)\)", services_script, re.MULTILINE)
    if listed is None:
        raise SystemExit("scripts/services.sh has no SERVICES=(...) line; refusing to guess which agents to keep")
    return set(listed.group(1).split())


def carry_out(actions: list[str]) -> list[str]:
    """Every action is tried even when one fails, so one failed step cannot leave the services after it stopped; the smoke test then decides
    whether the commit stays. Returns what failed."""
    failures = []
    for action in actions:
        try:
            execute(action)
        except subprocess.CalledProcessError as error:
            failures.append(f"{action} exited {error.returncode}")
    return failures


# ---------------------------------------------------------------- commands


def switch_to(ref: str, run_tests: bool, dry_run: bool) -> dict:
    """Check out `ref`, sync and test as needed, and carry out the plan. The plan covers everything between the commit last deployed and `ref`,
    not between the checkout and `ref`: a `git pull` moves the checkout without restarting anything. Returns a summary for the laptop to print."""
    paths.log_dir().mkdir(parents=True, exist_ok=True)
    if tree_is_dirty() and not dry_run:
        raise SystemExit("the checkout on this machine has local changes; refusing to deploy over them")
    checkout = git("rev-parse", "HEAD")
    old = deployed_commit(checkout)
    git("fetch", "--quiet", "origin")
    new = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    changed = git("diff", "--name-only", old, new).splitlines()
    plan = plan_actions(changed)
    summary = {"from": old, "to": new, "changed": len(changed), "plan": plan.actions, "reasons": plan.reasons, "tests": None, "applied": False}
    if checkout != old:
        summary["checkout_moved"] = f"the checkout was at {checkout[:10]}, but {old[:10]} is what was last deployed; planned from {old[:10]}"
    if dry_run or old == new == checkout and not plan.actions:
        summary["note"] = "already at this commit" if old == new == checkout else "dry run"
        return summary
    paths.maintenance_flag().touch()
    git("checkout", "--detach", "--quiet", new)
    ensured_strata = False
    try:
        if "sync_env" in plan.actions:
            packages_before = installed_packages()
            execute("sync_env")
            plan = plan_after_sync(plan, environments_changed(packages_before, installed_packages()))
            summary.update(plan=plan.actions, reasons=plan.reasons)
        check_manifest_matches_lock()
        if run_tests:
            run([str(PROJECT_DIR / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "-x"], timeout=900)
            summary["tests"] = "passed"
        if ENGINE_STARTS & set(plan.actions):
            ensured_strata = active_engine_here() == "strata"
            if ensured_strata:
                run([str(STRATA_SCRIPT), "ensure"], timeout=STRATA_ENSURE_TIMEOUT_SECONDS)
            run([str(SERVING_CLI), "check"], timeout=SERVING_CHECK_TIMEOUT_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, SystemExit) as error:
        git("checkout", "--detach", "--quiet", old)
        if "sync_env" in plan.actions:
            execute("sync_env")  # put the environment back with the old lock
        if ensured_strata:
            summary["strata"] = put_strata_back()
        summary["tests"] = f"failed: {error}"
        summary["note"] = f"aborted before any restart; checkout returned to {old[:10]}, the deployed commit; maintenance flag left set"
        return summary
    summary["failed_steps"] = carry_out([action for action in plan.actions if action != "sync_env"])
    summary["applied"] = True
    paths.applied_ref().write_text(new + "\n")
    return summary


def deployed_commit(checkout: str) -> str:
    """What is running: the commit whose restarts were last carried out. A rollback after a failed test question plans from there, so it reverses
    what the failed deploy restarted; planning from last_good_ref, which a failure never moves, would plan nothing and leave the new code running.
    A Mac deployed before applied_ref was kept falls back to last_good_ref, and one that has never deployed to its checkout."""
    for recorded in (paths.applied_ref(), paths.last_good_ref()):
        if recorded.exists():
            return recorded.read_text().strip()
    return checkout


def active_engine_here() -> str:
    """Asked of the checked-out commit's own CLI, since this process still runs the deploy code it started with."""
    return subprocess.run([str(SERVING_CLI), "engine"], cwd=PROJECT_DIR, capture_output=True, text=True, check=True, timeout=60).stdout.strip()


def put_strata_back() -> str:
    """After an abort, the old commit's strata.sh returns Strata to the old pin and folder, so a restart under the old checkout can launch it again. It
    changes nothing when the deploy did not move Strata."""
    if not STRATA_SCRIPT.exists():
        return "the old commit has no scripts/strata.sh; nothing to put back"
    try:
        run([str(STRATA_SCRIPT), "ensure"], timeout=STRATA_ENSURE_TIMEOUT_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        return f"not returned to the old pin ({error}); run scripts/strata.sh ensure"
    return "matches the old pin"


def with_lock(fn: Callable[[], dict]) -> dict:
    paths.log_dir().mkdir(parents=True, exist_ok=True)
    with paths.deploy_lock().open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another deploy is running on this machine") from None
        return fn()


def mark_good(ref: str) -> str:
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    paths.log_dir().mkdir(parents=True, exist_ok=True)
    paths.last_good_ref().write_text(sha + "\n")
    return sha


def hand_back_to_health_check() -> None:
    """Lowers the maintenance flag and wakes the health check, so whatever the deploy left for it (SearXNG started or stopped to match what the
    new commit needs, a service to restart) happens now rather than at its next five-minute run."""
    paths.maintenance_flag().unlink(missing_ok=True)
    launchd_utils.wake_agent(HEALTH_AGENT)


def status() -> dict:
    head = git("rev-parse", "HEAD")
    last_good = paths.last_good_ref().read_text().strip() if paths.last_good_ref().exists() else None
    return {
        "head": head,
        "head_subject": git("log", "-1", "--format=%s", head),
        "last_good_ref": last_good,
        "head_is_last_good": head == last_good,
        "maintenance": paths.maintenance_flag().exists(),
        "dirty": tree_is_dirty(),
        "manifest_lock_mismatches": manifest_lock_mismatches(MANIFEST.read_text(), LOCK.read_text()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy protocol on the assistant's Mac (driven by scripts/mini.sh from the laptop).")
    sub = parser.add_subparsers(dest="command", required=True)
    apply = sub.add_parser("apply", help="check out a commit, test it, restart what changed; leaves the maintenance flag set")
    apply.add_argument("--ref", required=True, help="commit SHA (or remote branch) to deploy")
    apply.add_argument("--skip-tests", action="store_true")
    apply.add_argument("--dry-run", action="store_true", help="print the plan without changing anything")
    sub.add_parser("rollback", help="return to last_good_ref and apply the reverse plan (tests skipped: that commit already passed)")
    good = sub.add_parser("mark-good", help="record a commit as the last known good")
    good.add_argument("ref")
    sub.add_parser("clear-maintenance", help="remove the maintenance flag so the health check may act again")
    sub.add_parser("status")
    args = parser.parse_args(argv)

    if args.command == "apply":
        result = with_lock(lambda: switch_to(args.ref, run_tests=not args.skip_tests, dry_run=args.dry_run))
    elif args.command == "rollback":
        if not paths.last_good_ref().exists():
            raise SystemExit("no last_good_ref recorded on this machine; nothing to roll back to")
        result = with_lock(lambda: switch_to(paths.last_good_ref().read_text().strip(), run_tests=False, dry_run=False))
    elif args.command == "mark-good":
        result = {"last_good_ref": mark_good(args.ref)}
    elif args.command == "clear-maintenance":
        hand_back_to_health_check()
        result = {"maintenance": False}
    else:
        result = status()
    print(json.dumps(result, indent=1))
    if args.command == "apply" and not result["applied"] and not args.dry_run and result.get("note") != "already at this commit":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
