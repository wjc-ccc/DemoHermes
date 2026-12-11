"""Pure validation for immutable policy structures; no I/O or environment loading."""
from __future__ import annotations
import math


def positive_int(name, value, *, minimum=1):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def finite_number(name, value, *, minimum=0, inclusive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value < minimum or (not inclusive and value == minimum):
        raise ValueError(f"{name} must be {'>=' if inclusive else '>'} {minimum}")


from typing import Annotated
from pydantic import BaseModel, ConfigDict, Field

PositiveInt = Annotated[int, Field(strict=True, gt=0)]
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]
PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegativeFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class PolicyConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


def config_from_mapping(cls, values):
    """Load typed nested dataclasses/Pydantic policies; reject unknown keys."""
    from dataclasses import fields, is_dataclass
    from pathlib import Path
    from types import UnionType
    from typing import get_args, get_origin, get_type_hints, Union
    if not isinstance(values, dict):
        raise ValueError(f"{cls.__name__} expects an object")
    if isinstance(cls, type) and issubclass(cls, BaseModel):
        return cls.model_validate(values)
    hints = get_type_hints(cls)
    allowed = {field.name for field in fields(cls)}
    if values.keys() - allowed:
        raise ValueError(f"unknown {cls.__name__} fields: {sorted(values.keys() - allowed)}")
    result = {}
    for name, value in values.items():
        expected = hints[name]
        alternatives = get_args(expected) if get_origin(expected) in (Union, UnionType) else (expected,)
        target = next((item for item in alternatives if item is not type(None)), expected)
        if value is None and type(None) in alternatives:
            result[name] = None
        elif is_dataclass(target) or isinstance(target, type) and issubclass(target, BaseModel):
            result[name] = config_from_mapping(target, value)
        elif target is Path:
            result[name] = Path(value)
        elif get_origin(target) in (tuple, frozenset, list):
            if not isinstance(value, (list, tuple, set, frozenset)):
                raise ValueError(f"{name} expects an array")
            result[name] = get_origin(target)(value)
        else:
            result[name] = value
    return cls(**result)
