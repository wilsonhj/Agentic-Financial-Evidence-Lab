"""Request-body guards for values PostgreSQL cannot store."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime, BaseModel, model_validator
from pydantic_core import PydanticCustomError

from app.pagination import utc_cutoff

# text and jsonb both refuse NUL, and an unpaired surrogate has no UTF-8 form.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def reject_unstorable_text(value: Any) -> Any:
    """Return decoded JSON unchanged, or raise a ValueError if any text cannot be stored."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if _UNSTORABLE.search(item):
                raise PydanticCustomError(
                    "unstorable_text", "Text must not contain NUL or unpaired surrogates."
                )
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return value


class RequestBody(BaseModel):
    """Base for every body FastAPI parses; extraction commands use ``command_body``."""

    @model_validator(mode="before")
    @classmethod
    def _storable_text(cls, value: Any) -> Any:
        return reject_unstorable_text(value)


# A timezone-aware instant that still exists after conversion to UTC.
UtcInstant = Annotated[AwareDatetime, AfterValidator(utc_cutoff)]
