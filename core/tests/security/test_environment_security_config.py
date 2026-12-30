from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured

from core.security_config import (
    DjangoEnvironment,
    TEST_ONLY_JWT_ACCESS_SECRET,
    TEST_ONLY_JWT_REFRESH_SECRET,
    TEST_ONLY_SECRET_KEY,
    parse_allowed_hosts,
    parse_csrf_trusted_origins,
    parse_environment,
    production_database_ssl_options,
    required_production_http_settings,
    resolve_signing_secrets,
    validate_debug,
    validate_secret,
    validate_signing_secrets,
)


def strong_secret(seed: str) -> str:
    return f"{seed}-A9f4!K2mQ7vR5xP8dT3nB6cH1jL0sW7zX3-8qL2pR5mV9cT1xZ6"


def test_invalid_django_env_rejected() -> None:
    for value in (None, "", " ", "prod", "staging"):
        with pytest.raises(ImproperlyConfigured):
            parse_environment(value)


def test_missing_production_secret_rejected() -> None:
    with pytest.raises(ImproperlyConfigured, match="SECRET_KEY is required"):
        validate_secret(None, setting_name="SECRET_KEY")


def test_weak_production_secret_rejected() -> None:
    with pytest.raises(ImproperlyConfigured):
        validate_secret("django-insecure-short", setting_name="SECRET_KEY")


def test_debug_true_rejected_in_production() -> None:
    with pytest.raises(ImproperlyConfigured, match="DEBUG must be false"):
        validate_debug("true", production=True)
    assert validate_debug("false", production=True) is False


def test_production_requires_explicit_allowed_hosts() -> None:
    with pytest.raises(ImproperlyConfigured):
        parse_allowed_hosts(None, production=True)


def test_empty_allowed_hosts_rejected() -> None:
    for value in ("", " ", "example.com,,shop.example.com"):
        with pytest.raises(ImproperlyConfigured):
            parse_allowed_hosts(value, production=True)


def test_wildcard_allowed_host_rejected() -> None:
    for value in ("*", "*.example.com", "shop.*.com"):
        with pytest.raises(ImproperlyConfigured):
            parse_allowed_hosts(value, production=True)


def test_production_allowed_hosts_reject_localhost_and_malformed_hosts() -> None:
    for value in ("localhost", "api.localhost", "bad host.example", "https://shop.example"):
        with pytest.raises(ImproperlyConfigured):
            parse_allowed_hosts(value, production=True)


def test_invalid_csrf_origin_rejected() -> None:
    for value in (
        "shop.example.com",
        "http://shop.example.com",
        "https://*.example.com",
        "https://user:pass@example.com",
        "https://example.com/path",
        "https://example.com:bad",
    ):
        with pytest.raises(ImproperlyConfigured):
            parse_csrf_trusted_origins(value, production=True)


def test_production_csrf_origins_require_explicit_https_origin() -> None:
    with pytest.raises(ImproperlyConfigured):
        parse_csrf_trusted_origins(None, production=True)
    assert parse_csrf_trusted_origins(
        "https://shop.example.com,https://admin.example.com:8443",
        production=True,
    ) == [
        "https://shop.example.com",
        "https://admin.example.com:8443",
    ]


def test_jwt_access_secret_required() -> None:
    with pytest.raises(ImproperlyConfigured, match="JWT_ACCESS_SECRET is required"):
        resolve_signing_secrets(
            DjangoEnvironment.PRODUCTION,
            secret_key=strong_secret("django-key"),
            access_secret=None,
            refresh_secret=strong_secret("refresh"),
        )


def test_jwt_refresh_secret_required() -> None:
    with pytest.raises(ImproperlyConfigured, match="JWT_REFRESH_SECRET is required"):
        resolve_signing_secrets(
            DjangoEnvironment.PRODUCTION,
            secret_key=strong_secret("django-key"),
            access_secret=strong_secret("access"),
            refresh_secret=None,
        )


def test_test_only_secrets_are_rejected_outside_test_environment() -> None:
    with pytest.raises(ImproperlyConfigured):
        validate_secret(TEST_ONLY_SECRET_KEY, setting_name="SECRET_KEY")


def test_jwt_secrets_must_be_distinct() -> None:
    secret_key = strong_secret("shared-key")
    with pytest.raises(ImproperlyConfigured, match="must be distinct"):
        validate_signing_secrets(
            secret_key=secret_key,
            access_secret=secret_key,
            refresh_secret=strong_secret("refresh"),
        )
    with pytest.raises(ImproperlyConfigured, match="must be distinct"):
        validate_signing_secrets(
            secret_key=strong_secret("django-key"),
            access_secret=strong_secret("same-jwt"),
            refresh_secret=strong_secret("same-jwt"),
        )


def test_jwt_secrets_must_not_fallback_to_secret_key() -> None:
    shared = strong_secret("shared")
    with pytest.raises(ImproperlyConfigured, match="must be distinct"):
        validate_signing_secrets(
            secret_key=shared,
            access_secret=shared,
            refresh_secret=strong_secret("refresh"),
        )


def test_test_environment_uses_test_only_secrets() -> None:
    configured = (
        strong_secret("production-key"),
        strong_secret("production-access"),
        strong_secret("production-refresh"),
    )
    resolved = resolve_signing_secrets(
        DjangoEnvironment.TEST,
        secret_key=configured[0],
        access_secret=configured[1],
        refresh_secret=configured[2],
    )
    assert resolved == (
        TEST_ONLY_SECRET_KEY,
        TEST_ONLY_JWT_ACCESS_SECRET,
        TEST_ONLY_JWT_REFRESH_SECRET,
    )
    assert set(resolved).isdisjoint(configured)


def test_production_database_sslmode_required() -> None:
    with pytest.raises(ImproperlyConfigured, match="PGDB_SSLMODE is required"):
        production_database_ssl_options(sslmode=None, root_certificate="/ca.crt")


def test_production_database_sslmode_rejects_prefer(tmp_path) -> None:
    ca_file = tmp_path / "ca.crt"
    ca_file.write_text("test-only CA placeholder")
    with pytest.raises(ImproperlyConfigured):
        production_database_ssl_options(
            sslmode="prefer",
            root_certificate=str(ca_file),
        )


def test_production_database_ssl_requires_existing_ca_file(tmp_path) -> None:
    with pytest.raises(ImproperlyConfigured):
        production_database_ssl_options(
            sslmode="verify-full",
            root_certificate=str(tmp_path / "missing-ca.crt"),
        )


def test_production_database_ssl_accepts_explicit_verified_policy(tmp_path) -> None:
    ca_file = tmp_path / "ca.crt"
    ca_file.write_text("test-only CA placeholder")
    assert production_database_ssl_options(
        sslmode="verify-full",
        root_certificate=str(ca_file),
    ) == {"sslmode": "verify-full", "sslrootcert": str(ca_file)}


def test_production_http_security_requires_explicit_configuration() -> None:
    with pytest.raises(ImproperlyConfigured):
        required_production_http_settings({})
    settings = required_production_http_settings(
        {
            "SECURE_SSL_REDIRECT": "false",
            "SECURE_HSTS_SECONDS": "0",
            "SESSION_COOKIE_SECURE": "true",
            "CSRF_COOKIE_SECURE": "true",
        }
    )
    assert settings["SECURE_HSTS_SECONDS"] == 0
    assert settings["SECURE_PROXY_SSL_HEADER"] is None


def test_production_hsts_requires_tls_topology_approval() -> None:
    with pytest.raises(ImproperlyConfigured, match="TLS topology"):
        required_production_http_settings(
            {
                "SECURE_SSL_REDIRECT": "false",
                "SECURE_HSTS_SECONDS": "31536000",
                "SESSION_COOKIE_SECURE": "true",
                "CSRF_COOKIE_SECURE": "true",
            }
        )


def test_secrets_are_not_exposed_in_errors_or_logs(caplog) -> None:
    sensitive = "django-insecure-Sensitive-Value-Do-Not-Expose-9xQ4vT7mK2pL5nR8"
    with pytest.raises(ImproperlyConfigured) as exc_info:
        validate_secret(sensitive, setting_name="JWT_ACCESS_SECRET")
    assert sensitive not in str(exc_info.value)
    assert sensitive not in caplog.text
