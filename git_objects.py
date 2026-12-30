"""Fetch comparison objects into a new bare repository, never a worktree."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

STORE_PREFIX = ".change-detection-"
CREDENTIAL_HELPER = (
    '!f() { if test "$1" = get; then '
    'printf "%s\n" username=x-access-token "password=$DETECTION_TOKEN"; fi; }; f'
)


def validate_target() -> tuple[str, str, Path]:
    sha = os.environ["INPUT_SHA"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
        raise SystemExit("Change detection requires a full immutable source SHA")
    if os.environ["INPUT_HEAD"] and os.environ["INPUT_HEAD"] != sha:
        raise SystemExit("Detection head must match the checkout snapshot")
    repo = os.environ["INPUT_REPO"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[
        1
    ] in [
        ".",
        "..",
    ]:
        raise SystemExit("Invalid repository")
    value = os.environ["INPUT_PATH"]
    path = Path(value)
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
    if (
        not value
        or value != value.strip()
        or value.startswith("\ufeff")
        or value.endswith("\ufeff")
        or path.is_absolute()
        or any(part in ["", ".", ".."] for part in value.split("/"))
        or any(ord(c) < 32 for c in value)
    ):
        raise SystemExit("Invalid checkout path")
    resolved = (root / path).resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise SystemExit("Checkout path must resolve to a workspace subdirectory")
    if any(ord(c) < 32 for c in str(resolved)):
        raise SystemExit("Invalid resolved checkout path")
    version = subprocess.run(
        ["git", "--version"], check=True, capture_output=True, text=True
    ).stdout
    match = re.search(r"(\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (2, 28):
        raise SystemExit("Git 2.28 or newer is required for change detection")
    return sha, repo, resolved


def validate_event(repo: str, sha: str) -> None:
    """Preserve the pinned checkout guard for an explicit repository and full SHA."""
    event = os.environ.get("GITHUB_EVENT_NAME")
    if event not in ("pull_request_target", "workflow_run"):
        return
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    if not event_path:
        return
    try:
        payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise SystemExit("Could not read GitHub event metadata for change detection") from None

    def field(*keys: str) -> object:
        value = payload
        for key in keys:
            if not isinstance(value, dict):
                return None
            value = value.get(key)
        return value

    base_id = field("repository", "id")
    if type(base_id) not in (int, float):
        return
    if event == "pull_request_target":
        head_repository = ("pull_request", "head", "repo")
        snapshots = (
            field("pull_request", "head", "sha"),
            field("pull_request", "merge_commit_sha"),
        )
    else:
        trigger = field("workflow_run", "event")
        if not isinstance(trigger, str) or not trigger.startswith("pull_request"):
            return
        head_repository = ("workflow_run", "head_repository")
        # For a target-triggered run head_sha describes the base, not the PR.
        snapshots = (
            field("workflow_run", "head_commit", "id"),
            field("workflow_run", "head_sha") if trigger != "pull_request_target" else None,
        )

    head_id = field(*head_repository, "id")
    if type(head_id) not in (int, float) or head_id == base_id:
        return
    head_name = field(*head_repository, "full_name")
    # The old checkout always received the full SHA, so its PR-ref-pattern check never applied here.
    if (isinstance(head_name, str) and repo.lower() == head_name.lower()) or any(
        isinstance(snapshot, str) and snapshot.lower() == sha for snapshot in snapshots
    ):
        raise SystemExit(
            f"Refusing to fetch fork pull request Git objects from a '{event}' workflow"
        )


def repository_url(server: str, repo: str) -> str:
    # Only the runner chooses the credential destination; input repo supplies two path segments.
    if re.fullmatch(r"https://[A-Za-z0-9.\-:\[\]]+/?", server):
        try:
            origin = urlsplit(server)
            if origin.hostname and origin.port != 0:
                return f"{server.rstrip('/')}/{repo}"
        except ValueError:
            pass
    raise SystemExit("Change detection requires an HTTPS GitHub server origin")


def run_git(
    store: Path, *args: str, token: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("DETECTION_TOKEN", None)
    env.update(
        HOME=str(store / "no-global-config"),
        XDG_CONFIG_HOME=str(store / "no-global-config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_ASKPASS="false",
        # A missing object during an offline check must not trigger a promisor fetch.
        GIT_ALLOW_PROTOCOL="" if token is None else "https",
    )
    options = []
    if token is not None:
        options = ["-c", "http.followRedirects=false", "-c", "credential.helper="]
        if token:
            options.extend(["-c", f"credential.helper={CREDENTIAL_HELPER}"])
            env["DETECTION_TOKEN"] = token
    result = subprocess.run(["git", *options, *args], cwd=store, env=env, capture_output=True)
    if check and result.returncode:
        # Neither remote-controlled messages nor authentication details belong in workflow logs.
        raise SystemExit(f"Could not prepare immutable Git objects (Git exit {result.returncode})")
    return result


def populate_store(store: Path, url: str, sha: str, token: str) -> None:
    # A fresh config and empty template keep checkout-local config and hooks out of the fetch.
    run_git(store, "init", "--bare", "--quiet", "--template=")
    run_git(store, "config", "--local", "remote.origin.url", url)
    fetch = (
        "fetch",
        "--quiet",
        "--no-recurse-submodules",
        "--no-tags",
        "--filter=blob:none",
        "--",
        "origin",
    )
    run_git(
        store,
        *fetch,
        "+refs/heads/*:refs/remotes/origin/*",
        "+refs/tags/*:refs/tags/*",
        token=token,
    )
    kind = run_git(store, "cat-file", "-t", sha, check=False)
    if kind.returncode:
        run_git(store, *fetch, sha, token=token)
        kind = run_git(store, "cat-file", "-t", sha)
    if kind.stdout.strip() != b"commit":
        raise SystemExit("Detection source SHA must identify a commit")
    # Retain HEAD-relative comparisons without checking out the commit.
    run_git(store, "update-ref", "--no-deref", "HEAD", sha)


def prepare_comparison(store: Path, base: str, token: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise SystemExit("Change detection requires a resolved comparison base SHA")
    # The pinned detector uses this diff. Hydrate only blobs needed for rename similarity
    # before handing off to the detector without credentials or network access.
    run_git(store, "diff", "--name-only", f"{base}...HEAD", token=token)


def main() -> None:
    if sys.argv[1:] == ["--cleanup"]:
        store = Path(os.environ["DETECTION_GIT_DIR"])
        root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
        if not store.name.startswith(STORE_PREFIX) or root not in store.parent.resolve().parents:
            raise SystemExit("Invalid change detection store path")
        shutil.rmtree(store)
        return

    token = os.environ.pop("DETECTION_TOKEN", "")
    if len(sys.argv) == 3 and sys.argv[1] == "--prepare-comparison":
        prepare_comparison(Path.cwd(), sys.argv[2], token)
        return
    sha, repo, parent = validate_target()
    validate_event(repo, sha)
    url = repository_url(os.environ["GITHUB_SERVER_URL"], repo)
    parent.mkdir(parents=True, exist_ok=True)
    store = Path(tempfile.mkdtemp(prefix=STORE_PREFIX, dir=parent))
    try:
        populate_store(store, url, sha, token)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"sha={sha}\ngit-dir={store}\n")
    except BaseException:
        shutil.rmtree(store)
        raise


if __name__ == "__main__":
    main()
