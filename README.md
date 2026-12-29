# `action-run-change-detection`

> Fetches Git objects, detects relevant changes, and reports the result.

## Usage

```yaml
- uses: Framework-R-D/action-run-change-detection@047250bcbe1be9fb479c8f3ceeb85ac1084ede2e # v2
  with:
    input-name: value
```

## Inputs

| Name | Description | Required | Default |
|------|-------------|----------|---------|
| checkout-path | Workspace-relative directory for temporary Git metadata | true | |
| ref | Source ref; must be the full SHA if `sha` is omitted | true | |
| sha | Immutable source SHA; required unless ref is already a full SHA | false | |
| repo | The repository to checkout from | true | |
| base-ref | The base ref for comparison | true | |
| file-type | Predefined file type (cpp, python, cmake, jsonnet, yaml, md) | false | |
| include-globs | Custom include globs | false | |
| exclude-globs | Custom exclude globs | false | |
| head-ref | Explicit head ref (defaults to inputs.ref) | false | |

## Outputs

| Name | Description |
|------|-------------|
| has_changes | Whether relevant changes were detected |
| matched_files | The list of matched files |

## Trust boundary

The action fetches the immutable source commit and comparison history into a fresh bare repository inside the validated `checkout-path`.
It does not check out source files, initialize submodules, or reuse an existing checkout's Git configuration, and it removes its temporary repository after detection.
Git 2.28 or newer is required, and `head-ref`, when supplied, must equal the source SHA.
Legacy branch-only callers must propagate their resolved `sha` before adopting this release.
The fetch uses the caller's token permissions and contacts only the runner's HTTPS GitHub origin, without redirects or persisted credentials.
It requests branch and tag history with `blob:none` first and fetches the immutable SHA directly only if that commit is missing.
The action hydrates blobs needed for rename comparison before invoking the relevance detector offline.
As with the previous checkout step, the action rejects the fork repository named in a privileged PR event or a source SHA that matches that fork PR's snapshot metadata.
This guard applies to `pull_request_target` and fork PR-origin `workflow_run` events, not ordinary `pull_request` events.
Git-only change detection does not authorize later execution of the target code.
File names are printed with workflow-command interpretation suspended.
The nested detector pin is unchanged and does not yet include that project's separate filename/output and deletion/rename hardening.

## License

[Apache 2.0](LICENSE)
