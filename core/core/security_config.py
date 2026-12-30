"""Fail-closed parsing and validation for deployment security settings.

This module deliberately never includes configured values in exception messages.
"""

from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured


class DjangoEnvironment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


_MIN_SECRET_BYTES = 50
TEST_ONLY_SECRET_KEY = "test-only-django-secret-8xP4vQ9mN2kL7sR5wT1yH6cB3dF0gJ8a"
TEST_ONLY_JWT_ACCESS_SECRET = "test-only-access-secret-4qW8eR2tY6uI0oP3aS7dF1gH5jK9lZ2x"
TEST_ONLY_JWT_REFRESH_SECRET = "test-only-refresh-secret-9mN3bV7cX1zA5sD8fG2hJ6kL0pQ4wE7r"
_WEAK_SECRET_MARKERS = (
    "django-insecure",
    "change-me",
    "changeme",
    "placeholder",
    "your-secret",
    "replace-this",
    "replace_",
    "replace-with",
    "example-secret",
    "test-only",
)
_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def parse_environment(value: str | None) -> DjangoEnvironment:
    if not isinstance(value, str) or not value.strip():
        raise ImproperlyConfigured("DJANGO_ENV is required.")
    try:
        return DjangoEnvironment(value.strip().lower())
    except ValueError as exc:
        raise ImproperlyConfigured(
            "DJANGO_ENV must be one of: development, test, production."
        ) from exc


def parse_bool(value: str | bool | None, *, setting_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ImproperlyConfigured(f"{setting_name} must be explicitly set to true or false.")
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ImproperlyConfigured(f"{setting_name} must be explicitly set to true or false.")



def validate_debug(value: str | bool | None, *, production: bool) -> bool:
    debug = parse_bool(value, setting_name="DEBUG")
    if production and debug:
        raise ImproperlyConfigured("DEBUG must be false in production.")
    return debug


def validate_secret(value: str | None, *, setting_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ImproperlyConfigured(f"{setting_name} is required.")
    encoded = value.encode("utf-8")
    lowered = value.lower()
    if (
        len(encoded) < _MIN_SECRET_BYTES
        or len(set(value)) < 16
        or any(marker in lowered for marker in _WEAK_SECRET_MARKERS)
        or value != value.strip()
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise ImproperlyConfigured(
            f"{setting_name} does not meet the minimum secret quality policy."
        )
    return value


def validate_signing_secrets(
    *,
    secret_key: str,
    access_secret: str,
    refresh_secret: str,
) -> tuple[str, str, str]:
    values = {
        "SECRET_KEY": validate_secret(secret_key, setting_name="SECRET_KEY"),
        "JWT_ACCESS_SECRET": validate_secret(
            access_secret, setting_name="JWT_ACCESS_SECRET"
        ),
        "JWT_REFRESH_SECRET": validate_secret(
            refresh_secret, setting_name="JWT_REFRESH_SECRET"
        ),
    }
    if len(set(values.values())) != len(values):
        raise ImproperlyConfigured(
            "SECRET_KEY, JWT_ACCESS_SECRET and JWT_REFRESH_SECRET must be distinct."
        )
    return (
        values["SECRET_KEY"],
        values["JWT_ACCESS_SECRET"],
        values["JWT_REFRESH_SECRET"],
    )


def _normalize_host(host: str, *, setting_name: str, production: bool) -> str:
    candidate = host.strip().rstrip(".").lower()
    if (
        not candidate
        or "*" in candidate
        or any(char in candidate for char in ("/", "\\", "@", "?", "#"))
        or candidate.startswith(".")
    ):
        raise ImproperlyConfigured(f"{setting_name} contains an invalid host.")

    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        if ":" in candidate:
            raise ImproperlyConfigured(f"{setting_name} contains an invalid host.")
        try:
            ascii_host = candidate.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ImproperlyConfigured(f"{setting_name} contains an invalid host.") from exc
        labels = ascii_host.split(".")
        if not labels or any(not _DNS_LABEL.fullmatch(label) for label in labels):
            raise ImproperlyConfigured(f"{setting_name} contains an invalid host.")
        if production and len(labels) < 2:
            raise ImproperlyConfigured(f"{setting_name} must contain public hostnames.")
        normalized = ascii_host
    else:
        if production and (
            address.is_loopback
            or address.is_unspecified
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
        ):
            raise ImproperlyConfigured(f"{setting_name} cannot contain a non-public IP address.")
        normalized = str(address)

    if production and normalized in {"localhost"}:
        raise ImproperlyConfigured(f"{setting_name} cannot contain localhost.")
    if production and normalized.endswith(".localhost"):
        raise ImproperlyConfigured(f"{setting_name} cannot contain localhost hosts.")
    return normalized


def parse_allowed_hosts(
    value: str | None,
    *,
    production: bool,
) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        raise ImproperlyConfigured("ALLOWED_HOSTS must be explicitly configured.")
    raw_hosts = [item.strip() for item in value.split(",")]
    if any(not item for item in raw_hosts):
        raise ImproperlyConfigured("ALLOWED_HOSTS contains an empty host.")
    hosts = [
        _normalize_host(item, setting_name="ALLOWED_HOSTS", production=production)
        for item in raw_hosts
    ]
    if len(set(hosts)) != len(hosts):
        raise ImproperlyConfigured("ALLOWED_HOSTS contains duplicate hosts.")
    return hosts


def parse_csrf_trusted_origins(
    value: str | None,
    *,
    production: bool,
) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        if production:
            raise ImproperlyConfigured(
                "CSRF_TRUSTED_ORIGINS must be explicitly configured in production."
            )
        return []

    origins: list[str] = []
    for item in (part.strip() for part in value.split(",")):
        if not item:
            raise ImproperlyConfigured("CSRF_TRUSTED_ORIGINS contains an empty origin.")
        try:
            parsed = urlsplit(item)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ImproperlyConfigured(
                "CSRF_TRUSTED_ORIGINS contains an invalid origin."
            ) from exc

        if (
            parsed.scheme not in {"http", "https"}
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or "*" in item
            or (port == 0)
            or (production and parsed.scheme != "https")
        ):
            raise ImproperlyConfigured(
                "CSRF_TRUSTED_ORIGINS contains an invalid origin."
            )

        normalized_host = _normalize_host(
            hostname,
            setting_name="CSRF_TRUSTED_ORIGINS",
            production=production,
        )
        origin_host = (
            f"[{normalized_host}]" if ":" in normalized_host else normalized_host
        )
        normalized = f"{parsed.scheme}://{origin_host}"
        if port is not None:
            normalized = f"{normalized}:{port}"
        origins.append(normalized)

    if len(set(origins)) != len(origins):
        raise ImproperlyConfigured("CSRF_TRUSTED_ORIGINS contains duplicate origins.")
    return origins


def production_database_ssl_options(
    *,
    sslmode: str | None,
    root_certificate: str | None,
) -> dict[str, str]:
    if not isinstance(sslmode, str) or not sslmode.strip():
        raise ImproperlyConfigured("PGDB_SSLMODE is required in production.")
    mode = sslmode.strip().lower()
    if mode not in {"verify-full", "verify-ca"}:
        raise ImproperlyConfigured(
            "PGDB_SSLMODE must be verify-full or verify-ca in production."
        )
    if not isinstance(root_certificate, str) or not root_certificate.strip():
        raise ImproperlyConfigured("PGDB_SSLROOTCERT is required in production.")
    certificate_path = Path(root_certificate).expanduser()
    if not certificate_path.is_file():
        raise ImproperlyConfigured("PGDB_SSLROOTCERT must reference a readable CA file.")
    return {"sslmode": mode, "sslrootcert": str(certificate_path)}


def required_production_http_settings(
    environ: Mapping[str, str],
) -> dict[str, object]:
    redirect = parse_bool(
        environ.get("SECURE_SSL_REDIRECT"),
        setting_name="SECURE_SSL_REDIRECT",
    )
    session_secure = parse_bool(
        environ.get("SESSION_COOKIE_SECURE"),
        setting_name="SESSION_COOKIE_SECURE",
    )
    csrf_secure = parse_bool(
        environ.get("CSRF_COOKIE_SECURE"),
        setting_name="CSRF_COOKIE_SECURE",
    )
    raw_hsts = environ.get("SECURE_HSTS_SECONDS")
    try:
        hsts_seconds = int(raw_hsts) if raw_hsts is not None else -1
    except (TypeError, ValueError) as exc:
        raise ImproperlyConfigured("SECURE_HSTS_SECONDS must be an integer.") from exc
    if hsts_seconds < 0:
        raise ImproperlyConfigured("SECURE_HSTS_SECONDS must be explicitly configured.")
    if hsts_seconds != 0:
        raise ImproperlyConfigured(
            "HSTS activation requires an approved and verified TLS topology."
        )
    if not session_secure or not csrf_secure:
        raise ImproperlyConfigured(
            "SESSION_COOKIE_SECURE and CSRF_COOKIE_SECURE must be true in production."
        )
    return {
        "SECURE_SSL_REDIRECT": redirect,
        "SECURE_HSTS_SECONDS": 0,
        "SESSION_COOKIE_SECURE": True,
        "CSRF_COOKIE_SECURE": True,
        "SECURE_PROXY_SSL_HEADER": None,
    }


def resolve_signing_secrets(
    environment: DjangoEnvironment,
    *,
    secret_key: str | None,
    access_secret: str | None,
    refresh_secret: str | None,
) -> tuple[str, str, str]:
    if environment is DjangoEnvironment.TEST:
        return (
            TEST_ONLY_SECRET_KEY,
            TEST_ONLY_JWT_ACCESS_SECRET,
            TEST_ONLY_JWT_REFRESH_SECRET,
        )
    return validate_signing_secrets(
        secret_key=secret_key,
        access_secret=access_secret,
        refresh_secret=refresh_secret,
    )
