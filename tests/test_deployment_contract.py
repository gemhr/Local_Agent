"""Stage 3 WP1-B — Windows Deployment / Client Proxy Contract Tests.

覆盖：
1. Client HTTP Proxy Governance（`LOCAL_AGENT_CLIENT_TRUST_ENV` strict bool）。
2. Transport Scope 分离（Client vs Remote 完全独立）。
3. Windows Deployment Contract（single-process / packaging / secret safety /
   deployment docs 核心事实）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from core.settings import (
    SETTINGS_PARSE_ERROR,
    EnvironmentProfile,
    Settings,
    SettingsValidationError,
)

ROOT = Path(__file__).resolve().parents[1]
_CLIENT_TRUST_ENV = "LOCAL_AGENT_CLIENT_TRUST_ENV"
_REMOTE_TRUST_ENV = "LOCAL_AGENT_REMOTE_TRUST_ENV"


def _load(monkeypatch, **env) -> Settings:
    """加载 Settings；默认清理会影响本测试的 env，保持其他值由 Settings 默认决定。"""
    for key in (
        _CLIENT_TRUST_ENV,
        _REMOTE_TRUST_ENV,
        "LOCAL_AGENT_ENVIRONMENT_PROFILE",
        "LOCAL_AGENT_ENVIRONMENT_ID",
        "LOCAL_AGENT_REMOTE_API_BASE_URL",
        "LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    # PRODUCTION 必须显式 environment_id；仅在最终 profile 为 PRODUCTION 且
    # 未由调用方提供时补测试占位。本测试不调用 SERVER role validation，
    # 因此不要求 remote endpoint。
    effective_profile = EnvironmentProfile.parse(
        env.get("LOCAL_AGENT_ENVIRONMENT_PROFILE")
    )
    if effective_profile is EnvironmentProfile.PRODUCTION and "LOCAL_AGENT_ENVIRONMENT_ID" not in env:
        monkeypatch.setenv("LOCAL_AGENT_ENVIRONMENT_ID", "prod-test-placeholder")
    if (
        effective_profile is EnvironmentProfile.PRODUCTION
        and "LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS" not in env
    ):
        monkeypatch.setenv(
            "LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS", str(ROOT.resolve())
        )
    return Settings.load()


# ---------------------------------------------------------------------------
# Client HTTP Proxy Governance — defaults
# ---------------------------------------------------------------------------


def test_client_trust_env_defaults_to_true_when_absent(monkeypatch) -> None:
    settings = _load(monkeypatch)
    assert settings.client_trust_env is True


@pytest.mark.parametrize("profile", ["LOCAL", "TEST", "PRODUCTION"])
def test_client_trust_env_default_true_in_all_profiles(monkeypatch, profile) -> None:
    settings = _load(
        monkeypatch,
        LOCAL_AGENT_ENVIRONMENT_PROFILE=profile,
        LOCAL_AGENT_CLIENT_TRUST_ENV=None,
        LOCAL_AGENT_ENVIRONMENT_ID="prod-id" if profile == "PRODUCTION" else None,
    )
    assert settings.client_trust_env is True


# ---------------------------------------------------------------------------
# Client HTTP Proxy Governance — explicit values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        ("0", False),
        ("true", True),
        ("false", False),
        ("TRUE", True),
        ("FALSE", False),
        (" 1 ", True),
        (" 0 ", False),
    ],
)
def test_client_trust_env_explicit_bool(monkeypatch, raw, expected) -> None:
    settings = _load(monkeypatch, **{_CLIENT_TRUST_ENV: raw})
    assert settings.client_trust_env is expected


@pytest.mark.parametrize("raw", ["tru", "yes", "on", "None", ""])
def test_client_trust_env_invalid_fails_closed(monkeypatch, raw) -> None:
    with pytest.raises(SettingsValidationError) as exc_info:
        _load(monkeypatch, **{_CLIENT_TRUST_ENV: raw})
    assert exc_info.value.safe_error_code == SETTINGS_PARSE_ERROR
    assert exc_info.value.field == _CLIENT_TRUST_ENV


# ---------------------------------------------------------------------------
# Transport Scope Separation
# ---------------------------------------------------------------------------


def test_client_trust_env_does_not_change_remote_trust_env(monkeypatch) -> None:
    settings = _load(
        monkeypatch,
        **{
            _CLIENT_TRUST_ENV: "0",
            _REMOTE_TRUST_ENV: None,
            "LOCAL_AGENT_ENVIRONMENT_PROFILE": "LOCAL",
        },
    )
    assert settings.client_trust_env is False
    # LOCAL profile 的 remote_trust_env profile 默认仍是 True，不受 client 修改影响。
    assert settings.remote_trust_env is True


def test_remote_trust_env_does_not_change_client_trust_env(monkeypatch) -> None:
    settings = _load(
        monkeypatch,
        **{
            _REMOTE_TRUST_ENV: "0",
            _CLIENT_TRUST_ENV: None,
            "LOCAL_AGENT_ENVIRONMENT_PROFILE": "LOCAL",
        },
    )
    assert settings.remote_trust_env is False
    assert settings.client_trust_env is True


# ---------------------------------------------------------------------------
# Windows Deployment Contract — single process
# ---------------------------------------------------------------------------


def test_server_entry_has_no_workers_argument() -> None:
    """正式 server 入口 `uv run python server.py`；`server.py.__main__` 不得传
    uvicorn `workers=` 参数。"""
    server_source = (ROOT / "server.py").read_text(encoding="utf-8")
    assert "uvicorn.run(" in server_source
    # 找到 `uvicorn.run(` 调用片段并检查其参数列表。
    uvicorn_call_start = server_source.index("uvicorn.run(")
    # 截取从调用起点到该行末尾（调用通常为单行：uvicorn.run(app, host=..., port=...)）。
    line_start = server_source.rfind("\n", 0, uvicorn_call_start) + 1
    line_end = server_source.find("\n", uvicorn_call_start)
    if line_end == -1:
        line_end = len(server_source)
    call_source = server_source[line_start:line_end]
    assert "uvicorn.run(" in call_source
    # 禁止 uvicorn 的 `--workers` 或 `workers=` 参数。
    assert "--workers" not in call_source
    assert "workers=" not in call_source


def test_deployment_docs_never_list_multi_worker_as_supported() -> None:
    """Deployment docs 只能出现"不支持"说明；不得把 multi-worker 写成受支持
    启动方式。"""
    for doc_rel in (
        "docs/runtime/runtime_deployment_runbook.md",
        "docs/runtime/runtime_operations_runbook.md",
        "docs/runtime/runtime_capability_matrix.md",
    ):
        text = (ROOT / doc_rel).read_text(encoding="utf-8")
        # 合法的不支持说明：NOT_IMPLEMENTED / 禁止 / 不提供 / multi-process Runtime。
        assert "workers" not in text or "NOT_IMPLEMENTED" in text or "禁止" in text, doc_rel
        assert "gunicorn" not in text or "禁止" in text or "NOT_IMPLEMENTED" in text, doc_rel


def test_deployment_runbook_declares_single_active_api_contract() -> None:
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "API Runtime 固定单 active replica" in text
    assert "uv run python server.py" in text
    assert "Windows Native" in text


# ---------------------------------------------------------------------------
# Packaging 锁定
# ---------------------------------------------------------------------------


def test_packaging_files_exist() -> None:
    assert (ROOT / "pyproject.toml").exists()
    assert (ROOT / "uv.lock").exists()


# ---------------------------------------------------------------------------
# Secret Safety（optional artifacts）
# ---------------------------------------------------------------------------


_SECRET_PATTERNS = (
    re.compile(r"(?i)sk-[a-zA-Z0-9]{16,}"),
    re.compile(r"(?i)api[_-]?key\s*=\s*[^\s<>\n]{6,}"),
    re.compile(r"(?i)cookie\s*=\s*[^\s<>\n]{6,}"),
)


def _assert_no_secret_literal(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for pattern in _SECRET_PATTERNS:
        matches = pattern.findall(text)
        # 允许出现 `<secret-store-reference>` 这类 safe placeholder。
        safe = [
            m for m in matches if "<secret" not in m.lower() and "<configured" not in m.lower()
        ]
        assert not safe, f"potential secret literal in {path}: {safe}"


def test_env_example_has_no_secret_literal() -> None:
    path = ROOT / ".env.example"
    if not path.exists():
        pytest.skip("NOT_ADDED_BY_DESIGN: .env.example 可选，未新增")
    _assert_no_secret_literal(path)


def test_start_server_ps1_has_no_secret_literal() -> None:
    path = ROOT / "scripts" / "start_server.ps1"
    if not path.exists():
        pytest.skip("NOT_ADDED_BY_DESIGN: start_server.ps1 可选，未新增")
    _assert_no_secret_literal(path)
    text = path.read_text(encoding="utf-8")
    # 不得在脚本中写死 remote api key / wiki cookie。
    assert "LOCAL_AGENT_REMOTE_API_KEY=" not in text
    assert "LOCAL_AGENT_WIKI_COOKIE=" not in text


# ---------------------------------------------------------------------------
# Deployment Documentation 核心事实
# ---------------------------------------------------------------------------


def test_deployment_docs_core_facts_present() -> None:
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    for required in (
        "Windows Native",
        "API Runtime 固定单 active replica",
        "Docker Compose",
        "Kubernetes",
        "persistent",
        "fully_closed",
        "backup",
        "MUST_BACKUP",
    ):
        assert required in text, f"deployment runbook missing fact: {required}"


# ---------------------------------------------------------------------------
# WP1-C Health / Readiness / Startup handshake 合同 guard
# ---------------------------------------------------------------------------


def test_deployment_runbook_documents_stage6_deployment_targets() -> None:
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "Windows Native" in text
    assert "Docker Compose" in text and "SUPPORTED" in text
    assert "Kubernetes" in text and "SUPPORTED" in text
    assert "API multi-worker / multi-replica Runtime" in text and "NOT_SUPPORTED" in text


# ---------------------------------------------------------------------------
# WP1-D Persistence / Migration / Backup / Restore documentation guards
# ---------------------------------------------------------------------------


def test_deployment_runbook_locks_manual_stopped_server_backup() -> None:
    """Deployment Runbook 必须把 backup 锁为 manual stopped-server；live raw
    copy unsupported；PostgreSQL backup unit；MUST_BACKUP set 必须出现。"""
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "manual stopped-server" in text
    assert "live raw copy" in text and "unsupported" in text
    assert "MUST_BACKUP" in text
    assert "PostgreSQL database" in text
    assert "automatic backup" in text and "NOT_IMPLEMENTED" in text


def test_deployment_runbook_locks_restore_validation() -> None:
    """Restore 必须锁为 stopped-server set replacement + explicit full preflight。"""
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "files copied != restore validated" in text
    assert "full preflight" in text
    assert "automatic restore" in text and "NOT_IMPLEMENTED" in text


def test_deployment_runbook_locks_forward_only_rollback_truth() -> None:
    """Rollback 必须区分 code/artifact vs persistent-data；binary-only rollback
    NOT ASSUMED；无 downgrade。"""
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "old binary compatibility NOT ASSUMED" in text
    assert "binary-only rollback UNSAFE" in text or "binary-only rollback" in text
    assert "downgrade migration" in text and "NOT_IMPLEMENTED" in text
    assert "automatic deployment rollback" in text and "NOT_IMPLEMENTED" in text


def test_deployment_runbook_no_longer_defers_migration_to_wp1_d() -> None:
    """WP1-D 实现后不得再保留 `DEFER TO WP1-D` 的 migration/backup 声明。"""
    text = (ROOT / "docs/runtime/runtime_deployment_runbook.md").read_text(encoding="utf-8")
    assert "DEFER TO WP1-D" not in text


def test_capability_matrix_wp1_d_statuses() -> None:
    """Capability Matrix 必须把 preflight/migration/marker 标为 SUPPORTED，
    automatic backup/restore/rollback/downgrade/online 标为 NOT_IMPLEMENTED，
    Chroma internal schema migration 标为 NOT_LOCAL_SCHEMA_OWNER。"""
    text = (ROOT / "docs/runtime/runtime_capability_matrix.md").read_text(encoding="utf-8")
    for capability in (
        "Persistence schema readiness",
        "Explicit PostgreSQL migration",
        "Memory PostgreSQL schema",
        "Journal PostgreSQL migration",
        "Checkpoint PostgreSQL migration",
        "Chroma compatibility marker",
    ):
        assert capability in text and "SUPPORTED" in text
    for capability in (
        "Automatic backup",
        "Automatic restore",
        "Automatic deployment rollback",
        "Downgrade migration",
        "Online backup",
    ):
        assert capability in text and "NOT_IMPLEMENTED" in text
    assert "Chroma internal schema migration" in text
    assert "NOT_LOCAL_SCHEMA_OWNER" in text


def test_error_catalog_wp1_d_safe_codes() -> None:
    """Error Catalog 必须含三个新增 safe persistence code。"""
    text = (ROOT / "docs/runtime/runtime_error_code_catalog.md").read_text(encoding="utf-8")
    for code in (
        "PERSISTENCE_SCHEMA_UNSUPPORTED",
        "PERSISTENCE_PREFLIGHT_FAILED",
        "PERSISTENCE_MIGRATION_FAILED",
    ):
        assert code in text


def test_architecture_doc_locks_migration_vs_recovery() -> None:
    """Architecture 文档必须显式 Deployment Migration != Runtime Recovery
    Validation，并锁 forward-only / no downgrade。"""
    text = (ROOT / "docs/runtime/runtime_architecture_v1.md").read_text(encoding="utf-8")
    assert "Deployment Migration != Runtime Recovery Validation" in text
    assert "NOT_IMPLEMENTED" in text and "downgrade" in text
    assert "PERSISTENCE_SCHEMA_UNSUPPORTED" in text


def test_operations_runbook_has_actionable_backup_restore_rollback() -> None:
    """Operations Runbook 必须给 Operator 可执行的 upgrade/backup/restore/
    rollback 流程，并锁 forward-only。"""
    text = (ROOT / "docs/runtime/runtime_operations_runbook.md").read_text(encoding="utf-8")
    for section in (
        "## Backup Runbook",
        "## Restore Runbook",
        "## Rollback Runbook",
        "## Migration vs Recovery",
    ):
        assert section in text
    assert "old binary compatibility NOT ASSUMED" in text
    assert "binary-only rollback" in text and "UNSAFE" in text
    assert "migrate --backup-confirmed" in text
