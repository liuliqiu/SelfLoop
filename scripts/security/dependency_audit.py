"""Dependency vulnerability audit for ``uv.lock`` against OSV (issue #49).

The script is standard-library only and queries the public OSV API directly:

1. Parse locked PyPI packages from ``uv.lock`` (editable/local packages skipped).
2. Query the OSV ``querybatch`` endpoint for every locked package version, then
   fetch details for each returned advisory id.
3. Apply temporary, time-boxed exceptions from
   ``.github/dependency-audit-exceptions.json`` (each entry requires a non-empty
   ``id``, a ``reason`` and an ``expires`` date in ``YYYY-MM-DD`` form).
4. Render a readable Markdown report (``--out`` writes it to a file).
5. Exit non-zero when an active (non-excepted) advisory is at or above
   ``--audit-level`` (default ``high``, so high/critical fail), when the
   exception file is invalid, or when the audit cannot run (fail closed).

See ``docs/security/dependency-audit.md`` for the workflow, triage process and
exception approval rules.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

DEFAULT_LOCKFILE = "uv.lock"
DEFAULT_EXCEPTIONS = ".github/dependency-audit-exceptions.json"
OSV_QUERYBATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{vuln_id}"
OSV_LINK_URL = "https://osv.dev/vulnerability/{vuln_id}"
HTTP_TIMEOUT_SECONDS = 30.0
AUDIT_LEVELS = ("low", "moderate", "high", "critical")
DEFAULT_AUDIT_LEVEL = "high"
# Unknown/unspecified severities fail closed at the same rank as "high".
SEVERITY_RANK = {"low": 1, "moderate": 2, "high": 3, "critical": 4, "unknown": 3}
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AuditError(RuntimeError):
    """Raised when the audit cannot read inputs or reach OSV."""


@dataclass(frozen=True)
class LockedPackage:
    name: str
    version: str


@dataclass(frozen=True)
class ExceptionRule:
    advisory_id: str
    reason: str
    expires: str
    package: str | None = None
    approved_by: str | None = None


@dataclass(frozen=True)
class Finding:
    package: str
    version: str
    advisory_id: str
    aliases: tuple[str, ...]
    severity: str
    summary: str
    url: str
    status: str = "active"
    exception: str | None = None


@dataclass(frozen=True)
class AuditResult:
    packages_checked: int
    findings: tuple[Finding, ...]
    applied_exceptions: tuple[tuple[Finding, ExceptionRule], ...]
    expired_exceptions: tuple[ExceptionRule, ...]
    errors: tuple[str, ...]
    audit_level: str
    failing: bool


def normalize_severity(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if normalized in {"medium", "mod"}:
        return "moderate"
    if normalized in {"low", "moderate", "high", "critical"}:
        return normalized
    return None


def _roundup(value: float) -> float:
    return math.ceil(value * 10 - 1e-9) / 10


def cvss3_base_score(vector: str) -> float | None:
    """Compute a CVSS v3.x base score from a vector string (best effort)."""
    if not vector.startswith("CVSS:3."):
        return None
    metrics: dict[str, str] = {}
    for part in vector.split("/")[1:]:
        if ":" in part:
            key, value = part.split(":", 1)
            metrics[key] = value
    try:
        av = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}[metrics["AV"]]
        ac = {"L": 0.77, "H": 0.44}[metrics["AC"]]
        ui = {"N": 0.85, "R": 0.62}[metrics["UI"]]
        scope_changed = metrics["S"] == "C"
        if scope_changed:
            pr = {"N": 0.85, "L": 0.68, "H": 0.5}[metrics["PR"]]
        else:
            pr = {"N": 0.85, "L": 0.62, "H": 0.27}[metrics["PR"]]
        cia = {"H": 0.56, "L": 0.22, "N": 0.0}
        confidentiality = cia[metrics["C"]]
        integrity = cia[metrics["I"]]
        availability = cia[metrics["A"]]
    except KeyError:
        return None
    iss = 1 - (1 - confidentiality) * (1 - integrity) * (1 - availability)
    impact = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15 if scope_changed else 6.42 * iss
    exploitability = 8.22 * av * ac * pr * ui
    if impact <= 0:
        return 0.0
    if scope_changed:
        return _roundup(min(1.08 * (impact + exploitability), 10))
    return _roundup(min(impact + exploitability, 10))


def severity_from_cvss_score(score: float) -> str:
    if score >= 9.0:
        return "critical"
    if score >= 7.0:
        return "high"
    if score >= 4.0:
        return "moderate"
    if score > 0.0:
        return "low"
    return "unknown"


def extract_severity(vuln: Mapping[str, Any]) -> str:
    """Derive a normalized severity for an OSV vulnerability record."""
    database_specific = vuln.get("database_specific")
    if isinstance(database_specific, Mapping):
        severity = normalize_severity(database_specific.get("severity"))
        if severity is not None:
            return severity
    affected = vuln.get("affected")
    if isinstance(affected, list):
        for entry in affected:
            if not isinstance(entry, Mapping):
                continue
            ecosystem_specific = entry.get("ecosystem_specific")
            if isinstance(ecosystem_specific, Mapping):
                severity = normalize_severity(ecosystem_specific.get("severity"))
                if severity is not None:
                    return severity
    best: tuple[int, str] | None = None
    severity_entries = vuln.get("severity")
    if isinstance(severity_entries, list):
        for entry in severity_entries:
            if not isinstance(entry, Mapping):
                continue
            vector = entry.get("score")
            if not isinstance(vector, str):
                continue
            score = cvss3_base_score(vector)
            if score is None:
                continue
            candidate = severity_from_cvss_score(score)
            rank = SEVERITY_RANK[candidate]
            if best is None or rank > best[0]:
                best = (rank, candidate)
    if best is not None:
        return best[1]
    return "unknown"


def severity_rank(severity: str) -> int:
    return SEVERITY_RANK.get(severity.lower(), SEVERITY_RANK["unknown"])


def parse_date(value: str) -> dt.date | None:
    if not DATE_PATTERN.match(value):
        return None
    try:
        parsed = dt.date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def parse_lockfile(path: Path) -> list[LockedPackage]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditError(f"无法读取 lockfile {path}: {exc}") from exc
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise AuditError(f"无法解析 lockfile {path}: {exc}") from exc
    raw_packages = data.get("package")
    if not isinstance(raw_packages, list):
        raise AuditError(f"lockfile {path} 缺少 [[package]] 列表")
    seen: set[tuple[str, str]] = set()
    packages: list[LockedPackage] = []
    for item in raw_packages:
        if not isinstance(item, dict):
            continue
        source = item.get("source")
        # Only audit registry (PyPI) packages; skip the editable project itself.
        if not isinstance(source, dict) or "registry" not in source:
            continue
        name = item.get("name")
        version = item.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        key = (name.lower(), version)
        if key in seen:
            continue
        seen.add(key)
        packages.append(LockedPackage(name=name, version=version))
    packages.sort(key=lambda pkg: (pkg.name.lower(), pkg.version))
    return packages


def load_exceptions(path: Path) -> tuple[list[ExceptionRule], list[str]]:
    """Load and validate temporary audit exceptions (fail closed on bad input)."""
    errors: list[str] = []
    if not path.is_file():
        return [], [f"exception file not found: {path}"]
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], [f"could not parse exception file {path}: {exc}"]
    if not isinstance(raw, dict) or not isinstance(raw.get("exceptions"), list):
        return [], [f'exception file {path} must contain an "exceptions" array']
    rules: list[ExceptionRule] = []
    for index, entry in enumerate(raw["exceptions"]):
        where = f"{path} exceptions[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where} must be an object")
            continue
        advisory_id = entry.get("id")
        reason = entry.get("reason")
        expires = entry.get("expires")
        package = entry.get("package")
        approved_by = entry.get("approved_by")
        valid = True
        if not isinstance(advisory_id, str) or not advisory_id.strip():
            errors.append(f'{where} requires a non-empty "id" (e.g. GHSA-xxxx-xxxx-xxxx)')
            valid = False
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f'{where} requires a non-empty "reason"')
            valid = False
        expires_value = expires.strip() if isinstance(expires, str) else ""
        if parse_date(expires_value) is None:
            errors.append(f'{where} requires "expires" in YYYY-MM-DD format')
            valid = False
        if package is not None and not isinstance(package, str):
            errors.append(f'{where} has a non-string "package"')
            valid = False
        if approved_by is not None and not isinstance(approved_by, str):
            errors.append(f'{where} has a non-string "approved_by"')
            valid = False
        if not valid:
            continue
        assert isinstance(advisory_id, str)
        assert isinstance(reason, str)
        rules.append(
            ExceptionRule(
                advisory_id=advisory_id.strip(),
                reason=reason.strip(),
                expires=expires_value,
                package=package.strip() if isinstance(package, str) and package.strip() else None,
                approved_by=(
                    approved_by.strip()
                    if isinstance(approved_by, str) and approved_by.strip()
                    else None
                ),
            )
        )
    return rules, errors


def _http_json(
    url: str,
    payload: Mapping[str, Any] | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "User-Agent": "selfloop-dependency-audit",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AuditError(f"OSV 请求失败 {url}: {exc}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise AuditError(f"OSV 响应不是合法 JSON（{url}）: {exc}") from exc


def fetch_osv_vulns(
    packages: Sequence[LockedPackage],
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Query OSV for every locked package version and return full advisories."""
    if not packages:
        return {}
    queries = [
        {"package": {"ecosystem": "PyPI", "name": pkg.name}, "version": pkg.version}
        for pkg in packages
    ]
    batch = _http_json(OSV_QUERYBATCH_URL, {"queries": queries}, timeout=timeout)
    if not isinstance(batch, dict) or not isinstance(batch.get("results"), list):
        raise AuditError("OSV querybatch 响应格式异常（缺少 results 数组）")
    results: list[Any] = batch["results"]
    if len(results) != len(packages):
        raise AuditError(f"OSV querybatch 返回 {len(results)} 条结果，期望 {len(packages)} 条")
    ids_by_index: list[list[str]] = []
    unique_ids: set[str] = set()
    for entry in results:
        ids: list[str] = []
        if isinstance(entry, dict):
            vulns = entry.get("vulns")
            if isinstance(vulns, list):
                for item in vulns:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        vuln_id = str(item["id"])
                        ids.append(vuln_id)
                        unique_ids.add(vuln_id)
        ids_by_index.append(ids)
    details: dict[str, dict[str, Any]] = {}
    for vuln_id in sorted(unique_ids):
        url = OSV_VULN_URL.format(vuln_id=urllib.parse.quote(vuln_id, safe=""))
        payload = _http_json(url, timeout=timeout)
        if not isinstance(payload, dict):
            raise AuditError(f"OSV 漏洞详情格式异常: {vuln_id}")
        details[vuln_id] = payload
    mapping: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for pkg, ids in zip(packages, ids_by_index, strict=True):
        mapping[(pkg.name.lower(), pkg.version)] = [
            details[vuln_id] for vuln_id in ids if vuln_id in details
        ]
    return mapping


def load_audit_input(path: Path) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Load pre-fetched OSV results for offline runs/tests.

    Accepted shapes: ``{"packages": [{"name", "version", "vulns": [...]}]}`` or
    the same list at the top level. Each entry mirrors an OSV vulnerability
    object.
    """
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError(f"无法读取 audit input {path}: {exc}") from exc
    entries: Any = raw.get("packages") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise AuditError(f'audit input {path} must be a list or an object with a "packages" array')
    mapping: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise AuditError(f"audit input {path} entries must be objects")
        package = entry.get("package") if isinstance(entry.get("package"), dict) else entry
        if not isinstance(package, dict):
            raise AuditError(f"audit input {path} entry is missing package info")
        name = package.get("name")
        version = package.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            raise AuditError(f"audit input {path} entry requires string name and version")
        vulns = entry.get("vulns", [])
        if not isinstance(vulns, list):
            raise AuditError(f"audit input {path} entry vulns must be an array")
        mapping[(name.lower(), version)] = [dict(item) for item in vulns if isinstance(item, dict)]
    return mapping


def _vuln_identifiers(vuln: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    raw_id = vuln.get("id")
    vuln_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else ""
    if not vuln_id:
        vuln_id = "UNKNOWN-ADVISORY"
    raw_aliases = vuln.get("aliases")
    aliases: list[str] = []
    if isinstance(raw_aliases, list):
        for alias in raw_aliases:
            if isinstance(alias, str) and alias.strip() and alias.strip() != vuln_id:
                aliases.append(alias.strip())
    return vuln_id, tuple(aliases)


def _summary_text(vuln: Mapping[str, Any]) -> str:
    raw = vuln.get("summary")
    if not isinstance(raw, str) or not raw.strip():
        raw = vuln.get("details")
    if not isinstance(raw, str) or not raw.strip():
        return "(no summary)"
    first_line = raw.strip().splitlines()[0].strip()
    return first_line[:240]


def build_findings(
    packages: Sequence[LockedPackage],
    vulns_by_package: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[tuple[str, str, str]] = set()
    for pkg in packages:
        vulns = vulns_by_package.get((pkg.name.lower(), pkg.version), ())
        for vuln in vulns:
            vuln_id, aliases = _vuln_identifiers(vuln)
            identifiers = {vuln_id.lower(), *(alias.lower() for alias in aliases)}
            key_prefix = (pkg.name.lower(), pkg.version)
            if any((*key_prefix, identifier) in seen for identifier in identifiers):
                continue
            for identifier in identifiers:
                seen.add((*key_prefix, identifier))
            findings.append(
                Finding(
                    package=pkg.name,
                    version=pkg.version,
                    advisory_id=vuln_id,
                    aliases=aliases,
                    severity=extract_severity(vuln),
                    summary=_summary_text(vuln),
                    url=OSV_LINK_URL.format(vuln_id=urllib.parse.quote(vuln_id, safe="")),
                )
            )
    findings.sort(
        key=lambda finding: (
            -severity_rank(finding.severity),
            finding.package.lower(),
            finding.advisory_id,
        )
    )
    return findings


def exception_matches(rule: ExceptionRule, finding: Finding) -> bool:
    if rule.package and rule.package.lower() != finding.package.lower():
        return False
    identifiers = {
        finding.advisory_id.lower(),
        *(alias.lower() for alias in finding.aliases),
    }
    return rule.advisory_id.lower() in identifiers


def evaluate_findings(
    findings: Sequence[Finding],
    rules: Sequence[ExceptionRule],
    today: dt.date,
) -> tuple[list[Finding], list[tuple[Finding, ExceptionRule]], list[ExceptionRule]]:
    expired: list[ExceptionRule] = []
    active_rules: list[ExceptionRule] = []
    for rule in rules:
        expires = parse_date(rule.expires)
        if expires is None or expires < today:
            expired.append(rule)
        else:
            active_rules.append(rule)
    evaluated: list[Finding] = []
    applied: list[tuple[Finding, ExceptionRule]] = []
    for finding in findings:
        matched = next(
            (rule for rule in active_rules if exception_matches(rule, finding)),
            None,
        )
        if matched is None:
            evaluated.append(replace(finding, status="active", exception=None))
            continue
        updated = replace(
            finding,
            status="excepted",
            exception=(f"{matched.advisory_id} (expires {matched.expires}; {matched.reason})"),
        )
        evaluated.append(updated)
        applied.append((updated, matched))
    return evaluated, applied, expired


def audit(
    packages: Sequence[LockedPackage],
    vulns_by_package: Mapping[tuple[str, str], Sequence[Mapping[str, Any]]],
    rules: Sequence[ExceptionRule],
    exception_errors: Sequence[str],
    *,
    today: dt.date,
    audit_level: str,
) -> AuditResult:
    findings = build_findings(packages, vulns_by_package)
    evaluated, applied, expired = evaluate_findings(findings, rules, today)
    threshold = severity_rank(audit_level)
    failing_findings = [
        finding
        for finding in evaluated
        if finding.status == "active" and severity_rank(finding.severity) >= threshold
    ]
    errors = list(exception_errors)
    failing = bool(errors) or bool(failing_findings)
    return AuditResult(
        packages_checked=len(packages),
        findings=tuple(evaluated),
        applied_exceptions=tuple(applied),
        expired_exceptions=tuple(expired),
        errors=tuple(errors),
        audit_level=audit_level,
        failing=failing,
    )


def _cell(value: object) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def render_report(
    result: AuditResult,
    *,
    generated_at: str,
    lockfile: str,
    exceptions_path: str,
) -> str:
    status = "FAIL" if result.failing else "PASS"
    lines: list[str] = [
        "# Dependency Audit Report",
        "",
        f"- Generated: {generated_at}",
        f"- Lockfile: `{lockfile}` ({result.packages_checked} registry packages)",
        f"- Audit level: `{result.audit_level}` (fail at or above this severity)",
        f"- Exceptions: `{exceptions_path}` "
        f"({len(result.applied_exceptions)} applied, {len(result.expired_exceptions)} expired)",
        f"- Result: {status}",
        "",
        "## Summary",
        "",
        "| Severity | Active | Excepted |",
        "| --- | ---: | ---: |",
    ]
    severities = ("critical", "high", "moderate", "low", "unknown")
    for severity in severities:
        active_count = sum(
            1
            for finding in result.findings
            if finding.severity == severity and finding.status == "active"
        )
        excepted_count = sum(
            1
            for finding in result.findings
            if finding.severity == severity and finding.status == "excepted"
        )
        lines.append(f"| {severity} | {active_count} | {excepted_count} |")
    lines.extend(["", "## Findings", ""])
    if not result.findings:
        lines.append("No known vulnerabilities found.")
    else:
        lines.extend(
            [
                "| Package | Version | Advisory | Severity | Status | Summary | Link |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for finding in result.findings:
            advisory = finding.advisory_id
            if finding.aliases:
                advisory = f"{advisory} (aliases: {', '.join(finding.aliases)})"
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(finding.package),
                        _cell(finding.version),
                        _cell(advisory),
                        _cell(finding.severity),
                        _cell(finding.status),
                        _cell(finding.summary),
                        _cell(finding.url),
                    ]
                )
                + " |"
            )
    lines.extend(["", "## Applied exceptions", ""])
    if not result.applied_exceptions:
        lines.append("None.")
    else:
        lines.extend(
            [
                "| Advisory | Package | Expires | Reason | Approved by |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for finding, rule in result.applied_exceptions:
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(rule.advisory_id),
                        _cell(finding.package),
                        _cell(rule.expires),
                        _cell(rule.reason),
                        _cell(rule.approved_by or "(recorded in PR review)"),
                    ]
                )
                + " |"
            )
    lines.extend(["", "## Expired exceptions", ""])
    if not result.expired_exceptions:
        lines.append("None.")
    else:
        lines.extend(
            [
                "Expired exceptions are not applied; renew them with a new expiry and approval "
                "or fix/upgrade the dependency.",
                "",
                "| Advisory | Package | Expired on | Reason |",
                "| --- | --- | --- | --- |",
            ]
        )
        for rule in result.expired_exceptions:
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(rule.advisory_id),
                        _cell(rule.package or "(any)"),
                        _cell(rule.expires),
                        _cell(rule.reason),
                    ]
                )
                + " |"
            )
    lines.extend(["", "## Errors", ""])
    if not result.errors:
        lines.append("None.")
    else:
        for error in result.errors:
            lines.append(f"- {_cell(error)}")
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Audit uv.lock against the OSV database, write a Markdown report and "
            "fail on high/critical vulnerabilities (unless time-boxed exceptions exist)."
        )
    )
    parser.add_argument(
        "--lockfile",
        default=DEFAULT_LOCKFILE,
        help=f"uv.lock path (default: {DEFAULT_LOCKFILE})",
    )
    parser.add_argument(
        "--exceptions",
        default=DEFAULT_EXCEPTIONS,
        help=f"temporary exception file (default: {DEFAULT_EXCEPTIONS})",
    )
    parser.add_argument("--out", default=None, help="write the Markdown report to this path")
    parser.add_argument(
        "--input",
        default=None,
        help="use pre-fetched OSV results JSON instead of querying api.osv.dev",
    )
    parser.add_argument(
        "--audit-level",
        default=DEFAULT_AUDIT_LEVEL,
        choices=AUDIT_LEVELS,
        help=f"fail at or above this severity (default: {DEFAULT_AUDIT_LEVEL})",
    )
    parser.add_argument(
        "--today",
        default=None,
        help="override today's date (YYYY-MM-DD) when checking exception expiry",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=HTTP_TIMEOUT_SECONDS,
        help=f"OSV HTTP timeout in seconds (default: {HTTP_TIMEOUT_SECONDS:.0f})",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    lockfile = Path(args.lockfile)
    exceptions_path = Path(args.exceptions)
    if args.today:
        today = parse_date(args.today)
        if today is None:
            print(f"错误：--today 必须是 YYYY-MM-DD，收到 {args.today!r}", file=sys.stderr)
            return 2
    else:
        today = dt.datetime.now(dt.UTC).date()
    generated_at = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    errors: list[str] = []
    packages: list[LockedPackage] = []
    rules: list[ExceptionRule] = []
    evaluated_findings: list[Finding] = []
    applied: list[tuple[Finding, ExceptionRule]] = []
    expired: list[ExceptionRule] = []
    try:
        packages = parse_lockfile(lockfile)
        rules, exception_errors = load_exceptions(exceptions_path)
        errors.extend(exception_errors)
        if args.input:
            vulns_by_package = load_audit_input(Path(args.input))
            # Offline input defines the audited package set so saved results can be
            # reproduced independently of the current lockfile.
            packages = sorted(
                (LockedPackage(name=name, version=version) for name, version in vulns_by_package),
                key=lambda pkg: (pkg.name.lower(), pkg.version),
            )
        else:
            vulns_by_package = fetch_osv_vulns(packages, timeout=args.timeout)
        result = audit(
            packages,
            vulns_by_package,
            rules,
            errors,
            today=today,
            audit_level=args.audit_level,
        )
        evaluated_findings = list(result.findings)
        applied = list(result.applied_exceptions)
        expired = list(result.expired_exceptions)
        errors = list(result.errors)
    except AuditError as exc:
        errors.append(str(exc))
        result = AuditResult(
            packages_checked=len(packages),
            findings=(),
            applied_exceptions=(),
            expired_exceptions=(),
            errors=tuple(errors),
            audit_level=args.audit_level,
            failing=True,
        )
    report = render_report(
        result,
        generated_at=generated_at,
        lockfile=str(lockfile),
        exceptions_path=str(exceptions_path),
    )
    if args.out:
        out_path = Path(args.out)
        try:
            if out_path.parent != Path("."):
                out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(report, encoding="utf-8")
        except OSError as exc:
            print(f"错误：无法写入报告 {out_path}: {exc}", file=sys.stderr)
            print(report, end="")
            return 2
    print(report, end="")
    if errors:
        for error in errors:
            print(f"dependency audit error: {error}", file=sys.stderr)
        print("dependency audit failed: configuration or audit error", file=sys.stderr)
        return 2
    if result.failing:
        print(
            f"dependency audit failed: active vulnerabilities at or above {result.audit_level}",
            file=sys.stderr,
        )
        return 1
    print(
        f"dependency audit passed: {len(evaluated_findings)} finding(s), "
        f"{len(applied)} exception(s) applied, {len(expired)} expired",
        file=sys.stderr,
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
