# Copyright 2026 Dorsal Hub LTD
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import math
from typing import Any

from dorsal.common.exceptions import NotJSONDataError

_PATH_PART_LIMIT = 100
_PATH_LIMIT = 1000


def _pointer(path: tuple[str | int, ...]) -> str:
    parts = (str(part) for part in path)
    text = "/" + "/".join(
        part if len(part) <= _PATH_PART_LIMIT else f"{part[: _PATH_PART_LIMIT - 1]}…" for part in parts
    )
    text = text if len(text) <= _PATH_LIMIT else f"{text[: _PATH_LIMIT - 1]}…"
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def non_finite_path(data: Any) -> tuple[tuple[str | int, ...], float] | None:
    """Return the path and value of the first NaN or ±infinity in `data`, looking inside dicts, lists and tuples."""
    stack: list[tuple[tuple[str | int, ...], Any]] = [((), data)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, float):
            if not math.isfinite(value):
                return path, value
        elif isinstance(value, dict):
            stack.extend(((*path, key), item) for key, item in reversed(list(value.items())))
        elif isinstance(value, (list, tuple)):
            stack.extend(((*path, index), item) for index, item in reversed(list(enumerate(value))))
    return None


def check_finite(data: Any) -> None:
    """Raise `NotJSONDataError` if `data` holds NaN or ±infinity, naming where."""
    found = non_finite_path(data)
    if found is not None:
        path, value = found
        raise NotJSONDataError(
            f"the value at {_pointer(path)} is {value!r}, which has no JSON form; a record must be JSON data "
            "(dict, list, str, int, float, bool or None), and its numbers must be finite"
        )


def to_json_record(record: Any, *, allow_non_finite: bool = False) -> Any:
    """
    Return a copy of `record` as plain JSON data (dict, list, str, int, float, bool and None), keeping every value.

    Values with an exact JSON form are converted with `oatschema.to_json_data`: numpy numbers, strings and arrays,
    subclasses of `str`, `int` and `float`, and tuples. A float32 becomes the float with its exact value. NaN and
    ±infinity are refused unless `allow_non_finite` is True, for a record whose numbers `oatschema.check_numbers`
    checks next.

    Raises:
        NotJSONDataError: A value or property name has no exact JSON form, such as a `Decimal`, a `datetime` or
            a `set`, or is NaN or ±infinity. The message gives its path and type.
    """
    import oatschema

    try:
        data = oatschema.to_json_data(record)
    except TypeError as err:
        raise NotJSONDataError(str(err)) from None
    if not allow_non_finite:
        try:
            json.dumps(data, allow_nan=False, check_circular=False)
        except (ValueError, RecursionError):
            check_finite(data)
    return data
