"""Re-run an `install` run whose only trouble is that GitHub had no machine for some of its jobs.

Called by rerun-unacquired.yml after every failed install run. Reads GITHUB_REPOSITORY, GH_TOKEN,
RUN_ID and RUN_ATTEMPT. It presses "re-run failed jobs" in place of a person, and only when nothing
else went wrong. Exit code 0 means nobody has to do anything, 1 means a person should look: people
stop watching red builds once they know a robot does, so it must never give up quietly.
"""

import os
import re
import sys
import time

from release_channel import resolve
from release_guard import GitHub, ReleaseError


# GitHub cancels a job that got no machine within about 15 minutes and says so in an annotation.
# Neither the wait nor the number of tries can be configured (actions/runner-images#15291).
NO_MACHINE = "not acquired by Runner"
# A run can be re-run 50 times at most; stopping at attempt 45 leaves a person some of them.
# The first attempts follow each other directly. Later ones pause first, which spreads the budget
# over about a day: 8 x 16 minutes, then 37 x 36 minutes.
QUICK_ATTEMPTS = 8
PAUSE = 20 * 60
MAX_ATTEMPTS = 45
# The titles install.yml gives manual runs (its `run-name`). The API returns the title of a run but not
# the inputs, and without them there is no telling which channel the run is in.
MANUAL_RUNS = {
    "手动运行：内测": {"deploy_alpha": True},
    "手动运行：公测": {"deploy_beta": True},
    "手动运行：CI 版（正式发布）": {"ci_as_stable": True},
    "手动运行：CI 版": {},
}
# Reads may lag behind the event that started this script, or fail for a moment. Nothing else would
# pick the run up again, so keep trying for about two minutes before giving up.
TRIES = 6
TRY_DELAY = 20
# HTTP errors and unexpected states arrive as ReleaseError, network errors as OSError, broken or
# incomplete answers as the rest.
API_ERRORS = (ReleaseError, OSError, ValueError, KeyError, TypeError)


def got_no_machine(api: GitHub, job: dict) -> bool:
    if job["conclusion"] != "cancelled" or job["runner_id"] or job["steps"]:
        return False
    notes = [note["message"] for note in api.request("GET", f"check-runs/{job['id']}/annotations")]
    if not any(NO_MACHINE in note for note in notes):
        # Looks like a missing machine, but GitHub does not say so (any more). Never guess.
        raise ReleaseError(f"作业「{job['name']}」没开始就被取消，GitHub 给的理由不是分不到机器：{notes}")
    return True


def git_ref(run: dict) -> str:
    # The API gives the short name only. Release tags look like v1.2.3; no branch here does.
    name = run["head_branch"]
    return f"refs/tags/{name}" if re.match(r"v\d", name) else f"refs/heads/{name}"


def taken_back(api: GitHub, run: dict) -> bool:
    """True if the tag that started the run is gone. Going on would publish it and create the tag again."""
    ref = git_ref(run)
    if not ref.startswith("refs/tags/"):
        return False
    # This lookup goes by prefix: v4.9.1 also finds v4.9.11.
    return ref not in [found["ref"] for found in api.request("GET", f"git/matching-refs/tags/{run['head_branch']}")]


def concurrency_groups(run: dict) -> set[str]:
    """Return every concurrency group the run may be in; install.yml gets them from the same resolve()."""
    if run["event"] == "push":
        events = [{"head_commit": run["head_commit"]}]
    elif run["display_title"] in MANUAL_RUNS:
        events = [{"inputs": MANUAL_RUNS[run["display_title"]]}]
    else:
        # Started from a branch whose install.yml has no such titles yet: it may be in any channel.
        events = [{"inputs": inputs} for inputs in MANUAL_RUNS.values()]
    return {resolve(run["event"], git_ref(run), event)["concurrency_group"] for event in events}


def newer_run(api: GitHub, run: dict) -> dict | None:
    """Return the latest run that replaces this one, if there is one.

    A re-run joins its concurrency group again, and the group cancels whatever is in progress: re-running
    an old release would kill a newer one, or publish the old version after it.
    """
    groups = concurrency_groups(run)
    if groups & {"alpha", "beta"}:
        groups |= {"release"}  # a stable version also replaces the test versions before it
    for other in api.request("GET", f"actions/workflows/{run['workflow_id']}/runs?per_page=100")["workflow_runs"]:
        if (other["run_number"] > run["run_number"] and other["event"] in ("push", "workflow_dispatch")
                and groups & concurrency_groups(other)):
            return other
    return None


def act(api: GitHub, run_id: int, attempt: int) -> tuple[int, str]:
    """Re-run the failed jobs if that is safe and useful; return the exit code and what happened."""
    run = api.request("GET", f"actions/runs/{run_id}")
    if run["run_attempt"] > attempt:
        return 0, f"不用管：已经有人重跑过，现在是第 {run['run_attempt']} 轮。"
    if run["run_attempt"] < attempt or run["status"] != "completed":
        raise ReleaseError(f"GitHub 还没更新到第 {attempt} 轮的结果")
    groups = concurrency_groups(run)
    if run["event"] == "push" and all(group.startswith("ci-") for group in groups):
        # Branches without install_macos still build macOS packages on every push. Nobody waits for those.
        return 0, "不用管：平时推分支的构建，没人等它的 mac 包。"
    if taken_back(api, run):
        return 0, f"不自动重跑：标签 {run['head_branch']} 已经删掉，当作撤回了这次发版。"
    newer = newer_run(api, run)
    if newer:
        replaced = newer["status"] != "completed" or newer["conclusion"] == "success"
        if replaced and len(groups) == len(concurrency_groups(newer)) == 1:
            return 0, f"不自动重跑：已经被更新的一轮取代。{newer['html_url']}"
        return 1, (f"不自动重跑：后面还有一轮 {newer['html_url']}，它没跑成，或看不出是哪个通道。"
                   f"这一轮还要不要发，请人决定；要发就到 {run['html_url']} 手动点 Re-run failed jobs。")

    jobs = api.request("GET", f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    red = [job for job in jobs if job["conclusion"] not in ("success", "skipped", "neutral")]
    if not red or any(job["conclusion"] is None for job in red):
        raise ReleaseError(f"第 {attempt} 轮判了失败，作业的结果却还没齐")
    waiting = [job for job in red if got_no_machine(api, job)]
    failed = "；".join(job["name"] for job in red if job not in waiting)
    if failed:
        # With neither a missing machine nor a re-run before it, this is an ordinary failure: the red
        # install run says so itself. Otherwise people would think it is being taken care of.
        return int(bool(waiting) or attempt > 1), f"不自动重跑：有作业真的失败了，要人看。{failed}"

    names = "；".join(job["name"] for job in waiting)
    if attempt >= MAX_ATTEMPTS:
        return 1, (f"跑了 {attempt} 轮仍没分到机器，不再自动重跑。{names}。"
                   f"可以晚些到 {run['html_url']} 手动点 Re-run failed jobs。")
    api.request("POST", f"actions/runs/{run_id}/rerun-failed-jobs", {})
    return 0, f"第 {attempt} 轮没分到机器，已开始第 {attempt + 1} 轮。{names}"


def report(code: int, message: str) -> int:
    print(f"::error::{message}" if code else message, flush=True)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(message + "\n")
    return code


def main() -> int:
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    run_id, attempt = int(os.environ["RUN_ID"]), int(os.environ["RUN_ATTEMPT"])
    if attempt > QUICK_ATTEMPTS:
        time.sleep(PAUSE)
    problem = None
    for _ in range(TRIES):
        try:
            # Reads everything again each time: a re-run whose answer got lost shows up as a newer attempt.
            return report(*act(api, run_id, attempt))
        except API_ERRORS as error:
            problem = error
            print(f"{error!r}；{TRY_DELAY} 秒后再试", flush=True)
            time.sleep(TRY_DELAY)
    return report(1, f"没能判断要不要重跑 {run_id} 的第 {attempt} 轮，请手动处理：{problem!r}")


if __name__ == "__main__":
    sys.exit(main())
