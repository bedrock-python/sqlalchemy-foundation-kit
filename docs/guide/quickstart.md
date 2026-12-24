# Quick Start

This guide will get you up and running with `sqlalchemy-foundation-kit` in 5 minutes.

## Installation

Install the library with the extras you need:

```bash
# Basic installation (core features only)
pip install sqlalchemy-foundation-kit

# With Pydantic settings (recommended)
pip install sqlalchemy-foundation-kit[settings]

# With Prometheus metrics
pip install sqlalchemy-foundation-kit[settings,metrics]

# With OpenTelemetry tracing
pip install sqlalchemy-foundation-kit[settings,telemetry]

# All features
pip install sqlalchemy-foundation-kit[all]
```

## Basic Usage

### 1. Define Your Configuration

Using `BasePostgresConfig` from `contrib.settings`:

```python
from pydantic import SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy_foundation_kit.contrib.settings import BasePostgresConfig

class Settings(BaseSettings):
    postgres: BasePostgresConfig = BasePostgresConfig(
        connection={
            "host": "localhost",
            "port": 5432,
            "user": "postgres",
            "password": SecretStr("secret"),
            "database": "mydb",
        },
        pool={
            "size": 10,
            "max_overflow": 20,
            "timeout": 30.0,
            "pre_ping": True,
        },
        query={
            "echo": False,
            "statement_cache_size": 0,
        },
        application_name="my-service",
    )

settings = Settings()
```

Or implement `PostgresSettingsProtocol` directly if you don't want `pydantic-settings`:

```python
from dataclasses import dataclass
from pydantic import SecretStr

@dataclass
class ConnectionSettings:
    host: str = "localhost"
    port: int = 5432
    user: str = "postgres"
    password: SecretStr = SecretStr("secret")
    database: str = "mydb"

@dataclass
class PoolSettings:
    kind: str = "async_adapted_queue"
    size: int = 10
    max_overflow: int = 20
    pre_ping: bool = True
    timeout: float = 30.0

@dataclass
class QuerySettings:
    echo: bool = False
    statement_cache_size: int = 0

@dataclass
class PostgresConfig:
    connection: ConnectionSettings = ConnectionSettings()
    pool: PoolSettings = PoolSettings()
    query: QuerySettings = QuerySettings()
    application_name: str = "my-service"
    
    def to_dsn(self) -> str:
        conn = self.connection
        password = conn.password.get_secret_value() if hasattr(conn.password, 'get_secret_value') else conn.password
        return f"postgresql+asyncpg://{conn.user}:{password}@{conn.host}:{conn.port}/{conn.database}"
```

### 2. Define ORM Models

Use `BaseTable` and `DatetimeColumnsMixin` for automatic naming conventions and timestamps:

```python
from uuid import UUID, uuid4
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_foundation_kit import BaseTable, DatetimeColumnsMixin

class UserDB(BaseTable, DatetimeColumnsMixin):
    """User ORM model."""
    __tablename__ = "users"
    __created_at_index__ = True  # Creates index on created_at

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(unique=True, index=True)
    username: Mapped[str]
    is_active: Mapped[bool] = mapped_column(default=True)

# DatetimeColumnsMixin provides:
# - created_at: Mapped[datetime] (server default now())
# - updated_at: Mapped[datetime] (server default now(), set to now() on every ORM update)
```

`now()` is the start of the transaction as a `timestamptz`, the same instant whatever the
session `TimeZone`. Up to 0.5.1 the default was `timezone('UTC', now())`, a `timestamp`
without zone that a session in another zone read as its local time, so `created_at` and
`updated_at` were off by the zone's UTC offset. The `onupdate` value comes from the model and
is right once you upgrade, but a table created on 0.5.1 or earlier keeps its column default
until a migration changes it:

```python
def upgrade() -> None:
    for column in ("created_at", "updated_at"):
        op.alter_column("users", column, server_default=sa.text("now()"))
```

Write it by hand: autogenerate does not find it even with `compare_server_default=True`,
because Alembic compares the two defaults by evaluating them on the server, and in a UTC
session they are equal. Rows written earlier from a session that was not on UTC stay shifted.

### 3. Create Session Manager

`AsyncSessionManager` handles connection pooling, health checks, and graceful shutdown:

```python
from sqlalchemy_foundation_kit import create_async_session_manager

async def main():
    # Create session manager
    session_manager = create_async_session_manager(settings.postgres)
    
    # Use transactional context
    async with session_manager.get_transaction() as session:
        user = UserDB(
            email="john@example.com",
            username="john_doe"
        )
        session.add(user)
        # Auto-commit on exit
        # Auto-rollback on exception
    
    # Close the pool, once nothing uses it any more
    await session_manager.aclose()
```

### 4. Use Unit of Work Pattern

The Unit of Work pattern ensures transactional consistency across multiple repository operations:

```python
from sqlalchemy_foundation_kit import (
    AsyncSQLAlchemyUnitOfWork,
    AsyncSQLAlchemyUowTransaction,
)

# 1. Define your transaction with repositories
class MyTransaction(AsyncSQLAlchemyUowTransaction):
    def __init__(self, session):
        super().__init__(session)
        self._users = None
    
    @property
    def users(self):
        """Lazy-loaded user repository."""
        if self._users is None:
            self._users = PostgresUserRepository(self.session)
        return self._users

# 2. Define repository (returns domain entities, not ORM models)
from uuid import UUID
from typing import Protocol

class User:  # Domain entity
    id: UUID
    email: str
    username: str

class UserRepository(Protocol):
    async def create(self, email: str, username: str) -> User: ...
    async def get_by_id(self, user_id: UUID) -> User | None: ...

class PostgresUserRepository:
    def __init__(self, session):
        self._session = session
    
    def _to_entity(self, db_model: UserDB) -> User:
        return User(
            id=db_model.id,
            email=db_model.email,
            username=db_model.username,
        )
    
    async def create(self, email: str, username: str) -> User:
        user_db = UserDB(email=email, username=username)
        self._session.add(user_db)
        await self._session.flush()
        return self._to_entity(user_db)
    
    async def get_by_id(self, user_id: UUID) -> User | None:
        result = await self._session.execute(
            select(UserDB).where(UserDB.id == user_id)
        )
        db_model = result.scalar_one_or_none()
        return self._to_entity(db_model) if db_model else None

# 3. Create UoW
class MyUnitOfWork(AsyncSQLAlchemyUnitOfWork[MyTransaction]):
    def __init__(self, session_maker):
        super().__init__(
            session_maker,
            transaction_factory=MyTransaction
        )

# 4. Use in application layer
class CreateUserUseCase:
    def __init__(self, uow: MyUnitOfWork):
        self._uow = uow
    
    async def execute(self, email: str, username: str) -> User:
        async with self._uow.transaction() as tx:
            # All operations in single transaction
            user = await tx.users.create(email=email, username=username)
            
            # Add outbox event in same transaction
            # await tx.outbox.create(UserCreatedEvent(...))
        
        return user  # Transaction auto-committed
```

## Complete Example

Here's a complete working example:

```python
from uuid import UUID, uuid4
from pydantic import SecretStr
from pydantic_settings import BaseSettings
from sqlalchemy import select
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_foundation_kit import (
    create_async_session_manager,
    AsyncSQLAlchemyUnitOfWork,
    AsyncSQLAlchemyUowTransaction,
    BaseTable,
    DatetimeColumnsMixin,
)
from sqlalchemy_foundation_kit.contrib.settings import BasePostgresConfig

# Configuration
class Settings(BaseSettings):
    postgres: BasePostgresConfig = BasePostgresConfig(
        connection={
            "host": "localhost",
            "port": 5432,
            "user": "postgres",
            "password": SecretStr("secret"),
            "database": "mydb",
        }
    )

settings = Settings()

# ORM Model
class UserDB(BaseTable, DatetimeColumnsMixin):
    __tablename__ = "users"
    __created_at_index__ = True

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    email: Mapped[str] = mapped_column(unique=True)
    username: Mapped[str]

# Domain Entity
class User:
    def __init__(self, id: UUID, email: str, username: str):
        self.id = id
        self.email = email
        self.username = username

# Repository
class PostgresUserRepository:
    def __init__(self, session):
        self._session = session
    
    def _to_entity(self, db_model: UserDB) -> User:
        return User(
            id=db_model.id,
            email=db_model.email,
            username=db_model.username,
        )
    
    async def create(self, email: str, username: str) -> User:
        user_db = UserDB(email=email, username=username)
        self._session.add(user_db)
        await self._session.flush()
        return self._to_entity(user_db)
    
    async def get_by_email(self, email: str) -> User | None:
        result = await self._session.execute(
            select(UserDB).where(UserDB.email == email)
        )
        db_model = result.scalar_one_or_none()
        return self._to_entity(db_model) if db_model else None

# Transaction
class MyTransaction(AsyncSQLAlchemyUowTransaction):
    def __init__(self, session):
        super().__init__(session)
        self._users = None
    
    @property
    def users(self):
        if self._users is None:
            self._users = PostgresUserRepository(self.session)
        return self._users

# Unit of Work
class MyUnitOfWork(AsyncSQLAlchemyUnitOfWork[MyTransaction]):
    def __init__(self, session_maker):
        super().__init__(session_maker, transaction_factory=MyTransaction)

# Use Case
class CreateUserUseCase:
    def __init__(self, uow: MyUnitOfWork):
        self._uow = uow
    
    async def execute(self, email: str, username: str) -> User:
        async with self._uow.transaction() as tx:
            existing = await tx.users.get_by_email(email)
            if existing:
                raise ValueError(f"User with email {email} already exists")
            
            user = await tx.users.create(email=email, username=username)
        
        return user

# Main application
async def main():
    # Create session manager
    session_manager = create_async_session_manager(settings.postgres)
    
    # Create UoW
    uow = MyUnitOfWork(session_manager.session_maker)
    
    # Create use case
    use_case = CreateUserUseCase(uow)
    
    # Execute
    try:
        user = await use_case.execute(
            email="john@example.com",
            username="john_doe"
        )
        print(f"Created user: {user.email}")
    except ValueError as e:
        print(f"Error: {e}")
    
    # Cleanup
    await session_manager.aclose()

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
```

## Next Steps

- **[Configuration](configuration.md)** — Learn about all configuration options
- **[Advanced Usage](advanced.md)** — Metrics, telemetry, DI, savepoints, advisory locks
- **[API Reference](../reference/index.md)** — Complete API documentation

## Common Patterns

### Health Check

The library ships the query (`DEFAULT_HEALTHCHECK_QUERY`), not a health-check method —
run it on a session:

```python
from sqlalchemy import text
from sqlalchemy_foundation_kit import DEFAULT_HEALTHCHECK_QUERY

async def health_check():
    """Check database connectivity."""
    try:
        async with session_manager.get_session() as session:
            await session.execute(text(DEFAULT_HEALTHCHECK_QUERY))
    except Exception:
        return {"database": "unhealthy"}
    return {"database": "healthy"}
```

### Graceful Shutdown

`aclose()` does not wait for running transactions. Stop taking new work, wait for the work
in progress, and close the manager last:

```python
import asyncio
import signal

async def main():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    # aclose() runs when the outer block exits
    async with create_async_session_manager(settings.postgres) as session_manager:
        uow = MyUnitOfWork(session_manager.session_maker)

        # The task group exits once every worker has returned
        async with asyncio.TaskGroup() as tasks:
            for _ in range(4):
                tasks.create_task(worker(uow, stop))

async def worker(uow: MyUnitOfWork, stop: asyncio.Event):
    while not stop.is_set():
        async with uow.transaction() as tx:
            await handle_next(tx)
```

See [Graceful Shutdown](advanced.md#graceful-shutdown) for what happens to a transaction
that is still running when the manager closes.

### Retry on Connection Error

`retry_async_connection` is a coroutine function, not a decorator. It retries a callable
that establishes or tests a connection — typically once, at startup:

```python
from sqlalchemy import text
from sqlalchemy_foundation_kit import (
    DEFAULT_HEALTHCHECK_QUERY,
    RetryConfig,
    retry_async_connection,
)

async def wait_for_database(session_manager: AsyncSessionManager) -> None:
    """Wait for PostgreSQL to accept connections, with exponential backoff."""
    async def connect() -> None:
        async with session_manager.get_session() as session:
            await session.execute(text(DEFAULT_HEALTHCHECK_QUERY))

    await retry_async_connection(
        connect_func=connect,
        service_name="PostgreSQL",
        config=RetryConfig(max_retries=5, retry_delay=1.0, max_backoff_delay=30.0),
    )
```

### Custom JSON Type

```python
from pydantic import BaseModel
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_foundation_kit import PydanticJSONB

class UserMetadata(BaseModel):
    theme: str
    language: str

class UserDB(BaseTable):
    __tablename__ = "users"
    
    id: Mapped[UUID] = mapped_column(primary_key=True)
    metadata: Mapped[UserMetadata] = mapped_column(
        PydanticJSONB(UserMetadata)
    )

# Usage
user = UserDB(
    metadata=UserMetadata(theme="dark", language="en")
)
# Automatically serialized to JSONB in database
```
