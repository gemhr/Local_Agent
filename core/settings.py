#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""项目统一配置模块。

单一 Application Configuration Owner。所有环境变量读取与 precedence 计算
只发生在本模块；server/client/scripts 各自进程启动时调用一次
``Settings.load()``，运行中不 reload。解析严格性不随 Environment Profile
改变：相同显式文本在三个 Profile 中要么得到相同 typed value，要么得到
相同的 ``SettingsValidationError`` 失败。
"""

import importlib.metadata
import ipaddress
import json
import math
import ntpath
import os
import re
import tomllib
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import urlsplit



SETTINGS_PARSE_ERROR = "SETTINGS_PARSE_ERROR"
SETTINGS_VALIDATION_ERROR = "SETTINGS_VALIDATION_ERROR"
SETTINGS_SECURITY_POLICY_ERROR = "SETTINGS_SECURITY_POLICY_ERROR"
STARTUP_CONFIGURATION_ERROR = "STARTUP_CONFIGURATION_ERROR"

SERVER_ROLE = "SERVER"
CLIENT_ROLE = "CLIENT"
SCRIPT_ROLE = "SCRIPT"
ALLOWED_ROLES = frozenset({SERVER_ROLE, CLIENT_ROLE, SCRIPT_ROLE})

_MODEL_PROFILE_NAMES = frozenset({"fast", "balanced", "deep"})
_VALID_BACKENDS = frozenset({"local", "remote", "hybrid", "scripted"})

# 安全低基数 identifier：不能是 URL、路径或自由文本。
ENVIRONMENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SERVICE_VERSION_PATTERN = re.compile(r"^[0-9]+(?:\.[0-9]+){0,3}(?:[-+][0-9A-Za-z._-]+)?$")

_PROFILE_VERIFY_TLS_DEFAULT = {
    "LOCAL": False,
    "TEST": True,
    "PRODUCTION": True,
}
_PROFILE_TRUST_ENV_DEFAULT = {
    "LOCAL": True,
    "TEST": False,
    "PRODUCTION": False,
}
_PROFILE_KB_REQUIRED_DEFAULT = {
    "LOCAL": False,
    "TEST": False,
    "PRODUCTION": True,
}
_PROFILE_ENVIRONMENT_ID_DEFAULT = {
    "LOCAL": "local",
    "TEST": "test",
    "PRODUCTION": None,
}

# WP4-C：AgentEvalOps transport 收口余量（code-owned，不可配置）。
# 启动不变量：total deadline + margin < RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS，
# 保证 shutdown 最坏情况下 transport 先于 dispatcher close deadline 返回。
AGENTEVALOPS_TRANSPORT_CLEANUP_MARGIN_SECONDS = 0.5

# WP5 最长 Evaluation 的 worker lease/finalization/rebalance 安全边界。
KAFKA_EVALUATION_TIMEOUT_MAX_SECONDS = 3_600.0
KAFKA_FINALIZATION_MARGIN_SECONDS = 30.0
KAFKA_REBALANCE_MARGIN_SECONDS = 30.0

_DEFAULT_EMBEDDING_MODEL_RELATIVE_PATH = os.path.join(
    "data", "models", "Qwen3-Embedding-0.6B"
)


class SettingsValidationError(ValueError):
    """Safe startup configuration error.

    只保存 allowlist 字段：``safe_error_code``、field/env name 与
    ``reason_code``。绝不保存 raw invalid value、secret、Provider URL 或绝对
    内部路径。保持 ``ValueError`` 子类以兼容既有调用方。
    """

    def __init__(self, safe_error_code: str, field: str, reason_code: str) -> None:
        if not safe_error_code or not field or not reason_code:
            raise ValueError("SettingsValidationError requires safe fields")
        self.safe_error_code = safe_error_code
        self.field = field
        self.reason_code = reason_code
        super().__init__(
            f"{safe_error_code}: field={field} reason={reason_code}"
        )


@dataclass(frozen=True)
class OpenCodeInstanceSettings:
    instance_id: str
    deployment: str
    base_url: str
    workspace: str
    password: str = field(repr=False)
    username: str = "opencode"
    provider_id: str | None = None
    model_id: str | None = None
    agent: str | None = None
    allowed_principals: frozenset[tuple[str, uuid.UUID]] = field(default_factory=frozenset, repr=False)
    use_instance_tool_permissions: bool = False
    repair_repository: str | None = None
    workspace_spaces: frozenset[uuid.UUID] = frozenset()
    company_cloud: bool = False


@dataclass(frozen=True)
class DshInstanceSettings:
    instance_id: str
    image_id: str
    workspace_volume: str
    credential_env: str
    allowed_principals: frozenset[tuple[str, uuid.UUID]] = field(repr=False)
    tenant_id: str = field(init=False)
    workspace_spaces: frozenset[uuid.UUID] = frozenset()
    workspace_daemon_id: str | None = None
    workspace_volume_identity: str | None = None

    def __post_init__(self) -> None:
        tenants = {tenant_id for tenant_id, _ in self.allowed_principals}
        if len(tenants) > 1:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_DSH_INSTANCE", "MULTIPLE_WORKSPACE_TENANTS",
            )
        tenant_id = next(iter(tenants), "")
        if not tenant_id.strip():
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_DSH_INSTANCE", "INVALID_TRUSTED_TARGET",
            )
        object.__setattr__(self, "tenant_id", tenant_id)


def _instance_principals(grants: object, field_name: str) -> frozenset[tuple[str, uuid.UUID]]:
    try:
        if not isinstance(grants, list):
            raise ValueError
        principals = set()
        for grant in grants:
            if (
                not isinstance(grant, dict)
                or grant.keys() != {"tenant_id", "user_id"}
                or any(not isinstance(value, str) or not value.strip() for value in grant.values())
            ):
                raise ValueError
            principals.add((grant["tenant_id"], uuid.UUID(grant["user_id"])))
    except ValueError:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, field_name, "INVALID_ALLOWED_PRINCIPALS") from None
    return frozenset(principals)


def _env_dsh_instance() -> DshInstanceSettings | None:
    name = "LOCAL_AGENT_DSH_INSTANCE"
    raw = os.getenv(name)
    if raw is None:
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        raise SettingsValidationError(SETTINGS_PARSE_ERROR, name, "INVALID_JSON") from None
    fields = {
        "instance_id": ENVIRONMENT_ID_PATTERN,
        "image_id": re.compile(r"sha256:[0-9a-f]{64}"),
        "workspace_volume": re.compile(r"localagent-dsh-[a-z0-9][a-z0-9-]{0,47}"),
        "credential_env": re.compile(r"DEEPSEEK_API_KEY|LOCAL_AGENT_REMOTE_API_KEY"),
    }
    if (
        not isinstance(entry, dict)
        or not fields.keys() | {"allowed_principals"} <= entry.keys()
        or entry.keys() - fields.keys() - {"allowed_principals", "workspace"}
        or any(not isinstance(entry[key], str) or not pattern.fullmatch(entry[key]) for key, pattern in fields.items())
    ):
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_TRUSTED_TARGET")
    grants = _instance_principals(entry["allowed_principals"], name)
    if entry["instance_id"] == "native":
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_TRUSTED_TARGET")
    workspace = entry.get("workspace", {})
    try:
        if "workspace" in entry and (
            not isinstance(workspace, dict) or workspace.keys() != {"spaces", "daemon_id", "volume_identity"}
            or not isinstance(workspace["spaces"], list) or not workspace["spaces"]
            or not re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", workspace["daemon_id"])
        ):
            raise ValueError
        spaces = frozenset(uuid.UUID(value) for value in workspace.get("spaces", ()))
        identity = str(uuid.UUID(workspace["volume_identity"])) if workspace else None
    except (ValueError, TypeError, AttributeError):
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_WORKSPACE_TARGET") from None
    return DshInstanceSettings(
        **{key: entry[key] for key in fields}, allowed_principals=grants, workspace_spaces=spaces,
        workspace_daemon_id=workspace.get("daemon_id"), workspace_volume_identity=identity,
    )


def _env_opencode_instances() -> tuple[OpenCodeInstanceSettings, ...]:
    name = "LOCAL_AGENT_OPENCODE_INSTANCES"
    raw = os.getenv(name)
    if raw is None:
        return ()
    try:
        entries = json.loads(raw)
    except ValueError:
        raise SettingsValidationError(SETTINGS_PARSE_ERROR, name, "INVALID_JSON") from None
    if not isinstance(entries, list):
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "EXPECTED_LIST")

    required = {"instance_id", "deployment", "base_url", "workspace", "password_env"}
    structured = {"allowed_principals", "use_instance_tool_permissions", "repair_repository", "workspace_spaces", "company_cloud"}
    optional = {"username", "provider_id", "model_id", "agent"} | structured
    instances = {}
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not required <= entry.keys() <= required | optional
            or any(
                not isinstance(value, str) or not value.strip()
                for key, value in entry.items() if key not in structured
            )
        ):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_INSTANCE")
        instance_id = entry["instance_id"]
        deployment = entry["deployment"]
        if not ENVIRONMENT_ID_PATTERN.fullmatch(instance_id) or instance_id in instances:
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_OR_DUPLICATE_INSTANCE_ID")
        if deployment not in {"LOCAL", "MANAGED"}:
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_DEPLOYMENT")

        base_url = entry["base_url"]
        try:
            url = urlsplit(base_url)
            port = url.port
            loopback = url.hostname in {"127.0.0.1", "::1"}
        except ValueError:
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_ENDPOINT") from None
        if (
            not url.hostname or port == 0 or url.username is not None
            or url.path not in {"", "/"} or "?" in base_url or "#" in base_url
            or any(character.isspace() or character == "\\" for character in base_url)
            or url.scheme not in {"http", "https"}
            or (deployment == "LOCAL" and not loopback)
            or (url.scheme == "http" and not loopback)
        ):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_ENDPOINT")
        company_cloud = entry.get("company_cloud", False)
        if type(company_cloud) is not bool or (company_cloud and (deployment != "MANAGED" or url.scheme != "https" or loopback)):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_COMPANY_CLOUD_TARGET")

        workspace = entry["workspace"]
        if "\x00" in workspace or not (
            PureWindowsPath(workspace).is_absolute() or PurePosixPath(workspace).is_absolute()
        ):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_WORKSPACE")
        if ("provider_id" in entry) != ("model_id" in entry):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INCOMPLETE_MODEL")
        password_env = entry["password_env"]
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", password_env):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_PASSWORD_REFERENCE")
        password = os.getenv(password_env, "")
        username = entry.get("username", "opencode")
        if not password.strip() or ":" in username:
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_HTTP_CREDENTIALS")
        allowed_principals = _instance_principals(entry.get("allowed_principals", []), name)
        spaces = entry.get("workspace_spaces", [])
        try:
            if not isinstance(spaces, list):
                raise ValueError
            workspace_spaces = frozenset(uuid.UUID(value) for value in spaces)
        except (ValueError, TypeError, AttributeError):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_WORKSPACE_TARGET") from None
        use_instance_tool_permissions = entry.get("use_instance_tool_permissions", False)
        if not isinstance(use_instance_tool_permissions, bool):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_TOOL_PERMISSIONS_MODE")
        repair_repository = entry.get("repair_repository")
        if repair_repository is not None and (
            deployment != "LOCAL" or not use_instance_tool_permissions or not allowed_principals
            or not isinstance(repair_repository, str) or not Path(repair_repository).is_absolute()
        ):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "INVALID_REPAIR_REPOSITORY")
        instances[instance_id] = OpenCodeInstanceSettings(
            instance_id=instance_id, deployment=deployment, base_url=base_url, workspace=workspace,
            password=password, username=username, provider_id=entry.get("provider_id"),
            model_id=entry.get("model_id"), agent=entry.get("agent"),
            allowed_principals=allowed_principals,
            use_instance_tool_permissions=use_instance_tool_permissions,
            repair_repository=repair_repository,
            workspace_spaces=workspace_spaces,
            company_cloud=company_cloud,
        )
    return tuple(instances.values())


class EnvironmentProfile(str, Enum):
    """部署环境 Profile；只管理少量经批准的默认值与安全不变量。"""

    LOCAL = "LOCAL"
    TEST = "TEST"
    PRODUCTION = "PRODUCTION"

    @classmethod
    def parse(cls, value: object) -> "EnvironmentProfile":
        """忽略首尾空白、大小写归一；未知或显式空值 fail closed。"""
        if value is None:
            return cls.LOCAL
        if not isinstance(value, str):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_ENVIRONMENT_PROFILE",
                "not_a_string",
            )
        normalized = value.strip().upper()
        if not normalized:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_ENVIRONMENT_PROFILE",
                "blank_value",
            )
        try:
            return cls(normalized)
        except ValueError:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_ENVIRONMENT_PROFILE",
                "unknown_profile",
            ) from None


class RuntimeProfile(str, Enum):
    """冻结于 Composition Root 的运行用途；不能由请求覆盖。"""

    PRODUCTION = "PRODUCTION"
    EPISODIC_EVALUATION_LAYER1 = "EPISODIC_EVALUATION_LAYER1"

    @classmethod
    def parse(cls, value: object) -> "RuntimeProfile":
        if value is None:
            return cls.PRODUCTION
        if not isinstance(value, str) or not value.strip():
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_RUNTIME_PROFILE", "invalid_profile")
        try:
            return cls(value.strip().upper())
        except ValueError:
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_RUNTIME_PROFILE", "unknown_profile") from None


class RetrievalStrategy(str, Enum):
    """生产检索策略（WP1 冻结：默认 BASELINE，不做隐式选择）。"""

    BASELINE = "BASELINE"
    HYBRID_RRF = "HYBRID_RRF"

    @classmethod
    def parse(cls, value: object) -> "RetrievalStrategy":
        if value is None:
            return cls.BASELINE
        if not isinstance(value, str) or not value.strip():
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_RETRIEVAL_STRATEGY", "invalid_strategy"
            )
        try:
            return cls(value.strip().upper())
        except ValueError:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_RETRIEVAL_STRATEGY", "unknown_strategy"
            ) from None


def _env_strict_bool(name: str, default: bool) -> bool:
    """显式 bool 严格解析：只接受 1/0/true/false，其余显式值 fail closed。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true"}:
        return True
    if normalized in {"0", "false"}:
        return False
    raise SettingsValidationError(SETTINGS_PARSE_ERROR, name, "invalid_boolean")


def _env_strict_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    """显式 int 严格解析 + contract range；非法或越界显式值 fail closed。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        raise SettingsValidationError(SETTINGS_PARSE_ERROR, name, "invalid_integer") from None
    if minimum is not None and value < minimum:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "below_minimum")
    if maximum is not None and value > maximum:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "above_maximum")
    return value


def _env_strict_float(
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    positive: bool = False,
) -> float:
    """显式 float 严格解析；非有限值、越界或非正数显式值 fail closed。"""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        raise SettingsValidationError(SETTINGS_PARSE_ERROR, name, "invalid_number") from None
    if not math.isfinite(value):
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "not_finite")
    if positive and value <= 0:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "must_be_positive")
    if minimum is not None and value < minimum:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "below_minimum")
    if maximum is not None and value > maximum:
        raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, name, "above_maximum")
    return value


def _env_database_url() -> str:
    """PostgreSQL async DSN。

    只接受 ``postgresql+asyncpg``；不做任何 dialect 猜测，也不回退到 SQLite。
    空/未设置返回空串（由 role 校验决定是否为必填）。错误只报告 reason，
    绝不包含 DSN 正文或凭据。
    """
    raw = os.getenv("LOCAL_AGENT_DATABASE_URL")
    if raw is None:
        return ""
    value = raw.strip()
    if not value:
        return ""
    if not value.startswith("postgresql+asyncpg://"):
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "LOCAL_AGENT_DATABASE_URL",
            "requires_postgresql_asyncpg_driver",
        )
    return value


def _env_model_profile() -> str:
    """模型资源预设只管理 fast/balanced/deep；未知或显式空值 fail closed。"""
    raw = os.getenv("LOCAL_AGENT_MODEL_PROFILE")
    if raw is None:
        return "balanced"
    normalized = raw.strip().lower()
    if not normalized or normalized not in _MODEL_PROFILE_NAMES:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "LOCAL_AGENT_MODEL_PROFILE",
            "unknown_profile",
        )
    return normalized


def _env_backend() -> str:
    """LLM backend 严格枚举。scripted 仅可由 evaluation runtime profile 使用。"""
    raw = os.getenv("LOCAL_AGENT_LLM_BACKEND")
    if raw is None:
        return "remote"
    normalized = raw.strip().lower()
    if normalized not in _VALID_BACKENDS:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "LOCAL_AGENT_LLM_BACKEND",
            "unknown_backend",
        )
    return normalized


def _env_environment_id(profile: EnvironmentProfile) -> str:
    """安全低基数 identifier；PRODUCTION 必须显式配置。"""
    default = _PROFILE_ENVIRONMENT_ID_DEFAULT[profile.value]
    raw = os.getenv("LOCAL_AGENT_ENVIRONMENT_ID")
    if raw is None:
        if default is None:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_ENVIRONMENT_ID",
                "required_for_production",
            )
        return default
    normalized = raw.strip()
    if not normalized or ENVIRONMENT_ID_PATTERN.fullmatch(normalized) is None:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "LOCAL_AGENT_ENVIRONMENT_ID",
            "invalid_identifier",
        )
    return normalized


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_project_relative_path(
    value: str, *, project_root: str, env_name: str
) -> str:
    """把部署路径稳定解析到项目根目录，避免依赖进程当前工作目录。"""
    normalized = value.strip()
    if not normalized:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR, env_name, "blank_path"
        )
    path = Path(normalized)
    if not path.is_absolute():
        path = Path(project_root) / path
    return str(path.resolve(strict=False))


def _strip_matching_outer_quotes(value: str, *, env_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        return ""
    starts_quote = stripped[0] in "'\""
    ends_quote = stripped[-1] in "'\""
    if starts_quote or ends_quote:
        if len(stripped) < 2 or stripped[0] != stripped[-1] or not starts_quote:
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR, env_name, "invalid_root_syntax"
            )
        stripped = stripped[1:-1].strip()
    if not stripped or "\x00" in stripped or "'" in stripped or '"' in stripped:
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR, env_name, "invalid_root_syntax"
        )
    return stripped


def _is_platform_local_absolute_path(value: str) -> bool:
    """只接受当前平台的本地绝对路径，不接受网络/设备命名空间。"""

    if "\x00" in value:
        return False
    if os.name == "nt":
        normalized = value.replace("/", "\\")
        if normalized.lower().startswith(("\\\\", "\\?\\", "\\.\\")):
            return False
        drive, tail = ntpath.splitdrive(normalized)
        return bool(
            re.fullmatch(r"[A-Za-z]:", drive)
            and tail.startswith("\\")
            and not tail.startswith("\\\\")
        )
    if os.name == "posix":
        return value.startswith("/") and not value.startswith("//")
    return False


def _tool_allowed_read_roots(
    profile: EnvironmentProfile, project_root: str
) -> tuple[str, ...]:
    env_name = "LOCAL_AGENT_TOOL_ALLOWED_READ_ROOTS"
    raw = os.getenv(env_name)
    if raw is None:
        if profile is EnvironmentProfile.LOCAL:
            values = (project_root,)
        elif profile is EnvironmentProfile.TEST:
            values = ()
        else:
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR,
                env_name,
                "required_for_production",
            )
    elif not raw.strip():
        values = ()
    else:
        segments = raw.split(";")
        if any(not segment.strip() for segment in segments):
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR, env_name, "empty_root_segment"
            )
        values = tuple(
            _strip_matching_outer_quotes(segment, env_name=env_name)
            for segment in segments
        )
    if profile is EnvironmentProfile.PRODUCTION and not values:
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR, env_name, "required_for_production"
        )

    canonical: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not _is_platform_local_absolute_path(value):
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR, env_name, "invalid_local_root"
            )
        try:
            resolved = Path(value).resolve(strict=True)
            is_directory = resolved.is_dir()
        except (OSError, RuntimeError, ValueError):
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR, env_name, "root_unavailable"
            ) from None
        if not is_directory:
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR, env_name, "root_not_directory"
            )
        canonical_value = str(resolved)
        comparison_key = (
            ntpath.normcase(ntpath.normpath(canonical_value))
            if os.name == "nt"
            else canonical_value
        )
        if comparison_key not in seen:
            seen.add(comparison_key)
            canonical.append(canonical_value)
    return tuple(canonical)


def _validate_production_local_api(
    profile: EnvironmentProfile, api_host: str, api_base_url: str
) -> None:
    if profile is not EnvironmentProfile.PRODUCTION:
        return
    try:
        host_ip = ipaddress.ip_address(api_host)
    except ValueError:
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR,
            "LOCAL_AGENT_API_HOST",
            "production_requires_numeric_loopback",
        ) from None
    if not host_ip.is_loopback:
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR,
            "LOCAL_AGENT_API_HOST",
            "production_requires_loopback",
        )
    try:
        parsed = urlsplit(api_base_url)
        base_host = parsed.hostname
        base_ip = ipaddress.ip_address(base_host or "")
        _ = parsed.port
    except (ValueError, TypeError):
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR,
            "LOCAL_AGENT_API_BASE_URL",
            "production_requires_loopback_http_url",
        ) from None
    if (
        parsed.scheme.lower() != "http"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or not base_ip.is_loopback
    ):
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR,
            "LOCAL_AGENT_API_BASE_URL",
            "production_requires_loopback_http_url",
        )


def _validate_agentevalops_base_url(value: str, *, production: bool) -> None:
    """enabled 时 AgentEvalOps base URL 必须是 http/https origin URL。

    PRODUCTION profile 强制 https（与 remote API base URL 同一安全策略）。
    URL 不允许 path/query/fragment/userinfo：exporter 只负责拼接固定兼容路径。
    """
    try:
        parsed = urlsplit(value)
    except (TypeError, ValueError):
        raise SettingsValidationError(
            STARTUP_CONFIGURATION_ERROR,
            "LOCAL_AGENT_AGENTEVALOPS_BASE_URL",
            "invalid_url",
        ) from None
    scheme = parsed.scheme.lower()
    if (
        scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise SettingsValidationError(
            STARTUP_CONFIGURATION_ERROR,
            "LOCAL_AGENT_AGENTEVALOPS_BASE_URL",
            "invalid_url",
        )
    if production and scheme != "https":
        raise SettingsValidationError(
            SETTINGS_SECURITY_POLICY_ERROR,
            "LOCAL_AGENT_AGENTEVALOPS_BASE_URL",
            "production_requires_https",
        )


def _validate_agentevalops_timeouts(connect: float, total: float) -> None:
    """正有限秒必须能转换为合法整数毫秒，且 connect 界限 <= 总 deadline。"""
    for name, value in (
        ("LOCAL_AGENT_AGENTEVALOPS_CONNECT_TIMEOUT_SECONDS", connect),
        ("LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_TOTAL_DEADLINE_SECONDS", total),
    ):
        millis_float = value * 1000.0
        millis = round(millis_float)
        if not math.isclose(millis_float, millis) or not (
            1 <= millis <= 2_147_483_647
        ):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, name, "invalid_millisecond_conversion"
            )
    if connect > total:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "LOCAL_AGENT_AGENTEVALOPS_CONNECT_TIMEOUT_SECONDS",
            "connect_exceeds_total_deadline",
        )


def _read_project_metadata() -> tuple[str | None, str | None]:
    """读取仓库 pyproject.toml 的 [project] name/version（source checkout 事实）。"""
    path = os.path.join(_project_root(), "pyproject.toml")
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except Exception:
        return None, None
    project = data.get("project", {})
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not isinstance(version, str):
        return None, None
    return name, version


def _resolve_service_version() -> str:
    """从真实 project metadata 解析不可变 build version。

    优先 installed distribution metadata，否则使用 source checkout 的
    pyproject.toml 同版本；均无法安全解析或格式非法时 fail closed。
    不运行 git 命令，不写死猜测值。
    """
    name, pyproject_version = _read_project_metadata()
    resolved = None
    if name:
        try:
            resolved = importlib.metadata.version(name)
        except Exception:
            resolved = None
    if resolved is None:
        resolved = pyproject_version
    if resolved is None:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "service_version",
            "unresolved",
        )
    if _SERVICE_VERSION_PATTERN.fullmatch(resolved) is None:
        raise SettingsValidationError(
            SETTINGS_VALIDATION_ERROR,
            "service_version",
            "invalid_version_format",
        )
    return resolved


def validate_role_configuration(settings: "Settings", *, role: str) -> None:
    """校验当前进程 role 的必填配置边界。

    Settings.load() 已执行 Parse + 通用 Semantic Validation；本步骤只补充
    当前 role 才消费的 required 字段检查，不做任何 I/O。必须在首个
    Application Resource 构造前由 entrypoint 调用。
    """
    if role not in ALLOWED_ROLES:
        raise ValueError("unsupported role")
    if role == SERVER_ROLE:
        _validate_server_role(settings)


def load_identity_issuer_settings() -> tuple[str, str, str, str]:
    """仅供 development/test 管理脚本读取私钥；API 不调用此函数。"""
    return (
        os.getenv("LOCAL_AGENT_JWT_PRIVATE_KEY", ""),
        os.getenv("LOCAL_AGENT_JWT_ISSUER", "localagent").strip(),
        os.getenv("LOCAL_AGENT_JWT_AUDIENCE", "localagent-api").strip(),
        os.getenv("LOCAL_AGENT_JWT_ALLOWED_ALGORITHM", "EdDSA").strip(),
    )


def _validate_server_role(settings: "Settings") -> None:
    # Stage6-WP1：SERVER 进程必须装配 PostgreSQL Canonical Persistence，
    # 不存在 SQLite fallback，因此 DSN 是必填项而非可选优化。
    if not settings.database_url:
        raise SettingsValidationError(
            STARTUP_CONFIGURATION_ERROR,
            "LOCAL_AGENT_DATABASE_URL",
            "required_for_server_role",
        )
    backend = settings.llm_backend
    if settings.runtime_profile is RuntimeProfile.EPISODIC_EVALUATION_LAYER1:
        if backend != "scripted":
            raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, "LOCAL_AGENT_LLM_BACKEND", "evaluation_profile_requires_scripted_backend")
        return
    if backend == "scripted":
        raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, "LOCAL_AGENT_LLM_BACKEND", "scripted_backend_requires_evaluation_profile")
    if backend not in {"remote", "hybrid"}:
        return
    endpoint = settings.remote_api_base_url
    if not endpoint:
        raise SettingsValidationError(
            STARTUP_CONFIGURATION_ERROR,
            "LOCAL_AGENT_REMOTE_API_BASE_URL",
            "required_for_remote_backend",
        )
    if settings.environment_profile is EnvironmentProfile.PRODUCTION:
        if not endpoint.lower().startswith("https://"):
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR,
                "LOCAL_AGENT_REMOTE_API_BASE_URL",
                "production_requires_https",
            )
        if not settings.remote_verify_tls:
            raise SettingsValidationError(
                SETTINGS_SECURITY_POLICY_ERROR,
                "LOCAL_AGENT_REMOTE_VERIFY_TLS",
                "production_requires_tls_verification",
            )


@dataclass(frozen=True)
class Settings:
    """不可变运行时配置对象。"""

    project_root: str
    environment_profile: EnvironmentProfile
    runtime_profile: RuntimeProfile
    api_host: str
    api_port: int
    api_base_url: str
    model_profile: str
    llm_backend: str
    model_path: str
    remote_model_name: str
    remote_provider_kind: str
    remote_api_base_url: str
    remote_api_key: str = field(repr=False)
    remote_timeout_seconds: int
    remote_verify_tls: bool
    remote_trust_env: bool
    client_trust_env: bool
    remote_enable_thinking: bool
    remote_context_window: int
    local_fixed_call_cost_units: int
    local_input_cost_units_per_1k_tokens: int
    local_output_cost_units_per_1k_tokens: int
    local_estimated_latency_ms: int
    remote_fixed_call_cost_units: int
    remote_input_cost_units_per_1k_tokens: int
    remote_output_cost_units_per_1k_tokens: int
    remote_estimated_latency_ms: int
    model_breaker_failure_threshold: int
    model_breaker_recovery_timeout_seconds: int
    model_breaker_half_open_max_calls: int
    model_breaker_count_rate_limited: bool
    model_threads: int
    model_context: int
    model_gpu_layers: int
    model_max_tokens: int
    local_model_max_output_tokens: int
    remote_model_max_output_tokens: int
    ordinary_estimated_request_admission: bool
    shared_run_budget: bool
    history_window_size: int
    summary_trigger_messages: int
    summary_keep_recent: int
    summary_max_chars: int
    chroma_dir: str
    embedding_model_path: str
    embedding_query_prompt_name: str
    embedding_batch_size: int
    snapshot_store_enabled: bool
    observability_queue_capacity: int
    runtime_disconnect_grace_seconds: float
    runtime_shutdown_grace_seconds: float
    runtime_component_close_timeout_seconds: float
    metrics_tool_name_allowlist: tuple[str, ...]
    tool_discovery_top_k: int
    knowledge_collection_name: str
    knowledge_chunk_size: int
    knowledge_chunk_overlap: int
    retrieval_strategy: RetrievalStrategy
    rag_top_k: int
    rag_min_score: float
    rag_doc_max_chars: int
    rag_context_max_chars: int
    orchestration_enabled: bool
    orchestration_max_agents: int
    sync_enabled: bool
    wiki_cookie: str = field(repr=False)
    local_knowledge_base_dir: str
    knowledge_base_required: bool
    environment_id: str
    service_version: str
    blocking_max_workers: int
    max_active_runs: int
    blocking_max_pending_tasks: int
    event_channel_capacity: int
    planner_max_tokens: int = field(default=1024, kw_only=True)
    planning_timeout_seconds: float
    step_result_per_result_chars: int
    step_result_run_total_chars: int
    step_result_max_entries: int
    observability_enabled: bool
    metrics_enabled: bool
    metrics_path: str
    tracing_enabled: bool
    otel_service_name: str
    otel_exporter_otlp_endpoint: str = field(repr=False)
    otel_trace_sample_ratio: float
    health_check_timeout_seconds: float
    skill_roots: tuple[str, ...] = ()
    workspace_chat_skills: tuple[str, ...] = ()
    workspace_chat_durable_loop: bool = False
    tool_allowed_read_roots: tuple[str, ...] = ()
    agentevalops_trace_export_enabled: bool = False
    agentevalops_base_url: str = ""
    agentevalops_api_key: str = field(default="", repr=False)
    agentevalops_project_id: str = ""
    loop_evaluation_project_id: str = ""
    loop_evaluation_service_principal_id: str = ""
    quality_evaluation_project_id: str = ""
    quality_evaluation_service_principal_id: str = ""
    quality_evaluation_configuration_path: str = ""
    adaptive_evaluation_configuration_path: str = ""
    baseband_quality_configuration_path: str = ""
    repair_quality_configuration_path: str = ""
    agentevalops_connect_timeout_seconds: float = 0.5
    agentevalops_total_deadline_seconds: float = 3.0
    evaluation_mode: bool = False
    evaluation_generation_pin_path: str = ""
    evaluation_rewrite_fixture_path: str = ""
    evaluation_identity_sha256: str = ""
    evaluation_hybrid_profile_path: str = ""
    mcp_config_path: str = ""
    mcp_connect_timeout_seconds: float = 5.0
    mcp_request_timeout_seconds: float = 10.0

    # ---- PostgreSQL Canonical Persistence（Stage6-WP1）----
    # DSN 含凭据，绝不进入 repr / log / trace，也绝不写入错误正文。
    database_url: str = field(default="", repr=False)
    # Pool 容量与 worker concurrency 是两个不同的概念：pool size 只约束
    # 并发数据库连接数，不代表 Run/worker 并发预算。
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_timeout_seconds: float = 5.0
    db_pool_recycle_seconds: int = 1800
    db_connect_timeout_seconds: float = 5.0
    db_statement_timeout_ms: int = 15000
    db_lock_timeout_ms: int = 5000
    db_idle_in_transaction_timeout_ms: int = 10000
    jwt_public_key: str = field(default="", repr=False)
    jwt_issuer: str = "localagent"
    jwt_audience: str = "localagent-api"
    jwt_allowed_algorithm: str = "EdDSA"
    jwt_clock_skew_seconds: int = 30
    # Redis is acceleration/admission infrastructure, never a persistence authority.
    redis_url: str = field(default="redis://127.0.0.1:6379/0", repr=False)
    redis_connect_timeout_seconds: float = 0.5
    redis_socket_timeout_seconds: float = 0.5
    redis_max_connections: int = 10
    rag_cache_enabled: bool = True
    rag_cache_ttl_seconds: int = 60
    rag_cache_ttl_jitter_seconds: int = 10
    rag_cache_max_value_bytes: int = 262144
    rate_limit_enabled: bool = True
    session_idle_timeout_seconds: int = 120
    sandbox_manager_configuration_path: str = ""
    workspace_shared_kb: bool = False
    workspace_evaluation_origin: str = ""
    workspace_evaluation_signing_key: str = field(default="", repr=False)
    workspace_evaluation_bindings_file: str = ""
    workspace_evaluation_worker_key: str = field(default="", repr=False)
    workspace_evaluation_runtime_revision: str = ""
    rate_limit_capacity: int = 30
    rate_limit_refill_rate: float = 1.0
    # Kafka transport（WP5）；仅 publisher/worker 建立网络连接。
    kafka_enabled: bool = True
    kafka_bootstrap_servers: str = "127.0.0.1:9092"
    kafka_client_id: str = "localagent"
    kafka_job_topic: str = "evaluation.jobs.v1"
    kafka_job_dlq_topic: str = "evaluation.jobs.v1.dlq"
    kafka_consumer_group: str = "localagent-evaluation-worker-v1"
    kafka_produce_timeout_seconds: float = 10.0
    kafka_poll_timeout_seconds: float = 1.0
    kafka_max_poll_interval_ms: int = 3_900_000
    kafka_session_timeout_ms: int = 45_000
    kafka_security_protocol: str = "PLAINTEXT"
    kafka_sasl_username: str = field(default="", repr=False)
    kafka_sasl_password: str = field(default="", repr=False)
    # Stage10-WP1 generic crash recovery worker bounds.
    recovery_scan_cadence_seconds: float = 5.0
    recovery_scan_batch_size: int = 20
    recovery_max_attempts: int = 5
    recovery_initial_backoff_seconds: int = 5
    recovery_max_backoff_seconds: int = 60
    recovery_shutdown_grace_seconds: float = 5.0
    reconciliation_max_concurrency: int = 4
    opencode_instances: tuple[OpenCodeInstanceSettings, ...] = ()
    dsh_instance: DshInstanceSettings | None = None
    personal_dsh_image: str | None = None
    mission_scheduler_enabled: bool = False

    @classmethod
    def load(cls) -> "Settings":
        """从环境变量按 precedence 构建配置对象。

        precedence：code safe default < environment profile default < model
        resource preset < explicit environment variable < derived value。
        merge 只发生一次且只发生在本方法；其他模块不得二次 merge。
        """
        project_root = _project_root()
        environment_profile = EnvironmentProfile.parse(
            os.getenv("LOCAL_AGENT_ENVIRONMENT_PROFILE")
        )
        runtime_profile = RuntimeProfile.parse(os.getenv("LOCAL_AGENT_RUNTIME_PROFILE"))
        api_host = os.getenv("LOCAL_AGENT_API_HOST", "127.0.0.1").strip()
        api_port = _env_strict_int(
            "LOCAL_AGENT_API_PORT", 8000, minimum=1, maximum=65535
        )
        derived_api_host = f"[{api_host}]" if ":" in api_host else api_host
        api_base_url = os.getenv(
            "LOCAL_AGENT_API_BASE_URL", f"http://{derived_api_host}:{api_port}"
        ).strip()
        _validate_production_local_api(environment_profile, api_host, api_base_url)
        tool_allowed_read_roots = _tool_allowed_read_roots(
            environment_profile, project_root
        )

        # 预设参数已从 7B 本地 CPU 推理调优为更适配 27B 远端模型：
        # - 允许更长回复（model_max_tokens）
        # - 保留更长会话记忆窗口（history_window_size）
        # - 放宽摘要与 RAG 上下文容量，减少信息截断
        # - 提高远端等待时间，适配 27B 在复杂问题下更长的推理时延
        profile_name = _env_model_profile()
        presets = {
            "fast": {
                "model_threads": 8,
                "model_context": 3072,
                "model_max_tokens": 640,
                "history_window_size": 8,
                "summary_trigger_messages": 14,
                "summary_keep_recent": 8,
                "summary_max_chars": 1000,
                "rag_top_k": 3,
                "rag_doc_max_chars": 700,
                "rag_context_max_chars": 1400,
            },
            "balanced": {
                "model_threads": 10,
                "model_context": 4096,
                "model_max_tokens": 1024,
                "history_window_size": 12,
                "summary_trigger_messages": 20,
                "summary_keep_recent": 12,
                "summary_max_chars": 1600,
                "rag_top_k": 3,
                "rag_doc_max_chars": 1000,
                "rag_context_max_chars": 2400,
            },
            "deep": {
                "model_threads": 12,
                "model_context": 6144,
                "model_max_tokens": 1536,
                "history_window_size": 16,
                "summary_trigger_messages": 24,
                "summary_keep_recent": 14,
                "summary_max_chars": 2200,
                "rag_top_k": 4,
                "rag_doc_max_chars": 1200,
                "rag_context_max_chars": 3200,
            },
        }
        preset = presets[profile_name]
        llm_backend = _env_backend()
        if runtime_profile is RuntimeProfile.EPISODIC_EVALUATION_LAYER1:
            if os.getenv("LOCAL_AGENT_LLM_BACKEND") not in {None, "", "scripted", "SCRIPTED"}:
                raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_LLM_BACKEND", "evaluation_profile_forbids_provider_backend")
            llm_backend = "scripted"
        remote_output_presets = {
            "fast": 2048,
            "balanced": 4096,
            "deep": 8192,
        }
        remote_model_name = os.getenv("LOCAL_AGENT_REMOTE_MODEL_NAME", "deepseek-flash")
        remote_provider_kind = os.getenv("LOCAL_AGENT_REMOTE_PROVIDER_KIND", "deepseek").lower()
        remote_api_base_url = os.getenv("LOCAL_AGENT_REMOTE_API_BASE_URL", "")
        try:
            remote_url = urlsplit(remote_api_base_url)
            official_deepseek = (remote_url.scheme == "https" and remote_url.hostname == "api.deepseek.com"
                                 and remote_url.port in {None, 443} and remote_url.username is None)
        except ValueError:
            official_deepseek = False
        use_deepseek_window = (remote_provider_kind == "deepseek"
            and remote_model_name in {"deepseek-flash", "deepseek-v4-pro"}
            and (official_deepseek or not remote_api_base_url))
        default_remote_window = 1_000_000 if use_deepseek_window else 8192
        remote_output_default = remote_output_presets[profile_name]
        if not use_deepseek_window and os.getenv("LOCAL_AGENT_REMOTE_CONTEXT_WINDOW") is None:
            # 未知窗口使用保守缺省时，沿用 balanced 输出预设，为输入和安全余量留空间。
            remote_output_default = min(remote_output_default, remote_output_presets["balanced"])
        model_max_tokens = _env_strict_int(
            "LOCAL_AGENT_MODEL_MAX_TOKENS",
            remote_output_default if llm_backend == "remote" else preset["model_max_tokens"],
            minimum=1,
        )

        # Environment Profile 只管理下列字段的默认值；显式 env 仍最高优先。
        remote_verify_tls = _env_strict_bool(
            "LOCAL_AGENT_REMOTE_VERIFY_TLS",
            _PROFILE_VERIFY_TLS_DEFAULT[environment_profile.value],
        )
        remote_trust_env = _env_strict_bool(
            "LOCAL_AGENT_REMOTE_TRUST_ENV",
            _PROFILE_TRUST_ENV_DEFAULT[environment_profile.value],
        )
        # Client HTTP Proxy 治理：控制 Desktop Client → LocalAgent Server
        # 传输是否继承进程系统代理。与 remote_trust_env 完全独立，属于两个
        # 不同 transport scope。默认 True 保持 requests 既有行为；不随
        # Environment Profile 改变默认值。
        client_trust_env = _env_strict_bool(
            "LOCAL_AGENT_CLIENT_TRUST_ENV", True
        )
        knowledge_base_required = _env_strict_bool(
            "LOCAL_AGENT_KB_REQUIRED",
            _PROFILE_KB_REQUIRED_DEFAULT[environment_profile.value],
        )
        environment_id = _env_environment_id(environment_profile)
        service_version = _resolve_service_version()

        # 8 个批准进入 Settings 的 Runtime Application Knob。
        blocking_max_workers = _env_strict_int(
            "LOCAL_AGENT_BLOCKING_MAX_WORKERS", 4, minimum=1
        )
        max_active_runs = _env_strict_int(
            "LOCAL_AGENT_MAX_ACTIVE_RUNS", 12, minimum=1
        )
        blocking_max_pending_tasks = _env_strict_int(
            "LOCAL_AGENT_BLOCKING_MAX_PENDING_TASKS", 8, minimum=0
        )
        event_channel_capacity = _env_strict_int(
            "LOCAL_AGENT_EVENT_CHANNEL_CAPACITY", 32, minimum=1
        )
        planning_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_PLANNING_TIMEOUT_SECONDS", 15.0, positive=True
        )
        step_result_per_result_chars = _env_strict_int(
            "LOCAL_AGENT_STEP_RESULT_PER_RESULT_CHARS", 20000, minimum=1
        )
        step_result_run_total_chars = _env_strict_int(
            "LOCAL_AGENT_STEP_RESULT_RUN_TOTAL_CHARS", 60000, minimum=1
        )
        step_result_max_entries = _env_strict_int(
            "LOCAL_AGENT_STEP_RESULT_MAX_ENTRIES", 16, minimum=1
        )
        if step_result_run_total_chars < step_result_per_result_chars:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_STEP_RESULT_RUN_TOTAL_CHARS",
                "run_total_below_per_result",
            )

        evaluation_mode = _env_strict_bool("LOCAL_AGENT_EVALUATION_MODE", False)
        evaluation_generation_pin_path = os.getenv(
            "LOCAL_AGENT_EVALUATION_GENERATION_PIN_PATH", ""
        ).strip()
        evaluation_rewrite_fixture_path = os.getenv(
            "LOCAL_AGENT_EVALUATION_REWRITE_FIXTURE_PATH", ""
        ).strip()
        evaluation_identity_sha256 = os.getenv(
            "LOCAL_AGENT_EVALUATION_IDENTITY_SHA256", ""
        ).strip()
        evaluation_hybrid_profile_path = os.getenv(
            "LOCAL_AGENT_EVALUATION_HYBRID_PROFILE_PATH", ""
        ).strip()
        if evaluation_mode and not evaluation_generation_pin_path:
            raise SettingsValidationError(
                STARTUP_CONFIGURATION_ERROR,
                "LOCAL_AGENT_EVALUATION_GENERATION_PIN_PATH",
                "required_when_evaluation_mode_enabled",
            )
        if evaluation_mode and not evaluation_rewrite_fixture_path:
            raise SettingsValidationError(
                STARTUP_CONFIGURATION_ERROR,
                "LOCAL_AGENT_EVALUATION_REWRITE_FIXTURE_PATH",
                "required_when_evaluation_mode_enabled",
            )
        if evaluation_mode and not evaluation_identity_sha256:
            raise SettingsValidationError(
                STARTUP_CONFIGURATION_ERROR,
                "LOCAL_AGENT_EVALUATION_IDENTITY_SHA256",
                "required_when_evaluation_mode_enabled",
            )

        knowledge_chunk_size = _env_strict_int(
            "LOCAL_AGENT_KB_CHUNK_SIZE", 1400, minimum=1
        )
        knowledge_chunk_overlap = _env_strict_int(
            "LOCAL_AGENT_KB_CHUNK_OVERLAP", 180, minimum=0
        )
        if knowledge_chunk_overlap >= knowledge_chunk_size:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KB_CHUNK_OVERLAP",
                "overlap_not_below_size",
            )

        retrieval_strategy = RetrievalStrategy.parse(
            os.getenv("LOCAL_AGENT_RETRIEVAL_STRATEGY")
        )
        if evaluation_hybrid_profile_path and not evaluation_mode:
            raise SettingsValidationError(
                STARTUP_CONFIGURATION_ERROR,
                "LOCAL_AGENT_EVALUATION_HYBRID_PROFILE_PATH",
                "requires_evaluation_mode",
            )
        if evaluation_hybrid_profile_path and retrieval_strategy is not RetrievalStrategy.HYBRID_RRF:
            raise SettingsValidationError(
                STARTUP_CONFIGURATION_ERROR,
                "LOCAL_AGENT_EVALUATION_HYBRID_PROFILE_PATH",
                "requires_hybrid_strategy",
            )
        rag_top_k = _env_strict_int(
            "LOCAL_AGENT_RAG_TOP_K", preset["rag_top_k"], minimum=1
        )
        # WP2 冻结：HYBRID_RRF 的 RRF per-channel/fused 预算上限是 8；
        # rag_top_k 只表示最终 context budget，超过 8 时 Hybrid 配置 fail closed。
        if retrieval_strategy is RetrievalStrategy.HYBRID_RRF and rag_top_k > 8:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_RAG_TOP_K",
                "hybrid_rrf_top_k_above_budget",
            )

        runtime_component_close_timeout_seconds = _env_strict_float(
            "RUNTIME_COMPONENT_CLOSE_TIMEOUT_SECONDS", 5.0, minimum=0.0
        )

        observability_enabled = _env_strict_bool(
            "LOCAL_AGENT_OBSERVABILITY_ENABLED", True
        )
        metrics_enabled = _env_strict_bool("LOCAL_AGENT_METRICS_ENABLED", True)
        metrics_path = os.getenv("LOCAL_AGENT_METRICS_PATH", "/metrics").strip()
        if (
            not metrics_path.startswith("/")
            or metrics_path == "/"
            or any(marker in metrics_path for marker in ("?", "#", "{"))
            or metrics_path.startswith("/api/")
            or metrics_path in {"/health", "/readyz", "/docs", "/redoc", "/openapi.json"}
        ):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_METRICS_PATH",
                "invalid_absolute_static_path",
            )
        tracing_enabled = _env_strict_bool("LOCAL_AGENT_TRACING_ENABLED", False)
        otel_service_name = os.getenv(
            "LOCAL_AGENT_OTEL_SERVICE_NAME", "localagent-api"
        ).strip()
        if not otel_service_name or len(otel_service_name) > 128:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_OTEL_SERVICE_NAME",
                "invalid_service_name",
            )
        otel_exporter_otlp_endpoint = os.getenv(
            "LOCAL_AGENT_OTEL_EXPORTER_OTLP_ENDPOINT", ""
        ).strip()
        otel_trace_sample_ratio = _env_strict_float(
            "LOCAL_AGENT_OTEL_TRACE_SAMPLE_RATIO", 0.1, minimum=0.0, maximum=1.0
        )
        health_check_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_HEALTH_CHECK_TIMEOUT_SECONDS", 1.0, positive=True
        )

        # WP4-C：AgentEvalOps Trace export 最小配置。enabled=false 时其余字段
        # 不消费、不校验、不构造 exporter/dispatcher（disabled 保持 WP4-B 现状）。
        agentevalops_trace_export_enabled = _env_strict_bool(
            "LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_ENABLED", False
        )
        agentevalops_base_url = ""
        agentevalops_api_key = ""
        agentevalops_project_id = ""
        agentevalops_connect_timeout_seconds = 0.5
        agentevalops_total_deadline_seconds = 3.0
        if agentevalops_trace_export_enabled:
            agentevalops_base_url = os.getenv(
                "LOCAL_AGENT_AGENTEVALOPS_BASE_URL", ""
            ).strip()
            if not agentevalops_base_url:
                raise SettingsValidationError(
                    STARTUP_CONFIGURATION_ERROR,
                    "LOCAL_AGENT_AGENTEVALOPS_BASE_URL",
                    "required_when_enabled",
                )
            _validate_agentevalops_base_url(
                agentevalops_base_url,
                production=environment_profile is EnvironmentProfile.PRODUCTION,
            )
            agentevalops_api_key = os.getenv("LOCAL_AGENT_AGENTEVALOPS_API_KEY", "")
            if not agentevalops_api_key:
                raise SettingsValidationError(
                    STARTUP_CONFIGURATION_ERROR,
                    "LOCAL_AGENT_AGENTEVALOPS_API_KEY",
                    "required_when_enabled",
                )
            agentevalops_project_id = os.getenv(
                "LOCAL_AGENT_AGENTEVALOPS_PROJECT_ID", ""
            ).strip()
            if not agentevalops_project_id:
                raise SettingsValidationError(
                    STARTUP_CONFIGURATION_ERROR,
                    "LOCAL_AGENT_AGENTEVALOPS_PROJECT_ID",
                    "required_when_enabled",
                )
            try:
                canonical_project_id = str(uuid.UUID(agentevalops_project_id))
            except (ValueError, AttributeError):
                canonical_project_id = ""
            if canonical_project_id != agentevalops_project_id:
                raise SettingsValidationError(
                    SETTINGS_VALIDATION_ERROR,
                    "LOCAL_AGENT_AGENTEVALOPS_PROJECT_ID",
                    "invalid_canonical_uuid",
                )
            agentevalops_connect_timeout_seconds = _env_strict_float(
                "LOCAL_AGENT_AGENTEVALOPS_CONNECT_TIMEOUT_SECONDS",
                0.5,
                positive=True,
            )
            agentevalops_total_deadline_seconds = _env_strict_float(
                "LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_TOTAL_DEADLINE_SECONDS",
                3.0,
                positive=True,
            )
            _validate_agentevalops_timeouts(
                agentevalops_connect_timeout_seconds,
                agentevalops_total_deadline_seconds,
            )
            if (
                agentevalops_total_deadline_seconds
                + AGENTEVALOPS_TRANSPORT_CLEANUP_MARGIN_SECONDS
                >= runtime_component_close_timeout_seconds
            ):
                raise SettingsValidationError(
                    SETTINGS_VALIDATION_ERROR,
                    "LOCAL_AGENT_AGENTEVALOPS_TRACE_EXPORT_TOTAL_DEADLINE_SECONDS",
                    "deadline_not_below_close_timeout",
                )

        # Phase9-WP1：MCP client/discovery 基础配置。默认关闭（config path
        # 为空即不构造 MCP 集成组件、不启动任何子进程）；per-server enabled
        # 由配置文件控制。timeout 只表达底层 bounded IO 机制，Runtime
        # timeout/cancellation authority 不因此改变。
        mcp_config_path = os.getenv("LOCAL_AGENT_MCP_CONFIG_PATH", "").strip()
        mcp_connect_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_MCP_CONNECT_TIMEOUT_SECONDS", 5.0, positive=True
        )
        mcp_request_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_MCP_REQUEST_TIMEOUT_SECONDS", 10.0, positive=True
        )

        kafka_enabled = _env_strict_bool("LOCAL_AGENT_KAFKA_ENABLED", True)
        kafka_bootstrap_servers = os.getenv(
            "LOCAL_AGENT_KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092"
        ).strip()
        kafka_client_id = os.getenv("LOCAL_AGENT_KAFKA_CLIENT_ID", "localagent").strip()
        kafka_job_topic = os.getenv(
            "LOCAL_AGENT_KAFKA_JOB_TOPIC", "evaluation.jobs.v1"
        ).strip()
        kafka_job_dlq_topic = os.getenv(
            "LOCAL_AGENT_KAFKA_JOB_DLQ_TOPIC", "evaluation.jobs.v1.dlq"
        ).strip()
        kafka_consumer_group = os.getenv(
            "LOCAL_AGENT_KAFKA_CONSUMER_GROUP", "localagent-evaluation-worker-v1"
        ).strip()
        kafka_produce_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_KAFKA_PRODUCE_TIMEOUT_SECONDS", 10.0, positive=True
        )
        kafka_poll_timeout_seconds = _env_strict_float(
            "LOCAL_AGENT_KAFKA_POLL_TIMEOUT_SECONDS", 1.0, positive=True
        )
        kafka_max_poll_interval_ms = _env_strict_int(
            "LOCAL_AGENT_KAFKA_MAX_POLL_INTERVAL_MS", 3_900_000, minimum=1
        )
        kafka_session_timeout_ms = _env_strict_int(
            "LOCAL_AGENT_KAFKA_SESSION_TIMEOUT_MS", 45_000, minimum=1
        )
        kafka_security_protocol = os.getenv(
            "LOCAL_AGENT_KAFKA_SECURITY_PROTOCOL", "PLAINTEXT"
        ).strip().upper()
        kafka_sasl_username = os.getenv("LOCAL_AGENT_KAFKA_SASL_USERNAME", "")
        kafka_sasl_password = os.getenv("LOCAL_AGENT_KAFKA_SASL_PASSWORD", "")
        if kafka_enabled and not all(
            (kafka_bootstrap_servers, kafka_client_id, kafka_job_topic,
             kafka_job_dlq_topic, kafka_consumer_group)
        ):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_KAFKA", "required_fields_empty"
            )
        minimum_max_poll_seconds = (
            KAFKA_EVALUATION_TIMEOUT_MAX_SECONDS
            + KAFKA_FINALIZATION_MARGIN_SECONDS
            + KAFKA_REBALANCE_MARGIN_SECONDS
        )
        if kafka_max_poll_interval_ms / 1000 <= minimum_max_poll_seconds:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KAFKA_MAX_POLL_INTERVAL_MS",
                "below_evaluation_lease_boundary",
            )
        if not kafka_poll_timeout_seconds * 1000 < kafka_session_timeout_ms < kafka_max_poll_interval_ms:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KAFKA_SESSION_TIMEOUT_MS",
                "invalid_poll_session_interval_order",
            )
        allowed_kafka_security_protocols = {
            "PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"
        }
        if kafka_security_protocol not in allowed_kafka_security_protocols:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KAFKA_SECURITY_PROTOCOL",
                "unsupported_protocol",
            )
        sasl_configured = bool(kafka_sasl_username) and bool(kafka_sasl_password)
        if kafka_security_protocol.startswith("SASL_") and not sasl_configured:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KAFKA_SASL",
                "credentials_required",
            )
        if not kafka_security_protocol.startswith("SASL_") and (
            kafka_sasl_username or kafka_sasl_password
        ):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_KAFKA_SASL",
                "credentials_not_allowed",
            )

        recovery_initial_backoff_seconds = _env_strict_int(
            "LOCAL_AGENT_RECOVERY_INITIAL_BACKOFF_SECONDS", 5, minimum=1
        )
        recovery_max_backoff_seconds = _env_strict_int(
            "LOCAL_AGENT_RECOVERY_MAX_BACKOFF_SECONDS", 60, minimum=5
        )
        if recovery_max_backoff_seconds < recovery_initial_backoff_seconds:
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR,
                "LOCAL_AGENT_RECOVERY_MAX_BACKOFF_SECONDS",
                "below_initial_backoff",
            )

        loop_evaluation_project_id = os.getenv("LOCAL_AGENT_LOOP_EVALUATION_PROJECT_ID", "").strip()
        loop_evaluation_service_principal_id = os.getenv("LOCAL_AGENT_LOOP_EVALUATION_SERVICE_PRINCIPAL_ID", "").strip()
        if bool(loop_evaluation_project_id) != bool(loop_evaluation_service_principal_id):
            raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, "LOCAL_AGENT_LOOP_EVALUATION_PROJECT_ID", "requires_paired_service_principal")
        for key, value in (("LOCAL_AGENT_LOOP_EVALUATION_PROJECT_ID", loop_evaluation_project_id),
                           ("LOCAL_AGENT_LOOP_EVALUATION_SERVICE_PRINCIPAL_ID", loop_evaluation_service_principal_id)):
            if value:
                try:
                    uuid.UUID(value)
                except ValueError:
                    raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, key, "invalid_uuid") from None

        quality_values = [os.getenv(key, "").strip() for key in (
            "LOCAL_AGENT_QUALITY_EVALUATION_PROJECT_ID", "LOCAL_AGENT_QUALITY_EVALUATION_SERVICE_PRINCIPAL_ID",
            "LOCAL_AGENT_QUALITY_EVALUATION_CONFIGURATION_PATH")]
        if any(quality_values) and not all(quality_values):
            raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, "LOCAL_AGENT_QUALITY_EVALUATION_PROJECT_ID", "requires_complete_quality_configuration")
        for value in quality_values[:2]:
            if value:
                try:
                    uuid.UUID(value)
                except ValueError:
                    raise SettingsValidationError(STARTUP_CONFIGURATION_ERROR, "LOCAL_AGENT_QUALITY_EVALUATION_PROJECT_ID", "invalid_uuid") from None

        opencode_instances = _env_opencode_instances()
        dsh_instance = _env_dsh_instance()
        personal_dsh_image = os.getenv("LOCAL_AGENT_PERSONAL_DSH_IMAGE")
        if personal_dsh_image is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", personal_dsh_image):
            raise SettingsValidationError(
                SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_PERSONAL_DSH_IMAGE", "INVALID_IMAGE_DIGEST",
            )
        if dsh_instance is not None and any(instance.instance_id == dsh_instance.instance_id for instance in opencode_instances):
            raise SettingsValidationError(SETTINGS_VALIDATION_ERROR, "LOCAL_AGENT_DSH_INSTANCE", "DUPLICATE_INSTANCE_ID")

        return cls(
            project_root=project_root,
            environment_profile=environment_profile,
            runtime_profile=runtime_profile,
            api_host=api_host,
            api_port=api_port,
            api_base_url=api_base_url,
            model_profile=profile_name,
            llm_backend=llm_backend,
            model_path=os.getenv(
                "LOCAL_AGENT_MODEL_PATH",
                os.path.join(project_root, "data", "models", "qwen2.5-7b-instruct-q4_k_m.gguf"),
            ),
            remote_model_name=remote_model_name,
            remote_provider_kind=remote_provider_kind,
            remote_api_base_url=remote_api_base_url,
            remote_api_key=os.getenv("LOCAL_AGENT_REMOTE_API_KEY", ""),
            remote_timeout_seconds=_env_strict_int(
                "LOCAL_AGENT_REMOTE_TIMEOUT_SECONDS", 120, minimum=1
            ),
            remote_verify_tls=remote_verify_tls,
            remote_trust_env=remote_trust_env,
            client_trust_env=client_trust_env,
            remote_enable_thinking=_env_strict_bool(
                "LOCAL_AGENT_REMOTE_ENABLE_THINKING", False
            ),
            remote_context_window=_env_strict_int(
                "LOCAL_AGENT_REMOTE_CONTEXT_WINDOW", default_remote_window, minimum=1
            ),
            local_fixed_call_cost_units=_env_strict_int(
                "LOCAL_AGENT_LOCAL_FIXED_CALL_COST_UNITS", 1, minimum=0
            ),
            local_input_cost_units_per_1k_tokens=_env_strict_int(
                "LOCAL_AGENT_LOCAL_INPUT_COST_UNITS_PER_1K_TOKENS", 1, minimum=0
            ),
            local_output_cost_units_per_1k_tokens=_env_strict_int(
                "LOCAL_AGENT_LOCAL_OUTPUT_COST_UNITS_PER_1K_TOKENS", 1, minimum=0
            ),
            local_estimated_latency_ms=_env_strict_int(
                "LOCAL_AGENT_LOCAL_ESTIMATED_LATENCY_MS", 1000, minimum=1
            ),
            remote_fixed_call_cost_units=_env_strict_int(
                "LOCAL_AGENT_REMOTE_FIXED_CALL_COST_UNITS", 10, minimum=0
            ),
            remote_input_cost_units_per_1k_tokens=_env_strict_int(
                "LOCAL_AGENT_REMOTE_INPUT_COST_UNITS_PER_1K_TOKENS", 2, minimum=0
            ),
            remote_output_cost_units_per_1k_tokens=_env_strict_int(
                "LOCAL_AGENT_REMOTE_OUTPUT_COST_UNITS_PER_1K_TOKENS", 4, minimum=0
            ),
            remote_estimated_latency_ms=_env_strict_int(
                "LOCAL_AGENT_REMOTE_ESTIMATED_LATENCY_MS", 3000, minimum=1
            ),
            model_breaker_failure_threshold=_env_strict_int(
                "LOCAL_AGENT_MODEL_BREAKER_FAILURE_THRESHOLD", 3, minimum=1
            ),
            model_breaker_recovery_timeout_seconds=_env_strict_int(
                "LOCAL_AGENT_MODEL_BREAKER_RECOVERY_TIMEOUT_SECONDS", 30, minimum=1
            ),
            model_breaker_half_open_max_calls=_env_strict_int(
                "LOCAL_AGENT_MODEL_BREAKER_HALF_OPEN_MAX_CALLS", 1, minimum=1
            ),
            model_breaker_count_rate_limited=_env_strict_bool(
                "LOCAL_AGENT_MODEL_BREAKER_COUNT_RATE_LIMITED", True
            ),
            model_threads=_env_strict_int(
                "LOCAL_AGENT_MODEL_THREADS", preset["model_threads"], minimum=1
            ),
            model_context=_env_strict_int(
                "LOCAL_AGENT_MODEL_CONTEXT", preset["model_context"], minimum=1
            ),
            model_gpu_layers=_env_strict_int(
                "LOCAL_AGENT_MODEL_GPU_LAYERS", 0, minimum=-1
            ),
            model_max_tokens=model_max_tokens,
            local_model_max_output_tokens=_env_strict_int(
                "LOCAL_AGENT_LOCAL_MODEL_MAX_OUTPUT_TOKENS", model_max_tokens, minimum=1),
            remote_model_max_output_tokens=_env_strict_int(
                "LOCAL_AGENT_REMOTE_MODEL_MAX_OUTPUT_TOKENS", model_max_tokens, minimum=1),
            ordinary_estimated_request_admission=_env_strict_bool(
                "LOCAL_AGENT_ORDINARY_ESTIMATED_REQUEST_ADMISSION", False),
            shared_run_budget=_env_strict_bool("LOCAL_AGENT_SHARED_RUN_BUDGET", False),
            history_window_size=_env_strict_int(
                "LOCAL_AGENT_HISTORY_WINDOW_SIZE",
                preset["history_window_size"],
                minimum=1,
            ),
            summary_trigger_messages=_env_strict_int(
                "LOCAL_AGENT_SUMMARY_TRIGGER_MESSAGES",
                preset["summary_trigger_messages"],
                minimum=1,
            ),
            summary_keep_recent=_env_strict_int(
                "LOCAL_AGENT_SUMMARY_KEEP_RECENT",
                preset["summary_keep_recent"],
                minimum=1,
            ),
            summary_max_chars=_env_strict_int(
                "LOCAL_AGENT_SUMMARY_MAX_CHARS", preset["summary_max_chars"], minimum=1
            ),
            chroma_dir=os.getenv(
                "LOCAL_AGENT_CHROMA_DIR", os.path.join(project_root, "chroma_db")
            ),
            embedding_model_path=_resolve_project_relative_path(
                os.getenv(
                    "LOCAL_AGENT_EMBEDDING_MODEL_PATH",
                    _DEFAULT_EMBEDDING_MODEL_RELATIVE_PATH,
                ),
                project_root=project_root,
                env_name="LOCAL_AGENT_EMBEDDING_MODEL_PATH",
            ),
            embedding_query_prompt_name=os.getenv(
                "LOCAL_AGENT_EMBEDDING_QUERY_PROMPT_NAME", ""
            ),
            embedding_batch_size=_env_strict_int(
                "LOCAL_AGENT_EMBEDDING_BATCH_SIZE", 8, minimum=1
            ),
            mission_scheduler_enabled=_env_strict_bool("LOCAL_AGENT_MISSION_SCHEDULER_ENABLED", False),
            snapshot_store_enabled=_env_strict_bool(
                "LOCAL_AGENT_SNAPSHOT_ENABLED", False
            ),
            observability_queue_capacity=_env_strict_int(
                "LOCAL_AGENT_OBSERVABILITY_QUEUE_CAPACITY", 256, minimum=1
            ),
            runtime_disconnect_grace_seconds=_env_strict_float(
                "RUNTIME_DISCONNECT_GRACE_SECONDS", 0.75, minimum=0.0
            ),
            runtime_shutdown_grace_seconds=_env_strict_float(
                "RUNTIME_SHUTDOWN_GRACE_SECONDS", 5.0, minimum=0.0
            ),
            runtime_component_close_timeout_seconds=runtime_component_close_timeout_seconds,
            metrics_tool_name_allowlist=tuple(
                value.strip()
                for value in os.getenv(
                    "LOCAL_AGENT_METRICS_TOOL_NAME_ALLOWLIST", ""
                ).split(",")
                if value.strip()
            ),
            tool_discovery_top_k=_env_strict_int(
                "LOCAL_AGENT_TOOL_DISCOVERY_TOP_K", 10, minimum=1, maximum=100
            ),
            knowledge_collection_name=os.getenv(
                "LOCAL_AGENT_KB_COLLECTION", "huawei_wiki_collection"
            ),
            knowledge_chunk_size=knowledge_chunk_size,
            knowledge_chunk_overlap=knowledge_chunk_overlap,
            retrieval_strategy=retrieval_strategy,
            rag_top_k=rag_top_k,
            rag_min_score=_env_strict_float(
                "LOCAL_AGENT_RAG_MIN_SCORE", 0.55, minimum=0.0, maximum=1.0
            ),
            rag_doc_max_chars=_env_strict_int(
                "LOCAL_AGENT_RAG_DOC_MAX_CHARS",
                preset["rag_doc_max_chars"],
                minimum=1,
            ),
            rag_context_max_chars=_env_strict_int(
                "LOCAL_AGENT_RAG_CONTEXT_MAX_CHARS",
                preset["rag_context_max_chars"],
                minimum=1,
            ),
            orchestration_enabled=_env_strict_bool(
                "LOCAL_AGENT_ORCHESTRATION_ENABLED", True
            ),
            orchestration_max_agents=_env_strict_int(
                "LOCAL_AGENT_ORCHESTRATION_MAX_AGENTS", 3, minimum=1
            ),
            sync_enabled=_env_strict_bool("LOCAL_AGENT_SYNC_ENABLED", False),
            wiki_cookie=os.getenv("LOCAL_AGENT_WIKI_COOKIE", ""),
            local_knowledge_base_dir=os.getenv(
                "LOCAL_AGENT_LOCAL_KB_DIR",
                os.path.join(project_root, "data", "knowledge_base"),
            ),
            knowledge_base_required=knowledge_base_required,
            environment_id=environment_id,
            service_version=service_version,
            blocking_max_workers=blocking_max_workers,
            max_active_runs=max_active_runs,
            blocking_max_pending_tasks=blocking_max_pending_tasks,
            event_channel_capacity=event_channel_capacity,
            planner_max_tokens=_env_strict_int("LOCAL_AGENT_PLANNER_MAX_TOKENS", 1024, minimum=1),
            planning_timeout_seconds=planning_timeout_seconds,
            step_result_per_result_chars=step_result_per_result_chars,
            step_result_run_total_chars=step_result_run_total_chars,
            step_result_max_entries=step_result_max_entries,
            observability_enabled=observability_enabled,
            metrics_enabled=metrics_enabled,
            metrics_path=metrics_path,
            tracing_enabled=tracing_enabled,
            otel_service_name=otel_service_name,
            otel_exporter_otlp_endpoint=otel_exporter_otlp_endpoint,
            otel_trace_sample_ratio=otel_trace_sample_ratio,
            health_check_timeout_seconds=health_check_timeout_seconds,
            skill_roots=tuple(str((Path(project_root) / item.strip()).resolve())
                for item in os.getenv("LOCAL_AGENT_SKILL_ROOTS", "skills").split(os.pathsep) if item.strip()),
            workspace_chat_skills=tuple(
                name.strip() for name in os.getenv("LOCAL_AGENT_WORKSPACE_CHAT_SKILLS", "").split(",")
                if name.strip()
            ),
            workspace_chat_durable_loop=_env_strict_bool("LOCAL_AGENT_WORKSPACE_CHAT_DURABLE_LOOP", False),
            tool_allowed_read_roots=tool_allowed_read_roots,
            agentevalops_trace_export_enabled=agentevalops_trace_export_enabled,
            agentevalops_base_url=agentevalops_base_url,
            agentevalops_api_key=agentevalops_api_key,
            agentevalops_project_id=agentevalops_project_id,
            loop_evaluation_project_id=loop_evaluation_project_id,
            loop_evaluation_service_principal_id=loop_evaluation_service_principal_id,
            quality_evaluation_project_id=quality_values[0],
            quality_evaluation_service_principal_id=quality_values[1],
            quality_evaluation_configuration_path=quality_values[2],
            adaptive_evaluation_configuration_path=os.getenv("LOCAL_AGENT_ADAPTIVE_EVALUATION_CONFIGURATION_PATH", "").strip(),
            baseband_quality_configuration_path=os.getenv("LOCAL_AGENT_BASEBAND_QUALITY_CONFIGURATION_PATH", "").strip(),
            repair_quality_configuration_path=os.getenv("LOCAL_AGENT_REPAIR_QUALITY_CONFIGURATION_PATH", "").strip(),
            agentevalops_connect_timeout_seconds=agentevalops_connect_timeout_seconds,
            agentevalops_total_deadline_seconds=agentevalops_total_deadline_seconds,
            evaluation_mode=evaluation_mode,
            evaluation_generation_pin_path=evaluation_generation_pin_path,
            evaluation_rewrite_fixture_path=evaluation_rewrite_fixture_path,
            evaluation_identity_sha256=evaluation_identity_sha256,
            evaluation_hybrid_profile_path=evaluation_hybrid_profile_path,
            mcp_config_path=mcp_config_path,
            mcp_connect_timeout_seconds=mcp_connect_timeout_seconds,
            mcp_request_timeout_seconds=mcp_request_timeout_seconds,
            database_url=_env_database_url(),
            db_pool_size=_env_strict_int(
                "LOCAL_AGENT_DB_POOL_SIZE", 5, minimum=1
            ),
            db_max_overflow=_env_strict_int(
                "LOCAL_AGENT_DB_MAX_OVERFLOW", 5, minimum=0
            ),
            db_pool_timeout_seconds=_env_strict_float(
                "LOCAL_AGENT_DB_POOL_TIMEOUT_SECONDS", 5.0, positive=True
            ),
            db_pool_recycle_seconds=_env_strict_int(
                "LOCAL_AGENT_DB_POOL_RECYCLE_SECONDS", 1800, minimum=0
            ),
            db_connect_timeout_seconds=_env_strict_float(
                "LOCAL_AGENT_DB_CONNECT_TIMEOUT_SECONDS", 5.0, positive=True
            ),
            db_statement_timeout_ms=_env_strict_int(
                "LOCAL_AGENT_DB_STATEMENT_TIMEOUT_MS", 15000, minimum=1
            ),
            db_lock_timeout_ms=_env_strict_int(
                "LOCAL_AGENT_DB_LOCK_TIMEOUT_MS", 5000, minimum=1
            ),
            db_idle_in_transaction_timeout_ms=_env_strict_int(
                "LOCAL_AGENT_DB_IDLE_IN_TRANSACTION_TIMEOUT_MS", 10000, minimum=1
            ),
            jwt_public_key=os.getenv("LOCAL_AGENT_JWT_PUBLIC_KEY", ""),
            jwt_issuer=os.getenv("LOCAL_AGENT_JWT_ISSUER", "localagent").strip(),
            jwt_audience=os.getenv("LOCAL_AGENT_JWT_AUDIENCE", "localagent-api").strip(),
            jwt_allowed_algorithm="EdDSA",
            jwt_clock_skew_seconds=_env_strict_int("LOCAL_AGENT_JWT_CLOCK_SKEW_SECONDS", 30, minimum=0, maximum=300),
            redis_url=os.getenv("LOCAL_AGENT_REDIS_URL", "redis://127.0.0.1:6379/0").strip(),
            redis_connect_timeout_seconds=_env_strict_float("LOCAL_AGENT_REDIS_CONNECT_TIMEOUT_SECONDS", 0.5, positive=True),
            redis_socket_timeout_seconds=_env_strict_float("LOCAL_AGENT_REDIS_SOCKET_TIMEOUT_SECONDS", 0.5, positive=True),
            redis_max_connections=_env_strict_int("LOCAL_AGENT_REDIS_MAX_CONNECTIONS", 10, minimum=1),
            rag_cache_enabled=_env_strict_bool("LOCAL_AGENT_RAG_CACHE_ENABLED", True),
            rag_cache_ttl_seconds=_env_strict_int("LOCAL_AGENT_RAG_CACHE_TTL_SECONDS", 60, minimum=1),
            rag_cache_ttl_jitter_seconds=_env_strict_int("LOCAL_AGENT_RAG_CACHE_TTL_JITTER_SECONDS", 10, minimum=0),
            rag_cache_max_value_bytes=_env_strict_int("LOCAL_AGENT_RAG_CACHE_MAX_VALUE_BYTES", 262144, minimum=1),
            rate_limit_enabled=_env_strict_bool("LOCAL_AGENT_RATE_LIMIT_ENABLED", True),
            session_idle_timeout_seconds=_env_strict_int("LOCAL_AGENT_SESSION_IDLE_TIMEOUT_SECONDS", 120, minimum=1),
            sandbox_manager_configuration_path=os.getenv("LOCAL_AGENT_SANDBOX_MANAGER_CONFIG_FILE", "").strip(),
            workspace_shared_kb=_env_strict_bool("LOCAL_AGENT_WORKSPACE_SHARED_KB", False),
            workspace_evaluation_origin=os.getenv("LOCAL_AGENT_EVALUATION_ORIGIN", ""),
            workspace_evaluation_signing_key=os.getenv("LOCAL_AGENT_EVALUATION_SIGNING_KEY", ""),
            workspace_evaluation_bindings_file=os.getenv("LOCAL_AGENT_EVALUATION_BINDINGS_FILE", ""),
            workspace_evaluation_worker_key=os.getenv("LOCAL_AGENT_WORKSPACE_EVALUATION_WORKER_KEY", ""),
            workspace_evaluation_runtime_revision=os.getenv("LOCAL_AGENT_WORKSPACE_EVALUATION_RUNTIME_REVISION", ""),
            rate_limit_capacity=_env_strict_int("LOCAL_AGENT_RATE_LIMIT_CAPACITY", 30, minimum=1),
            rate_limit_refill_rate=_env_strict_float("LOCAL_AGENT_RATE_LIMIT_REFILL_RATE", 1.0, positive=True),
            kafka_enabled=kafka_enabled,
            kafka_bootstrap_servers=kafka_bootstrap_servers,
            kafka_client_id=kafka_client_id,
            kafka_job_topic=kafka_job_topic,
            kafka_job_dlq_topic=kafka_job_dlq_topic,
            kafka_consumer_group=kafka_consumer_group,
            kafka_produce_timeout_seconds=kafka_produce_timeout_seconds,
            kafka_poll_timeout_seconds=kafka_poll_timeout_seconds,
            kafka_max_poll_interval_ms=kafka_max_poll_interval_ms,
            kafka_session_timeout_ms=kafka_session_timeout_ms,
            kafka_security_protocol=kafka_security_protocol,
            kafka_sasl_username=kafka_sasl_username,
            kafka_sasl_password=kafka_sasl_password,
            recovery_scan_cadence_seconds=_env_strict_float(
                "LOCAL_AGENT_RECOVERY_SCAN_CADENCE_SECONDS", 5.0, positive=True
            ),
            recovery_scan_batch_size=_env_strict_int(
                "LOCAL_AGENT_RECOVERY_SCAN_BATCH_SIZE", 20, minimum=1, maximum=1000
            ),
            recovery_max_attempts=_env_strict_int(
                "LOCAL_AGENT_RECOVERY_MAX_ATTEMPTS", 5, minimum=1, maximum=100
            ),
            recovery_initial_backoff_seconds=recovery_initial_backoff_seconds,
            recovery_max_backoff_seconds=recovery_max_backoff_seconds,
            recovery_shutdown_grace_seconds=_env_strict_float(
                "LOCAL_AGENT_RECOVERY_SHUTDOWN_GRACE_SECONDS", 5.0, minimum=0.0
            ),
            reconciliation_max_concurrency=_env_strict_int(
                "LOCAL_AGENT_RECONCILIATION_MAX_CONCURRENCY", 4, minimum=1, maximum=100
            ),
            opencode_instances=opencode_instances,
            dsh_instance=dsh_instance,
            personal_dsh_image=personal_dsh_image,
        )
