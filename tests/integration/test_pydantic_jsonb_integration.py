"""Integration tests for the JSONB operators of a PydanticJSONB column."""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import ColumnElement, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.models import Preferences, TestPreferences

column = TestPreferences.preferences


@pytest_asyncio.fixture
async def session(async_session: AsyncSession) -> AsyncSession:
    async_session.add_all(
        [
            TestPreferences(id=1, preferences=Preferences(theme="dark", font_size=12)),
            TestPreferences(id=2, preferences=Preferences(theme="dark", font_size=20)),
            TestPreferences(id=3, preferences=Preferences(theme="light", font_size=20)),
        ]
    )
    await async_session.flush()
    return async_session


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        pytest.param(column.contains({"theme": "dark"}), [1, 2], id="contains-omits-a-field-with-a-default"),
        pytest.param(column.contains({"font_size": 20}), [2, 3], id="contains-omits-a-required-field"),
        pytest.param(column.contains(Preferences(theme="dark", font_size=20)), [2], id="contains-model"),
        pytest.param(column.contained_by({"theme": "dark", "font_size": 12, "x": 1}), [1], id="contained-by"),
        pytest.param(column.has_key("theme"), [1, 2, 3], id="has-key"),
        pytest.param(column["theme"].astext == "light", [3], id="item-as-text"),
        pytest.param(column == Preferences(theme="dark"), [1], id="equals-model"),
        pytest.param(column != Preferences(theme="dark"), [2, 3], id="not-equals-model"),
        pytest.param(column.in_([Preferences(theme="dark"), {"theme": "light", "font_size": 20}]), [1, 3], id="in"),
    ],
)
async def test__pydantic_jsonb__operator__matches_like_plain_jsonb(
    session: AsyncSession, condition: ColumnElement[bool], expected: list[int]
) -> None:
    # Act
    result = await session.scalars(select(TestPreferences.id).where(condition).order_by(TestPreferences.id))

    # Assert
    assert result.all() == expected


@pytest.mark.integration
@pytest.mark.asyncio
async def test__pydantic_jsonb__concat_partial_update__keeps_the_other_fields(session: AsyncSession) -> None:
    # Arrange
    statement = update(TestPreferences).values(preferences=column.concat({"theme": "blue"}))

    # Act
    await session.execute(statement.execution_options(synchronize_session=False))
    result = await session.scalars(select(column).order_by(TestPreferences.id))

    # Assert
    assert result.all() == [
        Preferences(theme="blue", font_size=12),
        Preferences(theme="blue", font_size=20),
        Preferences(theme="blue", font_size=20),
    ]
