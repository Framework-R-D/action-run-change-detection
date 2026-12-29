"""Verify Git-only detection and immutable input boundaries with local fixtures."""

from __future__ import annotations

import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ACTION = Path(__file__).parents[1] / "action.yaml"
HELPER = ACTION.with_name("git_objects.py")
MODULE = runpy.run_path(str(HELPER))
validate_target = MODULE["validate_target"]
validate_event = MODULE["validate_event"]
repository_url = MODULE["repository_url"]
run_helper = MODULE["main"]


def step_script(name: str) -> str:
    section = ACTION.read_text().split(f"    - name: {name}\n", 1)[1]
    script = re.search(r"      run: \|\n((?:        .*\n|\n)+)", section, re.M)
    assert script is not None
    return textwrap.dedent(script.group(1))


class CheckoutContainmentTests(unittest.TestCase):
    """Use ephemeral Git data and sentinel-only action environments."""

    def test_fork_event_checks_match_checkout_for_repository_and_sha(self) -> None:
        """Use only synthetic event metadata to compare acceptance at the guard."""
        base = "Example/target"
        fork = "Contributor/target"
        head, merge, unrelated = "a" * 40, "b" * 40, "c" * 40
        cases = [
            ("pull_request_target", None, 2, fork.upper(), unrelated, True),
            ("pull_request_target", None, 2, base, head, True),
            ("pull_request_target", None, 2, base, merge, True),
            ("pull_request_target", None, 2, base, unrelated, False),
            ("pull_request_target", None, 1, base, head, False),
            ("pull_request_target", None, None, fork, head, False),
            ("pull_request", None, 2, fork, head, False),
            ("workflow_run", "pull_request", 2, fork, unrelated, True),
            ("workflow_run", "pull_request", 2, base, head, True),
            ("workflow_run", "pull_request", 2, base, merge, True),
            ("workflow_run", "pull_request_target", 2, base, head, True),
            ("workflow_run", "pull_request_target", 2, base, merge, False),
            ("workflow_run", "push", 2, fork, head, False),
        ]
        with tempfile.TemporaryDirectory(prefix="fork-event-test-") as tmp:
            payload = Path(tmp) / "event.json"
            for event, trigger, head_id, repo, sha, rejects in cases:
                with self.subTest(
                    event=event, trigger=trigger, head_id=head_id, repo=repo, sha=sha
                ):
                    head_repo = {"id": head_id, "full_name": fork}
                    payload.write_text(
                        json.dumps(
                            {
                                "repository": {"id": 1},
                                "pull_request": {
                                    "head": {"repo": head_repo, "sha": head.upper()},
                                    "merge_commit_sha": merge,
                                },
                                "workflow_run": {
                                    "event": trigger,
                                    "head_repository": head_repo,
                                    "head_commit": {"id": head},
                                    "head_sha": merge,
                                },
                            }
                        )
                    )
                    with patch.dict(
                        os.environ,
                        {
                            "GITHUB_EVENT_NAME": event,
                            "GITHUB_EVENT_PATH": str(payload),
                        },
                        clear=True,
                    ):
                        if rejects:
                            with self.assertRaisesRegex(SystemExit, "Refusing to fetch fork"):
                                validate_event(repo, sha)
                        else:
                            validate_event(repo, sha)

    def test_rejected_fork_never_reaches_fetch(self) -> None:
        """Run preflight with a fork fixture; no store, network, or outputs on rejection."""
        with tempfile.TemporaryDirectory(prefix="fork-preflight-test-") as tmp:
            root = Path(tmp)
            payload = root / "event.json"
            payload.write_text(
                json.dumps(
                    {
                        "repository": {"id": 1},
                        "pull_request": {
                            "head": {"repo": {"id": 2, "full_name": "Example/target"}}
                        },
                    }
                )
            )
            env = {
                "PATH": os.environ["PATH"],
                "GITHUB_WORKSPACE": tmp,
                "GITHUB_SERVER_URL": "https://github.example",
                "GITHUB_OUTPUT": str(root / "outputs"),
                "GITHUB_EVENT_NAME": "pull_request_target",
                "GITHUB_EVENT_PATH": str(payload),
                "INPUT_SHA": "a" * 40,
                "INPUT_HEAD": "",
                "INPUT_REPO": "Example/target",
                "INPUT_PATH": "source",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", [str(HELPER)]),
                patch.dict(run_helper.__globals__, {"populate_store": self.fail}),
                self.assertRaisesRegex(SystemExit, "Refusing to fetch fork"),
            ):
                run_helper()
            self.assertFalse((root / "source").exists())
            self.assertFalse((root / "outputs").exists())

    def test_bare_fetch_keeps_comparison_objects_without_a_worktree(self) -> None:
        """Use real Git for staged partial fetches, rename hydration, and offline comparison."""
        with tempfile.TemporaryDirectory(prefix="bare-fetch-test-") as tmp:
            root = Path(tmp)
            remote = root / "remote"
            remote.mkdir()
            workspace = root / "workspace"
            workspace.mkdir()
            checkout = workspace / "source"
            checkout.mkdir()
            output = root / "outputs"
            token = "fixture-token"
            url = "https://github.example/Example/target"
            env = {
                "PATH": os.environ["PATH"],
                "HOME": tmp,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            }

            def git(*args: str, cwd: Path = remote) -> str:
                return subprocess.check_output(["git", *args], cwd=cwd, env=env, text=True).strip()

            git("init", "--quiet", "--template=", "-b", "main")
            git("config", "uploadpack.allowFilter", "true")
            git("config", "uploadpack.allowAnySHA1InWant", "true")
            (remote / "history-only.txt").write_text("not needed for detection\n")
            git("add", ".")
            git("commit", "--quiet", "-m", "history")
            ancestor = git("rev-parse", "HEAD")
            history_blob = git("rev-parse", "HEAD:history-only.txt")
            git("rm", "--quiet", "history-only.txt")
            rename_content = "".join(f"int rename_line_{i};\n" for i in range(20))
            (remote / "deleted.cpp").write_text("int deleted;\n")
            (remote / "old.cpp").write_text(rename_content)
            (remote / "unrelated.md").write_text("not source\n")
            git("add", ".")
            git("commit", "--quiet", "-m", "base")
            base = git("rev-parse", "HEAD")
            git("tag", "comparison-base")
            git("switch", "--quiet", "--detach")
            git("rm", "--quiet", "deleted.cpp", "unrelated.md")
            git("mv", "old.cpp", "new.md")
            (remote / "new.md").write_text(rename_content + "// modified\n")
            git("add", "new.md")
            git("commit", "--quiet", "-m", "head")
            head = git("rev-parse", "HEAD")
            renamed_blob = git("rev-parse", "HEAD:new.md")
            # An existing checkout must not be reused or modified by detection.
            git("init", "--quiet", "--template=", cwd=checkout)
            config = (checkout / ".git/config").read_bytes()

            run = subprocess.run
            fetched = []

            def local_transport(args, **kwargs):
                command = next((arg for arg in args[1:] if arg in ("fetch", "diff")), None)
                if command and kwargs["env"].get("DETECTION_TOKEN"):
                    self.assertIn("http.followRedirects=false", args)
                    self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "https")
                    self.assertNotIn(token, str(args))
                    self.assertEqual(kwargs["env"]["DETECTION_TOKEN"], token)
                    split = args.index(command)
                    self.assertEqual(
                        git("config", "--get", "remote.origin.url", cwd=kwargs["cwd"]), url
                    )
                    if command == "fetch":
                        self.assertIn("--no-recurse-submodules", args)
                        self.assertIn("--filter=blob:none", args)
                        self.assertEqual(args[args.index("--") + 1], "origin")
                        fetched.append(args[args.index("--") + 2 :])
                    # Exercise the credential helper with Git and a sentinel, not a real token.
                    credential = run(
                        [*args[:split], "credential", "fill"],
                        input=b"protocol=https\nhost=github.example\n\n",
                        check=True,
                        **kwargs,
                    )
                    self.assertIn(b"password=fixture-token\n", credential.stdout)
                    kwargs["env"] = kwargs["env"] | {"GIT_ALLOW_PROTOCOL": "file"}
                    args = ["git", "-c", f"url.{remote.as_uri()}.insteadOf={url}", *args[1:]]
                else:
                    self.assertNotIn("DETECTION_TOKEN", kwargs.get("env", {}))
                    if "cat-file" in args:
                        self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
                return run(args, **kwargs)

            action_env = env | {
                "GITHUB_WORKSPACE": str(workspace),
                "GITHUB_SERVER_URL": "https://github.example",
                "GITHUB_OUTPUT": str(output),
                "INPUT_SHA": head,
                "INPUT_HEAD": head,
                "INPUT_REPO": "Example/target",
                "INPUT_PATH": "source",
                "DETECTION_TOKEN": token,
            }

            def fetch(snapshot: str) -> Path:
                with (
                    patch.dict(
                        os.environ,
                        action_env | {"INPUT_SHA": snapshot, "INPUT_HEAD": snapshot},
                        clear=True,
                    ),
                    patch.object(sys, "argv", [str(HELPER)]),
                    patch.object(subprocess, "run", side_effect=local_transport),
                ):
                    run_helper()
                outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertEqual(outputs["sha"], snapshot)
                output.unlink()
                return Path(outputs["git-dir"])

            def cleanup(store: Path) -> None:
                with (
                    patch.dict(
                        os.environ, action_env | {"DETECTION_GIT_DIR": str(store)}, clear=True
                    ),
                    patch.object(sys, "argv", [str(HELPER), "--cleanup"]),
                ):
                    run_helper()
                self.assertFalse(store.exists())

            history_refspecs = ["+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*"]
            reachable = fetch(ancestor)
            self.assertEqual(fetched, [history_refspecs])
            self.assertEqual(git("rev-parse", "HEAD", cwd=reachable), ancestor)
            cleanup(reachable)

            fetched.clear()
            store = fetch(head)
            self.assertEqual(fetched, [history_refspecs, [head]])
            self.assertEqual(store.parent, checkout.resolve())
            self.assertEqual(git("rev-parse", "--is-bare-repository", cwd=store), "true")
            self.assertEqual(git("rev-parse", "HEAD", cwd=store), head)
            self.assertEqual(git("rev-parse", "refs/remotes/origin/main", cwd=store), base)
            self.assertEqual(git("rev-parse", "refs/tags/comparison-base", cwd=store), base)
            ambient_config = root / "ambient.gitconfig"
            ambient_config.write_text("[diff]\n\trenames = false\n")
            ambient = env | {
                "GIT_DIR": str(checkout / ".git"),
                "GIT_COMMON_DIR": str(checkout / ".git"),
                "GIT_OBJECT_DIRECTORY": str(checkout / ".git/objects"),
                "GIT_CONFIG_GLOBAL": str(ambient_config),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "diff.renames",
                "GIT_CONFIG_VALUE_0": "false",
            }
            steps = {
                step.get("id"): step
                for step in yaml.safe_load(ACTION.read_text())["runs"]["steps"]
            }

            def step_env(step_id: str) -> dict[str, str]:
                return ambient | {
                    key: value.replace("${{ steps.target.outputs.git-dir }}", str(store))
                    for key, value in steps[step_id]["env"].items()
                }

            for comparison in (
                "main",
                "refs/heads/main",
                "refs/tags/comparison-base",
                base,
                "HEAD^",
            ):
                base_output = root / "base-outputs"
                run(
                    ["bash", "-e", "-c", step_script("Resolve base comparison ref")],
                    cwd=store,
                    env=step_env("base")
                    | {"GITHUB_OUTPUT": str(base_output), "INPUT_BASE_REF": comparison},
                    check=True,
                    capture_output=True,
                )
                self.assertEqual(base_output.read_text(), f"base-ref={base}\n")
                base_output.unlink()
            self.assertEqual(git("ls-tree", "--name-only", head, cwd=store), "new.md")

            def has_blob(blob: str) -> bool:
                return (
                    run(
                        ["git", "cat-file", "-e", blob], cwd=store, env=env, capture_output=True
                    ).returncode
                    == 0
                )

            self.assertFalse(has_blob(renamed_blob))
            with (
                patch.dict(os.environ, ambient, clear=True),
                patch.object(subprocess, "run", side_effect=local_transport),
            ):
                MODULE["prepare_comparison"](store, base, token)
            self.assertTrue(has_blob(renamed_blob))
            self.assertFalse(has_blob(history_blob))
            diff = ("diff", "--name-only", f"{base}...{head}")
            offline = subprocess.check_output(
                ["git", *diff], cwd=store, env=step_env("filter"), text=True
            )
            self.assertEqual(offline.strip(), git(*diff))
            self.assertEqual(offline.splitlines(), ["deleted.cpp", "new.md", "unrelated.md"])
            self.assertFalse((store / "new.md").exists())
            self.assertNotIn(token, (store / "config").read_text())
            self.assertNotIn("credential", (store / "config").read_text())

            cleanup(store)
            self.assertEqual((checkout / ".git/config").read_bytes(), config)

            for rejected, message in (
                (git("rev-parse", "HEAD^{tree}"), "must identify a commit"),
                ("a" * 40, "Could not prepare immutable Git objects"),
            ):
                with (
                    self.subTest(rejected=rejected),
                    patch.dict(
                        os.environ,
                        action_env | {"INPUT_SHA": rejected, "INPUT_HEAD": ""},
                        clear=True,
                    ),
                    patch.object(sys, "argv", [str(HELPER)]),
                    patch.object(subprocess, "run", side_effect=local_transport),
                    self.assertRaisesRegex(SystemExit, message),
                ):
                    run_helper()
                self.assertFalse(output.exists())
                self.assertEqual(list(checkout.iterdir()), [checkout / ".git"])

    def test_trusted_python_ignores_checkout_and_pythonpath_modules(self) -> None:
        """Validate and emit report tokens without importing target-controlled code."""
        fetch = 'python3 -I "$GITHUB_ACTION_PATH/git_objects.py"'
        self.assertIn(f"run: {fetch}", ACTION.read_text())
        for script in [fetch, step_script("Report detection outcome")]:
            with (
                self.subTest(fetch=script == fetch),
                tempfile.TemporaryDirectory(prefix="detection-import-test-") as tmp,
            ):
                root = Path(tmp)
                marker = root / "poisoned"
                poison = f"open({str(marker)!r}, 'a').write('imported\\n')\n"
                (root / "sitecustomize.py").write_text(poison)
                for module in ["pathlib", "secrets"]:
                    (root / f"{module}.py").write_text(poison + "raise RuntimeError('checkout')\n")
                output = root / "outputs"
                result = subprocess.run(
                    ["bash", "-e", "-c", script],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    env={
                        "PATH": os.environ["PATH"],
                        "HOME": tmp,
                        "PYTHONPATH": tmp,
                        "GITHUB_ACTION_PATH": str(ACTION.parent),
                        "GITHUB_SERVER_URL": "http://github.example",
                        "GITHUB_WORKSPACE": tmp,
                        "GITHUB_OUTPUT": str(output),
                        "INPUT_SHA": "a" * 40,
                        "INPUT_HEAD": "",
                        "INPUT_REPO": "Example/target",
                        "INPUT_PATH": "source",
                        "FILTER_MATCHED": "true",
                        "FILTER_MATCHED_FILES": "source/test.cpp",
                    },
                )
                self.assertFalse(
                    marker.exists(), "Trusted Python imported checkout-controlled code"
                )
                if script == fetch:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("requires an HTTPS GitHub server origin", result.stderr)
                    self.assertFalse(output.exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("::stop-commands::", result.stdout)

    def test_target_preflight_rejects_output_and_path_injection(self) -> None:
        """Only one valid immutable snapshot can reach fetch."""
        for overrides in [
            {},
            {"INPUT_SHA": "feature"},
            {"INPUT_SHA": "0" * 40},
            {"INPUT_REPO": "X/y\nsha=evil"},
            {"INPUT_REPO": "X/.."},
            {"INPUT_HEAD": "b" * 40},
            {"INPUT_PATH": "../outside"},
            {"INPUT_PATH": "."},
            {"INPUT_PATH": " link/child"},
            {"INPUT_PATH": "link/child "},
            {"INPUT_PATH": "\ufefflink/child"},
            {"INPUT_PATH": "link/child\ufeff"},
        ]:
            with (
                self.subTest(overrides=overrides),
                tempfile.TemporaryDirectory(prefix="preflight-test-") as tmp,
            ):
                output = Path(tmp) / "outputs"
                env = {
                    "PATH": os.environ["PATH"],
                    "HOME": tmp,
                    "GITHUB_WORKSPACE": tmp,
                    "GITHUB_OUTPUT": str(output),
                    "INPUT_SHA": "a" * 40,
                    "INPUT_HEAD": "",
                    "INPUT_REPO": "Example/target",
                    "INPUT_PATH": "source",
                    **overrides,
                }
                if overrides.get("INPUT_PATH") in {
                    " link/child",
                    "\ufefflink/child",
                    "link/child\ufeff",
                }:
                    (Path(tmp) / "link").symlink_to(Path(tmp).parent, target_is_directory=True)
                with patch.dict(os.environ, env, clear=True):
                    if overrides:
                        with self.assertRaises(SystemExit):
                            validate_target()
                    else:
                        self.assertEqual(
                            validate_target(),
                            ("a" * 40, "Example/target", Path(tmp).resolve() / "source"),
                        )
                self.assertFalse(output.exists())

    def test_symlink_containment_rejects_escape_and_allows_inside(self) -> None:
        """Check resolved containment independently of whitespace normalization."""
        cases = [
            ("outside", False, "link/child"),
            ("workspace-root", False, "link"),
            ("inside", True, "link/child"),
        ]
        for case, contained, checkout_path in cases:
            with (
                self.subTest(case=case),
                tempfile.TemporaryDirectory(prefix="symlink-containment-test-") as tmp,
            ):
                root = Path(tmp)
                workspace = root / "workspace"
                workspace.mkdir()
                target = {
                    "outside": root / "outside",
                    "workspace-root": workspace,
                    "inside": workspace / "target",
                }[case]
                target.mkdir(exist_ok=True)
                (workspace / "link").symlink_to(target, target_is_directory=True)
                output = root / "outputs"
                environment = {
                    "PATH": os.environ["PATH"],
                    "HOME": tmp,
                    "GITHUB_WORKSPACE": str(workspace),
                    "GITHUB_OUTPUT": str(output),
                    "INPUT_SHA": "a" * 40,
                    "INPUT_HEAD": "",
                    "INPUT_REPO": "Example/target",
                    "INPUT_PATH": checkout_path,
                }
                with patch.dict(os.environ, environment, clear=True):
                    if contained:
                        self.assertEqual(validate_target()[2], target.resolve() / "child")
                    else:
                        with self.assertRaisesRegex(SystemExit, "workspace subdirectory"):
                            validate_target()
                self.assertFalse(output.exists())

    def test_git_version_check_requires_2_28(self) -> None:
        """Keep the existing minimum supported Git version."""
        for version, succeeds in [("2.27.9", False), ("2.28.0", True)]:
            with (
                self.subTest(version=version),
                tempfile.TemporaryDirectory(prefix="git-version-test-") as tmp,
            ):
                root = Path(tmp)
                fake_git = root / "git"
                fake_git.write_text(
                    "#!/bin/sh\nprintf 'git version %s\\n' \"$FAKE_GIT_VERSION\"\n"
                )
                fake_git.chmod(0o755)
                output = root / "outputs"
                environment = {
                    "PATH": f"{tmp}:{os.environ['PATH']}",
                    "HOME": tmp,
                    "GITHUB_WORKSPACE": tmp,
                    "GITHUB_OUTPUT": str(output),
                    "INPUT_SHA": "a" * 40,
                    "INPUT_HEAD": "",
                    "INPUT_REPO": "Example/target",
                    "INPUT_PATH": "source",
                    "FAKE_GIT_VERSION": version,
                }
                with patch.dict(os.environ, environment, clear=True):
                    if succeeds:
                        self.assertEqual(validate_target()[0], "a" * 40)
                    else:
                        with self.assertRaisesRegex(SystemExit, "Git 2.28 or newer"):
                            validate_target()
                self.assertFalse(output.exists())

    def test_repository_url_only_accepts_https_origin(self) -> None:
        """Keep the token destination restricted to the runner-selected origin."""
        self.assertEqual(
            repository_url("https://github.example:8443/", "Example/target"),
            "https://github.example:8443/Example/target",
        )
        for value in [
            "http://github.example",
            "https://user@github.example",
            "https://github.example/elsewhere",
            "https://github.example?other=1",
            "https://github.example:99999",
        ]:
            with self.subTest(value=value), self.assertRaisesRegex(SystemExit, "HTTPS GitHub"):
                repository_url(value, "Example/target")

    def test_branch_base_resolves_to_remote_tracking_commit(self) -> None:
        """Detached SHA checkout still resolves branch-form bases safely."""
        script = step_script("Resolve base comparison ref")
        with tempfile.TemporaryDirectory(prefix="base-ref-test-") as tmp:
            root = Path(tmp)
            env = {
                "PATH": os.environ["PATH"],
                "HOME": tmp,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            }

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", *args], cwd=root, env=env, check=True, capture_output=True, text=True
                ).stdout.strip()

            git("init", "--quiet", "--template=")
            (root / "tracked.txt").write_text("base\n")
            git("add", "tracked.txt")
            git("commit", "--quiet", "-m", "base")
            base_sha = git("rev-parse", "HEAD")
            git("update-ref", "refs/remotes/origin/main", base_sha)
            git("checkout", "--quiet", "--detach")
            output = root / "outputs"
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=root,
                env=env | {"INPUT_BASE_REF": "main", "GITHUB_OUTPUT": str(output)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_text(), f"base-ref={base_sha}\n")

            output.unlink()
            result = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=root,
                env=env | {"INPUT_BASE_REF": "missing", "GITHUB_OUTPUT": str(output)},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
