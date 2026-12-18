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

from __future__ import annotations

from typing import Any, Callable, TYPE_CHECKING, TypeVar

from dorsal.common.exceptions import NotJSONDataError
from dorsal.common.json_data import to_json_record

if TYPE_CHECKING:
    from dorsal.file.validators.file_record import Annotation, AnnotationGroup

RecordT = TypeVar("RecordT")


def json_ready_annotation(item: Any, *, allow_non_finite: bool = False) -> Any:
    """
    Return a copy of an `Annotation` or `AnnotationGroup` whose records are plain JSON data, as `to_json_record` makes them.

    A list is handled item by item, and anything else is returned as it is.

    Raises:
        NotJSONDataError: A record holds a value with no exact JSON form, or NaN or ±infinity unless
            `allow_non_finite` is True.
    """
    from dorsal.file.validators.file_record import (
        Annotation,
        AnnotationGroup,
        GenericFileAnnotation,
        annotation_record_payload,
    )

    if isinstance(item, list):
        return [json_ready_annotation(entry, allow_non_finite=allow_non_finite) for entry in item]
    if isinstance(item, AnnotationGroup):
        return item.model_copy(
            update={
                "annotations": [
                    json_ready_annotation(annotation, allow_non_finite=allow_non_finite)
                    for annotation in item.annotations
                ]
            }
        )
    if not isinstance(item, Annotation) or not isinstance(item.record, GenericFileAnnotation):
        return item
    record = to_json_record(annotation_record_payload(item.record, mode="python"), allow_non_finite=allow_non_finite)
    return item.model_copy(update={"record": GenericFileAnnotation(**record)})


def _annotation_label(schema_id: str, item: Any) -> tuple[str, str]:
    first = item.annotations[0] if hasattr(item, "annotations") and isinstance(item.annotations, list) else item
    return schema_id, str(getattr(getattr(first, "source", None), "id", None) or "unknown")


def json_ready_file_record(
    record: RecordT,
    *,
    allow_non_finite: Callable[[str, "Annotation | AnnotationGroup"], bool] | bool = False,
    file_label: str | None = None,
) -> RecordT:
    """
    Return a copy of a file record whose annotation records are plain JSON data, ready to serialise unchanged.

    `allow_non_finite` says, for each annotation, whether NaN and ±infinity may stay, because
    `oatschema.check_numbers` checks it next. Records of Dorsal's core annotations are left as they are.

    Raises:
        NotJSONDataError: An annotation record isn't JSON data. `problems` lists each such annotation.
    """
    extras = getattr(getattr(record, "annotations", None), "__pydantic_extra__", None)
    if not isinstance(extras, dict) or not extras:
        return record
    label = file_label or str(getattr(record, "hash", None) or "the file")
    replaced: dict[str, Any] = {}
    problems: list[dict[str, str | None]] = []
    for schema_id, value in extras.items():
        items = value if isinstance(value, list) else [value]
        converted = []
        for item in items:
            allowed = allow_non_finite(schema_id, item) if callable(allow_non_finite) else allow_non_finite
            try:
                converted.append(json_ready_annotation(item, allow_non_finite=allowed))
            except NotJSONDataError as err:
                schema, model = _annotation_label(schema_id, item)
                problems.append(
                    {"file": label, "schema": schema, "model": model, "schema_version": None, "reason": str(err)}
                )
        replaced[schema_id] = converted if isinstance(value, list) else converted[0] if converted else value
    if problems:
        if len(problems) == 1:
            problem = problems[0]
            raise NotJSONDataError(
                f"{problem['file']}: the '{problem['schema']}' annotation from '{problem['model']}' is not JSON data: "
                f"{problem['reason']}",
                problems,
            )
        raise NotJSONDataError(
            f"{len(problems)} annotations are not JSON data. First, {problems[0]['file']}: the "
            f"'{problems[0]['schema']}' annotation from '{problems[0]['model']}': {problems[0]['reason']}",
            problems,
        )
    annotations = record.annotations.model_copy()  # type: ignore[attr-defined]
    annotations.__pydantic_extra__ = replaced
    return record.model_copy(update={"annotations": annotations})  # type: ignore[attr-defined]


def json_ready_serialised_annotations(annotations: Any, *, source: str) -> Any:
    """
    Return a copy of the `annotations` of a serialised file record, with every annotation record as plain JSON data.

    Raises:
        NotJSONDataError: An annotation record isn't JSON data, such as one holding NaN; the message names `source`.
    """

    def convert(schema_id: str, value: Any) -> Any:
        if isinstance(value, list):
            return [convert(schema_id, entry) for entry in value]
        if not isinstance(value, dict):
            return value
        if isinstance(value.get("annotations"), list):
            return {**value, "annotations": [convert(schema_id, entry) for entry in value["annotations"]]}
        if "record" not in value or value["record"] is None:
            return value
        try:
            return {**value, "record": to_json_record(value["record"])}
        except NotJSONDataError as err:
            raise NotJSONDataError(f"{source}: the '{schema_id}' annotation is not JSON data: {err}") from None

    if not isinstance(annotations, dict):
        return annotations
    return {schema_id: convert(schema_id, value) for schema_id, value in annotations.items()}
