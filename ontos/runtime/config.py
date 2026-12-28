"""Runtime configuration.

Environment-driven. Nothing sensitive should live in config files at rest;
secrets come from the deploy environment (KMS-decrypted in production).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import SplitResult, parse_qs, quote, unquote, urlsplit


@dataclass(frozen=True, repr=False)
class StorageConfig:
    """Parsed storage override from the CLI ``--storage`` URL."""

    backend: str
    path: Path | None = None
    neo4j_uri: str | None = None
    neo4j_user: str | None = None
    neo4j_password: str | None = None
    neo4j_database: str | None = None
    postgres_url: str | None = field(default=None, repr=False)
    postgres_schema: str | None = None

    def __repr__(self) -> str:
        """Diagnostic representation that never exposes credentials."""
        return (
            "StorageConfig("
            f"backend={self.backend!r}, "
            f"path={self.path!r}, "
            f"neo4j_uri={self.neo4j_uri!r}, "
            f"neo4j_user={self.neo4j_user!r}, "
            f"neo4j_password={'***' if self.neo4j_password is not None else None!r}, "
            f"neo4j_database={self.neo4j_database!r}, "
            f"postgres_url={'***' if self.postgres_url is not None else None!r}, "
            f"postgres_schema={self.postgres_schema!r}"
            ")"
        )

    @classmethod
    def from_url(cls, url: str) -> StorageConfig:
        """Parse the storage URL grammar defined by issue #37."""
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()

        if scheme == "networkx":
            if parsed.netloc:
                raise ValueError("networkx storage URL must not include a host")
            if parsed.query or parsed.fragment:
                raise ValueError("networkx storage URL must not include query or fragment")

            if not parsed.path:
                return cls(backend="networkx")

            return cls(
                backend="networkx",
                path=Path(unquote(parsed.path)).expanduser(),
            )

        if scheme in {"postgres", "postgresql", "postgresql+asyncpg"}:
            return cls._from_postgres_url(url, parsed)

        if scheme not in {"neo4j", "neo4j+ssc", "bolt+s"}:
            raise ValueError(
                f"unsupported storage URL scheme {scheme!r}; "
                "expected networkx, neo4j, neo4j+ssc, bolt+s, "
                "postgres, postgresql, or postgresql+asyncpg"
            )

        if parsed.query or parsed.fragment:
            raise ValueError("Neo4j storage URL must not include query or fragment")

        if parsed.hostname is None:
            raise ValueError("Neo4j storage URL requires a host")

        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Neo4j storage URL has an invalid port") from exc

        database = unquote(parsed.path.lstrip("/"))
        if not database or "/" in database:
            raise ValueError("Neo4j storage URL requires exactly one database name")

        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"

        authority = host if port is None else f"{host}:{port}"
        neo4j_uri = f"{scheme}://{authority}"

        return cls(
            backend="neo4j",
            neo4j_uri=neo4j_uri,
            neo4j_user=unquote(parsed.username) if parsed.username is not None else None,
            neo4j_password=(unquote(parsed.password) if parsed.password is not None else None),
            neo4j_database=database,
        )

    @classmethod
    def _from_postgres_url(cls, url: str, parsed: SplitResult) -> StorageConfig:
        split = parsed
        if split.fragment:
            raise ValueError("Postgres storage URL must not include a fragment")
        if split.hostname is None:
            raise ValueError("Postgres storage URL requires a host")
        try:
            port = split.port
        except ValueError as exc:
            raise ValueError("Postgres storage URL has an invalid port") from exc

        database = unquote(split.path.lstrip("/"))
        if not database or "/" in database:
            raise ValueError("Postgres storage URL requires exactly one database name")

        query = parse_qs(split.query, keep_blank_values=False)
        unknown = set(query) - {"schema"}
        if unknown:
            raise ValueError(
                "Postgres storage URL only supports the schema query parameter"
            )
        schema_values = query.get("schema", [])
        if len(schema_values) > 1:
            raise ValueError("Postgres storage URL schema must appear once")
        schema = schema_values[0] if schema_values else None

        host = split.hostname
        if host is not None and ":" in host:
            host = f"[{host}]"
        authority_host = host or ""
        userinfo = ""
        if split.username is not None:
            userinfo = quote(unquote(split.username), safe="")
            if split.password is not None:
                userinfo += f":{quote(unquote(split.password), safe='')}"
            userinfo += "@"
        netloc = f"{userinfo}{authority_host}"
        if port is not None:
            netloc = f"{netloc}:{port}"
        postgres_url = f"postgresql+asyncpg://{netloc}/{database}"
        return cls(
            backend="postgres",
            postgres_url=postgres_url,
            postgres_schema=schema,
        )


@dataclass(frozen=True)
class RuntimeConfig:
    storage_backend: str
    storage_path: Path | None
    neo4j_uri: str | None
    neo4j_user: str
    neo4j_password: str | None = field(repr=False)
    neo4j_database: str
    audit_db_url: str
    audit_signing_key_env: str
    listen_host: str
    listen_port: int
    ontology_path: Path | None
    postgres_url: str | None = field(default=None, repr=False)
    postgres_schema: str = "ontos"
    # #69: MCP caller authentication. Defaults keep programmatic
    # constructions (tests, embedders) on the asserted-identity path.
    auth_mode: str = "none"
    auth_issuer: str | None = None
    auth_audience: str | None = None
    auth_jwks_uri: str | None = None
    auth_public_key_file: Path | None = None
    auth_algorithm: str = "RS256"
    auth_required_scopes: tuple[str, ...] = ()
    allow_unauthenticated_bind: bool = False
    # #93: true when ONTOS_AUDIT_DB_URL is set explicitly. `audit_db_url`
    # always has a SQLite default, so it can't tell the two apart.
    audit_persistent: bool = False
    # #101: the `ask` tool's planner. "none" leaves `ask` disabled. Only the
    # local Ollama backend is offered, so planning prompts stay in the VPC.
    planner_backend: str = "none"
    planner_model: str = "llama3.1:8b"
    planner_url: str = "http://localhost:11434"
    planner_timeout_s: float = 60.0
    # #119: default retrieval for MCP `search` and `ask`'s keyword seeds.
    # `substring` reverts to pre-0.11 behaviour.
    search_mode: str = "auto"
    # ENC-75: `strict` refuses startup without jwt + authz and rejects
    # writes with acl_ref=None. `off` preserves local/dev defaults.
    integration_mode: str = "off"

    # M3: Both directories are required to enable verified identity
    # migrations. No migration configuration preserves legacy behavior.
    migration_dir: Path | None = None
    ontology_history_dir: Path | None = None

    def with_storage_override(self, storage: StorageConfig) -> RuntimeConfig:
        """Return this runtime config with only storage settings overridden.

        CLI storage URL values win. Existing environment-derived values fill
        Neo4j credential gaps when the URL omits them. Non-storage runtime
        settings remain unchanged.
        """
        if storage.backend == "networkx":
            return replace(
                self,
                storage_backend="networkx",
                storage_path=storage.path,
            )

        if storage.backend == "neo4j":
            return replace(
                self,
                storage_backend="neo4j",
                storage_path=None,
                neo4j_uri=storage.neo4j_uri or self.neo4j_uri,
                neo4j_user=storage.neo4j_user or self.neo4j_user,
                neo4j_password=(
                    storage.neo4j_password
                    if storage.neo4j_password is not None
                    else self.neo4j_password
                ),
                neo4j_database=storage.neo4j_database or self.neo4j_database,
            )

        if storage.backend == "postgres":
            return replace(
                self,
                storage_backend="postgres",
                storage_path=None,
                postgres_url=storage.postgres_url or self.postgres_url,
                postgres_schema=storage.postgres_schema or self.postgres_schema,
            )

        raise ValueError(f"unsupported storage backend {storage.backend!r}")

    @classmethod
    def from_env(cls) -> RuntimeConfig:
        migration_raw = os.getenv("ONTOS_MIGRATIONS_DIR", "")
        history_raw = os.getenv("ONTOS_ONTOLOGY_HISTORY_DIR", "")

        if bool(migration_raw) != bool(history_raw):
            raise ValueError(
                "ONTOS_MIGRATIONS_DIR and ONTOS_ONTOLOGY_HISTORY_DIR must be configured together"
            )

        # ONTOS_STORAGE_PATH: unset or empty → None (in-memory). An
        # explicit path (with ~ expansion) persists the dev store.
        # No auto-default here on purpose — tests that build via
        # from_env() → build_store() must stay in-memory. The CLI
        # layer applies the "~/.ontos/dev-store.pkl" default.
        search_mode = os.getenv("ONTOS_SEARCH_MODE", "auto").strip().lower() or "auto"
        if search_mode not in ("auto", "substring", "lexical"):
            raise ValueError("ONTOS_SEARCH_MODE must be one of auto, substring, lexical")

        raw_path = os.getenv("ONTOS_STORAGE_PATH", "")
        storage_path = Path(raw_path).expanduser() if raw_path else None

        storage_backend = os.getenv("ONTOS_STORAGE_BACKEND", "").strip()
        if not storage_backend:
            storage_backend = os.getenv("ONTOS_GRAPH_BACKEND", "networkx").strip() or "networkx"

        from ontos.runtime.integration import integration_mode_from_env

        integration_mode = integration_mode_from_env()

        cfg = cls(
            storage_backend=storage_backend,
            storage_path=storage_path,
            neo4j_uri=os.getenv("NEO4J_URI"),
            neo4j_user=os.getenv("NEO4J_USER", "neo4j"),
            neo4j_password=os.getenv("NEO4J_PASSWORD"),
            neo4j_database=os.getenv("NEO4J_DATABASE", "neo4j"),
            postgres_url=os.getenv("ONTOS_GRAPH_DB_URL") or None,
            postgres_schema=os.getenv("ONTOS_GRAPH_SCHEMA", "ontos") or "ontos",
            audit_db_url=os.getenv(
                "ONTOS_AUDIT_DB_URL", "sqlite+aiosqlite:///./audit-logs/audit.sqlite"
            ),
            audit_signing_key_env=os.getenv(
                "ONTOS_AUDIT_SIGNING_KEY_ENV", "ONTOS_AUDIT_SIGNING_KEY"
            ),
            listen_host=os.getenv("ONTOS_LISTEN_HOST", "127.0.0.1"),
            listen_port=int(os.getenv("ONTOS_LISTEN_PORT", "8765")),
            ontology_path=(Path(p) if (p := os.getenv("ONTOS_ONTOLOGY_PATH")) else None),
            auth_mode=os.getenv("ONTOS_AUTH_MODE", "none"),
            auth_issuer=os.getenv("ONTOS_AUTH_ISSUER") or None,
            auth_audience=os.getenv("ONTOS_AUTH_AUDIENCE") or None,
            auth_jwks_uri=os.getenv("ONTOS_AUTH_JWKS_URI") or None,
            auth_public_key_file=(
                Path(k).expanduser() if (k := os.getenv("ONTOS_AUTH_PUBLIC_KEY_FILE")) else None
            ),
            auth_algorithm=os.getenv("ONTOS_AUTH_ALGORITHM", "RS256"),
            auth_required_scopes=tuple(
                s.strip()
                for s in os.getenv("ONTOS_AUTH_REQUIRED_SCOPES", "").split(",")
                if s.strip()
            ),
            allow_unauthenticated_bind=os.getenv("ONTOS_ALLOW_UNAUTHENTICATED_BIND") == "1",
            audit_persistent=bool(os.getenv("ONTOS_AUDIT_DB_URL")),
            planner_backend=os.getenv("ONTOS_PLANNER_BACKEND", "none").lower(),
            planner_model=os.getenv("ONTOS_PLANNER_MODEL", "llama3.1:8b"),
            planner_url=os.getenv("ONTOS_PLANNER_URL", "http://localhost:11434"),
            planner_timeout_s=float(os.getenv("ONTOS_PLANNER_TIMEOUT", "60")),
            search_mode=search_mode,
            migration_dir=(Path(migration_raw).expanduser() if migration_raw else None),
            ontology_history_dir=(Path(history_raw).expanduser() if history_raw else None),
            integration_mode=integration_mode,
        )
        from ontos.runtime.integration import enforce_integration_mode

        enforce_integration_mode(cfg)
        return cfg
