"""Base PostgreSQL configuration using pydantic-settings."""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote

from ...base.engine import PoolClassStr

try:
    from pydantic import BaseModel, Field, SecretStr, model_validator
    from pydantic_settings import BaseSettings, SettingsConfigDict
except ImportError as _e:
    raise ImportError(
        "pydantic and pydantic-settings are required for this functionality. "
        "Install with: pip install 'sqlalchemy-foundation-kit[settings]'"
    ) from _e

PostgresIsolationLevel = Literal["READ UNCOMMITTED", "READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
PostgresJit = Literal["off", "on"]


class ConnectionSettings(BaseModel):
    """PostgreSQL connection configuration.

    Groups all connection-related parameters: host, port, credentials, and database name.

    Examples:
        >>> connection = ConnectionSettings(
        ...     host="localhost",
        ...     port=5432,
        ...     user="postgres",
        ...     password=SecretStr("secret"),
        ...     database="mydb",
        ... )
    """

    host: str = Field(default="localhost", description="PostgreSQL host")
    port: int = Field(default=5432, ge=1, le=65535, description="PostgreSQL port")
    user: str = Field(default="postgres", description="PostgreSQL user")
    password: SecretStr = Field(description="PostgreSQL password")
    database: str = Field(description="Database name")


class PoolSettings(BaseModel):
    """PostgreSQL connection pool configuration.

    Groups all connection pool-related parameters for SQLAlchemy engine.

    ``size``, ``max_overflow`` and ``timeout`` apply to the queue pools
    (``async_adapted_queue``, and ``fallback_async_adapted_queue`` on SQLAlchemy 2.0)
    and are not passed to any other pool. ``static`` is SQLAlchemy's ``StaticPool``: one
    connection shared by every session, which concurrent sessions cannot use safely -- for
    tests, never as a fixed-size pool. A fixed-size pool is ``async_adapted_queue`` with
    ``max_overflow=0``.

    Examples:
        >>> pool = PoolSettings(size=10, max_overflow=20)
        >>> fixed = PoolSettings(size=10, max_overflow=0)
    """

    kind: PoolClassStr = Field(
        default="async_adapted_queue",
        description="PostgreSQL pool implementation kind",
    )
    size: int = Field(default=10, ge=1, description="Connection pool size")
    max_overflow: int = Field(default=20, ge=0, description="Additional connections when pool is exhausted")
    pre_ping: bool = Field(default=True, description="Check connection health before use (pre-ping)")
    recycle: int = Field(default=3600, ge=-1, description="Recycle connections after N seconds")
    timeout: float = Field(
        default=30.0,
        ge=0,
        description="Seconds to wait before giving up on getting connection",
    )

    @model_validator(mode="after")
    def _validate_pool_settings(self) -> PoolSettings:
        """Validate pool configuration constraints."""
        if self.kind == "static" and self.size > 1:
            raise ValueError(
                f"size must be 1 for a static pool, got {self.size}: a static pool is one connection "
                "shared by every session. For a fixed-size pool use kind='async_adapted_queue' with max_overflow=0"
            )
        return self


class QuerySettings(BaseModel):
    """PostgreSQL query and performance configuration.

    Groups query execution, caching, and transaction isolation settings.

    Examples:
        >>> query = QuerySettings(echo=False, isolation_level="READ COMMITTED")
    """

    echo: bool = Field(default=False, description="Echo SQL queries")
    statement_cache_size: int = Field(default=0, ge=0, description="Statement cache size")
    prepared_statement_cache_size: int = Field(default=0, ge=0, description="Prepared statement cache size")
    isolation_level: PostgresIsolationLevel | None = Field(default=None, description="Transaction isolation level")


class BasePostgresConfig(BaseSettings):
    """Base PostgreSQL configuration.

    Organized configuration for PostgreSQL database connections with grouped settings.

    Attributes:
        connection: Connection parameters (host, port, credentials, database).
        pool: Connection pool configuration (size, overflow, timeouts).
        query: Query execution settings (echo, caching, isolation level).
        application_name: Application name for connection identification.
        db_schema: Optional PostgreSQL ``search_path`` — a schema, or a comma-separated
            list — applied to every transaction with ``SET LOCAL`` semantics.
        use_orjson_serialization: Serialize JSON / JSONB columns with orjson. Off by default:
            it needs the ``orjson`` extra, and orjson serializes some values (``datetime``,
            ``UUID``, ``Decimal``) that ``json.dumps`` rejects, and rejects some that it
            accepts (non-``str`` keys, integers outside the 64-bit range).
        jit: JIT compilation setting (off/on), sent as a startup parameter only when set.
            ``None`` (the default) sends nothing and leaves the server's own setting; a
            transaction-mode PgBouncer rejects the parameter unless it tracks it.
        metrics_enabled: Enable connection pool metrics collection.

    Examples:
        >>> config = BasePostgresConfig(
        ...     connection=ConnectionSettings(
        ...         host="localhost",
        ...         user="postgres",
        ...         password=SecretStr("secret"),
        ...         database="mydb",
        ...     ),
        ...     application_name="my-service",
        ... )
        >>> dsn = config.to_dsn()
        >>> host = config.connection.host
        >>> pool_size = config.pool.size
    """

    # Grouped configuration
    connection: ConnectionSettings = Field(description="PostgreSQL connection settings")
    pool: PoolSettings = Field(default_factory=PoolSettings, description="Connection pool settings")
    query: QuerySettings = Field(default_factory=QuerySettings, description="Query execution settings")

    # Top-level settings
    application_name: str = Field(description="Application name for PostgreSQL")
    db_schema: str | None = Field(
        default=None,
        description="PostgreSQL search_path (a schema or a comma-separated list), applied to every transaction",
    )
    use_orjson_serialization: bool = Field(
        default=False,
        description="Use orjson for JSON serialization (requires the orjson extra)",
    )
    jit: PostgresJit | None = Field(
        default=None,
        description="JIT setting (off/on), sent as a startup parameter only when set",
    )
    metrics_enabled: bool = Field(default=False, description="Enable PostgreSQL metrics")

    def __repr__(self) -> str:
        """Return representation with masked password."""
        return f"{self.__class__.__name__}(dsn={self.to_dsn(mask_password=True)!r})"

    def to_dsn(self, driver: str | None = "asyncpg", mask_password: bool = False) -> str:
        """Build PostgreSQL DSN for async connections.

        This library is async-only, so DSN always includes asyncpg driver by default.

        Args:
            driver: Driver name (default: 'asyncpg' for async connections).
                Pass None to omit driver suffix.
            mask_password: If True, the password will be masked (default: False).

        Returns:
            PostgreSQL connection string (e.g., 'postgresql+asyncpg://user:pass@host:5432/db').

        Examples:
            >>> config.to_dsn()
            'postgresql+asyncpg://user:secret@localhost:5432/mydb'
            >>> config.to_dsn(mask_password=True)
            'postgresql+asyncpg://user:**********@localhost:5432/mydb'
        """
        # Not quote_plus: a DSN reader decodes %20 to a space but keeps "+" as a plus sign.
        user = quote(self.connection.user, safe="")
        password = "**********" if mask_password else quote(self.connection.password.get_secret_value(), safe="")
        scheme = f"postgresql+{driver}" if driver else "postgresql"
        return f"{scheme}://{user}:{password}@{self.connection.host}:{self.connection.port}/{self.connection.database}"


class BasePostgresMigrationsConfig(BaseSettings):
    """Base configuration for PostgreSQL database migrations."""

    model_config = SettingsConfigDict(
        extra="ignore",
        env_nested_delimiter="__",
        case_sensitive=False,
    )

    postgres: BasePostgresConfig


__all__ = [
    "BasePostgresConfig",
    "BasePostgresMigrationsConfig",
    "ConnectionSettings",
    "PoolSettings",
    "QuerySettings",
]
