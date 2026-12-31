from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parent.parent

DEFAULT_CONFIG: dict[str, Any] = {
    "log_path": "./logs/requests",
    "server": {"bind": "0.0.0.0:8001", "data_upload_max_memory_size_mb": 50, "vip_port": 8008},
    "vip": {
        "cooldown_seconds": 300,
        "min_normal_servers": 2,
    },
    "proxy": {
        "default_max_tokens": 58528,
        "unknown_model_max_tokens": 20480,
        "auto_max_tokens": 65536,
        "context_overflow_output_fallbacks": [38528, 18528],
        "stream_connect_timeout_seconds": 30,
        "stream_read_timeout_seconds": 3660,
        "stream_total_timeout_seconds": 3660,
        "normal_connect_timeout_seconds": 5,
        "normal_read_timeout_seconds": 3660,
        "client_disconnect_check_interval_seconds": 0.5,
        "stale_processing_minutes": 66,
        "opencode_failure_delay_seconds": 180,
    },
    "load_balancer": {
        "max_attempts_per_request": 3,
        "retry_status_codes": [502, 503, 504],
        "mark_unhealthy_status_codes": [502, 503, 504],
        "health_check_timeout_seconds": 2,
        "chooser_class": "router.route_algorithm.prefix_cache_preble.PrefixCachePrebleServerChooser",
        "circuit_breaker": {
            "failure_threshold": 3,
            "base_cooldown_seconds": 30,
            "max_cooldown_seconds": 3000,
            "success_threshold": 1,
            "half_open_probe_limit": 1,
        },
    },
    "prefix_cache": {
        "primary_match_threshold": 0.9,
        "secondary_match_threshold": 0.5,
        "max_prefix_chars": 2000000,
        "prefix_block_chars": 512,
        "redis": {
            "host": "localhost",
            "port": 6379,
            "db": 0,
            "password": None,
        },
    },
    "pd": {
        "recompute_max": 3,
        "prefill_connect_timeout_seconds": 5,
    },
    # Issue #373: how a model's external policy (external_model_mappings.mode)
    # is applied by the router.
    "external": {
        # ``backup``: new conversations — best cached prefix ratio below
        # continuation_prefix_hit — go to the provider once the model's
        # in-flight workload exceeds overflow_ratio of its designed workload
        # (pd-mix servers: weight; PD cluster: min(sum of prefiller weights,
        # sum of decoder weights); servers that are down contribute nothing).
        # Continuations stay where their prefix cache lives.
        "overflow_ratio": 0.7,
        "continuation_prefix_hit": 0.5,
        # Provider 429 handling: "RPM limit exceeded" → wait
        # rpm_retry_delay_seconds and retry the same key, at most
        # rpm_max_retries times; "RPH limit exceeded" → bench the key for
        # rph_key_cooldown_seconds and switch to another key.
        "rpm_retry_delay_seconds": 3,
        "rpm_max_retries": 2,
        "rph_key_cooldown_seconds": 300,
        # A successful external request records its key as the holder of the
        # request's prefix in the prefix cache for this long, so the next
        # turn of the conversation is sent with the same key.
        "prefix_cache_ttl_seconds": 3600,
        # Requests matched by any rule are sent to their model's provider
        # whatever the workload threshold says (a ``never`` policy still
        # wins). A rule is a dict of conditions that must all hold; keys:
        # zone (GREEN / YELLOW), employee_no, department_id (scalar or list).
        # Normal port only — VIP-port requests never go external.
        "forced_rules": [],
    },
    "opencode": {
        "enabled": True,
        "block_max_version": "1.2.26",
    },
    "admission": {
        "allow_when_user_info_missing": False,
        "user_info_missing_message": "Access denied, you do not have permission",
    },
    "router": {
        # Session ids (the value of the request's session header, see
        # router.utils.session.extract_session_id) whose chat requests are
        # always served by the routing model (models.is_routing_model = TRUE),
        # even when they name a concrete model (issue #357). An entry ending
        # in "*" matches every session that starts with the text before it:
        # the trivial chrys purposes are stored as "{role}/{id}", so "pet/*"
        # covers every pet request (issue #376).
        "forced_routing_sessions": [
            "dsh-pet",
            "approval_judge/*",
            "context_recall/*",
            "pet/*",
            "session_title/*",
        ],
    },
    "encryption": {"emp_token_secret_key": ""},
    "tokenizer": {"enabled": False},
    "cmdb": {"enabled": False, "dummy": True, "refresh_interval_between_ips_seconds": 1},
    "database": {
        "host": "localhost",
        "port": 5432,
        "user": "postgres",
        "password": "postgres",
        "name": "postgres",
        "sslmode": "disable",
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


# Environment variables that override a string setting: (variable, section path, key).
_ENV_STRING_OVERRIDES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("LLM_ROUTER_LOG_PATH", (), "log_path"),
    ("EMP_TOKEN_SECRET_KEY", ("encryption",), "emp_token_secret_key"),
    ("DB_HOST", ("database",), "host"),
    ("DB_PORT", ("database",), "port"),
    ("DB_USER", ("database",), "user"),
    ("DB_PASSWORD", ("database",), "password"),
    ("DB_NAME", ("database",), "name"),
    ("DB_SSLMODE", ("database",), "sslmode"),
    ("PREFIX_CACHE_PRIMARY_MATCH_THRESHOLD", ("prefix_cache",), "primary_match_threshold"),
    ("PREFIX_CACHE_SECONDARY_MATCH_THRESHOLD", ("prefix_cache",), "secondary_match_threshold"),
    ("REDIS_HOST", ("prefix_cache", "redis"), "host"),
    ("REDIS_PASSWORD", ("prefix_cache", "redis"), "password"),
)

# Environment variables that override an integer setting: (variable, section path, key).
# A value that is not an integer leaves the configured value in place.
_ENV_INT_OVERRIDES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("VIP_PORT", ("server",), "vip_port"),
    ("PREFIX_CACHE_MAX_PREFIX_CHARS", ("prefix_cache",), "max_prefix_chars"),
    # Either spelling sets prefix_block_chars; the later one wins when both are set.
    ("PREFIX_CACHE_BLOCK_CHARS", ("prefix_cache",), "prefix_block_chars"),
    ("PREFIX_CACHE_PREFIX_BLOCK_CHARS", ("prefix_cache",), "prefix_block_chars"),
    ("REDIS_PORT", ("prefix_cache", "redis"), "port"),
    ("REDIS_DB", ("prefix_cache", "redis"), "db"),
)


def load_config() -> dict[str, Any]:
    config_path = Path(os.environ.get("LLM_ROUTER_CONFIG", BASE_DIR / "config.yaml"))
    config = _load_yaml_config(config_path)
    _apply_env_overrides(config)
    return config


def _load_yaml_config(config_path: Path) -> dict[str, Any]:
    """The YAML file at ``config_path`` ({} when absent) deep-merged over the defaults."""
    data: dict[str, Any] = {}
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    return _deep_merge(DEFAULT_CONFIG, data)


def _apply_env_overrides(config: dict[str, Any]) -> None:
    """Environment variables win over the file (and the defaults)."""
    prefix_cache = config.setdefault("prefix_cache", {})
    prefix_cache.setdefault("redis", {})
    for env_key, path, key in _ENV_STRING_OVERRIDES:
        if env_key in os.environ:
            _override(config, path, key, os.environ[env_key])
    for env_key, path, key in _ENV_INT_OVERRIDES:
        value = _env_int(env_key)
        if value is not None:
            _override(config, path, key, value)
    http_port = _env_int("HTTP_PORT")
    if http_port is not None:
        _override(config, ("server",), "bind", f"0.0.0.0:{http_port}")


def _override(config: dict[str, Any], path: tuple[str, ...], key: str, value: Any) -> None:
    """Set ``config[*path][key]``, creating the sections on the way."""
    section = config
    for name in path:
        section = section.setdefault(name, {})
    section[key] = value


def _env_int(name: str) -> int | None:
    """The integer in environment variable ``name``; ``None`` when unset or not an integer."""
    try:
        return int(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return None


APP_CONFIG = load_config()
