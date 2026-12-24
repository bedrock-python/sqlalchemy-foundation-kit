"""Custom SQLAlchemy types."""

from __future__ import annotations

import logging
from typing import Any, TypeVar

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import operators
from sqlalchemy.types import TypeDecorator

T = TypeVar("T")
logger = logging.getLogger(__name__)


# Convenience alias for raw JSON dict columns.
# Use this when you don't need Pydantic validation — e.g. ``Mapped[GenericJSONDict]``.
GenericJSONDict = dict[str, Any]


_ANY_ADAPTER: TypeAdapter[Any] = TypeAdapter(Any)

# The other side of these is a whole column value; every other JSONB operator takes a
# fragment, a key or a path.
_WHOLE_VALUE_OPERATORS = frozenset(
    {
        operators.eq,
        operators.ne,
        operators.is_,
        operators.is_not,
        operators.is_distinct_from,
        operators.is_not_distinct_from,
        operators.in_op,
        operators.not_in_op,
    }
)


class _JSONBOperand(TypeDecorator):
    """A JSONB operand sent as given: models are dumped, nothing is validated or filled in."""

    impl = JSONB
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        return _ANY_ADAPTER.dump_python(value, mode="json")


class PydanticJSONB(TypeDecorator):
    """SQLAlchemy TypeDecorator for Pydantic models stored as JSONB.

    Validates and serializes values against the supplied Pydantic-compatible type
    on both write and read paths. A ``model_type`` is **required** — if you need
    raw dict storage without validation, use SQLAlchemy's built-in ``JSONB`` directly
    (or the :data:`GenericJSONDict` alias).

    Only a whole value is validated: one being stored, or compared with ``==``, ``!=`` or
    ``IN``. The operand of any other JSONB operator (``contains``, ``has_key``, ``||``) is
    sent as given, so ``contains({"theme": "dark"})`` matches on that key alone.
    """

    impl = JSONB
    cache_ok = True

    def __init__(self, model_type: type[T], *args: Any, **kwargs: Any) -> None:
        """Initialize the type decorator.

        Args:
            model_type: Pydantic model class (or any type compatible with
                ``pydantic.TypeAdapter``) used to validate and serialize values.
        """
        self.model_type = model_type
        self.adapter: TypeAdapter[T] = TypeAdapter(model_type)
        super().__init__(*args, **kwargs)

    def coerce_compared_value(self, op: Any, value: Any) -> Any:
        if op in _WHOLE_VALUE_OPERATORS:
            return self
        coerced = self.impl_instance.coerce_compared_value(op, value)
        return _JSONBOperand() if isinstance(coerced, JSONB) else coerced

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None

        # Validate before dump to avoid Pydantic serialization warnings when value
        # is a dict (e.g. from model_dump()). This ensures value matches the expected
        # schema and converts it to a model instance if needed.
        validated = self.adapter.validate_python(value)
        return self.adapter.dump_python(validated, mode="json")

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        if value is None:
            return None

        try:
            return self.adapter.validate_python(value)
        except ValidationError:
            logger.warning(
                "Validation error while loading %s from JSONB. Using raw data. "
                "This may indicate legacy data that doesn't match current schema.",
                self.model_type,
            )
            return value


__all__ = [
    "GenericJSONDict",
    "PydanticJSONB",
]
