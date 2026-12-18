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
import json
import math
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable

import oatschema
import pytest
from pydantic import BaseModel

import dorsal.file.validators.open_schema as open_schema_module
from dorsal.api.adapters import export_record
from dorsal.common.constants import ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR
from dorsal.common.exceptions import DorsalError, NotJSONDataError
from dorsal.common.model import AnnotationModel
from dorsal.common.validators.json_schema import JsonSchemaValidator
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.integrity import check_record_schema_versions
from dorsal.file.model_runner import ModelRunner, run_model
from dorsal.file.schemas import _load_schema_from_package
from dorsal.file.sharding import build_annotation_or_annotationgroup, reassemble_record
from dorsal.file.validators.file_record import AnnotationGroup

np = pytest.importorskip("numpy")

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

GENERIC = "open/generic"
CUSTOM_ID = "acme/odd"
BUILT_IN = {"module": "dorsal.file.validators.open_schema", "name": "generic_validator"}
CUSTOM_VALIDATOR = JsonSchemaValidator(oatschema.get_schema("generic", "0.8.0"))
CUSTOM = {"module": __name__, "name": "CUSTOM_VALIDATOR"}
PYDANTIC = {"module": __name__, "name": "Loose"}
SOURCE = {"type": "Model", "id": "acme/hand", "version": "1.0", "execution_id": "23456781-1234-5678-1234-567812345678"}
GENERIC_MESSAGES = ("Error executing model", "Unable to serialize", "Chunk missing", "unexpected error")


class MyStr(str):
    pass


class MyInt(int):
    pass


class MyFloat(float):
    pass


class Colour(enum.IntEnum):
    RED = 1


class Speed(enum.StrEnum):
    FAST = "fast"


class Plain(enum.Enum):
    A = 1


def _self_containing() -> list[Any]:
    container: list[Any] = []
    container.append(container)
    return container


VALUES: dict[str, Callable[[], Any]] = {
    "np.float64(1.5)": lambda: np.float64(1.5),
    "np.float64(0.1)": lambda: np.float64(0.1),
    "np.float32(0.1)": lambda: np.float32(0.1),
    "np.float32(1.5)": lambda: np.float32(1.5),
    "np.float16(0.1)": lambda: np.float16(0.1),
    "np.longdouble(0.1)": lambda: np.longdouble("0.1"),
    "np.int64(3)": lambda: np.int64(3),
    "np.int64(2**60)": lambda: np.int64(2**60),
    "np.uint64(2**63+1)": lambda: np.uint64(2**63 + 1),
    "np.int8(3)": lambda: np.int8(3),
    "np.bool_(True)": lambda: np.bool_(True),
    "np.str_('a')": lambda: np.str_("a"),
    "np.datetime64": lambda: np.datetime64("2026-01-02"),
    "np.float64(nan)": lambda: np.float64("nan"),
    "np.array(1.5) 0-d": lambda: np.array(1.5),
    "MyStr": lambda: MyStr("a"),
    "MyInt": lambda: MyInt(3),
    "MyFloat": lambda: MyFloat(1.5),
    "IntEnum": lambda: Colour.RED,
    "StrEnum": lambda: Speed.FAST,
    "Enum": lambda: Plain.A,
    "True": lambda: True,
    "Decimal": lambda: Decimal("1.5"),
    "datetime": lambda: datetime(2026, 1, 2),
    "date": lambda: date(2026, 1, 2),
    "UUID": lambda: uuid.UUID(int=1),
    "bytes": lambda: b"x",
    "set": lambda: {0.5},
    "complex": lambda: 1 + 2j,
    "nan": lambda: math.nan,
    "inf": lambda: math.inf,
    "-inf": lambda: -math.inf,
    "-0.0": lambda: -0.0,
    "2**60": lambda: 2**60,
    "2**70": lambda: 2**70,
    "list": lambda: [0.5, 0.25],
    "tuple": lambda: (0.5, 0.25),
    "list of numpy": lambda: [np.float32(0.1), np.float64(0.2)],
    "[True, 0.5]": lambda: [True, 0.5],
    "ndarray f32": lambda: np.array([0.1, 0.5], dtype=np.float32),
    "ndarray i64": lambda: np.array([1, 2], dtype=np.int64),
    "ndarray 2-d": lambda: np.array([[1.0, 2.0], [3.0, 4.0]]),
    "masked array": lambda: np.ma.array([1.0, 2.0], mask=[False, True]),
    "object array": lambda: np.array([1, "a"], dtype=object),
    "self-containing": _self_containing,
    "key int": lambda: 1,
    "key np.str_": lambda: np.str_("k"),
    "key MyStr": lambda: MyStr("k"),
}
KINDS = list(VALUES)


def _record(kind: str) -> dict[str, Any]:
    value = VALUES[kind]()
    if kind.startswith("key "):
        return {"data": {value: "a"}}
    return {"data": {"x": value}}


class Refused:
    def __init__(self, by: str) -> None:
        self.by = by

    def __repr__(self) -> str:
        return f"Refused({self.by})"


def _expected(record: Any, *, allow_non_finite: bool, checks: str | None, validates: bool = False) -> Any:
    try:
        plain = oatschema.to_json_data(record)
    except TypeError:
        return Refused("boundary")
    non_finite = "NaN" in json.dumps(plain) or "Infinity" in json.dumps(plain)
    if non_finite and not allow_non_finite:
        return Refused("boundary")
    if checks is None:
        return plain if not validates or oatschema.is_valid(plain, "generic", "0.8.0") else Refused("schema")
    try:
        return oatschema.check_numbers(plain, "generic", "0.8.0", on_bad_number=checks).record
    except oatschema.ValidationError:
        return Refused("checks")


def _same(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return list(left) == list(right) and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, float):
        return repr(left) == repr(right)
    return bool(left == right)


def _assert_outcome(expected: Any, outcome: Any, where: str = "/data") -> None:
    if isinstance(expected, Refused):
        assert isinstance(outcome, str), f"expected a refusal ({expected.by}), got {outcome!r}"
        assert not any(message in outcome for message in GENERIC_MESSAGES), outcome
        if expected.by == "boundary":
            assert where in outcome, outcome
        return
    assert not isinstance(outcome, str), f"expected {expected!r}, got the refusal {outcome!r}"
    assert _same(outcome, expected), f"expected {expected!r}, got {outcome!r}"


def _assert_serialises_unchanged(annotation: Any) -> None:
    dumped = json.loads(annotation.model_dump_json(by_alias=True, exclude_none=True))
    python = annotation.model_dump(by_alias=True, exclude_none=True)
    assert _same(dumped["record"], python["record"])
    assert _same(json.loads(json.dumps(python["record"], allow_nan=False)), python["record"])


class Loose(BaseModel):
    data: dict[str, Any]


def _loose(record: dict[str, Any]) -> Loose:
    return Loose.model_construct(data=record["data"])


class Odd(AnnotationModel):
    id = "acme/odd-model"
    version = "1.0"
    output: Any = None

    def main(self):
        return Odd.output


@pytest.fixture(params=["oats", "override"])
def mode(request, tmp_path, monkeypatch):
    if request.param == "override":
        directory = tmp_path / "schemas"
        directory.mkdir()
        (directory / "generic.json").write_text(json.dumps(oatschema.get_schema("generic", "0.8.0")))
        monkeypatch.setenv(ENV_DORSAL_OPEN_VALIDATION_SCHEMAS_DIR, str(directory))
    _load_schema_from_package.cache_clear()
    open_schema_module._build_and_cache_validator.cache_clear()
    yield request.param
    _load_schema_from_package.cache_clear()
    open_schema_module._build_and_cache_validator.cache_clear()


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "data" / "a.txt"
    path.parent.mkdir()
    path.write_text("a")
    return str(path)


@pytest.fixture
def odd():
    def set_output(value: Any) -> None:
        Odd.output = value

    yield set_output
    Odd.output = None


STEPS = {
    "built-in": (BUILT_IN, "generic"),
    "custom": (CUSTOM, "generic"),
    "no validator": (None, CUSTOM_ID),
    "pydantic": (PYDANTIC, CUSTOM_ID),
}


def _step(kind: str) -> dict[str, Any]:
    validator, schema_id = STEPS[kind]
    step: dict[str, Any] = {
        "annotation_model": {"module": __name__, "name": "Odd"},
        "schema_id": schema_id,
        "schema_version": "0.8.0",
    }
    if validator is not None:
        step["validation_model"] = validator
    return step


def _key(kind: str) -> str:
    return CUSTOM_ID if STEPS[kind][1] == CUSTOM_ID else GENERIC


def _step_rules(kind: str, mode: str) -> dict[str, Any]:
    oats = mode == "oats"
    if kind == "built-in":
        return {"allow_non_finite": oats, "checks": "drop" if oats else None, "validates": True}
    if kind == "custom":
        return {"allow_non_finite": False, "checks": "drop" if oats else None, "validates": True}
    return {"allow_non_finite": False, "checks": None}


def _annotations(record: Any, key: str) -> list[Any]:
    return (record.annotations.__pydantic_extra__ or {}).get(key, [])


@pytest.mark.parametrize("step", list(STEPS))
@pytest.mark.parametrize("kind", KINDS)
def test_a_pipeline_step_converts_exactly_or_refuses_with_a_reason(mode, target, odd, kind, step):
    record = _record(kind)
    expected = _expected(record, **_step_rules(step, mode))
    odd(record)

    runner = ModelRunner(pipeline_config=[_step(step)])
    file_record = runner.run(target)
    kept = _annotations(file_record, _key(step))

    if isinstance(expected, Refused):
        assert kept == []
        [result] = runner.errors.values()
        _assert_outcome(expected, result.error)
        return
    assert list(runner.errors) == []
    [annotation] = kept
    _assert_outcome(expected, annotation.record.model_dump())
    assert annotation.schema_version == "0.8.0"
    _assert_serialises_unchanged(annotation)

    [sent] = check_record_schema_versions([file_record])
    [sent_annotation] = _annotations(sent, _key(step))
    body = json.loads(json.dumps(sent.model_dump(mode="json", by_alias=True, exclude_none=True), allow_nan=False))
    _assert_outcome(expected, sent_annotation.record.model_dump())
    key = _key(step)
    _assert_outcome(expected, body["annotations"][key][0]["record"])


@pytest.mark.parametrize("step", list(STEPS))
@pytest.mark.parametrize("kind", KINDS)
def test_a_cached_record_replays_exactly_what_the_scan_made(mode, target, odd, kind, step):
    record = _record(kind)
    expected = _expected(record, **_step_rules(step, mode))
    if isinstance(expected, Refused):
        pytest.skip("nothing is cached for a refused record")
    odd(record)

    first = LocalFile(target, model_runner_pipeline=[_step(step)])
    odd(None)
    replay = LocalFile(target, model_runner_pipeline=[_step(step)])

    key = _key(step)
    assert replay._source == "cache"
    [original] = _annotations(first.model, key)
    [replayed] = _annotations(replay.model, key)
    _assert_outcome(expected, replayed.record.model_dump())
    assert _same(replayed.record.model_dump(), original.record.model_dump())


@pytest.mark.parametrize("kind", KINDS)
def test_run_model_converts_exactly_or_refuses_with_a_reason(mode, target, odd, kind):
    record = _record(kind)
    expected = _expected(record, **_step_rules("built-in", mode))
    odd(record)

    [result] = run_model(Odd, target, schema_id="generic", schema_version="0.8.0")

    _assert_outcome(expected, result.error if result.error else result.records[0])


@pytest.mark.parametrize("kind", KINDS)
def test_run_model_with_a_pydantic_validator_converts_exactly_or_refuses_with_a_reason(target, odd, kind):
    record = _record(kind)
    expected = _expected(record, allow_non_finite=False, checks=None)
    odd(record)

    [result] = run_model(Odd, target, schema_id=CUSTOM_ID, validation_model=Loose)

    _assert_outcome(expected, result.error if result.error else result.records[0])


def _add(target: str, record: Any, *, force: bool) -> Any:
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    try:
        local_file.add_annotation("generic", record, source="me", schema_version="0.8.0", force=force)
    except Exception as err:
        return local_file, str(err)
    [annotation] = local_file.get_annotations("generic")
    return local_file, annotation


@pytest.mark.parametrize("as_model", [False, True], ids=["dict", "pydantic object"])
@pytest.mark.parametrize("force", [False, True], ids=["checked", "forced"])
@pytest.mark.parametrize("kind", KINDS)
def test_add_annotation_converts_exactly_or_refuses_with_a_reason(mode, target, kind, force, as_model):
    record = _record(kind)
    if force:
        expected = _expected(record, allow_non_finite=False, checks=None)
    else:
        expected = _expected(record, **_step_rules("built-in", mode))

    _, outcome = _add(target, _loose(record) if as_model else record, force=force)

    _assert_outcome(expected, outcome if isinstance(outcome, str) else outcome.record.model_dump())
    if not isinstance(outcome, str) and not force:
        _assert_serialises_unchanged(outcome)


def _push_check(local_file: LocalFile) -> Any:
    try:
        [sent] = check_record_schema_versions([local_file.model])
    except DorsalError as err:
        return str(err)
    return sent


@pytest.mark.parametrize("kind", KINDS)
def test_a_value_edited_into_a_record_is_converted_or_refused_by_the_push(mode, target, kind):
    local_file, annotation = _add(target, {"data": {"seed": 1}}, force=False)
    edited = _record(kind)
    annotation.record.data = edited["data"]
    oats = mode == "oats"
    expected = _expected(edited, allow_non_finite=oats, checks="raise" if oats else None)

    sent = _push_check(local_file)

    if isinstance(sent, str):
        _assert_outcome(expected, sent)
        return
    [sent_annotation] = _annotations(sent, GENERIC)
    _assert_outcome(expected, sent_annotation.record.model_dump())
    _assert_serialises_unchanged(sent_annotation)


def _sharded_group() -> AnnotationGroup:
    blocks = [{"text": "word " * 800, "block_type": "text"} for _ in range(600)]
    group = build_annotation_or_annotationgroup(
        schema_id="document-extraction",
        record_data={"blocks": blocks, "producer": "x", "unit": "pt"},
        source=SOURCE,
        schema_version="0.8.0",
    )
    assert isinstance(group, AnnotationGroup)
    return group


SHARD_KINDS = [
    "np.float32(0.1)",
    "np.int64(3)",
    "np.bool_(True)",
    "np.array(1.5) 0-d",
    "ndarray f32",
    "MyStr",
    "IntEnum",
    "Decimal",
    "datetime",
    "set",
    "nan",
    "np.float64(nan)",
    "-0.0",
    "key int",
    "key np.str_",
]


@pytest.mark.parametrize("kind", SHARD_KINDS)
def test_a_value_edited_into_a_shard_is_converted_or_refused_by_the_push(mode, target, kind):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    group = _sharded_group()
    _, whole = reassemble_record(group)
    attributes = _record(kind)["data"]
    group.annotations[-1].record.blocks[-1]["attributes"] = attributes
    whole["blocks"][-1]["attributes"] = _record(kind)["data"]
    local_file.model.annotations.__pydantic_extra__["open/document-extraction"] = [group]
    expected: Any
    try:
        plain = oatschema.to_json_data(whole)
    except TypeError:
        expected = Refused("boundary")
    else:
        if mode == "oats":
            try:
                checked = oatschema.check_numbers(plain, "document-extraction", "0.8.0", on_bad_number="raise")
            except oatschema.ValidationError:
                expected = Refused("checks")
            else:
                expected = checked.record["blocks"][-1]["attributes"]
        else:
            attributes_plain = plain["blocks"][-1]["attributes"]
            finite = "NaN" not in json.dumps(attributes_plain)
            expected = attributes_plain if finite else Refused("boundary")

    sent = _push_check(local_file)

    if isinstance(sent, str):
        _assert_outcome(expected, sent, where="/blocks/")
        return
    [sent_group] = _annotations(sent, "open/document-extraction")
    _, reassembled = reassemble_record(sent_group)
    _assert_outcome(expected, reassembled["blocks"][-1]["attributes"])


@pytest.mark.parametrize("as_model", [False, True], ids=["dict", "pydantic object"])
@pytest.mark.parametrize("validate", [True, False], ids=["validated", "not validated"])
@pytest.mark.parametrize("kind", KINDS)
def test_export_converts_exactly_or_refuses_with_a_reason(kind, validate, as_model):
    record = _record(kind)
    expected = _expected(record, allow_non_finite=False, checks=None, validates=validate)
    given = _loose(record) if as_model else record

    try:
        outcome: Any = json.loads(export_record(given, "generic", "json", schema_version="0.8.0", validate=validate))
    except DorsalError as err:
        outcome = str(err)

    _assert_outcome(expected, outcome)


@pytest.mark.parametrize("kind", KINDS)
def test_to_json_converts_exactly_or_refuses_with_a_reason(target, kind):
    local_file, annotation = _add(target, {"data": {"seed": 1}}, force=False)
    edited = _record(kind)
    annotation.record.data = edited["data"]
    expected = _expected(edited, allow_non_finite=False, checks=None)

    try:
        saved: Any = json.loads(local_file.to_json())
    except NotJSONDataError as err:
        _assert_outcome(expected, str(err))
        return
    _assert_outcome(expected, saved["annotations"][GENERIC][0]["record"])


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_from_json_refuses_a_record_json_cannot_hold(target, tmp_path, value):
    local_file, _ = _add(target, {"data": {"seed": 1}}, force=False)
    saved = local_file.to_json().replace('"seed": 1', f'"seed": {value}')
    path = tmp_path / "saved.json"
    path.write_text(saved)

    with pytest.raises(NotJSONDataError, match="/data/seed"):
        LocalFile.from_json(path)


def test_from_json_loads_a_saved_record_unchanged(target, tmp_path):
    local_file, annotation = _add(target, {"data": {"f": np.float32(0.1), "big": 2**52}}, force=False)
    path = tmp_path / "saved.json"
    local_file.save(path)

    [loaded] = LocalFile.from_json(path).get_annotations("generic")

    assert _same(loaded.record.model_dump(), annotation.record.model_dump())
    assert loaded.record.model_dump()["data"]["f"] == 0.10000000149011612


class Broken(AnnotationModel):
    id = "acme/broken"
    version = "1.0"

    def main(self):
        return {"data": {"x": "a" * 2_000_000}}


def test_an_annotation_that_cannot_be_built_is_in_the_runners_errors(target):
    runner = ModelRunner(
        pipeline_config=[
            {"annotation_model": {"module": __name__, "name": "Broken"}, "schema_id": CUSTOM_ID},
        ]
    )

    file_record = runner.run(target)

    assert _annotations(file_record, CUSTOM_ID) == []
    [result] = runner.errors.values()
    assert "Could not build the 'acme/odd' annotation" in result.error
    assert "exceeds limit" in result.error


def test_a_float32_is_kept_as_its_exact_value_not_its_short_text(target, odd):
    odd({"data": {"x": np.float32(0.1)}})

    [result] = run_model(Odd, target, schema_id="generic", schema_version="0.8.0")

    value = result.records[0]["data"]["x"]
    assert value == 0.10000000149011612
    assert value != 0.1
    assert np.float32(value) == np.float32(0.1)


def test_the_boundary_does_not_change_the_record_it_is_given(target):
    record = {"data": {"x": np.float32(0.5), "y": (1, 2)}}
    original = copy.copy(record["data"])

    _add(target, record, force=False)

    assert record["data"] == original
    assert type(record["data"]["x"]) is np.float32
