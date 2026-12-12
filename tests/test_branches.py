from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from github_audit.branches import fetch_branches, parse_branch
from github_audit.github_client import GitHubClient, GitHubError, JsonObject, JsonValue
from github_audit.models import AuditFinding, BranchInfo, BranchPullRequest


def _raw_branch(name: str, prs: list[JsonValue]) -> JsonObject:
    return {
        "name": name,
        "target": {
            "__typename": "Commit",
            "committedDate": "2026-06-01T10:00:00Z",
            "messageHeadline": "fix: something",
            "author": {"user": {"login": "majkey"}, "name": "Michal"},
        },
        "associatedPullRequests": {"totalCount": len(prs), "nodes": prs[:5]},
        "openPullRequests": {
            "totalCount": sum(isinstance(pr, dict) and pr["state"] == "OPEN" for pr in prs)
        },
    }


def test_branch_scan_checks_for_open_pr_beyond_the_five_most_recent() -> None:
    def pr(number: int, state: str) -> JsonObject:
        return {
            "number": number,
            "state": state,
            "isDraft": state == "OPEN",
            "title": "Feature",
            "url": f"https://github.com/org/repo/pull/{number}",
        }

    recent = [pr(6, "MERGED"), *(pr(n, "CLOSED") for n in range(5, 1, -1))]
    nodes = [
        _raw_branch("active", [*recent, pr(1, "OPEN")]),
        _raw_branch("finished", [*recent, pr(1, "CLOSED")]),
    ]
    client = MagicMock(spec=GitHubClient)
    client.graphql.return_value = {
        "repository": {"refs": {"nodes": nodes, "pageInfo": {"hasNextPage": False}}}
    }

    active, finished = fetch_branches(client, ["org/repo"])
    assert active.pr_state == "open"
    assert finished.pr_state == "merged"
    assert active.pull_requests_total == 6
    assert [pr.number for pr in active.pull_requests] == [6, 5, 4, 3, 2]
    client.graphql.assert_called_once()
    query = "".join(client.graphql.call_args.args[0].split())
    assert "openPullRequests:associatedPullRequests(first:1,states:[OPEN]){totalCount}" in query


@pytest.mark.parametrize("count", [None, False, -1, 2])
def test_branch_scan_rejects_invalid_open_pr_count(count: JsonValue) -> None:
    raw = _raw_branch("feature", [])
    raw["openPullRequests"] = {"totalCount": count}
    with pytest.raises(GitHubError, match=r"openPullRequests\.totalCount"):
        parse_branch(raw, "org/repo", "main")


def test_branch_cursors_and_overlapping_names_are_independent_per_repository() -> None:
    def page(_query: str, variables: JsonObject) -> JsonObject:
        after = variables["after"]
        assert after in (None, "next")
        names = ["main", "feature"] if after is None else ["feature", "Feature", "main"]
        return {
            "repository": {
                "defaultBranchRef": {"name": "main"},
                "refs": {
                    "nodes": [_raw_branch(name, []) for name in names],
                    "pageInfo": {"hasNextPage": after is None, "endCursor": "next"},
                },
            }
        }

    client = MagicMock(spec=GitHubClient)
    client.graphql.side_effect = page
    branches = fetch_branches(client, ["org/a", "org/b"])
    assert [(b.repository, b.name, b.is_default) for b in branches] == [
        ("org/a", "main", True),
        ("org/a", "feature", False),
        ("org/a", "Feature", False),
        ("org/b", "main", True),
        ("org/b", "feature", False),
        ("org/b", "Feature", False),
    ]


def test_branch_scan_rejects_conflicting_pr_states_across_pages() -> None:
    def page(state: str, has_next: bool) -> JsonObject:
        pr: JsonObject = {
            "number": 7,
            "state": state,
            "isDraft": False,
            "title": "Feature",
            "url": "https://github.com/org/repo/pull/7",
        }
        return {
            "repository": {
                "refs": {
                    "nodes": [_raw_branch("feature", [pr])],
                    "pageInfo": {"hasNextPage": has_next, "endCursor": "next"},
                }
            }
        }

    client = MagicMock(spec=GitHubClient)
    client.graphql.side_effect = [page("CLOSED", True), page("OPEN", False)]
    with pytest.raises(GitHubError, match="conflicting branch data"):
        fetch_branches(client, ["org/repo"])


@pytest.mark.parametrize("cursors", [(None,), (" ",), (42,), ("a", "a"), ("a", "b", "a")])
def test_branch_scan_stops_before_reusing_an_invalid_cursor(cursors: tuple[JsonValue, ...]) -> None:
    client = MagicMock(spec=GitHubClient)
    client.graphql.side_effect = [
        {"repository": {"refs": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": c}}}}
        for c in cursors
    ]
    with pytest.raises(GitHubError, match=r"repository\.refs pagination did not advance"):
        fetch_branches(client, ["org/repo"])
    requested = [call.args[1]["after"] for call in client.graphql.call_args_list]
    assert requested == [None, *cursors[:-1]]


def test_parse_branch_full() -> None:
    raw = _raw_branch(
        "feat/x",
        [
            {
                "number": 7,
                "state": "MERGED",
                "isDraft": False,
                "title": "Feat x",
                "url": "https://github.com/o/r/pull/7",
            }
        ],
    )
    branch = parse_branch(raw, "o/r", "main")
    assert branch.name == "feat/x"
    assert branch.is_default is False
    assert branch.last_commit_date == "2026-06-01T10:00:00Z"
    assert branch.last_committer == "majkey"
    assert branch.url == "https://github.com/o/r/tree/feat/x"
    assert branch.pull_requests[0].state == "MERGED"


def test_parse_branch_default_and_url_quoting() -> None:
    raw = _raw_branch("fix/#12 test", [])
    raw["name"] = "fix/#12 test"
    branch = parse_branch(raw, "o/r", "fix/#12 test")
    assert branch.is_default is True
    assert branch.url == "https://github.com/o/r/tree/fix/%2312%20test"


def test_parse_branch_missing_commit_author_falls_back_to_name() -> None:
    raw = _raw_branch("b", [])
    target = raw["target"]
    assert isinstance(target, dict)
    target["author"] = {"user": None, "name": "Ext Committer"}
    branch = parse_branch(raw, "o/r", "main")
    assert branch.last_committer == "Ext Committer"


def test_pr_state_priority() -> None:
    def info(states: list[str]) -> BranchInfo:
        return BranchInfo(
            repository="o/r",
            name="b",
            url="https://github.com/o/r/tree/b",
            pull_requests=[
                BranchPullRequest(number=i, state=s, title="t", url="u")
                for i, s in enumerate(states, start=1)
            ],
        )

    assert info([]).pr_state == "none"
    assert info(["CLOSED"]).pr_state == "closed"
    assert info(["CLOSED", "MERGED"]).pr_state == "merged"
    assert info(["MERGED", "OPEN"]).pr_state == "open"


def test_display_state_labels() -> None:
    def finding(state: str, *, is_draft: bool = False) -> AuditFinding:
        return AuditFinding(
            repository="o/r",
            item_type="pull_request",
            number=1,
            title="t",
            url="u",
            state=state,
            is_draft=is_draft,
            assignees=[],
            missing_fields=["assignee"],
            development_status="closing_issues=0",
        )

    assert finding("OPEN").display_state == "Open"
    assert finding("OPEN", is_draft=True).display_state == "Draft"
    assert finding("MERGED").display_state == "Merged"
    assert finding("CLOSED", is_draft=True).display_state == "Closed"
    assert finding("").display_state == ""
