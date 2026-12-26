#!/usr/bin/env python3
"""Unit tests for cross-run Gecko artifact selection, with no network access."""

import hashlib
import contextlib
import io
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import URLError


SCRIPT = Path(__file__).with_name("find-maam-resume.py")
SPEC = importlib.util.spec_from_file_location("find_maam_resume", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

REPOSITORY = "IVESHOWARD/multi-agent-account-manager"
WRAPPER = "6cbecf73c56a923c2a90e3a6fe20894adf5018dc"
SOURCE = "ba68a05db168d36ccd75c1a8ecd3b0aa543e9a6d"
REF = "ios-gecko-0.1.15"
SCOPE = hashlib.sha256(REF.encode()).hexdigest()[:16]
DIST = f"maam-gecko-dist-v2-{WRAPPER}-{SCOPE}-standard"
METADATA = (
    "account-manager-gecko-ios-meta-v2-"
    f"{hashlib.sha256(SOURCE.encode()).hexdigest()[:16]}-{WRAPPER}-{SCOPE}"
)
EMPTY = {"kind": "", "run_id": "", "artifact_name": ""}


class Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.value).encode("utf-8")


def artifact(name, run_id=104, timestamp="2026-12-26T05:00:00Z", *, expired=False,
             branch=REF, artifact_id=1):
    return {
        "id": artifact_id,
        "name": name,
        "created_at": timestamp,
        "expired": expired,
        "workflow_run": {"id": run_id, "head_branch": branch},
    }


def checkpoint(run_id=104, timestamp="2026-12-26T05:00:00Z", **kwargs):
    return artifact(
        f"maam-gecko-checkpoint-v2-{WRAPPER}-{SCOPE}-standard-{run_id}-1",
        run_id, timestamp, **kwargs,
    )


def run(run_id=104, **overrides):
    return dict({
        "id": run_id, "head_branch": REF, "status": "completed",
        "workflow_id": 7, "event": "workflow_dispatch", "conclusion": "failure",
    }, **overrides)


class FakeAPI:
    def __init__(self, artifacts=(), runs=()):
        self.artifacts = list(artifacts)
        self.runs = {str(item["id"]): item for item in runs}
        self.calls = []

    def __call__(self, request, timeout):
        if timeout != 30 or request.get_header("Authorization") != "Bearer test-token":
            raise AssertionError("API timeout or authentication header missing")
        url = urlsplit(request.full_url)
        prefix = f"/repos/{REPOSITORY}/actions"
        self.calls.append(url.path + ("?" + url.query if url.query else ""))
        if url.path == prefix + "/artifacts":
            query = parse_qs(url.query)
            if query["per_page"] != ["100"]:
                raise AssertionError("missing pagination")
            start = (int(query["page"][0]) - 1) * 100
            return Response({"artifacts": self.artifacts[start:start + 100]})
        if url.path == prefix + "/workflows/ios-gecko-dispatch.yml":
            return Response({"id": 7})
        if url.path.startswith(prefix + "/runs/"):
            return Response(self.runs[url.path.rsplit("/", 1)[1]])
        raise AssertionError(f"Unexpected API call: {request.full_url}")


class ResumeDiscoveryTests(unittest.TestCase):
    def discover(self, api, **overrides):
        kwargs = dict(
            api_url="https://api.github.test", repository=REPOSITORY,
            ref_name=REF, current_run_id="106", wrapper=WRAPPER,
            source_ref=SOURCE, artifact_scope=SCOPE, target_tag=REF,
            token="test-token", opener=api,
        )
        kwargs.update(overrides)
        return MODULE.discover(**kwargs)

    def test_selects_ipa_with_matching_metadata_at_equal_timestamp(self):
        api = FakeAPI([
            checkpoint(), artifact(DIST), artifact("account-manager-gecko-ios"),
            artifact(METADATA),
        ], [run()])
        self.assertEqual(self.discover(api), {
            "kind": "ipa", "run_id": "104", "artifact_name": "account-manager-gecko-ios",
        })

    def test_older_completed_stage_beats_newer_checkpoint_across_runs(self):
        for stage, extras in ((DIST, []), ("account-manager-gecko-ios", [artifact(METADATA, 103)])):
            with self.subTest(stage=stage):
                api = FakeAPI([
                    checkpoint(105, "2026-12-26T05:04:00Z"),
                    artifact(stage, 103), *extras,
                ], [run(103), run(105)])
                self.assertEqual(self.discover(api)["run_id"], "103")

    def test_main_dispatch_can_resume_artifacts_from_the_release_tag_run(self):
        api = FakeAPI([checkpoint()], [run()])
        result = self.discover(api, ref_name="main", target_tag=REF)
        self.assertEqual(result["kind"], "checkpoint")

    def test_main_dispatch_can_resume_its_own_scoped_artifacts(self):
        api = FakeAPI([checkpoint(branch="main")], [run(head_branch="main")])
        result = self.discover(api, ref_name="main", target_tag=REF)
        self.assertEqual(result["kind"], "checkpoint")

    def test_main_dispatch_does_not_mix_release_scopes(self):
        other_scope = hashlib.sha256(b"ios-gecko-0.1.16").hexdigest()[:16]
        api = FakeAPI([
            artifact(DIST.replace(SCOPE, other_scope), branch="main"),
            artifact(
                f"maam-gecko-checkpoint-v2-{WRAPPER}-{other_scope}-standard-104-1",
                branch="main",
            ),
            artifact("account-manager-gecko-ios", branch="main"),
            artifact(METADATA.replace(SCOPE, other_scope), branch="main"),
        ], [run(head_branch="main")])
        self.assertEqual(self.discover(api, ref_name="main", target_tag=REF), EMPTY)

    def test_ignores_expired_and_unpaired_ipa(self):
        for metadata in ([], [artifact(METADATA, expired=True)],
                         [artifact(METADATA.replace(WRAPPER, "a" * 40))],
                         [artifact(METADATA, 103)]):
            with self.subTest(metadata=metadata):
                api = FakeAPI([
                    artifact("account-manager-gecko-ios", timestamp="2026-12-26T05:04:00Z"),
                    artifact(DIST, expired=True), checkpoint(), *metadata,
                ], [run()])
                self.assertEqual(self.discover(api)["kind"], "checkpoint")

    def test_ignores_ipa_from_another_source_commit(self):
        api = FakeAPI([artifact("account-manager-gecko-ios"), artifact(METADATA), checkpoint()], [run()])
        self.assertEqual(self.discover(api, source_ref="a" * 40)["kind"], "checkpoint")

    def test_chooses_newest_checkpoint_not_api_order(self):
        api = FakeAPI([
            checkpoint(103), checkpoint(105, "2026-12-26T05:04:00Z"),
            checkpoint(104, "2026-12-26T05:02:00Z"),
        ], [run(103), run(104), run(105)])
        self.assertEqual(self.discover(api)["run_id"], "105")

    def test_uses_artifact_id_to_break_checkpoint_timestamp_ties(self):
        api = FakeAPI([checkpoint(103, artifact_id=2), checkpoint(104, artifact_id=3)], [run(103), run(104)])
        self.assertEqual(self.discover(api)["run_id"], "104")

    def test_current_run_other_tag_wrapper_variant_and_unrelated_artifacts_are_excluded(self):
        other_scope = hashlib.sha256(b"ios-gecko-0.1.16").hexdigest()[:16]
        api = FakeAPI([
            checkpoint(106), checkpoint(branch="other-tag"),
            artifact(DIST.replace(WRAPPER, "a" * 40)), artifact(DIST.replace("standard", "nojemalloc")),
            artifact(f"maam-gecko-dist-v2-{WRAPPER}-{other_scope}-standard"),
            artifact(f"maam-gecko-checkpoint-v2-{WRAPPER}-{other_scope}-standard-104-1"),
            artifact("other-artifact"), artifact("maam-gecko-dist"),
        ])
        self.assertEqual(self.discover(api), EMPTY)
        self.assertEqual(len(api.calls), 1)

    def test_run_must_be_completed_and_belong_to_launcher_and_tag(self):
        for overrides in ({"status": "in_progress"}, {"status": "queued"},
                          {"workflow_id": 8}, {"head_branch": "other-tag"},
                          {"event": "pull_request"}):
            with self.subTest(overrides=overrides):
                api = FakeAPI([checkpoint()], [run(**overrides)])
                self.assertEqual(self.discover(api), EMPTY)

    def test_failed_cancelled_and_successful_completed_runs_can_preserve_progress(self):
        for conclusion in ("success", "failure", "cancelled"):
            with self.subTest(conclusion=conclusion):
                api = FakeAPI([checkpoint()], [run(conclusion=conclusion)])
                self.assertEqual(self.discover(api)["kind"], "checkpoint")

    def test_paginates_artifacts_and_pairs_metadata_across_pages(self):
        api = FakeAPI([
            artifact("account-manager-gecko-ios"),
            *[artifact(f"noise-{index}") for index in range(99)],
            artifact(METADATA),
        ], [run()])
        self.assertEqual(self.discover(api)["kind"], "ipa")
        self.assertEqual(sum("/artifacts?" in call for call in api.calls), 2)

    def test_run_validation_is_cached_for_multiple_artifacts(self):
        api = FakeAPI([checkpoint(), artifact(DIST)], [run(workflow_id=8)])
        self.assertEqual(self.discover(api), EMPTY)
        self.assertEqual(sum("/runs/104" in call for call in api.calls), 1)

    def test_search_limit_fails_instead_of_silently_discarding_older_progress(self):
        api = FakeAPI([artifact(f"noise-{index}") for index in range(100)])
        with patch.object(MODULE, "MAX_PAGES", 1), self.assertRaisesRegex(MODULE.SearchLimitError, "search limit"):
            self.discover(api)

    def test_rejects_mutable_source_invalid_wrapper_repository_and_missing_token(self):
        for overrides in ({"source_ref": "refs/tags/" + REF}, {"wrapper": "main"},
                          {"artifact_scope": "short"},
                          {"target_tag": "other-release"},
                          {"repository": "owner/repo/extra"}, {"token": ""}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.discover(FakeAPI(), **overrides)

    def test_empty_repository_has_no_resume_outputs(self):
        self.assertEqual(self.discover(FakeAPI()), EMPTY)

    def test_api_failure_warns_and_falls_back_to_clean_build(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "github-output"
            env = {
                "GITHUB_REPOSITORY": REPOSITORY, "RUN_REF_NAME": REF,
                "ARTIFACT_SCOPE": SCOPE,
                "TARGET_TAG": REF,
                "GITHUB_RUN_ID": "106", "WRAPPER": WRAPPER, "SOURCE_REF": SOURCE,
                "GH_TOKEN": "test-token", "GITHUB_OUTPUT": str(output),
            }
            stdout = io.StringIO()
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(MODULE, "discover", side_effect=URLError("offline")), \
                 contextlib.redirect_stdout(stdout):
                MODULE.main()
            self.assertEqual(output.read_text(), "kind=\nrun_id=\nartifact_name=\n")
            self.assertIn("::warning::Could not inspect earlier Gecko artifacts", stdout.getvalue())

    def test_search_limit_fails_closed_instead_of_losing_known_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "github-output"
            env = {
                "GITHUB_REPOSITORY": REPOSITORY, "RUN_REF_NAME": REF,
                "ARTIFACT_SCOPE": SCOPE,
                "TARGET_TAG": REF,
                "GITHUB_RUN_ID": "106", "WRAPPER": WRAPPER, "SOURCE_REF": SOURCE,
                "GH_TOKEN": "test-token", "GITHUB_OUTPUT": str(output),
            }
            with patch.dict("os.environ", env, clear=True), \
                 patch.object(MODULE, "discover", side_effect=MODULE.SearchLimitError("too many")), \
                 self.assertRaisesRegex(MODULE.SearchLimitError, "too many"):
                MODULE.main()
            self.assertFalse(output.exists())

    def test_outputs_are_appended_and_newlines_are_rejected_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out"
            MODULE.write_outputs(str(output), EMPTY)
            expected = "kind=\nrun_id=\nartifact_name=\n"
            self.assertEqual(output.read_text(), expected)
            with self.assertRaisesRegex(ValueError, "newline"):
                MODULE.write_outputs(str(output), dict(EMPTY, artifact_name="unsafe\nvalue"))
            self.assertEqual(output.read_text(), expected)


if __name__ == "__main__":
    unittest.main()
