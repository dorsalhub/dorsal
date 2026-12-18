# Copyright 2025-2026 Dorsal Hub LTD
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

import logging
import copy
import json
from typing import Any, Callable, Protocol, Type, TYPE_CHECKING, runtime_checkable
from uuid import uuid4

from dorsal.common.constants import ANNOTATION_MAX_SIZE_BYTES
from dorsal.common.exceptions import AnnotationExecutionError, PydanticValidationError
from dorsal.file.utils.size import human_filesize, check_record_size
from dorsal.file.schemas import open_schema_name, resolve_schema_id

if TYPE_CHECKING:
    from dorsal.file.validators.file_record import (
        AnnotationGroup,
        Annotation,
        AnnotationGroupInfo,
    )

logger = logging.getLogger(__name__)


@runtime_checkable
class ShardingStrategy(Protocol):
    fields_to_drop: list[str]

    def split(self, record: dict[str, Any]) -> list[dict[str, Any]]: ...


class ListBasedStrategy:
    """
    Splits a record by distributing a high-cardinality list field across multiple chunks.
    Optimized for O(N) performance using running byte counts.
    """

    def __init__(self, list_field: str, fields_to_drop_in_successors: list[str] | None = None):
        self.list_field = list_field
        self.fields_to_drop = fields_to_drop_in_successors or []

    def split(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        items = record.get(self.list_field)

        if not isinstance(items, list) or not items:
            return [record]

        template_0 = copy.deepcopy(record)
        template_0[self.list_field] = []

        template_n = copy.deepcopy(template_0)
        for field in self.fields_to_drop:
            if field in template_n:
                del template_n[field]

        size_template_0 = check_record_size(template_0)
        size_template_n = check_record_size(template_n)

        if size_template_0 > ANNOTATION_MAX_SIZE_BYTES:
            raise ValueError(f"Metadata header is too large ({size_template_0} bytes) to allow sharding.")

        chunks: list[dict[str, Any]] = []

        current_items: list[Any] = []
        current_chunk_size = size_template_0
        is_first_chunk = True

        for item in items:
            item_size = check_record_size(item)
            addition_cost = item_size if not current_items else (item_size + 1)

            if (current_chunk_size + addition_cost) > ANNOTATION_MAX_SIZE_BYTES:
                if not current_items:
                    raise ValueError(
                        f"A single item in '{self.list_field}' exceeds the {human_filesize(ANNOTATION_MAX_SIZE_BYTES)} limit. Cannot shard."
                    )

                base = template_0 if is_first_chunk else template_n
                chunk = base.copy()

                chunk[self.list_field] = current_items
                chunks.append(chunk)

                is_first_chunk = False
                current_items = []
                current_chunk_size = size_template_n
                addition_cost = item_size

                if (current_chunk_size + addition_cost) > ANNOTATION_MAX_SIZE_BYTES:
                    raise ValueError(
                        f"A single item in '{self.list_field}' exceeds the {human_filesize(ANNOTATION_MAX_SIZE_BYTES)} limit. Cannot shard."
                    )

            current_items.append(item)
            current_chunk_size += addition_cost

        if current_items:
            base = template_0 if is_first_chunk else template_n
            chunk = base.copy()
            chunk[self.list_field] = current_items
            chunks.append(chunk)

        return chunks


class EntityShardingStrategy(ListBasedStrategy):
    """
    Splits open/entity-extraction by entity, keeping each relation in the shard that holds the entity it
    starts from (else the entity it points to). Relations that do not fit there spill into shards of their own.
    Relations come back grouped by entity, not in their original order.
    """

    def __init__(self) -> None:
        super().__init__(list_field="entities")

    def split(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        from dorsal.file.chunking import relation_home

        entities = record.get("entities")
        relations = record.get("relations")
        if not isinstance(relations, list) or not relations:
            return super().split(record)
        if not isinstance(entities, list):
            entities = []

        template = {
            key: [] if key in ("entities", "relations") else copy.deepcopy(value) for key, value in record.items()
        }
        template.setdefault("entities", [])
        size_template = check_record_size(template)
        if size_template > ANNOTATION_MAX_SIZE_BYTES:
            raise ValueError(f"Metadata header is too large ({size_template} bytes) to allow sharding.")

        index_of_id: dict[Any, int] = {}
        for index, entity in enumerate(entities):
            if isinstance(entity, dict) and "id" in entity:
                index_of_id.setdefault(entity["id"], index)

        units: list[tuple[Any, list[Any]]] = [(entity, []) for entity in entities] or [(None, [])]
        for relation in relations:
            units[relation_home(relation, index_of_id)][1].append(relation)

        chunks: list[dict[str, Any]] = []
        current_entities: list[Any] = []
        current_relations: list[Any] = []
        current_size = size_template

        def flush() -> None:
            nonlocal current_entities, current_relations, current_size
            chunk = template.copy()
            chunk["entities"] = current_entities
            chunk["relations"] = current_relations
            chunks.append(chunk)
            current_entities, current_relations, current_size = [], [], size_template

        def add(target: list[Any], item: Any, item_size: int, field: str) -> None:
            nonlocal current_size
            cost = item_size + (1 if target else 0)
            if current_size + cost > ANNOTATION_MAX_SIZE_BYTES:
                if not current_entities and not current_relations:
                    raise ValueError(
                        f"A single item in '{field}' exceeds the {human_filesize(ANNOTATION_MAX_SIZE_BYTES)} limit. Cannot shard."
                    )
                flush()
                target = current_entities if field == "entities" else current_relations
                cost = item_size
            target.append(item)
            current_size += cost

        for entity, entity_relations in units:
            relation_sizes = [check_record_size(relation) for relation in entity_relations]
            entity_size = check_record_size(entity) if entity is not None else 0
            unit_size = sum(relation_sizes) + len(relation_sizes) + (entity_size + 1 if entity is not None else 0)
            if current_relations and not current_entities:
                flush()
            has_content = bool(current_entities or current_relations)
            if (
                has_content
                and current_size + unit_size > ANNOTATION_MAX_SIZE_BYTES
                and size_template + unit_size <= ANNOTATION_MAX_SIZE_BYTES
            ):
                flush()
            if entity is not None:
                add(current_entities, entity, entity_size, "entities")
            for relation, relation_size in zip(entity_relations, relation_sizes, strict=True):
                add(current_relations, relation, relation_size, "relations")

        if current_entities or current_relations:
            flush()

        return chunks


class StringShardingStrategy:
    """
    Splits a record by chunking a massive string field (e.g. LLM response text).
    Handles UTF-8 boundaries and JSON escaping overhead.
    """

    def __init__(self, text_field: str, fields_to_drop_in_successors: list[str] | None = None):
        self.text_field = text_field
        self.fields_to_drop = fields_to_drop_in_successors or []

    def split(self, record: dict[str, Any]) -> list[dict[str, Any]]:
        text = record.get(self.text_field, "")
        if not text or not isinstance(text, str):
            return [record]

        base_template = copy.deepcopy(record)
        base_template[self.text_field] = ""

        skeleton_size = check_record_size(base_template)

        safety_buffer = 4096

        capacity = ANNOTATION_MAX_SIZE_BYTES - skeleton_size - safety_buffer

        if capacity < 1024:
            raise ValueError(
                f"Metadata header is too large ({skeleton_size} bytes). "
                "Not enough room left to shard text content safely."
            )

        chunks: list[dict[str, Any]] = []

        text_bytes = text.encode("utf-8")
        total_bytes = len(text_bytes)
        offset = 0

        while offset < total_bytes:
            end = min(offset + capacity, total_bytes)
            while end > offset and end < total_bytes and (text_bytes[end] & 0xC0) == 0x80:
                end -= 1

            if end == offset:
                raise ValueError("Unable to split text: single character exceeds chunk capacity.")

            chunk_str = text_bytes[offset:end].decode("utf-8")
            chunk_record = copy.deepcopy(base_template)
            chunk_record[self.text_field] = chunk_str

            if offset > 0:
                for f in self.fields_to_drop:
                    chunk_record.pop(f, None)

            if check_record_size(chunk_record) > ANNOTATION_MAX_SIZE_BYTES:
                logger.debug("Chunk exceeded limit due to escaping overhead. Shrinking and retrying.")
                capacity = int(capacity * 0.9)
                if capacity < 100:
                    raise ValueError("Cannot shrink chunk further; text contains extremely high-overhead characters.")
                continue

            chunks.append(chunk_record)
            offset = end

        return chunks


SHARDING_REGISTRY: dict[str, ShardingStrategy] = {
    "open/document-extraction": ListBasedStrategy(list_field="blocks"),
    "open/object-detection": ListBasedStrategy(list_field="objects"),
    "open/entity-extraction": EntityShardingStrategy(),
    "open/classification": ListBasedStrategy(list_field="labels"),
    "open/audio-transcription": ListBasedStrategy(list_field="segments", fields_to_drop_in_successors=["text"]),
    "open/regression": ListBasedStrategy(list_field="points"),
    "open/ranking": ListBasedStrategy(list_field="results"),
    "open/temporal-segmentation": ListBasedStrategy(list_field="segments"),
    "open/llm-output": StringShardingStrategy(
        text_field="response_data", fields_to_drop_in_successors=["prompt", "generation_params"]
    ),
    # Unsupported
    # "open/geolocation" - no appropriate sharding strategy yet
    # "open/generic" - never breaches 1MiB
    # "open/embedding" - never breaches 1MiB
}


def process_record_for_sharding(schema_id: str | None, record: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Checks if a record exceeds the global size limit and shards it if a strategy exists.
    """
    if schema_id is not None:
        schema_id = resolve_schema_id(schema_id)
    size = check_record_size(record)

    if size <= ANNOTATION_MAX_SIZE_BYTES:
        return [record]

    if schema_id is None:
        raise ValueError(
            f"Record exceeds limit ({human_filesize(size)}) but no schema_id was provided to determine a sharding strategy."
        )

    strategy = SHARDING_REGISTRY.get(schema_id)

    if strategy is None:
        raise ValueError(
            f"Record for '{schema_id}' exceeds limit ({human_filesize(size)}) and this schema does not support sharding. Please reduce the record size."
        )

    logger.info(
        "Record for '%s' exceeds limit (%s). Attempting sharding strategy: %s...",
        schema_id,
        human_filesize(size),
        strategy.__class__.__name__,
    )

    chunks = strategy.split(record)

    logger.info("Successfully sharded record into %d chunks.", len(chunks))
    return chunks


def _record_fits_strategy(schema_id: str, strategy: ShardingStrategy, record: dict[str, Any]) -> bool:
    if isinstance(strategy, ListBasedStrategy):
        items = record.get(strategy.list_field)
        if not isinstance(items, list):
            return False
        if strategy.list_field == "segments" and items and isinstance(items[0], dict):
            looks_temporal = "label" in items[0] and "text" not in items[0]
            return looks_temporal == (schema_id == "open/temporal-segmentation")
        return True
    if isinstance(strategy, StringShardingStrategy):
        return isinstance(record.get(strategy.text_field), str)
    return False


def reassemble_record(group: AnnotationGroup) -> tuple[str, dict[str, Any]]:
    """
    Reassembles a sharded AnnotationGroup into a single atomic record, joining its shards in `group.index` order.

    For a record that was also split into parts, reassemble each part's group, then join the parts' lists in
    `source.execution_part` order.

    Returns: (schema_id, record_dict)
    """
    return _reassemble_record(group, lambda record: record.model_dump())


def _reassemble_record(group: AnnotationGroup, dump: Callable[[Any], dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    from dorsal.file.validators.file_record import ShardedAnnotation

    if not group.annotations:
        raise ValueError("Cannot reassemble an empty AnnotationGroup.")

    try:
        chunks = [ShardedAnnotation.model_validate(ann, from_attributes=True) for ann in group.annotations]
    except PydanticValidationError as e:
        from dorsal.common.validators.json_schema import format_pydantic_errors

        raise ValueError(
            f"Sharding integrity error: Chunk missing required fields. Details: {format_pydantic_errors(e)}"
        ) from None

    sorted_chunks = sorted(chunks, key=lambda x: x.group.index)
    head = sorted_chunks[0]
    total = head.group.total

    if len(sorted_chunks) != total:
        raise ValueError(f"Incomplete group: Expected {total} chunks, got {len(sorted_chunks)}")

    head_record = dump(head.record)
    strategy: ShardingStrategy | None = None
    matched_schema_id: str | None = None

    if head.schema_id in SHARDING_REGISTRY and _record_fits_strategy(
        head.schema_id, SHARDING_REGISTRY[head.schema_id], head_record
    ):
        matched_schema_id = head.schema_id
        strategy = SHARDING_REGISTRY[head.schema_id]
    else:
        for schema_id, strat in SHARDING_REGISTRY.items():
            if _record_fits_strategy(schema_id, strat, head_record):
                strategy = strat
                matched_schema_id = schema_id
                break

    if not strategy or matched_schema_id is None:
        raise ValueError("Could not detect sharding strategy from record structure.")

    reassembled_record = copy.deepcopy(head_record)

    if isinstance(strategy, ListBasedStrategy):
        master_list = reassembled_record[strategy.list_field]
        chunk_records = [dump(chunk.record) for chunk in sorted_chunks[1:]]
        for chunk_data in chunk_records:
            items = chunk_data.get(strategy.list_field, [])
            master_list.extend(items)

        if isinstance(strategy, EntityShardingStrategy):
            from dorsal.file.chunking import merge_relations

            relations = merge_relations([head_record, *chunk_records])
            if relations is not None:
                reassembled_record["relations"] = relations

    elif isinstance(strategy, StringShardingStrategy):
        text_parts = [reassembled_record[strategy.text_field]]
        for chunk in sorted_chunks[1:]:
            chunk_data = dump(chunk.record)
            part = chunk_data.get(strategy.text_field, "")
            text_parts.append(part)

        reassembled_record[strategy.text_field] = "".join(text_parts)

    return matched_schema_id, reassembled_record


def build_annotation_or_annotationgroup(
    *,
    schema_id: str,
    record_data: dict[str, Any],
    source: dict[str, Any],
    schema_version: str | None = None,
    private: bool | None = None,
) -> Annotation | AnnotationGroup:
    """
    Safely constructs a typed Annotation or AnnotationGroup from a dictionary.

    If record exceeds the maximum allowed byte size (1MiB), splits using the registered sharding strategy.

    Args:
        schema_id: The validation schema ID (e.g., 'document-extraction').
        record_data: The raw extracted dictionary.
        source: The dictionary describing the annotation's source.
        schema_version: Optional schema version string.
        private: Visibility status.

    Returns:
        Annotation: If the record fits in one chunk.
        AnnotationGroup: If the record was sharded.

    Raises:
        EmbeddingTooLargeError: An `embedding` record's dense vector is longer than DENSE_EMBEDDING_MAX_VALUES.
        AnnotationExecutionError: If data parsing, sharding, or Pydantic instantiation fails.
    """
    schema_id = resolve_schema_id(schema_id)
    from dorsal.file.validators.file_record import (
        Annotation,
        AnnotationGroup,
        AnnotationGroupInfo,
        CORE_MODEL_ANNOTATION_WRAPPERS,
        GenericFileAnnotation,
    )

    if open_schema_name(schema_id) == "embedding":
        from dorsal.file.chunking import check_dense_embedding

        check_dense_embedding(record_data)

    try:
        chunks = process_record_for_sharding(schema_id, record_data)
    except ValueError as e:
        logger.exception("Annotation processing/sharding failed for '%s'.", schema_id)
        raise AnnotationExecutionError(f"Annotation processing failed for '{schema_id}': {e}") from e

    wrapper_class: Type[Annotation] = CORE_MODEL_ANNOTATION_WRAPPERS.get(schema_id, Annotation)

    def _create_wrapped_chunk(chunk_data: dict[str, Any], group_info: AnnotationGroupInfo | None = None) -> Annotation:
        try:
            GenericFileAnnotation(**chunk_data)
        except PydanticValidationError as err:
            group_info_str = f" (Chunk {group_info.index}/{group_info.total})" if group_info else ""
            logger.exception(
                "Failed to validate model output against GenericFileAnnotation for dataset '%s'%s.",
                schema_id,
                group_info_str,
            )
            raise AnnotationExecutionError(
                f"Output for dataset '{schema_id}'{group_info_str} is incompatible with the base annotation structure."
            ) from err

        try:
            return wrapper_class(
                record=chunk_data,
                private=private,
                source=source,
                schema_id=schema_id,
                schema_version=schema_version,
                group=group_info,
            )
        except PydanticValidationError as err:
            logger.exception("Failed to instantiate wrapper class '%s'.", wrapper_class.__name__)
            from dorsal.common.validators.json_schema import format_pydantic_errors

            raise AnnotationExecutionError(
                f"Failed to create annotation wrapper for '{schema_id}': {format_pydantic_errors(err)}"
            ) from err

    if len(chunks) == 1:
        logger.debug(
            "Creating atomic annotation wrapper '%s' for dataset '%s'.",
            wrapper_class.__name__,
            schema_id,
        )
        return _create_wrapped_chunk(chunk_data=chunks[0], group_info=None)

    group_uid = uuid4()
    total_chunks = len(chunks)
    group_items: list[Annotation] = []

    logger.info(
        "Payload for '%s' exceeds size limits. Splitting into %d chunks (Group ID: %s).",
        schema_id,
        total_chunks,
        group_uid,
    )

    for index, chunk_payload in enumerate(chunks):
        chunk_meta = AnnotationGroupInfo(id=group_uid, index=index, total=total_chunks)
        annotation_chunk = _create_wrapped_chunk(chunk_data=chunk_payload, group_info=chunk_meta)
        group_items.append(annotation_chunk)

    return AnnotationGroup(annotations=group_items)
