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
import functools
from functools import wraps
import importlib
import inspect
import json
import logging
import os
import re
import threading
import time
from typing import Any, Callable, NamedTuple, Sequence, Type, TYPE_CHECKING, TypeVar, cast
import uuid
from collections.abc import Mapping

from pydantic import BaseModel, Field, ConfigDict, TypeAdapter, ValidationInfo, field_validator

from dorsal.common import constants
from dorsal.common.exceptions import (
    BaseModelProcessingError,
    DataQualityError,
    DependencyCheckError,
    DependencyNotMetError,
    EmbeddingTooLargeError,
    ModelExecutionError,
    ModelImportError,
    ModelOutputValidationError,
    ModelRunnerConfigError,
    MissingHashError,
    NotJSONDataError,
    PipelineIntegrityError,
    PydanticValidationError,
)
from dorsal.common.json_data import to_json_record
from dorsal.common.model import is_pydantic_model_class, AnnotationModel, AnnotationModelSource, NamedOutput
from dorsal.common.validators import (
    CallableImportPath,
    JsonSchemaValidator,
    import_callable,
    json_schema_validate_records,
)
from dorsal.common.validators.json_schema import (
    ERROR_MESSAGE_LIMIT,
    PYDANTIC_ERRORS_LIMIT,
    bound_pydantic_errors,
    format_pydantic_errors,
    preview_record,
    shorten_text,
)
from dorsal.file.linters import apply_linter
from dorsal.file.schemas import schema_version_of
from dorsal.file.validators.numbers import (
    ON_BAD_NUMBER_DEFAULT,
    ConvertedValue,
    DroppedValue,
    NumberChanges,
    OnBadNumber,
    check_on_bad_number,
    log_number_changes,
    number_rejection_reason,
)

T = TypeVar("T", bound=BaseModel)

if TYPE_CHECKING:
    from dorsal.file.validators.file_record import FileRecord, FileRecordStrict
    from dorsal.file.validators.open_schema import OpenSchemaValidator
    from dorsal.file.configs.model_runner import (
        DependencyConfig,
        ModelRunnerPipelineStep,
        ModelRunnerDependencyConfig,
        RunModelResult,
    )

logger = logging.getLogger(__name__)

_SECRET_OPTION_WORDS = frozenset(
    {"auth", "authorization", "bearer", "cookie", "credential", "credentials", "key", "pwd", "token"}
)
_SECRET_OPTION_SUFFIXES = (
    "password",
    "passwd",
    "passphrase",
    "secret",
    "token",
    "apikey",
    "accesskey",
    "privatekey",
    "secretkey",
    "credential",
    "credentials",
)
_OPTION_NAME_WORD = re.compile(r"[A-Z]{2,}s(?![a-z])|[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


def _is_secret_word(word: str) -> bool:
    return word in _SECRET_OPTION_WORDS or word.endswith(_SECRET_OPTION_SUFFIXES)


def _is_secret_option(name: Any) -> bool:
    words = (word.lower() for word in _OPTION_NAME_WORD.findall(str(name)))
    return any(_is_secret_word(word) or (word.endswith("s") and _is_secret_word(word[:-1])) for word in words)


def _redact_value(value: Any, seen: frozenset[int] = frozenset()) -> Any:
    if not isinstance(value, (Mapping, list, tuple)):
        return value
    if id(value) in seen:
        return "<recursive>"
    seen = seen | {id(value)}
    if isinstance(value, Mapping):
        return {
            key: "<redacted>" if _is_secret_option(key) else _redact_value(item, seen) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item, seen) for item in value]
    return tuple(_redact_value(item, seen) for item in value)


def _options_for_log(options: dict[str, Any]) -> Any:
    if not options:
        return "None"
    try:
        return _redact_value(options)
    except Exception:
        return "<options could not be shown>"


def model_debug_timer(method):
    """
    Decorates method - provides execution time.
    - Stores execution time of each model in `time_taken` instance mapping
    - Requires: `self.debug = True` on ModelRunner instance
    """

    @wraps(method)
    def _impl(instance, annotation_model: AnnotationModel, *method_args, **method_kwargs):
        if instance.debug:
            model_name = getattr(annotation_model, "__name__", "unknown")
            start_time = time.perf_counter()
            results = method(instance, annotation_model, *method_args, **method_kwargs)
            end_time = time.perf_counter()
            instance.time_taken[model_name] = end_time - start_time
            for res in results:
                res.time_taken = instance.time_taken.get(model_name)
            return results
        return method(instance, annotation_model, *method_args, **method_kwargs)

    return _impl


_warned_pipeline_schema_ids: set[tuple[str, str]] = set()


def _checks_numbers(validation_model: Any) -> bool:
    from dorsal.file.validators.open_schema import OpenSchemaValidator

    return isinstance(validation_model, OpenSchemaValidator) and validation_model.checks_numbers


@functools.lru_cache(maxsize=1)
def _oatschema_version() -> str:
    import oatschema

    return oatschema.__version__


def _warn_deprecated_pipeline_schema_ids(pipeline: list[dict[str, Any]], source: Any) -> None:
    """Log a warning, once per source and schema id, for each pipeline step using a deprecated `open/` schema id."""
    from dorsal.file.schemas import deprecated_schema_id_message, is_deprecated_schema_id

    for step in pipeline:
        schema_id = step.get("schema_id") if isinstance(step, dict) else None
        if not is_deprecated_schema_id(schema_id):
            continue
        key = (str(source), cast(str, schema_id))
        if key in _warned_pipeline_schema_ids:
            continue
        _warned_pipeline_schema_ids.add(key)
        logger.warning("Model pipeline (%s): %s", source, deprecated_schema_id_message(cast(str, schema_id)))


class _FileState(threading.local):
    def __init__(self) -> None:
        self.number_changes: dict[str, list[NumberChanges]] = {}
        self.errors: dict[str, "RunModelResult"] = {}
        self.runs: list[list[NumberChanges]] = []
        self.depth = 0

    def __reduce__(self) -> tuple[type["_FileState"], tuple[()]]:
        return (_FileState, ())


class ModelRunner:
    exclude_none: bool = True

    def __init__(
        self,
        pipeline_config: str | list[dict[str, Any]] | None = "default",
        debug: bool = False,
        single_model_mode: bool = False,
        *,
        on_bad_number: OnBadNumber = ON_BAD_NUMBER_DEFAULT,
    ):
        """
        Initializes the ModelRunner.

        Args:
            pipeline_config: Configuration for models to run after the base model.
                - str: "default", uses the default built-in pipeline.
                - str: Any string other than "default" is a file path to a JSON file containing the pipeline configuration list.
                - list: A direct list of configuration dictionaries. An empty list [] means
                        only the base model will be run with its effective options.
                - None: No pipeline will be set up. Useful for when you only need
            debug: If True, enables timing of model executions.
            single_model_mode: If True, supresses warning about the pipeline_config being set to None
            on_bad_number: What to do with a bad number in an OATS record: "drop" (default) removes a bad optional
                           value and reports it, "raise" rejects the record.
        """
        from dorsal.common.config import load_config

        self.pipeline: "list[ModelRunnerPipelineStep]" = []
        self.pipeline_config_source: str
        if pipeline_config is None:
            self.pipeline_config_source = "No pipeline"
        elif pipeline_config == "default":
            _, config_path = load_config()
            self.pipeline_config_source = f"dorsal.toml {config_path}"
        elif isinstance(pipeline_config, str):
            self.pipeline_config_source = f"JSON Path: {pipeline_config}"
        elif isinstance(pipeline_config, list):
            self.pipeline_config_source = f"Custom {len(pipeline_config)} step pipeline"
        else:
            raise ModelRunnerConfigError(f"Invalid pipeline_config type: {type(pipeline_config).__name__}")

        self.pipeline_config = pipeline_config
        self.debug = debug
        self.time_taken: dict[str, float] = {}
        self.on_bad_number: OnBadNumber = check_on_bad_number(on_bad_number)
        self._file_state = _FileState()

        self.pre_model = self._load_pre_pipeline_model_step()

        if pipeline_config is None:
            if not single_model_mode:
                logger.warning(
                    "Pipeline is being executed with pipeline_config set to `None` - this means any config will be ignored."
                )
        else:
            self.pipeline = self._load_raw_pipeline_config_steps(config=pipeline_config)

        self._log_warnings_for_duplicate_models(self.pipeline)

        self.pre_model_options: dict[str, Any] | None = self.pre_model.options

        if self.pipeline and self._is_matching_model_step(
            self.pipeline[0],
            self.pre_model.annotation_model.module,
            self.pre_model.annotation_model.name,
        ):
            logger.debug(
                "First step of the loaded pipeline matches the base model definition. "
                "Using options from this step for the base model execution."
            )
            self.pre_model_options = self.pipeline[0].options
            self.pipeline = self.pipeline[1:]
            logger.debug(
                "Base model options have been updated. The effective pipeline to run will start "
                "from the second step of the loaded configuration."
            )
        else:
            logger.debug(
                "Using default options for base model execution. The effective pipeline to run will "
                "consist of all loaded steps (if any)."
            )

        logger.debug(
            "ModelRunner initialized. Debug mode: %s. Pipeline models to run: %d. Config source: '%s'",
            "ON" if self.debug else "OFF",
            len(self.pipeline),
            self.pipeline_config_source,
        )

    @staticmethod
    def _get_schema_for_model(annotator_class: Type[AnnotationModel]) -> dict[str, str]:
        """Extracts expected types from the model's model_config.toml, if available."""
        import importlib.resources
        import tomllib

        try:
            resource_path = importlib.resources.files(annotator_class.__module__) / "model_config.toml"
            if resource_path.is_file():
                config_data = tomllib.loads(resource_path.read_text(encoding="utf-8"))
                raw_options = config_data.get("options", {})
                schema = {}
                for k, v in raw_options.items():
                    if isinstance(v, dict):
                        if "type" in v:
                            schema[k] = v["type"]
                        elif "default" in v:
                            schema[k] = type(v["default"]).__name__
                        else:
                            schema[k] = "str"
                    else:
                        schema[k] = type(v).__name__
                return schema
        except Exception as e:
            logger.debug("Could not extract schema for %s: %s", annotator_class.__name__, e)

        return {}

    @staticmethod
    def _coerce_options(raw_options: dict[str, Any], schema: dict[str, str]) -> dict[str, Any]:
        """Safely coerces string options into their expected types based on the schema."""
        coerced = {}
        for key, val in raw_options.items():
            if key not in schema or not isinstance(val, str):
                coerced[key] = val
                continue

            expected_type = schema[key].lower()

            if expected_type in ("bool", "boolean"):
                coerced[key] = val.lower() in ("true", "yes", "1", "t", "y")
            elif expected_type in ("int", "integer"):
                try:
                    coerced[key] = int(val)
                except ValueError:
                    coerced[key] = val
            elif expected_type in ("float", "double"):
                try:
                    coerced[key] = float(val)
                except ValueError:
                    coerced[key] = val
            else:
                coerced[key] = val

        return coerced

    @staticmethod
    def _redact_options(options: dict[str, Any]) -> dict[str, Any]:
        """Returns a copy of `options` that is safe to log, with secret-looking values replaced at any depth."""
        return _redact_value(options)

    def _load_pre_pipeline_model_step(self) -> ModelRunnerPipelineStep:
        from dorsal.file.configs.model_runner import (
            BASE_ANNOTATION_MODEL,
            ModelRunnerPipelineStep,
        )

        try:
            pre_model = ModelRunnerPipelineStep(**BASE_ANNOTATION_MODEL)
        except PydanticValidationError as err:
            logger.critical(
                "Failed to validate internal BASE_ANNOTATION_MODEL structure: %s. This is a critical setup error.",
                format_pydantic_errors(err),
            )
            raise ModelRunnerConfigError("Internal BASE_ANNOTATION_MODEL is invalid.", original_exception=err) from err
        return pre_model

    def _load_raw_pipeline_config_steps(self, config: str | list[dict[str, Any]]) -> list[ModelRunnerPipelineStep]:
        """
        Loads and validates the raw pipeline configuration steps from the provided source.
        These steps run *after* the initial base model.

        - If config is None, loads default pipeline from config toml.
        - If config is an empty list [], returns an empty list (only base model runs).
        - If config is a path or a non-empty list, loads and validates those steps.
        """
        from dorsal.common.config import load_config
        from dorsal.file.configs.model_runner import ModelRunnerPipelineStep

        pipeline: list[dict[str, Any]]
        if config == "default":
            logger.debug("Using 'default' pipeline config")
            full_config, _ = load_config()
            pipeline = full_config.get("model_pipeline", [])
        elif isinstance(config, list):
            if not config:
                logger.info("pipeline_config is an empty list. Only the base annotation model will run.")
            else:
                logger.info(f"User-defined {len(config)}-step pipeline.")
            pipeline = config
        elif isinstance(config, str):
            logger.info("Loading pipeline configuration from file: %s", config)
            try:
                with open(config, "r") as fp:
                    loaded_json = json.load(fp)
                if not isinstance(loaded_json, list):
                    raise ModelRunnerConfigError(
                        f"Pipeline config file '{config}' content must be a JSON list, got {type(loaded_json).__name__}."
                    )
                pipeline = loaded_json
                if not pipeline:
                    logger.info("Pipeline config file '%s' contained an empty list.", config)
            except FileNotFoundError as err:
                logger.error("Pipeline config file not found: %s", config, exc_info=True)
                raise ModelRunnerConfigError(
                    f"Pipeline config file not found: {config}", original_exception=err
                ) from err
            except json.JSONDecodeError as err:
                logger.error(
                    "Failed to parse pipeline config file %s as JSON: %s",
                    config,
                    err.msg,
                    exc_info=True,
                )
                raise ModelRunnerConfigError(
                    f"Cannot parse pipeline config file {config} as JSON: {err.msg}",
                    original_exception=err,
                ) from err
            except Exception as err:
                logger.error(
                    "Unexpected error reading or parsing pipeline config file %s: %s",
                    config,
                    err,
                    exc_info=True,
                )
                raise ModelRunnerConfigError(f"Cannot read/parse config file {config}", original_exception=err) from err
        else:
            raise ModelRunnerConfigError(f"Invalid pipeline_config type during raw load: {type(config).__name__}")

        if not pipeline:
            logger.info(
                "Pipeline configuration (from source: '%s') is empty. "
                "Only the base model will be executed (with its default options).",
                self.pipeline_config_source,
            )
            return []

        _warn_deprecated_pipeline_schema_ids(pipeline, source=self.pipeline_config_source)
        validated_pipeline: list[ModelRunnerPipelineStep] = []
        for i, step_config_dict in enumerate(pipeline):
            try:
                validated_step = ModelRunnerPipelineStep.model_validate(step_config_dict)
                validated_pipeline.append(validated_step)
            except PydanticValidationError as err:
                error_details = format_pydantic_errors(err)
                logger.error(
                    "Invalid configuration for pipeline step at index %d (source: '%s'): %s. Step data: %s",
                    i,
                    self.pipeline_config_source,
                    error_details,
                    preview_record(step_config_dict, limit=500),
                )
                raise ModelRunnerConfigError(
                    f"Invalid config for pipeline step {i} (source: '{self.pipeline_config_source}'). Details: {error_details}",
                    original_exception=err,
                ) from err

        logger.debug(
            "Pipeline successfully loaded and validated with %d step(s) from source: '%s'.",
            len(validated_pipeline),
            self.pipeline_config_source,
        )
        return validated_pipeline

    def _log_warnings_for_duplicate_models(self, pipeline_steps: list[ModelRunnerPipelineStep]) -> None:
        """Checks for and logs warnings if duplicate annotation models are found in the pipeline config."""
        seen_model_identifiers: set[tuple[str, str]] = set()
        if not pipeline_steps:
            return

        for i, step in enumerate(pipeline_steps):
            model_identifier = (
                step.annotation_model.module,
                step.annotation_model.name,
            )
            model_path_str = f"{step.annotation_model.module}.{step.annotation_model.name}"

            if model_identifier in seen_model_identifiers:
                logger.warning(
                    f"Configuration Warning: Duplicate model '{model_path_str}' found in pipeline configuration at "
                    f"step index {i} (0-indexed, relative to loaded config). This model identifier was already defined "
                    f"earlier in the pipeline. While allowed, ensure this is intentional, as it may lead to "
                    f"redundant processing or overwriting of results during the merge phase if model IDs are identical."
                )
            else:
                seen_model_identifiers.add(model_identifier)

    def _is_matching_model_step(
        self, step_config: ModelRunnerPipelineStep, target_module: str, target_name: str
    ) -> bool:
        """Checks if a pipeline step matches a target model module and name."""
        return step_config.annotation_model.module == target_module and step_config.annotation_model.name == target_name

    def _load_model_and_validator_classes(
        self, config_step: ModelRunnerPipelineStep
    ) -> tuple[Type[AnnotationModel], Type[BaseModel] | JsonSchemaValidator | None]:
        try:
            annotator_callable = import_callable(config_step.annotation_model)
            if not (inspect.isclass(annotator_callable) and issubclass(annotator_callable, AnnotationModel)):
                raise TypeError(
                    f"Imported annotator '{config_step.annotation_model.name}' is not a valid AnnotationModel."
                )
            annotator_class = cast(Type[AnnotationModel], annotator_callable)
            logger.debug("Imported annotation model: %s", config_step.annotation_model.name)
        except (ImportError, AttributeError, TypeError) as err:
            raise ModelImportError(
                f"Failed to import model from config: {config_step.annotation_model.module}.{config_step.annotation_model.name}",
                original_exception=err,
            ) from err

        from dorsal.file.configs.model_runner import resolve_open_schema_step_validator

        validator: Type[BaseModel] | JsonSchemaValidator | None = None

        try:
            validator = resolve_open_schema_step_validator(config_step)
        except (ValueError, RuntimeError) as err:
            raise ModelImportError(
                f"{config_step.schema_id} (schema version "
                f"{config_step.schema_version or constants.OPEN_VALIDATION_SCHEMAS_VER}) validator",
                original_exception=err,
            ) from err

        if validator is None and config_step.validation_model is not None:
            if isinstance(config_step.validation_model, dict):
                try:
                    from dorsal.common.validators.json_schema import (
                        get_json_schema_validator,
                    )

                    validator = get_json_schema_validator(schema=config_step.validation_model)
                    logger.debug("Created JsonSchemaValidator instance from dictionary schema.")
                except Exception as err:
                    raise ModelImportError(
                        "Failed to create JsonSchemaValidator from the provided schema dictionary.",
                        original_exception=err,
                    ) from err
            else:
                try:
                    validator_callable = import_callable(config_step.validation_model)

                    if isinstance(validator_callable, JsonSchemaValidator):
                        validator = validator_callable

                    elif is_pydantic_model_class(validator_callable):
                        validator = cast(Type[BaseModel], validator_callable)
                    else:
                        raise TypeError(
                            f"Imported validator '{config_step.validation_model.name}' is not a Pydantic model or JsonSchemaValidator instance."
                        )

                    logger.debug(
                        "Imported validation model: %s",
                        config_step.validation_model.name,
                    )
                except (ImportError, AttributeError, TypeError) as err:
                    raise ModelImportError(
                        f"Failed to import validator from config: {config_step.validation_model.module}.{config_step.validation_model.name}",
                        original_exception=err,
                    ) from err

        return annotator_class, validator

    def _pydantic_validate_raw_annotation_model_output(
        self,
        raw_model_output: dict[str, Any] | list[dict[str, Any]],
        pydantic_class: Type[BaseModel],
        annotator_model_name: str,
        file_path: str,
        error_log_level: int = logging.WARNING,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        """Validate raw output using a Pydantic BaseModel class.

        Args:
            raw_model_output: Raw dictionary output or a list of dictionary outputs from the annotation model.
            pydantic_class: Pydantic class to validate against.
            annotator_model_name: Name of the annotation model.
            file_path: Path of the file being processed.

        Returns:
            tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]: A tuple containing:
                - List of validated data as dicts (after model_dump) if successful, else None.
                - List of Pydantic error dicts if validation fails for any record, else None.
        """
        records_to_validate = raw_model_output if isinstance(raw_model_output, list) else [raw_model_output]

        logger.debug(
            "Validating output of annotator '%s' for file '%s' using Pydantic model '%s'. Total records: %d.",
            annotator_model_name,
            file_path,
            pydantic_class.__name__,
            len(records_to_validate),
        )

        validated_records = []
        all_errors: list[dict[str, Any]] = []
        invalid_records = 0
        first_error_summary = ""

        for index, record in enumerate(records_to_validate):
            try:
                validated_model_instance = pydantic_class.model_validate(record)
                validated_records.append(
                    to_json_record(validated_model_instance.model_dump(mode="json", exclude_none=self.exclude_none))
                )
            except NotJSONDataError as err:
                invalid_records += 1
                if not first_error_summary:
                    first_error_summary = str(err)
                if len(all_errors) < PYDANTIC_ERRORS_LIMIT:
                    all_errors.append(
                        {
                            "record_index": index,
                            "path": [],
                            "validator": "type_check",
                            "error_message": str(err),
                        }
                    )
            except PydanticValidationError as err:
                invalid_records += 1
                if not first_error_summary:
                    first_error_summary = format_pydantic_errors(err)
                if len(all_errors) < PYDANTIC_ERRORS_LIMIT:
                    all_errors.extend(bound_pydantic_errors(err, max_errors=PYDANTIC_ERRORS_LIMIT - len(all_errors)))

        if invalid_records:
            logger.log(
                error_log_level,
                "Pydantic validation failed for annotator '%s' output on file '%s' with validator '%s'. "
                "Invalid records: %d of %d. First errors: %s. Raw output snippet: %s",
                annotator_model_name,
                file_path,
                pydantic_class.__name__,
                invalid_records,
                len(records_to_validate),
                first_error_summary,
                preview_record(raw_model_output, limit=200),
            )
            return None, all_errors

        logger.debug(
            "Pydantic validation successful for annotator '%s', file '%s'. Validated %d record(s).",
            annotator_model_name,
            file_path,
            len(validated_records),
        )
        return validated_records, None

    def _json_schema_validate_raw_annotation_model_output(
        self,
        raw_model_output: dict[str, Any] | list[dict[str, Any]],
        schema_validator_instance: JsonSchemaValidator,
        annotator_model_name: str,
        file_path: str,
        error_log_level: int = logging.WARNING,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
        """Validate raw output using a JsonSchemaValidator instance.

        Args:
            raw_model_output: Raw dictionary output or a list of dictionary outputs from the annotation model.
            schema_validator_instance: Pre-configured JsonSchemaValidator instance.
            annotator_model_name: Name of the annotation model.
            file_path: Path of the file being processed.

        Returns:
            tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]: A tuple containing:
                - List of raw model outputs if validation successful, else None.
                - List of JSON Schema error detail dicts if validation fails for any record, else None.
        """
        validator_type_name = schema_validator_instance.__name__
        records_to_validate = raw_model_output if isinstance(raw_model_output, list) else [raw_model_output]

        logger.debug(
            "Validating %d output record(s) of annotator '%s' for file '%s' using JsonSchemaValidator instance of type '%s'.",
            len(records_to_validate),
            annotator_model_name,
            file_path,
            validator_type_name,
        )

        summary = json_schema_validate_records(records=records_to_validate, validator=schema_validator_instance)

        if summary.get("invalid_records", 0) == 0:
            logger.debug(
                "JSON Schema validation successful for annotator '%s', file '%s'. All %d record(s) valid.",
                annotator_model_name,
                file_path,
                len(records_to_validate),
            )
            return records_to_validate, None
        else:
            error_details: list[dict[str, Any]] = summary.get("error_details", [])
            if error_details:
                for err_detail in error_details:
                    idx = err_detail.get("record_index", 0)
                    snippet = preview_record(
                        records_to_validate[idx] if idx < len(records_to_validate) else raw_model_output, limit=200
                    )

                    logger.log(
                        error_log_level,
                        "JSON Schema validation failed for annotator '%s' on file '%s'. Record Index: %s, Path: %s, Validator: '%s', Message: %s. Raw output snippet: %s",
                        annotator_model_name,
                        file_path,
                        err_detail.get("record_index"),
                        err_detail.get("path"),
                        err_detail.get("validator"),
                        err_detail.get("error_message"),
                        snippet,
                    )
            else:
                logger.log(
                    error_log_level,
                    "JSON Schema validation failed for annotator '%s' on file '%s' (no specific error details in summary). Summary: %s. Raw output snippet: %s",
                    annotator_model_name,
                    file_path,
                    summary,
                    preview_record(raw_model_output, limit=200),
                )
            return None, error_details

    def _check_open_schema_output(
        self,
        raw_model_output: dict[str, Any] | list[dict[str, Any]],
        validator: "OpenSchemaValidator",
        annotator_model_name: str,
        file_path: str,
        on_bad_number: OnBadNumber,
        error_log_level: int = logging.WARNING,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, list[DroppedValue], list[ConvertedValue]]:
        """Check each output record's numbers with `oatschema.check_numbers`, which also validates it."""
        import oatschema

        from dorsal.common.validators.json_schema import (
            ERROR_MESSAGE_LIMIT,
            preview_record,
            shorten_text,
            validation_error_message,
        )

        records: list[Any] = raw_model_output if isinstance(raw_model_output, list) else [raw_model_output]
        checked: list[dict[str, Any]] = []
        dropped: list[DroppedValue] = []
        converted: list[ConvertedValue] = []
        errors: list[dict[str, Any]] = []
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                errors.append(
                    {
                        "record_index": index,
                        "path": [],
                        "validator": "type_check",
                        "error_message": f"Invalid record type: {type(record).__name__}",
                    }
                )
                continue
            try:
                result = validator.check_numbers([record], on_bad_number=on_bad_number)
            except oatschema.ValidationError as err:
                errors.append(
                    {
                        "record_index": index,
                        "record_preview": preview_record(record),
                        "path": list(err.path),
                        "validator": type(validator).__name__,
                        "error_message": validation_error_message(err.message, list(err.path), err.keyword),
                        "number_rejection": number_rejection_reason(err),
                    }
                )
                continue
            except TypeError as err:
                errors.append(
                    {
                        "record_index": index,
                        "path": [],
                        "validator": "type_check",
                        "error_message": shorten_text(str(err), ERROR_MESSAGE_LIMIT),
                    }
                )
                continue
            except Exception as err:
                logger.error("Unexpected %s validating record at index %d.", type(err).__name__, index)
                errors.append(
                    {
                        "record_index": index,
                        "record_preview": preview_record(record),
                        "path": [],
                        "validator": "unknown_error",
                        "error_message": "An unexpected error occurred during this record's validation: "
                        + shorten_text(str(err), ERROR_MESSAGE_LIMIT),
                    }
                )
                continue
            checked.extend(result.records)
            dropped.extend(item.model_copy(update={"record": index}) for item in result.dropped)
            converted.extend(item.model_copy(update={"record": index}) for item in result.converted)

        if errors:
            for err_detail in errors:
                logger.log(
                    error_log_level,
                    "OATS validation failed for annotator '%s' on file '%s'. Record Index: %s, Path: %s, "
                    "Validator: '%s', Message: %s",
                    annotator_model_name,
                    file_path,
                    err_detail["record_index"],
                    err_detail["path"],
                    err_detail["validator"],
                    err_detail["error_message"],
                )
            return None, errors, [], []
        return checked, None, dropped, converted

    def _validate_with_json_schema(
        self,
        raw_model_output: dict[str, Any] | list[dict[str, Any]],
        validator: JsonSchemaValidator,
        annotator_model_name: str,
        file_path: str,
        on_bad_number: OnBadNumber,
        error_log_level: int = logging.WARNING,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, list[DroppedValue], list[ConvertedValue]]:
        from dorsal.file.validators.open_schema import OpenSchemaValidator

        if isinstance(validator, OpenSchemaValidator):
            return self._check_open_schema_output(
                raw_model_output, validator, annotator_model_name, file_path, on_bad_number, error_log_level
            )
        data, errors = self._json_schema_validate_raw_annotation_model_output(
            raw_model_output=raw_model_output,
            schema_validator_instance=validator,
            annotator_model_name=annotator_model_name,
            file_path=file_path,
            error_log_level=error_log_level,
        )
        return data, errors, [], []

    def _attempt_rescue_by_chunking(
        self,
        raw_model_output: dict[str, Any] | list[dict[str, Any]],
        schema_id: str,
        validation_model: Type[BaseModel] | JsonSchemaValidator,
        model_name: str,
        file_path: str,
        on_bad_number: OnBadNumber = ON_BAD_NUMBER_DEFAULT,
    ) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None, list[DroppedValue], list[ConvertedValue]]:
        """
        Attempts to rescue validation failures by chunking oversized records.
        Returns:
            (rescued_data, rescue_errors, dropped, converted), where `record` in each change is the chunk index.
        """
        from dorsal.file.chunking import chunk_record

        raw_records = raw_model_output if isinstance(raw_model_output, list) else [raw_model_output]
        rescued_records = []
        chunk_version = (
            schema_version_of(validation_model.schema) if isinstance(validation_model, JsonSchemaValidator) else None
        )

        for rec in raw_records:
            rescued_records.extend(chunk_record(rec, schema_id, schema_version=chunk_version))

        if len(rescued_records) <= len(raw_records):
            return None, None, [], []

        logger.info(
            "Validation failed for '%s'. Attempting to rescue by semantically chunking into %d records.",
            model_name,
            len(rescued_records),
        )

        dropped: list[DroppedValue] = []
        converted: list[ConvertedValue] = []
        if isinstance(validation_model, JsonSchemaValidator):
            validated_data, rescue_error_payload, dropped, converted = self._validate_with_json_schema(
                rescued_records, validation_model, model_name, file_path, on_bad_number
            )
        else:
            validated_data, rescue_error_payload = self._pydantic_validate_raw_annotation_model_output(
                raw_model_output=rescued_records,
                pydantic_class=validation_model,
                annotator_model_name=model_name,
                file_path=file_path,
            )

        if rescue_error_payload is None:
            logger.info("Rescue successful. Model output was safely chunked and validated.")
        else:
            logger.warning("Rescue failed. The semantically chunked records still failed validation.")

        return validated_data, rescue_error_payload, dropped, converted

    @model_debug_timer
    def run_single_model(
        self,
        annotation_model: Type[AnnotationModel],
        validation_model: Type[BaseModel] | JsonSchemaValidator | None,
        file_path: str,
        base_model_result: "RunModelResult" | None = None,
        schema_id: str | None = None,
        schema_version: str | None = None,
        options: dict[str, Any] | None = None,
        ignore_linter_errors: bool = False,
        follow_symlinks: bool = True,
        progress_callback: Callable[[float, float, str], None] | None = None,
        *,
        on_bad_number: OnBadNumber | None = None,
    ) -> list["RunModelResult"]:
        """
        Runs a single annotation model and validates its output.

        This is the core execution unit for all models in the pipeline,
        including the base model.

        - **Populates Model:** Injects base file info (size, media type, etc.)
          into the model instance before running.
        - **Runs Model:** Calls the model's `.main()` method.
        - **Validates Output:** (Optional) Validates the output
          against the provided Pydantic or JSON Schema validator.

        Args:
            annotation_model: The AnnotationModel class to execute.
            validation_model: The Pydantic model or JsonSchemaValidator to
                              validate the output against.
            file_path: The absolute path to the file being processed.
            base_model_result: The result from the initial FileCoreAnnotationModel.
                               This is `None` only when running the base model itself.
            schema_id: The target schema ID for this annotation.
            schema_version: The schema version for this annotation.
            options: A dictionary of options to pass to the model's `.main()` method.
            follow_symlinks: If True (default), the model will treat the path as resolving
                              to its target. If False, it may treat it as a raw node.
            on_bad_number: "drop" or "raise", for bad numbers in OATS records. Defaults to the runner's setting.

        Returns:
            A RunModelResult object containing the model's output or an error. Values dropped from or converted
            in OATS records are listed in its `dropped` and `converted`.
        """
        from dorsal.file.configs.model_runner import RunModelResult
        from dorsal.file.schemas import resolve_schema_id

        if schema_id is not None:
            schema_id = resolve_schema_id(schema_id, depth=2)
        model_name = annotation_model.__name__
        bad_number_mode = check_on_bad_number(on_bad_number or self.on_bad_number)

        try:
            logger.debug("Instantiating model '%s' for file '%s'", model_name, file_path)
            annotation_model_instance = annotation_model(file_path=file_path)  # type: ignore[call-arg]
            annotation_model_instance.follow_symlinks = follow_symlinks
            annotation_model_instance._progress_callback = progress_callback

            if base_model_result and base_model_result.records:
                for key, value in base_model_result.records[0].items():
                    if key == "all_hashes":
                        continue
                    setattr(annotation_model_instance, key, value)

            expected_schema = self._get_schema_for_model(annotation_model)
            safe_options = self._coerce_options(options, expected_schema) if options else {}

            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Running model '%s' main method with safe options: %s",
                    model_name,
                    _options_for_log(safe_options),
                )

            raw_model_output: Any = (
                annotation_model_instance.main(**safe_options) if safe_options else annotation_model_instance.main()
            )

            named_outputs: list[tuple[str | None, Any]] = []
            if raw_model_output is None:
                named_outputs.append((None, None))
            elif (
                isinstance(raw_model_output, list) and raw_model_output and isinstance(raw_model_output[0], NamedOutput)
            ):
                for out in raw_model_output:
                    out_typed = cast(NamedOutput, out)
                    named_outputs.append((out_typed.name, out_typed.data))
            elif isinstance(raw_model_output, NamedOutput):
                named_outputs.append((raw_model_output.name, raw_model_output.data))
            else:
                named_outputs.append((None, raw_model_output))

            final_results: list[RunModelResult] = []

            for output_name, raw_data in named_outputs:
                result_data: dict[str, Any] = {
                    "name": model_name,
                    "source": {
                        "type": "Model",
                        "id": getattr(annotation_model_instance, "id", "unknown"),
                        "variant": getattr(annotation_model_instance, "variant", None),
                        "version": getattr(annotation_model_instance, "version", "0.0.0"),
                        "name": output_name,
                    },
                    "records": None,
                    "schema_id": schema_id,
                    "schema_version": schema_version,
                    "error": None,
                }

                if raw_data is None:
                    error_msg_from_instance = getattr(annotation_model_instance, "error", None)
                    error_msg = error_msg_from_instance or f"Model '{model_name}' returned None without specific error."
                    logger.warning(
                        "Model '%s' returned None for file '%s'. Detail: %s", model_name, file_path, error_msg
                    )
                    result_data["error"] = error_msg
                    final_results.append(RunModelResult(**result_data))
                    continue

                try:
                    raw_data = to_json_record(raw_data, allow_non_finite=_checks_numbers(validation_model))
                except NotJSONDataError as err:
                    logger.warning("Output from model '%s' for '%s' is not JSON data: %s", model_name, file_path, err)
                    result_data["error"] = f"Output from model '{model_name}' is not JSON data: {err}"
                    final_results.append(RunModelResult(**result_data))
                    continue

                validator_display_name = "None"
                if validation_model is not None:
                    validator_display_name = (
                        validation_model.__name__
                        if inspect.isclass(validation_model)
                        else type(validation_model).__name__
                    )

                validated_data: list[dict[str, Any]] | None = None
                validation_error_payload: list[dict[str, Any]] | str | None = None
                skipped_whole_validation = False
                dropped: list[DroppedValue] = []
                converted: list[ConvertedValue] = []

                if validation_model is None:
                    validated_data = raw_data if isinstance(raw_data, list) else [raw_data]
                else:
                    can_rescue = bool(schema_id and validation_model)
                    log_level = logging.DEBUG if can_rescue else logging.WARNING
                    if isinstance(validation_model, JsonSchemaValidator):
                        result_data["schema_version"] = schema_version_of(validation_model.schema)
                        from dorsal.file.chunking import over_list_limit

                        if can_rescue and over_list_limit(raw_data, cast(str, schema_id), validation_model.schema):
                            skipped_whole_validation = True
                            validation_error_payload = [
                                {
                                    "path": [],
                                    "validator": "maxItems",
                                    "error_message": "A record holds more items than the schema allows in one record.",
                                }
                            ]
                        else:
                            validated_data, validation_error_payload, dropped, converted = (
                                self._validate_with_json_schema(
                                    raw_data, validation_model, model_name, file_path, bad_number_mode, log_level
                                )
                            )
                    elif inspect.isclass(validation_model) and issubclass(validation_model, BaseModel):
                        validated_data, validation_error_payload = self._pydantic_validate_raw_annotation_model_output(
                            raw_model_output=raw_data,
                            pydantic_class=validation_model,
                            annotator_model_name=model_name,
                            file_path=file_path,
                            error_log_level=log_level,
                        )
                    else:
                        raise ModelRunnerConfigError(f"Unsupported validator type '{type(validation_model).__name__}'")

                if validation_error_payload is not None and schema_id and validation_model:
                    rescued_dropped: list[DroppedValue] = []
                    rescued_converted: list[ConvertedValue] = []
                    try:
                        rescued_data, rescue_errors, rescued_dropped, rescued_converted = (
                            self._attempt_rescue_by_chunking(
                                raw_model_output=raw_data,
                                schema_id=schema_id,
                                validation_model=validation_model,
                                model_name=model_name,
                                file_path=file_path,
                                on_bad_number=bad_number_mode,
                            )
                        )
                    except EmbeddingTooLargeError as err:
                        logger.warning("Validation failed for '%s': %s", model_name, err)
                        rescued_data, rescue_errors = None, None
                        validation_error_payload = [
                            {"path": "vector", "validator": "maxItems", "error_message": str(err)}
                        ]
                    if skipped_whole_validation and rescue_errors:
                        validation_error_payload = rescue_errors
                    elif skipped_whole_validation and rescued_data is None:
                        validated_data, validation_error_payload, dropped, converted = self._validate_with_json_schema(
                            raw_data,
                            cast(JsonSchemaValidator, validation_model),
                            model_name,
                            file_path,
                            bad_number_mode,
                        )
                    if rescued_data is not None and rescue_errors is None:
                        validated_data = rescued_data
                        validation_error_payload = None
                        dropped, converted = rescued_dropped, rescued_converted

                        if len(validated_data) > 1:
                            from dorsal.file.validators.open_schema import OpenSchemaValidator, stamp_checked_records

                            stamped = stamp_checked_records(
                                schema_id,
                                schema_version,
                                validation_model,
                                result_data["schema_version"],
                                validated_data,
                                on_bad_number=bad_number_mode,
                                already_checked=isinstance(validation_model, OpenSchemaValidator),
                            )
                            if stamped.rejects(bad_number_mode):
                                result_data["schema_version"] = None
                                result_data["error"] = (
                                    f"Output from model '{model_name}' was rejected: {stamped.rejection}"
                                )
                                result_data["rejected"] = stamped.number_rejection
                                final_results.append(RunModelResult(**result_data))
                                continue
                            result_data["schema_version"] = stamped.version
                            validated_data = stamped.records
                            dropped = dropped + stamped.dropped
                            converted = converted + stamped.converted
                            total_parts = len(validated_data)
                            for idx, chunk_data in enumerate(validated_data):
                                chunk_result_data = result_data.copy()
                                chunk_result_data["source"] = result_data["source"].copy()
                                chunk_result_data["source"]["execution_part"] = idx + 1
                                chunk_result_data["source"]["execution_total_parts"] = total_parts
                                chunk_result_data["records"] = [chunk_data]
                                chunk_result_data["dropped"] = [
                                    item.model_copy(update={"record": 0}) for item in dropped if item.record == idx
                                ]
                                chunk_result_data["converted"] = [
                                    item.model_copy(update={"record": 0}) for item in converted if item.record == idx
                                ]
                                log_number_changes(
                                    logger,
                                    f"part {idx + 1} of {total_parts} of '{model_name}' output for '{file_path}'",
                                    chunk_result_data["dropped"],
                                    chunk_result_data["converted"],
                                )
                                final_results.append(RunModelResult(**chunk_result_data))
                            continue

                if validation_error_payload is not None:
                    val_error = ModelOutputValidationError(
                        model_name=model_name,
                        validator_name=validator_display_name,
                        errors=cast(list[Any], validation_error_payload),
                        original_exception=None,
                    )
                    first_error_msg = ""
                    if isinstance(validation_error_payload, list) and validation_error_payload:
                        first_error = validation_error_payload[0]
                        if isinstance(first_error, dict):
                            first_error_msg = str(first_error.get("error_message", first_error.get("msg", "")))
                    base_error_str = str(val_error)
                    result_data["error"] = f"{base_error_str}: {first_error_msg}" if first_error_msg else base_error_str
                    if isinstance(validation_error_payload, list):
                        result_data["rejected"] = next(
                            (
                                error["number_rejection"]
                                for error in validation_error_payload
                                if isinstance(error, dict) and error.get("number_rejection")
                            ),
                            None,
                        )
                elif validated_data is None and validation_model is not None:
                    result_data["error"] = str(
                        ModelExecutionError(
                            model_name=model_name,
                            file_path=file_path,
                            original_exception=Exception("Validation failed for model, no specific details."),
                        )
                    )
                else:
                    if validated_data is not None:
                        try:
                            raise_on_linter_error = not ignore_linter_errors
                            for rec in validated_data:
                                apply_linter(schema_id=schema_id, record=rec, raise_on_error=raise_on_linter_error)
                        except DataQualityError as e:
                            logger.warning("Data quality linting failed for '%s'. Error: %s", model_name, e)
                            result_data["error"] = str(e)
                            final_results.append(RunModelResult(**result_data))
                            continue
                        from dorsal.file.validators.open_schema import OpenSchemaValidator, stamp_checked_records

                        stamped = stamp_checked_records(
                            schema_id,
                            schema_version,
                            validation_model,
                            result_data["schema_version"],
                            validated_data,
                            on_bad_number=bad_number_mode,
                            already_checked=isinstance(validation_model, OpenSchemaValidator),
                        )
                        if stamped.rejects(bad_number_mode):
                            result_data["schema_version"] = None
                            result_data["error"] = f"Output from model '{model_name}' was rejected: {stamped.rejection}"
                            result_data["rejected"] = stamped.number_rejection
                            final_results.append(RunModelResult(**result_data))
                            continue
                        result_data["schema_version"] = stamped.version
                        validated_data = stamped.records
                        result_data["dropped"] = dropped + stamped.dropped
                        result_data["converted"] = converted + stamped.converted
                        log_number_changes(
                            logger,
                            f"'{model_name}' output for '{file_path}'",
                            result_data["dropped"],
                            result_data["converted"],
                        )
                    result_data["records"] = validated_data

                final_results.append(RunModelResult(**result_data))

            return final_results

        except ModelRunnerConfigError:
            raise
        except PydanticValidationError as err:
            logger.error(
                "PydanticValidationError encountered for model '%s': %s", model_name, format_pydantic_errors(err)
            )
            val_error = ModelOutputValidationError(
                model_name=model_name,
                validator_name="RunModelResultInternal",
                errors=bound_pydantic_errors(err),
                original_exception=err,
            )
            return [self._build_fallback_error_result(annotation_model, schema_id, schema_version, str(val_error))]
        except Exception as err:
            logger.exception("Unexpected error executing model '%s' for file '%s'.", model_name, file_path)
            exec_error = ModelExecutionError(model_name=model_name, file_path=file_path, original_exception=err)
            return [self._build_fallback_error_result(annotation_model, schema_id, schema_version, str(exec_error))]

    def _build_fallback_error_result(self, annotation_model, schema_id, schema_version, error_msg):
        from dorsal.file.configs.model_runner import RunModelResult

        return RunModelResult(
            name=annotation_model.__name__,
            source={
                "type": "Model",
                "id": str(getattr(annotation_model, "id", "unknown")),
                "version": str(getattr(annotation_model, "version", "0.0.0")),
            },
            schema_id=schema_id,
            schema_version=schema_version,
            error=error_msg,
            records=None,
        )

    def _check_single_dependency(
        self,
        dependency_config: DependencyConfig,
        prior_model_results: "list[RunModelResult]",
        current_model_name: str,
    ) -> bool:
        def _format_callable_path_str(cp: CallableImportPath) -> str:
            return f"{cp.module}.{cp.name}"

        checker_path_obj = dependency_config.checker
        checker_path_as_str = _format_callable_path_str(checker_path_obj)

        try:
            checker_callable = import_callable(checker_path_obj)
        except (ImportError, AttributeError) as err:
            logger.error(
                "Failed to import dependency checker: %s for model '%s'",
                checker_path_as_str,
                current_model_name,
                exc_info=True,
            )
            raise DependencyCheckError(checker_path_as_str, err) from err

        logger.debug(
            "Checking dependency type '%s' for model '%s' using checker '%s'",
            dependency_config.type,
            current_model_name,
            checker_path_as_str,
        )
        try:
            is_met = checker_callable(prior_model_results, dependency_config)
        except Exception as err:
            logger.error(
                "Dependency checker '%s' raised an exception for model '%s'",
                checker_path_as_str,
                current_model_name,
                exc_info=True,
            )
            raise DependencyCheckError(checker_path_as_str, err) from err

        if is_met:
            logger.debug(
                "Dependency type '%s' met for model '%s'.",
                dependency_config.type,
                current_model_name,
            )
            return True
        else:
            dep_error = DependencyNotMetError(current_model_name, dependency_config.type, dependency_config.silent)
            if not dependency_config.silent:
                logger.warning(
                    "Dependency NOT MET: %s. Raising error to halt pipeline for this file.",
                    dep_error,
                )
                raise dep_error
            else:
                logger.debug("Dependency NOT MET: %s. Model will be skipped.", dep_error)
                return False

    def _validate_file_path(self, file_path: str, follow_symlinks: bool) -> None:
        """
        Validates that the file path exists and is suitable for processing based on the mode.

        Raises:
            FileNotFoundError: If path doesn't exist or isn't a valid target for the mode.
            IsADirectoryError: If path is a directory.
        """
        if not os.path.lexists(file_path):
            raise FileNotFoundError(f"The specified file_path does not exist: {file_path}")

        if os.path.isdir(file_path):
            raise IsADirectoryError(f"The specified path is a directory: {file_path}")

        if follow_symlinks:
            if not os.path.isfile(file_path):
                if os.path.islink(file_path):
                    raise FileNotFoundError(f"The specified path is a broken symbolic link: {file_path}")
                raise FileNotFoundError(f"The specified path is not a regular file: {file_path}")
        else:
            if not os.path.isfile(file_path) and not os.path.islink(file_path):
                raise FileNotFoundError(f"Cannot process: {file_path}")

    @property
    def number_changes(self) -> dict[str, list[NumberChanges]]:
        """
        Values dropped, converted or rejected in OATS records, by file path, for the file this thread ran last.

        Each thread sees only its own files. A thread's next `run` replaces them.
        """
        return self._file_state.number_changes

    @property
    def errors(self) -> dict[str, "RunModelResult"]:
        """
        The result of a pipeline model that failed, by file path, for the file this thread ran last.

        Each thread sees only its own files. A thread's next `run` replaces them.
        """
        return self._file_state.errors

    def _start_file(self, file_path: str) -> None:
        if self._file_state.depth == 0:
            self._file_state.number_changes.clear()
            self._file_state.errors.clear()
        else:
            self._file_state.number_changes.pop(file_path, None)

    def run(
        self, file_path: str, follow_symlinks: bool = True, calculate_hashes: bool = True
    ) -> "FileRecord | FileRecordStrict":
        """
        Run the base model and the pipeline on `file_path`, and return its record.

        `number_changes` and `errors` then hold this file's entries, until this thread runs another file. A scan
        started inside this run, by a model on the same thread, adds its file's entries to them. `number_changes`
        holds only the changes this run made for `file_path`, even if such a scan ran the same file.
        """
        state = self._file_state
        self._start_file(file_path)
        state.depth += 1
        state.runs.append([])
        try:
            return self._run_file(file_path, follow_symlinks=follow_symlinks, calculate_hashes=calculate_hashes)
        finally:
            changes = state.runs.pop()
            state.depth -= 1
            if changes:
                state.number_changes[file_path] = changes
            else:
                state.number_changes.pop(file_path, None)

    def _run_file(
        self, file_path: str, follow_symlinks: bool = True, calculate_hashes: bool = True
    ) -> "FileRecord | FileRecordStrict":
        from dorsal.file.configs.model_runner import RunModelResult
        from dorsal.file.validators.base import FileCoreValidationModel, FileCoreValidationModelStrict

        logger.debug("Starting model execution pipeline for file: %s", file_path)
        self._validate_file_path(file_path, follow_symlinks)

        all_model_results: "list[RunModelResult]" = []

        logger.debug("Processing with base file model using effective options...")
        try:
            base_annotator, base_validator = self._load_model_and_validator_classes(self.pre_model)
        except ModelImportError as err:
            logger.critical(
                "Failed to import essential base model ('%s') or its validator. Cannot proceed.",
                err.callable_path_str,
                exc_info=True,
            )
            raise

        if not calculate_hashes:
            base_validator = FileCoreValidationModel

        base_options = self.pre_model_options.copy() if self.pre_model_options else {}
        base_options["calculate_hashes"] = calculate_hashes
        if not calculate_hashes:
            base_options["calculate_similarity_hash"] = False

        base_model_results = self.run_single_model(
            annotation_model=base_annotator,
            validation_model=base_validator,
            file_path=file_path,
            schema_id=self.pre_model.schema_id,
            options=base_options,
            follow_symlinks=follow_symlinks,
        )
        self._record_number_changes(file_path, base_model_results)

        base_model_result = base_model_results[0]
        if base_model_result.error:
            logger.critical(
                "Base file model ('%s') processing failed for file '%s'. Error: %s. Pipeline cannot continue for this file.",
                base_annotator.__name__,
                file_path,
                base_model_result.error,
            )
            raise BaseModelProcessingError(f"Base model '{base_annotator.__name__}' failed: {base_model_result.error}")

        all_model_results.extend(base_model_results)
        logger.debug("Base file model processed successfully.")

        if not self.pipeline:
            logger.debug("No models in the pipeline to run.")
        else:
            logger.debug("Processing with %d model(s) from pipeline...", len(self.pipeline))

        for step_config in self.pipeline:
            if step_config.deactivated:
                logger.debug(
                    "Skipping deactivated model: %s.%s",
                    step_config.annotation_model.module,
                    step_config.annotation_model.name,
                )
                continue
            annotator_path = f"{step_config.annotation_model.module}.{step_config.annotation_model.name}"
            logger.debug("Preparing to run pipeline step for model: %s", annotator_path)

            annotator_class: Type[AnnotationModel] | None = None
            annotator_model_id = "unknown/import-failed"
            annotator_model_variant = None
            annotator_model_version = None

            try:
                annotator_class, validator_class = self._load_model_and_validator_classes(step_config)

                if not calculate_hashes and getattr(annotator_class, "requires_hashes", False):
                    logger.debug(
                        "Skipping model '%s' for shallow scan because it requires hashes.", annotator_class.__name__
                    )
                    error_result = RunModelResult(
                        name=annotator_class.__name__,
                        source={"type": "Model", "id": annotator_model_id, "version": annotator_model_version},
                        schema_id=step_config.schema_id,
                        records=None,
                        error="Skipped: Model requires hashes (deep scan).",
                    )
                    all_model_results.append(error_result)
                    continue

                annotator_model_version = annotator_class.version
                annotator_model_variant = annotator_class.variant
                annotator_model_id = annotator_class.id

                if not follow_symlinks and os.path.islink(file_path):
                    if annotator_class.follow_symlinks:
                        logger.debug(
                            "Skipping model '%s' for symlink '%s': Not resolving symbolic links.",
                            annotator_model_id,
                            file_path,
                        )
                        continue

                proceed_with_model = True
                if step_config.dependencies:
                    logger.debug(
                        "Checking %d dependenc(ies) for model '%s'",
                        len(step_config.dependencies),
                        annotator_class.__name__,
                    )
                    for dep_conf in step_config.dependencies:
                        if not self._check_single_dependency(dep_conf, all_model_results, annotator_class.__name__):
                            error_msg = f"Skipped due to unmet silent dependency (type: {dep_conf.type})"
                            error_result = RunModelResult(
                                name=annotator_class.__name__,
                                source={
                                    "type": "Model",
                                    "id": annotator_model_id,
                                    "variant": annotator_model_variant,
                                    "version": annotator_model_version,
                                },
                                schema_id=step_config.schema_id,
                                records=None,
                                error=error_msg,
                            )
                            all_model_results.append(error_result)
                            proceed_with_model = False
                            break

                if proceed_with_model:
                    logger.debug("Executing model: %s for file %s", annotator_class.__name__, file_path)

                    model_run_results = self.run_single_model(
                        annotation_model=annotator_class,
                        validation_model=validator_class,
                        file_path=file_path,
                        base_model_result=base_model_result,
                        schema_id=step_config.schema_id,
                        schema_version=step_config.schema_version,
                        options=step_config.options,
                        ignore_linter_errors=step_config.ignore_linter_errors,
                        follow_symlinks=follow_symlinks,
                    )
                    self._record_number_changes(file_path, model_run_results)

                    all_model_results.extend(model_run_results)

                    for res in model_run_results:
                        if res.error:
                            self.errors[file_path] = res
                            logger.warning("Model '%s' completed with error: %s", annotator_class.__name__, res.error)
                        else:
                            logger.debug("Model '%s' completed successfully.", annotator_class.__name__)

            except ModelImportError as err:
                logger.error(
                    "Failed to import model/validator for step '%s', skipping. Error: %s",
                    annotator_path,
                    err,
                    exc_info=True,
                )
                error_result = RunModelResult(
                    name=step_config.annotation_model.name,
                    source={
                        "type": "Model",
                        "id": annotator_model_id,
                        "variant": annotator_model_variant,
                        "version": annotator_model_version,
                    },
                    schema_id=step_config.schema_id,
                    records=None,
                    error=f"Import failed: {err.callable_path_str}: {err.original_exception}",
                )
                all_model_results.append(error_result)
                continue
            except DependencyNotMetError as err:
                logger.critical(
                    "HALTING PIPELINE for file '%s': Non-silent dependency not met for model '%s'. Error: %s",
                    file_path,
                    err.model_name,
                    err,
                )
                source_model_id = annotator_class.id if annotator_class else annotator_model_id
                source_model_version = annotator_class.version if annotator_class else annotator_model_version
                error_result = RunModelResult(
                    name=err.model_name,
                    source={
                        "type": "Model",
                        "id": source_model_id,
                        "variant": annotator_model_variant,
                        "version": source_model_version,
                    },
                    schema_id=step_config.schema_id,
                    records=None,
                    error=str(err),
                )
                all_model_results.append(error_result)
                raise
            except DependencyCheckError as err:
                logger.error(
                    "Skipping model '%s' due to failure in its dependency checker: %s",
                    annotator_class.__name__ if annotator_class else annotator_path,
                    err,
                    exc_info=True,
                )
                error_result = RunModelResult(
                    name=(annotator_class.__name__ if annotator_class else step_config.annotation_model.name),
                    source={
                        "type": "Model",
                        "id": annotator_model_id,
                        "variant": annotator_model_variant,
                        "version": annotator_model_version,
                    },
                    schema_id=step_config.schema_id,
                    records=None,
                    error=f"Dependency checker failed: {err.checker_path_str}: {err.original_exception}",
                )
                all_model_results.append(error_result)
                continue

        logger.debug(
            "Merging results from %d model execution(s) for file '%s'...",
            len(all_model_results),
            file_path,
        )
        final_file_record = self._merge_model_results(
            model_results=all_model_results, file_path_for_log=file_path, calculate_hashes=calculate_hashes
        )

        logger.debug(
            "Model execution pipeline completed successfully for file: '%s'. Final hash: %s",
            file_path,
            final_file_record.hash,
        )
        if self.debug:
            logger.debug("Model execution times for file '%s': %s", file_path, self.time_taken)
        return final_file_record

    @property
    def cache_rules(self) -> str | None:
        """
        The rules this runner makes records under; a cached record is reused only if it was made under the same.

        None when the pipeline's options can't be fingerprinted: no cached record is reused, and the record stored for
        local search carries no rules, so it is never reused either.
        """
        from dorsal.file.cache_fingerprint import UnfingerprintableValue, fingerprint

        parts: dict[str, Any] = {"base model": self.pre_model, "base model options": self.pre_model_options}
        parts.update((f"pipeline step {index}", step) for index, step in enumerate(self.pipeline))
        try:
            pipeline = fingerprint(parts)
        except UnfingerprintableValue as err:
            logger.debug("Not reusing cached records: the pipeline at %s holds %s.", err.where, err.reason)
            return None
        except RecursionError:
            logger.debug("Not reusing cached records: the pipeline's options are nested too deeply to fingerprint.")
            return None
        except Exception as err:
            logger.debug(
                "Not reusing cached records: the pipeline could not be fingerprinted (%s).", type(err).__name__
            )
            return None
        return json.dumps(
            {
                "cache": constants.CACHE_RULES_VERSION,
                "oatschema": _oatschema_version(),
                "oats": constants.OPEN_VALIDATION_SCHEMAS_VER,
                "schemas_dir": os.getenv(constants.ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR) or None,
                "pipeline": pipeline,
            },
            sort_keys=True,
        )

    def _record_number_changes(self, file_path: str, results: "list[RunModelResult]") -> None:
        for res in results:
            if res.dropped or res.converted or res.rejected:
                self._file_state.runs[-1].append(
                    NumberChanges(
                        schema_id=res.schema_id,
                        schema_version=res.schema_version,
                        source_id=res.source.id,
                        part=getattr(res.source, "execution_part", None),
                        dropped=res.dropped,
                        converted=res.converted,
                        rejected=res.rejected,
                    )
                )

    def _merge_model_results(
        self, model_results: "list[RunModelResult]", file_path_for_log: str, calculate_hashes: bool
    ) -> "FileRecord | FileRecordStrict":
        from dorsal.file.validators.file_record import FileRecord, FileRecordStrict, CORE_MODEL_ANNOTATION_WRAPPERS
        from dorsal.file.validators.base import FileCoreValidationModel, FileCoreValidationModelStrict
        from dorsal.file.sharding import build_annotation_or_annotationgroup

        if not model_results:
            logger.error(
                "Cannot merge: list of model results is empty for file '%s'.",
                file_path_for_log,
            )
            raise PipelineIntegrityError("No model results found to merge.")

        merged_data: dict[str, Any] = {"annotations": {}, "source": "disk"}
        base_model_output = model_results[0]

        if base_model_output.error or not base_model_output.records:
            logger.error(
                "Base model result has an error or no records for file '%s' at merge stage. Error: %s",
                file_path_for_log,
                base_model_output.error,
            )
            raise PipelineIntegrityError(
                f"Base model result invalid (error: {base_model_output.error}) for '{file_path_for_log}' at merge."
            )

        ValidationClass = FileCoreValidationModelStrict if calculate_hashes else FileCoreValidationModel
        try:
            base_file_data = ValidationClass.model_validate(base_model_output.records[0])
        except PydanticValidationError as err:
            error_summary = format_pydantic_errors(err)
            logger.error(
                "Failed to validate base model's record during merge for file '%s'. Errors: %s. Record: %s",
                file_path_for_log,
                error_summary,
                preview_record(base_model_output.records[0], limit=500),
            )
            raise PipelineIntegrityError(
                f"Base model record failed validation at merge for '{file_path_for_log}' - {error_summary}",
                original_exception=err,
            ) from err

        merged_data["hash"] = base_file_data.hash

        if calculate_hashes:
            if base_file_data.all_hash_ids and "DORSAL" in base_file_data.all_hash_ids:
                merged_data["validation_hash"] = base_file_data.all_hash_ids["DORSAL"]
            else:
                logger.error(
                    "DORSAL validation hash not found in base model results for file '%s'. Available hashes: %s",
                    file_path_for_log,
                    base_file_data.all_hash_ids,
                )
                raise MissingHashError(
                    f"DORSAL validation hash was not produced by the base model for file '{file_path_for_log}'."
                )
            merged_data["quick_hash"] = base_file_data.all_hash_ids.get("QUICK")
        else:
            merged_data["validation_hash"] = None
            merged_data["quick_hash"] = None

        merged_data["similarity_hash"] = base_file_data.similarity_hash

        base_dataset_id = constants.FILE_BASE_ANNOTATION_SCHEMA
        base_dump = base_model_output.model_dump(mode="json", exclude_none=self.exclude_none)
        if "records" in base_dump:
            base_records = base_dump.pop("records")
            base_dump["record"] = base_records[0] if base_records else None

        merged_data["annotations"][base_dataset_id] = base_dump

        successful_merges = 0
        skipped_due_to_error = 0

        for result in model_results[1:]:
            schema_id = result.schema_id
            if schema_id is None:
                logger.error(
                    "Skipping result from model '%s' for file '%s': No target dataset id",
                    result.name,
                    file_path_for_log,
                )
                if not result.error:
                    result.error = "No target dataset id"
                    self.errors[file_path_for_log] = result
                skipped_due_to_error += 1
                continue
            if result.error or not result.records:
                logger.debug(
                    "Skipping result from model '%s' for file '%s' (error or no record). Error: %s",
                    result.name,
                    file_path_for_log,
                    result.error,
                )
                skipped_due_to_error += 1
                continue

            try:
                source_data = result.source.model_dump(by_alias=True, exclude_none=True)

                for record_data in result.records:
                    built_payload = build_annotation_or_annotationgroup(
                        schema_id=schema_id,
                        record_data=record_data,
                        source=source_data,
                        schema_version=result.schema_version,
                        private=None,
                    )

                    result_dump = built_payload.model_dump(mode="json", exclude_none=self.exclude_none)

                    is_core_schema = schema_id in CORE_MODEL_ANNOTATION_WRAPPERS

                    if is_core_schema:
                        if schema_id in merged_data["annotations"]:
                            logger.warning(
                                "Duplicate CORE dataset ID '%s' in merge for file '%s'. Overwriting.",
                                schema_id,
                                file_path_for_log,
                            )
                        merged_data["annotations"][schema_id] = result_dump
                    else:
                        if schema_id not in merged_data["annotations"]:
                            merged_data["annotations"][schema_id] = [result_dump]
                        else:
                            current_val = merged_data["annotations"][schema_id]
                            if isinstance(current_val, list):
                                current_val.append(result_dump)
                            else:
                                merged_data["annotations"][schema_id] = [current_val, result_dump]

                successful_merges += 1

            except Exception as err:
                reason = format_pydantic_errors(err) if isinstance(err, PydanticValidationError) else str(err)
                result.error = shorten_text(
                    f"Could not build the '{schema_id}' annotation from model '{result.name}': {reason}",
                    ERROR_MESSAGE_LIMIT,
                )
                logger.error(
                    "Failed to build annotation payload (sharding/instantiation failed) for '%s' on file '%s': %s",
                    schema_id,
                    file_path_for_log,
                    result.error,
                )
                self.errors[file_path_for_log] = result
                skipped_due_to_error += 1
                continue

        logger.debug(
            "Merge complete for file '%s'. Base model processed. Annotations from pipeline successfully merged: %d. Annotations from pipeline skipped due to errors/dependencies: %d.",
            file_path_for_log,
            successful_merges,
            skipped_due_to_error,
        )

        RecordClass = FileRecordStrict if calculate_hashes else FileRecord
        try:
            file_record = RecordClass(**merged_data)
        except PydanticValidationError as err:
            logger.error(
                "Final merged record failed validation for file '%s'. Errors: %s. Data snippet: %s",
                file_path_for_log,
                format_pydantic_errors(err),
                preview_record(merged_data, limit=1000),
            )
            raise PipelineIntegrityError(
                f"Final merged record for file '{file_path_for_log}' is invalid.",
                original_exception=err,
            ) from None

        return file_record


def run_model(
    annotation_model: Type[AnnotationModel],
    file_path: str,
    *,
    schema_id: str | None = None,
    schema_version: str | None = None,
    validation_model: Type[BaseModel] | JsonSchemaValidator | None = None,
    dependencies: Sequence[ModelRunnerDependencyConfig | dict] | ModelRunnerDependencyConfig | dict | None = None,
    options: dict[str, Any] | None = None,
    debug: bool = False,
    ignore_linter_errors: bool = False,
    progress_callback: Callable[[float, float, str], None] | None = None,
    on_bad_number: OnBadNumber = ON_BAD_NUMBER_DEFAULT,
) -> list["RunModelResult"]:
    """
    Execute a single AnnotationModel in isolation.

    1.  `FileCoreAnnotationModel` retrieves base metadata.
    2.  (Optional) Checks your model's dependencies
    3.  Runs your model
    4.  Returns the result of your model's execution.

    Args:
        annotation_model: The custom AnnotationModel class you want to test (e.g., `ArchiveModel`).
        file_path: The absolute path to the file to test against.
        schema_id: (Optional) The target schema ID (e.g., "generic").
                   If this is an OATS schema, the standard validator
                   will be used automatically.
        schema_version: (Optional) The version of the OATS schema to validate against.
                        Defaults to OPEN_VALIDATION_SCHEMAS_VER.
        validation_model: (Optional) A *custom* Pydantic model or
                          JsonSchemaValidator. This overrides the
                          automatic validator from 'schema_id'.
        dependencies: (Optional) A list of dependency configs to check before running.
                      Can be Pydantic objects or raw dictionaries (from TOML).
        options: (Optional) A dictionary of options to pass to the model's `.main()` method.
        on_bad_number: For an OATS schema, what to do with a bad number (NaN, ±infinity, beyond
                       ±9007199254740991, or outside its field's bounds): "drop" (default) removes a bad optional
                       value and lists it in the result's `dropped`; "raise" rejects the record. A bad required
                       value, or one in a list, rejects the record either way. Nothing is rounded.

    Returns:
        A list of RunModelResult objects containing your model's output or any errors. Values dropped from or
        converted in OATS records are listed in each result's `dropped` and `converted`.

        A record over its schema's list limits is split into parts, one result each, with
        `source.execution_part` and `source.execution_total_parts` set. To rebuild the original record, join the
        parts' lists (such as `blocks`) in `execution_part` order.

    Raises:
        ValueError: If 'schema_id' is an OATS schema and a
                    'validation_model' is also provided, as this
                    is an ambiguous configuration, or if the OATS schema
                    is not available at 'schema_version'.
    """
    from dorsal.common.constants import OPEN_VALIDATION_SCHEMAS_VER
    from dorsal.file.configs.model_runner import (
        RunModelResult,
        ModelRunnerDependencyConfig,
    )
    from dorsal.file.annotation_models.base import FileCoreAnnotationModel

    from dorsal.file.schemas import OpenSchemaName, open_schema_name, resolve_schema_id

    from dorsal.file.validators.open_schema import get_open_schema_validator
    from dorsal.file.validators.base import FileCoreValidationModel, FileCoreValidationModelStrict

    if schema_id is not None:
        schema_id = resolve_schema_id(schema_id)
    parsed_dependencies: list[ModelRunnerDependencyConfig] = []
    schema_version = schema_version if schema_version is not None else OPEN_VALIDATION_SCHEMAS_VER
    if dependencies:
        try:
            raw_input = dependencies if isinstance(dependencies, (list, tuple)) else [dependencies]
            adapter = TypeAdapter(list[ModelRunnerDependencyConfig])
            parsed_dependencies = adapter.validate_python(raw_input)
        except Exception as e:
            return [
                RunModelResult(
                    name=getattr(annotation_model, "id", annotation_model.__name__),
                    source=AnnotationModelSource(
                        type="Model",
                        id=getattr(annotation_model, "id", "unknown"),
                        version=getattr(annotation_model, "version", "0.0.0"),
                    ),
                    records=None,
                    schema_id=schema_id,
                    schema_version=schema_version,
                    error=f"Configuration Error: Invalid dependencies format. {e}",
                )
            ]

    runner = ModelRunner(pipeline_config=None, debug=debug, single_model_mode=True, on_bad_number=on_bad_number)

    logger.info(f"Running FileCoreAnnotationModel on {file_path}...")
    core_validation_model: Type[FileCoreValidationModel]
    if annotation_model.requires_hashes:
        core_validation_model = FileCoreValidationModelStrict
        requires_hashes = True
    else:
        core_validation_model = FileCoreValidationModel
        requires_hashes = False

    requires_hashes = annotation_model.requires_hashes
    if not requires_hashes:
        logger.debug("Skipping hash calculation, as model has no strict dependency.")
    base_model_results = runner.run_single_model(
        annotation_model=FileCoreAnnotationModel,
        validation_model=core_validation_model,
        file_path=file_path,
        schema_id=constants.FILE_BASE_ANNOTATION_SCHEMA,
        options={"calculate_similarity_hash": requires_hashes, "calculate_hashes": requires_hashes},
    )

    base_model_result = base_model_results[0]
    if base_model_result.error or not base_model_result.records:
        logger.error(f"Base model failed, cannot proceed: {base_model_result.error}")
        return base_model_results

    if parsed_dependencies:
        logger.info("Checking dependencies...")
        for dep_config in parsed_dependencies:
            try:
                is_met = runner._check_single_dependency(
                    dependency_config=dep_config,
                    prior_model_results=[base_model_result],
                    current_model_name=annotation_model.__name__,
                )
            except DependencyNotMetError as e:
                error_msg = f"Skipped: Dependency not met: {e}"
                logger.warning(error_msg)
                return [
                    RunModelResult(
                        name=getattr(annotation_model, "id", annotation_model.__name__),
                        source=AnnotationModelSource(
                            type="Model",
                            id=getattr(annotation_model, "id", annotation_model.__name__),
                            version=getattr(annotation_model, "version", "0.0.0"),
                            variant=getattr(annotation_model, "variant", None),
                        ),
                        records=None,
                        schema_id=schema_id,
                        error=error_msg,
                    )
                ]

            if not is_met:
                dep_type = getattr(dep_config, "type", "Unknown")
                error_msg = f"Skipped: Silent Dependency not met: {dep_type}"
                logger.warning(error_msg)
                return [
                    RunModelResult(
                        name=getattr(annotation_model, "id", annotation_model.__name__),
                        source=AnnotationModelSource(
                            type="Model",
                            id=getattr(annotation_model, "id", annotation_model.__name__),
                            version=getattr(annotation_model, "version", "0.0.0"),
                            variant=getattr(annotation_model, "variant", None),
                        ),
                        records=None,
                        schema_id=schema_id,
                        error=error_msg,
                    )
                ]

        logger.info("All dependencies met.")

    if validation_model and schema_id and open_schema_name(schema_id) is not None:
        raise ValueError(
            f"Ambiguous configuration: You cannot provide a custom 'validation_model' when using an OATS schema_id ('{schema_id}').\n"
            f"OATS schemas use a standard, built-in validator.\n"
            f"  - To test with the standard validator: Remove the 'validation_model' argument.\n"
            f"  - To test with your custom validator: Use a custom 'schema_id' (e.g., 'my-org/my-custom-schema') or set schema_id=None."
        )

    effective_validator: Type[BaseModel] | JsonSchemaValidator | None = validation_model

    if effective_validator:
        logger.debug("Using explicitly provided 'validation_model'.")
    elif schema_id and (schema_name := open_schema_name(schema_id)) is not None:
        try:
            effective_validator = get_open_schema_validator(name=schema_name, version=schema_version)
        except RuntimeError as err:
            raise ValueError(f"OATS schema '{schema_name}' is not available at version {schema_version}.") from err
        logger.debug("Resolved 'schema_id' (%s) to standard validator.", schema_id)

    if annotation_model.__module__ == "__main__":
        logger.debug(
            "The 'annotation_model' (%s) is defined in your main script. "
            "Move it to an importable .py file before using 'register_model' or that function will complain.",
            annotation_model.__name__,
        )

    if (
        effective_validator
        and hasattr(effective_validator, "__module__")
        and effective_validator.__module__ == "__main__"
    ):
        validator_name = getattr(effective_validator, "__name__", str(effective_validator))
        logger.debug(
            "The 'validation_model' (%s) is defined in your main script. "
            "Move it to an importable .py file before using 'register_model' or that function will complain.",
            validator_name,
        )

    logger.info("Running %s on file: '%s'", annotation_model.__name__, file_path)

    my_model_results = runner.run_single_model(
        annotation_model=annotation_model,
        validation_model=effective_validator,
        file_path=file_path,
        base_model_result=base_model_result,
        schema_id=schema_id,
        schema_version=schema_version,
        options=options,
        ignore_linter_errors=ignore_linter_errors,
        progress_callback=progress_callback,
    )

    return my_model_results
