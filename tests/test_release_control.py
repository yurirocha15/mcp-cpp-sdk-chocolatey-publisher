from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from publisher.github_api import GitHubApiError, require_gh_version
from publisher.moderation import (
    ModerationError,
    close_approved,
    fetch_feed_status,
    parse_feed_status,
)
from publisher.submission import (
    SubmissionError,
    claim_body,
    claim_identity,
    decide_claim,
    prepare_handoff,
    record_claim,
    sha256,
    submitted_claim_version,
)
from publisher.verify_release import _verify_publication_contract
from publisher.verify_source import (
    SOURCE_RUN_ATTEMPTS,
    SOURCE_RUN_INTERVAL_SECONDS,
    SOURCE_RUN_MAX_CONSECUTIVE_FAILURES,
    SourceVerificationError,
    verify_execution_context,
    verify_source_state,
)


PUBLISHER = "yurirocha15/mcp-cpp-sdk-chocolatey-publisher"
SOURCE = "yurirocha15/mcp-cpp-sdk"
ROOT = Path(__file__).resolve().parents[1]


def dispatch() -> dict[str, str]:
    value = {
        "source_tag": "v0.2.0",
        "source_commit_sha": "0" * 40,
        "source_workflow_head_sha": "1" * 40,
        "provider_control_sha": "2" * 40,
        "github_release_id": "10",
        "source_workflow_run_id": "20",
        "release_manifest_sha256": "3" * 64,
    }
    value["request_uuid"] = str(
        uuid5(
            NAMESPACE_URL,
            f"{SOURCE}:{value['source_tag']}:{value['release_manifest_sha256']}:chocolatey",
        )
    )
    return value


class FakeSourceApi:
    def __init__(self) -> None:
        self.run_head_sha = "1" * 40

    def __call__(self, method: str, endpoint: str, payload=None):
        if endpoint == f"repos/{SOURCE}":
            return {
                "id": 101,
                "full_name": SOURCE,
                "default_branch": "main",
                "archived": False,
                "disabled": False,
                "owner": {"id": 202},
            }
        if endpoint.endswith("/releases/tags/v0.2.0"):
            return {
                "id": 10,
                "tag_name": "v0.2.0",
                "draft": False,
                "prerelease": False,
                "immutable": True,
            }
        if endpoint.endswith("/actions/runs/20"):
            return {
                "status": "completed",
                "event": "workflow_dispatch",
                "conclusion": "success",
                "head_sha": self.run_head_sha,
                "head_branch": "main",
                "path": ".github/workflows/release.yml",
                "repository": {"id": 101, "full_name": SOURCE},
            }
        raise AssertionError(endpoint)


class SourceVerificationTests(unittest.TestCase):
    def test_isolated_runner_executes_dispatch_validator(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            environment = dict(os.environ)
            environment["DISPATCH_JSON"] = json.dumps(dispatch())
            environment["GITHUB_OUTPUT"] = str(output)
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "run_publisher_tool.py",
                    "validate_dispatch",
                ],
                cwd=ROOT,
                env=environment,
                check=False,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("source_workflow_head_sha=" + "1" * 40, output.read_text())

    def test_github_cli_version_is_a_minimum(self) -> None:
        for version in ("2.96.0", "2.102.0", "3.0.0"):
            valid = subprocess.CompletedProcess(
                [], 0, stdout=f"gh version {version} (2026-06-25)\n".encode(), stderr=b""
            )
            with self.subTest(version=version), patch(
                "publisher.github_api.subprocess.run", return_value=valid
            ):
                require_gh_version()
        wrong = subprocess.CompletedProcess(
            [], 0, stdout=b"gh version 2.95.0 (2026-06-01)\n", stderr=b""
        )
        with (
            patch("publisher.github_api.subprocess.run", return_value=wrong),
            self.assertRaises(GitHubApiError),
        ):
            require_gh_version()

    def test_main_context_binds_exact_provider_commit(self) -> None:
        value = dispatch()

        def context(sha: str, ref: str, workflow_ref: str | None = None) -> None:
            verify_execution_context(
                value,
                repository=PUBLISHER,
                repository_id="303",
                expected_repository_id="303",
                sha=sha,
                ref=ref,
                workflow_ref=workflow_ref
                or f"{PUBLISHER}/.github/workflows/publish.yml@{ref}",
            )

        context(value["provider_control_sha"], "refs/heads/main")
        rejected = (
            ("4" * 40, "refs/heads/main", None),
            (value["provider_control_sha"], "refs/tags/release-control-v3", None),
            (value["provider_control_sha"], "refs/heads/feature", None),
            (
                value["provider_control_sha"],
                "refs/heads/main",
                f"{PUBLISHER}/.github/workflows/publish.yml@refs/heads/feature",
            ),
        )
        for sha, ref, workflow_ref in rejected:
            with self.subTest(sha=sha, ref=ref, workflow_ref=workflow_ref):
                with self.assertRaises(SourceVerificationError):
                    context(sha, ref, workflow_ref)

    def test_resumed_release_uses_workflow_head_not_release_commit(self) -> None:
        value = dispatch()
        self.assertNotEqual(
            value["source_commit_sha"], value["source_workflow_head_sha"]
        )
        verify_source_state(
            FakeSourceApi(),
            value,
            source_repository_id="101",
            source_owner_id="202",
            sleep=lambda _: None,
        )

    def test_source_run_polling_waits_two_hours_at_thirty_seconds(self) -> None:
        self.assertEqual(SOURCE_RUN_INTERVAL_SECONDS, 30)
        self.assertEqual(SOURCE_RUN_ATTEMPTS * SOURCE_RUN_INTERVAL_SECONDS, 7200)
        api = FakeSourceApi()
        polls = {"count": 0}
        original = api.__call__

        def slow(method, endpoint, payload=None):
            result = original(method, endpoint, payload)
            if endpoint.endswith("/actions/runs/20"):
                polls["count"] += 1
                if polls["count"] < 200:
                    return {**result, "status": "in_progress", "conclusion": None}
            return result

        sleeps: list[float] = []
        verify_source_state(
            slow,
            dispatch(),
            source_repository_id="101",
            source_owner_id="202",
            sleep=sleeps.append,
        )
        self.assertEqual(len(sleeps), 199)
        self.assertEqual(set(sleeps), {30})

    def test_source_run_that_never_completes_times_out_after_all_attempts(self) -> None:
        api = FakeSourceApi()
        original = api.__call__
        polls = {"count": 0}

        def never(method, endpoint, payload=None):
            result = original(method, endpoint, payload)
            if endpoint.endswith("/actions/runs/20"):
                polls["count"] += 1
                return {**result, "status": "queued", "conclusion": None}
            return result

        with self.assertRaises(SourceVerificationError):
            verify_source_state(
                never,
                dispatch(),
                source_repository_id="101",
                source_owner_id="202",
                sleep=lambda _: None,
            )
        self.assertEqual(polls["count"], SOURCE_RUN_ATTEMPTS)

    def test_approval_gate_statuses_keep_waiting(self) -> None:
        for status in ("waiting", "requested", "pending", "queued", "in_progress"):
            api = FakeSourceApi()
            original = api.__call__
            polls = {"count": 0}

            def gated(method, endpoint, payload=None, original=original, polls=polls, status=status):
                result = original(method, endpoint, payload)
                if endpoint.endswith("/actions/runs/20"):
                    polls["count"] += 1
                    if polls["count"] < 3:
                        return {**result, "status": status, "conclusion": None}
                return result

            with self.subTest(status=status):
                verify_source_state(
                    gated, dispatch(), source_repository_id="101",
                    source_owner_id="202", sleep=lambda _: None,
                )
                self.assertEqual(polls["count"], 3)

    def _flaky(self, failures_in_a_row: int, cycles: int):
        api = FakeSourceApi()
        original = api.__call__
        polls = {"count": 0}

        def flaky(method, endpoint, payload=None):
            if endpoint.endswith("/actions/runs/20"):
                polls["count"] += 1
                position = (polls["count"] - 1) % (failures_in_a_row + 1)
                if polls["count"] <= cycles * (failures_in_a_row + 1) - 1 and position < failures_in_a_row:
                    raise GitHubApiError("GitHub API request failed")
                if polls["count"] <= cycles * (failures_in_a_row + 1) - 1:
                    return {**original(method, endpoint, payload), "status": "waiting", "conclusion": None}
            return original(method, endpoint, payload)

        return flaky

    def test_four_consecutive_transient_failures_are_tolerated(self) -> None:
        self.assertEqual(SOURCE_RUN_MAX_CONSECUTIVE_FAILURES, 4)
        verify_source_state(
            self._flaky(4, 3), dispatch(), source_repository_id="101",
            source_owner_id="202", sleep=lambda _: None,
        )

    def test_fifth_consecutive_transient_failure_is_raised(self) -> None:
        with self.assertRaises(GitHubApiError):
            verify_source_state(
                self._flaky(5, 3), dispatch(), source_repository_id="101",
                source_owner_id="202", sleep=lambda _: None,
            )

    def test_verify_job_timeout_covers_source_polling(self) -> None:
        workflow = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
        verify = workflow.split("\n  verify:\n", 1)[1].split("\n  claim:\n", 1)[0]
        match = re.search(r"timeout-minutes: ([0-9]+)", verify)
        self.assertIsNotNone(match)
        self.assertGreater(
            int(match.group(1)) * 60,
            SOURCE_RUN_ATTEMPTS * SOURCE_RUN_INTERVAL_SECONDS,
        )

    def test_wrong_source_workflow_head_fails_closed(self) -> None:
        api = FakeSourceApi()
        api.run_head_sha = "4" * 40
        with self.assertRaises(SourceVerificationError):
            verify_source_state(
                api,
                dispatch(),
                source_repository_id="101",
                source_owner_id="202",
                sleep=lambda _: None,
            )


class PublicationContractTests(unittest.TestCase):
    def contract(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "native_targets": [],
            "native_builders": [],
            "channel_targets": {
                "aur": {},
                "homebrew": {},
                "chocolatey": {
                    "package_id": "mcp-cpp-sdk",
                    "architecture": "x86_64",
                    "toolset": "v143",
                    "runtime": "MD",
                },
            },
            "destinations": {
                "cloudsmith": {},
                "homebrew": {},
                "chocolatey": {
                    "repository": PUBLISHER,
                    "repository_id": "303",
                },
                "conan_control": {},
            },
            "conan_requirements": [],
        }

    def verify(self, contract: dict[str, object]) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contract.json"
            path.write_text(json.dumps(contract), encoding="utf-8")
            _verify_publication_contract(path, publisher_repository_id="303")

    def test_signed_destination_is_exact(self) -> None:
        self.verify(self.contract())

    def test_contract_with_former_provider_controls_is_accepted(self) -> None:
        contract = self.contract()
        contract["provider_controls"] = {
            "homebrew": {},
            "chocolatey": {
                "repository": PUBLISHER,
                "control_tag": "release-control-v3",
                "control_commit": "4" * 40,
                "workflow": "publish.yml",
            },
            "conan": {},
        }
        self.verify(contract)

    def test_wrong_destination_or_extra_root_field_fails(self) -> None:
        wrong_destination = self.contract()
        wrong_destination["destinations"]["chocolatey"]["repository_id"] = "304"
        extra_field = self.contract()
        extra_field["unexpected"] = {}
        missing_field = self.contract()
        del missing_field["conan_requirements"]
        for contract in (wrong_destination, extra_field, missing_field):
            with self.assertRaises(ValueError):
                self.verify(contract)


class SubmissionStateTests(unittest.TestCase):
    def test_prepare_handoff_binds_package_script_dispatch_and_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "mcp-cpp-sdk.0.2.0.nupkg"
            package.write_bytes(b"package")
            script = root / "publish.ps1"
            script.write_text("publisher", encoding="utf-8")
            output = root / "submission"
            prepare_handoff(
                output,
                dispatch=dispatch(),
                package=package,
                package_sha256=sha256(package),
                publisher_script=script,
                run_id="30",
                run_attempt="1",
            )
            self.assertEqual(
                {path.name for path in output.iterdir()},
                {"identity.json", package.name, "publish.ps1"},
            )
            identity = json.loads((output / "identity.json").read_text())
            self.assertEqual(identity["source_workflow_head_sha"], "1" * 40)
            self.assertEqual(identity["publisher_script_sha256"], sha256(script))

    def test_claim_is_idempotent_across_source_workflow_retries(self) -> None:
        first_dispatch = dispatch()
        identity = claim_identity(
            first_dispatch,
            package_name="mcp-cpp-sdk.0.2.0.nupkg",
            package_sha256="a" * 64,
        )
        retry_dispatch = dict(first_dispatch)
        retry_dispatch["source_workflow_head_sha"] = "4" * 40
        retry_dispatch["source_workflow_run_id"] = "21"
        self.assertEqual(
            identity,
            claim_identity(
                retry_dispatch,
                package_name="mcp-cpp-sdk.0.2.0.nupkg",
                package_sha256="a" * 64,
            ),
        )
        issue = {"number": 7, "body": claim_body(identity, "SUBMITTED")}
        decision = decide_claim([issue], identity)
        self.assertTrue(decision.already_submitted)
        self.assertEqual(decision.issue_number, 7)

    def test_same_request_resumes_its_own_preparing_claim(self) -> None:
        identity = claim_identity(
            dispatch(),
            package_name="mcp-cpp-sdk.0.2.0.nupkg",
            package_sha256="a" * 64,
        )
        decision = decide_claim(
            [{"number": 7, "body": claim_body(identity, "PREPARING")}], identity
        )
        self.assertEqual(decision.issue_number, 7)
        self.assertFalse(decision.already_submitted)
        self.assertIsNone(decision.new_body)

    def test_other_request_does_not_resume_a_preparing_claim(self) -> None:
        identity = claim_identity(
            dispatch(),
            package_name="mcp-cpp-sdk.0.2.0.nupkg",
            package_sha256="a" * 64,
        )
        other = dict(identity)
        other["request_uuid"] = "00000000-0000-4000-8000-000000000002"
        with self.assertRaises(SubmissionError):
            decide_claim(
                [{"number": 7, "body": claim_body(other, "PREPARING")}], identity
            )

    def test_conflicting_claims_fail_closed(self) -> None:
        identity = claim_identity(
            dispatch(),
            package_name="mcp-cpp-sdk.0.2.0.nupkg",
            package_sha256="a" * 64,
        )
        conflicting = dict(identity)
        conflicting["package_sha256"] = "b" * 64
        with self.assertRaises(SubmissionError):
            decide_claim(
                [{"number": 7, "body": claim_body(conflicting, "SUBMITTED")}],
                identity,
            )

    def test_record_reads_preparing_claim_before_mutating(self) -> None:
        identity = claim_identity(
            dispatch(),
            package_name="mcp-cpp-sdk.0.2.0.nupkg",
            package_sha256="a" * 64,
        )

        class FakeIssueApi:
            def __init__(self) -> None:
                self.body = claim_body(identity, "PREPARING")

            def __call__(self, method, endpoint, payload=None):
                if method == "GET":
                    return {"number": 7, "body": self.body}
                self.body = payload["body"]
                return {"number": 7, "body": self.body}

        api = FakeIssueApi()
        with patch("publisher.submission.GhApi", return_value=api):
            record_claim(
                dispatch(),
                issue_number="7",
                package_name="mcp-cpp-sdk.0.2.0.nupkg",
                package_sha256="a" * 64,
            )
        self.assertIn('"state":"SUBMITTED"', api.body)


def feed_entry(package: str, version: str, status: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<entry xmlns="http://www.w3.org/2005/Atom"'
        ' xmlns:d="http://schemas.microsoft.com/ado/2007/08/dataservices"'
        ' xmlns:m="http://schemas.microsoft.com/ado/2007/08/dataservices/metadata">'
        f"<id>https://community.chocolatey.org/api/v2/Packages(Id='{package}',Version='{version}')</id>"
        f'<title type="text">{package}</title>'
        f"<m:properties><d:Version>{version}</d:Version>"
        f"<d:PackageStatus>{status}</d:PackageStatus></m:properties>"
        "</entry>"
    ).encode("utf-8")


class ModerationTests(unittest.TestCase):
    def identity(self, version: str = "0.2.0") -> dict[str, str]:
        value = dispatch()
        value["source_tag"] = f"v{version}"
        return claim_identity(
            value,
            package_name=f"mcp-cpp-sdk.{version}.nupkg",
            package_sha256="a" * 64,
        )

    def test_submitted_claim_names_its_version(self) -> None:
        body = claim_body(self.identity(), "SUBMITTED")
        self.assertEqual(submitted_claim_version(body), "0.2.0")

    def test_preparing_claim_has_no_version_to_close(self) -> None:
        body = claim_body(self.identity(), "PREPARING")
        self.assertIsNone(submitted_claim_version(body))

    def test_edited_claim_fails_closed(self) -> None:
        body = claim_body(self.identity(), "SUBMITTED") + "edited\n"
        with self.assertRaises(SubmissionError):
            submitted_claim_version(body)
        renamed = claim_body(self.identity(), "SUBMITTED").replace(
            "version=0.2.0", "version=0.3.0"
        )
        with self.assertRaises(SubmissionError):
            submitted_claim_version(renamed)

    def test_feed_status_is_read_from_the_exact_entry(self) -> None:
        self.assertEqual(
            parse_feed_status(feed_entry("mcp-cpp-sdk", "0.2.0", "Approved"), "0.2.0"),
            "Approved",
        )
        self.assertEqual(
            parse_feed_status(feed_entry("mcp-cpp-sdk", "0.2.0", "Submitted"), "0.2.0"),
            "Submitted",
        )
        for document in (
            feed_entry("other-package", "0.2.0", "Approved"),
            feed_entry("mcp-cpp-sdk", "0.3.0", "Approved"),
            feed_entry("mcp-cpp-sdk", "0.2.0", ""),
            b"<entry",
        ):
            with self.assertRaises(ModerationError):
                parse_feed_status(document, "0.2.0")

    def test_feed_request_needs_a_stable_version(self) -> None:
        for version in ("0.2.0-rc.1", "0.2.0')", ""):
            with self.assertRaises(ModerationError):
                fetch_feed_status(version)

    def test_only_approved_submitted_claims_are_closed(self) -> None:
        issues = [
            {"number": 7, "body": claim_body(self.identity("0.2.0"), "SUBMITTED")},
            {"number": 9, "body": claim_body(self.identity("0.3.0"), "SUBMITTED")},
            {"number": 10, "body": claim_body(self.identity("0.4.0"), "PREPARING")},
            {"number": 11, "body": "not a claim", "pull_request": {}},
        ]
        statuses = {"0.2.0": "Approved", "0.3.0": "Submitted"}
        calls: list[tuple[str, str, object]] = []

        def api(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "PATCH":
                return {"number": 7, "state": "closed"}
            return {"id": 1}

        report, errors = close_approved(issues, api, statuses.__getitem__)
        self.assertEqual(errors, [])
        self.assertEqual(
            report,
            [
                "#7: mcp-cpp-sdk 0.2.0 is Approved, closed",
                "#9: mcp-cpp-sdk 0.3.0 is Submitted, left open",
                "#10: PREPARING, left open",
            ],
        )
        self.assertEqual(
            calls,
            [
                (
                    "POST",
                    f"repos/{PUBLISHER}/issues/7/comments",
                    {
                        "body": "mcp-cpp-sdk 0.2.0 is approved on the Chocolatey "
                        "Community Repository."
                    },
                ),
                (
                    "PATCH",
                    f"repos/{PUBLISHER}/issues/7",
                    {"state": "closed", "state_reason": "completed"},
                ),
            ],
        )

    def test_unreadable_claims_are_reported_and_others_still_closed(self) -> None:
        issues = [
            {"number": 8, "body": "edited claim"},
            {"number": 7, "body": claim_body(self.identity("0.2.0"), "SUBMITTED")},
        ]

        def api(method, endpoint, payload=None):
            return {"state": "closed"} if method == "PATCH" else {"id": 1}

        report, errors = close_approved(issues, api, lambda version: "Approved")
        self.assertEqual(report, ["#7: mcp-cpp-sdk 0.2.0 is Approved, closed"])
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("#8: "))

    def test_unconfirmed_close_is_an_error(self) -> None:
        issues = [{"number": 7, "body": claim_body(self.identity(), "SUBMITTED")}]

        def api(method, endpoint, payload=None):
            return {"state": "open"} if method == "PATCH" else {"id": 1}

        report, errors = close_approved(issues, api, lambda version: "Approved")
        self.assertEqual(report, [])
        self.assertEqual(errors, ["#7: closing the issue was not confirmed"])


if __name__ == "__main__":
    unittest.main()
