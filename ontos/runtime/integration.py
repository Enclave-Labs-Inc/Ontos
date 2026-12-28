"""Fail-closed checks for Ontos running beside `enclave`.

Local and development defaults stay unchanged when the flag is off.
When `ONTOS_INTEGRATION_MODE=strict`, the process refuses to start
without verified caller identity and an active authorization backend,
and writes with `acl_ref=None` are rejected.
"""

from __future__ import annotations

import os

from ontos.runtime.config import RuntimeConfig

_ACTIVE_AUTHZ = frozenset({"inmemory", "openfga"})


def integration_mode_from_env() -> str:
    """Return the configured integration mode (`off` or `strict`)."""
    raw = os.getenv("ONTOS_INTEGRATION_MODE", "off").strip().lower() or "off"
    if raw not in ("off", "strict"):
        raise ValueError("ONTOS_INTEGRATION_MODE must be one of off, strict")
    return raw


def require_acl_writes(config: RuntimeConfig | None = None) -> bool:
    """Whether fact and entity writes must carry an `acl_ref`."""
    if config is not None:
        return config.integration_mode == "strict"
    return integration_mode_from_env() == "strict"


def enforce_integration_mode(config: RuntimeConfig) -> None:
    """Refuse startup when strict mode is missing jwt auth or authz.

    Called from config load and from `build_server` so a programmatic
    `RuntimeConfig` cannot skip the check.
    """
    if config.integration_mode != "strict":
        return
    if config.auth_mode != "jwt":
        raise RuntimeError(
            "ONTOS_INTEGRATION_MODE=strict requires ONTOS_AUTH_MODE=jwt"
        )
    backend = os.environ.get("ONTOS_AUTHZ_BACKEND", "").strip().lower()
    if backend not in _ACTIVE_AUTHZ:
        raise RuntimeError(
            "ONTOS_INTEGRATION_MODE=strict requires an active authz backend "
            "(ONTOS_AUTHZ_BACKEND=inmemory or openfga)"
        )
