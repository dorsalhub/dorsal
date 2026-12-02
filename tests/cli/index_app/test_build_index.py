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

import os
import json

import pytest
from typer.testing import CliRunner
from unittest.mock import MagicMock, ANY

from dorsal.cli import app

runner = CliRunner()

TEST_DATA_DIR = "tests/data"


MOCK_INFO_RESULT = {
    "by_source": [
        {"source": "cache", "count": 10},
        {"source": "disk", "count": 5},
    ]
}


@pytest.fixture
def mock_build_index_cmd(mocker):
    """Mocks dependencies for the `index build` command."""

    mock_collection_class = mocker.patch("dorsal.file.collection.local.LocalFileCollection")

    mock_instance = mock_collection_class.return_value
    mock_instance.__len__.return_value = 15
    mock_instance.info.return_value = MOCK_INFO_RESULT

    return {
        "collection_class": mock_collection_class,
        "collection_instance": mock_instance,
    }


def test_build_index_default(mock_rich_console, mock_build_index_cmd, rendered):
    """Tests the default behavior of building the index (shallow scan)."""
    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR])

    assert result.exit_code == 0
    mock_build_index_cmd["collection_class"].assert_called_once()

    assert mock_build_index_cmd["collection_class"].call_args.kwargs.get("calculate_hashes") is False

    lines = rendered(mock_rich_console).splitlines()

    assert lines[0] == "Search index updated successfully"
    assert "  Loaded from index      10" in lines
    assert "  Newly added to index   5" in lines


def test_build_index_deep(mock_rich_console, mock_build_index_cmd):
    """Tests an index build with the --deep flag, enforcing hash calculations."""
    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR, "--deep"])

    assert result.exit_code == 0
    assert mock_build_index_cmd["collection_class"].call_args.kwargs.get("calculate_hashes") is True


def test_build_index_force(mock_rich_console, mock_build_index_cmd):
    """Tests a forced index build with the --force flag, which re-processes all files."""
    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR, "--force"])

    assert result.exit_code == 0

    kwargs = mock_build_index_cmd["collection_class"].call_args.kwargs
    assert kwargs["use_cache"] is True and kwargs["overwrite_cache"] is True


def test_build_index_without_force_reuses_the_cache(mock_rich_console, mock_build_index_cmd):
    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR])

    assert result.exit_code == 0
    kwargs = mock_build_index_cmd["collection_class"].call_args.kwargs
    assert kwargs["use_cache"] is True and kwargs["overwrite_cache"] is False


def test_build_index_json_output(mock_rich_console, mock_build_index_cmd):
    """Tests the --json output flag."""
    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR, "--json"])

    assert result.exit_code == 0
    mock_rich_console.print.assert_called_once()

    json_str = mock_rich_console.print.call_args.args[0]
    data = json.loads(json_str)

    assert data == {
        "success": True,
        "total_files_processed": 15,
        "loaded_from_index": 10,
        "newly_added_to_index": 5,
    }


def test_build_index_exception_handling(mock_build_index_cmd):
    """Tests that an exception during collection is handled gracefully."""
    mock_build_index_cmd["collection_class"].side_effect = PermissionError("Cannot read directory")

    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR])

    assert result.exit_code != 0
    assert "Cannot read directory" in result.output


def test_build_index_json_progress_goes_to_stderr(mocker, mock_rich_console, mock_build_index_cmd):
    """Passing console=None would let the progress bar fall back to stdout when stdout is a TTY."""
    mock_error_console = mocker.patch("dorsal.common.cli.get_error_console").return_value

    result = runner.invoke(app, ["index", "build", TEST_DATA_DIR, "--json"])

    assert result.exit_code == 0
    assert mock_build_index_cmd["collection_class"].call_args.kwargs["console"] is mock_error_console
