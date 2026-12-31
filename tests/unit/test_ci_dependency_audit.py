"""Issue #49: pinned GitHub Actions, Dependabot config and dependency audit."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.security import dependency_audit as audit_mod

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"
EXCEPTIONS = ROOT / ".github" / "dependency-audit-exceptions.json"
DOC = ROOT / "docs" / "security" / "dependency-audit.md"
SHA_RE = r"[0-9a-f]{40}"


def _workflow_files() -> list[Path]:
    files = sorted(WORKFLOWS.glob("*.yml")) + sorted(WORKFLOWS.glob("*.yaml"))
    assert files, "expected workflow files under .github/workflows"
    return files


def _uses_lines(text: str) -> list[str]:
    return [
        line.strip() for line in text.splitlines() if line.strip().startswith(("- uses:", "uses:"))
    ]


def test_every_workflow_action_is_pinned_to_sha_with_version_comment() -> None:
    for path in _workflow_files():
        text = path.read_text(encoding="utf-8")
        lines = _uses_lines(text)
        assert lines, f"{path} should contain at least one action"
        for line in lines:
            assert not re_search(r"@v\d", line), f"{path}: mutable tag in {line}"
            assert not re_search(r"@(main|master)\b", line), f"{path}: moving ref in {line}"
            assert re_search(
                rf"^(?:-\s+)?uses:\s*[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@{SHA_RE}\s+#\s*v\S+$",
                line,
            ), f"{path}: expected pinned uses line with trailing # vX.Y.Z, got {line!r}"


def re_search(pattern: str, text: str) -> bool:
    return re.search(pattern, text) is not None


def test_workflows_keep_least_privilege_and_non_persisting_checkout() -> None:
    for path in _workflow_files():
        raw = path.read_text(encoding="utf-8")
        assert "pull_request_target" not in raw, path
        assert not re_search(r"contents:\s*write", raw), path
        doc = yaml.safe_load(raw)
        assert isinstance(doc, dict)
        assert doc.get("permissions") == {"contents": "read"}, path
        jobs = doc.get("jobs")
        assert isinstance(jobs, dict) and jobs, path
        for job_name, job in jobs.items():
            assert "permissions" not in job, (
                f"{path}:{job_name} should inherit top-level permissions"
            )
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("actions/checkout@"):
                    with_block = step.get("with") or {}
                    assert with_block.get("persist-credentials") is False, (
                        f"{path}:{job_name} checkout must set persist-credentials: false"
                    )


def test_ci_retains_secret_scan_and_test_commands() -> None:
    doc = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    triggers = doc.get("on") or doc.get(True)
    assert isinstance(triggers, dict)
    assert "push" in triggers and "pull_request" in triggers
    assert "secret-scan" in doc["jobs"]
    joined = "\n".join(
        str(step.get("uses", ""))
        + "\n"
        + str(step.get("run", ""))
        + "\n"
        + str(step.get("env", ""))
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
    )
    for needle in (
        "actions/checkout@",
        "astral-sh/setup-uv@",
        "gitleaks/gitleaks-action@",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy src scripts",
        "uv run pytest -q",
    ):
        assert needle in joined, needle
    assert "GITLEAKS_CONFIG: .gitleaks.toml" in (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")


def test_dependency_audit_workflow_is_scheduled_and_uploads_report() -> None:
    raw = (WORKFLOWS / "dependency-audit.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    triggers = doc.get("on") or doc.get(True)
    assert isinstance(triggers, dict)
    assert "schedule" in triggers
    assert "pull_request" in triggers
    assert "push" in triggers
    assert "workflow_dispatch" in triggers
    schedule = triggers["schedule"]
    assert isinstance(schedule, list) and schedule
    assert any("cron" in entry for entry in schedule)
    joined = "\n".join(
        str(step.get("uses", "")) + "\n" + str(step.get("run", ""))
        for job in doc["jobs"].values()
        for step in job.get("steps", [])
    )
    assert "scripts/security/dependency_audit.py" in joined
    assert "--audit-level high" in joined
    assert "actions/upload-artifact@" in joined
    assert "dependency-audit-report.md" in joined
    assert "if: always()" in raw


def test_dependabot_covers_actions_and_uv_with_grouping_and_limits() -> None:
    doc = yaml.safe_load(DEPENDABOT.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert doc.get("version") == 2
    updates = doc.get("updates")
    assert isinstance(updates, list) and updates
    ecosystems = {update["package-ecosystem"] for update in updates}
    assert {"github-actions", "uv"} <= ecosystems
    for update in updates:
        assert update["directory"] == "/"
        assert update["schedule"]["interval"] == "weekly"
        limit = update["open-pull-requests-limit"]
        assert isinstance(limit, int) and 1 <= limit <= 10
        groups = update.get("groups")
        assert isinstance(groups, dict) and groups
        update_types = [
            str(kind) for group in groups.values() for kind in group.get("update-types", [])
        ]
        assert any(kind.startswith(("minor", "patch")) for kind in update_types)
        assert any(kind == "major" for kind in update_types)
    raw = DEPENDABOT.read_text(encoding="utf-8").lower()
    assert "auto-merge" not in raw or "not enabled" in raw or "no auto-merge" in raw


def test_exception_file_defaults_to_empty_and_docs_cover_process() -> None:
    payload = json.loads(EXCEPTIONS.read_text(encoding="utf-8"))
    assert payload == {"exceptions": []}
    doc = DOC.read_text(encoding="utf-8")
    for needle in (
        "git ls-remote",
        "gh api",
        "dependabot",
        "dependency-audit-exceptions.json",
        "expires",
        "YYYY-MM-DD",
        "Dependabot",
        "分诊",
        "自动合并",
    ):
        assert needle.lower() in doc.lower(), needle


def test_security_and_contributing_docs_link_dependency_audit() -> None:
    for name in ("SECURITY.md", "CONTRIBUTING.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "docs/security/dependency-audit.md" in text, name
    index = (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    assert "security/dependency-audit.md" in index
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "docs/security/dependency-audit.md" in agents


def test_parse_lockfile_skips_editable_project() -> None:
    packages = audit_mod.parse_lockfile(ROOT / "uv.lock")
    names = {pkg.name for pkg in packages}
    assert "task-center" not in names
    assert {"fastapi", "jinja2", "pytest", "ruff"} <= names
    assert all(pkg.version for pkg in packages)
    assert len(packages) == len({(pkg.name.lower(), pkg.version) for pkg in packages})


def test_cvss_scoring_and_severity_extraction() -> None:
    assert audit_mod.cvss3_base_score("bogus") is None
    assert audit_mod.cvss3_base_score("CVSS:3.1/AV:N/AC:H/PR:N/UI:R/S:U/C:H/I:N/A:N") == 5.3
    assert audit_mod.cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H") == 9.8
    assert audit_mod.cvss3_base_score("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H") == 10.0
    assert audit_mod.normalize_severity("MODERATE") == "moderate"
    assert audit_mod.normalize_severity("medium") == "moderate"
    assert audit_mod.normalize_severity("bogus") is None
    assert audit_mod.extract_severity({"database_specific": {"severity": "HIGH"}}) == "high"
    cvss_only: dict[str, Any] = {
        "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]
    }
    assert audit_mod.extract_severity(cvss_only) == "critical"
    assert audit_mod.extract_severity({}) == "unknown"


def _write_input(tmp_path: Path, name: str, packages: list[dict[str, Any]]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"packages": packages}), encoding="utf-8")
    return path


def _write_exceptions(tmp_path: Path, name: str, exceptions: list[dict[str, Any]]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"exceptions": exceptions}), encoding="utf-8")
    return path


def _high_vuln(vuln_id: str = "GHSA-aaaa-bbbb-cccc", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": vuln_id,
        "summary": "High severity issue",
        "aliases": ["CVE-2099-0001"],
        "database_specific": {"severity": "HIGH"},
    }
    payload.update(extra)
    return payload


@pytest.mark.parametrize(
    ("severity", "expected_code"),
    [
        ("critical", 1),
        ("high", 1),
        ("unknown", 1),
        ("moderate", 0),
        ("low", 0),
    ],
)
def test_audit_fails_only_at_or_above_high(
    tmp_path: Path, severity: str, expected_code: int
) -> None:
    input_path = _write_input(
        tmp_path,
        "input.json",
        [
            {
                "name": "demo",
                "version": "1.0.0",
                "vulns": [
                    {
                        "id": "GHSA-1111-2222-3333",
                        "summary": "x",
                        "database_specific": {"severity": severity},
                    }
                ],
            }
        ],
    )
    exceptions = _write_exceptions(tmp_path, "exceptions.json", [])
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--lockfile",
            str(ROOT / "uv.lock"),
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    report = out.read_text(encoding="utf-8")
    assert code == expected_code
    if expected_code:
        assert "Result: FAIL" in report
        assert "GHSA-1111-2222-3333" in report
    else:
        assert "Result: PASS" in report
        assert "| moderate |" in report or "| low |" in report


def test_audit_passes_with_no_findings_and_writes_readable_report(tmp_path: Path) -> None:
    input_path = _write_input(
        tmp_path, "input.json", [{"name": "demo", "version": "1.0.0", "vulns": []}]
    )
    exceptions = _write_exceptions(tmp_path, "exceptions.json", [])
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    report = out.read_text(encoding="utf-8")
    assert code == 0
    assert "# Dependency Audit Report" in report
    assert "Result: PASS" in report
    assert "No known vulnerabilities found." in report
    assert "Lockfile: `uv.lock`" in report


def test_audit_applies_time_boxed_exception_and_reports_it(tmp_path: Path) -> None:
    input_path = _write_input(
        tmp_path,
        "input.json",
        [
            {
                "name": "demo",
                "version": "1.0.0",
                "vulns": [_high_vuln()],
            }
        ],
    )
    exceptions = _write_exceptions(
        tmp_path,
        "exceptions.json",
        [
            {
                "id": "CVE-2099-0001",
                "package": "demo",
                "reason": "waiting for upstream patch",
                "expires": "2027-01-31",
                "approved_by": "PR #1",
            }
        ],
    )
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    report = out.read_text(encoding="utf-8")
    assert code == 0, report
    assert "Result: PASS" in report
    assert "waiting for upstream patch" in report
    assert "2027-01-31" in report
    assert "PR #1" in report
    assert "| high | 0 | 1 |" in report


def test_audit_expired_exception_does_not_apply(tmp_path: Path) -> None:
    input_path = _write_input(
        tmp_path,
        "input.json",
        [{"name": "demo", "version": "1.0.0", "vulns": [_high_vuln()]}],
    )
    exceptions = _write_exceptions(
        tmp_path,
        "exceptions.json",
        [{"id": "GHSA-aaaa-bbbb-cccc", "reason": "old", "expires": "2026-01-01"}],
    )
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    report = out.read_text(encoding="utf-8")
    assert code == 1
    assert "Result: FAIL" in report
    assert "## Expired exceptions" in report
    assert "2026-01-01" in report


def test_audit_exception_scoped_to_other_package_does_not_apply(tmp_path: Path) -> None:
    input_path = _write_input(
        tmp_path,
        "input.json",
        [{"name": "demo", "version": "1.0.0", "vulns": [_high_vuln()]}],
    )
    exceptions = _write_exceptions(
        tmp_path,
        "exceptions.json",
        [
            {
                "id": "GHSA-aaaa-bbbb-cccc",
                "package": "other",
                "reason": "scoped elsewhere",
                "expires": "2027-12-31",
            }
        ],
    )
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    assert code == 1


@pytest.mark.parametrize(
    "entry",
    [
        {"reason": "missing id", "expires": "2027-12-31"},
        {"id": "GHSA-aaaa-bbbb-cccc", "expires": "2027-12-31"},
        {"id": "GHSA-aaaa-bbbb-cccc", "reason": "bad date", "expires": "31/12/2027"},
        {"id": "GHSA-aaaa-bbbb-cccc", "reason": "impossible date", "expires": "2027-02-30"},
        {"id": "GHSA-aaaa-bbbb-cccc", "reason": "missing expiry"},
    ],
)
def test_invalid_exception_entries_fail_closed(tmp_path: Path, entry: dict[str, Any]) -> None:
    input_path = _write_input(
        tmp_path, "input.json", [{"name": "demo", "version": "1.0.0", "vulns": []}]
    )
    exceptions = _write_exceptions(tmp_path, "exceptions.json", [entry])
    out = tmp_path / "report.md"
    code = audit_mod.main(
        [
            "--input",
            str(input_path),
            "--exceptions",
            str(exceptions),
            "--out",
            str(out),
            "--today",
            "2027-01-01",
        ]
    )
    report = out.read_text(encoding="utf-8")
    assert code == 2
    assert "Result: FAIL" in report
    assert "## Errors" in report


def test_missing_or_corrupt_exception_file_fails_closed(tmp_path: Path) -> None:
    input_path = _write_input(
        tmp_path, "input.json", [{"name": "demo", "version": "1.0.0", "vulns": []}]
    )
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    for exceptions in (tmp_path / "missing.json", corrupt):
        code = audit_mod.main(
            [
                "--input",
                str(input_path),
                "--exceptions",
                str(exceptions),
                "--today",
                "2027-01-01",
            ]
        )
        assert code == 2


def test_audit_function_deduplicates_aliases_and_orders_by_severity() -> None:
    packages = [audit_mod.LockedPackage(name="Demo", version="1.0.0")]
    vulns = {
        ("demo", "1.0.0"): [
            _high_vuln("GHSA-aaaa-bbbb-cccc"),
            {
                "id": "PYSEC-2099-1",
                "aliases": ["CVE-2099-0001"],
                "summary": "alias duplicate",
                "database_specific": {"severity": "HIGH"},
            },
            {
                "id": "GHSA-low-0000-0000",
                "summary": "low",
                "database_specific": {"severity": "LOW"},
            },
        ]
    }
    result = audit_mod.audit(
        packages,
        vulns,
        [],
        [],
        today=dt.date(2027, 1, 1),
        audit_level="high",
    )
    assert result.failing is True
    assert [f.advisory_id for f in result.findings] == [
        "GHSA-aaaa-bbbb-cccc",
        "GHSA-low-0000-0000",
    ]


def test_audit_input_errors_fail_closed(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"packages": [{"name": "demo"}]}), encoding="utf-8")
    code = audit_mod.main(
        [
            "--input",
            str(bad),
            "--exceptions",
            str(EXCEPTIONS),
            "--today",
            "2027-01-01",
        ]
    )
    assert code == 2
