import logging
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.config import (
    YAZIO_API_BASE_URL_DEFAULT,
    YAZIO_SDK_CLIENT_ID_DEFAULT,
    YAZIO_SDK_CLIENT_SECRET_DEFAULT,
    YAZIO_SDK_USER_AGENT_DEFAULT,
    ProductionConfigurationError,
    Settings,
)


def valid_production_settings(**overrides) -> Settings:
    values = {
        "environment": "production",
        "database_url": (
            "postgresql+psycopg://calograph:"
            "strong-database-secret-7349@postgres:5432/calograph"
        ),
        "session_secret": "production-session-secret-0123456789abcdef",
        "rate_limit_secret": "production-rate-limit-secret-fedcba9876543210",
        "calograph_public_url": "https://nutrition.calograph.de",
        "cookie_secure": True,
        "trusted_hosts": "nutrition.calograph.de",
        "trusted_origins": "https://nutrition.calograph.de",
        "trusted_proxy_networks": "172.30.0.10/32",
        "enable_hsts": True,
        "credential_encryption_key": Fernet.generate_key().decode(),
        "mfa_encryption_key": Fernet.generate_key().decode(),
        "yazio_enabled": True,
        "yazio_sdk_client_secret": "test-only-yazio-sdk-secret",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)

def test_restore_test_settings_default_and_bounds() -> None:
    configured = Settings(_env_file=None, environment="development")
    assert configured.backup_restore_test_status_file == "/var/lib/calograph-backups/status/restore-test.json"
    assert configured.backup_restore_test_interval_days == 90
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="development", backup_restore_test_interval_days=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="development", backup_restore_test_interval_days=366)


def test_public_url_is_canonical_and_extends_request_allowlists() -> None:
    configured = Settings(
        _env_file=None,
        calograph_public_url="https://nutrition.example.test/",
        trusted_hosts="localhost",
        trusted_origins="http://localhost:8180",
        trusted_proxy_networks="172.18.0.0/16,127.0.0.1",
    )

    assert configured.calograph_public_url == "https://nutrition.example.test"
    assert configured.trusted_host_list == ["localhost", "nutrition.example.test"]
    assert configured.trusted_origin_list == [
        "http://localhost:8180",
        "https://nutrition.example.test",
    ]
    assert configured.trusted_proxy_networks == "172.18.0.0/16,127.0.0.1"


@pytest.mark.parametrize(
    "value",
    [
        "nutrition.example.test",
        "ftp://nutrition.example.test",
        "https://user:password@nutrition.example.test",
        "https://nutrition.example.test/subpath",
    ],
)
def test_public_url_rejects_non_origin_values(value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, calograph_public_url=value)


@pytest.mark.parametrize(
    "value",
    [
        "http://yzapi.yazio.com",
        "https://attacker.example.test",
        "https://yzapi.yazio.com:8443",
        "https://yzapi.yazio.com/v22",
    ],
)
def test_yazio_api_url_rejects_insecure_or_non_yazio_origins(value: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="development", yazio_api_base_url=value)


def test_proxy_networks_reject_wildcard_trust() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trusted_proxy_networks="*")


def test_environment_is_required(monkeypatch) -> None:
    monkeypatch.delenv("ENVIRONMENT")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_application_log_level_is_case_insensitive_and_bounded() -> None:
    configured = Settings(_env_file=None, environment="test", app_log_level="debug")
    assert configured.app_log_level == "DEBUG"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", app_log_level="trace")


def test_enabled_yazio_starts_without_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "YAZIO_PROVIDER",
        "YAZIO_NUTRITION_DOMAIN_WRITE_ENABLED",
        "YAZIO_SDK_CLIENT_ID",
        "YAZIO_SDK_CLIENT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)

    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=True,
    )

    assert configured.yazio_enabled is True
    assert configured.yazio_api_base_url == YAZIO_API_BASE_URL_DEFAULT
    assert configured.yazio_sdk_user_agent == YAZIO_SDK_USER_AGENT_DEFAULT
    assert configured.yazio_sdk_client_id == YAZIO_SDK_CLIENT_ID_DEFAULT
    assert configured.yazio_sdk_client_secret == YAZIO_SDK_CLIENT_SECRET_DEFAULT


@pytest.mark.parametrize("enabled", [False, True])
def test_yazio_selector_and_rollout_fields_are_absent(enabled: bool) -> None:
    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=enabled,
    )

    assert "yazio_provider" not in Settings.model_fields
    assert "yazio_nutrition_domain_write_enabled" not in Settings.model_fields
    assert "yazio_provider" not in configured.model_dump()
    assert "yazio_nutrition_domain_write_enabled" not in configured.model_dump()


@pytest.mark.parametrize("provider", ["legacy", "sdk", "garbage", ""])
@pytest.mark.parametrize("rollout", ["true", "false", "garbage"])
def test_stale_selector_and_rollout_environment_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    rollout: str,
) -> None:
    monkeypatch.setenv("YAZIO_PROVIDER", provider)
    monkeypatch.setenv("YAZIO_NUTRITION_DOMAIN_WRITE_ENABLED", rollout)

    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=True,
    )

    assert configured.yazio_enabled is True
    assert "yazio_provider" not in configured.model_dump()
    assert "yazio_nutrition_domain_write_enabled" not in configured.model_dump()


def test_yazio_disabled_allows_default_sdk_client_secret() -> None:
    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=False,
    )

    assert configured.yazio_sdk_client_secret == YAZIO_SDK_CLIENT_SECRET_DEFAULT


def test_yazio_sdk_environment_overrides_win(monkeypatch: pytest.MonkeyPatch) -> None:
    client_id_override = "synthetic-yazio-client-id-override"
    client_secret_override = "synthetic-yazio-client-secret-override"
    monkeypatch.setenv("YAZIO_SDK_CLIENT_ID", client_id_override)
    monkeypatch.setenv("YAZIO_SDK_CLIENT_SECRET", client_secret_override)

    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=True,
    )

    assert configured.yazio_sdk_client_id == client_id_override
    assert configured.yazio_sdk_client_secret == client_secret_override
    assert client_secret_override not in repr(configured)
    assert client_secret_override not in str(configured.model_dump())


def test_blank_sdk_environment_overrides_use_versioned_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YAZIO_SDK_CLIENT_ID", "")
    monkeypatch.setenv("YAZIO_SDK_CLIENT_SECRET", "   ")

    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=True,
    )

    assert configured.yazio_sdk_client_id == YAZIO_SDK_CLIENT_ID_DEFAULT
    assert configured.yazio_sdk_client_secret == YAZIO_SDK_CLIENT_SECRET_DEFAULT




def test_yazio_sdk_accepts_explicit_client_secret_without_exposing_it() -> None:
    secret = "test-only-yazio-sdk-secret"
    configured = Settings(
        _env_file=None,
        environment="development",
        yazio_enabled=True,
        yazio_sdk_client_secret=secret,
    )

    assert configured.yazio_sdk_client_secret == secret
    assert "yazio_sdk_client_secret" not in configured.model_dump()
    assert secret not in repr(configured)


def test_yazio_sdk_non_secret_defaults_are_internal_and_stable() -> None:
    configured = Settings(_env_file=None, environment="development")

    assert configured.yazio_enabled is False
    assert configured.yazio_api_base_url == YAZIO_API_BASE_URL_DEFAULT
    assert configured.yazio_sdk_user_agent == YAZIO_SDK_USER_AGENT_DEFAULT
    assert configured.yazio_sdk_client_id == YAZIO_SDK_CLIENT_ID_DEFAULT
    assert configured.yazio_sdk_client_secret == YAZIO_SDK_CLIENT_SECRET_DEFAULT


@pytest.mark.parametrize("proxy", ["", "http://proxy.invalid:8888", "https://proxy.invalid:8888",
                                   "http://synthetic-user:synthetic-password@proxy.invalid:8888"])
def test_yazio_proxy_accepts_selected_origins_without_exposing_credentials(proxy: str) -> None:
    configured = Settings(_env_file=None, environment="development", yazio_proxy_url=proxy)
    assert configured.yazio_proxy_url == proxy
    assert "yazio_proxy_url" not in configured.model_dump()
    assert "yazio_proxy_url" not in repr(configured)
    assert "synthetic-password" not in repr(configured)


@pytest.mark.parametrize("proxy", ["socks5://proxy.invalid:8888", "http://proxy.invalid/path",
                                   "http://proxy.invalid?token=synthetic-password",
                                   "file:///synthetic-password", "http://proxy.invalid/#fragment"])
def test_yazio_proxy_rejects_non_proxy_origins_without_echoing_input(proxy: str) -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, environment="development", yazio_proxy_url=proxy)
    assert "synthetic-password" not in str(caught.value)


def test_yazio_templates_and_compose_keep_sdk_credentials_optional() -> None:
    repository_roots = (
        Path(__file__).resolve().parents[2],
        Path("/workspace"),
    )
    repository_root = next(
        root for root in repository_roots if (root / ".env.example").exists()
    )
    development = (repository_root / ".env.example").read_text()
    production = (repository_root / ".env.production.example").read_text()
    compose = (repository_root / "docker-compose.yml").read_text()
    development_compose = (repository_root / "docker-compose-dev.yml").read_text()

    for content in (
        development,
        production,
        compose,
        development_compose,
    ):
        assert "YAZIO_PROVIDER" not in content
        assert "YAZIO_NUTRITION_DOMAIN_WRITE_ENABLED" not in content

    assert "YAZIO_ENABLED=true" in development
    assert "YAZIO_ENABLED=false" in production
    for content in (development, production):
        assert "YAZIO_SDK_CLIENT_SECRET=" not in content
        assert "YAZIO_SDK_CLIENT_ID=" not in content
    for content in (development, production):
        assert "YAZIO_API_BASE_URL" not in content
        assert "YAZIO_SDK_USER_AGENT" not in content
        assert "YAZIO_SDK_CLIENT_ID" not in content
    assert "YAZIO_ENABLED: ${YAZIO_ENABLED:-false}" in compose
    assert compose.count("YAZIO_SCHEDULER_ENABLED: ${YAZIO_SCHEDULER_ENABLED:-true}") == 1
    assert compose.count("YAZIO_SDK_CLIENT_ID: ${YAZIO_SDK_CLIENT_ID-}") == 1
    assert compose.count("YAZIO_SDK_CLIENT_SECRET: ${YAZIO_SDK_CLIENT_SECRET-}") == 1
    assert "${YAZIO_SDK_CLIENT_SECRET:-" not in compose
    assert "${YAZIO_SDK_CLIENT_SECRET:-" not in development_compose
    assert development_compose.count('YAZIO_ENABLED: ${YAZIO_ENABLED:-true}') == 1
    assert 'YAZIO_ENABLED: "true"' in development_compose
    assert 'YAZIO_SCHEDULER_ENABLED: "false"' in development_compose
    operational_defaults = {
        "YAZIO_SYNC_INTERVAL_HOURS": "6",
        "YAZIO_SYNC_DAYS": "7",
        "YAZIO_CONNECT_TIMEOUT_SECONDS": "3.05",
        "YAZIO_READ_TIMEOUT_SECONDS": "15",
        "YAZIO_LOGIN_DEADLINE_SECONDS": "25",
        "YAZIO_OPERATION_DEADLINE_SECONDS": "300",
        "YAZIO_REQUEST_WORKERS": "3",
        "YAZIO_RATE_LIMIT": "2",
        "YAZIO_RATE_LIMIT_WINDOW_SECONDS": "600",
        "YAZIO_MAX_PARALLEL_OPERATIONS": "2",
        "YAZIO_CIRCUIT_FAILURE_LIMIT": "5",
        "YAZIO_CIRCUIT_WINDOW_SECONDS": "600",
        "YAZIO_SCHEDULER_POLL_SECONDS": "60",
        "YAZIO_SCHEDULER_JITTER_MINUTES": "30",
    }
    for name, default in operational_defaults.items():
        assert f"{name}={default}" in development
        assert f"{name}={default}" in production
        assert f"{name}: ${{{name}:-{default}}}" in compose


def test_validation_errors_do_not_echo_sensitive_inputs() -> None:
    invalid_key = "not-a-valid-fernet-key-with-sensitive-content"

    with pytest.raises(ValidationError) as captured:
        Settings(
            _env_file=None,
            environment="development",
            credential_encryption_key=invalid_key,
        )

    assert invalid_key not in str(captured.value)


def test_pydantic_settings_debug_does_not_log_secret_values(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "synthetic-debug-secret-0123456789abcdef"
    monkeypatch.setenv("PYDANTIC_SETTINGS_DEBUG", "1")
    caplog.set_level(logging.DEBUG)

    configured = Settings(
        _env_file=None,
        environment="development",
        session_secret=secret,
    )

    assert configured.session_secret == secret
    assert secret not in caplog.text


def write_secret(path: Path, value: str | bytes) -> Path:
    path.write_bytes(value.encode() if isinstance(value, str) else value)
    return path


def clear_direct_secret_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in (
        "DATABASE_URL",
        "DATABASE_PASSWORD",
        "SESSION_SECRET",
        "RATE_LIMIT_SECRET",
        "CREDENTIAL_ENCRYPTION_KEY",
        "MFA_ENCRYPTION_KEY",
        "YAZIO_SDK_CLIENT_SECRET",
    ):
        monkeypatch.delenv(variable, raising=False)


def test_secret_files_are_loaded_and_database_url_is_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_direct_secret_environment(monkeypatch)
    database_password = "database password/with?#characters"
    credential_key = Fernet.generate_key().decode()
    mfa_key = Fernet.generate_key().decode()
    configured = Settings(
        _env_file=None,
        environment="development",
        database_host="database.internal",
        database_port=5544,
        database_name="nutrition",
        database_user="calograph-user",
        database_password_file=str(
            write_secret(tmp_path / "database-password", f"{database_password}\n")
        ),
        session_secret_file=str(
            write_secret(
                tmp_path / "session-secret",
                "session-secret-from-file-0123456789\n",
            )
        ),
        rate_limit_secret_file=str(
            write_secret(
                tmp_path / "rate-limit-secret",
                "rate-limit-secret-from-file-0123456789\r\n",
            )
        ),
        credential_encryption_key_file=str(
            write_secret(tmp_path / "credential-key", f"{credential_key}\n")
        ),
        mfa_encryption_key_file=str(
            write_secret(tmp_path / "mfa-key", f"{mfa_key}\n")
        ),
    )

    database_url = make_url(configured.database_url)
    assert database_url.host == "database.internal"
    assert database_url.port == 5544
    assert database_url.database == "nutrition"
    assert database_url.username == "calograph-user"
    assert database_url.password == database_password
    assert configured.session_secret == "session-secret-from-file-0123456789"
    assert configured.rate_limit_secret == "rate-limit-secret-from-file-0123456789"
    assert configured.credential_encryption_key == credential_key
    assert configured.mfa_encryption_key == mfa_key
    rendered = repr(configured)
    serialized = configured.model_dump()
    for sensitive_value in (
        database_password,
        configured.session_secret,
        configured.rate_limit_secret,
        credential_key,
        mfa_key,
        str(tmp_path),
    ):
        assert sensitive_value not in rendered
        assert sensitive_value not in str(serialized)
    for excluded_field in (
        "database_url",
        "database_password",
        "database_password_file",
        "session_secret",
        "session_secret_file",
        "rate_limit_secret",
        "rate_limit_secret_file",
        "credential_encryption_key",
        "credential_encryption_key_file",
        "mfa_encryption_key",
        "mfa_encryption_key_file",
    ):
        assert excluded_field not in serialized


@pytest.mark.parametrize(
    ("direct_field", "file_field", "direct_value"),
    [
        (
            "session_secret",
            "session_secret_file",
            "direct-session-secret-value-0123456789",
        ),
        (
            "rate_limit_secret",
            "rate_limit_secret_file",
            "direct-rate-limit-secret-0123456789",
        ),
        (
            "credential_encryption_key",
            "credential_encryption_key_file",
            Fernet.generate_key().decode(),
        ),
        (
            "mfa_encryption_key",
            "mfa_encryption_key_file",
            Fernet.generate_key().decode(),
        ),
        (
            "database_password",
            "database_password_file",
            "direct-database-password",
        ),
        (
            "database_url",
            "database_password_file",
            "postgresql+psycopg://calograph:direct-password@postgres/calograph",
        ),
    ],
)
def test_direct_and_file_secret_sources_are_rejected_without_leaking_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direct_field: str,
    file_field: str,
    direct_value: str,
) -> None:
    clear_direct_secret_environment(monkeypatch)
    secret_file = write_secret(tmp_path / "sensitive-path-name", "file-secret-value")

    with pytest.raises(ValidationError) as captured:
        Settings(
            _env_file=None,
            environment="development",
            **{
                direct_field: direct_value,
                file_field: str(secret_file),
            },
        )

    message = str(captured.value)
    assert direct_value not in message
    assert str(secret_file) not in message
    assert "file-secret-value" not in message


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"private-value\x00nul",
        b"\xff\xfe",
        b"x" * (16 * 1024 + 1),
    ],
)
def test_invalid_secret_files_fail_without_leaking_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
) -> None:
    clear_direct_secret_environment(monkeypatch)
    secret_file = write_secret(tmp_path / "database-password", content)

    with pytest.raises(ValidationError) as captured:
        Settings(
            _env_file=None,
            environment="development",
            database_password_file=str(secret_file),
        )

    message = str(captured.value)
    assert str(secret_file) not in message
    assert "private-value" not in message
    assert "x" * 64 not in message


def test_scheduler_production_validation_only_requires_its_own_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_direct_secret_environment(monkeypatch)
    database_secret = write_secret(
        tmp_path / "database-password",
        "scheduler-database-password-0123456789",
    )
    credential_secret = write_secret(
        tmp_path / "credential-key",
        Fernet.generate_key(),
    )
    rate_limit_secret = write_secret(
        tmp_path / "rate-limit-secret",
        "scheduler-rate-limit-secret-0123456789",
    )
    configured = Settings(
        _env_file=None,
        environment="production",
        database_password_file=str(database_secret),
        credential_encryption_key_file=str(credential_secret),
        rate_limit_secret_file=str(rate_limit_secret),
        yazio_enabled=True,
        yazio_sdk_client_secret="test-only-yazio-sdk-secret",
    )

    configured.validate_runtime_security("scheduler")
    with pytest.raises(ProductionConfigurationError):
        configured.validate_runtime_security("backend")


def test_scheduler_rejects_default_rate_limit_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_direct_secret_environment(monkeypatch)
    configured = Settings(
        _env_file=None,
        environment="production",
        database_password_file=str(
            write_secret(
                tmp_path / "database-password",
                "scheduler-database-password-0123456789",
            )
        ),
        credential_encryption_key_file=str(
            write_secret(tmp_path / "credential-key", Fernet.generate_key())
        ),
        yazio_enabled=True,
        yazio_sdk_client_secret="test-only-yazio-sdk-secret",
    )

    with pytest.raises(ProductionConfigurationError, match="RATE_LIMIT_SECRET"):
        configured.validate_runtime_security("scheduler")


@pytest.mark.parametrize("role", ["backend", "scheduler"])
def test_production_withings_requires_credential_encryption_key(role: str) -> None:
    configured = valid_production_settings(
        yazio_enabled=False, withings_enabled=True, credential_encryption_key="",
    )
    with pytest.raises(ProductionConfigurationError, match="CREDENTIAL_ENCRYPTION_KEY"):
        configured.validate_runtime_security(role)


@pytest.mark.parametrize("role", ["backend", "scheduler"])
def test_production_withings_accepts_configured_credential_encryption_key(role: str) -> None:
    configured = valid_production_settings(yazio_enabled=False, withings_enabled=True)
    configured.validate_runtime_security(role)


def test_valid_production_configuration_passes_runtime_check() -> None:
    valid_production_settings().validate_runtime_security()
def test_default_production_upload_budget_covers_two_global_slots() -> None:
    configured = valid_production_settings()

    assert configured.backend_tmpfs_bytes == 2 * 512 * 1024 * 1024 + 16 * 1024 * 1024
    configured.validate_runtime_security()


def test_production_rejects_tmpfs_budget_below_two_global_upload_slots() -> None:
    configured = valid_production_settings(backend_tmpfs_bytes=600 * 1024 * 1024)

    with pytest.raises(ProductionConfigurationError, match="2 concurrent uploads"):
        configured.validate_runtime_security()

def test_production_upload_budget_scales_with_nginx_limit() -> None:
    nginx_max_upload_bytes = 768 * 1024 * 1024
    configured = valid_production_settings(
        nginx_max_upload_bytes=nginx_max_upload_bytes,
        backend_tmpfs_bytes=2 * nginx_max_upload_bytes + 16 * 1024 * 1024,
    )

    configured.validate_runtime_security()




@pytest.mark.parametrize(
    "proxy_network",
    ["172.30.0.0/24", "172.18.0.0/16", "2001:db8::/64"],
)
def test_production_rejects_proxy_subnets(proxy_network: str) -> None:
    configured = valid_production_settings(trusted_proxy_networks=proxy_network)

    with pytest.raises(ProductionConfigurationError, match="exact proxy IP"):
        configured.validate_runtime_security()


@pytest.mark.parametrize(
    "proxy_address",
    ["172.30.0.10/32", "2001:db8::10/128"],
)
def test_production_accepts_exact_proxy_addresses(proxy_address: str) -> None:
    configured = valid_production_settings(trusted_proxy_networks=proxy_address)

    configured.validate_runtime_security()


def test_production_backend_requires_dedicated_mfa_encryption_key() -> None:
    configured = valid_production_settings(mfa_encryption_key="")

    with pytest.raises(ProductionConfigurationError, match="MFA_ENCRYPTION_KEY"):
        configured.validate_runtime_security("backend")


def test_development_configuration_allows_local_http() -> None:
    configured = Settings(
        _env_file=None,
        environment="development",
        calograph_public_url="http://localhost:8180",
        cookie_secure=False,
        enable_hsts=False,
    )

    configured.validate_runtime_security()


def test_unsafe_production_configuration_reports_all_variable_names() -> None:
    secret = "CHANGE_ME_AT_LEAST_32_RANDOM_CHARACTERS"
    configured = valid_production_settings(
        database_url="postgresql+psycopg://calograph:calograph@postgres:5432/calograph",
        session_secret=secret,
        rate_limit_secret=secret,
        calograph_public_url="http://localhost:8180",
        cookie_secure=False,
        trusted_hosts="wrong.example.org",
        trusted_origins="https://wrong.example.org",
        trusted_proxy_networks="127.0.0.1/32",
        enable_hsts=False,
        credential_encryption_key="",
        mfa_encryption_key="",
        max_upload_bytes=50 * 1024 * 1024,
        max_json_payload_bytes=60 * 1024 * 1024,
        max_zip_uncompressed_bytes=40 * 1024 * 1024,
        nginx_max_upload_bytes=50 * 1024 * 1024,
        backend_tmpfs_bytes=60 * 1024 * 1024,
    )

    with pytest.raises(ProductionConfigurationError) as captured:
        configured.validate_runtime_security()

    message = str(captured.value)
    for variable in (
        "CALOGRAPH_PUBLIC_URL",
        "COOKIE_SECURE",
        "ENABLE_HSTS",
        "TRUSTED_HOSTS",
        "TRUSTED_ORIGINS",
        "TRUSTED_PROXY_NETWORKS",
        "SESSION_SECRET",
        "RATE_LIMIT_SECRET",
        "DATABASE_URL",
        "CREDENTIAL_ENCRYPTION_KEY",
        "MFA_ENCRYPTION_KEY",
        "MAX_JSON_PAYLOAD_BYTES",
        "MAX_ZIP_UNCOMPRESSED_BYTES",
        "NGINX_MAX_UPLOAD_BYTES",
        "BACKEND_TMPFS_BYTES",
    ):
        assert variable in message
    assert secret not in message

def test_daily_shadow_settings_default_and_bounds() -> None:
    configured = Settings(_env_file=None, environment="test")

    assert configured.analytics_daily_shadow_read_enabled is False
    assert configured.analytics_daily_shadow_max_days == 31

    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", analytics_daily_shadow_max_days=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test", analytics_daily_shadow_max_days=367)


def test_daily_shadow_settings_load_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANALYTICS_DAILY_SHADOW_READ_ENABLED", "true")
    monkeypatch.setenv("ANALYTICS_DAILY_SHADOW_MAX_DAYS", "42")

    configured = Settings(_env_file=None, environment="test")

    assert configured.analytics_daily_shadow_read_enabled is True
    assert configured.analytics_daily_shadow_max_days == 42
