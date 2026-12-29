from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from github_audit.api.service import ProjectGuardChatService
from github_audit.applier import build_apply_plan
from github_audit.cli import main, merge_audits
from github_audit.config import Settings
from github_audit.discovery import discover_all
from github_audit.github_client import GitHubClient, GitHubError, JsonObject
from github_audit.models import AuditResult, ItemType, ProjectFieldDefinition, ProjectItem
from github_audit.scanner import content_from_project_item, scan_all


def _settings(org: str = "probe-org", numbers: str = "1") -> Settings:
    return Settings.model_validate(
        {
            "github_token": f"synthetic-{org}",
            "github_org": org,
            "github_project_numbers_raw": numbers,
            "github_repository_allowlist_raw": "fixture",
            "required_project_fields_raw": "Priority",
            "require_assignee": False,
            "require_target_assignee": False,
            "require_development_link": False,
            "llm_enabled": False,
        }
    )


def _project(number: int) -> tuple[JsonObject, list[ProjectFieldDefinition]]:
    return (
        {
            "id": f"P_{number}",
            "number": number,
            "title": f"Project {number}",
            "url": f"https://example.invalid/projects/{number}",
        },
        [],
    )


def _item(number: int, org: str = "probe-org", *, kind: ItemType = "issue") -> ProjectItem:
    is_issue = kind == "issue"
    return ProjectItem(
        id=f"PI_{number}",
        content_id=f"I_{number}" if is_issue else f"PR_{number}",
        content_type=kind,
        repository=f"{org}/fixture",
        number=number,
        title=f"Issue {number}" if is_issue else f"PR {number}",
        url=f"https://example.invalid/{'issues' if is_issue else 'pull'}/{number}",
        state="OPEN",
    )


@pytest.mark.parametrize("numbers", [(1,), (1, 2)])
@pytest.mark.parametrize("with_items", [False, True])
@pytest.mark.parametrize("require_project_item", [False, True])
def test_scan_reuses_all_discovered_items_without_changing_public_results(
    numbers: tuple[int, ...], with_items: bool, require_project_item: bool
) -> None:
    settings = _settings(numbers=",".join(str(number) for number in numbers))
    settings.require_project_item = require_project_item
    pages = {number: [_item(number)] if with_items else [] for number in numbers}
    handoff: dict[int, list[ProjectItem]] = {}
    client = MagicMock(spec=GitHubClient)
    with (
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch(
            "github_audit.discovery.fetch_project_fields",
            side_effect=[_project(number) for number in numbers] * 2,
        ),
        patch(
            "github_audit.discovery.fetch_project_items",
            side_effect=list(pages.values()) * 2,
        ) as fetched,
        patch("github_audit.scanner.fetch_project_items") as refetched,
    ):
        original = discover_all(
            client, settings, repositories=["probe-org/fixture"], searched_items=[]
        )
        discoveries = discover_all(
            client,
            settings,
            repositories=["probe-org/fixture"],
            searched_items=[],
            project_items_by_number=handoff,
        )
        audits = scan_all(client, settings, discoveries, [], project_items_by_number=handoff)

    assert fetched.call_count == 2 * len(numbers)
    refetched.assert_not_called()
    assert handoff == pages
    assert [result.model_dump_json() for result in discoveries] == [
        result.model_dump_json() for result in original
    ]
    assert sum(len(audit.findings) for audit in audits) == len(numbers) * int(with_items)
    assert merge_audits(audits).scanned_issue_count == len(numbers) * int(with_items)


def test_missing_handoff_project_still_fetches_and_unselected_items_do_not_count() -> None:
    settings = _settings(numbers="1,2")
    client = MagicMock(spec=GitHubClient)
    with (
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch(
            "github_audit.discovery.fetch_project_fields", side_effect=[_project(1), _project(2)]
        ),
        patch("github_audit.discovery.fetch_project_items", return_value=[]),
    ):
        discoveries = discover_all(
            client, settings, repositories=["probe-org/fixture"], searched_items=[]
        )
    handoff = {1: [], 999: [_item(42)]}
    searched = content_from_project_item(_item(42), {"probe-org/fixture"})
    assert searched is not None
    with patch("github_audit.scanner.fetch_project_items", return_value=[]) as fetched:
        audits = scan_all(
            client, settings, discoveries, [searched], project_items_by_number=handoff
        )
    fetched.assert_called_once_with(client, "probe-org", 2)
    assert all([finding.number for finding in audit.findings] == [42] for audit in audits)
    assert set(handoff) == {1, 999}


def test_cli_combined_scan_sorts_findings_by_project(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch("github_audit.cli.load_settings", return_value=_settings(numbers="2,1")),
        patch("github_audit.cli.GitHubClient"),
        patch("github_audit.cli.discover_repositories", return_value=["probe-org/fixture"]),
        patch("github_audit.cli.search_items", return_value=[]),
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch(
            "github_audit.discovery.fetch_project_fields", side_effect=[_project(2), _project(1)]
        ),
        patch("github_audit.discovery.fetch_project_items", side_effect=[[_item(7)], [_item(9)]]),
    ):
        assert main(["scan", "--json"]) == 0

    findings = json.loads(capsys.readouterr().out)["findings"]
    assert [(f["project_number"], f["number"]) for f in findings] == [(1, 9), (2, 7)]


def test_cli_counts_distinct_audited_content_across_boards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _settings(numbers="1,2")
    settings.required_project_fields_raw = "none"
    settings.require_linked_pr_or_branch = False
    searched = content_from_project_item(_item(7), {"probe-org/fixture"})
    assert searched is not None
    first = [_item(1), _item(2), _item(4, kind="pull_request"), _item(5, kind="pull_request")]
    second = [_item(2), _item(3), _item(5, kind="pull_request"), _item(6, kind="pull_request")]
    for item in second:
        item.id = f"other-{item.id}"
    closed = _item(8)
    closed.state = "CLOSED"
    with (
        patch("github_audit.cli.load_settings", return_value=settings),
        patch("github_audit.cli.GitHubClient"),
        patch("github_audit.cli.discover_repositories", return_value=["probe-org/fixture"]),
        patch("github_audit.cli.search_items", return_value=[searched]),
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch(
            "github_audit.discovery.fetch_project_fields", side_effect=[_project(1), _project(2)]
        ),
        patch("github_audit.discovery.fetch_project_items", side_effect=[first, [*second, closed]]),
    ):
        assert main(["scan", "--json", "--markdown", "report.md"]) == 0
    output = capsys.readouterr().out
    audit = json.loads(output)
    assert (audit["scanned_issue_count"], audit["scanned_pull_request_count"]) == (4, 3)
    assert [finding["number"] for finding in audit["findings"]] == [7]
    assert "I_1" not in output and "PR_4" not in output
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "Scanned issues: 4" in report and "Scanned PRs: 3" in report
    assert "once across projects" in report


def test_failed_discovery_does_not_publish_an_empty_item_snapshot() -> None:
    handoff: dict[int, list[ProjectItem]] = {}
    with (
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch("github_audit.discovery.fetch_project_fields", return_value=_project(1)),
        patch("github_audit.discovery.fetch_project_items", side_effect=GitHubError("denied")),
        pytest.raises(GitHubError, match="denied"),
    ):
        discover_all(
            MagicMock(spec=GitHubClient),
            _settings(),
            repositories=["probe-org/fixture"],
            searched_items=[],
            project_items_by_number=handoff,
        )
    assert handoff == {}


def test_api_refresh_uses_new_scope_after_snapshot_expires() -> None:
    service = ProjectGuardChatService()
    started = datetime.now(UTC)
    with (
        patch(
            "github_audit.api.service.load_settings",
            side_effect=[_settings("first"), _settings("second")],
        ),
        patch("github_audit.api.service.datetime") as clock,
        patch("github_audit.api.service.GitHubClient"),
        patch(
            "github_audit.api.service.discover_repositories",
            side_effect=[["first/fixture"], ["second/fixture"]],
        ),
        patch("github_audit.api.service.search_items", return_value=[]),
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch("github_audit.discovery.fetch_project_fields", return_value=_project(1)),
        patch(
            "github_audit.discovery.fetch_project_items",
            side_effect=[[_item(1, "first")], [_item(2, "second")]],
        ) as fetched,
        patch("github_audit.scanner.fetch_project_items") as refetched,
    ):
        clock.now.side_effect = [started, started + timedelta(seconds=61)]
        first = service.context_options()
        second = service.context_options()
    assert fetched.call_count == 2
    refetched.assert_not_called()
    assert len(first) == len(second) == 1
    assert "first/fixture" in first[0]["label"]
    assert "second/fixture" in second[0]["label"]


def test_cli_apply_keeps_its_fresh_read_before_write_planning() -> None:
    with (
        patch("github_audit.cli.load_settings", return_value=_settings()),
        patch("github_audit.cli.GitHubClient"),
        patch("github_audit.cli.discover_repositories", return_value=["probe-org/fixture"]),
        patch("github_audit.cli.search_items", return_value=[]),
        patch("github_audit.cli.add_suggestions"),
        patch("github_audit.cli.build_apply_plan", wraps=build_apply_plan) as build,
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch("github_audit.discovery.fetch_project_fields", return_value=_project(1)),
        patch("github_audit.discovery.fetch_project_items", return_value=[]) as discovered,
        patch("github_audit.scanner.fetch_project_items", return_value=[_item(42)]) as fetched,
    ):
        exit_code = main(["apply", "--dry-run"])
    assert exit_code == 0
    discovered.assert_called_once()
    fetched.assert_called_once()
    audit = build.call_args.args[0]
    assert isinstance(audit, AuditResult)
    assert [finding.number for finding in audit.findings] == [42]
