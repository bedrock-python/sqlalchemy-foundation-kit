# Advanced Usage

This guide covers advanced features: Unit of Work patterns, observability (metrics and tracing), dependency injection, advisory locks, and connection management.

## Unit of Work (UoW)

The Unit of Work pattern ensures that all repository operations within a transaction either succeed together or fail together, maintaining data consistency.

### Basic UoW Usage

```python
from sqlalchemy_foundation_kit import (
    AsyncSQLAlchemyUnitOfWork,
    AsyncSQLAlchemyUowTransaction,
)

# 1. Define transaction with repositories
class MyTransaction(AsyncSQLAlchemyUowTransaction):
    def __init__(self, session):
        super().__init__(session)
        self._users = None
        self._orders = None
    
    @property
    def users(self):
        """Lazy-loaded user repository."""
        if self._users is None:
            self._users = PostgresUserRepository(self.session)
        return self._users
    
    @property
    def orders(self):
        """Lazy-loaded order repository."""
        if self._orders is None:
            self._orders = PostgresOrderRepository(self.session)
        return self._orders

# 2. Create UoW
class MyUnitOfWork(AsyncSQLAlchemyUnitOfWork[MyTransaction]):
    def __init__(self, session_maker):
        super().__init__(
            session_maker,
            transaction_factory=MyTransaction,
            flush_before_commit=True,  # Flush before commit (default)
        )

# 3. Use in application layer
async with uow.transaction() as tx:
    user = await tx.users.create(email="user@example.com")
    order = await tx.orders.create(user_id=user.id, total=100.0)
    # Both operations committed together
    # Auto-rollback on exception
```

**A failed commit is the caller's to log.** When the flush or the commit fails, the
transaction is rolled back and the exception reaches the caller unchanged. The library
does not log it: the message of an `IntegrityError` holds the statement's parameters and
PostgreSQL's `DETAIL: Key (email)=(...)` line, which are row values. Log what you need
where you handle it, at a level you choose:

```python
from sqlalchemy.exc import IntegrityError

try:
    async with uow.transaction() as tx:
        await tx.users.create(email=email)
except IntegrityError as exc:
    cause = exc.orig.__cause__  # the asyncpg exception
    logger.warning(
        "user insert rejected",
        extra={"sqlstate": exc.orig.sqlstate, "constraint": getattr(cause, "constraint_name", None)},
    )
    raise
```

`str(exc)` has the full text, DETAIL and parameters included, when you are debugging
locally. `create_async_engine(..., hide_parameters=True)` removes the parameters from it,
not the DETAIL line.

### Isolation Levels

Control transaction isolation for consistency vs. performance tradeoffs:

```python
from sqlalchemy_foundation_kit import IsolationLevel

# Default (READ COMMITTED) - good for most cases
async with uow.transaction() as tx:
    user = await tx.users.get_by_id(user_id)

# REPEATABLE READ - prevents non-repeatable reads
async with uow.transaction(isolation_level=IsolationLevel.REPEATABLE_READ) as tx:
    user = await tx.users.get_by_id(user_id)
    # Same user will always have the same data within this transaction

# SERIALIZABLE - strongest consistency guarantees
async with uow.transaction(isolation_level=IsolationLevel.SERIALIZABLE) as tx:
    user = await tx.users.get_by_id(user_id)
    balance = await tx.accounts.get_balance(user.account_id)
    # Full transactional isolation, may retry on conflicts

# String format also works
async with uow.transaction(isolation_level="READ COMMITTED") as tx:
    # ...
```

**Isolation Levels:**

- `READ_UNCOMMITTED` — Allows dirty reads (rarely used)
- `READ_COMMITTED` — Default, prevents dirty reads
- `REPEATABLE_READ` — Prevents non-repeatable reads, snapshot isolation
- `SERIALIZABLE` — Strongest guarantees, may have serialization failures

The level is set on the connection this block checks out, so it applies to this
transaction and leaves the engine alone. It has to be set before the transaction starts,
which means the block's transaction opens as the context manager is entered. To set a level for every
session instead, pass `isolation_level=` to `AsyncSessionManager` or set
`QuerySettings.isolation_level`.

### Read-Only Queries

`query()` runs the block in one `READ ONLY` transaction and rolls it back on exit:

```python
async with uow.query() as qx:
    users = await qx.users.list_all(limit=100)
    # Rolled back on exit; nothing to commit

# With isolation level
async with uow.query(isolation_level=IsolationLevel.REPEATABLE_READ) as qx:
    users = await qx.users.list_all()
```

PostgreSQL enforces the `READ ONLY`: an `INSERT`, `UPDATE`, `DELETE`, DDL statement or
`nextval()` inside the block fails with SQLSTATE 25006. Reads, `SET LOCAL` /
`set_config` and advisory locks work. Being a transaction, the block holds every lock it
takes — the `AccessShareLock` on each table it read, which makes an `ALTER TABLE` on that
table wait — until it exits, fixes `now()` at its first statement, and leaves the
connection `idle in transaction` across any `await` that is not a query. Behind a
transaction-mode PgBouncer it holds one server connection from its first statement to its
exit. Keep the block to the reads.

### Manual Transaction Control

For complex scenarios where you need explicit commit control:

```python
async with uow.managed_session() as (tx, session):
    try:
        user = await tx.users.create(email="user@example.com")
        
        # Conditional logic
        if should_create_profile:
            profile = await tx.profiles.create(user_id=user.id)
        
        # Manual commit
        await session.commit()
    except Exception:
        # Manual rollback
        await session.rollback()
        raise
```

### Savepoints (Partial Failure Inside a Transaction)

On PostgreSQL a single failed statement aborts the *whole* transaction: every later statement on
the connection fails until rollback — including the ones you would use to record which step failed.
A batch that processes independent items in one transaction therefore loses all of them to the
first bad one, and cannot even write down which one it was.

`tx.savepoint()` narrows that blast radius to a block. On exception the block's changes are rolled
back, the exception propagates so *you* decide what a failed item means, and the surrounding
transaction stays usable:

```python
async with uow.transaction() as tx:
    for event in await tx.outbox.list_pending():
        try:
            async with tx.savepoint():
                await handle(event)
                await tx.outbox.mark_processed(event.id)
        except Exception as exc:
            # Runs on a healthy transaction: only the savepoint was rolled back, not the batch
            await tx.outbox.mark_failed(event.id, reason=str(exc))
    # Processed events and failure records are committed together
```

`savepoint()` is available on every `AsyncSQLAlchemyUowTransaction` — no mixin required — and
yields nothing, so application code never touches SQLAlchemy. Use it inside `transaction()` or
`managed_session()`. Savepoints nest: a `savepoint()` inside another rolls back only the inner block.

If your use cases type their transaction as a `Protocol` rather than the concrete class, declare
the capability with `SupportsSavepoint`, the same way `SupportsAdvisoryLock` works:

```python
from typing import Protocol
from sqlalchemy_foundation_kit import SupportsSavepoint

class OutboxTransaction(SupportsSavepoint, Protocol):
    outbox: OutboxRepository

async def drain(tx: OutboxTransaction) -> None:
    for event in await tx.outbox.list_pending():
        async with tx.savepoint():
            ...
```

## Advisory Locks

PostgreSQL advisory locks prevent concurrent execution of critical sections:

```python
from sqlalchemy_foundation_kit import (
    PostgresAdvisoryLockMixin,
    try_advisory_xact_lock,
)

# Option 1: Mixin for transaction class
class MyTransaction(AsyncSQLAlchemyUowTransaction, PostgresAdvisoryLockMixin):
    # Inherits try_advisory_lock method
    pass

async with uow.transaction() as tx:
    # Try to acquire lock
    if await tx.try_advisory_lock("process_payments"):
        # Only one transaction can hold this lock
        await tx.process_payments()
    else:
        # Lock held by another transaction, skip
        logger.info("Payment processing already in progress")

# Option 2: Direct lock usage
async with session_manager.get_transaction() as session:
    if await try_advisory_xact_lock(session, "unique_job"):
        # Critical section
        await process_unique_job()
```

**Lock Keys:**

- **String keys** — Hashed to integers with BLAKE2b: `"process_payments"`, `"user:123"`.
  The hash is reproducible, so every replica of a service turns the same string into the
  same lock. The key changes between library versions only if this page says so.
- **Integer keys** — Used directly: `123456`, `user.id`. Values outside PostgreSQL's
  `bigint` range are wrapped into it.

**Lock Types:**

- **Transaction-scoped** (`pg_try_advisory_xact_lock`) — Released automatically at transaction end
- **Session-scoped** — Manual release required (not recommended)

**Use Cases:**

- Prevent duplicate background job execution
- Coordinate distributed locks across services
- Rate limiting per user/resource
- Ensure single-writer for critical operations

```python
# Example: Idempotent background job
class ProcessPaymentsUseCase:
    async def execute(self):
        async with self._uow.transaction() as tx:
            # Only one instance can process payments at a time
            if not await tx.try_advisory_lock("process_payments"):
                logger.info("Another instance is processing payments")
                return
            
            # Process pending payments
            pending = await tx.payments.list_pending()
            for payment in pending:
                await tx.payments.process(payment.id)
```

## Observability

### Prometheus Metrics

Track connection pool health and query performance:

```bash
pip install sqlalchemy-foundation-kit[metrics]
```

```python
from sqlalchemy_foundation_kit.contrib.metrics import PostgresMetrics

# Create metrics collector. `prefix` is the only argument; it is prepended with an
# underscore and must match ^[a-zA-Z_][a-zA-Z0-9_]*$.
metrics = PostgresMetrics(prefix="myapp")

# Pass to session manager
session_manager = create_async_session_manager(
    settings.postgres,
    metrics=metrics,
)
```

**Collected Metrics:**

| Metric | Type | Description |
|--------|------|-------------|
| `myapp_postgres_db_pool_size` | Gauge | Configured `pool_size` (0 for a pool without a queue) |
| `myapp_postgres_db_pool_checked_out` | Gauge | Connections currently in use |
| `myapp_postgres_db_pool_overflow` | Gauge | Open connections over `pool_size`, within `max_overflow` |
| `myapp_postgres_db_connection_checkout_wait_seconds` | Histogram | Time a caller **waited** for a connection |
| `myapp_postgres_db_connection_held_duration_seconds` | Histogram | Time a caller **held** a connection, checkout to checkin |
| `myapp_postgres_db_connection_checkout_duration_seconds` | Histogram | Deprecated alias of the held duration — see below |
| `myapp_postgres_db_connection_errors_total` | Counter | Database errors by type (`error_type` label) |
| `myapp_postgres_db_connection_timeouts_total` | Counter | Timeouts acquiring a connection: pool checkout timeouts and connect timeouts. A statement timeout is an error, not one of these |

Without a `prefix` the names are `postgres_db_pool_size` and so on.

The three gauges are read from the pool when Prometheus scrapes, not sampled from pool
events, so an idle pool reports `checked_out` 0 instead of whatever its last burst left
behind. A custom metrics object gets the same by implementing `PoolStatsFunctionRecorder`;
one that only implements `record_pool_stats` is sampled on checkout and checkin, and lags
one return behind.

**Wait or held — they are not the same number.** The wait is the time spent inside
`pool.connect()` before a connection is handed out: the queue wait, plus the pre-ping and
the connect handshake when the pool has to grow. It is the metric that predicts a pool
outage — it climbs while the pool saturates, and turns into
`connection_timeouts_total` when the wait in the pool's own queue crosses `pool_timeout`.
A caller that gives up earlier, because its own deadline cancels it, records its wait too, but
is not counted as a timeout: with request deadlines shorter than `pool_timeout`, alert on the
wait.
Behind a transaction-mode PgBouncer with `pre_ping=True` it also holds PgBouncer's queue,
which `pool_timeout` does not bound (see
[Configuration → PgBouncer](configuration.md#pgbouncer)). The held duration is the time
between the `checkout` and `checkin` events, which is query duration seen from the pool: it
climbs when the database slows down, whether or not the pool is under any pressure. A
saturated pool moves both, and only the wait tells you which one caused the other.

**`connection_checkout_duration_seconds` is deprecated.** It has always measured the
*held* duration, despite the name. It is still published, unchanged, so existing dashboards
keep working, and it will be removed in a future release. Point dashboards at
`connection_held_duration_seconds` for the same numbers, or at
`connection_checkout_wait_seconds` if what you actually wanted was the wait.

The wait histogram and the timeout counter are not event listeners —
SQLAlchemy fires no event when a checkout is *requested*, and neither a pool timeout nor a
failed connect reaches `handle_error` — so they come from the pool class the session
manager builds. The same pool class counts a connection it could not open (refused, bad
password) in `connection_errors_total`. A statement that runs into asyncpg's
`command_timeout` is counted as `connection_errors_total{error_type="TimeoutError"}`. They are populated on any engine created by
`AsyncSessionManager`, `AsyncSessionManagerBuilder` or `create_async_session_manager`. On
an engine you build yourself, wrap the pool class:

```python
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy_foundation_kit import resolve_pool_class
from sqlalchemy_foundation_kit.session.manager import attach_metrics, instrument_pool_class

metrics = PostgresMetrics(prefix="myapp")
engine = create_async_engine(
    url,
    poolclass=instrument_pool_class(resolve_pool_class("async_adapted_queue"), metrics),
)
attach_metrics(engine, metrics)
```

`attach_metrics` logs a warning if the engine's pool was not built this way, rather than
leaving you with a wait histogram that never moves.

**Expose metrics endpoint:**

```python
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from starlette.responses import Response

@app.get("/metrics")
async def metrics_endpoint():
    return Response(
        content=generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )
```

**Grafana Dashboard Example:**

```promql
# Pool utilization against pool_size -- above 100 while overflow connections are in use;
# the hard ceiling is pool_size + max_overflow
(myapp_postgres_db_pool_checked_out / myapp_postgres_db_pool_size) * 100

# P95 wait for a connection -- the one to alert on
histogram_quantile(0.95,
  rate(myapp_postgres_db_connection_checkout_wait_seconds_bucket[5m]))

# Checkouts that gave up waiting
rate(myapp_postgres_db_connection_timeouts_total[5m])

# P95 time a connection was held -- query latency, seen from the pool
histogram_quantile(0.95,
  rate(myapp_postgres_db_connection_held_duration_seconds_bucket[5m]))

# Error rate
rate(myapp_postgres_db_connection_errors_total[5m])
```

### OpenTelemetry Tracing

Automatic distributed tracing for database operations:

```bash
pip install sqlalchemy-foundation-kit[telemetry]
```

```python
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
)
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
    OTLPSpanExporter,
)
from sqlalchemy_foundation_kit.contrib.telemetry import (
    instrument_sqlalchemy,
    instrument_asyncpg,
    TracedAsyncUnitOfWork,
)

# 1. Setup OpenTelemetry
provider = TracerProvider()

# Console exporter for development
provider.add_span_processor(
    BatchSpanProcessor(ConsoleSpanExporter())
)

# OTLP exporter for production (Jaeger, Tempo, etc.)
provider.add_span_processor(
    BatchSpanProcessor(
        OTLPSpanExporter(endpoint="http://localhost:4317")
    )
)

trace.set_tracer_provider(provider)

# 2. Instrument SQLAlchemy
instrument_sqlalchemy(
    engine=engine,
    service_name="identity-service",
)

# 3. Instrument asyncpg (optional, more detailed)
instrument_asyncpg()

# 4. Use traced UoW
uow = TracedAsyncUnitOfWork(
    session_maker=session_maker,
    transaction_factory=MyTransaction,
    service_name="identity-service",
)

# All operations automatically traced
async with uow.transaction() as tx:
    user = await tx.users.create(email="user@example.com")
    # Creates span: uow.transaction
    #   with attributes: db.operation=transaction
```

**Trace Attributes:**

- `db.operation` — Operation type (`transaction`, `query`, `managed_session`)
- `db.isolation_level` — Transaction isolation level
- `db.statement` — SQL statement (from SQLAlchemy instrumentation)
- `db.system` — Database system (`postgresql`)

**Manual Spans:**

```python
from opentelemetry import trace

tracer = trace.get_tracer(__name__)

async def create_user_with_profile(email: str):
    with tracer.start_as_current_span("create_user_with_profile") as span:
        span.set_attribute("user.email", email)
        
        async with uow.transaction() as tx:
            user = await tx.users.create(email=email)
            profile = await tx.profiles.create(user_id=user.id)
            
            span.set_attribute("user.id", str(user.id))
        
        return user
```

## Dependency Injection

### Dishka (Recommended)

```bash
pip install sqlalchemy-foundation-kit[dishka]
```

```python
from dishka import Provider, Scope, make_async_container, provide
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

from sqlalchemy_foundation_kit import (
    AsyncSQLAlchemyUowTransaction,
    AsyncUnitOfWork,
    PostgresSettingsProtocol,
)
from sqlalchemy_foundation_kit.contrib.di import (
    AsyncDatabaseProvider,
    AsyncUnitOfWorkProvider,
    PrometheusPostgresMetricsProvider,
)
from sqlalchemy_foundation_kit.contrib.di.metrics import (
    PostgresMetricsSettingsProtocol,
    PrometheusMetricsSettingsProtocol,
)
from sqlalchemy_foundation_kit.contrib.settings import BasePostgresConfig

from myapp.models import UserDB


class MetricsSettings(BaseModel):
    prefix: str | None = None
    enabled: bool = True


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_nested_delimiter="__")

    service_name: str = "users"
    postgres: BasePostgresConfig          # POSTGRES__CONNECTION__HOST, POSTGRES__APPLICATION_NAME, ...
    metrics: MetricsSettings = MetricsSettings()


class SettingsProvider(Provider):
    """Hands the kit's providers the settings they ask for, by the types they ask for."""

    scope = Scope.APP

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self._settings = settings

    @provide
    def postgres(self) -> PostgresSettingsProtocol:                         # AsyncDatabaseProvider
        return self._settings.postgres

    @provide
    def metrics(self) -> PrometheusMetricsSettingsProtocol:                 # PrometheusPostgresMetricsProvider
        return self._settings.metrics

    @provide
    def metrics_prefix(self) -> str | None:                                 # PrometheusPostgresMetricsProvider
        return self._settings.service_name

    @provide
    def postgres_metrics_settings(self) -> PostgresMetricsSettingsProtocol | None:   # its metrics_enabled
        return self._settings.postgres


class CreateUserUseCase:
    def __init__(self, uow: AsyncUnitOfWork[AsyncSQLAlchemyUowTransaction]) -> None:
        self._uow = uow

    async def execute(self, email: str) -> None:
        async with self._uow.transaction() as tx:
            tx.session.add(UserDB(email=email))


class UseCaseProvider(Provider):
    scope = Scope.REQUEST

    create_user = provide(CreateUserUseCase)


container = make_async_container(
    SettingsProvider(Settings()),
    AsyncDatabaseProvider(),               # AsyncSessionManager, async_sessionmaker
    AsyncUnitOfWorkProvider(),             # AsyncUnitOfWork[AsyncSQLAlchemyUowTransaction]
    PrometheusPostgresMetricsProvider(),   # PostgresMetricsProtocol | None
    UseCaseProvider(),
)

# Use in FastAPI
from dishka import FromDishka
from dishka.integrations.fastapi import DishkaRoute, setup_dishka
from fastapi import APIRouter, FastAPI

router = APIRouter(route_class=DishkaRoute)


@router.post("/users")
async def create_user(email: str, use_case: FromDishka[CreateUserUseCase]) -> None:
    await use_case.execute(email)


app = FastAPI()
app.include_router(router)
setup_dishka(container, app)
```

dishka matches every dependency by its exact type, so the container must provide each
type the kit's providers ask for:

| Provider | Asks for |
|---|---|
| `AsyncDatabaseProvider` | `PostgresSettingsProtocol` and `PostgresMetricsProtocol | None` |
| `AsyncUnitOfWorkProvider` | `async_sessionmaker[AsyncSession]` (from `AsyncDatabaseProvider`) |
| `PrometheusPostgresMetricsProvider` | `PrometheusMetricsSettingsProtocol`, `str | None` (the metric prefix) and `PostgresMetricsSettingsProtocol | None` |

`PostgresMetricsProtocol | None` is required even without metrics: the default of `None`
in the provider's signature is not something dishka reads, and a container without it
fails with `GraphMissingFactoryError`. Without Prometheus, drop
`PrometheusPostgresMetricsProvider` and its three settings, and provide the `None`
yourself:

```python
from sqlalchemy_foundation_kit import PostgresMetricsProtocol


class SettingsProvider(Provider):
    ...

    @provide
    def postgres_metrics(self) -> PostgresMetricsProtocol | None:
        return None
```

To use your own transaction class, subclass `AsyncUnitOfWorkProvider` and override
`create_uow`; the container still provides it as
`AsyncUnitOfWork[AsyncSQLAlchemyUowTransaction]`.

### dependency-injector

```bash
pip install sqlalchemy-foundation-kit[dependency-injector]
```

```python
from dependency_injector import containers, providers
from sqlalchemy_foundation_kit.contrib.dependency_injector import (
    DatabaseContainer,
    PrometheusMetricsContainer,
)

class AppContainer(containers.DeclarativeContainer):
    # Configuration
    config = providers.Singleton(Settings)
    
    # Metrics
    metrics = providers.Container(
        PrometheusMetricsContainer,
        metrics_settings=config.provided.metrics,
        default_prefix="myapp",
        postgres_settings=config.provided.postgres,
    )
    
    # Database
    database = providers.Container(
        DatabaseContainer,
        postgres_config=config.provided.postgres,
        metrics=metrics.postgres_metrics,
    )
    
    # Use cases
    create_user_use_case = providers.Factory(
        CreateUserUseCase,
        uow=database.uow,
    )

# Initialize
container = AppContainer()
await container.init_resources()

# Use: the use case hangs off an async resource, so the provider call is awaited
use_case = await container.create_user_use_case()
user = await use_case.execute("user@example.com", "username")

# Cleanup
await container.shutdown_resources()
```

## Connection Management

### Health Checks

There is no `healthcheck()` method — the library ships the query and leaves the policy to
you:

```python
from sqlalchemy import text
from sqlalchemy_foundation_kit import DEFAULT_HEALTHCHECK_QUERY

async def is_healthy(session_manager: AsyncSessionManager) -> bool:
    """Check database connectivity."""
    try:
        async with session_manager.get_session() as session:
            await session.execute(text(DEFAULT_HEALTHCHECK_QUERY))
    except Exception:
        logger.exception("Database health check failed")
        return False
    return True
```

The DI providers run exactly this at startup — see `AsyncDatabaseProvider` and
`DatabaseContainer`, both of which take `healthcheck_query=None` to skip it.

### Graceful Shutdown

`aclose()` closes the idle connections in the pool. It does not wait for work in progress:

- it returns at once while a transaction is still running, and that transaction goes on and
  can still commit;
- the connection of that transaction is not closed by `aclose()`, and may stay open until
  the process exits;
- `get_session()` and `get_transaction()` raise after `aclose()`, but a unit of work holds
  the `session_maker`, so it still works and opens new connections that nothing closes.

So stop taking new work, wait for the work in progress, and call `aclose()` last:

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

In a web application, close the manager in the lifespan, after the `yield`: the server gets
there once it has finished the open requests. Your own background tasks are not requests,
wait for them before `aclose()`.

`dispose_timeout` (30 seconds by default, an argument of `create_async_session_manager`)
limits how long `aclose()` spends closing the idle connections, for a server that no longer
answers. When it expires, `aclose()` logs a warning and returns. `aclose()` is idempotent,
and a cancelled caller does not interrupt the disposal.

### Connection Retry

`retry_async_connection` is a coroutine function, not a decorator, and it retries a
callable that establishes or tests a connection — the startup wait, not every query. It
re-raises the last exception when the attempts run out:

```python
from sqlalchemy import text
from sqlalchemy_foundation_kit import (
    DEFAULT_HEALTHCHECK_QUERY,
    RetryConfig,
    retry_async_connection,
)

# Custom retry config: attempt N sleeps retry_delay * 2 ** N, capped at max_backoff_delay
retry_config = RetryConfig(
    max_retries=5,
    retry_delay=1.0,
    max_backoff_delay=30.0,
)

async def wait_for_database(session_manager: AsyncSessionManager) -> None:
    async def connect() -> None:
        async with session_manager.get_session() as session:
            await session.execute(text(DEFAULT_HEALTHCHECK_QUERY))

    await retry_async_connection(
        connect_func=connect,
        service_name="PostgreSQL",
        config=retry_config,
    )

await wait_for_database(session_manager)
```

### PgBouncer Compatibility

`create_async_session_manager` is safe behind PgBouncer in transaction mode as it stands:
both statement caches default to 0, so asyncpg sends unnamed statements that any PgBouncer
carries (raising `statement_cache_size` needs 1.21+ with `max_prepared_statements > 0`, the
default from 1.24); `jit` is not sent unless you set it; and `db_schema` is applied with
`SET LOCAL` at the start of every transaction rather than as a startup parameter. Two
things are left to you. Size the pool: PgBouncer owns the server connections, so `size` is
how many client connections this process may hold open. And consider `pre_ping=False`:
the ping is a PgBouncer transaction of its own on every reused checkout, and it is where
PgBouncer's queue lands, outside `pool_timeout`. A `recycle` below PgBouncer's
`client_idle_timeout` replaces what the ping protected against.

```python
from sqlalchemy_foundation_kit.contrib.settings import (
    BasePostgresConfig,
    ConnectionSettings,
    PoolSettings,
)

config = BasePostgresConfig(
    connection=ConnectionSettings(host="pgbouncer", port=6432, ...),
    pool=PoolSettings(size=20, max_overflow=0, pre_ping=False, recycle=300),
    application_name="my-service",
    db_schema="app",
)
```

Do not set `jit="off"` for PgBouncer. It travels as a startup parameter, which PgBouncer in
transaction mode rejects (`unsupported startup parameter: jit`), so every connection fails.
The measurements and the reasoning are in [Configuration → PgBouncer](configuration.md#pgbouncer).

## Custom Types

### PydanticJSONB

Store and retrieve Pydantic models as JSONB:

```python
from pydantic import BaseModel
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_foundation_kit import PydanticJSONB, BaseTable

class UserPreferences(BaseModel):
    theme: str
    language: str
    notifications: bool

class UserDB(BaseTable):
    __tablename__ = "users"
    
    id: Mapped[UUID] = mapped_column(primary_key=True)
    preferences: Mapped[UserPreferences] = mapped_column(
        PydanticJSONB(UserPreferences)
    )

# Usage
user = UserDB(
    preferences=UserPreferences(
        theme="dark",
        language="en",
        notifications=True,
    )
)

# Automatically validated on retrieval
prefs = user.preferences  # UserPreferences instance
print(prefs.theme)  # "dark"
```

Only a whole value is validated: one being stored, or compared with `==`, `!=` or `IN`. The
operand of every other JSONB operator is sent as given, as on a plain `JSONB` column:

```python
select(UserDB).where(UserDB.preferences.contains({"theme": "dark"}))  # that key alone
select(UserDB).where(UserDB.preferences.has_key("language"))
update(UserDB).values(preferences=UserDB.preferences.concat({"theme": "light"}))  # other keys stay
```

### UnConstrainedEnum

Store enums without database constraints for flexibility:

```python
from enum import Enum
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy_foundation_kit import UnConstrainedEnum, BaseTable

class UserRole(str, Enum):
    ADMIN = "admin"
    USER = "user"
    GUEST = "guest"

class UserDB(BaseTable):
    __tablename__ = "users"
    
    id: Mapped[UUID] = mapped_column(primary_key=True)
    role: Mapped[UserRole] = mapped_column(
        UnConstrainedEnum(UserRole)
    )

# Add new enum values without migration
class UserRole(str, Enum):
    ADMIN = "admin"
    USER = "user"
    GUEST = "guest"
    MODERATOR = "moderator"  # New value
```

## Next Steps

- **[API Reference](../reference/index.md)** — Complete API documentation
- **[Configuration](configuration.md)** — Detailed configuration options
- **[Quick Start](quickstart.md)** — Working examples
