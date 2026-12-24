"""A startup healthcheck that fails must not leave the engine's connection open."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import dishka
import pytest
from dependency_injector import providers
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy_foundation_kit.config import PostgresSettingsProtocol
from sqlalchemy_foundation_kit.contrib.dependency_injector import AsyncDatabaseResourceProvider, DatabaseContainer
from sqlalchemy_foundation_kit.contrib.di import AsyncDatabaseProvider
from sqlalchemy_foundation_kit.contrib.settings import BasePostgresConfig, ConnectionSettings
from sqlalchemy_foundation_kit.protocols import PostgresMetricsProtocol
from sqlalchemy_foundation_kit.session import AsyncSessionManager, RetryConfig
from tests.integration.conftest import PostgresContainer, asyncpg_url

APPLICATION_NAME = "failed-healthcheck"
FAILING_QUERY = "SELECT 1 FROM no_such_table"
ONE_ATTEMPT = RetryConfig(max_retries=1)

# What a caller still holds after the failure: kept so that garbage collection cannot close
# the connection for the code under test.
_references: list[object] = []


async def _start_dishka(config: BasePostgresConfig) -> None:
    provider = AsyncDatabaseProvider(healthcheck_query=FAILING_QUERY, retry_config=ONE_ATTEMPT)
    settings = dishka.Provider(scope=dishka.Scope.APP)
    settings.provide(lambda: config, provides=PostgresSettingsProtocol)
    settings.provide(lambda: None, provides=PostgresMetricsProtocol | None)
    container = dishka.make_async_container(settings, provider)
    await container.get(AsyncSessionManager[AsyncSession])


async def _start_container(config: BasePostgresConfig) -> None:
    container = DatabaseContainer(
        postgres_config=config,
        metrics=providers.Object(None),
        healthcheck_query=FAILING_QUERY,
        retry_config=ONE_ATTEMPT,
    )
    await container.session_manager()


async def _start_resource_provider(config: BasePostgresConfig) -> None:
    await AsyncDatabaseResourceProvider(config, healthcheck_query=FAILING_QUERY, retry_config=ONE_ATTEMPT).start()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("start", [_start_dishka, _start_container, _start_resource_provider])
async def test__database_provider__healthcheck_fails__closes_its_connection(
    postgres_container: PostgresContainer,
    async_session: AsyncSession,
    start: Callable[[BasePostgresConfig], Awaitable[None]],
) -> None:
    # Arrange
    url = make_url(asyncpg_url(postgres_container))
    config = BasePostgresConfig(
        connection=ConnectionSettings(
            host=url.host, port=url.port, user=url.username, password=url.password, database=url.database
        ),
        application_name=APPLICATION_NAME,
    )

    # Act
    with pytest.raises(ProgrammingError) as error:
        await start(config)
    _references.append(error)

    # Assert
    still_open = await async_session.scalar(
        text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :name"), {"name": APPLICATION_NAME}
    )
    assert still_open == 0
