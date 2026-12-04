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

import pytest
from unittest.mock import ANY, patch, MagicMock
import os
from pathlib import Path
import requests

from dorsal.common import constants as dorsal_constants
from dorsal.client import DorsalClient
from dorsal.client.validators import FileIndexResponse
from dorsal.client.validators import IndexResult as ActualIndexResultItem
from dorsal.common.exceptions import (
    BatchIndexingError,
    DorsalError,
    DorsalClientError,
    DuplicateFileError,
    ExceedsApiLimitError,
    ModelRunnerConfigError,
    BaseModelProcessingError,
    PipelineIntegrityError,
    MissingHashError,
    DependencyNotMetError,
    APIError as DorsalClientAPIError,
)
from dorsal.file.index import DorsalIndex


from dorsal.file.metadata_reader import MetadataReader, make_dorsalhub_file_url


from dorsal.file.model_runner import ModelRunner
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.validators.file_record import (
    FileRecordStrict,
    Annotations as ActualAnnotations,
)


from pydantic import BaseModel, Field
from typing import Literal


class MockAnnotationModelSource(BaseModel):
    type: Literal["Model"] = "Model"
    id: str = "dummy"
    version: str = "1.0"


class MockFileCoreValidationModelHashModel(BaseModel):
    id: str
    value: str


class MockFileCoreValidationModelModel(BaseModel):
    hash: str = "sha256_dummy_hash_value_from_base_record"
    name: str = "test_file.txt"
    extension: str | None = ".txt"
    size: int = 1024
    media_type: str = "text/plain"
    all_hashes: list[MockFileCoreValidationModelHashModel] | None = [
        MockFileCoreValidationModelHashModel(id="SHA-256", value="sha256_dummy_hash_value_from_base_record"),
        MockFileCoreValidationModelHashModel(id="BLAKE3", value="blake3_dummy_hash_value_for_base_record"),
    ]


class MockAnnotationRecordBase(BaseModel):
    record: MockFileCoreValidationModelModel = Field(default_factory=MockFileCoreValidationModelModel)
    source: MockAnnotationModelSource = Field(default_factory=MockAnnotationModelSource)
    error: str | None = None


class MockAnnotationsModel(BaseModel):
    file_base: MockAnnotationRecordBase = Field(default_factory=MockAnnotationRecordBase)
    file_mediainfo: MockAnnotationRecordBase | None = None
    file_pdf: MockAnnotationRecordBase | None = None


@pytest.fixture(autouse=True)
def skip_schema_version_check_on_mock_records(mocker):
    mocker.patch("dorsal.file.integrity.check_record_schema_versions", side_effect=lambda records, **_: list(records))


@pytest.fixture(autouse=True)
def mock_api_key_env_for_metadata_reader(mocker):
    mocker.patch.dict(os.environ, {"DORSAL_API_KEY": "mock_metadata_reader_api_key"})


@pytest.fixture
def mock_dorsal_index(mocker):
    """Mocks the shared cache to prevent any database interactions."""
    mock_index_instance = MagicMock(spec=DorsalIndex)
    mocker.patch("dorsal.file.metadata_reader.get_shared_index", return_value=mock_index_instance)
    return mock_index_instance


@pytest.fixture
def mock_dorsal_client_for_reader(mocker):
    mock = mocker.MagicMock(spec=DorsalClient)
    mock_index_response = MagicMock(spec=FileIndexResponse)
    mock_index_response.total = 0
    mock_index_response.success = 0
    mock_index_response.error = 0
    mock_index_response.unauthorized = 0
    mock_index_response.results = []
    mock_index_response.response = MagicMock(spec=requests.Response, status_code=200)
    mock_index_response.created = False

    mock.index_private_file_records.return_value = mock_index_response
    mock.index_public_file_records.return_value = mock_index_response
    return mock


@pytest.fixture
def mock_model_runner_for_reader(mocker):
    """Mocks ModelRunner used directly by MetadataReader"""
    mock = mocker.MagicMock(spec=ModelRunner)
    mock.number_changes = {}

    mock_file_record = MagicMock(spec=FileRecordStrict)
    mock_file_record.hash = "default_mock_hash_from_runner"
    mock_file_record.tags = []
    mock_file_record.validation_hash = "default_validation_hash_from_runner"
    mock.run.return_value = mock_file_record
    return mock


@pytest.fixture
def metadata_reader_base(
    mocker,
    mock_dorsal_client_for_reader,
    mock_model_runner_for_reader,
    mock_dorsal_index,
):
    """
    Provides a base MetadataReader instance by injecting its mocked dependencies
    (DorsalClient, ModelRunner, and DorsalIndex).
    """
    with patch(
        "dorsal.file.metadata_reader.ModelRunner",
        return_value=mock_model_runner_for_reader,
    ):
        reader = MetadataReader(client=mock_dorsal_client_for_reader)
        reader._test_mock_client = mock_dorsal_client_for_reader
        reader._test_mock_runner = mock_model_runner_for_reader
    return reader


@pytest.fixture
def mock_local_file_instance(mocker):
    """Creates a reusable, well-configured mock LocalFile instance."""
    instance = MagicMock(spec=LocalFile)
    instance.path = "/mock/local_file.txt"
    instance.hash = "mock_localfile_hash_from_instance_fixture"

    internal_model_mock = MagicMock(spec=FileRecordStrict)
    internal_model_mock.hash = "internal_hash_for_lf_instance"
    internal_model_mock.validation_hash = "internal_validation_hash_for_lf_instance"
    internal_model_mock.annotations = MagicMock(spec=ActualAnnotations)
    internal_model_mock.tags = []
    instance.model = internal_model_mock
    return instance


@pytest.fixture
def mock_get_file_paths(mocker):
    return mocker.patch("dorsal.file.metadata_reader.get_file_paths")


@pytest.fixture
def temp_dir_with_files(tmp_path: Path):
    (tmp_path / "root_file1.txt").write_text("root_content1")
    (tmp_path / "root_file2.txt").write_text("root_content2")

    dir1 = tmp_path / "dir1"
    dir1.mkdir()
    (dir1 / "file1_in_dir1.txt").write_text("content1")
    (dir1 / "file2_in_dir1.txt").write_text("content2")

    subdir1 = dir1 / "subdir_in_dir1"
    subdir1.mkdir()
    (subdir1 / "file_in_subdir1.txt").write_text("content3")
    return tmp_path


def test_make_dorsalhub_file_url_basic(mocker):
    mocker.patch.object(dorsal_constants, "BASE_URL", "http://example.com")
    assert make_dorsalhub_file_url("somehash123") == "http://example.com/file/somehash123"


def test_make_dorsalhub_file_url_with_slashes(mocker):
    mocker.patch.object(dorsal_constants, "BASE_URL", "http://example.com/")
    assert make_dorsalhub_file_url("/somehash123/") == "http://example.com/file/somehash123"


class TestMetadataReaderInit:
    def test_init_defaults_and_lazy_client(self, mocker, mock_dorsal_index):
        mock_get_client = mocker.patch("dorsal.file.metadata_reader.get_shared_dorsal_client")
        mock_mr_constructor = mocker.patch("dorsal.file.metadata_reader.ModelRunner")

        reader = MetadataReader()
        assert not reader._ignore_duplicates
        mock_mr_constructor.assert_called_once_with(pipeline_config="default", on_bad_number="drop")
        mock_get_client.assert_not_called()
        assert reader._client_instance is None

        client = reader._client
        mock_get_client.assert_called_once_with(api_key=None)
        assert client is mock_get_client.return_value

        _ = reader._client
        mock_get_client.assert_called_once()

    def test_init_custom_params_and_injected_client(self, mocker, mock_dorsal_index):
        mock_get_client = mocker.patch("dorsal.file.metadata_reader.get_shared_dorsal_client")

        mock_client_constructor = mocker.patch("dorsal.file.metadata_reader.DorsalClient")
        mock_new_client_instance = MagicMock(spec=DorsalClient)
        mock_client_constructor.return_value = mock_new_client_instance

        mock_mr_constructor = mocker.patch("dorsal.file.metadata_reader.ModelRunner")
        mock_preconfigured_client = MagicMock(spec=DorsalClient)

        api_key = "test_key_custom"
        model_config = {"custom": "config"}

        reader_lazy = MetadataReader(api_key=api_key, model_config=model_config)
        mock_mr_constructor.assert_called_once_with(pipeline_config=model_config, on_bad_number="drop")

        client_from_key = reader_lazy._client

        mock_get_client.assert_not_called()
        mock_client_constructor.assert_called_once_with(api_key=api_key)
        assert client_from_key is mock_new_client_instance

        mock_get_client.reset_mock()
        mock_client_constructor.reset_mock()

        reader_injected = MetadataReader(client=mock_preconfigured_client)

        assert reader_injected._client is mock_preconfigured_client
        mock_get_client.assert_not_called()
        mock_client_constructor.assert_not_called()


class TestMetadataReaderInternalRunModels:
    def test_run_models_success(self, metadata_reader_base, fs):
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict)
        reader._test_mock_runner.run.return_value = mock_record
        file_path = "/fake/file.txt"
        fs.create_file(file_path)

        result = reader._run_models(file_path=file_path)

        assert result is mock_record
        reader._test_mock_runner.run.assert_called_once_with(
            file_path=file_path, follow_symlinks=True, calculate_hashes=True
        )

    def test_run_models_file_not_found(self, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/nonexistent.txt"
        reader._test_mock_runner.run.side_effect = FileNotFoundError()

        with pytest.raises(FileNotFoundError):
            reader._run_models(file_path=file_path)
        assert "File not found by ModelRunner" in caplog.text

    def test_run_models_io_error(self, metadata_reader_base, caplog, fs):
        reader = metadata_reader_base
        file_path = "/fake/unreadable.txt"
        fs.create_file(file_path)
        reader._test_mock_runner.run.side_effect = IOError()

        with pytest.raises(IOError):
            reader._run_models(file_path=file_path)
        assert "IOError processing file" in caplog.text

    @pytest.mark.parametrize(
        "internal_exception",
        [
            ModelRunnerConfigError,
            BaseModelProcessingError,
            PipelineIntegrityError,
            MissingHashError,
            DependencyNotMetError,
            ValueError,
            Exception,
        ],
    )
    def test_run_models_wraps_other_model_runner_exceptions(self, metadata_reader_base, internal_exception, caplog, fs):
        reader = metadata_reader_base
        file_path = "/fake/problem_file.txt"
        fs.create_file(file_path)

        if internal_exception is DependencyNotMetError:
            side_effect_exception = internal_exception("mock error", dependency_type="test", silent=True)
        else:
            side_effect_exception = internal_exception("mock error")
        reader._test_mock_runner.run.side_effect = side_effect_exception

        with pytest.raises(DorsalError) as exc_info:
            reader._run_models(file_path=file_path)

        assert isinstance(exc_info.value.original_exception, internal_exception)
        assert "Error running models on file" in caplog.text


@patch("dorsal.file.metadata_reader.MetadataReader._get_or_create_record")
class TestMetadataReaderIndexFile:
    def test_index_file_success_newly_indexed(self, mock_get_record, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/new_file.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="newhash123")
        mock_get_record.return_value = mock_file_record

        mock_result_item = MagicMock(spec=ActualIndexResultItem)
        mock_result_item.hash = "newhash123"
        mock_result_item.url = "http://dorsal/file/newhash123"
        mock_result_item.file_path = None

        client_response_mock = reader._test_mock_client.index_private_file_records.return_value
        client_response_mock.total = 1
        client_response_mock.success = 1
        client_response_mock.error = 0
        client_response_mock.unauthorized = 0
        client_response_mock.results = [mock_result_item]
        client_response_mock.response.status_code = 201

        response = reader.index_file(file_path=file_path, public=False)

        assert response is client_response_mock
        mock_get_record.assert_called_once_with(
            file_path=file_path, skip_cache=False, overwrite_cache=False, calculate_hashes=True
        )
        reader._test_mock_client.index_private_file_records.assert_called_once_with(file_records=[mock_file_record])
        assert response.results[0].file_path == file_path
        assert "newly indexed" in caplog.text

    def test_index_file_success_updated_existing(self, mock_get_record, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/existing_file.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="existinghash")
        mock_get_record.return_value = mock_file_record

        mock_result_item = MagicMock(
            spec=ActualIndexResultItem,
            hash="existinghash",
            url="http://dorsal/file/existinghash",
            file_path=None,
        )
        client_response_mock = reader._test_mock_client.index_public_file_records.return_value
        client_response_mock.total = 1
        client_response_mock.success = 1
        client_response_mock.error = 0
        client_response_mock.unauthorized = 0
        client_response_mock.results = [mock_result_item]
        client_response_mock.response.status_code = 200

        response = reader.index_file(file_path=file_path, public=True)

        assert response is client_response_mock
        mock_get_record.assert_called_once_with(
            file_path=file_path, skip_cache=False, overwrite_cache=False, calculate_hashes=True
        )
        reader._test_mock_client.index_public_file_records.assert_called_once_with(file_records=[mock_file_record])
        assert response.results[0].file_path == file_path
        assert "updated/existing" in caplog.text

    def test_index_file_unauthorized_with_results(self, mock_get_record, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/restricted.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="restrictedhash")
        mock_get_record.return_value = mock_file_record

        mock_result_item = MagicMock(spec=ActualIndexResultItem, hash="restrictedhash", url="N/A", file_path=None)
        client_response_mock = reader._test_mock_client.index_private_file_records.return_value
        client_response_mock.total = 1
        client_response_mock.success = 0
        client_response_mock.error = 0
        client_response_mock.unauthorized = 1
        client_response_mock.results = [mock_result_item]
        client_response_mock.response.status_code = 401

        reader.index_file(file_path=file_path, public=False)
        assert "unauthorized" in caplog.text

    def test_index_file_api_error_count_triggers_log(self, mock_get_record, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/error_file_with_count.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="errorcount_hash")
        mock_get_record.return_value = mock_file_record

        mock_result_item = MagicMock(
            spec=ActualIndexResultItem,
            hash="errorcount_hash",
            url="N/A",
            file_path=None,
        )
        client_response_mock = reader._test_mock_client.index_private_file_records.return_value
        client_response_mock.total = 1
        client_response_mock.success = 0
        client_response_mock.error = 1
        client_response_mock.unauthorized = 0
        client_response_mock.results = [mock_result_item]
        client_response_mock.response.status_code = 500

        reader.index_file(file_path=file_path, public=False)
        assert "error during indexing attempt" in caplog.text

    def test_index_file_error_count_no_results_logs_error(self, mock_get_record, metadata_reader_base, caplog):
        reader = metadata_reader_base
        file_path = "/fake/error_no_results.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="error_no_results_hash")
        mock_get_record.return_value = mock_file_record

        client_response_mock = reader._test_mock_client.index_private_file_records.return_value
        client_response_mock.results = []
        client_response_mock.error = 1
        client_response_mock.total = 1
        client_response_mock.success = 0
        client_response_mock.unauthorized = 0
        client_response_mock.response.status_code = 200

        reader.index_file(file_path=file_path, public=False)
        assert "Failed to index file" in caplog.text

    def test_index_file_run_models_fails(self, mock_get_record, metadata_reader_base):
        reader = metadata_reader_base
        file_path = "/fake/bad_processing.txt"
        mock_get_record.side_effect = FileNotFoundError("Cannot find this")

        with pytest.raises(FileNotFoundError):
            reader.index_file(file_path=file_path)

    def test_index_file_client_raises_api_error(self, mock_get_record, metadata_reader_base):
        reader = metadata_reader_base
        file_path = "/fake/client_api_error.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="clientapierrorhash")
        mock_get_record.return_value = mock_file_record

        simulated_client_error = DorsalClientAPIError(
            status_code=503, detail="Service Unavailable", request_url="http://test"
        )
        reader._test_mock_client.index_private_file_records.side_effect = simulated_client_error

        with pytest.raises(DorsalClientAPIError) as exc_info:
            reader.index_file(file_path=file_path)
        assert exc_info.value is simulated_client_error

    def test_index_file_api_response_unexpected_no_results_no_errors_attr(
        self, mock_get_record, metadata_reader_base, caplog
    ):
        reader = metadata_reader_base
        file_path = "/fake/unexpected_resp.txt"
        mock_file_record = MagicMock(spec=FileRecordStrict, hash="hash_unexpected")
        mock_get_record.return_value = mock_file_record

        client_response_mock = reader._test_mock_client.index_public_file_records.return_value
        client_response_mock.results = []
        client_response_mock.error = 0
        client_response_mock.total = 1
        client_response_mock.success = 0
        client_response_mock.unauthorized = 0
        client_response_mock.response.status_code = 200
        client_response_mock.response.text = "Unexpected server text"
        if hasattr(client_response_mock, "errors"):
            del client_response_mock.errors

        reader.index_file(file_path=file_path, public=True)
        assert "Unexpected response from server" in caplog.text


class TestMetadataReaderIndexDirectory:
    @pytest.fixture
    def reader_for_index_dir(
        self,
        mocker,
        mock_get_file_paths,
        mock_dorsal_client_for_reader,
        mock_model_runner_for_reader,
        mock_dorsal_index,
    ):
        mocker.patch(
            "dorsal.file.metadata_reader.constants.API_MAX_BATCH_SIZE",
            1000,
            create=True,
        )
        mocker.patch(
            "dorsal.file.metadata_reader.constants.MAX_FILES_FOR_LOCAL_PROCESSING_IN_ONE_GO",
            50000,
            create=True,
        )

        mocker.patch("dorsal.file.metadata_reader.get_shared_index", return_value=mock_dorsal_index)
        with patch(
            "dorsal.file.metadata_reader.ModelRunner",
            return_value=mock_model_runner_for_reader,
        ):
            reader = MetadataReader(client=mock_dorsal_client_for_reader)
            reader._test_mock_client = mock_dorsal_client_for_reader
            reader._test_mock_runner = mock_model_runner_for_reader
            reader._test_mock_get_file_paths = mock_get_file_paths

            yield reader

    def test_index_directory_not_found(self, reader_for_index_dir, caplog):
        reader = reader_for_index_dir
        dir_path = "/nonexistent"
        reader._test_mock_get_file_paths.side_effect = FileNotFoundError(f"Dir not found: {dir_path}")

        with pytest.raises(FileNotFoundError):
            reader.index_directory(dir_path=dir_path)
        assert "Directory not found for generating records" in caplog.text

    def test_index_directory_scan_error(self, reader_for_index_dir):
        reader = reader_for_index_dir
        dir_path = "/protected_dir"
        reader._test_mock_get_file_paths.side_effect = OSError("Scan permission denied")
        with pytest.raises(DorsalError) as exc_info:
            reader.index_directory(dir_path=dir_path)
        assert isinstance(exc_info.value.original_exception, OSError)

    def test_index_directory_empty(self, reader_for_index_dir, caplog):
        reader = reader_for_index_dir
        dir_path = "/empty_dir"
        reader._test_mock_get_file_paths.return_value = []
        response = reader.index_directory(dir_path=dir_path)

        assert response["total_records"] == 0

    def test_index_directory_success(self, reader_for_index_dir, temp_dir_with_files, caplog):
        reader = reader_for_index_dir
        f1_path = str(temp_dir_with_files / "f1.txt")
        (temp_dir_with_files / "f1.txt").touch()
        f2_path = str(temp_dir_with_files / "f2.txt")
        (temp_dir_with_files / "f2.txt").touch()
        file_paths = [f1_path, f2_path]
        reader._test_mock_get_file_paths.return_value = file_paths

        mock_record1 = MagicMock(spec=FileRecordStrict, hash="hash1")
        mock_record2 = MagicMock(spec=FileRecordStrict, hash="hash2")
        reader._test_mock_runner.run.side_effect = [mock_record1, mock_record2]

        client_response_mock = reader._test_mock_client.index_private_file_records.return_value
        client_response_mock.total = 2
        client_response_mock.success = 2
        client_response_mock.results = []

        response = reader.index_directory(dir_path=str(temp_dir_with_files), public=False)

        reader._test_mock_get_file_paths.assert_called_once_with(
            dir_path=str(temp_dir_with_files), recursive=False, lazy=False
        )
        assert reader._test_mock_runner.run.call_count == 2
        reader._test_mock_client.index_private_file_records.assert_called_once_with(
            file_records=[mock_record1, mock_record2]
        )

        assert response["total_records"] == 2
        assert response["success"] == 2
        assert response["failed"] == 0

    def test_index_directory_public_indexing(self, reader_for_index_dir, temp_dir_with_files, caplog):
        reader = reader_for_index_dir
        f_path = str(temp_dir_with_files / "public_f1.txt")
        (temp_dir_with_files / "public_f1.txt").touch()
        file_paths = [f_path]
        reader._test_mock_get_file_paths.return_value = file_paths

        mock_record_public = MagicMock(spec=FileRecordStrict, hash="hash_public")
        reader._test_mock_runner.run.return_value = mock_record_public

        client_response_mock = reader._test_mock_client.index_public_file_records.return_value
        client_response_mock.total = 1
        client_response_mock.success = 1
        client_response_mock.results = []

        response = reader.index_directory(dir_path=str(temp_dir_with_files), public=True)

        reader._test_mock_client.index_public_file_records.assert_called_once_with(file_records=[mock_record_public])
        reader._test_mock_client.index_private_file_records.assert_not_called()

        assert response["total_records"] == 1
        assert response["success"] == 1

    def test_index_directory_all_files_skipped_or_error(self, reader_for_index_dir, temp_dir_with_files, caplog):
        reader = reader_for_index_dir
        reader._ignore_duplicates = True

        dir_to_scan = str(temp_dir_with_files / "subdir_for_all_skip")
        Path(dir_to_scan).mkdir(exist_ok=True)
        f1 = Path(dir_to_scan) / "f1_skip.txt"
        f1.touch()
        f2 = Path(dir_to_scan) / "f2_skip_err.txt"
        f2.touch()

        reader._test_mock_get_file_paths.return_value = [str(f1), str(f2)]
        reader._test_mock_runner.run.side_effect = IOError("All files error out in _run_models")

        response_all_error = reader.index_directory(dir_path=dir_to_scan)

        assert response_all_error["total_records"] == 0

    def test_index_directory_raises_correct_duplicate_file_error(
        self,
        mocker,
        temp_dir_with_files,
        mock_get_file_paths,
        mock_model_runner_for_reader,
        mock_dorsal_index,
    ):
        mocker.patch("dorsal.file.metadata_reader.get_shared_index", return_value=mock_dorsal_index)
        mock_client_on_reader = mocker.MagicMock(spec=DorsalClient)
        with patch(
            "dorsal.file.metadata_reader.ModelRunner",
            return_value=mock_model_runner_for_reader,
        ):
            reader = MetadataReader(ignore_duplicates=False, client=mock_client_on_reader)

        file_path1 = str(temp_dir_with_files / "fileA.txt")
        (temp_dir_with_files / "fileA.txt").touch()
        file_path2 = str(temp_dir_with_files / "fileB_dupA.txt")
        (temp_dir_with_files / "fileB_dupA.txt").touch()
        mock_get_file_paths.return_value = [file_path1, file_path2]

        mock_record_A = MagicMock(spec=FileRecordStrict, hash="hashA_dup_check")
        mock_model_runner_for_reader.run.side_effect = [mock_record_A, mock_record_A]

        with pytest.raises(DuplicateFileError) as exc_info:
            reader.index_directory(dir_path=str(temp_dir_with_files))

        assert "Duplicate file content detected" in str(exc_info.value)
        assert file_path1 in exc_info.value.file_paths
        assert file_path2 in exc_info.value.file_paths
        mock_client_on_reader.index_private_file_records.assert_not_called()

    def test_index_directory_client_raises_batch_size_error(self, reader_for_index_dir, temp_dir_with_files):
        reader = reader_for_index_dir
        f1_path = str(temp_dir_with_files / "f1.txt")
        (temp_dir_with_files / "f1.txt").touch()
        reader._test_mock_get_file_paths.return_value = [f1_path]

        mock_run_output = MagicMock(spec=FileRecordStrict, hash="h1_batch_err")
        reader._test_mock_runner.run.return_value = mock_run_output

        simulated_api_error = DorsalClientAPIError(
            detail="Batch too large from client",
            status_code=413,
            request_url="http://test",
        )
        reader._test_mock_client.index_private_file_records.side_effect = simulated_api_error

        with pytest.raises(BatchIndexingError) as exc_info:
            reader.index_directory(dir_path=str(temp_dir_with_files))

        assert exc_info.value.original_error is simulated_api_error
        assert exc_info.value.summary["failed"] == 1


class TestMetadataReaderReadMethods:
    @pytest.fixture(autouse=True)
    def patch_libmagic(self, mocker):
        mocker.patch(
            "dorsal.file.utils.infer_mediatype.magic.from_file",
            return_value="text/plain",
        )

    @pytest.fixture
    def reader_for_read_methods(self, mock_dorsal_client_for_reader, mock_dorsal_index):
        return MetadataReader(client=mock_dorsal_client_for_reader)

    def test_scan_file_success(self, reader_for_read_methods, caplog, fs):
        reader = reader_for_read_methods
        file_path = "/fake/readable.txt"
        fs.create_file(file_path, contents="data")

        result = reader.scan_file(file_path=file_path, skip_cache=True, overwrite_cache=False)

        assert isinstance(result, LocalFile)
        assert result.hash is not None
        assert "Successfully processed file" in caplog.text

    @pytest.mark.parametrize("exception_type", [FileNotFoundError, IOError])
    @patch("dorsal.file.metadata_reader.MetadataReader._get_or_create_record")
    def test_scan_file_raises_file_io_errors(self, mock_generate, reader_for_read_methods, exception_type, caplog, fs):
        reader = reader_for_read_methods
        file_path = "/fake/error_on_read.txt"
        fs.create_file(file_path)

        simulated_error = exception_type("Simulated error from LocalFile")
        mock_generate.side_effect = simulated_error

        with pytest.raises(exception_type) as exc_info:
            reader.scan_file(file_path=file_path, skip_cache=True, overwrite_cache=False)
        assert exc_info.value is simulated_error

    @patch("dorsal.file.metadata_reader.MetadataReader._get_or_create_record")
    def test_scan_file_wraps_other_localfile_exceptions(self, mock_generate, reader_for_read_methods, caplog, fs):
        reader = reader_for_read_methods
        file_path = "/fake/localfile_generic_error.txt"
        fs.create_file(file_path)
        original_exc = ModelRunnerConfigError("Some config issue")
        mock_generate.side_effect = original_exc

        with pytest.raises(DorsalError) as exc_info:
            reader.scan_file(file_path=file_path, skip_cache=True, overwrite_cache=False)

        assert exc_info.value.original_exception is original_exc
        assert "Failed to read/process file" in caplog.text

    def test_scan_directory_success(self, reader_for_read_methods, mock_get_file_paths, temp_dir_with_files, caplog):
        reader = reader_for_read_methods
        file_paths = [str(p) for p in temp_dir_with_files.glob("**/*") if p.is_file()]
        mock_get_file_paths.return_value = file_paths

        results = reader.scan_directory(dir_path=str(temp_dir_with_files))

        assert len(results) == 5
        assert all(isinstance(f, LocalFile) for f in results)
        assert "Successfully processed 5 files" in caplog.text

    def test_scan_directory_skips_on_localfile_error(
        self,
        mocker,
        reader_for_read_methods,
        mock_get_file_paths,
        temp_dir_with_files,
        caplog,
        fs,
    ):
        reader = reader_for_read_methods

        dir_path = str(temp_dir_with_files)
        file_good = str(temp_dir_with_files / "good.txt")
        fs.create_file(file_good)
        file_bad_io = str(temp_dir_with_files / "bad_io.txt")
        fs.create_file(file_bad_io)
        file_bad_other = str(temp_dir_with_files / "bad_other.txt")
        fs.create_file(file_bad_other)

        mock_get_file_paths.return_value = [file_good, file_bad_io, file_bad_other]

        original_init = LocalFile.__init__

        def side_effect(self, file_path, **kwargs):
            if file_path == file_bad_io:
                raise IOError("IO error for skip test")
            if file_path == file_bad_other:
                raise ValueError("Other processing error for skip test")
            kwargs["file_path"] = file_path
            original_init(self, **kwargs)

        mocker.patch.object(LocalFile, "__init__", side_effect=side_effect, autospec=True)

        results, warnings = reader.scan_directory(dir_path=dir_path, return_errors=True)

        assert len(results) == 1
        assert len(warnings) == 2
        assert results[0].name == "good.txt"
        assert "Skipping 'bad_io.txt'" in warnings[0]
        assert "Skipping 'bad_other.txt'" in warnings[1]

    def test_scan_directory_empty(self, reader_for_read_methods, mock_get_file_paths, caplog):
        reader = reader_for_read_methods
        dir_path = "/empty_read_dir"
        mock_get_file_paths.return_value = []
        results = reader.scan_directory(dir_path=dir_path)
        assert len(results) == 0
        assert "No files found to read" in caplog.text

    def test_scan_directory_get_file_paths_generic_exception(self, reader_for_read_methods, mock_get_file_paths):
        reader = reader_for_read_methods
        dir_path = "/some_dir_scan_fail"
        generic_error = Exception("Generic scan error from get_file_paths")
        mock_get_file_paths.side_effect = generic_error

        with pytest.raises(DorsalError) as exc_info:
            reader.scan_directory(dir_path=dir_path)

        assert exc_info.value.original_exception is generic_error

    def test_scan_directory_get_file_paths_raises_file_not_found(
        self, reader_for_read_methods, mock_get_file_paths, caplog
    ):
        reader = reader_for_read_methods
        dir_path = "/non_existent_dir_for_read_dir"
        fnf_error = FileNotFoundError(f"Directory not found: {dir_path}")
        mock_get_file_paths.side_effect = fnf_error

        with pytest.raises(FileNotFoundError) as exc_info:
            reader.scan_directory(dir_path=dir_path)

        assert exc_info.value is fnf_error
        assert "Directory not found" in caplog.text


class TestMetadataReaderOversizedHandling:
    def test_upload_records_check_blocks_oversized(self, metadata_reader_base, mocker):
        """Verify that records exceeding the size limit raise ExceedsApiLimitError by default."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = "oversizedhash123"

        oversized_json = "x" * (dorsal_constants.API_MAX_RECORD_SIZE_BYTES + 1024)
        mock_record.model_dump_json.return_value = oversized_json

        with pytest.raises(ExceedsApiLimitError) as exc_info:
            reader.upload_records([mock_record], include_oversized=False)

        assert "Check failed" in str(exc_info.value)
        assert len(exc_info.value.excess) == 1
        assert exc_info.value.excess[0]["size"] > dorsal_constants.API_MAX_RECORD_SIZE_BYTES

    def test_upload_records_include_oversized_triggers_fallback(self, metadata_reader_base, mocker):
        """Verify that include_oversized=True routes heavy records to _push_heavy instead of failing."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = "heavyhash123"

        oversized_json = "x" * (dorsal_constants.API_MAX_RECORD_SIZE_BYTES + 1024)
        mock_record.model_dump_json.return_value = oversized_json

        mock_transient_instance = MagicMock()
        mock_response = MagicMock()
        mock_response.success = 1
        mock_response.error = 0
        mock_transient_instance._push_heavy.return_value = mock_response

        mock_file_class = mocker.patch.object(reader, "_file_class", return_value=mock_transient_instance)

        summary = reader.upload_records([mock_record], include_oversized=True)

        mock_file_class.assert_called_once()
        mock_transient_instance._push_heavy.assert_called_once_with(public=False, strict=False, record=ANY)

        assert summary["success"] == 1
        assert summary["processed"] == 1
        assert summary["failed"] == 0

    def test_dynamic_batch_packing_respects_batch_limits(self, metadata_reader_base, mocker):
        """Verify that batches are split correctly when hitting count limits."""
        reader = metadata_reader_base
        mocker.patch("dorsal.file.metadata_reader.constants.API_MAX_BATCH_SIZE", 2)

        mock_rec1 = MagicMock(spec=FileRecordStrict, hash="h1")
        mock_rec1.model_dump_json.return_value = '{"data": "small1"}'
        mock_rec2 = MagicMock(spec=FileRecordStrict, hash="h2")
        mock_rec2.model_dump_json.return_value = '{"data": "small2"}'
        mock_rec3 = MagicMock(spec=FileRecordStrict, hash="h3")
        mock_rec3.model_dump_json.return_value = '{"data": "small3"}'

        mock_index_response = MagicMock(spec=FileIndexResponse)
        mock_index_response.success = 2
        mock_index_response.error = 0
        mock_index_response.results = []
        reader._test_mock_client.index_private_file_records.return_value = mock_index_response

        summary = reader.upload_records([mock_rec1, mock_rec2, mock_rec3], include_oversized=False)

        assert len(summary["batches"]) == 2
        assert summary["batches"][0]["records_in_batch"] == 2
        assert summary["batches"][1]["records_in_batch"] == 1


class TestMetadataReaderSmartBatching:
    def test_upload_records_check_blocks_oversized(self, metadata_reader_base, mocker):
        """Verify that records exceeding the size limit raise ExceedsApiLimitError by default."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = "oversizedhash123"

        safe_threshold = dorsal_constants.API_MAX_RECORD_SIZE_BYTES - dorsal_constants.API_RECORD_HEADROOM_BYTES
        oversized_json = "x" * (safe_threshold + 1)
        mock_record.model_dump_json.return_value = oversized_json

        with pytest.raises(ExceedsApiLimitError) as exc_info:
            reader.upload_records([mock_record], include_oversized=False)

        assert "Check failed" in str(exc_info.value)
        assert len(exc_info.value.excess) == 1
        assert exc_info.value.excess[0]["path"] == "oversizedhash123"
        assert exc_info.value.excess[0]["size"] == safe_threshold + 1

    def test_upload_records_include_oversized_triggers_fallback(self, metadata_reader_base, mocker):
        """Verify that include_oversized=True routes heavy records to _push_heavy instead of failing."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = "heavyhash123"

        safe_threshold = dorsal_constants.API_MAX_RECORD_SIZE_BYTES - dorsal_constants.API_RECORD_HEADROOM_BYTES
        oversized_json = "x" * (safe_threshold + 1024)
        mock_record.model_dump_json.return_value = oversized_json

        mock_transient_instance = MagicMock()
        mock_response = MagicMock(spec=FileIndexResponse)
        mock_response.success = 1
        mock_response.error = 0
        mock_transient_instance._push_heavy.return_value = mock_response

        mock_file_class = mocker.patch.object(reader, "_file_class", return_value=mock_transient_instance)

        summary = reader.upload_records([mock_record], include_oversized=True)

        mock_file_class.assert_called_once()
        mock_transient_instance._push_heavy.assert_called_once_with(public=False, strict=False, record=ANY)

        assert summary["success"] == 1
        assert summary["processed"] == 1
        assert summary["failed"] == 0

        assert len(summary["oversized_records"]) == 1
        assert summary["oversized_records"][0]["file_hash"] == "heavyhash123"
        assert summary["oversized_records"][0]["status"] == "success"
        assert summary["oversized_records"][0]["annotations_pushed"] == 1
        assert summary["oversized_records"][0]["annotations_failed"] == 0

    def test_dynamic_batch_packing_respects_payload_limits(self, metadata_reader_base, mocker):
        """Verify that batches are split when cumulative byte size approaches the 500 MiB limit."""
        reader = metadata_reader_base

        record_size = 13 * 1024 * 1024
        num_records = 39

        mock_recs = []
        for i in range(num_records):
            rec = MagicMock(spec=FileRecordStrict, hash=f"h{i}")
            rec.model_dump_json.return_value = "x" * record_size
            mock_recs.append(rec)

        mock_index_response = MagicMock(spec=FileIndexResponse)
        mock_index_response.success = len(mock_recs)
        mock_index_response.error = 0
        mock_index_response.results = []
        reader._test_mock_client.index_private_file_records.return_value = mock_index_response

        summary = reader.upload_records(mock_recs, include_oversized=False)

        assert len(summary["batches"]) > 1

        safe_payload_limit = dorsal_constants.API_MAX_PAYLOAD_SIZE_BYTES - (1024 * 1024)
        for batch_info in summary["batches"]:
            assert (batch_info["records_in_batch"] * record_size) <= safe_payload_limit

        assert summary["processed"] == num_records

    def test_dynamic_batch_packing_respects_count_limits(self, metadata_reader_base, mocker):
        """Verify that batches are split when cumulative count reaches API_MAX_BATCH_SIZE (1000)."""
        reader = metadata_reader_base

        num_records = dorsal_constants.API_MAX_BATCH_SIZE + 5

        mock_recs = []
        for i in range(num_records):
            rec = MagicMock(spec=FileRecordStrict, hash=f"h{i}")
            rec.model_dump_json.return_value = '{"tiny": "payload"}'
            mock_recs.append(rec)

        mock_index_response = MagicMock(spec=FileIndexResponse)
        mock_index_response.success = dorsal_constants.API_MAX_BATCH_SIZE
        mock_index_response.error = 0
        mock_index_response.results = []
        reader._test_mock_client.index_private_file_records.return_value = mock_index_response

        summary = reader.upload_records(mock_recs, include_oversized=False)

        assert len(summary["batches"]) == 2
        assert summary["batches"][0]["records_in_batch"] == dorsal_constants.API_MAX_BATCH_SIZE
        assert summary["batches"][1]["records_in_batch"] == 5

    def test_upload_records_heavy_fallback_fails_fast(self, metadata_reader_base, mocker):
        """Verify that a failure during the heavy fallback obeys the fail_fast directive."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict, hash="heavy")

        safe_threshold = dorsal_constants.API_MAX_RECORD_SIZE_BYTES - dorsal_constants.API_RECORD_HEADROOM_BYTES
        mock_record.model_dump_json.return_value = "x" * (safe_threshold + 10)

        mock_transient_instance = MagicMock()
        mock_transient_instance._push_heavy.side_effect = Exception("Heavy upload failed")
        mocker.patch.object(reader, "_file_class", return_value=mock_transient_instance)

        with pytest.raises(BatchIndexingError) as exc_info:
            reader.upload_records([mock_record], include_oversized=True, fail_fast=True)

        assert len(exc_info.value.summary["oversized_records"]) == 1
        assert exc_info.value.summary["oversized_records"][0]["status"] == "failure"
        assert exc_info.value.summary["oversized_records"][0]["error_message"] == "Heavy upload failed"

    def test_upload_records_heavy_fallback_continues(self, metadata_reader_base, mocker):
        """Verify that a failure during the heavy fallback continues when fail_fast=False."""
        reader = metadata_reader_base
        mock_record = MagicMock(spec=FileRecordStrict, hash="heavy")

        safe_threshold = dorsal_constants.API_MAX_RECORD_SIZE_BYTES - dorsal_constants.API_RECORD_HEADROOM_BYTES
        mock_record.model_dump_json.return_value = "x" * (safe_threshold + 10)

        mock_transient_instance = MagicMock()
        mock_transient_instance._push_heavy.side_effect = Exception("Heavy upload failed")
        mocker.patch.object(reader, "_file_class", return_value=mock_transient_instance)

        summary = reader.upload_records([mock_record], include_oversized=True, fail_fast=False)

        assert summary["failed"] == 1
        assert summary["success"] == 0
        assert len(summary["errors"]) == 1
        assert summary["errors"][0]["batch_index"] == "heavy_fallback"

        assert len(summary["oversized_records"]) == 1
        assert summary["oversized_records"][0]["status"] == "failure"
        assert summary["oversized_records"][0]["error_message"] == "Heavy upload failed"


class TestMetadataReaderGetOrCreateRecord:
    def test_cache_hit_with_hash(self, metadata_reader_base, fs, mocker):
        reader = metadata_reader_base
        file_path = "/fake/cached.txt"
        fs.create_file(file_path)

        mock_cached_record = MagicMock()
        mock_cached_record.modified_time = os.path.getmtime(file_path)
        mock_cached_record.hash_sha256 = "hash123"
        mock_cached_record.record_json = "{}"
        mock_cached_record.rules = reader._model_runner.cache_rules
        mock_cached_record.on_bad_number = "drop"
        mock_cached_record.parsed_number_changes.return_value = []

        reader._cache.get_record.return_value = mock_cached_record
        mock_record_instance = MagicMock()
        mocker.patch(
            "dorsal.file.validators.file_record.FileRecordStrict.model_validate_json", return_value=mock_record_instance
        )

        record = reader._get_or_create_record(file_path, skip_cache=False, calculate_hashes=True)

        assert record is mock_record_instance
        assert record.source == "cache"

    def test_cache_miss_shallow_record_when_hashes_needed(self, metadata_reader_base, fs, mocker):
        reader = metadata_reader_base
        file_path = "/fake/shallow.txt"
        fs.create_file(file_path)

        mock_cached_record = MagicMock()
        mock_cached_record.modified_time = os.path.getmtime(file_path)
        mock_cached_record.hash_sha256 = None
        mock_cached_record.record_json = "{}"

        reader._cache.get_record.return_value = mock_cached_record

        mock_fresh_record = MagicMock(spec=FileRecordStrict)
        reader._test_mock_runner.run.return_value = mock_fresh_record

        record = reader._get_or_create_record(file_path, skip_cache=False, calculate_hashes=True)
        assert record is mock_fresh_record

    def test_cache_hit_shallow_record_when_hashes_not_needed(self, metadata_reader_base, fs, mocker):
        reader = metadata_reader_base
        file_path = "/fake/shallow_hit.txt"
        fs.create_file(file_path)

        mock_cached_record = MagicMock()
        mock_cached_record.modified_time = os.path.getmtime(file_path)
        mock_cached_record.hash_sha256 = None
        mock_cached_record.record_json = "{}"
        mock_cached_record.rules = reader._model_runner.cache_rules
        mock_cached_record.on_bad_number = "drop"
        mock_cached_record.parsed_number_changes.return_value = []

        reader._cache.get_record.return_value = mock_cached_record

        mock_record_instance = MagicMock()
        mocker.patch(
            "dorsal.file.validators.file_record.FileRecord.model_validate_json", return_value=mock_record_instance
        )

        record = reader._get_or_create_record(file_path, skip_cache=False, calculate_hashes=False)
        assert record is mock_record_instance
        assert record.source == "cache"

    def test_exception_wrapping(self, metadata_reader_base, fs):
        reader = metadata_reader_base
        file_path = "/fake/error.txt"
        fs.create_file(file_path)

        reader._cache.get_record.return_value = None
        reader._test_mock_runner.run.side_effect = Exception("Original exception")

        with pytest.raises(DorsalError) as exc_info:
            reader._get_or_create_record(file_path, skip_cache=False, calculate_hashes=True)

        assert isinstance(exc_info.value.original_exception, Exception)
        assert "Original exception" in str(exc_info.value.original_exception)


class TestMetadataReaderDirectoryCoverage:
    @pytest.fixture
    def reader_for_coverage(
        self,
        mocker,
        mock_get_file_paths,
        mock_dorsal_client_for_reader,
        mock_model_runner_for_reader,
        mock_dorsal_index,
    ):
        mocker.patch("dorsal.file.metadata_reader.get_shared_index", return_value=mock_dorsal_index)
        with patch(
            "dorsal.file.metadata_reader.ModelRunner",
            return_value=mock_model_runner_for_reader,
        ):
            reader = MetadataReader(client=mock_dorsal_client_for_reader)
            reader._test_mock_client = mock_dorsal_client_for_reader
            reader._test_mock_runner = mock_model_runner_for_reader
            reader._test_mock_get_file_paths = mock_get_file_paths
            yield reader

    def test_generate_processed_records_symlink_error_and_missing_hash(
        self, reader_for_coverage, temp_dir_with_files, mocker
    ):
        reader = reader_for_coverage
        f1 = str(temp_dir_with_files / "f1.txt")
        (temp_dir_with_files / "f1.txt").touch()

        reader._test_mock_get_file_paths.return_value = [f1]

        mocker.patch("pathlib.Path.resolve", side_effect=OSError("Symlink loop"))

        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = ""
        reader._test_mock_runner.run.return_value = mock_record

        records, path_map = reader.generate_processed_records_from_directory(
            dir_path=str(temp_dir_with_files), follow_symlinks=True, calculate_hashes=True
        )

        assert len(records) == 0
        assert len(path_map) == 0

    def test_generate_processed_records_skipped_duplicate(self, reader_for_coverage, temp_dir_with_files):
        reader = reader_for_coverage
        reader._ignore_duplicates = True

        f1 = str(temp_dir_with_files / "f1.txt")
        (temp_dir_with_files / "f1.txt").touch()
        f2 = str(temp_dir_with_files / "f2.txt")
        (temp_dir_with_files / "f2.txt").touch()

        reader._test_mock_get_file_paths.return_value = [f1, f2]

        mock_record = MagicMock(spec=FileRecordStrict)
        mock_record.hash = "same_hash"
        reader._test_mock_runner.run.side_effect = [mock_record, mock_record]

        records, path_map = reader.generate_processed_records_from_directory(
            dir_path=str(temp_dir_with_files), calculate_hashes=True
        )

        assert len(records) == 1
        assert path_map["same_hash"] == f1

    def test_generate_processed_records_dorsal_error(self, reader_for_coverage, temp_dir_with_files):
        reader = reader_for_coverage
        f1 = str(temp_dir_with_files / "f1.txt")
        (temp_dir_with_files / "f1.txt").touch()

        reader._test_mock_get_file_paths.return_value = [f1]

        dorsal_err = DorsalError("Model failed")
        dorsal_err.original_exception = ValueError("Internal model err")
        reader._test_mock_runner.run.side_effect = dorsal_err

        records, path_map = reader.generate_processed_records_from_directory(dir_path=str(temp_dir_with_files))

        assert len(records) == 0
