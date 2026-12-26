"""Offline checks for re-running install runs that got no machine from GitHub."""

import contextlib
import io
import itertools
import os
from pathlib import Path
import re
import unittest
from unittest import mock

from release_channel import resolve
from release_guard import ReleaseError
import rerun_unacquired
from rerun_unacquired import MAX_ATTEMPTS, PAUSE, QUICK_ATTEMPTS, TRIES, TRY_DELAY, concurrency_groups, main


ROOT = Path(__file__).resolve().parents[1]
# v4.9.11: three attempts without a Mac, published on the fourth.
RUN_ID, NUMBER = 51282688790, 3113
LATER = NUMBER + 1
NO_MACHINE = "The job was not acquired by Runner of type hosted even after multiple attempts"
BETA, ALPHA = "fix: x\n\n[deploy-beta]", "fix: x\n\n[deploy-alpha]"
ids = itertools.count(1)


def run(number=NUMBER, event="push", branch="v4.9.11", message="Merge:'feat/x'| y", attempt=1,
        status="completed", conclusion="failure", title="install"):
    return {"run_number": number, "event": event, "head_branch": branch, "head_commit": {"message": message},
            "display_title": title, "run_attempt": attempt, "status": status, "conclusion": conclusion,
            "workflow_id": 7, "html_url": f"https://example.test/{number}"}


def manual(title="install", number=LATER, **options):
    return run(number, "workflow_dispatch", options.pop("branch", "develop"), title=title, **options)


def job(name, conclusion, runner=9, steps=("Set up job",)):
    return {"id": next(ids), "name": name, "conclusion": conclusion, "runner_id": runner, "steps": list(steps)}


def no_mac(name="build / install_macos (macos, aarch64)", runner=0):
    return job(name, "cancelled", runner, ())


FINE = [job("build / install (win, x86_64)", "success"), job("build / release", "skipped", None, ())]


class FakeGitHub:
    """Serves one run; `reads` replaces the first answers about it, `lost` loses answers to re-runs."""

    def __init__(self, current, jobs, others=(), note=NO_MACHINE, reads=(), lost=0, tags=("v4.9.1", "v4.9.11")):
        self.current, self.jobs, self.others, self.note = current, jobs, list(others), note
        self.reads, self.lost, self.tags, self.posts = list(reads), lost, tags, []

    def request(self, method, endpoint, body=None):
        if method == "POST":
            self.posts.append(endpoint)
            self.current = {**self.current, "run_attempt": self.current["run_attempt"] + 1, "status": "queued"}
            if self.lost:
                self.lost -= 1
                raise TimeoutError("answer lost")
            return {}
        if endpoint == f"actions/runs/{RUN_ID}":
            answer = self.reads.pop(0) if self.reads else self.current
            if isinstance(answer, Exception):
                raise answer
            return answer
        if endpoint == f"actions/runs/{RUN_ID}/attempts/{self.current['run_attempt']}/jobs?per_page=100":
            return {"jobs": self.jobs}
        if re.fullmatch(r"check-runs/\d+/annotations", endpoint):
            return [{"message": self.note}, {"message": "Due to capacity constraints, ..."}]
        if endpoint.startswith("git/matching-refs/tags/"):
            prefix = endpoint.rsplit("/", 1)[1]
            return [{"ref": f"refs/tags/{tag}"} for tag in self.tags if tag.startswith(prefix)]
        assert endpoint == "actions/workflows/7/runs?per_page=100", endpoint
        return {"workflow_runs": [*self.others, self.current]}


class RerunChecks(unittest.TestCase):
    def go(self, jobs, current=None, **options):
        """Run the script against a fake API; return its exit code, output, the API and the sleeps."""
        current = current or run()
        api = FakeGitHub(current, jobs, **options)
        env = {"GITHUB_REPOSITORY": "example/test", "GH_TOKEN": "t", "RUN_ID": str(RUN_ID),
               "RUN_ATTEMPT": str(current["run_attempt"])}
        with mock.patch.object(rerun_unacquired, "GitHub", return_value=api), \
                mock.patch.object(rerun_unacquired.time, "sleep") as sleep, \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            code = main()
        return code, output.getvalue(), api, [call.args[0] for call in sleep.call_args_list]

    def assert_rerun(self, result):
        self.assertEqual((result[0], result[2].posts), (0, [f"actions/runs/{RUN_ID}/rerun-failed-jobs"]), result[1])

    def assert_left_alone(self, result, reason, code):
        """`code` 1 turns the robot's own run red: a person has to look."""
        self.assertEqual((result[0], result[2].posts), (code, []), result[1])
        self.assertIn(reason, result[1])
        self.assertEqual("::error::" in result[1], bool(code))

    def test_missing_machines_alone_start_another_attempt_at_once(self):
        for jobs in ([no_mac()], [no_mac(), no_mac("build / install_macos (macos, x86_64)", None)]):
            result = self.go(FINE + jobs)
            self.assert_rerun(result)
            self.assertEqual(result[3], [])
            self.assertIn("第 2 轮", result[1])

    def test_a_job_that_really_failed_is_left_to_a_person(self):
        for conclusion in ("failure", "timed_out", "cancelled"):
            bad = job("build / Build Android APK", conclusion)
            with self.subTest(conclusion=conclusion):
                # Next to a missing Mac everybody would take the red run for the robot's business.
                self.assert_left_alone(self.go(FINE + [no_mac(), bad]), bad["name"], code=1)
                self.assert_left_alone(self.go(FINE + [bad], run(attempt=2)), bad["name"], code=1)
                self.assert_left_alone(self.go(FINE + [bad]), bad["name"], code=0)

    def test_unknown_reason_is_reported_instead_of_guessed(self):
        result = self.go(FINE + [no_mac()], note="The run was canceled by @someone.")
        self.assert_left_alone(result, "canceled by @someone", code=1)

    def test_ordinary_pushes_of_older_branches_are_not_retried(self):
        self.assert_left_alone(self.go(FINE + [no_mac()], run(branch="develop")), "平时推分支", code=0)
        for current in (run(branch="develop", message=BETA), run(branch="main", message=ALPHA),
                        manual("手动运行：CI 版", NUMBER), manual(number=NUMBER)):
            self.assert_rerun(self.go(FINE + [no_mac()], current))

    def test_runs_of_other_channels_do_not_stop_a_release(self):
        tag, beta = run(), run(branch="develop", message=BETA)
        for current, other in (
            (tag, run(NUMBER - 1, branch="v4.9.10")),
            (tag, run(LATER, branch="main")),
            (tag, run(LATER, branch="develop", message=BETA)),
            (tag, run(LATER, event="pull_request", branch="main")),
            (tag, manual("手动运行：CI 版")),
            (tag, manual("手动运行：公测")),
            (beta, run(LATER, branch="develop")),
            (beta, run(LATER, branch="main", message=ALPHA)),
            (beta, manual("手动运行：内测")),
            (manual("手动运行：CI 版", NUMBER), run(LATER, branch="v4.9.12")),
            (manual("手动运行：CI 版", NUMBER), run(LATER, branch="main")),
        ):
            with self.subTest(current=current, other=other):
                self.assert_rerun(self.go(FINE + [no_mac()], current, others=[other]))

    def test_newer_run_of_the_same_channel_replaces_this_one(self):
        tag, beta = run(), run(branch="develop", message=BETA)
        for current, other in (
            (tag, {"branch": "v4.9.12"}),
            (tag, {"event": "workflow_dispatch", "branch": "main", "title": "手动运行：CI 版（正式发布）"}),
            (beta, {"branch": "main", "message": BETA}),
            (beta, {"event": "workflow_dispatch", "branch": "main", "title": "手动运行：公测"}),
            # The stable version is out or on its way: the beta before it is pointless.
            (beta, {"branch": "v4.9.12"}),
            (manual("手动运行：CI 版", NUMBER), {"branch": "develop"}),
        ):
            for status, conclusion, code in (("in_progress", None, 0), ("queued", None, 0), ("completed", "success", 0),
                                             ("completed", "failure", 1), ("completed", "cancelled", 1)):
                newer = run(LATER, status=status, conclusion=conclusion, **other)
                with self.subTest(current=current, newer=newer):
                    self.assert_left_alone(self.go(FINE + [no_mac()], current, others=[newer]), newer["html_url"], code)

    def test_manual_run_without_a_known_title_is_left_to_a_person(self):
        # Started from a branch whose install.yml does not name the channel yet.
        for status, conclusion in (("in_progress", None), ("completed", "success"), ("completed", "failure")):
            other = manual(status=status, conclusion=conclusion)
            self.assert_left_alone(self.go(FINE + [no_mac()], others=[other]), "看不出是哪个通道", code=1)

    def test_deleting_the_tag_takes_the_release_back(self):
        self.assert_left_alone(self.go(FINE + [no_mac()], tags=()), "标签 v4.9.11 已经删掉", code=0)
        # The lookup answers by prefix, so v4.9.11 being there must not vouch for v4.9.1.
        self.assert_left_alone(self.go(FINE + [no_mac()], run(branch="v4.9.1"), tags=("v4.9.11",)),
                               "标签 v4.9.1 已经删掉", code=0)
        self.assert_rerun(self.go(FINE + [no_mac()], run(branch="develop", message=BETA), tags=()))

    def test_someone_else_was_faster(self):
        result = self.go(FINE + [no_mac()], reads=[run(attempt=2, status="queued")])
        self.assert_left_alone(result, "已经有人重跑过", code=0)

    def test_late_or_failed_reads_are_repeated(self):
        reads = [run(status="in_progress"), ReleaseError("HTTP 502"), TimeoutError("slow"), run(attempt=0)]
        result = self.go(FINE + [no_mac()], reads=reads)
        self.assert_rerun(result)
        self.assertEqual(result[3], [TRY_DELAY] * 4)
        self.assert_left_alone(self.go(FINE + [no_mac()], reads=[ReleaseError("HTTP 502")] * TRIES), "HTTP 502", code=1)
        for jobs in (FINE, FINE + [no_mac(), job("build / install_macos (macos, x86_64)", None)]):
            self.assert_left_alone(self.go(jobs), "结果却还没齐", code=1)

    def test_lost_answer_does_not_start_two_attempts(self):
        self.assert_rerun(self.go(FINE + [no_mac()], lost=1))

    def test_later_attempts_pause_and_the_budget_ends(self):
        for attempt, sleeps in ((QUICK_ATTEMPTS, []), (QUICK_ATTEMPTS + 1, [PAUSE]), (MAX_ATTEMPTS - 1, [PAUSE])):
            with self.subTest(attempt=attempt):
                result = self.go(FINE + [no_mac()], run(attempt=attempt))
                self.assert_rerun(result)
                self.assertEqual(result[3], sleeps)
        self.assert_left_alone(self.go(FINE + [no_mac()], run(attempt=MAX_ATTEMPTS)), "不再自动重跑", code=1)
        # GitHub refuses the 51st re-run; a person needs a few of them once this script has given up.
        self.assertLess(MAX_ATTEMPTS, 50)


class WorkflowChecks(unittest.TestCase):
    def setUp(self):
        self.workflow = (ROOT / ".github/workflows/rerun-unacquired.yml").read_text(encoding="utf-8")
        self.entry = (ROOT / ".github/workflows/install.yml").read_text(encoding="utf-8")

    def test_it_follows_the_install_workflow_by_name(self):
        name = re.search(r"^name: (.+)$", self.entry, re.M).group(1)
        self.assertIn(f"workflows: [{name}]\n    types: [completed]", self.workflow)
        self.assertIn("python3 scripts/verify_rerun_unacquired.py", self.entry)

    def test_it_passes_on_the_run_that_failed(self):
        for name, value in (("GH_TOKEN", "github.token"), ("RUN_ID", "github.event.workflow_run.id"),
                            ("RUN_ATTEMPT", "github.event.workflow_run.run_attempt")):
            self.assertIn(f"\n          {name}: ${{{{ {value} }}}}\n", self.workflow)
        self.assertIn("run: python3 scripts/rerun_unacquired.py", self.workflow)

    def test_it_runs_our_own_script_with_just_enough_rights(self):
        # Only the default branch's code may see this token, and only for runs nobody outside can start.
        self.assertNotRegex(self.workflow, r"\n\s+ref:")
        self.assertIn("\npermissions: {}\n", self.workflow)
        for right in ("contents: read", "actions: write", "checks: read"):
            self.assertIn(right, self.workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'failure'", self.workflow)
        self.assertIn("""contains(fromJSON('["push", "workflow_dispatch"]'), github.event.workflow_run.event)""", self.workflow)

    def test_the_job_outlives_the_longest_pause(self):
        minutes = int(re.search(r"timeout-minutes: (\d+)", self.workflow).group(1))
        self.assertGreater(minutes * 60, PAUSE + TRIES * TRY_DELAY + 600)

    def test_the_script_and_install_mean_the_same_groups(self):
        self.assertIn("      group: ${{ github.workflow }}-${{ needs.route.outputs.concurrency_group }}\n", self.entry)
        self.assertIn("concurrency_group: ${{ steps.channel.outputs.concurrency_group }}", self.entry)

    def test_titles_of_manual_runs_tell_their_channel(self):
        title = re.search(r"^run-name: >-\n((?:  .*\n)+)", self.entry, re.M).group(1)
        self.assertIn("github.event_name == 'workflow_dispatch' && (", title)
        choices = re.findall(r"inputs\.(\w+) && '([^']+)'", title)
        otherwise = re.search(r"\|\|\s+'([^']+)'\) \|\| '' \}\}\n$", title).group(1)
        for flags in itertools.product((False, True), repeat=3):
            inputs = dict(zip(("deploy_alpha", "deploy_beta", "ci_as_stable"), flags))
            shown = next((text for flag, text in choices if inputs[flag]), otherwise)
            with self.subTest(inputs=inputs, title=shown):
                group = resolve("workflow_dispatch", "refs/heads/develop", {"inputs": inputs})["concurrency_group"]
                self.assertEqual(concurrency_groups(manual(shown)), {group})


if __name__ == "__main__":
    unittest.main()
