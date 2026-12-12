from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from importlib import import_module
from pathlib import Path
from typing import Self, cast
from unittest.mock import patch

import pytest
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models.test import TestModel as OfflineModel
from streamlit.testing.v1 import AppTest

from github_audit.github_client import GitHubError, JsonObject, JsonValue
from github_audit.models import BranchInfo, IssueCommentPlan, ProjectFieldDefinition, ProjectItem
from github_audit.project_fields import REPOSITORIES_QUERY

APP = Path(__file__).resolve().parents[1] / "app.py"


@pytest.mark.parametrize("label", ["Personal Access Token", "Organization"])
def test_configuration_change_drops_stale_pending_writes(label: str) -> None:
    app = AppTest.from_file(str(APP), default_timeout=15).run()
    assert not app.exception
    app.session_state["agent_pending_writes"] = [
        IssueCommentPlan(
            subject_id="I_1",
            repository="org/repo",
            item_type="issue",
            number=1,
            body="reviewed under old credentials",
        )
    ]
    app.run()
    assert app.session_state["agent_pending_writes"]
    next(widget for widget in app.text_input if widget.label == label).set_value("changed")
    with patch("github_audit.github_client.GitHubClient") as client:
        app.run()
    assert not app.exception
    assert app.session_state["agent_pending_writes"] == []
    assert app.session_state["findings"] is None
    client.assert_not_called()


@pytest.mark.parametrize("issues,prs", [(0, 0), (1, 0), (0, 1)])
def test_empty_findings_only_report_success_for_audited_items(issues: int, prs: int) -> None:
    app = AppTest.from_file(str(APP))
    app.session_state["rows"] = []
    app.session_state["stats"] = {"issues": issues, "prs": prs, "findings": 0}
    app.run()
    assert not app.exception
    if issues + prs:
        assert any("No findings" in message.value for message in app.success)
    else:
        assert not app.success
        assert any(
            "No issues or pull requests were audited" in message.value for message in app.info
        )


def _configured_scan() -> AppTest:
    # Keep cold table imports outside AppTest's per-interaction timeout.
    import_module("pyarrow")
    import_module("pandas")
    app = AppTest.from_file(str(APP)).run()
    for widget in app.text_input:
        if widget.label == "Personal Access Token":
            widget.set_value("synthetic-token")
        elif widget.label == "Organization":
            widget.set_value("fixture")
    for checkbox in app.checkbox:
        if checkbox.label in {"All org projects", "All org repositories"}:
            checkbox.check()
        elif checkbox.label == "Branches":
            checkbox.uncheck()
    return app


def test_scan_without_discovered_projects_reports_no_scope() -> None:
    app = _configured_scan()
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.project_fields.search_items", return_value=[]),
        patch("github_audit.discovery.discover_all", return_value=[]),
    ):
        next(button for button in app.button if button.label == "▶ Run Scan").click().run()
    assert not app.exception
    assert any("No projects discovered" in message.value for message in app.error), [
        message.value for message in app.error
    ]
    assert not any("No findings" in message.value for message in app.success)
    assert app.session_state["rows"] is None


def _configured_branch_scan() -> AppTest:
    app = _configured_scan()
    for checkbox in app.checkbox:
        if checkbox.label in {"Issues", "Pull Requests"}:
            checkbox.uncheck()
        elif checkbox.label == "Branches":
            checkbox.check()
    return app


def _enable_offline_chat(app: AppTest) -> None:
    next(widget for widget in app.selectbox if widget.label == "Provider").select("ollama").run()
    next(widget for widget in app.text_input if widget.label == "Model name").set_value("fixture")


def _submit_message(app: AppTest, message: str) -> None:
    next(widget for widget in app.text_input if widget.label == "Message").set_value(message)
    with patch("github_audit.llm_evaluator._make_model", return_value=OfflineModel(call_tools=[])):
        next(button for button in app.button if button.label == "Send").click().run(timeout=15)
    assert not app.exception


def _send_message(app: AppTest, message: str) -> None:
    with patch("github_audit.github_client.GitHubClient") as github:
        _submit_message(app, message)
    github.assert_not_called()


def _chat_prompt(app: AppTest) -> str:
    _send_message(app, "Any news?")
    history = app.session_state["chat_message_history"]
    assert history, app.session_state["agent_messages"]
    part = history[0].parts[0]
    assert isinstance(part, UserPromptPart) and isinstance(part.content, str)
    return part.content


@pytest.mark.parametrize(
    "issues,prs,branches",
    [(False, False, False), (False, False, True), (True, False, False), (True, True, True)],
)
def test_chat_scan_respects_scope_and_runs_once(issues: bool, prs: bool, branches: bool) -> None:
    app = _configured_scan()
    app.checkbox(key="scan_include_issues").set_value(issues)
    app.checkbox(key="scan_include_pull_requests").set_value(prs)
    app.checkbox(key="scan_include_branches").set_value(branches)
    if not (issues or prs):
        next(widget for widget in app.checkbox if widget.label == "All org projects").uncheck()
    next(widget for widget in app.text_input if widget.label == "Repository denylist").set_value(
        "excluded"
    )
    project = {"id": "P", "number": 1, "title": "Board", "url": "https://example.org"}
    branch = BranchInfo(repository="fixture/repo", name="topic", url="https://example.org/topic")
    with (
        patch("github_audit.github_client.GitHubClient") as github,
        patch("github_audit.project_fields.search_items", return_value=[]) as search,
        patch("github_audit.discovery.fetch_project_numbers", return_value=[1]),
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch("github_audit.discovery.fetch_project_fields", return_value=(project, [])),
        patch("github_audit.discovery.fetch_project_items", return_value=[]),
        patch("github_audit.branches.fetch_branches", return_value=[branch]) as fetch,
    ):
        graphql = github.return_value.__enter__.return_value.graphql
        repositories = {
            "nodes": [{"nameWithOwner": "fixture/repo"}, {"nameWithOwner": "fixture/excluded"}],
            "pageInfo": {"hasNextPage": False},
        }
        graphql.return_value = {"organization": {"repositories": repositories}}
        _submit_message(app, "run scan")
        app.run()
    assert not app.exception
    if not (issues or prs or branches):
        assert any("Enable at least one" in message.value for message in app.error)
        github.assert_not_called()
        return
    assert not app.error, [message.value for message in app.error]
    graphql.assert_called_once_with(REPOSITORIES_QUERY, {"org": "fixture", "after": None})
    assert search.call_count == int(issues or prs)
    assert fetch.call_count == int(branches)
    assert (app.session_state["stats"] is not None) == (issues or prs)
    if issues or prs:
        assert search.call_args.args[1] == ["fixture/repo"]
        assert search.call_args.kwargs["include_issues"] is issues
        assert search.call_args.kwargs["include_pull_requests"] is prs
    if branches:
        assert fetch.call_args.args[1] == ["fixture/repo"]
        assert [row["branch"] for row in app.session_state["branches"]] == ["topic"]


def test_mixed_scan_reuses_empty_inventory_but_retries_failed_discovery() -> None:
    app = _configured_scan()
    app.checkbox(key="scan_include_branches").check()
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch(
            "github_audit.discovery.discover_repositories",
            side_effect=[[], GitHubError("inventory failed"), ["fixture/new"]],
        ) as discover,
        patch(
            "github_audit.discovery.fetch_project_numbers", side_effect=GitHubError("board failed")
        ),
        patch("github_audit.branches.fetch_branches", return_value=[]) as fetch,
    ):
        next(button for button in app.button if button.label == "▶ Run Scan").click().run()
        assert not app.exception
        assert any("board failed" in message.value for message in app.error)
        assert discover.call_count == 1
        assert fetch.call_args.args[1] == []

        next(w for w in app.text_input if w.label == "Personal Access Token").set_value("new-token")
        next(button for button in app.button if button.label == "▶ Run Scan").click().run()
        assert not app.exception
        assert any("inventory failed" in message.value for message in app.error)
        assert app.session_state["branches_error"] is None
        assert fetch.call_args.args[1] == ["fixture/new"]


def test_chat_scan_with_saved_branch_only_settings(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("INCLUDE_ISSUES=false\nINCLUDE_PULL_REQUESTS=false\n")
    app = _configured_branch_scan()
    _enable_offline_chat(app)
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.branches.fetch_branches", return_value=[]),
    ):
        _submit_message(app, "run scan")
    assert not app.error, [message.value for message in app.error]
    assert "0 branches scanned" in _chat_prompt(app)


def test_chat_rescan_keeps_last_branch_report_on_failure() -> None:
    app = _configured_branch_scan().run()
    app.session_state["branches"] = []
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.branches.fetch_branches", side_effect=GitHubError("branch failure")),
    ):
        _submit_message(app, "rescan")
    assert any("branch failure" in message.value for message in app.error)
    _send_message(app, "summarize")
    assert "last successful branch scan" in app.session_state["agent_messages"][-1]["content"]


@pytest.mark.parametrize("clear", [False, True])
def test_discarding_branch_results_drops_model_history(clear: bool) -> None:
    app = _configured_branch_scan()
    _enable_offline_chat(app)
    app.run()
    app.session_state["branches"] = []
    assert "0 branches scanned" in _chat_prompt(app)
    with patch("github_audit.github_client.GitHubClient") as github:
        if clear:
            app.session_state["agent_pending_scan"] = True
            next(button for button in app.button if button.label == "✕ Clear Results").click().run()
        else:
            app.checkbox(key="scan_include_branches").uncheck().run()
    assert not app.exception
    github.assert_not_called()
    assert app.session_state["chat_message_history"] == []
    assert app.session_state["branches"] is None
    assert "No scan results yet" in _chat_prompt(app)


def test_branch_only_chat_reports_stale_total_and_limits_details() -> None:
    app = _configured_branch_scan()
    _enable_offline_chat(app)
    branches = [
        BranchInfo(
            repository="fixture/repo",
            name=f"topic-{n}",
            url=f"https://example.org/tree/topic-{n}",
            last_commit_date="2000-01-01T00:00:00Z",
        )
        for n in range(62)
    ]
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.branches.fetch_branches", return_value=branches),
    ):
        run_scan = next(button for button in app.button if button.label == "▶ Run Scan")
        run_scan.click().run(timeout=15)
    assert not app.exception and not app.error
    prompt = _chat_prompt(app)
    assert "Branch audit: 62 branches scanned, 62 stale" in prompt
    assert prompt.count("[STALE]") == 60
    assert "repo/topic-60:" not in prompt and "... and 2 more branches" in prompt
    assert "No scan results yet" not in prompt


@pytest.mark.parametrize("issues", [False, True])
@pytest.mark.parametrize("branches", [False, True])
def test_chat_distinguishes_empty_scans_from_no_scan(issues: bool, branches: bool) -> None:
    app = AppTest.from_file(str(APP)).run()
    _enable_offline_chat(app)
    app.run()
    if issues:
        app.session_state["rows"] = []
        app.session_state["stats"] = {"issues": 2, "prs": 3, "findings": 0}
    if branches:
        app.session_state["branches"] = []
    prompt = _chat_prompt(app)
    assert ("No scan results yet" in prompt) == (not issues and not branches)
    assert ("Scan has 0 findings from 2 issues and 3 PRs" in prompt) == issues
    assert ("Branch audit: 0 branches scanned, 0 stale" in prompt) == branches


@pytest.mark.parametrize("message", ["Any news?", "summarize"])
def test_local_assistant_labels_branch_results_after_failed_rescan(message: str) -> None:
    app = AppTest.from_file(str(APP)).run()
    app.session_state["branches"] = []
    app.session_state["branches_error"] = "private failure detail"
    _send_message(app, message)
    reply = app.session_state["agent_messages"][-1]["content"]
    assert "last successful branch scan" in reply
    assert "0 branches scanned" in reply
    assert "private failure detail" not in reply
    assert "Run a scan first" not in reply


def test_stale_branches_include_the_minimum_age_and_exclude_open_prs() -> None:
    class ScanDate(date):
        @classmethod
        def today(cls) -> Self:
            return cls(2026, 8, 1)

    branches = [
        BranchInfo(
            repository="fixture/repo",
            name=name,
            url=f"https://github.com/fixture/repo/tree/{name}",
            last_commit_date=commit,
            is_default=name == "main",
            pull_requests_total=int(name == "open"),
            open_pull_requests_count=int(name == "open"),
        )
        for name, commit in [
            ("below", "2026-07-03T00:00:00Z"),
            ("at", "2026-07-02T23:59:59Z"),
            ("above", "2026-07-01T12:00:00Z"),
            ("open", "2026-07-01T12:00:00Z"),
            ("main", "2026-07-01T12:00:00Z"),
            ("unknown", None),
            ("future", "2026-08-02T12:00:00Z"),
        ]
    ]
    app = _configured_branch_scan()
    with (
        patch("datetime.date", ScanDate),
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.branches.fetch_branches", return_value=branches),
    ):
        run_scan = next(button for button in app.button if button.label == "▶ Run Scan")
        run_scan.click().run(timeout=15)
    assert not app.exception and not app.error
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Branches"] == "6"
    next(toggle for toggle in app.toggle if toggle.label == "Stale only").set_value(True).run()
    assert list(cast(Iterable[str], app.dataframe[0].value["Branch"])) == ["above", "at"]
    assert ("Stale (≥30d, no open PR)", "2") in metrics.items()
    app.number_input(key="branch_stale_threshold").set_value(31).run()
    assert list(cast(Iterable[str], app.dataframe[0].value["Branch"])) == ["above"]
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["Stale (≥31d, no open PR)"] == "1"


@pytest.mark.parametrize(
    "last_name,last_info,error",
    [
        ("incomplete", {"hasNextPage": "false"}, "repository.refs.pageInfo.hasNextPage"),
        ("partial", {"hasNextPage": False}, "conflicting branch data"),
    ],
)
def test_incomplete_branch_rescan_keeps_the_last_complete_report(
    last_name: str, last_info: JsonObject, error: str
) -> None:
    app = _configured_branch_scan()

    def page(names: list[str], info: JsonObject, date: str = "2020-01-01") -> JsonObject:
        nodes: list[JsonValue] = [
            {
                "name": name,
                "target": {"committedDate": f"{date}T10:00:00Z"},
                "associatedPullRequests": {"nodes": [], "totalCount": 0},
                "openPullRequests": {"totalCount": 0},
            }
            for name in names
        ]
        return {"repository": {"refs": {"nodes": nodes, "pageInfo": info}}}

    with (
        patch("github_audit.github_client.GitHubClient") as github,
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
    ):
        github.return_value.__enter__.return_value.graphql.side_effect = [
            page(["first"], {"hasNextPage": True, "endCursor": "next"}),
            page(["first", "second"], {"hasNextPage": False}),
            page(["partial"], {"hasNextPage": True, "endCursor": "next"}),
            page([last_name], last_info, date="2020-01-02"),
        ]
        run_scan = next(button for button in app.button if button.label == "▶ Run Scan")
        run_scan.click().run(timeout=15)
        assert not app.exception and not app.error
        metrics = {metric.label: metric.value for metric in app.metric}
        assert metrics["Branches"] == metrics["Without any PR"] == "2"
        assert next(value for label, value in metrics.items() if label.startswith("Stale (")) == "2"
        assert [row["branch"] for row in app.session_state["branches"]] == ["first", "second"]
        next(button for button in app.button if button.label == "▶ Run Scan").click().run()
    assert not app.exception
    assert [row["branch"] for row in app.session_state["branches"]] == ["first", "second"]
    assert any(error in message.value for message in app.error)
    assert {metric.label: metric.value for metric in app.metric} == metrics


@pytest.mark.parametrize("flag_shared", [False, True])
def test_scan_metrics_include_clean_items_unique_to_each_board(flag_shared: bool) -> None:
    app = _configured_scan()
    projects: list[tuple[JsonObject, list[ProjectFieldDefinition]]] = [
        ({"id": f"P_{n}", "number": n, "title": f"Board {n}", "url": "https://example.org"}, [])
        for n in (1, 2)
    ]
    pages = [
        [
            ProjectItem(
                id=f"PI_{board}_{n}",
                content_id=f"I_{n}",
                content_type="issue",
                repository="fixture/repo",
                number=n,
                title=f"Issue {n}",
                url=f"https://example.org/issues/{n}",
                state="OPEN",
                assignees=["alice"],
                linked_pull_requests_count=1,
            )
            for n in (board, board + 1)
        ]
        for board in (1, 2)
    ]
    if flag_shared:
        # Both boards flag issue 2. Only the second board has a development link.
        pages[0][1].assignees = []
        pages[0][1].linked_pull_requests_count = 0
        pages[1][0].assignees = []
    with (
        patch("github_audit.github_client.GitHubClient"),
        patch("github_audit.discovery.discover_repositories", return_value=["fixture/repo"]),
        patch("github_audit.project_fields.search_items", return_value=[]),
        patch("github_audit.discovery.fetch_project_numbers", return_value=[1, 2]),
        patch("github_audit.discovery.probe_branch_links", return_value=(True, "ok")),
        patch("github_audit.discovery.fetch_project_fields", side_effect=projects),
        patch("github_audit.discovery.fetch_project_items", side_effect=pages),
    ):
        run_scan = next(button for button in app.button if button.label == "▶ Run Scan")
        run_scan.click().run(timeout=15)
    assert not app.exception
    assert app.session_state["stats"] == {"issues": 3, "prs": 0, "findings": int(flag_shared)}
    assert next(metric for metric in app.metric if metric.label == "Issues scanned").value == "3"
    assert any("once across projects" in caption.value for caption in app.caption)
    if flag_shared:
        assert [row["missing_fields"] for row in app.session_state["rows"]] == ["assignee"]
        assert app.session_state["findings"]["repo", "Issue", 2].project_number == 2
    else:
        assert any("No findings" in message.value for message in app.success)
