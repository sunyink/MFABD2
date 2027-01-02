"""Offline checks for dispatching the Android release build and waiting for its run."""

import contextlib
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
from urllib.error import URLError

import dispatch_android
from dispatch_android import MAX_MISSES, dispatch, identity_for, main, wait
import release_guard
from release_guard import GitHub, ReleaseError


ROOT = Path(__file__).resolve().parents[1]
RUN_ID = 46909358754
TAG = "v4.8.4"
SHA = "2e9e22d70249a3f9fa292da86aae0bd4dcaede45"
dispatch_android.POLL_INTERVAL = 0


def not_found(endpoint):
    return ReleaseError(f"GitHub GET {endpoint} failed: HTTP 404")


def run(status, conclusion=None):
    return {"id": RUN_ID, "status": status, "conclusion": conclusion}


class FakeGitHub:
    """Answers the dispatch once, then serves the scripted run reads in order."""

    def __init__(self, reads, dispatched=None):
        self.reads = list(reads)
        self.dispatched = {"workflow_run_id": RUN_ID} if dispatched is None else dispatched
        self.posts = []
        self.read_count = 0

    def request(self, method, endpoint, body=None):
        if method == "POST":
            self.posts.append((endpoint, body))
            return self.dispatched
        assert (method, endpoint) == ("GET", f"actions/runs/{RUN_ID}"), (method, endpoint)
        self.read_count += 1
        answer = self.reads.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def quietly(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        return function(*args), output.getvalue()


class DispatchChecks(unittest.TestCase):
    def test_dispatch_sends_the_load_bearing_fields(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({"workflow_run_id": RUN_ID}).encode()
        with mock.patch.object(release_guard, "urlopen", return_value=response) as urlopen:
            run_id = dispatch(GitHub("example/test", "token"), TAG, TAG, SHA, "release")
        self.assertEqual(run_id, RUN_ID)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertTrue(request.full_url.endswith("/repos/example/test/actions/workflows/android.yml/dispatches"))
        # Older API versions do not know return_run_details and answer 204 without a run ID.
        self.assertEqual(request.get_header("X-github-api-version"), "2026-03-10")
        self.assertEqual(json.loads(request.data), {
            "ref": TAG,
            "inputs": {"version_name": TAG, "release_build": True, "source_sha": SHA, "identity": "release"},
            "return_run_details": True,
        })

    def test_dispatch_without_a_usable_run_id_fails(self):
        for answer in ({}, [], {"workflow_run_id": None}, {"workflow_run_id": "46909358754"},
                       {"workflow_run_id": True}, {"workflow_run_id": 0}):
            with self.subTest(answer=answer):
                api = FakeGitHub([], dispatched=answer)
                with self.assertRaisesRegex(ReleaseError, "Missing Android workflow run ID"):
                    dispatch(api, TAG, TAG, SHA, "release")
                self.assertEqual(len(api.posts), 1)

    def test_dispatch_cut_off_midway_fails_without_a_second_build(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = IncompleteRead(b"{", 40)
        with mock.patch.object(release_guard, "urlopen", return_value=response) as urlopen:
            with self.assertRaisesRegex(ReleaseError, "IncompleteRead"):
                dispatch(GitHub("example/test", "token"), TAG, TAG, SHA, "release")
        self.assertEqual(urlopen.call_count, 1)

    def test_only_the_ci_channel_uses_the_ci_identity(self):
        self.assertEqual(identity_for("ci"), "ci")
        for version_type in ("release", "beta", "alpha", ""):
            self.assertEqual(identity_for(version_type), "release")


class WaitChecks(unittest.TestCase):
    def test_run_46909057092_job_list_lag_no_longer_fails(self):
        # 44462327172: the run itself answered 404 first. 46909057092: the run was readable but
        # gh run watch also read the job list, which still answered 404. Only the run is read now.
        api = FakeGitHub([not_found(f"actions/runs/{RUN_ID}"), run("queued"), run("queued"),
                          run("in_progress"), run("completed", "success")])
        conclusion, output = quietly(wait, api, RUN_ID)
        self.assertEqual(conclusion, "success")
        self.assertEqual(api.read_count, 5)
        self.assertEqual(re.findall(r": (\w+)$", output, re.M), ["queued", "in_progress", "completed"])

    def test_any_failed_read_is_retried_and_the_count_resets(self):
        failures = [not_found(f"actions/runs/{RUN_ID}"), ReleaseError("HTTP 502"), URLError("reset"),
                    TimeoutError("read timed out"), ValueError("invalid JSON"), {"id": RUN_ID}, []]
        failures = (failures * MAX_MISSES)[:MAX_MISSES - 1]
        api = FakeGitHub(failures + [run("in_progress")] + failures + [run("completed", "failure")])
        conclusion, _ = quietly(wait, api, RUN_ID)
        self.assertEqual(conclusion, "failure")
        self.assertEqual(api.read_count, 2 * MAX_MISSES)

    def test_a_response_cut_off_midway_is_retried(self):
        # Goes through the real GitHub.request: that is where the exception gets its type.
        response = mock.MagicMock()
        response.__enter__.return_value.read.side_effect = [
            IncompleteRead(b'{"id"', 40), json.dumps(run("completed", "success")).encode()]
        with mock.patch.object(release_guard, "urlopen", return_value=response) as urlopen:
            conclusion, _ = quietly(wait, GitHub("example/test", "token"), RUN_ID)
        self.assertEqual(conclusion, "success")
        self.assertEqual(urlopen.call_count, 2)

    def test_a_run_that_never_becomes_readable_fails_after_the_limit(self):
        api = FakeGitHub([not_found(f"actions/runs/{RUN_ID}")] * (MAX_MISSES + 5))
        with self.assertRaisesRegex(ReleaseError, f"unreadable after {MAX_MISSES} attempts"):
            quietly(wait, api, RUN_ID)
        self.assertEqual(api.read_count, MAX_MISSES)


class MainChecks(unittest.TestCase):
    def run_main(self, reads, version_type="release"):
        api = FakeGitHub(reads)
        with tempfile.TemporaryDirectory() as directory:
            output_path, summary_path = Path(directory, "output"), Path(directory, "summary")
            environment = {
                "GITHUB_REPOSITORY": "example/test", "GH_TOKEN": "token", "RELEASE_TAG": TAG,
                "SOURCE_REF": TAG, "SOURCE_SHA": SHA, "VERSION_TYPE": version_type,
                "GITHUB_OUTPUT": str(output_path), "GITHUB_STEP_SUMMARY": str(summary_path),
            }
            with (mock.patch.dict(os.environ, environment),
                  mock.patch.object(dispatch_android, "GitHub", return_value=api),
                  contextlib.redirect_stdout(io.StringIO()),
                  contextlib.redirect_stderr(io.StringIO()) as errors):
                code = main()
            read = lambda path: path.read_text(encoding="utf-8") if path.exists() else ""
            return code, api, read(output_path), read(summary_path), errors.getvalue()

    def test_successful_run_hands_its_id_and_identity_to_the_release_job(self):
        for version_type, identity in (("release", "release"), ("ci", "ci")):
            with self.subTest(version_type=version_type):
                code, api, output, summary, _ = self.run_main(
                    [run("queued"), run("completed", "success")], version_type)
                self.assertEqual(code, 0)
                self.assertEqual(api.posts[0][1]["inputs"]["identity"], identity)
                self.assertEqual(output, f"run_id={RUN_ID}\nidentity={identity}\n")
                self.assertIn(f"https://github.com/example/test/actions/runs/{RUN_ID}", summary)

    def test_unsuccessful_or_unreachable_run_fails_without_outputs(self):
        for reads in ([run("completed", "failure")], [run("completed", "cancelled")],
                      [not_found(f"actions/runs/{RUN_ID}")] * MAX_MISSES):
            with self.subTest(reads=reads[0]):
                code, _, output, summary, errors = self.run_main(reads)
                self.assertEqual(code, 1)
                self.assertEqual(output, "")
                self.assertIn("::error::", errors)
                # The link is written before waiting so a failed run can still be found.
                self.assertIn(str(RUN_ID), summary)


class WorkflowChecks(unittest.TestCase):
    def test_android_job_runs_this_script(self):
        workflow = (ROOT / ".github/workflows/install-build.yml").read_text(encoding="utf-8")
        android = workflow.split("\n  android:\n", 1)[1].split("\n  changelog:\n", 1)[0]
        self.assertIn("uses: actions/checkout@", android)
        self.assertRegex(android, r"id: build\n(?:\s+#[^\n]*\n)*\s+timeout-minutes: \d+")
        self.assertIn("run: python3 scripts/dispatch_android.py", android)
        # Exact sources: a wrong VERSION_TYPE would ship the wrong package identity and signature.
        for name, source in (("GH_TOKEN", "secrets.GITHUB_TOKEN"),
                             ("RELEASE_TAG", "needs.meta.outputs.tag"),
                             ("SOURCE_REF", "github.ref_name"),
                             ("SOURCE_SHA", "github.sha"),
                             ("VERSION_TYPE", "needs.meta.outputs.version_type")):
            self.assertRegex(android, rf"\n\s+{name}: \$\{{\{{ {re.escape(source)} \}}\}}\n")
        self.assertIn("run_id: ${{ steps.build.outputs.run_id }}", android)
        self.assertIn("identity: ${{ steps.build.outputs.identity }}", android)

    def test_no_workflow_waits_with_gh_run_watch(self):
        # gh run watch gives up on the first 404 from any endpoint it reads; see dispatch_android.py.
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            with self.subTest(workflow=path.name):
                commands = re.findall(r"^(?!\s*#).*\bgh run watch\b.*$", path.read_text(encoding="utf-8"), re.M)
                self.assertEqual(commands, [])

    def test_entry_workflow_runs_these_checks(self):
        entry = (ROOT / ".github/workflows/install.yml").read_text(encoding="utf-8")
        self.assertIn("python3 scripts/verify_dispatch_android.py", entry)


if __name__ == "__main__":
    unittest.main()
