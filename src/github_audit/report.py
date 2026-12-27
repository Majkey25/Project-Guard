from __future__ import annotations

import csv
import json
import re
from collections.abc import Sequence
from html import escape
from pathlib import Path
from typing import cast

from pydantic import BaseModel

from github_audit.github_client import JsonObject
from github_audit.models import (
    ApplyResult,
    AuditFinding,
    AuditResult,
    BrowserScanResult,
    DiscoveryResult,
    MyWorkResult,
)

EMPTY_SCAN_MESSAGE = "No issues or pull requests were audited. Check the scan scope and filters."
MULTI_PROJECT_NOTE = "Each issue and pull request counts once across projects."

_CSV_FORMULA_PREFIXES = frozenset(
    ("=", "+", "-", "@", "\t", "\r", "\n", "\uff1d", "\uff0b", "\uff0d", "\uff20")
)


def _hr(char: str = "-", width: int = 60) -> str:
    return char * width


def to_json(model: BaseModel | Sequence[BaseModel]) -> str:
    payload = (
        cast(JsonObject, model.model_dump(mode="json"))
        if isinstance(model, BaseModel)
        else [cast(JsonObject, item.model_dump(mode="json")) for item in model]
    )
    return json.dumps(payload, ensure_ascii=False, indent=2)


def discovery_text(discovery: DiscoveryResult) -> str:
    repo_names = ", ".join(r.split("/", 1)[-1] for r in discovery.repositories) or "none"
    field_names = ", ".join(field.name for field in discovery.fields) or "none"
    missing = ", ".join(discovery.required_fields_missing) or "none"
    lines = [
        f"Discovery: {discovery.organization}",
        _hr("="),
        f"Project #{discovery.project_number}: {discovery.project_title}",
        f"Repos: {repo_names}",
        "",
        f"Fields: {field_names}",
        f"Missing required: {missing}",
        "",
        (
            f"Issues: {discovery.issue_sample_count}  "
            f"PRs: {discovery.pull_request_sample_count}  "
            f"Items: {discovery.project_item_sample_count}"
        ),
        f"Content types: {', '.join(discovery.content_types) or 'none'}",
        f"Strategy: {discovery.development_strategy}",
    ]
    lines.extend(f"Limitation: {limitation}" for limitation in discovery.development_limitations)
    return "\n".join(lines)


def _scan_note(audit: AuditResult) -> str:
    if not audit.scanned_issue_count and not audit.scanned_pull_request_count:
        return EMPTY_SCAN_MESSAGE
    if audit.project_number is not None:
        return ""
    if audit.coverage.lower_bound:
        return "Scan totals are lower bounds because the reports omit item IDs."
    return MULTI_PROJECT_NOTE


def audit_text(audit: AuditResult) -> str:
    project_info = (
        f"Project #{audit.project_number}: {audit.project_title}"
        if audit.project_number is not None
        else "Projects: multiple"
    )
    repo_names = ", ".join(r.split("/", 1)[-1] for r in audit.repositories) or "none"
    lines = [
        f"GitHub Audit: {audit.organization}",
        _hr("="),
        project_info,
        f"Repos: {repo_names}",
        (
            f"Issues: {audit.scanned_issue_count}  "
            f"PRs: {audit.scanned_pull_request_count}  "
            f"Findings: {len(audit.findings)}"
        ),
    ]
    if note := _scan_note(audit):
        lines.append(note)
    if not audit.findings:
        if audit.scanned_issue_count or audit.scanned_pull_request_count:
            lines += ["", "No findings."]
    else:
        current_repo = ""
        for finding in audit.findings:
            if finding.repository != current_repo:
                current_repo = finding.repository
                lines += ["", _hr(), f"  {current_repo}", ""]
            type_badge = "issue" if finding.item_type == "issue" else "PR   "
            title = finding.title[:54] + "…" if len(finding.title) > 54 else finding.title
            updated = f"  updated: {finding.updated_at}" if finding.updated_at else ""
            lines += [
                f"  [{type_badge}] #{finding.number}  {title}{updated}",
                f"    Missing: {', '.join(finding.missing_fields)}",
                f"    {finding.url}",
            ]
            lines += _suggestion_lines(finding)
            lines.append("")
    lines.extend(f"Limitation: {limitation}" for limitation in audit.limitations)
    return "\n".join(lines)


def _suggestion_lines(finding: AuditFinding) -> list[str]:
    suggestion = finding.llm_suggestion
    if suggestion is None:
        return []
    values = [
        f"{name}={value}"
        for name, value in (
            ("Estimate", suggestion.estimated_points),
            ("Difficulty", suggestion.difficulty),
            ("Priority", suggestion.priority),
            ("Iteration", suggestion.suggested_iteration),
        )
        if value is not None
    ]
    summary = ", ".join(values) or "no values"
    lines = [f"    Suggest: {summary} (confidence {suggestion.confidence:.2f})"]
    if suggestion.rationale:
        lines.append(f"    Why: {suggestion.rationale}")
    return lines


def browser_scan_text(result: BrowserScanResult) -> str:
    lines = [
        f"URL: {result.url}",
        f"Title: {result.title}",
        f"Signed in: {result.signed_in}",
        f"Visible headers: {', '.join(result.headers) or 'none'}",
        f"Findings: {len(result.findings)}",
    ]
    for finding in result.findings:
        lines.append(f"{finding.row_label}: {', '.join(finding.missing_fields)}")
    lines.extend(f"Limitation: {limitation}" for limitation in result.limitations)
    return "\n".join(lines)


def apply_text(result: ApplyResult) -> str:
    lines = [f"Dry run: {result.dry_run}", f"Applied: {len(result.applied)}"]
    lines.extend(
        f"Applied: {change.repository}#{change.number} {change.field_name}"
        for change in result.applied
    )
    lines.extend(f"Skipped: {item}" for item in result.skipped)
    return "\n".join(lines)


def _markdown_text(value: str) -> str:
    return re.sub(
        r"([\\`*_{}\[\]()#+!|])", r"\\\1", escape(" ".join(value.splitlines()), quote=False)
    )


def write_markdown(path: Path, audit: AuditResult) -> None:
    lines = [
        f"# GitHub Audit: {_markdown_text(audit.organization)}",
        "",
        (
            f"- Project: #{audit.project_number} {_markdown_text(audit.project_title or '')}"
            if audit.project_number is not None
            else "- Projects: multiple"
        ),
        f"- Repositories: {_markdown_text(', '.join(audit.repositories) or 'none')}",
        f"- Scanned issues: {audit.scanned_issue_count}",
        f"- Scanned PRs: {audit.scanned_pull_request_count}",
        f"- Findings: {len(audit.findings)}",
    ]
    if note := _scan_note(audit):
        lines.append(f"- {note}")
    lines.extend(f"- Limitation: {_markdown_text(limit)}" for limit in audit.limitations)
    lines.append("")
    current_repo = ""
    for finding in audit.findings:
        if finding.repository != current_repo:
            current_repo = finding.repository
            lines.extend([f"## {_markdown_text(current_repo)}", ""])
        lines.extend(
            [
                f"### {finding.item_type} #{finding.number}: {_markdown_text(finding.title)}",
                "",
                f"- URL: {_markdown_text(finding.url)}",
                f"- Updated: {_markdown_text(finding.updated_at or 'unknown')}",
                f"- Assignees: {_markdown_text(', '.join(finding.assignees) or 'none')}",
                f"- Missing: {_markdown_text(', '.join(finding.missing_fields))}",
                f"- Development: {_markdown_text(finding.development_status)}",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")


def discovery_markdown(discovery: DiscoveryResult) -> str:
    body = discovery_text(discovery)
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", body)), default=0))
    return f"# GitHub Audit Discovery\n\n{fence}text\n{body}\n{fence}\n"


def write_discovery_markdown(path: Path, discovery: DiscoveryResult) -> None:
    path.write_text(discovery_markdown(discovery), encoding="utf-8")


def _excel_safe(value: str) -> str:
    """Neutralize CSV formula injection at export time."""
    return f"'{value}" if value[:1] in _CSV_FORMULA_PREFIXES else value


def write_csv(path: Path, audit: AuditResult) -> None:
    # utf-8-sig: without the BOM, Excel on Czech Windows decodes diacritics as ANSI
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "repository",
                "item_type",
                "number",
                "title",
                "url",
                "updated_at",
                "assignees",
                "missing_fields",
                "development_status",
                "apply_status",
            ],
        )
        writer.writeheader()
        for finding in audit.findings:
            writer.writerow(
                {
                    "repository": _excel_safe(finding.repository),
                    "item_type": _excel_safe(finding.item_type),
                    "number": finding.number,
                    "title": _excel_safe(finding.title),
                    "url": _excel_safe(str(finding.url)),
                    "updated_at": _excel_safe(finding.updated_at or ""),
                    "assignees": _excel_safe(",".join(finding.assignees)),
                    "missing_fields": _excel_safe(",".join(finding.missing_fields)),
                    "development_status": _excel_safe(finding.development_status),
                    "apply_status": _excel_safe(finding.apply_status),
                }
            )


def format_finding(finding: AuditFinding) -> str:
    project = f"Project #{finding.project_number}: " if finding.project_number is not None else ""
    return (
        f"{project}{finding.repository} {finding.item_type} #{finding.number}: "
        f"{', '.join(finding.missing_fields)}"
    )


def my_work_text(result: MyWorkResult) -> str:
    assignees_str = ", ".join(result.assignees) if result.assignees else "all"
    lines = [f"My Open Work: {assignees_str}", _hr("="), ""]
    if not result.items:
        lines.append("No open items found.")
        return "\n".join(lines)
    current_repo = ""
    for item in result.items:
        if item.repository != current_repo:
            current_repo = item.repository
            lines += [_hr(), f"  {current_repo}", ""]
        type_badge = "issue" if item.item_type == "issue" else "PR   "
        title = item.title[:50] + "…" if len(item.title) > 50 else item.title
        status = f"  [{item.project_status}]" if item.project_status else ""
        updated = f"  updated: {item.updated_at}" if item.updated_at else ""
        lines += [
            f"  #{item.number:<5} [{type_badge}]  {title}{status}",
            f"         {item.url}{updated}",
            "",
        ]
    repo_count = len({i.repository for i in result.items})
    lines += [
        _hr(),
        f"{len(result.items)} open item{'s' if len(result.items) != 1 else ''} "
        f"across {repo_count} {'repositories' if repo_count != 1 else 'repository'}",
    ]
    return "\n".join(lines)
