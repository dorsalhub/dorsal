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
from functools import cached_property
import logging
import os
import pathlib
from typing import Any, Iterable, Literal, Sequence, Type, TYPE_CHECKING, overload, cast

import requests
from tqdm import tqdm
from rich.progress import (
    Progress,
    SpinnerColumn,
    BarColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TaskProgressColumn,
    MofNCompleteColumn,
)
from rich.console import Console


from dorsal.version import __version__
from dorsal.client import DorsalClient
from dorsal.client.validators import FileIndexResponse
from dorsal.common import constants
from dorsal.common.auth import is_offline_mode
from dorsal.common.environment import is_jupyter_environment, should_show_progress
from dorsal.common.exceptions import (
    DorsalError,
    DuplicateFileError,
)
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.index import DorsalIndex
from dorsal.file.model_runner import ModelRunner
from dorsal.file.validators.numbers import (
    ON_BAD_NUMBER_DEFAULT,
    NumberChanges,
    OnBadNumber,
    check_on_bad_number,
    log_number_changes,
)
from dorsal.file.utils.files import get_file_paths
from dorsal.session import get_shared_dorsal_client, get_shared_index


if TYPE_CHECKING:
    from dorsal.file.validators.file_record import FileRecord, FileRecordStrict

logger = logging.getLogger(__name__)


def make_dorsalhub_file_url(file_hash: str) -> str:
    """Constructs a URL to a file record on DorsalHub."""
    base = constants.BASE_URL.rstrip("/")
    f_hash = file_hash.strip("/")
    return f"{base}/file/{f_hash}"


class MetadataReader:
    """A high-level utility for processing local files and indexing metadata.

    This class provides a convenient interface to the `ModelRunner` engine.
    It is designed to simplify the process of scanning local files, extracting
    rich metadata based on a configurable pipeline, and optionally pushing
    the results directly to a DorsalHub instance.

    Example:
        ```python
        from dorsal.file import MetadataReader

        # Initialize the reader
        reader = MetadataReader()

        # Use the reader to process a directory and get LocalFile objects
        local_files = reader.scan_directory("path/to/my_data")
        print(f"Processed {len(local_files)} files.")

        # Or, use the reader to process and immediately index a directory
        summary = reader.index_directory("path/to/my_data")
        print(f"Indexed {summary['success']} files to DorsalHub.")
        ```

    Args:
        client (DorsalClient, optional): An existing `DorsalClient` instance
            to use for API operations. If not provided, a shared instance
            will be used. Defaults to None.
        model_config (str | list, optional): A path to a custom JSON
            pipeline configuration file or a dictionary defining the pipeline
            for the ModelRunner. If None, the default pipeline is used.
            Defaults to None.
    """

    identity = f"dorsal.file.MetadataReader-{__version__}"

    def __init__(
        self,
        api_key: str | None = None,
        client: DorsalClient | None = None,
        model_config: str | list[dict[str, Any]] | None = "default",
        ignore_duplicates: bool = False,
        base_url: str = constants.BASE_URL,
        file_class: Type[LocalFile] = LocalFile,
        offline: bool = False,
        *,
        on_bad_number: OnBadNumber = ON_BAD_NUMBER_DEFAULT,
    ):
        """
        Args:
            api_key: Optional API key for DorsalHub. If not provided, DorsalClient
                     will attempt to read it from environment variables.
            model_config: Optional configuration for the ModelRunner instance used for
                          local file processing.
            ignore_duplicates: If True, duplicate files (based on content hash)
                               encountered during directory indexing will be skipped.
                               If False (default), a DuplicateFileError will be raised.
            base_url: The base URL for the Dorsal API. Defaults to the common BASE_URL.
            file_class: Currently only `LocalFile` supported.
            on_bad_number: "drop" (default) or "raise", for bad numbers in OATS records the pipeline makes.
        """
        self.offline = offline or is_offline_mode()
        self._ignore_duplicates = ignore_duplicates
        self.on_bad_number: OnBadNumber = check_on_bad_number(on_bad_number)
        self._model_runner = ModelRunner(pipeline_config=model_config, on_bad_number=on_bad_number)
        self.last_number_changes: dict[str, list[NumberChanges]] = {}

        if self.offline:
            if client is not None:
                logger.warning("MetadataReader initialized in OFFLINE mode. The provided 'client' will be ignored.")
            self._client_instance = None
        else:
            self._client_instance = client

        self._api_key = api_key
        self._base_url = base_url
        self._file_class = file_class
        logger.debug("MetadataReader initialized.")

    @property
    def _cache(self) -> DorsalIndex:
        """Dynamically retrieve the current valid shared cache."""
        return get_shared_index()

    @property
    def _client(self) -> DorsalClient:
        """Lazily initializes/returns the DorsalClient instance.

        Priority:
        1. Use `self._client_instance` if already set (e.g., passed via __init__).
        2. If `self._api_key` is set, create a new, dedicated client and store it.
        3. If neither is set, fall back to the global shared client.

        Note: when 'passing on' the client, use `_client_instance` instead, as invoking this
              necessarily creates a DorsalClient or raises an error.
        """
        if self.offline:
            raise DorsalError("MetadataReader is in OFFLINE mode. Network operations are blocked.")
        if self._client_instance is None:
            if self._api_key is not None:
                logger.debug("Creating DorsalClient instance using provided api_key.")
                self._client_instance = DorsalClient(api_key=self._api_key)
            else:
                logger.debug("DorsalClient not present, getting shared instance...")
                self._client_instance = get_shared_dorsal_client(api_key=None)

        return self._client_instance

    def _run_models(
        self, file_path: str, follow_symlinks: bool = True, calculate_hashes: bool = True
    ) -> FileRecord | FileRecordStrict:
        """
        Internal helper to run local file models on a given file path.

        Args:
            file_path: Path to the file to process.
            follow_symlinks: Whether to resolve symbolic links.
            calculate_hashes: Whether to calculate cryptographic hashes.

        Returns:
            A FileRecord or FileRecordStrict object with generated metadata.

        Raises:
            FileNotFoundError: If the file_path does not exist.
            IOError: If the file cannot be read.
            DorsalError: For other errors during model execution, wrapped for consistency.
        """
        try:
            return self._model_runner.run(
                file_path=file_path, follow_symlinks=follow_symlinks, calculate_hashes=calculate_hashes
            )
        except FileNotFoundError:
            logger.error("File not found by ModelRunner: %s", file_path)
            raise
        except IOError as e:
            logger.error("IOError processing file %s: %s", file_path, e)
            raise
        except Exception as e:
            logger.error("Error running models on file %s: %s", file_path, e)
            raise DorsalError(
                message=f"Failed to process metadata for file: {file_path}.",
                original_exception=e,
            ) from e

    def _get_or_create_record(
        self,
        file_path: str,
        *,
        skip_cache: bool,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        calculate_hashes: bool = True,
    ) -> FileRecord | FileRecordStrict:
        """
        Gets a file record from cache or creates it by running the ModelRunner.

        Args:
            file_path: Path to the file to process.
            skip_cache: If True, the cache check is bypassed and the ModelRunner is forced to run.
            overwrite_cache: If True, updates the cache with the new run results.
            follow_symlinks: Whether to resolve symbolic links.
            calculate_hashes: Whether to calculate cryptographic hashes during extraction.

        Returns:
            FileRecord or FileRecordStrict object with generated metadata.

        Raises:
            FileNotFoundError: If the file_path does not exist.
            IOError: If the file cannot be read.
            DorsalError: For other errors during model execution.
        """
        from dorsal.file.validators.file_record import FileRecord, FileRecordStrict

        writes_cache = not skip_cache or overwrite_cache
        rules = self._model_runner.cache_rules if writes_cache else None
        if rules is not None and not skip_cache and not overwrite_cache:
            abspath = os.path.abspath(file_path)
            try:
                modified_time = os.path.getmtime(abspath)
                cached_record = self._cache.get_record(path=abspath)

                if cached_record and cached_record.modified_time == modified_time:
                    # Cache Miss if we need hashes but the cached record doesn't have them
                    if calculate_hashes and not cached_record.hash_sha256:
                        logger.debug("Cache miss: Found shallow record, but deep scan requested for: %s", abspath)
                    elif cached_record.rules != rules:
                        logger.debug("Cache miss: cached record was made under other rules: %s", abspath)
                    elif cached_record.on_bad_number != self.on_bad_number:
                        logger.debug("Cache miss: cached record was made with another `on_bad_number`: %s", abspath)
                    else:
                        cached_changes = cached_record.parsed_number_changes()
                        RecordClass = FileRecordStrict if cached_record.hash_sha256 else FileRecord
                        record = RecordClass.model_validate_json(cached_record.record_json)
                        record.source = "cache"
                        logger.debug("Cache hit for file: %s", abspath)
                        self._model_runner._start_file(file_path)
                        if cached_changes:
                            self._model_runner.number_changes[file_path] = cached_changes
                        return record

            except FileNotFoundError:
                logger.error("File not found during cache check: %s", file_path)
                raise
            except Exception:
                logger.exception(
                    "Unexpected error during cache retrieval for '%s'. Proceeding to run models.",
                    file_path,
                )

        logger.debug("Cache miss or skipped for file: %s. Running models.", file_path)
        try:
            file_record = self._model_runner.run(
                file_path=file_path, follow_symlinks=follow_symlinks, calculate_hashes=calculate_hashes
            )

            if writes_cache:
                from dorsal.common.exceptions import NotJSONDataError

                abspath = os.path.abspath(file_path)
                modified_time = os.path.getmtime(abspath)
                try:
                    self._cache.upsert_record(
                        path=abspath,
                        modified_time=modified_time,
                        record=file_record,
                        number_changes=self._model_runner.number_changes.get(file_path, []),
                        on_bad_number=self.on_bad_number,
                        rules=rules,
                    )
                except NotJSONDataError as err:
                    logger.warning("Not caching the record for '%s': %s", file_path, err)

            return file_record

        except FileNotFoundError:
            logger.error("File not found by ModelRunner: %s", file_path)
            raise
        except IOError as err:
            logger.error("IOError processing file %s: %s", file_path, err)
            raise
        except Exception as err:
            logger.error("Error running models on file %s: %s", file_path, err, exc_info=True)
            raise DorsalError(
                message=f"Failed to process metadata for file: {file_path}.",
                original_exception=err,
            ) from err

    def generate_processed_records_from_directory(
        self,
        dir_path: str,
        *,
        recursive: bool = False,
        limit: int | None = None,
        console: Console | None = None,
        show_progress: bool | None = None,
        palette: dict | None = None,
        skip_cache: bool = False,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        lazy: bool = False,
        calculate_hashes: bool = True,
    ) -> tuple[list[FileRecord | FileRecordStrict], dict[str, str]]:
        """
        Scan directory, and sends each file through this reader's own pipeline (`model_config`), with its
        `on_bad_number` and cache rules.

        NOTE: When duplicates are ignored, this returned map intentionally contains only the path of the *first* file
              encountered for each hash

        Args:
            dir_path: Path to the directory to scan.
            recursive: If True, scans subdirectories recursively. Defaults to False.
            limit: Optional. top processing files once this many unique records have been generated.
            lazy: If True, consumes file paths via an iterator (so doesn't count files ahead of processing).
            calculate_hashes: If True, enforces deep scans of files.

        Returns:
            tuple[list[FileRecord | FileRecordStrict], dict[str, str]]:
                - list of unique `FileRecord` or `FileRecordStrict` objects.
                - mapping file content hashes to original file paths (only populated for deep scans).

        Raises:
            FileNotFoundError: If `dir_path` does not exist.
            DuplicateFileError: If `self._ignore_duplicates` is False and duplicates found.
            DorsalError: For errors scanning directory or during local processing.
        """
        logger.debug(
            "Generating processed records from directory: '%s' (Recursive: %s, Ignore Duplicates: %s, Max: %s, Lazy: %s)",
            dir_path,
            recursive,
            self._ignore_duplicates,
            limit,
            lazy,
        )
        try:
            file_paths = get_file_paths(dir_path=dir_path, recursive=recursive, lazy=lazy)
        except FileNotFoundError:
            logger.error("Directory not found for generating records: %s", dir_path)
            raise
        except Exception as e:
            logger.error("Error scanning directory '%s' for record generation: %s", dir_path, e)
            raise DorsalError(
                message=f"An error occurred while scanning directory: {dir_path}.",
                original_exception=e,
            ) from e

        total_count = None
        if isinstance(file_paths, list):
            if not file_paths:
                logger.debug("No files found to process in directory: %s", dir_path)
                return [], {}
            if limit and len(file_paths) > limit:
                error_message = f"Number of records in the directory exceeds the limit: {len(file_paths)} > {limit}"
                raise DorsalError(error_message)
            total_count = len(file_paths)

            logger.debug(
                "Generating metadata for %s file(s) from directory '%s' (Max: %s).",
                total_count,
                dir_path,
                limit if limit is not None else "All",
            )
        else:
            logger.debug(
                "Generating metadata from directory '%s' in LAZY mode (Max: %s).",
                dir_path,
                limit if limit is not None else "All",
            )

        file_hash_to_path_map: dict[str, str] = {}
        records_to_index_list: list[FileRecord | FileRecordStrict] = []
        self.last_number_changes = {}
        processed_files_summary_local: dict[str, str] = {}

        should_display = should_show_progress(show_progress, console)

        rich_progress = None
        iterator: Iterable[str]

        if should_display and is_jupyter_environment():
            iterator = tqdm(file_paths, desc="Generating Metadata (Local)", total=total_count)
        elif should_display:
            from dorsal.cli.themes.palettes import DEFAULT_PALETTE

            active_palette = palette if palette is not None else DEFAULT_PALETTE
            progress_columns = (
                SpinnerColumn(),
                TextColumn(
                    "{task.description}",
                    style=active_palette.get("progress_description", "default"),
                ),
                BarColumn(complete_style=active_palette.get("progress_bar", "default")),
                TaskProgressColumn(style=active_palette.get("progress_percentage", "default")),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
            )
            rich_progress = Progress(
                *progress_columns,
                console=console,
                redirect_stdout=True,
                redirect_stderr=True,
                transient=True,
            )
            task_id = rich_progress.add_task("Initializing...", total=total_count)
            iterator = file_paths
        else:
            iterator = file_paths

        with rich_progress if rich_progress else open(os.devnull, "w"):
            for file_path in iterator:
                if rich_progress:
                    filename = os.path.basename(file_path)
                    rich_progress.update(task_id, description=f"Processing {filename}...")

                if limit is not None and len(records_to_index_list) >= limit:
                    logger.debug(
                        "Reached generation limit of %d records. Stopping further local processing for '%s'.",
                        limit,
                        dir_path,
                    )
                    break
                try:
                    processing_path = file_path
                    if follow_symlinks:
                        try:
                            path_obj = pathlib.Path(file_path)
                            resolved = path_obj.resolve()
                            if resolved.exists():
                                processing_path = str(resolved)
                        except (OSError, RuntimeError) as err:
                            logger.debug("Failed to resolve symlink: %s - %s", file_path, err)
                            pass
                    file_record = self._get_or_create_record(
                        file_path=processing_path,
                        skip_cache=skip_cache,
                        overwrite_cache=overwrite_cache,
                        follow_symlinks=follow_symlinks,
                        calculate_hashes=calculate_hashes,
                    )
                    changes = self._model_runner.number_changes.pop(processing_path, None)
                    if changes:
                        self.last_number_changes[file_path] = changes
                    if calculate_hashes and (not hasattr(file_record, "hash") or not file_record.hash):
                        logger.error(
                            "Skipping file %s: processed record is missing a hash.",
                            file_path,
                        )
                        processed_files_summary_local[file_path] = "error_missing_hash"
                        continue

                    if file_record.hash:
                        if file_record.hash in file_hash_to_path_map:
                            original_file = file_hash_to_path_map[file_record.hash]
                            if self._ignore_duplicates:
                                logger.debug(
                                    "Skipping duplicate: '%s' (original: '%s', hash: %s)",
                                    file_path,
                                    original_file,
                                    file_record.hash,
                                )
                                processed_files_summary_local[file_path] = "skipped_duplicate_content"
                                continue
                            else:
                                logger.error(
                                    "Duplicate file content: '%s' and '%s' (hash: %s). Not ignoring.",
                                    file_path,
                                    original_file,
                                    file_record.hash,
                                )
                                raise DuplicateFileError(
                                    message="Duplicate file content detected during local processing.",
                                    file_paths=[file_path, original_file],
                                )
                        file_hash_to_path_map[file_record.hash] = file_path

                    records_to_index_list.append(file_record)
                    processed_files_summary_local[file_path] = "processed_for_indexing"
                except DuplicateFileError:
                    raise
                except (FileNotFoundError, IOError) as err:
                    logger.error("Skipping '%s': local access error: %s", file_path, err)
                    processed_files_summary_local[file_path] = f"error_local_access: {type(err).__name__}"
                except DorsalError as err:
                    logger.error("Skipping '%s': model execution error: %s", file_path, err)
                    processed_files_summary_local[file_path] = (
                        f"error_model_execution: {type(err.original_exception or err).__name__}"
                    )
                except Exception as err:
                    logger.exception(
                        "Unexpected error processing file '%s'. Skipping this file.",
                        file_path,
                    )
                    processed_files_summary_local[file_path] = f"error_unexpected: {type(err).__name__}"

                if rich_progress:
                    rich_progress.advance(task_id)

        logger.debug(
            "Completed local generation for '%s'. %d unique records generated.",
            dir_path,
            len(records_to_index_list),
        )
        return records_to_index_list, file_hash_to_path_map

    def upload_records(
        self,
        records: list[FileRecordStrict],
        *,
        public: bool = False,
        fail_fast: bool = True,
        hash_to_path_map: dict[str, str] | None = None,
        include_oversized: bool = False,
        console: "Console | None" = None,
        show_progress: bool | None = None,
        palette: dict | None = None,
    ) -> dict[str, Any]:
        """
        Uploads a list of file records to DorsalHub in managed batches.

        This method performs a size check before initiating any network calls.
        By default, if any records exceed the API's maximum record size, the operation is
        halted immediately to protect API quotas.

        To bypass this safety check and upload the oversized records using multi-part requests,
        set `include_oversized=True`.

        Args:
            records: List of validated FileRecordStrict objects to upload.
            public: If True, uploads to the public index instead of the private index.
            fail_fast: If True, immediately aborts and raises a BatchIndexingError if a
                network request fails. If False, records the failure and proceeds
                to the next batch.
            hash_to_path_map: Optional mapping of {hash: local_path} for richer error reporting.
            include_oversized: If True, records exceeding the size limits are automatically
                partitioned and uploaded individually using multi-part API calls.
            console: Rich Console instance for progress reporting.
            show_progress: Whether to render the progress UI.
            palette: Theme palette for the progress bar.

        Returns:
            dict: A summary of the upload operation containing file-level metrics:
                'total_records', 'processed', 'success', 'failed', 'batches', and 'errors'.
                Note: 'success' reflects the number of files indexed, regardless of how many
                underlying multipart API requests were required to push them.

        Raises:
            UnversionedAnnotationError: If an OATS annotation on any record has no exact `schema_version`.
            NotJSONDataError: If an annotation record holds a value with no exact JSON form, or NaN or ±infinity
                outside an OATS annotation.
            RejectedAnnotationError: If an OATS annotation fails `check_numbers` at its version.
                Nothing is uploaded, whatever `fail_fast` is.
            ExceedsApiLimitError: If `include_oversized` is False and records exceed the size limit.
            BatchIndexingError: If `fail_fast` is True and an HTTP request fails.
        """
        from dorsal.common import constants
        from dorsal.common.exceptions import ExceedsApiLimitError, BatchIndexingError
        from dorsal.client.validators import FileIndexResponse
        from dorsal.common.environment import is_jupyter_environment
        from dorsal.file.integrity import check_record_schema_versions, sending_checked
        from rich.progress import (
            Progress,
            SpinnerColumn,
            BarColumn,
            TaskProgressColumn,
            MofNCompleteColumn,
            TextColumn,
            TimeElapsedColumn,
            TimeRemainingColumn,
        )

        total_records = len(records)
        summary: dict[str, Any] = {
            "total_records": total_records,
            "processed": 0,
            "success": 0,
            "failed": 0,
            "batches": [],
            "oversized_records": [],
            "errors": [],
        }

        if not records:
            return summary

        records = check_record_schema_versions(records, hash_to_path_map=hash_to_path_map)

        standard_records_with_sizes = []
        oversized_records = []
        oversized_details = []
        safe_threshold = constants.API_MAX_RECORD_SIZE_BYTES - constants.API_RECORD_HEADROOM_BYTES

        for record in records:
            record_bytes = record.model_dump_json(exclude_none=True, by_alias=True).encode("utf-8")
            rec_size = len(record_bytes)
            file_path = hash_to_path_map.get(record.hash, record.hash) if hash_to_path_map else record.hash

            if rec_size > safe_threshold:
                oversized_records.append(record)
                oversized_details.append({"path": file_path, "size": rec_size})
            else:
                standard_records_with_sizes.append((record, rec_size))

        if oversized_records and not include_oversized:
            raise ExceedsApiLimitError(
                message=f"Check failed: {len(oversized_records)} file(s) exceed the {constants.API_MAX_RECORD_SIZE_BYTES // (1024 * 1024)} MiB batch limit.",
                excess=oversized_details,
            )

        batches: list[list[FileRecordStrict]] = []
        current_batch: list[FileRecordStrict] = []
        current_batch_size = 0

        safe_payload_limit = constants.API_MAX_PAYLOAD_SIZE_BYTES - (1024 * 1024)

        for rec, rec_size in standard_records_with_sizes:
            if (len(current_batch) >= constants.API_MAX_BATCH_SIZE) or (
                current_batch_size + rec_size > safe_payload_limit
            ):
                batches.append(current_batch)
                current_batch = []
                current_batch_size = 0

            current_batch.append(rec)
            current_batch_size += rec_size

        if current_batch:
            batches.append(current_batch)

        total_tasks = len(batches)
        if oversized_records and include_oversized:
            total_tasks += len(oversized_records)

        logger.debug(
            "Uploading %d records in %d batches (Public: %s).",
            total_records,
            len(batches),
            public,
        )

        should_display = should_show_progress(show_progress, console)
        rich_progress = None
        tqdm_bar = None
        iterator: Iterable[list[FileRecordStrict]] = batches

        if should_display and is_jupyter_environment():
            from tqdm import tqdm

            tqdm_bar = tqdm(total=total_tasks, desc="Pushing records")
        elif should_display:
            from dorsal.cli.themes.palettes import DEFAULT_PALETTE

            active_palette = palette if palette is not None else DEFAULT_PALETTE

            progress_columns = (
                SpinnerColumn(),
                TextColumn("{task.description}", style=active_palette.get("progress_description", "default")),
                BarColumn(complete_style=active_palette.get("progress_bar", "default")),
                TaskProgressColumn(style=active_palette.get("progress_percentage", "default")),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
            )
            rich_progress = Progress(
                *progress_columns,
                console=console,
                redirect_stdout=True,
                transient=True,
                redirect_stderr=True,
            )
            task_id = rich_progress.add_task("Initializing...", total=total_tasks)

        with sending_checked(*records), rich_progress if rich_progress else open(os.devnull, "w"):
            for i, batch in enumerate(iterator):
                batch_size = len(batch)
                batch_num = i + 1

                if rich_progress:
                    rich_progress.update(task_id, description=f"Pushing batch {batch_num}/{len(batches)}...")

                try:
                    api_response: FileIndexResponse
                    if public:
                        api_response = self._client.index_public_file_records(file_records=batch)
                    else:
                        api_response = self._client.index_private_file_records(file_records=batch)

                    if api_response.results:
                        for result_item in api_response.results:
                            if hash_to_path_map and hasattr(result_item, "hash") and hasattr(result_item, "file_path"):
                                local_path = hash_to_path_map.get(result_item.hash)
                                if local_path:
                                    result_item.file_path = local_path

                            if hasattr(result_item, "annotations") and result_item.annotations:
                                for ann in result_item.annotations:
                                    if hasattr(ann, "status") and ann.status in ("error", "unauthorized"):
                                        summary["errors"].append(
                                            {
                                                "batch_index": i,
                                                "status": ann.status,
                                                "file_hash": result_item.hash,
                                                "file_path": getattr(result_item, "file_path", None),
                                                "error_message": f"Annotation '{ann.name}': {ann.detail or 'Unknown error'}",
                                            }
                                        )

                    summary["success"] += api_response.success
                    summary["processed"] += batch_size
                    summary["batches"].append(
                        {
                            "batch_index": i,
                            "status": "success",
                            "records_in_batch": batch_size,
                            "records_accepted": api_response.success,
                        }
                    )
                    logger.debug("Batch %d/%d succeeded.", batch_num, len(batches))

                except Exception as err:
                    summary["failed"] += batch_size
                    summary["processed"] += batch_size
                    error_entry = {
                        "batch_index": i,
                        "status": "failure",
                        "records_in_batch": batch_size,
                        "error_type": type(err).__name__,
                        "error_message": str(err),
                    }
                    summary["batches"].append(error_entry)
                    summary["errors"].append(error_entry)
                    logger.error("Batch %d failed: %s", batch_num, err)

                    if fail_fast:
                        raise BatchIndexingError(
                            f"Batch indexing failed at batch {batch_num}: {err}",
                            summary=summary,
                            original_error=err,
                        ) from err

                if rich_progress:
                    rich_progress.advance(task_id)
                elif tqdm_bar is not None:
                    tqdm_bar.update(1)

            if oversized_records and include_oversized:
                logger.info("Processing %d heavy records individually...", len(oversized_records))

                for j, heavy_rec in enumerate(oversized_records):
                    if rich_progress:
                        rich_progress.update(
                            task_id, description=f"Pushing heavy record {j + 1}/{len(oversized_records)}..."
                        )

                    file_path = (
                        hash_to_path_map.get(heavy_rec.hash, heavy_rec.hash) if hash_to_path_map else heavy_rec.hash
                    )

                    transient_file = self._file_class(
                        file_path=file_path,
                        client=self._client,
                        offline=self.offline,
                        _file_record=heavy_rec,
                    )

                    try:
                        api_response = transient_file._push_heavy(public=public, strict=False, record=heavy_rec)

                        summary["success"] += 1
                        summary["processed"] += 1

                        summary["oversized_records"].append(
                            {
                                "file_hash": heavy_rec.hash,
                                "file_path": file_path,
                                "status": "success" if api_response.error == 0 else "partial_failure",
                                "annotations_pushed": api_response.success,
                                "annotations_failed": api_response.error,
                            }
                        )

                        if api_response.error > 0:
                            summary["errors"].append(
                                {
                                    "batch_index": "heavy_fallback",
                                    "status": "partial_failure",
                                    "file_hash": heavy_rec.hash,
                                    "file_path": file_path,
                                    "error_message": f"Heavy push encountered {api_response.error} annotation errors.",
                                }
                            )
                    except Exception as err:
                        summary["failed"] += 1
                        summary["processed"] += 1

                        summary["oversized_records"].append(
                            {
                                "file_hash": heavy_rec.hash,
                                "file_path": file_path,
                                "status": "failure",
                                "error_message": str(err),
                            }
                        )

                        error_entry = {
                            "batch_index": "heavy_fallback",
                            "status": "failure",
                            "file_hash": heavy_rec.hash,
                            "file_path": file_path,
                            "error_type": type(err).__name__,
                            "error_message": str(err),
                        }
                        summary["errors"].append(error_entry)

                        if fail_fast:
                            raise BatchIndexingError(
                                f"Heavy file indexing failed: {err}",
                                summary=summary,
                                original_error=err,
                            ) from err

                    if rich_progress:
                        rich_progress.advance(task_id)
                    elif tqdm_bar is not None:
                        tqdm_bar.update(1)

        if tqdm_bar is not None:
            tqdm_bar.close()

        return summary

    def index_directory(
        self,
        dir_path: str,
        *,
        recursive: bool = False,
        public: bool = False,
        skip_cache: bool = False,
        fail_fast: bool = True,
        include_oversized: bool = False,
        console: "Console | None" = None,
        show_progress: bool | None = None,
        palette: dict | None = None,
        follow_symlinks: bool = True,
        lazy: bool = False,
    ) -> dict:
        """Scans, processes, and indexes all files in a directory to DorsalHub.

        This method performs a complete workflow:
        1. Scans the directory for files.
        2. Runs this reader's own pipeline (`model_config`), with its `on_bad_number` and cache rules, on each
           unique file.
        3. Indexes the records to DorsalHub in managed batches.

        This method supports two modes of operation via `fail_fast`:
        - **True (Default):** Aborts immediately if a batch fails. Useful for
          interactive sessions or debugging.
        - **False:** Logs errors and continues processing subsequent batches.
          Useful for bulk uploads where partial success is acceptable.

        Example:
            ```python
            from dorsal.file import MetadataReader
            from dorsal.common.exceptions import BatchIndexingError

            reader = MetadataReader()

            # Scenario 1: Interactive / Fail-Fast (Default)
            try:
                summary = reader.index_directory("path/to/data")
                print(f"Success! {summary['success']} records indexed.")
            except BatchIndexingError as e:
                print(f"Aborted after batch {e.summary['processed']}. Error: {e}")

            # Scenario 2: Bulk Upload / Best-Effort
            summary = reader.index_directory(
                "path/to/large_dataset",
                fail_fast=False
            )
            print(f"Finished. Success: {summary['success']}, Failed: {summary['failed']}")
            if summary['errors']:
                print(f"First error: {summary['errors'][0]['error_message']}")
            ```

        Args:
            dir_path (str): The path to the directory to scan and index.
            recursive (bool, optional): If True, scans all subdirectories.
            public (bool, optional): If True, records are created as public.
            skip_cache (bool, optional): If True, re-processes files locally
                even if they haven't changed.
            fail_fast (bool, optional): If True, raises `BatchIndexingError`
                immediately on batch failure. If False, records the error
                and continues. Defaults to True.
            lazy: If True, consumes file paths via an iterator (so doesn't count files ahead of processing).

        Returns:
            dict: A summary dictionary detailing the results.
                  Keys: 'total_records', 'processed', 'success', 'failed', 'batches', 'errors', and
                  'number_changes' (by file path: values dropped from or converted in OATS records) if any were.

        Raises:
            FileNotFoundError: If `dir_path` does not exist.
            BatchIndexingError: If a batch fails and `fail_fast` is True.
            DorsalError: For critical errors before batching begins.
        """
        from dorsal.common.exceptions import DorsalError

        logger.debug(
            "MetadataReader.index_directory called: dir='%s', rec=%s, public=%s, fail_fast=%s",
            dir_path,
            recursive,
            public,
            fail_fast,
        )
        if self.offline:
            raise DorsalError("Cannot index directory: MetadataReader is in OFFLINE mode.")

        records_to_index_list, file_hash_to_path_map = self.generate_processed_records_from_directory(
            dir_path=dir_path,
            recursive=recursive,
            limit=None,
            skip_cache=skip_cache,
            console=console,
            show_progress=show_progress,
            palette=palette,
            follow_symlinks=follow_symlinks,
            lazy=lazy,
            calculate_hashes=True,
        )

        if not records_to_index_list:
            return {
                "total_records": 0,
                "processed": 0,
                "success": 0,
                "failed": 0,
                "batches": [],
                "errors": [],
            }

        summary = self.upload_records(
            records=cast(list["FileRecordStrict"], records_to_index_list),
            public=public,
            fail_fast=fail_fast,
            hash_to_path_map=file_hash_to_path_map,
            include_oversized=include_oversized,
            console=console,
            palette=palette,
        )
        if self.last_number_changes:
            summary["number_changes"] = {
                path: [change.model_dump(mode="json") for change in changes]
                for path, changes in self.last_number_changes.items()
            }
        return summary

    def index_file(
        self, file_path: str, *, public: bool = False, skip_cache: bool = False, overwrite_cache: bool = False
    ) -> FileIndexResponse:
        """Processes a single file and immediately indexes it to DorsalHub.

        This method provides a complete "read and push" workflow for a single file. It runs this reader's own
        pipeline (`model_config`), with its `on_bad_number` and cache rules, and then uploads the resulting record to
        DorsalHub.

        Example:
            ```python
            from dorsal.file import MetadataReader

            reader = MetadataReader()

            try:
                result = reader.index_file("path/to/important_document.docx")
                if result.success:
                    print("Document indexed successfully!")
            except Exception as e:
                print(f"Failed to index document: {e}")
            ```

        Args:
            file_path (str): The path to the local file to process and index.
            public (bool, optional): If True, the file record will be created as public. Defaults to False.
            skip_cache (bool, optional): If True, forces reprocessing even if cache exists.
            overwrite_cache (bool, optional): If True, updates the cache with new results.

        Returns:
            FileIndexResponse: A response object from the API detailing the
                result of the indexing operation. Its `number_changes` lists what was dropped from or converted in
                the file's OATS annotations when they were made.

        Raises:
            DorsalError: If there's an error processing the file locally or an API error
                               during indexing.
            FileNotFoundError: If the file_path does not exist.
            IOError: If the file cannot be read by ModelRunner.
        """
        from dorsal.file.integrity import check_record_schema_versions, sending_checked

        if self.offline:
            raise DorsalError("Cannot index file: MetadataReader is in OFFLINE mode.")
        logger.debug("Starting file indexing for: %s (Public: %s)", file_path, public)
        file_record = self._get_or_create_record(
            file_path=file_path, skip_cache=skip_cache, overwrite_cache=overwrite_cache, calculate_hashes=True
        )
        number_changes = self._model_runner.number_changes.pop(file_path, None) or []
        for change in number_changes:
            log_number_changes(
                logger,
                f"'{change.schema_id}' from '{change.source_id}' for '{file_path}'",
                change.dropped,
                change.converted,
                level=logging.WARNING,
            )

        [record_to_send] = check_record_schema_versions(
            [cast("FileRecordStrict", file_record)], hash_to_path_map={str(file_record.hash): file_path}
        )

        logger.debug("Indexing file '%s' (hash: %s) to DorsalHub...", file_path, file_record.hash)

        api_response: FileIndexResponse
        with sending_checked(record_to_send):
            if public:
                api_response = self._client.index_public_file_records(file_records=[record_to_send])
            else:
                api_response = self._client.index_private_file_records(file_records=[record_to_send])
        api_response.number_changes = list(number_changes)

        log_status_msg = "processed by API"
        if api_response.results:
            result_item = api_response.results[0]
            result_item.file_path = file_path

            was_created = False
            if api_response.response and api_response.response.status_code == 201:
                was_created = True
            if was_created:
                log_status_msg = "newly indexed"
            elif api_response.success > 0:
                log_status_msg = "updated/existing"
            elif api_response.unauthorized > 0:
                log_status_msg = "unauthorized"
            elif api_response.error > 0:
                log_status_msg = "error during indexing attempt"

            logger.debug(
                "File '%s' %s on DorsalHub. URL: %s",
                file_path,
                log_status_msg,
                getattr(result_item, "url", "N/A"),
            )
        elif api_response.error > 0:
            logger.error("Failed to index file %s.", file_path)
        else:
            raw_resp_text = api_response.response.text[:200] if api_response.response else "N/A"
            logger.warning(
                "Unexpected response from server for file %s (no results or errors in structured response, "
                "but success/error counts are Total:%d, Success:%d, Error:%d, Unauthorized:%d). "
                "Raw response snippet: %s",
                file_path,
                api_response.total,
                api_response.success,
                api_response.error,
                api_response.unauthorized,
                raw_resp_text,
            )
        return api_response

    @overload
    def scan_directory(
        self,
        dir_path: str,
        *,
        recursive: bool = False,
        return_errors: Literal[False] = False,
        show_progress: bool | None = None,
        console: Console | None = None,
        palette: dict | None = None,
        skip_cache: bool = False,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        lazy: bool = False,
        calculate_hashes: bool = True,
    ) -> list[LocalFile]: ...

    @overload
    def scan_directory(
        self,
        dir_path: str,
        *,
        recursive: bool = False,
        return_errors: Literal[True],
        show_progress: bool | None = None,
        console: Console | None = None,
        palette: dict | None = None,
        skip_cache: bool = False,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        lazy: bool = False,
        calculate_hashes: bool = True,
    ) -> tuple[list[LocalFile], list[str]]: ...

    def scan_directory(
        self,
        dir_path: str,
        *,
        recursive: bool = False,
        return_errors: bool = False,
        show_progress: bool | None = None,
        console: Console | None = None,
        palette: dict | None = None,
        skip_cache: bool = False,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        lazy: bool = False,
        calculate_hashes: bool = True,
    ) -> list[LocalFile] | tuple[list[LocalFile], list[str]]:
        """Scans a directory and runs the pipeline on all found files.

        This method discovers all files within a given directory (and optionally its subdirectories), runs this
        reader's own pipeline (`model_config`), with its `on_bad_number` and cache rules, on each one, and returns a
        list of the resulting `LocalFile` objects. This is an offline operation.

        This method utilizes the internal `ModelRunner` instance of this
        `MetadataReader` (via `_get_or_create_record`), ensuring that any custom
        pipeline configuration provided during initialization is respected and
        that initialization overhead is incurred only once, not per file.

        Example:
            ```python
            from dorsal.file import MetadataReader

            # Initialize with a custom pipeline if needed
            reader = MetadataReader(model_config="my_pipeline.json")

            files_to_process = reader.scan_directory("path/to/images", recursive=True)

            print(f"Found and processed {len(files_to_process)} image files.")
            ```

        Args:
            dir_path (str): The path to the directory to scan.
            recursive (bool, optional): If True, scans all subdirectories
                recursively. Defaults to False.
            return_errors (bool, optional): If True, returns a tuple containing
                the list of successfully processed files and a list of error strings.
                Defaults to False.
            console (Console, optional): A Rich Console instance for progress bars.
            palette (dict, optional): A dictionary defining colors for the progress bar.
            skip_cache (bool, optional): If True, forces reprocessing even if
                valid cache exists. Defaults to False.
            overwrite_cache (bool, optional): If True, updates the cache with
                new results. Defaults to False.
            follow_symlinks (bool, optional): If True, resolves symlinks to their
                targets. Defaults to True.
            lazy (bool, optional): If True, processes files via an iterator to avoid
                scanning the entire tree before processing begins. Defaults to False.
            calculate_hashes (bool, optional): If True, executes a deep scan.

        Returns:
            list[LocalFile]: initialized `LocalFile` instances.
            Or
            tuple:
            - list[LocalFile]: initialized `LocalFile` instances.
            - list[str]: errors (useful for CLI output/debugging).
        """
        logger.debug("Starting directory read for: %s (Recursive: %s, Lazy: %s)", dir_path, recursive, lazy)
        try:
            file_paths = get_file_paths(dir_path=dir_path, recursive=recursive, lazy=lazy)
        except FileNotFoundError:
            logger.error("Directory not found: %s", dir_path)
            raise
        except Exception as e:
            logger.error("Error scanning directory %s: %s", dir_path, e)
            raise DorsalError(
                message=f"An error occurred while scanning directory: {dir_path}.",
                original_exception=e,
            ) from e

        total_count = None
        if isinstance(file_paths, list):
            if not file_paths:
                logger.debug("No files found to read in directory: %s", dir_path)
                return ([], []) if return_errors else []
            total_count = len(file_paths)
            logger.debug("Found %d file(s). Processing with local models...", total_count)
        else:
            logger.debug("Processing files in LAZY mode (unknown total count)...")

        local_files: list[LocalFile] = []
        warnings: list[str] = []

        should_display = should_show_progress(show_progress, console)

        rich_progress = None
        iterator: Iterable[str]

        if should_display and is_jupyter_environment():
            iterator = tqdm(file_paths, desc="Processing Files", total=total_count)
        elif should_display:
            from dorsal.cli.themes.palettes import DEFAULT_PALETTE

            active_palette = palette if palette is not None else DEFAULT_PALETTE
            progress_columns = (
                SpinnerColumn(),
                TextColumn(
                    "{task.description}",
                    style=active_palette.get("progress_description", "default"),
                ),
                BarColumn(complete_style=active_palette.get("progress_bar", "default")),
                TaskProgressColumn(style=active_palette.get("progress_percentage", "default")),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
            )
            rich_progress = Progress(
                *progress_columns,
                console=console,
                transient=True,
                redirect_stdout=True,
                redirect_stderr=True,
            )
            task_id = rich_progress.add_task("Initializing...", total=total_count)
            iterator = file_paths
        else:
            iterator = file_paths

        with rich_progress if rich_progress else open(os.devnull, "w"):
            for file_path in iterator:
                if rich_progress:
                    filename = os.path.basename(file_path)
                    rich_progress.update(task_id, description=f"Processing {filename}...")

                try:
                    processing_path = file_path
                    if follow_symlinks:
                        try:
                            path_obj = pathlib.Path(file_path)
                            resolved = path_obj.resolve()
                            if resolved.exists():
                                processing_path = str(resolved)
                        except (OSError, RuntimeError) as err:
                            logger.debug("Failed to resolve symlink during scan: %s - %s", file_path, err)
                            pass

                    record = self._get_or_create_record(
                        file_path=processing_path,
                        skip_cache=skip_cache,
                        overwrite_cache=overwrite_cache,
                        follow_symlinks=follow_symlinks,
                        calculate_hashes=calculate_hashes,
                    )

                    local_file_obj = self._file_class(
                        file_path=file_path,
                        client=self._client_instance,
                        offline=self.offline,
                        _file_record=record,
                        on_bad_number=self.on_bad_number,
                        _number_changes=self._model_runner.number_changes.pop(processing_path, None),
                    )
                    local_file_obj._metadata_reader = self

                    local_files.append(local_file_obj)
                except Exception as e:
                    msg = f"Skipping '{os.path.basename(file_path)}' due to processing error: {e}"
                    logger.error(msg)
                    warnings.append(msg)

                if rich_progress:
                    rich_progress.advance(task_id)

        logger.debug(
            "Successfully processed %d files into %s objects from directory %s.",
            len(local_files),
            self._file_class.__name__,
            dir_path,
        )

        if return_errors:
            return local_files, warnings
        return local_files

    def scan_file(
        self,
        file_path: str,
        *,
        skip_cache: bool,
        overwrite_cache: bool = False,
        follow_symlinks: bool = True,
        calculate_hashes: bool = True,
    ) -> LocalFile:
        """Runs the metadata extraction pipeline on a single file.

        This method processes a single local file through this reader's own pipeline (`model_config`), with its
        `on_bad_number` and cache rules, generating all its metadata. This is an offline operation that does not
        contact the DorsalHub API.

        Example:
            ```python
            from dorsal.file import MetadataReader

            reader = MetadataReader()
            try:
                local_file = reader.scan_file("path/to/document.pdf")
                print(f"Successfully processed: {local_file.name}")
                if local_file.pdf:
                    print(f"Page Count: {local_file.pdf.page_count}")
            except FileNotFoundError:
                print("The specified file does not exist.")
            ```

        Args:
            file_path (str): The path to the local file to process.
            calculate_hashes (bool): Whether to perform a deep scan.

        Returns:
            LocalFile: An initialized `LocalFile` instance containing the rich
                metadata extracted by the pipeline.

        Raises:
            FileNotFoundError: If the file_path does not exist or is not a file.
            IOError: If there are issues reading the file.
            DorsalError: For other errors during model execution

        """
        logger.debug("Starting file read for: %s", file_path)
        try:
            processing_path = file_path
            if follow_symlinks:
                try:
                    resolved = pathlib.Path(file_path).resolve()
                    if resolved.exists():
                        processing_path = str(resolved)
                except (OSError, RuntimeError) as err:
                    logger.debug("Failed to resolve symlink: %s - %s", file_path, err)
            record = self._get_or_create_record(
                file_path=processing_path,
                skip_cache=skip_cache,
                overwrite_cache=overwrite_cache,
                follow_symlinks=follow_symlinks,
                calculate_hashes=calculate_hashes,
            )
            local_file_obj = self._file_class(
                file_path=file_path,
                client=self._client_instance,
                use_cache=not skip_cache,
                overwrite_cache=overwrite_cache,
                offline=self.offline,
                follow_symlinks=follow_symlinks,
                _file_record=record,
                calculate_hashes=calculate_hashes,
                on_bad_number=self.on_bad_number,
                _number_changes=self._model_runner.number_changes.pop(processing_path, None),
            )
            local_file_obj._metadata_reader = self
        except FileNotFoundError:
            logger.error("File not found for reading: %s", file_path)
            raise
        except IOError as e:
            logger.error("IOError reading file %s: %s", file_path, e)
            raise
        except Exception as e:
            logger.error("Failed to read/process file %s: %s", file_path, e)
            raise DorsalError(
                message=f"Failed to process local file: {file_path}.",
                original_exception=e,
            ) from e

        logger.debug(
            "Successfully processed file '%s' into a %s object (hash: %s).",
            file_path,
            self._file_class.__name__,
            local_file_obj.hash,
        )
        return local_file_obj
