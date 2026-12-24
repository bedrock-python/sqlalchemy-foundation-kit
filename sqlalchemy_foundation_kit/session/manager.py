"""Async database session manager with connection pooling."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from types import TracebackType
from typing import TYPE_CHECKING, Any, Generic, cast

from sqlalchemy import event, text
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .._typing import SessionT
from ..base import build_engine_kwargs, resolve_pool_class
from ..protocols import CheckoutWaitRecorder, ErrorRecorder, PoolStatsFunctionRecorder

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.pool import Pool

    from ..config import PoolSettingsProtocol
    from ..protocols import PostgresMetricsProtocol

logger = logging.getLogger(__name__)

DEFAULT_DISPOSE_TIMEOUT_SECONDS: float = 30.0

# Set on the pool subclass instrument_pool_class() builds, so attach_metrics() can tell an
# engine whose pool records the checkout wait from one that silently will not.
_WAIT_RECORDER_ATTRIBUTE = "_checkout_wait_recorder"


def _safe_metric_call(func: Callable[[], None], error_msg: str) -> None:
    """Call a metric-recording function and swallow exceptions.

    Metrics must never break application logic — any failure inside the metric
    callback is logged at exception level and discarded.

    Args:
        func: Zero-arg callable that records a metric.
        error_msg: Message logged together with the traceback on failure.
    """
    try:
        func()
    except Exception:
        logger.exception(error_msg)


def _pool_size(pool: Pool) -> int:
    """The configured ``pool_size`` of a queue pool, 0 for a pool without one."""
    return int(pool.size()) if hasattr(pool, "size") else 0


def _pool_checked_out(pool: Pool) -> int:
    """Connections currently in use."""
    return int(pool.checkedout()) if hasattr(pool, "checkedout") else 0


def _pool_overflow(pool: Pool) -> int:
    """Open connections over ``pool_size``.

    ``QueuePool.overflow()`` starts at ``-pool_size`` and counts every connection the pool
    opens, so it is negative until the pool has grown past ``pool_size``.
    """
    return max(int(pool.overflow()), 0) if hasattr(pool, "overflow") else 0


def instrument_pool_class(pool_class: type, metrics: CheckoutWaitRecorder) -> type:
    """Build a pool class that times the wait for a connection and counts timeouts acquiring one.

    SQLAlchemy has no event for "a checkout was requested", only for one that succeeded, so
    the time a caller spends queued for a connection cannot be observed from a listener.
    The returned subclass wraps :meth:`sqlalchemy.pool.Pool.connect`, which runs exactly
    once per checkout — for a sync and an async engine alike, since
    ``Engine.raw_connection()`` goes through it — and through which the pool's
    ``TimeoutError`` passes exactly once. Under an async pool the queue wait is an
    ``await_only`` inside that call, so the timer spans the whole suspension and measures
    the time the caller really waited.

    Every checkout records its wait, however it ends. Two endings count as a timeout: the
    pool's own ``sqlalchemy.exc.TimeoutError`` (the queue outlasted ``pool_timeout``) and
    a builtin ``TimeoutError`` from the driver while the pool opens a new connection
    (asyncpg's connect ``timeout``). A caller cancelled while it waits, by a request
    deadline shorter than ``pool_timeout`` for one, records its wait and nothing else.
    Any other exception is a connection the pool could not open, and is also recorded as
    an error when ``metrics`` implements ``ErrorRecorder`` -- unless it is the driver's
    DBAPI error, which the engine's ``handle_error`` reports itself. asyncpg's connect
    errors are not: none of them reaches ``handle_error``, so this is the only place a
    database refusing connections shows up.

    ``_do_get`` is the wrong hook: ``QueuePool`` recurses into it when the non-blocking get
    comes back empty and the race for an overflow slot is lost, which is exactly the
    contended case worth measuring, and the wait would be observed twice.

    The recorder lives on the class, so a pool produced by ``recreate()`` after
    ``dispose()`` keeps recording.

    Args:
        pool_class: Pool class to instrument — anything :func:`resolve_pool_class` returns,
            including a class registered with :func:`register_pool_class`.
        metrics: Recorder to call once per checkout. A raising recorder is logged and
            swallowed; the checkout itself is never affected.

    Returns:
        A subclass of ``pool_class`` suitable for ``create_async_engine(poolclass=...)``.

    Examples:
        >>> poolclass = instrument_pool_class(resolve_pool_class("async_adapted_queue"), metrics)
        >>> engine = create_async_engine(url, poolclass=poolclass)
    """
    error_recorder = metrics if isinstance(metrics, ErrorRecorder) else None

    class InstrumentedPool(pool_class):  # type: ignore[misc, valid-type]
        """Pool that reports how long each checkout waited."""

        def connect(self) -> Any:
            started = time.perf_counter()
            try:
                connection = super().connect()
            except (SATimeoutError, TimeoutError):
                _safe_metric_call(
                    lambda: metrics.record_checkout_wait(
                        duration=time.perf_counter() - started,
                        timed_out=True,
                    ),
                    "Failed to record database checkout timeout",
                )
                raise
            except asyncio.CancelledError:
                _safe_metric_call(
                    lambda: metrics.record_checkout_wait(duration=time.perf_counter() - started),
                    "Failed to record database checkout wait",
                )
                raise
            except Exception as exc:
                _safe_metric_call(
                    lambda: metrics.record_checkout_wait(duration=time.perf_counter() - started),
                    "Failed to record database checkout wait",
                )
                if error_recorder is not None and not self._reported_by_handle_error(exc):
                    error_type = type(exc).__name__
                    _safe_metric_call(
                        lambda: error_recorder.record_error(error_type=error_type),
                        "Failed to record database connect error",
                    )
                raise
            _safe_metric_call(
                lambda: metrics.record_checkout_wait(duration=time.perf_counter() - started),
                "Failed to record database checkout wait",
            )
            return connection

        def _reported_by_handle_error(self, exc: Exception) -> bool:
            """Whether the engine turns ``exc`` into a ``handle_error`` event itself."""
            dbapi = getattr(self._dialect, "loaded_dbapi", None)
            return dbapi is not None and isinstance(exc, dbapi.Error)

    setattr(InstrumentedPool, _WAIT_RECORDER_ATTRIBUTE, metrics)
    InstrumentedPool.__name__ = f"Instrumented{pool_class.__name__}"
    InstrumentedPool.__qualname__ = InstrumentedPool.__name__
    return InstrumentedPool


def attach_metrics(engine: AsyncEngine, metrics: PostgresMetricsProtocol) -> None:
    """Attach metrics event listeners to a SQLAlchemy engine.

    Registers event handlers for connection checkout, checkin, and error events
    to collect pool statistics and connection metrics.

    The pool gauges come from the pool itself: a ``metrics`` that implements
    ``PoolStatsFunctionRecorder`` is handed functions that read ``engine.pool`` whenever
    the metrics are collected, so an idle pool reports what it holds rather than its last
    burst, and a pool recreated by ``dispose()`` is the one read. One that only implements
    ``record_pool_stats`` is sampled from the ``checkout`` and ``checkin`` events instead.

    The checkout wait and the pool checkout timeout are **not** listeners — no pool event
    fires for either — and come from the pool class :func:`instrument_pool_class` builds.
    If ``metrics`` records the wait but the engine's pool was built without it, that is
    logged as a warning rather than left as a series that never moves.

    Args:
        engine: SQLAlchemy ``AsyncEngine`` to attach listeners to.
        metrics: Metrics collector implementing ``PostgresMetricsProtocol``.
    """
    pool = engine.pool

    if isinstance(metrics, CheckoutWaitRecorder) and getattr(type(pool), _WAIT_RECORDER_ATTRIBUTE, None) is None:
        logger.warning(
            "%s records the connection checkout wait, but the engine's pool (%s) was not built by "
            "instrument_pool_class(), so no wait and no pool checkout timeout will ever be recorded. "
            "Build the engine through AsyncSessionManager, or pass "
            "instrument_pool_class(pool_class, metrics) as poolclass to create_async_engine().",
            type(metrics).__name__,
            type(pool).__name__,
        )

    reads_pool_on_collect = False
    if isinstance(metrics, PoolStatsFunctionRecorder):
        reads_pool_on_collect = True
        # engine.pool is looked up on every read: dispose() replaces the pool object.
        metrics.set_pool_stats_functions(
            pool_size=lambda: _pool_size(engine.pool),
            pool_checked_out=lambda: _pool_checked_out(engine.pool),
            pool_overflow=lambda: _pool_overflow(engine.pool),
        )

    def record_pool_stats() -> None:
        if reads_pool_on_collect:
            return
        _safe_metric_call(
            lambda: metrics.record_pool_stats(
                pool_size=_pool_size(pool),
                pool_checked_out=_pool_checked_out(pool),
                pool_overflow=_pool_overflow(pool),
            ),
            "Failed to record database pool stats",
        )

    def on_checkout(dbapi_connection: Any, connection_record: Any, connection_proxy: Any) -> None:
        """Handle connection checkout event."""
        record_pool_stats()
        connection_record.info["checkout_start"] = time.perf_counter()

    def on_checkin(dbapi_connection: Any, connection_record: Any) -> None:
        """Handle connection checkin event."""
        record_pool_stats()

        if "checkout_start" in connection_record.info:
            duration = time.perf_counter() - connection_record.info["checkout_start"]
            _safe_metric_call(
                lambda: metrics.record_checkout(duration=duration),
                "Failed to record database checkout duration",
            )

    def on_error(exception_context: Any) -> None:
        """Handle database error event."""
        # Only errors on an established connection get here -- a statement timeout among
        # them. Timeouts acquiring a connection are counted by the instrumented pool.
        error_type = type(exception_context.original_exception).__name__
        _safe_metric_call(
            lambda: metrics.record_error(error_type=error_type),
            "Failed to record database error metric",
        )

    event.listen(pool, "checkout", on_checkout)
    event.listen(pool, "checkin", on_checkin)
    event.listen(engine.sync_engine, "handle_error", on_error)


def attach_search_path(engine: AsyncEngine, search_path: str) -> None:
    """Apply ``search_path`` to every transaction the engine begins.

    Registers a ``begin`` listener that issues ``set_config('search_path', …, true)`` —
    the function form of ``SET LOCAL``, with the value as a bind parameter — as the first
    statement of each transaction, so the setting lives exactly as long as the transaction
    does. That is the one scope a transaction-mode pooler such as PgBouncer honours: a
    startup parameter is rejected or dropped before it reaches PostgreSQL, and a plain
    ``SET`` on a server connection leaks to whichever client is handed it next.

    Under the asyncpg adapter ``BEGIN`` is sent lazily with the first statement, so the
    ``set_config`` call lands inside the transaction rather than ahead of it. Every
    transaction is covered — a session's autobegin, ``session.begin()``, a raw
    ``engine.connect()``, the one that follows a ``commit()`` — but a statement run with
    ``isolation_level="AUTOCOMMIT"`` begins none and runs with the server's default.

    Args:
        engine: SQLAlchemy ``AsyncEngine`` to attach the listener to.
        search_path: Value for ``search_path`` — a schema, or a comma-separated list such
            as ``"tenant_7, public"``.
    """
    statement = text("SELECT set_config('search_path', :search_path, true)")

    def on_begin(conn: Connection) -> None:
        conn.execute(statement, {"search_path": search_path})

    event.listen(engine.sync_engine, "begin", on_begin)


class AsyncSessionManager(Generic[SessionT]):
    """Manages async database sessions with configurable connection pooling.

    Supports two initialization approaches:

    1. **Direct constructor** — all parameters in constructor with defaults.
    2. **Builder pattern** — use :class:`AsyncSessionManagerBuilder` for more
       readable complex configurations.
    """

    def __init__(
        self,
        url: str,
        echo: bool = False,
        poolclass: str | type | None = None,
        session_class: type[SessionT] | None = None,
        expire_on_commit: bool = False,
        connect_args: dict[str, object] | None = None,
        isolation_level: str | None = None,
        pool_settings: PoolSettingsProtocol | None = None,
        use_orjson: bool = False,
        metrics: PostgresMetricsProtocol | None = None,
        on_engine_created: Callable[[AsyncEngine], None] | None = None,
        dispose_timeout: float = DEFAULT_DISPOSE_TIMEOUT_SECONDS,
        search_path: str | None = None,
        **kwargs: object,
    ) -> None:
        """Initialize session manager with direct configuration.

        Args:
            url: Database connection URL (required).
            echo: If True, SQLAlchemy will log all SQL statements (default: False).
            poolclass: SQLAlchemy pool class or name. Defaults to ``pool_settings.kind``
                when ``pool_settings`` is given, otherwise to ``"null"`` -- a new connection
                for every checkout, which suits tests and scripts. A service wants
                ``"async_adapted_queue"``. The sync pools (``"queue"``,
                ``"singleton_thread"``) cannot run on an async engine.
            session_class: Custom ``AsyncSession`` subclass (default: ``AsyncSession``).
            expire_on_commit: If True, objects expire after commit (default: False).
            connect_args: Arguments passed to the database driver (default: None).
            isolation_level: Default transaction isolation level (default: None).
            pool_settings: Pool configuration settings (default: None). ``size``,
                ``max_overflow`` and ``timeout`` apply to the queue pools only; ``recycle``
                and ``pre_ping`` apply to every pool.
            use_orjson: If True, use orjson for JSON serialization (default: False).
            metrics: Optional metrics collector (default: None). One that also implements
                ``CheckoutWaitRecorder`` gets the pool class wrapped by
                :func:`instrument_pool_class`, which is what feeds the checkout wait and
                the pool checkout timeout — neither is reachable from a pool event.
            on_engine_created: Optional callback invoked with ``AsyncEngine`` after creation.
                Use for OpenTelemetry instrumentation, custom event listeners, etc.
            dispose_timeout: Maximum seconds :meth:`aclose` spends closing the idle
                connections (default: 30.0). It is not a wait for running transactions.
            search_path: PostgreSQL ``search_path`` applied to every transaction with
                ``SET LOCAL`` semantics, which is what survives a transaction-mode pooler
                (default: None — nothing is sent, the server default applies). See
                :func:`attach_search_path`.
            **kwargs: Additional keyword arguments for ``create_async_engine``.
        """
        self._closed = False
        self._close_lock = asyncio.Lock()
        self._dispose_timeout = dispose_timeout
        if poolclass is None:
            poolclass = pool_settings.kind if pool_settings is not None else "null"
        resolved_poolclass = resolve_pool_class(poolclass)
        if metrics is not None and isinstance(metrics, CheckoutWaitRecorder):
            # The wait for a connection is not observable from a pool event, so it has to
            # be timed inside the pool -- which means deciding the class before the engine.
            resolved_poolclass = instrument_pool_class(resolved_poolclass, metrics)
        engine_kwargs = build_engine_kwargs(
            echo=echo,
            poolclass=resolved_poolclass,
            isolation_level=isolation_level,
            pool_settings=pool_settings,
            connect_args=connect_args,
            extra_kwargs=kwargs,
            use_orjson=use_orjson,
        )

        self._engine: AsyncEngine = create_async_engine(url, **engine_kwargs)
        self._session_maker = cast(
            async_sessionmaker[SessionT],
            async_sessionmaker(
                self._engine,
                class_=session_class or AsyncSession,
                expire_on_commit=expire_on_commit,
            ),
        )

        if metrics:
            attach_metrics(self._engine, metrics)

        if search_path is not None:
            attach_search_path(self._engine, search_path)

        if on_engine_created is not None:
            on_engine_created(self._engine)

    async def aclose(self) -> None:
        """Dispose the engine: close the idle connections of its pool.

        Does not wait for running transactions. They go on, and their connections are not
        closed here, so finish the work that uses the manager before calling this.
        """
        async with self._close_lock:
            if self._closed:
                return

            try:
                # Use shield so disposal runs even if the task is cancelled; timeout avoids indefinite hang.
                await asyncio.wait_for(
                    asyncio.shield(self._engine.dispose()),
                    timeout=self._dispose_timeout,
                )
            except TimeoutError:
                logger.warning(
                    "Engine disposal timed out after %.1f seconds. Some connections may not have closed cleanly.",
                    self._dispose_timeout,
                )
            finally:
                # Always mark as closed to prevent retry loops
                self._closed = True

    def _ensure_not_closed(self) -> None:
        """Ensure that the manager is not closed."""
        if self._closed:
            raise RuntimeError("AsyncSessionManager is closed")

    async def __aenter__(self) -> AsyncSessionManager[SessionT]:
        """Support for async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the engine on exit."""
        await self.aclose()

    @property
    def engine(self) -> AsyncEngine:
        """Get the underlying engine."""
        return self._engine

    @property
    def session_maker(self) -> async_sessionmaker[SessionT]:
        """Get the session maker."""
        return self._session_maker

    @asynccontextmanager
    async def get_session(self) -> AsyncIterator[SessionT]:
        """Get a new database session."""
        self._ensure_not_closed()
        async with self._session_maker() as session:
            yield session

    @asynccontextmanager
    async def get_transaction(self, isolation_level: str | None = None) -> AsyncIterator[SessionT]:
        """Get a new database session with automatic transaction management.

        Args:
            isolation_level: Optional isolation level for the transaction, in the
                PostgreSQL spelling (``"SERIALIZABLE"``, ``"REPEATABLE READ"``, …).
                It is applied to the connection this transaction runs on, so it
                affects only this transaction and not the engine.

        Yields:
            Managed async session with active transaction.
        """
        self._ensure_not_closed()
        async with self._session_maker() as session, session.begin():
            if isolation_level is not None:
                # begin() has not provisioned a connection yet, so this call is the one
                # that checks it out -- the only moment the level can still be set.
                await session.connection(execution_options={"isolation_level": isolation_level})
            yield session
