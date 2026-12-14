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
import json
import pathlib
import pickle
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import oatschema
import pytest

import dorsal.file.validators.open_schema as open_schema_module
from dorsal.common.constants import ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR
from dorsal.common.exceptions import AnnotationValidationError
from dorsal.common.model import AnnotationModel
from dorsal.api.file import scan_file
from dorsal.common.validators.json_schema import JsonSchemaValidator
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.file_annotator import FILE_ANNOTATOR
from dorsal.file.metadata_reader import MetadataReader
from dorsal.file.model_runner import ModelRunner, run_model
from dorsal.file.schemas import _load_schema_from_package
from dorsal.file.validators.open_schema import OpenSchemaValidator, get_open_schema_validator

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

GOOD = {"data": {"ok": 1}}
NOT_JSON = {"set": {1, 2}, "datetime": datetime(2020, 1, 1), "bytes": b"x", "int-key": {1: "a"}}
NOT_JSON_DATA = "the record must be JSON data"
BUILT_IN = {"module": "dorsal.file.validators.open_schema", "name": "generic_validator"}
CUSTOM_VALIDATOR = JsonSchemaValidator(oatschema.get_schema("generic", "0.8.0"))
CUSTOM = {"module": __name__, "name": "CUSTOM_VALIDATOR"}
CONVERTED = {"data": {"bad": 2**60, "neg": -0.0, "ok": 1}}


class Odd(AnnotationModel):
    id = "acme/odd"
    version = "1.0"
    output: Any = None

    def main(self):
        return Odd.output


class Converts(AnnotationModel):
    id = "acme/converts"
    version = "1.0"

    def main(self):
        return {"data": dict(CONVERTED["data"])}


class Fails(AnnotationModel):
    id = "acme/fails"
    version = "1.0"

    def main(self):
        raise ValueError("model failure")


A_WAITING = threading.Event()
B_STARTED = threading.Event()
PAUSED = threading.Event()
RESUME = threading.Event()


def _deep_record(levels: int = 300) -> dict[str, Any]:
    record: dict[str, Any] = {}
    inner = record
    for _ in range(levels):
        inner["a"] = {}
        inner = inner["a"]
    return {"data": record}


DEEP = _deep_record()


class Pause(AnnotationModel):
    id = "acme/pause"
    version = "1.0"

    def main(self):
        if threading.current_thread().name == "paused":
            PAUSED.set()
            assert RESUME.wait(10)
        return dict(GOOD)


class Gate(AnnotationModel):
    id = "acme/gate"
    version = "1.0"

    def main(self):
        if self.file_path.endswith("a.txt"):
            A_WAITING.set()
            assert B_STARTED.wait(10)
        else:
            B_STARTED.set()
        return dict(GOOD)


class Nests(AnnotationModel):
    id = "acme/nests"
    version = "1.0"
    reader: Any = None
    inner: Any = None

    def main(self):
        if self.file_path.endswith("a.txt"):
            Nests.inner = Nests.reader.scan_file(self.file_path.replace("a.txt", "b.txt"), skip_cache=True)
        return dict(GOOD)


def _clear_schema_caches() -> None:
    _load_schema_from_package.cache_clear()
    open_schema_module._build_and_cache_validator.cache_clear()


@pytest.fixture(params=["oats", "override"])
def schemas(request, tmp_path, monkeypatch):
    if request.param == "override":
        directory = tmp_path / "schemas"
        directory.mkdir()
        (directory / "generic.json").write_text(json.dumps(oatschema.get_schema("generic", "0.8.0")))
        monkeypatch.setenv(ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR, str(directory))
    _clear_schema_caches()
    yield request.param
    _clear_schema_caches()


@pytest.fixture
def data_dir(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    for name in "abc":
        (directory / f"{name}.txt").write_text(name)
    return directory


@pytest.fixture
def target(data_dir):
    return str(data_dir / "a.txt")


@pytest.fixture
def pause():
    PAUSED.clear()
    RESUME.clear()
    yield
    RESUME.set()


@pytest.fixture
def odd():
    def set_output(value: Any) -> None:
        Odd.output = value

    yield set_output
    Odd.output = None


def _step(model: str = "Odd", validation_model: dict[str, str] | None = BUILT_IN) -> dict[str, Any]:
    step: dict[str, Any] = {
        "annotation_model": {"module": __name__, "name": model},
        "schema_id": "generic",
        "schema_version": "0.8.0",
    }
    if validation_model is not None:
        step["validation_model"] = validation_model
    return step


def _scan(target: str, step: dict[str, Any]) -> tuple[LocalFile, list[str]]:
    local_file = LocalFile(target, model_runner_pipeline=[step], use_cache=False)
    runner = local_file._metadata_reader._model_runner
    return local_file, [result.error for result in runner.errors.values()]


def _generic(local_file: LocalFile) -> list[Any]:
    return (local_file.model.annotations.__pydantic_extra__ or {}).get("open/generic", [])


@pytest.mark.parametrize("kind", NOT_JSON)
def test_a_record_that_is_not_json_data_is_refused_with_a_clear_reason(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": NOT_JSON[kind]}}])

    local_file, errors = _scan(target, _step())

    assert local_file.hash
    assert _generic(local_file) == []
    [error] = errors
    assert NOT_JSON_DATA in error
    assert "Error executing model" not in error


@pytest.mark.parametrize("kind", NOT_JSON)
def test_a_custom_json_schema_step_refuses_a_record_that_is_not_json_data_with_a_clear_reason(target, odd, kind):
    odd([GOOD, {"data": {"x": NOT_JSON[kind]}}])

    local_file, errors = _scan(target, _step(validation_model=CUSTOM))

    assert _generic(local_file) == []
    [error] = errors
    assert NOT_JSON_DATA in error
    assert "unexpected error" not in error


@pytest.mark.parametrize("kind", NOT_JSON)
def test_a_step_without_a_validator_keeps_a_record_that_is_not_json_data_unstamped(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": NOT_JSON[kind]}}])

    local_file, errors = _scan(target, _step(validation_model=None))

    assert errors == []
    assert [annotation.schema_version for annotation in _generic(local_file)] == [None, None]


@pytest.mark.parametrize("kind", NOT_JSON)
def test_run_model_refuses_a_record_that_is_not_json_data_with_a_clear_reason(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": NOT_JSON[kind]}}])

    [result] = run_model(Odd, target, schema_id="generic", schema_version="0.8.0")

    assert result.records is None
    assert NOT_JSON_DATA in result.error
    assert "Error executing model" not in result.error


@pytest.mark.parametrize("kind", NOT_JSON)
def test_add_annotation_refuses_a_record_that_is_not_json_data_with_a_clear_reason(schemas, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)

    with pytest.raises(AnnotationValidationError, match=NOT_JSON_DATA):
        local_file.add_annotation("generic", {"data": {"x": NOT_JSON[kind]}}, source="me", schema_version="0.8.0")


@pytest.mark.parametrize("kind", NOT_JSON)
def test_a_forced_record_that_is_not_json_data_is_added_unstamped(schemas, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)

    local_file.add_annotation(
        "generic", {"data": {"x": NOT_JSON[kind]}}, source="me", schema_version="0.8.0", force=True
    )

    assert [annotation.schema_version for annotation in _generic(local_file)] == [None]


def _refuses(call) -> None:
    try:
        result = call()
    except TypeError as err:
        assert NOT_JSON_DATA in str(err)
    else:
        assert result is False


@pytest.mark.parametrize("kind", NOT_JSON)
@pytest.mark.parametrize("method", ["validate", "is_valid", "first_error", "check_numbers"])
def test_an_open_schema_validator_refuses_a_record_that_is_not_json_data_with_type_error(schemas, kind, method):
    validator = get_open_schema_validator("generic", "0.8.0")
    record = {"data": {"x": NOT_JSON[kind]}}

    if method == "is_valid":
        _refuses(lambda: validator.is_valid(record))
        return
    with pytest.raises(TypeError, match=NOT_JSON_DATA):
        if method == "check_numbers":
            validator.check_numbers([record])
        else:
            getattr(validator, method)(record)


@pytest.mark.parametrize("kind", NOT_JSON)
@pytest.mark.parametrize("method", ["validate", "is_valid", "first_error"])
def test_a_json_schema_validator_refuses_a_record_that_is_not_json_data_with_type_error(kind, method):
    record = {"data": {"x": NOT_JSON[kind]}}

    if method == "is_valid":
        _refuses(lambda: CUSTOM_VALIDATOR.is_valid(record))
        return
    with pytest.raises(TypeError, match=NOT_JSON_DATA):
        getattr(CUSTOM_VALIDATOR, method)(record)


def test_a_reused_model_runner_holds_only_the_last_files_changes_and_errors(data_dir):
    runner = ModelRunner(pipeline_config=[_step("Converts"), _step("Fails")])
    paths = sorted(str(path) for path in data_dir.iterdir())

    for path in paths:
        runner.run(path)

        assert list(runner.number_changes) == [path]
        assert list(runner.errors) == [path]
        assert [item.path for item in runner.number_changes[path][0].converted] == [["data", "neg"]]


@pytest.mark.parametrize("use_cache", [False, True], ids=["scanned", "cached"])
def test_a_reader_whose_caller_never_takes_the_changes_holds_only_the_last_files(data_dir, use_cache):
    reader = MetadataReader(model_config=[_step("Converts")])
    paths = sorted(str(path) for path in data_dir.iterdir())
    if use_cache:
        for path in paths:
            reader._get_or_create_record(path, skip_cache=False)

    for path in paths:
        reader._get_or_create_record(path, skip_cache=not use_cache)

        assert list(reader._model_runner.number_changes) == [path]


@pytest.mark.parametrize("on_bad_number", ["drop", "raise"])
def test_reader_scan_file_runs_the_readers_own_pipeline_and_mode(target, on_bad_number):
    reader = MetadataReader(model_config=[_step("Converts")], on_bad_number=on_bad_number)

    local_file = reader.scan_file(target, skip_cache=True)

    assert local_file._metadata_reader is reader
    assert local_file.on_bad_number == on_bad_number
    [change] = local_file.number_changes
    assert change.schema_id == "open/generic"
    if on_bad_number == "drop":
        assert [annotation.record.model_dump() for annotation in _generic(local_file)] == [
            {"data": {"neg": 0.0, "ok": 1}}
        ]
        assert [item.path for item in change.dropped] == [["data", "bad"]]
        assert change.rejected is None
    else:
        assert _generic(local_file) == []
        assert change.rejected is not None
    assert reader._model_runner.number_changes == {}


def test_reader_scan_file_uses_the_readers_cache_rules(target):
    reader = MetadataReader(model_config=[_step("Converts")])
    assert reader.scan_file(target, skip_cache=False)._source == "disk"
    assert reader.scan_file(target, skip_cache=False)._source == "cache"

    other = MetadataReader(model_config=[])
    rescanned = other.scan_file(target, skip_cache=False)

    assert rescanned._source == "disk"
    assert _generic(rescanned) == []


def test_reader_scan_file_keeps_its_cache_settings_for_an_upgrade(target):
    reader = MetadataReader(model_config=[_step("Converts")])

    local_file = reader.scan_file(target, skip_cache=True, calculate_hashes=False)
    local_file.upgrade_file_record()

    assert local_file.hash
    assert reader.scan_file(target, skip_cache=False)._source == "disk"


def test_api_scan_file_runs_the_pipeline_configured_at_the_time_of_the_call(target, data_dir, mocker):
    config = mocker.patch("dorsal.common.config.load_config", return_value=({"model_pipeline": []}, data_dir))
    assert _generic(scan_file(target, use_cache=False)) == []

    config.return_value = ({"model_pipeline": [_step("Converts")]}, data_dir)

    assert len(_generic(scan_file(target, use_cache=False))) == 1


def test_threads_sharing_a_reader_each_get_their_own_files_changes(data_dir):
    A_WAITING.clear()
    B_STARTED.clear()
    reader = MetadataReader(model_config=[_step("Converts"), _step("Gate")])
    results: dict[str, Any] = {}

    def scan(name: str) -> None:
        results[name] = reader.scan_file(str(data_dir / name), skip_cache=True)

    first = threading.Thread(target=scan, args=("a.txt",))
    first.start()
    assert A_WAITING.wait(10)
    second = threading.Thread(target=scan, args=("b.txt",))
    second.start()
    first.join(10)
    second.join(10)

    assert [len(results[name].number_changes) for name in ("a.txt", "b.txt")] == [1, 1]


def test_an_unexpected_validator_error_refuses_the_output_with_a_reason(schemas, target, odd, mocker, caplog):
    odd([GOOD])
    mocker.patch.object(OpenSchemaValidator, "check_numbers", side_effect=RuntimeError("boom"))

    local_file, errors = _scan(target, _step())

    assert local_file.hash
    assert _generic(local_file) == []
    [error] = errors
    assert "boom" in error
    assert "Error executing model" not in error
    assert "Unexpected RuntimeError validating record at index 0." in caplog.text


def test_reader_scan_file_scans_the_given_path_when_it_cannot_resolve_it(target, mocker, caplog):
    resolve = pathlib.Path.resolve
    failed: list[str] = []

    def resolve_once(self, *args, **kwargs):
        if not failed:
            failed.append(str(self))
            raise OSError("cannot resolve")
        return resolve(self, *args, **kwargs)

    mocker.patch.object(pathlib.Path, "resolve", resolve_once)
    caplog.set_level("DEBUG", logger="dorsal.file.metadata_reader")

    local_file = MetadataReader(model_config=[_step("Converts")]).scan_file(target, skip_cache=True)

    assert failed == [target]
    assert "Failed to resolve symlink" in caplog.text
    assert local_file.hash
    assert len(_generic(local_file)) == 1


def _deep_cause(mode: str) -> str:
    return "Recursion limit reached" if mode == "override" else "anyOf"


def test_a_deep_record_is_refused_with_its_own_reason_by_the_built_in_step(schemas, target, odd):
    odd([GOOD, DEEP])

    local_file, errors = _scan(target, _step())

    assert _generic(local_file) == []
    [error] = errors
    assert _deep_cause(schemas) in error
    assert NOT_JSON_DATA not in error
    assert "Error executing model" not in error


def test_a_deep_record_is_refused_with_its_own_reason_by_a_custom_json_schema_step(target, odd):
    odd([GOOD, DEEP])

    local_file, errors = _scan(target, _step(validation_model=CUSTOM))

    assert _generic(local_file) == []
    [error] = errors
    assert "Recursion limit reached" in error
    assert NOT_JSON_DATA not in error
    assert "Error executing model" not in error


def test_a_step_without_a_validator_says_why_it_does_not_stamp_a_deep_record(schemas, target, odd, caplog):
    odd([DEEP])

    local_file, errors = _scan(target, _step(validation_model=None))

    assert local_file.hash
    assert errors == []
    [warning] = [
        record.getMessage() for record in caplog.records if "Not recording schema version" in record.getMessage()
    ]
    assert _deep_cause(schemas) in warning
    assert NOT_JSON_DATA not in caplog.text


def test_run_model_refuses_a_deep_record_with_its_own_reason(schemas, target, odd):
    odd([GOOD, DEEP])

    [result] = run_model(Odd, target, schema_id="generic", schema_version="0.8.0")

    assert result.records is None
    assert _deep_cause(schemas) in result.error
    assert NOT_JSON_DATA not in result.error
    assert "Error executing model" not in result.error


def test_add_annotation_refuses_a_deep_record_with_its_own_reason(schemas, target):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)

    with pytest.raises(AnnotationValidationError) as raised:
        local_file.add_annotation("generic", DEEP, source="me", schema_version="0.8.0")

    assert _deep_cause(schemas) in str(raised.value)
    assert NOT_JSON_DATA not in str(raised.value)


@pytest.mark.parametrize("schemas", ["override"], indirect=True)
@pytest.mark.parametrize("method", ["validate", "first_error", "check_numbers"])
def test_an_overridden_open_schema_validator_raises_a_deep_records_own_error(schemas, method):
    validator = get_open_schema_validator("generic", "0.8.0")

    with pytest.raises(ValueError, match="Recursion limit reached") as raised:
        validator.check_numbers([DEEP]) if method == "check_numbers" else getattr(validator, method)(DEEP)

    assert not isinstance(raised.value, TypeError)
    assert validator.is_valid(DEEP) is False


@pytest.mark.parametrize("method", ["validate", "first_error"])
def test_a_json_schema_validator_raises_a_deep_records_own_error(method):
    with pytest.raises(ValueError, match="Recursion limit reached") as raised:
        getattr(CUSTOM_VALIDATOR, method)(DEEP)

    assert not isinstance(raised.value, TypeError)
    assert CUSTOM_VALIDATOR.is_valid(DEEP) is False


def _run_single_model(runner: ModelRunner, path: str) -> list[Any]:
    return runner.run_single_model(
        annotation_model=Converts,
        validation_model=get_open_schema_validator("generic", "0.8.0"),
        file_path=path,
        schema_id="generic",
        schema_version="0.8.0",
    )


def _annotate_using_model(runner: ModelRunner, path: str) -> list[Any]:
    return FILE_ANNOTATOR.annotate_file_using_model_and_validator(
        file_path=path,
        model_runner=runner,
        annotation_model_cls=Converts,
        schema_id="generic",
        schema_version="0.8.0",
        private=True,
        validation_model=get_open_schema_validator("generic", "0.8.0"),
    )


def test_run_single_model_on_a_reused_runner_holds_nothing_and_reports_its_changes(data_dir):
    runner = ModelRunner(pipeline_config=None, single_model_mode=True)

    for path in sorted(str(path) for path in data_dir.iterdir()):
        [result] = _run_single_model(runner, path)

        assert [item.path for item in result.dropped] == [["data", "bad"]]
        assert [item.path for item in result.converted] == [["data", "neg"]]
        assert result.records == [{"data": {"neg": 0.0, "ok": 1}}]

    assert runner.number_changes == {}
    assert runner.errors == {}


def test_a_reused_runner_holds_nothing_after_annotating_with_a_model(data_dir):
    runner = ModelRunner(pipeline_config=None, single_model_mode=True)

    for path in sorted(str(path) for path in data_dir.iterdir()):
        [annotation] = _annotate_using_model(runner, path)

        assert annotation.record.model_dump() == {"data": {"neg": 0.0, "ok": 1}}

    assert runner.number_changes == {}
    assert runner.errors == {}


@pytest.mark.parametrize("other", ["b.txt", "a.txt"])
def test_a_long_lived_thread_never_removes_another_threads_changes(data_dir, pause, other):
    reader = MetadataReader(model_config=[_step("Converts"), _step("Pause")])
    target = str(data_dir / "a.txt")
    paused_result: dict[str, LocalFile] = {}

    def scan_paused() -> None:
        paused_result["file"] = reader.scan_file(target, skip_cache=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(reader.scan_file, target, skip_cache=True).result()
        paused = threading.Thread(target=scan_paused, name="paused")
        paused.start()
        assert PAUSED.wait(10)
        second = pool.submit(reader.scan_file, str(data_dir / other), skip_cache=True).result()
        RESUME.set()
        paused.join(10)

    assert [len(local_file.number_changes) for local_file in (first, paused_result["file"], second)] == [1, 1, 1]


@pytest.mark.parametrize("other", ["b.txt", "a.txt"])
def test_a_long_lived_thread_never_removes_another_threads_runner_entries(data_dir, pause, other):
    runner = ModelRunner(pipeline_config=[_step("Converts"), _step("Fails"), _step("Pause")])
    target = str(data_dir / "a.txt")
    seen: dict[str, Any] = {}

    def run_and_take(path: str) -> None:
        runner.run(path)
        seen.setdefault("taken", []).append((runner.number_changes.pop(path), runner.errors.pop(path)))

    def run_paused() -> None:
        runner.run(target)
        seen["paused"] = (list(runner.number_changes), list(runner.errors))

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(run_and_take, target).result()
        paused = threading.Thread(target=run_paused, name="paused")
        paused.start()
        assert PAUSED.wait(10)
        pool.submit(run_and_take, str(data_dir / other)).result()
        RESUME.set()
        paused.join(10)

    assert seen["paused"] == ([target], [target])
    assert len(seen["taken"]) == 2


def test_a_scan_nested_in_a_model_keeps_the_outer_files_changes(target):
    reader = MetadataReader(model_config=[_step("Converts"), _step("Nests")])
    Nests.reader = reader
    try:
        outer = reader.scan_file(target, skip_cache=True)
    finally:
        Nests.reader = None
    inner, Nests.inner = Nests.inner, None

    assert [len(local_file.number_changes) for local_file in (outer, inner)] == [1, 1]
    assert reader._model_runner.number_changes == {}


@pytest.mark.parametrize("copier", [copy.deepcopy, lambda value: pickle.loads(pickle.dumps(value))])
def test_a_scanned_file_and_its_runner_can_be_copied(target, copier):
    reader = MetadataReader(model_config=[_step("Converts"), _step("Fails")])
    local_file = reader.scan_file(target, skip_cache=True)
    runner = reader._model_runner

    copied_file = copier(local_file)
    copied_runner = copier(runner)

    assert copied_file.hash == local_file.hash
    assert len(copied_file.number_changes) == 1
    assert copied_runner.number_changes == {}
    assert copied_runner.errors == {}
    copied_runner.run(target)
    assert list(copied_runner.number_changes) == [target]
    assert list(copied_runner.errors) == [target]


UNREAD = "the validator can't read a value of type"
UNREAD_KEY = "the validator can't read a property name of type"


class MyStr(str):
    pass


class MyInt(int):
    pass


class MyFloat(float):
    pass


NUMPY_KINDS = ["numpy.float64", "numpy.int64", "numpy.bool", "numpy.str_"]
SUBCLASS_KINDS = {"MyStr": lambda: MyStr("a"), "MyInt": lambda: MyInt(3), "MyFloat": lambda: MyFloat(1.5)}


def _json_form(kind: str) -> Any:
    if kind in SUBCLASS_KINDS:
        return SUBCLASS_KINDS[kind]()
    np = pytest.importorskip("numpy")
    return {"numpy.float64": np.float64(1.5), "numpy.int64": np.int64(3), "numpy.bool": np.bool_(True)}.get(
        kind, np.str_("a")
    )


def _converted_by_built_in_step(schemas: str, kind: str) -> bool:
    return schemas == "oats" and kind in NUMPY_KINDS


JSON_FORM_KINDS = [*NUMPY_KINDS, *SUBCLASS_KINDS]


def _assert_unread(error: str, kind: str) -> None:
    assert f"{UNREAD} '{kind}': convert it to a plain str, int, float or bool" in error
    assert NOT_JSON_DATA not in error


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
def test_the_built_in_step_converts_numpy_or_names_a_value_it_cannot_read(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": _json_form(kind)}}])

    local_file, errors = _scan(target, _step())

    if _converted_by_built_in_step(schemas, kind):
        assert errors == []
        assert len(_generic(local_file)) == 2
        return
    assert _generic(local_file) == []
    [error] = errors
    _assert_unread(error, kind)


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
def test_a_custom_json_schema_step_names_a_value_it_cannot_read(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": _json_form(kind)}}])

    local_file, errors = _scan(target, _step(validation_model=CUSTOM))

    assert _generic(local_file) == []
    [error] = errors
    _assert_unread(error, kind)


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
def test_run_model_converts_numpy_or_names_a_value_it_cannot_read(schemas, target, odd, kind):
    odd([GOOD, {"data": {"x": _json_form(kind)}}])

    [result] = run_model(Odd, target, schema_id="generic", schema_version="0.8.0")

    if _converted_by_built_in_step(schemas, kind):
        assert result.error is None
        return
    assert result.records is None
    _assert_unread(result.error, kind)


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
def test_add_annotation_converts_numpy_or_names_a_value_it_cannot_read(schemas, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    record = {"data": {"x": _json_form(kind)}}

    if _converted_by_built_in_step(schemas, kind):
        local_file.add_annotation("generic", record, source="me", schema_version="0.8.0")
        assert [annotation.schema_version for annotation in _generic(local_file)] == ["0.8.0"]
        return
    with pytest.raises(AnnotationValidationError) as raised:
        local_file.add_annotation("generic", record, source="me", schema_version="0.8.0")
    _assert_unread(str(raised.value), kind)


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
@pytest.mark.parametrize("method", ["validate", "is_valid", "first_error", "check_numbers"])
def test_an_open_schema_validator_names_a_value_it_cannot_read(schemas, kind, method):
    validator = get_open_schema_validator("generic", "0.8.0")
    record = {"data": {"x": _json_form(kind)}}

    if method == "check_numbers" and _converted_by_built_in_step(schemas, kind):
        assert validator.check_numbers([record]).records[0]["data"]["x"] == record["data"]["x"]
        return
    with pytest.raises(TypeError) as raised:
        if method == "check_numbers":
            validator.check_numbers([record])
        else:
            getattr(validator, method)(record)
    _assert_unread(str(raised.value), kind)


@pytest.mark.parametrize("kind", JSON_FORM_KINDS)
@pytest.mark.parametrize("method", ["validate", "is_valid", "first_error"])
def test_a_json_schema_validator_names_a_value_it_cannot_read(kind, method):
    with pytest.raises(TypeError) as raised:
        getattr(CUSTOM_VALIDATOR, method)({"data": {"x": _json_form(kind)}})
    _assert_unread(str(raised.value), kind)


@pytest.mark.parametrize("kind", ["MyStr", "numpy.str_"])
@pytest.mark.parametrize("validator_kind", ["custom", "open"])
def test_a_validator_names_a_property_name_it_cannot_read(schemas, kind, validator_kind):
    validator = CUSTOM_VALIDATOR if validator_kind == "custom" else get_open_schema_validator("generic", "0.8.0")

    with pytest.raises(TypeError) as raised:
        validator.validate({"data": {_json_form(kind): 1}})

    assert f"{UNREAD_KEY} '{kind}': convert it to a plain str" in str(raised.value)
    assert NOT_JSON_DATA not in str(raised.value)


def test_a_value_named_like_a_plain_type_is_found_by_its_own_type(schemas):
    np = pytest.importorskip("numpy")
    validator = get_open_schema_validator("generic", "0.8.0")

    with pytest.raises(TypeError, match=f"{UNREAD} 'numpy.bool'"):
        validator.validate({"data": {"plain": True, "x": np.bool_(True)}})


@pytest.mark.parametrize("validator_kind", ["custom", "open"])
def test_a_validator_tells_a_value_from_a_property_name_of_the_same_type(schemas, validator_kind):
    validator = CUSTOM_VALIDATOR if validator_kind == "custom" else get_open_schema_validator("generic", "0.8.0")

    with pytest.raises(TypeError) as raised:
        validator.validate({"data": {"a": MyStr("v"), MyStr("k"): 1}})

    assert f"{UNREAD} 'MyStr'" in str(raised.value)


def test_a_zero_dimensional_numpy_array_is_not_json_data():
    np = pytest.importorskip("numpy")

    with pytest.raises(TypeError, match=NOT_JSON_DATA):
        CUSTOM_VALIDATOR.validate({"data": {"x": np.array(1.5)}})


@pytest.mark.parametrize("kind", ["numpy.float64", *SUBCLASS_KINDS])
def test_a_forced_record_holding_a_value_the_validator_cannot_read_is_added_unstamped(schemas, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)

    local_file.add_annotation(
        "generic", {"data": {"x": _json_form(kind)}}, source="me", schema_version="0.8.0", force=True
    )

    assert [annotation.schema_version for annotation in _generic(local_file)] == [None]


@pytest.mark.parametrize("value", [{1, 2}, datetime(2020, 1, 1), b"x"], ids=["set", "datetime", "bytes"])
def test_a_value_with_no_json_form_is_still_not_json_data(schemas, value):
    for validator in (CUSTOM_VALIDATOR, get_open_schema_validator("generic", "0.8.0")):
        with pytest.raises(TypeError, match=NOT_JSON_DATA):
            validator.validate({"data": {"x": value}})


def test_a_push_names_a_value_it_cannot_read(target):
    from dorsal.common.exceptions import RejectedAnnotationError
    from dorsal.file.integrity import check_record_schema_versions

    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("generic", {"data": {"good": 1}}, source="me")
    local_file.get_annotations("generic")[0].record.data["y"] = MyStr("a")

    with pytest.raises(RejectedAnnotationError) as raised:
        check_record_schema_versions([local_file.model])

    reason = raised.value.problems[0]["reason"]
    assert f"{UNREAD} 'MyStr'" in reason
    assert NOT_JSON_DATA not in reason


def test_a_runners_errors_and_number_changes_are_read_only_and_cleared_with_clear(target):
    runner = ModelRunner(pipeline_config=[_step("Converts"), _step("Fails")])
    runner.run(target)

    for name in ("errors", "number_changes"):
        with pytest.raises(AttributeError):
            setattr(runner, name, {})
        getattr(runner, name).clear()
        assert getattr(runner, name) == {}


class RescansItself(AnnotationModel):
    id = "acme/rescans-itself"
    version = "1.0"
    reader: Any = None
    inner: Any = None
    inner_through = "scan_file"

    def main(self):
        if RescansItself.inner is None:
            RescansItself.inner = _scan_and_take(RescansItself.reader, self.file_path, RescansItself.inner_through)
        return dict(GOOD)


def _scan_and_take(reader: MetadataReader, path: str, through: str) -> list[Any]:
    if through == "reader":
        reader._get_or_create_record(path, skip_cache=True)
        return reader._model_runner.number_changes.pop(path, [])
    if through == "cache":
        return reader.scan_file(path, skip_cache=False, overwrite_cache=True).number_changes
    if through == "cache-hit":
        return reader.scan_file(path, skip_cache=False).number_changes
    return reader.scan_file(path, skip_cache=True).number_changes


@pytest.mark.parametrize("inner_through", ["reader", "scan_file", "cache-hit"])
@pytest.mark.parametrize("through", ["reader", "scan_file", "cache"])
def test_a_model_that_rescans_its_own_file_and_the_outer_scan_each_get_their_own_changes(
    target, through, inner_through
):
    reader = MetadataReader(model_config=[_step("Converts"), _step("RescansItself")])
    if inner_through == "cache-hit":
        reader.scan_file(target, skip_cache=False, overwrite_cache=True)
        RescansItself.inner = None
    RescansItself.reader = reader
    RescansItself.inner_through = inner_through
    try:
        outer = _scan_and_take(reader, target, through)
    finally:
        RescansItself.reader = None
        RescansItself.inner_through = "scan_file"
    inner, RescansItself.inner = RescansItself.inner, None

    assert [len(outer), len(inner)] == [1, 1]
    for changes in (outer, inner):
        assert [item.path for item in changes[0].converted] == [["data", "neg"]]
    assert reader._model_runner.number_changes == {}
    if through == "cache":
        cached = reader.scan_file(target, skip_cache=False)
        assert cached._source == "cache"
        [change] = cached.number_changes
        assert [item.path for item in change.converted] == [["data", "neg"]]


class RunsItselfAgain(AnnotationModel):
    id = "acme/runs-itself-again"
    version = "1.0"
    runner: Any = None
    inner: Any = None

    def main(self):
        if RunsItselfAgain.inner is None:
            RunsItselfAgain.inner = []
            RunsItselfAgain.runner.run(self.file_path)
            RunsItselfAgain.inner = RunsItselfAgain.runner.number_changes.pop(self.file_path, [])
        return dict(GOOD)


def test_a_runner_run_inside_a_run_of_the_same_file_keeps_each_runs_changes(target):
    runner = ModelRunner(pipeline_config=[_step("Converts"), _step("RunsItselfAgain")])
    RunsItselfAgain.runner = runner
    try:
        runner.run(target)
    finally:
        RunsItselfAgain.runner = None
    inner, RunsItselfAgain.inner = RunsItselfAgain.inner, None

    assert len(inner) == 1
    assert len(runner.number_changes[target]) == 1


class RescansAMissingFile(AnnotationModel):
    id = "acme/rescans-a-missing-file"
    version = "1.0"
    runner: Any = None

    def main(self):
        with pytest.raises(FileNotFoundError):
            RescansAMissingFile.runner.run(self.file_path + ".missing")
        return dict(GOOD)


def test_a_nested_run_that_raises_leaves_the_outer_runs_changes(target):
    runner = ModelRunner(pipeline_config=[_step("Converts"), _step("RescansAMissingFile")])
    RescansAMissingFile.runner = runner
    try:
        runner.run(target)
    finally:
        RescansAMissingFile.runner = None

    [change] = runner.number_changes[target]
    assert [item.path for item in change.converted] == [["data", "neg"]]
    assert runner._file_state.runs == []
    assert runner._file_state.depth == 0


class RescansThenRaises(AnnotationModel):
    id = "acme/rescans-then-raises"
    version = "1.0"
    runner: Any = None
    rescanned = False

    def main(self):
        if not RescansThenRaises.rescanned:
            RescansThenRaises.rescanned = True
            with pytest.raises(RuntimeError, match="merge failed"):
                RescansThenRaises.runner.run(self.file_path)
        return dict(GOOD)


def test_a_nested_run_of_the_same_file_that_records_a_change_then_raises_leaves_the_outer_runs_own(target, monkeypatch):
    runner = ModelRunner(pipeline_config=[_step("RescansThenRaises"), _step("Converts")])
    merge = ModelRunner._merge_model_results

    recorded_before_raising: list[int] = []

    def merge_failing_when_nested(self, *args, **kwargs):
        if self._file_state.depth > 1:
            state = self._file_state
            pending = sum(map(len, getattr(state, "runs", []))) + len(state.number_changes.get(target, []))
            recorded_before_raising.append(pending)
            raise RuntimeError("merge failed")
        return merge(self, *args, **kwargs)

    monkeypatch.setattr(ModelRunner, "_merge_model_results", merge_failing_when_nested)
    RescansThenRaises.runner = runner
    try:
        runner.run(target)
    finally:
        RescansThenRaises.runner = None
        RescansThenRaises.rescanned = False

    assert recorded_before_raising == [1]
    [change] = runner.number_changes[target]
    assert [item.path for item in change.converted] == [["data", "neg"]]


class MyDict(dict):
    pass


class MyList(list):
    pass


UNCHECKED_A = JsonSchemaValidator(
    {"type": "object", "properties": {"data": {"type": "object", "properties": {"b": {"type": "number"}}}}}
)
UNCHECKED = {"module": __name__, "name": "UNCHECKED_A"}


def _self_containing(kind: str) -> Any:
    if kind == "dict":
        container: Any = MyDict()
        container["self"] = container
    else:
        container = MyList()
        container.append(container)
    return container


def _within(seconds: float, call) -> Any:
    outcome: dict[str, Any] = {}

    def target() -> None:
        try:
            outcome["result"] = call()
        except Exception as err:
            outcome["error"] = err

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the call did not end"
    return outcome


@pytest.mark.parametrize("kind", ["dict", "list"])
@pytest.mark.parametrize("value", ["MyFloat", "set"])
def test_a_validator_ends_on_a_self_containing_subclass(kind, value):
    record = {"data": {"a": _self_containing(kind), "b": MyFloat(1.5) if value == "MyFloat" else {1}}}

    outcome = _within(10, lambda: UNCHECKED_A.validate(record))

    assert isinstance(outcome.get("error"), TypeError)
    expected = f"{UNREAD} 'MyFloat'" if value == "MyFloat" else NOT_JSON_DATA
    assert expected in str(outcome["error"])


@pytest.mark.parametrize("kind", ["dict", "list"])
def test_a_custom_step_and_run_model_end_on_a_self_containing_subclass(target, odd, kind):
    odd({"data": {"a": _self_containing(kind), "b": MyFloat(1.5)}})

    scanned = _within(10, lambda: _scan(target, _step(validation_model=UNCHECKED))[1])
    [result] = _within(10, lambda: run_model(Odd, target, validation_model=UNCHECKED_A, schema_id="acme/thing"))[
        "result"
    ]

    [error] = scanned["result"]
    assert f"{UNREAD} 'MyFloat'" in error
    assert f"{UNREAD} 'MyFloat'" in result.error


@pytest.fixture
def unchecked_override(tmp_path, monkeypatch):
    directory = tmp_path / "unchecked"
    directory.mkdir()
    schema = {**UNCHECKED_A.schema, "x-version": "0.8.0", "version": "0.8.0"}
    (directory / "generic.json").write_text(json.dumps(schema))
    monkeypatch.setenv(ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR, str(directory))
    _clear_schema_caches()
    yield
    _clear_schema_caches()


@pytest.mark.parametrize("kind", ["dict", "list"])
def test_an_override_schema_that_leaves_a_key_unchecked_ends_on_a_self_containing_subclass(unchecked_override, kind):
    validator = get_open_schema_validator("generic", "0.8.0")
    record = {"data": {"a": _self_containing(kind), "b": MyFloat(1.5)}}

    outcome = _within(10, lambda: validator.validate(record))

    assert f"{UNREAD} 'MyFloat'" in str(outcome.get("error"))


@pytest.mark.parametrize("kind", ["dict", "list"])
def test_add_annotation_under_an_override_ends_on_a_self_containing_subclass(unchecked_override, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    record = {"data": {"a": _self_containing(kind), "b": MyFloat(1.5)}}

    outcome = _within(10, lambda: local_file.add_annotation("generic", record, source="me", schema_version="0.8.0"))

    assert isinstance(outcome.get("error"), AnnotationValidationError)
    assert f"{UNREAD} 'MyFloat'" in str(outcome["error"])
    assert _generic(local_file) == []
