"""Dispatch the signed Android build for a release and wait for that exact run to finish.

Called by the `android` job of install-build.yml. Reads GITHUB_REPOSITORY, GH_TOKEN,
RELEASE_TAG, SOURCE_REF, SOURCE_SHA and VERSION_TYPE; on success writes run_id and
identity to GITHUB_OUTPUT so the release job can fetch the APK from that run.
"""

import os
import sys
import time

from release_guard import GitHub, ReleaseError


# A freshly dispatched run does not appear on every read endpoint at the same moment:
# in run 44462327172 the run itself answered 404, in run 46909057092 the run was readable
# but its job list still answered 404. `gh run watch` reads both and gives up on the first
# 404, so waiting for one endpoint before handing over to it only moves the race. Poll the
# run here instead and treat any failed read as "not readable yet" until it persists.
POLL_INTERVAL = 10
# Consecutive failed reads (about two minutes) before the run counts as unreachable.
MAX_MISSES = 12
# Anything GitHub.request can raise for one read: HTTP errors and responses cut off midway
# arrive as ReleaseError, network errors and timeouts as OSError, invalid JSON as ValueError.
READ_ERRORS = (ReleaseError, OSError, ValueError)


def log(message: str) -> None:
    print(message, flush=True)


def identity_for(version_type: str) -> str:
    # The CI channel ships the test identity (own package name and signature, installs next
    # to the official app); stable, beta and alpha all use the project key and package name.
    return "ci" if version_type == "ci" else "release"


def dispatch(api: GitHub, ref: str, tag: str, source_sha: str, identity: str) -> int:
    body = {
        "ref": ref,
        "inputs": {
            "version_name": tag,
            "release_build": True,
            "source_sha": source_sha,
            "identity": identity,
        },
        # Without this the endpoint answers 204 with no body and there is no run ID to wait
        # for. Only API version 2026-03-10 (pinned in GitHub.request) knows the parameter.
        "return_run_details": True,
    }
    # Not retried: a dispatch that failed only on the way back would start a second build.
    result = api.request("POST", "actions/workflows/android.yml/dispatches", body)
    run_id = result.get("workflow_run_id") if isinstance(result, dict) else None
    if type(run_id) is not int or run_id <= 0:
        raise ReleaseError(f"Missing Android workflow run ID in dispatch response: {result!r}")
    return run_id


def wait(api: GitHub, run_id: int) -> str:
    """Block until the run completes and return its conclusion."""
    misses = 0
    shown = None
    while True:
        try:
            run = api.request("GET", f"actions/runs/{run_id}")
            status = run["status"]
        except READ_ERRORS + (KeyError, TypeError) as error:
            misses += 1
            if misses >= MAX_MISSES:
                raise ReleaseError(
                    f"Android run {run_id} still unreadable after {misses} attempts: {error}"
                ) from error
            log(f"Android run {run_id} not readable yet ({error}); retry {misses}/{MAX_MISSES}")
        else:
            misses = 0
            if status != shown:
                log(f"Android run {run_id}: {status}")
                shown = status
            if status == "completed":
                return run.get("conclusion")
        time.sleep(POLL_INTERVAL)


def append(path: str, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text)


def main() -> int:
    try:
        repository = os.environ["GITHUB_REPOSITORY"]
        api = GitHub(repository, os.environ["GH_TOKEN"])
        identity = identity_for(os.environ["VERSION_TYPE"])
        run_id = dispatch(api, os.environ["SOURCE_REF"], os.environ["RELEASE_TAG"],
                          os.environ["SOURCE_SHA"], identity)
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        link = f"Android build: {server}/{repository}/actions/runs/{run_id}"
        log(link)
        append(os.environ.get("GITHUB_STEP_SUMMARY", ""), link + "\n")
        conclusion = wait(api, run_id)
        if conclusion != "success":
            raise ReleaseError(f"Android run {run_id} finished as {conclusion!r}")
        append(os.environ.get("GITHUB_OUTPUT", ""), f"run_id={run_id}\nidentity={identity}\n")
    except READ_ERRORS + (KeyError,) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
