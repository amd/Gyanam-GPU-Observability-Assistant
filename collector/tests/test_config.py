# Copyright (c) 2026 Advanced Micro Devices, Inc. All rights reserved.
# SPDX-License-Identifier: MIT
"""Tests for configuration loading and env overrides."""

import pytest
from src.config import AppConfig, load_config, load_yaml_config


def test_ui_password_env_overrides_hash(monkeypatch):
    from src.api.auth import verify_password

    monkeypatch.setenv("UI_PASSWORD", "Sup3r-Secret!")
    monkeypatch.setenv("UI_USERNAME", "operator")
    app_config, _ = load_config()
    assert app_config.ui.auth.username == "operator"
    # The env password is bcrypt-hashed and verifies; it's no longer the default.
    assert verify_password("Sup3r-Secret!", app_config.ui.auth.password_hash)
    assert not verify_password("changeme", app_config.ui.auth.password_hash)


def test_unresolved_env_var_in_config_raises(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("influxdb:\n  url: ${DEFINITELY_UNSET_VAR}\n")
    monkeypatch.delenv("DEFINITELY_UNSET_VAR", raising=False)
    with pytest.raises(ValueError, match="Unresolved environment variable"):
        load_yaml_config(str(cfg))


def test_resolved_env_var_in_config_ok(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("influxdb:\n  url: ${SOME_SET_VAR}\n")
    monkeypatch.setenv("SOME_SET_VAR", "http://h:8086")
    data = load_yaml_config(str(cfg))
    assert data["influxdb"]["url"] == "http://h:8086"


def test_alerts_defaults():
    cfg = AppConfig()
    assert cfg.alerts.enabled is True
    assert cfg.alerts.severities == ["Critical", "Warning"]
    assert cfg.alerts.baseline_pull_enabled is True
    assert cfg.alerts.baseline_repull_interval_minutes == 60


def test_load_yaml_config_returns_dict():
    # /app/config/config.yaml is mounted in the test runner.
    data = load_yaml_config("/app/config/config.yaml")
    assert isinstance(data, dict)
    assert "polling" in data


def test_load_config_env_override_influxdb(monkeypatch):
    monkeypatch.setenv("INFLUXDB_URL", "http://example:8086")
    monkeypatch.setenv("INFLUXDB_BUCKET", "custom_bucket")
    app_config, settings = load_config()
    assert app_config.influxdb.url == "http://example:8086"
    assert app_config.influxdb.bucket == "custom_bucket"


def test_settings_reads_alerts_database_url(monkeypatch):
    monkeypatch.setenv("ALERTS_DATABASE_URL", "postgresql+asyncpg://u:p@pg/db")
    _app, settings = load_config()
    assert settings.alerts_database_url == "postgresql+asyncpg://u:p@pg/db"



def test_mcp_enabled_env_overrides_yaml_default(monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "true")
    app_config, _ = load_config()
    assert app_config.mcp.enabled is True


def test_mcp_enabled_unset_keeps_yaml_default(monkeypatch):
    # No MCP_ENABLED in env; config.yaml has mcp.enabled: false.
    # (Explicitly delenv so a developer's exported env can't leak in.)
    monkeypatch.delenv("MCP_ENABLED", raising=False)
    app_config, _ = load_config()
    assert app_config.mcp.enabled is False


def test_mcp_enabled_false_env_does_not_enable(monkeypatch):
    monkeypatch.setenv("MCP_ENABLED", "false")
    app_config, _ = load_config()
    assert app_config.mcp.enabled is False


def test_mcp_bundle_url_base_env_override(monkeypatch):
    monkeypatch.setenv("MCP_BUNDLE_URL_BASE", "http://gyanam.example.com/")
    app_config, _ = load_config()
    assert app_config.mcp.bundle_url_base == "http://gyanam.example.com"
    assert app_config.mcp.bundle_url_ttl_seconds > 0


def test_batch_size_zero_env_keeps_yaml_default(monkeypatch):
    # 0 means "use config.yaml default" — override must NOT apply.
    monkeypatch.setenv("INFLUXDB_BATCH_SIZE", "0")
    app_config, _ = load_config()
    assert app_config.influxdb.batch_size > 0


def test_alerts_severities_must_not_be_empty():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(alerts={"severities": []})


def test_alerts_severities_reject_unknown():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(alerts={"severities": ["Critical", "Bogus"]})


def test_location_token_field_validator():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(location={"token_rules": [{"pattern": ".*", "field": "not-a-field"}]})


def test_shard_ttl_must_exceed_claim_interval():
    from pydantic import ValidationError
    # membership_ttl (5s) < 2 * claim_interval (20s) → must raise
    with pytest.raises(ValidationError):
        AppConfig(
            sharding={
                "enabled": True,
                "claim_interval_seconds": 10.0,
                "membership_ttl_seconds": 5.0,
                "lease_ttl_seconds": 75.0,
            }
        )


def test_shard_lease_ttl_must_exceed_claim_interval():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(
            sharding={
                "enabled": True,
                "claim_interval_seconds": 10.0,
                "lease_ttl_seconds": 5.0,
                "membership_ttl_seconds": 75.0,
            }
        )


def test_collector_balance_invalid_warns_and_keeps_default(monkeypatch):
    monkeypatch.setenv("COLLECTOR_BALANCE", "bogus")
    app_config, _ = load_config()
    assert app_config.sharding.balance == "dynamic"


def test_agent_settings_defaults():
    cfg = AppConfig()
    assert cfg.agent.enabled is False
    assert cfg.agent.url == "http://agent:8082"
    assert cfg.collected_logs.collection_queue_size == 1
    assert cfg.collected_logs.collection_queue_ttl_seconds == 300

    assert cfg.collected_logs.task_timeout == 1200
    assert cfg.collected_logs.download_timeout == 1200


# ---- env overrides driving load_config branches ----

def test_env_override_influxdb_write_settings(monkeypatch):
    monkeypatch.setenv("INFLUXDB_URL", "http://override:8086")
    monkeypatch.setenv("INFLUXDB_ORG", "myorg")
    monkeypatch.setenv("INFLUXDB_BUCKET", "bkt")
    monkeypatch.setenv("INFLUXDB_BATCH_SIZE", "1234")
    monkeypatch.setenv("INFLUXDB_WRITE_TIMEOUT_MS", "9876")
    monkeypatch.setenv("INFLUXDB_MAX_CONCURRENT_WRITES", "7")
    monkeypatch.setenv("INFLUXDB_FLUSH_INTERVAL_SECONDS", "3")
    app_config, _ = load_config()
    assert app_config.influxdb.url == "http://override:8086"
    assert app_config.influxdb.org == "myorg"
    assert app_config.influxdb.bucket == "bkt"
    assert app_config.influxdb.batch_size == 1234
    assert app_config.influxdb.write_timeout_ms == 9876
    assert app_config.influxdb.max_concurrent_writes == 7
    assert app_config.influxdb.flush_interval_seconds == 3


def test_env_override_alert_settings(monkeypatch):
    monkeypatch.setenv("ALERT_WEBHOOK_BASE_URL", "https://wh.example.com/hook")
    monkeypatch.setenv("ALERT_ENABLE_WEBHOOK_FALLBACK", "true")
    monkeypatch.setenv("ALERT_FORCE_WEBHOOK_MODE", "1")
    app_config, _ = load_config()
    assert app_config.alerts.webhook_base_url == "https://wh.example.com/hook"
    assert app_config.alerts.enable_webhook_fallback is True
    assert app_config.alerts.force_webhook_mode is True


def test_env_override_sharding(monkeypatch):
    monkeypatch.setenv("COLLECTOR_SHARDING", "true")
    monkeypatch.setenv("MAX_TARGETS_PER_SHARD", "120")
    monkeypatch.setenv("COLLECTOR_BALANCE", "static")
    app_config, _ = load_config()
    assert app_config.sharding.enabled is True
    assert app_config.sharding.max_targets_per_shard == 120
    assert app_config.sharding.balance == "static"


def test_env_override_alert_fallback_false(monkeypatch):
    monkeypatch.setenv("ALERT_ENABLE_WEBHOOK_FALLBACK", "false")
    app_config, _ = load_config()
    assert app_config.alerts.enable_webhook_fallback is False


def test_shard_membership_ttl_above_lease_raises():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(
            sharding={
                "enabled": True,
                "claim_interval_seconds": 10.0,
                "membership_ttl_seconds": 90.0,
                "lease_ttl_seconds": 75.0,
            }
        )


def test_load_yaml_config_missing_file_returns_empty(tmp_path):
    assert load_yaml_config(str(tmp_path / "nope.yaml")) == {}


def test_internal_service_token_no_key(monkeypatch):
    from src.config import internal_service_token
    _reset_config_globals(monkeypatch)
    monkeypatch.setenv("ENCRYPTION_KEY", "")
    assert internal_service_token() is None


def test_internal_service_token_with_key(monkeypatch):
    import hashlib
    from src.config import internal_service_token
    _reset_config_globals(monkeypatch)
    monkeypatch.setenv("ENCRYPTION_KEY", "k3y")
    assert internal_service_token() == hashlib.sha256(
        b"gyanam-internal-v1:k3y"
    ).hexdigest()


def test_get_collector_id_uses_env(monkeypatch):
    from src.config import get_collector_id
    _reset_config_globals(monkeypatch)
    monkeypatch.setenv("COLLECTOR_ID", "collector-2")
    assert get_collector_id() == "collector-2"


def _reset_config_globals(monkeypatch):
    """Force get_settings()/get_config() to reload from env on next call."""
    import src.config as config_module
    monkeypatch.setattr(config_module, "_config", None)
    monkeypatch.setattr(config_module, "_settings", None)


def test_internal_service_token_conf_globals(monkeypatch):
    import hashlib
    from src.config import internal_service_token
    _reset_config_globals(monkeypatch)
    monkeypatch.setenv("ENCRYPTION_KEY", "sekrit")
    assert internal_service_token() == hashlib.sha256(
        b"gyanam-internal-v1:sekrit"
    ).hexdigest()


def test_get_collector_id_hostname_fallback(monkeypatch):
    import socket
    from src.config import get_collector_id
    _reset_config_globals(monkeypatch)
    monkeypatch.delenv("COLLECTOR_ID", raising=False)
    assert get_collector_id() == socket.gethostname()
