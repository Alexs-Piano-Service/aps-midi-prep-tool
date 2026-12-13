"""Reuse Windows source tests only when signing has the same tested runtime."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .check_mtools import MTOOLS_COMMANDS
from .release_gate import ReleaseGateError, github_get


ARTIFACT = "windows-environment.json"


def environment():
    tools = {}
    for name in (*MTOOLS_COMMANDS, "lame", "gw"):
        path = shutil.which(name)
        if not path:
            raise FileNotFoundError(name)
        tools[name] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    return {
        # GITHUB_SHA in workflow_run can be a newer commit than the checkout.
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "image": os.environ["ImageVersion"],
        "python": sys.version,
        "packages": sorted(Path("test-results/dependencies.txt").read_text(encoding="utf-8").splitlines()),
        "tools": tools,
    }


def report_bytes(runtime):
    return (json.dumps(runtime, sort_keys=True, indent=2) + "\n").encode("utf-8")


def matches_ci(repository, run_id, runtime, *, get=github_get):
    # Read only GitHub's metadata. Never extract or run CI artifacts in signing.
    try:
        data = get(f"repos/{repository}/actions/runs/{run_id}/artifacts", {"name": ARTIFACT})
    except ReleaseGateError as exc:
        print(f"Could not compare Windows environments. {exc}")
        return False
    artifacts = data.get("artifacts", [])
    if len(artifacts) != 1:
        return False
    artifact = artifacts[0]
    run = artifact.get("workflow_run") or {}
    return (
        artifact.get("name") == ARTIFACT
        and artifact.get("expired") is False
        and run.get("id") == run_id
        and run.get("head_sha") == runtime["commit"]
        and artifact.get("digest") == "sha256:" + hashlib.sha256(report_bytes(runtime)).hexdigest()
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true")
    mode.add_argument("--compare", type=int, metavar="CI_RUN_ID")
    args = parser.parse_args()
    runtime = environment()
    if args.record:
        (Path(os.environ["RUNNER_TEMP"]) / ARTIFACT).write_bytes(report_bytes(runtime))
        return
    match = matches_ci(os.environ["GITHUB_REPOSITORY"], args.compare, runtime)
    print("Windows environment matches push CI." if match else "Running full Windows regressions.")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"match={str(match).lower()}", file=output)


if __name__ == "__main__":
    main()
