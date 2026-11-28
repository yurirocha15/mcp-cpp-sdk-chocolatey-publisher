#!/usr/bin/env python3
"""Close the submission claims of versions the Chocolatey moderators approved."""

from __future__ import annotations

import json
import re
import sys
from typing import Callable, Mapping, Sequence
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree

from publisher.github_api import (
    ApiRequest,
    GhApi,
    GitHubApiError,
    paginated_get,
    require_gh_version,
)
from publisher.submission import (
    ISSUE_LABEL,
    PACKAGE_ID,
    PUBLISHER_REPOSITORY,
    SubmissionError,
    submitted_claim_version,
)


FEED = "https://community.chocolatey.org/api/v2"
MAX_FEED_BYTES = 1024 * 1024
ATOM = "{http://www.w3.org/2005/Atom}"
METADATA = "{http://schemas.microsoft.com/ado/2007/08/dataservices/metadata}"
DATA = "{http://schemas.microsoft.com/ado/2007/08/dataservices}"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


class ModerationError(ValueError):
    """Raised when the feed or a claim gives no exact moderation answer."""


def parse_feed_status(document: bytes, version: str) -> str:
    """Return the PackageStatus of one feed entry for this package version."""

    try:
        entry = ElementTree.fromstring(document)
    except ElementTree.ParseError as error:
        raise ModerationError("Chocolatey feed entry is malformed XML") from error
    if entry.tag != f"{ATOM}entry" or entry.findtext(f"{ATOM}title") != PACKAGE_ID:
        raise ModerationError("Chocolatey feed entry names another package")
    properties = entry.find(f"{METADATA}properties")
    if properties is None or properties.findtext(f"{DATA}Version") != version:
        raise ModerationError("Chocolatey feed entry names another version")
    status = properties.findtext(f"{DATA}PackageStatus")
    if not status:
        raise ModerationError("Chocolatey feed entry has no package status")
    return status


def fetch_feed_status(version: str) -> str:
    """Return the moderation status of one version from the community feed."""

    if VERSION.fullmatch(version) is None:
        raise ModerationError("claim version is not a stable release version")
    request = urllib.request.Request(
        f"{FEED}/Packages(Id='{PACKAGE_ID}',Version='{version}')",
        headers={"Accept": "application/atom+xml"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            document = response.read(MAX_FEED_BYTES + 1)
    except (urllib.error.URLError, TimeoutError) as error:
        raise ModerationError(f"Chocolatey feed request for {version} failed") from error
    if len(document) > MAX_FEED_BYTES:
        raise ModerationError("Chocolatey feed entry exceeds the size limit")
    return parse_feed_status(document, version)


def close_approved(
    issues: Sequence[object],
    api: ApiRequest,
    feed_status: Callable[[str], str],
) -> tuple[list[str], list[str]]:
    """Close each open SUBMITTED claim whose version the feed shows as Approved.

    Returns a report line per claim and an error line per claim that could not
    be checked.
    """

    report: list[str] = []
    errors: list[str] = []
    for value in issues:
        if not isinstance(value, Mapping) or "pull_request" in value:
            continue
        number = value.get("number")
        body = value.get("body")
        if type(number) is not int or number < 1 or not isinstance(body, str):
            errors.append("an open claim issue has a malformed number or body")
            continue
        try:
            version = submitted_claim_version(body)
            if version is None:
                report.append(f"#{number}: PREPARING, left open")
                continue
            status = feed_status(version)
        except (json.JSONDecodeError, ModerationError, SubmissionError, ValueError) as error:
            errors.append(f"#{number}: {error}")
            continue
        if status != "Approved":
            report.append(f"#{number}: {PACKAGE_ID} {version} is {status}, left open")
            continue
        endpoint = f"repos/{PUBLISHER_REPOSITORY}/issues/{number}"
        api(
            "POST",
            f"{endpoint}/comments",
            {
                "body": f"{PACKAGE_ID} {version} is approved on the Chocolatey "
                "Community Repository."
            },
        )
        closed = api("PATCH", endpoint, {"state": "closed", "state_reason": "completed"})
        if not isinstance(closed, Mapping) or closed.get("state") != "closed":
            errors.append(f"#{number}: closing the issue was not confirmed")
            continue
        report.append(f"#{number}: {PACKAGE_ID} {version} is Approved, closed")
    return report, errors


def main(argv: Sequence[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv:
        print("usage: run_publisher_tool.py moderation", file=sys.stderr)
        return 2
    try:
        require_gh_version()
        issues = paginated_get(
            f"repos/{PUBLISHER_REPOSITORY}/issues?state=open&labels={ISSUE_LABEL}&per_page=100"
        )
        report, errors = close_approved(issues, GhApi(), fetch_feed_status)
    except (GitHubApiError, OSError, ValueError) as error:
        print(f"moderation: {error}", file=sys.stderr)
        return 2
    for line in report:
        print(line)
    for line in errors:
        print(f"moderation: {line}", file=sys.stderr)
    return 2 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
