from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime

from github_audit.config import Settings
from github_audit.github_client import GitHubClient
from github_audit.models import (
    AuditFinding,
    AuditResult,
    DiscoveryResult,
    GitHubContent,
    GitHubIssue,
    GitHubPullRequest,
    MyWorkItem,
    MyWorkResult,
    ProjectItem,
)
from github_audit.project_fields import fetch_project_items, search_items
from github_audit.rules import evaluate_item


def scan_all(
    client: GitHubClient,
    settings: Settings,
    discoveries: list[DiscoveryResult],
    searched_items: list[GitHubContent] | None = None,
    *,
    project_items_by_number: Mapping[int, list[ProjectItem]] | None = None,
) -> list[AuditResult]:
    """Reuse only items captured during this operation with the same client and settings."""
    return _scan_boards(
        client, settings, discoveries, searched_items, project_items_by_number, combined_only=False
    )


def scan_combined(
    client: GitHubClient,
    settings: Settings,
    discoveries: list[DiscoveryResult],
    searched_items: list[GitHubContent],
    *,
    project_items_by_number: Mapping[int, list[ProjectItem]] | None,
) -> AuditResult:
    """Scan for a single report without building duplicate off-board findings."""
    audits = _scan_boards(
        client, settings, discoveries, searched_items, project_items_by_number, combined_only=True
    )
    return combine_audits(audits)


def _scan_boards(
    client: GitHubClient,
    settings: Settings,
    discoveries: list[DiscoveryResult],
    searched_items: list[GitHubContent] | None,
    project_items_by_number: Mapping[int, list[ProjectItem]] | None,
    *,
    combined_only: bool,
) -> list[AuditResult]:
    if not discoveries:
        return []
    if searched_items is None:
        searched_items = _search_items(client, settings, discoveries[0].repositories)
    items_by_number = dict(project_items_by_number or {})
    board_content_ids: set[str] | None = None
    if settings.require_project_item and len(discoveries) > 1:
        for discovery in discoveries:
            if discovery.project_number not in items_by_number:
                items_by_number[discovery.project_number] = fetch_project_items(
                    client, settings.github_org, discovery.project_number
                )

        board_content_ids = {
            item.content_id
            for discovery in discoveries
            for item in items_by_number[discovery.project_number]
            if item.content_id is not None
        }
    later_search = searched_items
    if combined_only and searched_items and len(discoveries) > 1:
        # Items on no board get identical checks everywhere. The first board wins
        # every tie and already supplies their coverage, even without a finding.
        if board_content_ids is not None:
            later_search = [item for item in searched_items if item.id in board_content_ids]
        elif all(d.project_number in items_by_number for d in discoveries):
            later_search = _search_hits_on_boards(
                searched_items, (items_by_number[d.project_number] for d in discoveries)
            )
    return [
        scan(
            client,
            settings,
            discovery,
            searched_items if index == 0 else later_search,
            project_items=items_by_number.get(discovery.project_number),
            known_project_content_ids=board_content_ids,
        )
        for index, discovery in enumerate(discoveries)
    ]


def _search_hits_on_boards(
    searched_items: list[GitHubContent], boards: Iterable[list[ProjectItem]]
) -> list[GitHubContent]:
    # Optional membership needs only the search IDs, even when boards are much larger.
    off_board_ids = {item.id for item in searched_items}
    for items in boards:
        for item in items:
            if item.content_id is not None:
                off_board_ids.discard(item.content_id)
        if not off_board_ids:
            return searched_items
    return [item for item in searched_items if item.id not in off_board_ids]


def scan(
    client: GitHubClient,
    settings: Settings,
    discovery: DiscoveryResult,
    searched_items: list[GitHubContent] | None = None,
    *,
    project_items: list[ProjectItem] | None = None,
    known_project_content_ids: set[str] | None = None,
) -> AuditResult:
    if project_items is None:
        project_items = fetch_project_items(client, settings.github_org, discovery.project_number)
    allowed_repositories = set(discovery.repositories)
    project_by_content_id = {
        item.content_id: item
        for item in project_items
        if item.content_id is not None and item.repository in allowed_repositories
    }
    content_by_id: dict[str, GitHubContent] = {}
    for item in project_items:
        content = content_from_project_item(item, allowed_repositories)
        if content is not None:
            content_by_id[content.id] = content
    if searched_items is None:
        searched_items = _search_items(client, settings, discovery.repositories)
    for item in searched_items:
        content_by_id[item.id] = item

    findings: list[AuditFinding] = []
    issue_ids: list[str] = []
    pull_request_ids: list[str] = []
    for content in content_by_id.values():
        if not in_updated_range(content, settings):
            continue
        # Board-sourced items bypass the search filters, so type/state inclusion
        # must be enforced here (e.g. closed issues sitting on the project board).
        if not type_and_state_included(content, settings):
            continue
        project_item = project_by_content_id.get(content.id)
        if (
            project_item is None
            and known_project_content_ids is not None
            and content.id in known_project_content_ids
        ):
            continue
        if isinstance(content, GitHubIssue):
            issue_ids.append(content.id)
        else:
            pull_request_ids.append(content.id)
        finding = evaluate_item(content, project_item, settings)
        if finding is not None:
            finding.project_number = discovery.project_number
            finding.project_title = discovery.project_title
            findings.append(finding)

    audit = AuditResult(
        organization=settings.github_org,
        project_number=discovery.project_number,
        project_title=discovery.project_title,
        repositories=discovery.repositories,
        findings=sorted(findings, key=lambda item: (item.repository, item.item_type, item.number)),
        scanned_issue_count=len(issue_ids),
        scanned_pull_request_count=len(pull_request_ids),
        limitations=discovery.development_limitations,
    )
    audit.coverage.issue_ids = tuple(issue_ids)
    audit.coverage.pull_request_ids = tuple(pull_request_ids)
    return audit


def _dedupe_rank(finding: AuditFinding) -> tuple[bool, int]:
    """Prefer the scan of a board the item is actually on, then fewer missing fields."""
    return (finding.project_item_id is None, len(finding.missing_fields))


def combine_audits(audits: list[AuditResult]) -> AuditResult:
    """Count each audited issue or PR once, preserving first-seen finding order."""
    if not audits:
        raise ValueError(
            "no projects discovered; set GITHUB_PROJECT_NUMBERS or GITHUB_INCLUDE_ALL_PROJECTS=true"
        )
    if len(audits) == 1:
        return audits[0]
    issue_ids: set[str] = set()
    pull_request_ids: set[str] = set()
    lower_bound = False
    best: dict[tuple[str, str, int], AuditFinding] = {}
    for audit in audits:
        coverage = audit.coverage
        issue_ids.update(coverage.issue_ids)
        pull_request_ids.update(coverage.pull_request_ids)
        if (
            coverage.lower_bound
            or audit.scanned_issue_count != len(coverage.issue_ids)
            or audit.scanned_pull_request_count != len(coverage.pull_request_ids)
        ):
            lower_bound = True
        for finding in audit.findings:
            key = (finding.repository, finding.item_type, finding.number)
            existing = best.get(key)
            if existing is None or _dedupe_rank(finding) < _dedupe_rank(existing):
                best[key] = finding
    issues = len(issue_ids)
    prs = len(pull_request_ids)
    # Saved reports omit full coverage, but each distinct finding proves an item was scanned.
    if lower_bound:
        flagged_issues = sum(f.item_type == "issue" for f in best.values())
        flagged_prs = len(best) - flagged_issues
        issues = max(issues, flagged_issues, max(audit.scanned_issue_count for audit in audits))
        prs = max(prs, flagged_prs, max(audit.scanned_pull_request_count for audit in audits))
    merged = AuditResult(
        organization=audits[0].organization,
        repositories=sorted({repository for audit in audits for repository in audit.repositories}),
        findings=list(best.values()),
        scanned_issue_count=issues,
        scanned_pull_request_count=prs,
        limitations=sorted({limitation for audit in audits for limitation in audit.limitations}),
    )
    merged.coverage.issue_ids = tuple(issue_ids)
    merged.coverage.pull_request_ids = tuple(pull_request_ids)
    merged.coverage.lower_bound = lower_bound
    return merged


def _search_items(
    client: GitHubClient, settings: Settings, repositories: list[str]
) -> list[GitHubContent]:
    return search_items(
        client,
        repositories,
        settings.target_assignees,
        include_issues=settings.include_issues,
        include_pull_requests=settings.include_pull_requests,
        include_closed_issues=settings.include_closed_issues,
        include_closed_pull_requests=settings.include_closed_pull_requests,
        include_unassigned=settings.include_unassigned,
        max_pages=settings.github_search_max_pages,
        max_items=settings.github_search_max_items,
    )


def content_from_project_item(
    item: ProjectItem, allowed_repositories: set[str]
) -> GitHubContent | None:
    if (
        item.content_id is None
        or item.repository not in allowed_repositories
        or item.number is None
        or item.url is None
    ):
        return None
    if item.content_type == "issue":
        return GitHubIssue(
            id=item.content_id,
            repository=item.repository,
            number=item.number,
            title=item.title,
            url=item.url,
            state=item.state,
            body=item.body,
            assignees=item.assignees,
            labels=item.labels,
            comments=item.comments,
            comments_total_count=item.comments_total_count,
            milestone=item.milestone,
            updated_at=item.updated_at,
            linked_pull_requests_count=item.linked_pull_requests_count,
        )
    if item.content_type == "pull_request":
        return GitHubPullRequest(
            id=item.content_id,
            repository=item.repository,
            number=item.number,
            title=item.title,
            url=item.url,
            state=item.state,
            is_draft=item.is_draft,
            head_oid=item.head_oid,
            body=item.body,
            assignees=item.assignees,
            labels=item.labels,
            comments=item.comments,
            comments_total_count=item.comments_total_count,
            milestone=item.milestone,
            updated_at=item.updated_at,
            closing_issues_count=item.closing_issues_count,
        )
    return None


def type_and_state_included(content: GitHubContent, settings: Settings) -> bool:
    """Apply the include-issues/PRs and include-closed toggles to one item."""
    state = content.state.upper()
    if isinstance(content, GitHubIssue):
        if not settings.include_issues:
            return False
        return settings.include_closed_issues or state != "CLOSED"
    if not settings.include_pull_requests:
        return False
    return settings.include_closed_pull_requests or state not in {"CLOSED", "MERGED"}


def in_updated_range(content: GitHubContent, settings: Settings) -> bool:
    if settings.github_updated_from is None and settings.github_updated_to is None:
        return True
    updated = parse_github_date(content.updated_at)
    if updated is None:
        return False
    if settings.github_updated_from is not None and updated < settings.github_updated_from:
        return False
    return settings.github_updated_to is None or updated <= settings.github_updated_to


def parse_github_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def build_my_work(
    client: GitHubClient,
    settings: Settings,
    repositories: list[str],
) -> MyWorkResult:
    items = search_items(
        client,
        repositories,
        settings.target_assignees,
        include_issues=settings.include_issues,
        include_pull_requests=settings.include_pull_requests,
        include_closed_issues=False,
        include_closed_pull_requests=False,
        include_unassigned=False,
        max_pages=settings.github_search_max_pages,
        max_items=settings.github_search_max_items,
    )
    status_by_content_id: dict[str, str] = {}
    for project_number in settings.github_project_numbers:
        for project_item in fetch_project_items(client, settings.github_org, project_number):
            if project_item.content_id and "Status" in project_item.field_values:
                status_by_content_id[project_item.content_id] = str(
                    project_item.field_values["Status"].value
                )
    target_set = set(settings.target_assignees)
    result_items = [
        MyWorkItem(
            repository=item.repository,
            item_type="issue" if isinstance(item, GitHubIssue) else "pull_request",
            number=item.number,
            title=item.title,
            url=item.url,
            updated_at=item.updated_at,
            assignees=[a for a in item.assignees if a in target_set],
            labels=item.labels,
            milestone=item.milestone,
            project_status=status_by_content_id.get(item.id),
        )
        for item in items
        if any(a in target_set for a in item.assignees)
    ]
    result_items.sort(key=lambda x: (x.repository, x.item_type, x.number))
    return MyWorkResult(
        organization=settings.github_org,
        assignees=settings.target_assignees,
        items=result_items,
    )
