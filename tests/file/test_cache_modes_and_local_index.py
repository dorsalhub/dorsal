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

import copy
import enum
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import oatschema
import pytest
from pydantic import BaseModel, ConfigDict
from typer.testing import CliRunner

from dorsal.api.search import search_local
from dorsal.common import constants
from dorsal.common.model import AnnotationModel
from dorsal.common.validators.json_schema import JsonSchemaValidator
from dorsal.file.collection.local import LocalFileCollection
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.file_annotator import FILE_ANNOTATOR
from dorsal.file.metadata_reader import MetadataReader
from dorsal.file.model_runner import ModelRunner
from dorsal.file.validators.open_schema import StampedRecords

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

BAD_DATE = {"model": "m", "response_data": "hi", "generation_metadata": {"created": "18/11/2026 10:00"}}
TWO_BAD_NUMBERS = {"model": "m", "attributes": {"a": float("nan")}, "vector": [0.5, 2**60]}
DROPPABLE = {"data": {"bad": 2**60, "good": 1}}
LONG_PRODUCER = "p" * 2000


class Output(AnnotationModel):
    id = "acme/output"
    version = "1.0"
    output: Any = None

    def main(self):
        return copy.deepcopy(Output.output)


class Level(enum.IntEnum):
    ONE = 1


class Leveled(AnnotationModel):
    id = "acme/leveled"
    version = "1.0"

    def main(self, level: Any = 1):
        return {"data": {"level": int(level)}}


class LlmPydantic(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str
    response_data: Any


def _loosened(name: str, edit: Any) -> JsonSchemaValidator:
    schema = copy.deepcopy(oatschema.get_schema(name, "0.9.0"))
    edit(schema)
    return JsonSchemaValidator(schema)


LOOSE_LLM = _loosened(
    "llm-output", lambda s: s["properties"]["generation_metadata"]["properties"]["created"].pop("format")
)
LOOSE_DOCUMENT = _loosened("document-extraction", lambda s: s["properties"]["producer"].pop("maxLength"))


def _document(n_blocks: int) -> dict:
    return {
        "producer": LONG_PRODUCER,
        "unit": "pt",
        "extraction_type": "text",
        "blocks": [{"block_type": "text", "text": f"b{i}", "page_number": 1} for i in range(n_blocks)],
    }


def _step(schema_id: str, validator: str | None = None, **extra: Any) -> dict[str, Any]:
    step: dict[str, Any] = {"annotation_model": {"module": __name__, "name": "Output"}, "schema_id": schema_id, **extra}
    if validator == "builtin":
        step["validation_model"] = {
            "module": "dorsal.file.validators.open_schema",
            "name": f"{schema_id.replace('-', '_')}_validator",
        }
    elif validator is not None:
        step["validation_model"] = {"module": __name__, "name": validator}
    return step


CASES = {
    "no validator, pinned, malformed date-time": (_step("llm-output", schema_version="0.9.0"), BAD_DATE),
    "pydantic, pinned, malformed date-time": (_step("llm-output", "LlmPydantic", schema_version="0.9.0"), BAD_DATE),
    "custom JSON Schema that differs from OATS": (_step("llm-output", "LOOSE_LLM"), BAD_DATE),
    "no validator, pinned, invalid at the pin": (_step("generic", schema_version="0.9.0"), {"data": "not an object"}),
    "built-in, two bad numbers": (_step("embedding", "builtin"), TWO_BAD_NUMBERS),
    "built-in, a droppable bad number": (_step("generic", "builtin"), DROPPABLE),
}


@pytest.fixture
def data_dir(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    (directory / "a.txt").write_text("a")
    return directory


@pytest.fixture
def target(data_dir):
    return str(data_dir / "a.txt")


@pytest.fixture
def cache_path() -> Path:
    return Path.home() / ".dorsal" / "cache.db"


@pytest.fixture
def output():
    def set_output(value: Any) -> None:
        Output.output = value

    yield set_output
    Output.output = None


def _without_run_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: {k: v for k, v in item.items() if k != "id"} if key == "group" and item else _without_run_ids(item)
            for key, item in value.items()
            if key != "source"
        }
    if isinstance(value, list):
        return [_without_run_ids(item) for item in value]
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(_without_run_ids(value), sort_keys=True, default=repr).encode()).hexdigest()


def _outcome(local_file: LocalFile) -> tuple[Any, ...]:
    annotations = local_file.model.annotations.__pydantic_extra__ or {}
    kept = {
        key: [
            (item.schema_version, _digest(item.model_dump(mode="json")))
            for item in (value if isinstance(value, list) else [value])
        ]
        for key, value in annotations.items()
    }
    changes = [change.model_dump(mode="json") for change in local_file.number_changes]
    return kept, changes


def _via_local_file(target: str, step: dict, mode: str, **kwargs: Any) -> LocalFile:
    return LocalFile(target, model_runner_pipeline=[step], on_bad_number=mode, **kwargs)


def _via_reader(target: str, step: dict, mode: str, **kwargs: Any) -> LocalFile:
    reader = MetadataReader(model_config=[step], offline=True, on_bad_number=mode)
    skip = {"skip_cache": True} if kwargs.get("use_cache") is False else {}
    [local_file] = reader.scan_directory(str(Path(target).parent), **skip)
    return local_file


SCANS = [_via_local_file, _via_reader]


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize("first, then", [("drop", "raise"), ("raise", "drop")])
@pytest.mark.parametrize("case", list(CASES))
def test_a_record_cached_in_one_mode_is_never_served_in_the_other(target, output, scan, first, then, case):
    step, record = CASES[case]
    output(record)
    fresh = _outcome(scan(target, step, then, use_cache=False))

    assert scan(target, step, first)._source == "disk"
    crossed = scan(target, step, then)

    assert crossed._source == "disk"
    assert _outcome(crossed) == fresh
    again = scan(target, step, then)
    assert again._source == "cache"
    assert _outcome(again) == fresh


@pytest.mark.parametrize("case", list(CASES)[:4])
def test_the_modes_really_differ_for_each_stamping_case(target, output, case):
    step, record = CASES[case]
    output(record)

    kept = _via_local_file(target, step, "drop", use_cache=False)
    rejected = _via_local_file(target, step, "raise", use_cache=False)

    assert [v.schema_version for v in kept.model.annotations.__pydantic_extra__[step_key(step)]] == [None]
    assert step_key(step) not in rejected.model.annotations.__pydantic_extra__


def step_key(step: dict) -> str:
    return f"open/{step['schema_id']}"


def test_two_bad_numbers_are_rejected_at_different_paths_in_each_mode(target, output):
    step, record = CASES["built-in, two bad numbers"]
    output(record)

    [dropped] = _via_local_file(target, step, "drop", use_cache=False).number_changes
    [raised] = _via_local_file(target, step, "raise", use_cache=False).number_changes

    assert dropped.rejected is not None and dropped.rejected.endswith("/vector/1")
    assert raised.rejected is not None and raised.rejected.endswith("/attributes/a")


SPLIT_STEP = _step("document-extraction", "LOOSE_DOCUMENT")


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize("first, then", [("drop", "raise"), ("raise", "drop")])
def test_a_split_record_cached_in_one_mode_is_never_served_in_the_other(target, output, scan, first, then):
    output(_document(100_001))
    fresh = _outcome(scan(target, SPLIT_STEP, then, use_cache=False))
    parts = fresh[0].get("open/document-extraction")
    assert (parts is None) == (then == "raise")
    assert parts is None or [version for version, _ in parts] == [None, None]

    assert scan(target, SPLIT_STEP, first)._source == "disk"
    crossed = scan(target, SPLIT_STEP, then)

    assert crossed._source == "disk"
    assert _outcome(crossed) == fresh


def test_a_row_made_under_the_previous_cache_rules_is_never_served(target, output):
    step, record = CASES["no validator, pinned, malformed date-time"]
    output(record)
    with mock.patch.object(constants, "CACHE_RULES_VERSION", 1):
        assert _via_local_file(target, step, "drop")._source == "disk"
        assert _via_local_file(target, step, "drop")._source == "cache"

    assert constants.CACHE_RULES_VERSION > 1
    assert _via_local_file(target, step, "drop")._source == "disk"


def test_rejects_is_the_one_rule_for_discarding_stamped_records():
    clean = StampedRecords("0.9.0", [{}], [], [])
    failed = StampedRecords(None, [{}], [], [], "not a date-time")
    bad_number = StampedRecords(None, [{}], [], [], "outside", "… is outside")

    assert [clean.rejects("drop"), clean.rejects("raise")] == [False, False]
    assert [failed.rejects("drop"), failed.rejects("raise")] == [False, True]
    assert [bad_number.rejects("drop"), bad_number.rejects("raise")] == [True, True]


@pytest.mark.parametrize("path", ["single", "split", "manual"])
def test_every_stamping_path_uses_the_one_rule(target, output, mocker, path):
    spy = mocker.spy(StampedRecords, "rejects")
    if path == "manual":
        FILE_ANNOTATOR.make_checked_manual_annotation(
            annotation=BAD_DATE,
            schema_id="llm-output",
            source_id="me",
            validator=LOOSE_LLM,
            private=None,
            on_bad_number="drop",
        )
    else:
        output(_document(100_001) if path == "split" else BAD_DATE)
        validator = LOOSE_DOCUMENT if path == "split" else LOOSE_LLM
        schema_id = "document-extraction" if path == "split" else "llm-output"
        results = ModelRunner(pipeline_config=None, single_model_mode=True).run_single_model(
            annotation_model=Output, validation_model=validator, file_path=target, schema_id=schema_id
        )
        assert len(results) == (2 if path == "split" else 1)

    assert spy.call_count == 1
    assert spy.call_args.args[1] == "drop"


LEVELED = {
    "annotation_model": {"module": __name__, "name": "Leveled"},
    "validation_model": {"module": "dorsal.file.validators.open_schema", "name": "generic_validator"},
    "schema_id": "generic",
}


def _leveled(level: Any) -> dict[str, Any]:
    return {**LEVELED, "options": {"level": level}}


def _found(path: str) -> bool:
    return os.path.abspath(path) in {record.abspath for record in search_local("extension:.txt")}


def _rules(cache_path: Path) -> list[tuple[str, Any]]:
    conn = sqlite3.connect(cache_path)
    rows = conn.execute("SELECT abspath, rules FROM cached_files").fetchall()
    conn.close()
    return rows


def _via_reader_records(target: str, step: dict, mode: str, **kwargs: Any) -> str:
    reader = MetadataReader(model_config=[step], offline=True, on_bad_number=mode)
    [record], _ = reader.generate_processed_records_from_directory(str(Path(target).parent), **kwargs)
    return record.source


def _via_local_file_source(target: str, step: dict, mode: str, **kwargs: Any) -> str:
    return LocalFile(target, model_runner_pipeline=[step], on_bad_number=mode, **kwargs)._source


def _via_reader_source(target: str, step: dict, mode: str, **kwargs: Any) -> str:
    reader = MetadataReader(model_config=[step], offline=True, on_bad_number=mode)
    [local_file] = reader.scan_directory(str(Path(target).parent), **kwargs)
    return local_file._source


UNCACHEABLE_SCANS = [_via_local_file_source, _via_reader_source, _via_reader_records]


@pytest.mark.parametrize("scan", UNCACHEABLE_SCANS)
@pytest.mark.parametrize("overwrite", [False, True])
def test_a_scan_whose_pipeline_cannot_be_fingerprinted_reaches_local_search(target, cache_path, scan, overwrite):
    step = _leveled(Level.ONE)
    assert ModelRunner(pipeline_config=[step]).cache_rules is None

    assert scan(target, step, "drop", overwrite_cache=overwrite) == "disk"

    assert _found(target)
    assert _rules(cache_path) == [(os.path.abspath(target), None)]
    for mode in ("drop", "raise"):
        assert scan(target, step, mode) == "disk"
        assert _found(target)


def test_a_row_whose_pipeline_cannot_be_fingerprinted_is_never_served_in_a_later_process(target, cache_path):
    _via_local_file(target, _leveled(Level.ONE), "drop")
    assert _rules(cache_path) == [(os.path.abspath(target), None)]
    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        f"import {__name__} as tests\n"
        "from dorsal.file.dorsal_file import LocalFile\n"
        "for mode in ('drop', 'raise'):\n"
        f"    print(LocalFile({target!r}, model_runner_pipeline=[tests._leveled(tests.Level.ONE)], on_bad_number=mode)"
        "._source)\n"
    )
    env = {**os.environ, "HOME": str(Path.home()), "USERPROFILE": str(Path.home())}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.split()[-2:] == ["disk", "disk"]


def test_an_index_build_counts_as_added_only_what_local_search_finds(data_dir):
    (data_dir / "b.txt").write_text("b")
    collection = LocalFileCollection(str(data_dir), model_runner_pipeline=[_leveled(Level.ONE)], offline=True)

    by_source = {item["source"]: item["count"] for item in collection.info()["by_source"]}

    assert by_source == {"disk": 2}
    assert all(_found(str(data_dir / name)) for name in ("a.txt", "b.txt"))


def test_cli_index_build_force_makes_every_file_it_counts_searchable(data_dir):
    from dorsal.cli import app

    (data_dir / "b.txt").write_text("b")

    result = CliRunner().invoke(app, ["index", "build", str(data_dir), "--force", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["newly_added_to_index"] == 2
    assert all(_found(str(data_dir / name)) for name in ("a.txt", "b.txt"))
