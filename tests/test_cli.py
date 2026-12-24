"""Tests for the Phase 8 command-line interface."""

from __future__ import annotations

import json
import re
from hashlib import sha256
from pathlib import Path
from shutil import copytree

from typer.testing import CliRunner

from claim_audit_lab.cli import app
from claim_audit_lab.contracts.bundle_loader import load_bundle
from claim_audit_lab.contracts.serialization import reseal_bundle
from claim_audit_lab.models import AuditReport

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = PROJECT_ROOT / "examples"
FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
CB_FIXTURE_BUNDLE = FIXTURE_ROOT / "cb" / "evidence-bundle-minimal"
SLICE_MARKDOWN = EXAMPLES_ROOT / "reports" / "ai-research-note.slice.md"
FORBIDDEN_CAPABILITY_PATTERNS = (
    r"\bfact checked\b",
    r"\bverified\b",
    r"\bproven\b",
    r"\btrue\b",
    r"\bfalse\b",
)

runner = CliRunner()


def test_help_lists_audit_and_demo_subcommands() -> None:
    """Root help exposes both public CLI commands."""
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "audit" in result.output
    assert "audit-bundle" in result.output
    assert "demo" in result.output


def test_command_help_documents_options() -> None:
    """Subcommand help documents the planned input and output options."""
    audit_result = runner.invoke(app, ["audit", "--help"])
    audit_bundle_result = runner.invoke(app, ["audit-bundle", "--help"])
    demo_result = runner.invoke(app, ["demo", "--help"])

    assert audit_result.exit_code == 0
    assert "--evidence" in audit_result.output
    assert "--out" in audit_result.output
    assert "--json-out" in audit_result.output
    assert "--engine" in audit_result.output
    assert "v1-retrieve-entail" in audit_result.output
    assert audit_bundle_result.exit_code == 0
    assert "--out-dir" in audit_bundle_result.output
    assert "--audit-run-id" in audit_bundle_result.output
    assert "--audited-at" in audit_bundle_result.output
    assert demo_result.exit_code == 0
    assert "--out-dir" in demo_result.output
    assert "--engine" in demo_result.output
    assert "v1-retrieve-entail" in demo_result.output


def test_audit_writes_markdown_and_json(tmp_path: Path) -> None:
    """Happy-path CLI runs write both report formats."""
    markdown_out = tmp_path / "reports" / "audit.md"
    json_out = tmp_path / "reports" / "audit.json"

    result = _run_ai_research_audit(markdown_out, json_out)

    assert result.exit_code == 0
    assert "Wrote Markdown report" in result.stdout
    assert "Wrote JSON report" in result.stdout
    markdown = markdown_out.read_text(encoding="utf-8")
    assert "## Executive summary" in markdown
    assert "## Claim register" in markdown
    parsed = AuditReport.model_validate(json.loads(json_out.read_text(encoding="utf-8")))
    assert parsed.summary.total_claims == 4


def test_audit_markdown_only_when_json_out_omitted(tmp_path: Path) -> None:
    """Omitting --json-out writes only the requested Markdown report."""
    markdown_out = tmp_path / "audit.md"
    stray_json = tmp_path / "audit.json"

    result = _run_ai_research_audit(markdown_out)

    assert result.exit_code == 0
    assert markdown_out.exists()
    assert not stray_json.exists()
    assert "Wrote JSON report" not in result.stdout


def test_audit_creates_missing_output_directories(tmp_path: Path) -> None:
    """Output parents are created for public CLI runs."""
    markdown_out = tmp_path / "nested" / "reports" / "audit.md"

    result = _run_ai_research_audit(markdown_out)

    assert result.exit_code == 0
    assert markdown_out.exists()


def test_audit_missing_draft_file_exits_nonzero(tmp_path: Path) -> None:
    """Missing draft paths are input failures, not audit findings."""
    result = runner.invoke(
        app,
        [
            "audit",
            str(tmp_path / "missing.md"),
            "--evidence",
            str(EXAMPLES_ROOT / "evidence" / "ai-research-evidence.yml"),
            "--out",
            str(tmp_path / "audit.md"),
        ],
    )

    assert result.exit_code == 1
    assert "missing.md" in _error_output(result)
    assert "File does not exist" in _error_output(result)


def test_audit_missing_evidence_file_exits_nonzero(tmp_path: Path) -> None:
    """Missing evidence paths fail clearly and nonzero."""
    result = runner.invoke(
        app,
        [
            "audit",
            str(EXAMPLES_ROOT / "drafts" / "ai-research-note.md"),
            "--evidence",
            str(tmp_path / "missing.yml"),
            "--out",
            str(tmp_path / "audit.md"),
        ],
    )

    assert result.exit_code == 1
    assert "missing.yml" in _error_output(result)
    assert "File does not exist" in _error_output(result)


def test_audit_unsupported_draft_type_exits_nonzero(tmp_path: Path) -> None:
    """Unsupported draft suffixes fail before parsing."""
    unsupported_draft = tmp_path / "draft.pdf"
    unsupported_draft.write_text("placeholder", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "audit",
            str(unsupported_draft),
            "--evidence",
            str(EXAMPLES_ROOT / "evidence" / "ai-research-evidence.yml"),
            "--out",
            str(tmp_path / "audit.md"),
        ],
    )

    assert result.exit_code == 1
    assert "draft.pdf" in _error_output(result)
    assert "Unsupported draft file type" in _error_output(result)


def test_audit_malformed_yaml_evidence_exits_nonzero(tmp_path: Path) -> None:
    """Malformed evidence bundles are clear CLI input failures."""
    result = runner.invoke(
        app,
        [
            "audit",
            str(EXAMPLES_ROOT / "drafts" / "ai-research-note.md"),
            "--evidence",
            str(FIXTURE_ROOT / "evidence" / "malformed-evidence.yml"),
            "--out",
            str(tmp_path / "audit.md"),
        ],
    )

    assert result.exit_code == 1
    assert "malformed-evidence.yml" in _error_output(result)
    assert "Could not parse YAML" in _error_output(result)


def test_audit_invalid_evidence_schema_exits_nonzero(tmp_path: Path) -> None:
    """Evidence validation failures remain loader errors in the CLI."""
    result = runner.invoke(
        app,
        [
            "audit",
            str(EXAMPLES_ROOT / "drafts" / "ai-research-note.md"),
            "--evidence",
            str(FIXTURE_ROOT / "evidence" / "missing-required-field.yml"),
            "--out",
            str(tmp_path / "audit.md"),
        ],
    )

    assert result.exit_code == 1
    assert "missing-required-field.yml" in _error_output(result)
    assert "Validation failed for evidence bundle" in _error_output(result)


def test_audit_high_risk_findings_exit_success(tmp_path: Path) -> None:
    """High-risk findings are completed audit results, not process failures."""
    result = _run_ai_research_audit(tmp_path / "audit.md")

    assert result.exit_code == 0
    assert re.search(r"\b[1-9]\d* high-risk\b", result.stdout)


def test_audit_bundle_writes_audited_copy_and_summary(tmp_path: Path) -> None:
    """The C-B CLI path audits extracted claims and writes a reloadable copy."""
    bundle_dir = _copy_cb_fixture(tmp_path)
    out_dir = tmp_path / "cb-output"

    result = runner.invoke(app, ["audit-bundle", str(bundle_dir), "--out-dir", str(out_dir)])

    audited_bundle = out_dir / f"{bundle_dir.name}-audited"
    report_path = out_dir / f"{bundle_dir.name}-audit-report.md"
    assert result.exit_code == 0
    assert audited_bundle.exists()
    assert report_path.exists()
    assert "1 claims audited (engine v0.2-lexical)" in result.stdout
    assert "0 retrieval seeds skipped" in result.stdout
    assert f"Wrote audited C-B bundle: {audited_bundle}" in result.stdout
    assert f"Wrote Markdown report: {report_path}" in result.stdout

    original = load_bundle(bundle_dir, deviations_dir=tmp_path / "original-deviations")
    reloaded = load_bundle(audited_bundle, deviations_dir=tmp_path / "audited-deviations")
    assert original.claims[0].audit.audit_run_id is None
    assert reloaded.claims[0].audit.audit_run_id is not None
    assert reloaded.claims[0].audit.audit_support_verdict == "supported"


def test_audit_bundle_reports_required_sign_off_without_changing_verdicts(tmp_path: Path) -> None:
    """Bundler sets this flag when it exports a needs-review passage."""
    bundle_dir = _copy_cb_fixture(tmp_path)
    outputs, verdicts = [], []
    for required in ("false", "true"):
        manifest = bundle_dir / "bundle_manifest.yaml"
        flag = "reviewer_sign_off:\n  required: "
        text = manifest.read_text(encoding="utf-8")
        assert text.count(flag + "false") == 1
        manifest.write_text(text.replace(flag + "false", flag + required), encoding="utf-8")
        reseal_bundle(bundle_dir)
        out_dir = tmp_path / required
        result = runner.invoke(app, ["audit-bundle", str(bundle_dir), "--out-dir", str(out_dir)])
        assert result.exit_code == 0
        outputs.append(result.output)
        audited = load_bundle(out_dir / f"{bundle_dir.name}-audited", deviations_dir=tmp_path / "d")
        verdicts.append([(c.claim_id, c.audit.audit_support_verdict) for c in audited.claims])

    assert "sign-off" not in outputs[0]
    assert "This bundle still needs reviewer sign-off." in outputs[1]
    assert verdicts[0] == verdicts[1]


def test_audit_bundle_does_not_ask_for_sign_off_once_signed(tmp_path: Path) -> None:
    """A signed bundle can still say that sign-off is required."""
    bundle_dir = _copy_cb_fixture(tmp_path)
    manifest = bundle_dir / "bundle_manifest.yaml"
    unsigned = "reviewer_sign_off:\n  required: false\n  signed_by: null\n"
    signed = "reviewer_sign_off:\n  required: true\n  signed_by: Example Reviewer\n"
    text = manifest.read_text(encoding="utf-8")
    assert text.count(unsigned) == 1
    manifest.write_text(text.replace(unsigned, signed), encoding="utf-8")
    reseal_bundle(bundle_dir)

    out_dir = tmp_path / "out"
    result = runner.invoke(app, ["audit-bundle", str(bundle_dir), "--out-dir", str(out_dir)])

    assert result.exit_code == 0
    assert "sign-off" not in result.output


def test_audit_bundle_requires_reproducibility_options_together(tmp_path: Path) -> None:
    bundle_dir = _copy_cb_fixture(tmp_path)

    result = runner.invoke(
        app,
        [
            "audit-bundle",
            str(bundle_dir),
            "--out-dir",
            str(tmp_path / "cb-output"),
            "--audit-run-id",
            "cal-run-pinned",
        ],
    )

    assert result.exit_code == 2
    assert "--audit-run-id and --audited-at must be supplied together" in _error_output(result)


def test_audit_bundle_is_byte_identical_with_pinned_run_metadata(tmp_path: Path) -> None:
    bundle_dir = _copy_cb_fixture(tmp_path)
    audit_run_id = "cal-run-pinned"
    audited_at = "2026-06-12T18:00:00Z"
    output_roots = [tmp_path / "first", tmp_path / "second"]

    for out_dir in output_roots:
        result = runner.invoke(
            app,
            [
                "audit-bundle",
                str(bundle_dir),
                "--out-dir",
                str(out_dir),
                "--audit-run-id",
                audit_run_id,
                "--audited-at",
                audited_at,
            ],
        )
        assert result.exit_code == 0

    first = output_roots[0] / f"{bundle_dir.name}-audited"
    second = output_roots[1] / f"{bundle_dir.name}-audited"
    assert _tree_snapshot(first) == _tree_snapshot(second)


def test_audit_bundle_intake_failure_exits_nonzero_and_writes_deviation(
    tmp_path: Path,
) -> None:
    """C-B intake failures are process failures and leave a typed deviation record."""
    bundle_dir = _copy_cb_fixture(tmp_path)
    (bundle_dir / "CONTRACT_VERSION").unlink()
    out_dir = tmp_path / "cb-output"

    result = runner.invoke(app, ["audit-bundle", str(bundle_dir), "--out-dir", str(out_dir)])

    assert result.exit_code == 1
    assert "C-B intake failed" in _error_output(result)
    deviations = sorted((out_dir / "deviations").glob("*.yaml"))
    assert len(deviations) == 1
    assert "missing_required_field" in deviations[0].read_text(encoding="utf-8")
    assert not (out_dir / f"{bundle_dir.name}-audited").exists()


def test_demo_writes_reports_to_requested_dir(tmp_path: Path) -> None:
    """The demo subcommand gives reviewers a one-command report path."""
    result = runner.invoke(app, ["demo", "--out-dir", str(tmp_path), "--engine", "v0.2-lexical"])

    markdown_out = tmp_path / "ai-research-note.cli.md"
    json_out = tmp_path / "ai-research-note.cli.json"
    assert result.exit_code == 0
    assert markdown_out.exists()
    assert json_out.exists()
    assert "## Executive summary" in markdown_out.read_text(encoding="utf-8")
    parsed = AuditReport.model_validate(json.loads(json_out.read_text(encoding="utf-8")))
    assert parsed.summary.total_claims == 4


def test_demo_does_not_overwrite_checked_in_fixtures(tmp_path: Path) -> None:
    """Demo output stays away from tracked slice fixtures."""
    before = SLICE_MARKDOWN.read_text(encoding="utf-8")

    result = runner.invoke(app, ["demo", "--out-dir", str(tmp_path), "--engine", "v0.2-lexical"])

    assert result.exit_code == 0
    assert SLICE_MARKDOWN.read_text(encoding="utf-8") == before


def test_cli_does_not_emit_forbidden_capability_language(tmp_path: Path) -> None:
    """CLI summaries preserve supplied-evidence boundary language."""
    result = _run_ai_research_audit(tmp_path / "audit.md")

    assert result.exit_code == 0
    _assert_no_forbidden_capability_language(result.stdout)


def _run_ai_research_audit(
    markdown_out: Path,
    json_out: Path | None = None,
    *,
    engine: str | None = "v0.2-lexical",
):
    args = [
        "audit",
        str(EXAMPLES_ROOT / "drafts" / "ai-research-note.md"),
        "--evidence",
        str(EXAMPLES_ROOT / "evidence" / "ai-research-evidence.yml"),
        "--out",
        str(markdown_out),
    ]
    if json_out is not None:
        args.extend(["--json-out", str(json_out)])
    if engine is not None:
        args.extend(["--engine", engine])
    return runner.invoke(app, args)


def _copy_cb_fixture(tmp_path: Path) -> Path:
    destination = tmp_path / "evidence-bundle-minimal"
    copytree(CB_FIXTURE_BUNDLE, destination)
    return destination


def _tree_snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _assert_no_forbidden_capability_language(text: str) -> None:
    lowered = text.lower()
    for pattern in FORBIDDEN_CAPABILITY_PATTERNS:
        assert re.search(pattern, lowered) is None


def _error_output(result) -> str:
    return getattr(result, "stderr", "") or result.output


def test_audit_default_engine_is_v1_retrieve_entail(tmp_path: Path) -> None:
    """Ordinary audit (no --engine) writes the v1 engine id from the real CLI path."""
    markdown_out = tmp_path / "audit.md"
    json_out = tmp_path / "audit.json"

    result = _run_ai_research_audit(markdown_out, json_out, engine=None)

    assert result.exit_code == 0, result.output
    markdown = markdown_out.read_text(encoding="utf-8")
    assert "v1-retrieve-entail" in markdown
    assert "cal-rules-v1.13.0" in markdown
    assert "## Known limits" in markdown
    assert "Not a tagged v1.0.0" in markdown
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["engine"] == "v1-retrieve-entail"
    assert payload["rules_version"] == "cal-rules-v1.13.0"
    assert payload["traces"]
    assert "v1-retrieve-entail" in result.stdout


def test_demo_default_engine_is_v1_retrieve_entail(tmp_path: Path) -> None:
    """Ordinary demo (no --engine) writes the v1 engine id from the real CLI path."""
    result = runner.invoke(app, ["demo", "--out-dir", str(tmp_path)])

    markdown_out = tmp_path / "ai-research-note.cli.md"
    json_out = tmp_path / "ai-research-note.cli.json"
    assert result.exit_code == 0, result.output
    markdown = markdown_out.read_text(encoding="utf-8")
    assert "v1-retrieve-entail" in markdown
    assert "cal-rules-v1.13.0" in markdown
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["engine"] == "v1-retrieve-entail"
    assert payload["rules_version"] == "cal-rules-v1.13.0"
    assert payload["traces"]
    assert "v1-retrieve-entail" in result.stdout


def test_audit_bundle_without_v1_opt_in_stays_lexical(tmp_path: Path) -> None:
    """audit-bundle still follows the sealed bundle pipeline (v0.2-lexical by default)."""
    bundle_dir = _copy_cb_fixture(tmp_path)
    out_dir = tmp_path / "cb-output"

    result = runner.invoke(app, ["audit-bundle", str(bundle_dir), "--out-dir", str(out_dir)])

    assert result.exit_code == 0, result.output
    assert "v0.2-lexical" in result.stdout
    assert "v1-retrieve-entail" not in result.stdout
    report = (out_dir / f"{bundle_dir.name}-audit-report.md").read_text(encoding="utf-8")
    assert "## Executive summary" in report


def test_unknown_engine_exits_before_audit(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "audit",
            str(EXAMPLES_ROOT / "drafts" / "ai-research-note.md"),
            "--evidence",
            str(EXAMPLES_ROOT / "evidence" / "ai-research-evidence.yml"),
            "--out",
            str(tmp_path / "audit.md"),
            "--engine",
            "not-an-engine",
        ],
    )

    assert result.exit_code == 2
    assert "v1-retrieve-entail" in _error_output(result)
    assert not (tmp_path / "audit.md").exists()
