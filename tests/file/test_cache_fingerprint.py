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

import collections
import dataclasses
import datetime
import enum
import functools
import json
import logging
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import oatschema
import pytest
from pydantic import BaseModel

from dorsal.common.exceptions import UnversionedAnnotationError
from dorsal.common.model import AnnotationModel
from dorsal.common.validators.json_schema import JsonSchemaValidator
from dorsal.file.cache_fingerprint import UnfingerprintableValue, fingerprint
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.integrity import check_record_schema_versions
from dorsal.file.metadata_reader import MetadataReader
from dorsal.file.model_runner import ModelRunner

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

SECRET = "s3cr3t-option-value-7f2a"


class Echo(AnnotationModel):
    id = "acme/echo"
    version = "1.0"

    def main(self, **options):
        return {"data": {"seen": repr(options)}}


class Quiet(AnnotationModel):
    id = "acme/quiet"
    version = "1.0"

    def main(self, **options):
        return {"data": {"options": len(options)}}


class Point(BaseModel):
    x: int = 1


@dataclasses.dataclass
class Pair:
    x: int = 1


class Zone(datetime.tzinfo):
    def utcoffset(self, dt: datetime.datetime | None) -> datetime.timedelta:
        return datetime.timedelta(0)


class Colour(enum.Enum):
    RED = 1


class Watched:
    calls: list[str] = []

    def __repr__(self) -> str:
        Watched.calls.append("repr")
        return "Watched()"

    def __eq__(self, other: object) -> bool:
        Watched.calls.append("eq")
        return False

    def __hash__(self) -> int:
        Watched.calls.append("hash")
        return 0

    def __iter__(self):
        Watched.calls.append("iter")
        return iter(())

    def __fspath__(self) -> str:
        Watched.calls.append("fspath")
        return "x"

    def __getattr__(self, name: str) -> Any:
        Watched.calls.append(f"getattr {name}")
        raise AttributeError(name)

    @property
    def __class__(self):  # type: ignore[override]
        Watched.calls.append("class")
        return dict


class LoudMeta(type):
    def __getattribute__(cls, name: str) -> Any:
        if name in ("__qualname__", "__module__", "__dict__", "__name__"):
            raise RuntimeError("executed")
        return super().__getattribute__(name)


class Loud(metaclass=LoudMeta):
    pass


def named_function() -> int:
    return 1


def other_named_function() -> int:
    return 2


def _step(model: str = "Echo", **extra: Any) -> dict[str, Any]:
    return {
        "annotation_model": {"module": __name__, "name": model},
        "validation_model": {"module": "dorsal.file.validators.open_schema", "name": "generic_validator"},
        "schema_id": "generic",
        **extra,
    }


def _closure() -> Any:
    value = 1

    def inner() -> int:
        return value

    return inner


def _nested(depth: int) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


def _self_containing_dict() -> dict:
    value: dict = {}
    value["self"] = value
    return value


def _self_containing_list() -> list:
    value: list = []
    value.append(value)
    return value


@pytest.fixture
def target(tmp_path) -> str:
    directory = tmp_path / "data"
    directory.mkdir()
    path = directory / "a.txt"
    path.write_text("a")
    return str(path)


@pytest.fixture
def cache_path() -> Path:
    return Path.home() / ".dorsal" / "cache.db"


def _rows(path: Path) -> list[tuple[str, str]]:
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT abspath, rules FROM cached_files").fetchall()
    conn.close()
    return rows


@dataclasses.dataclass
class Scanned:
    source: str | None
    record: Any


def _seen(scanned: Scanned) -> str:
    [annotation] = scanned.record.annotations.__pydantic_extra__["open/generic"]
    return annotation.record.data["seen"]


def _via_local_file(target: str, options: Any, model: str = "Echo") -> Scanned:
    local_file = LocalFile(target, model_runner_pipeline=[_step(model, options=options)])
    return Scanned(local_file._source, local_file.model)


def _via_reader(target: str, options: Any, model: str = "Echo") -> Scanned:
    reader = MetadataReader(model_config=[_step(model, options=options)], offline=True)
    [record], _ = reader.generate_processed_records_from_directory(str(Path(target).parent))
    return Scanned(record.source, record)


def _via_reader_directory(target: str, options: Any, model: str = "Echo") -> Scanned:
    reader = MetadataReader(model_config=[_step(model, options=options)], offline=True)
    [local_file] = reader.scan_directory(str(Path(target).parent))
    return Scanned(local_file._source, local_file.model)


SCANS = [_via_local_file, _via_reader, _via_reader_directory]


DISTINCT = [
    None,
    True,
    False,
    0,
    1,
    -1,
    2**60,
    10**5000,
    10**5000 + 1,
    0.0,
    -0.0,
    1.0,
    float("inf"),
    float("nan"),
    "",
    "1",
    "true",
    "None",
    "b'x'",
    "\ud800",
    b"",
    b"x",
    bytearray(b"x"),
    (),
    [],
    (1, 2),
    [1, 2],
    [2, 1],
    {1, 2},
    frozenset({1, 2}),
    {},
    {1: "a"},
    {"1": "a"},
    {True: "a"},
    {"true": "a"},
    {None: "a"},
    {"None": "a"},
    {(1, 2): "a"},
    {"(1, 2)": "a"},
    {frozenset({1}): "a"},
    {0: "cat", "other": "dog"},
    {"0": "cat", "other": "dog"},
    {"a": {"b": 1}},
    {"a": [{"b": 1}]},
    {"x": 1},
    re.compile("a+"),
    re.compile("a+", re.IGNORECASE),
    re.compile(b"a+"),
    "a+",
    pathlib.PurePosixPath("a/b"),
    pathlib.PureWindowsPath("a/b"),
    "a/b",
    datetime.date(2026, 1, 2),
    datetime.datetime(2026, 1, 2),
    datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc),
    datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone(datetime.timedelta(0), "Z")),
    datetime.datetime(2026, 1, 2, fold=1),
    datetime.time(12, 30),
    datetime.timedelta(seconds=1),
    "2026-01-02",
    len,
    named_function,
    other_named_function,
    Point,
    Colour,
    Loud,
    f"{__name__}.named_function",
]


def test_values_a_model_could_tell_apart_have_different_fingerprints():
    fingerprints = [fingerprint({"k": value}) for value in DISTINCT]

    assert len(set(fingerprints)) == len(DISTINCT)


@pytest.mark.parametrize(
    "first, second",
    [
        ({"a": 1, "b": {"c": [1, 2], "d": {"x", "y"}}}, {"b": {"d": {"y", "x"}, "c": [1, 2]}, "a": 1}),
        ({1: "a", "1": "b", None: "c"}, {None: "c", "1": "b", 1: "a"}),
        ({"nan": float("nan")}, {"nan": float("nan")}),
        ({"r": re.compile("a+")}, {"r": re.compile("a+")}),
        ({"f": named_function, "c": Point}, {"c": Point, "f": named_function}),
    ],
)
def test_equal_values_have_the_same_fingerprint(first, second):
    assert fingerprint(first) == fingerprint(second)


@pytest.mark.parametrize(
    "value, reason",
    [
        (lambda: 1, "not reachable by its name"),
        (_closure(), "not reachable by its name"),
        (functools.partial(len), "functools.partial"),
        ("abc".upper, "bound to an object"),
        (Watched().__repr__, "builtins.method"),
        (Point(), f"{__name__}.Point"),
        (Pair(), f"{__name__}.Pair"),
        (Colour.RED, f"{__name__}.Colour"),
        (collections.OrderedDict(a=1), "collections.OrderedDict"),
        (collections.defaultdict(list), "collections.defaultdict"),
        (_self_containing_dict(), "contains itself"),
        (_self_containing_list(), "contains itself"),
        (datetime.datetime(2026, 1, 2, tzinfo=Zone()), "time zone"),
        (Watched(), f"{__name__}.Watched"),
        (object(), "builtins.object"),
    ],
)
def test_values_with_no_stable_content_cannot_be_fingerprinted(value, reason):
    with pytest.raises(UnfingerprintableValue) as caught:
        fingerprint({"options": {"k": [value]}})

    assert reason in caught.value.reason
    assert caught.value.where.startswith("['options']['k'][0]")


def test_a_function_defined_in_main_cannot_be_fingerprinted(monkeypatch):
    def script_function() -> int:
        return 1

    script_function.__module__ = "__main__"
    script_function.__qualname__ = "script_function"
    monkeypatch.setattr(sys.modules["__main__"], "script_function", script_function, raising=False)

    with pytest.raises(UnfingerprintableValue, match="__main__"):
        fingerprint(script_function)


@pytest.fixture
def probe(monkeypatch) -> types.SimpleNamespace:
    module = types.ModuleType("fingerprint_probe")
    calls: list[str] = []
    armed: list[bool] = []

    class Strict(type):
        def __getattribute__(cls, name: str) -> Any:
            if armed and name in ("__dict__", "__qualname__", "__module__", "__name__", "__mro__"):
                calls.append(name)
                raise RuntimeError("executed")
            return super().__getattribute__(name)

    class Lying(type):
        def __eq__(cls, other: object) -> bool:
            calls.append("eq")
            return True

        __hash__ = type.__hash__

    class Outer(metaclass=Strict):
        __module__ = "fingerprint_probe"
        __qualname__ = "Outer"

        def method(self) -> None:
            pass

        class Inner:
            __module__ = "fingerprint_probe"
            __qualname__ = "Outer.Inner"

    class Sneaky(metaclass=Lying):
        __module__ = "fingerprint_probe"

        def __init__(self, secret: str) -> None:
            self.secret = secret

        def __repr__(self) -> str:
            calls.append("repr")
            return "Sneaky()"

    module.Outer, module.Sneaky = Outer, Sneaky
    monkeypatch.setitem(sys.modules, "fingerprint_probe", module)
    armed.append(True)
    return types.SimpleNamespace(Outer=Outer, Sneaky=Sneaky, calls=calls)


def test_metaclass_hooks_never_run_and_never_make_a_false_hit(probe):
    fingerprint(probe.Outer.Inner)
    with pytest.raises(UnfingerprintableValue):
        fingerprint(probe.Outer.mro)
    with pytest.raises(UnfingerprintableValue):
        fingerprint({"k": probe.Sneaky("a")})

    assert probe.calls == []


@pytest.mark.parametrize("scan", SCANS)
def test_options_with_metaclass_hooks_scan(target, probe, scan):
    for options in ({"k": probe.Outer.Inner}, {"k": probe.Outer.mro}, {"k": probe.Sneaky("a")}):
        scan(target, options, "Quiet")

    assert scan(target, {"k": probe.Sneaky("b")}, "Quiet").source == "disk"
    assert scan(target, {"k": probe.Outer.Inner}, "Quiet").source == "disk"
    assert scan(target, {"k": probe.Outer.Inner}, "Quiet").source == "cache"


def test_fingerprinting_executes_nothing_in_the_values():
    Watched.calls = []

    with pytest.raises(UnfingerprintableValue):
        fingerprint({"a": Watched()})
    with pytest.raises(UnfingerprintableValue):
        fingerprint({"a": [1, {"b": (Watched(),)}]})
    assert fingerprint(Loud) == fingerprint(Loud)
    assert ModelRunner(pipeline_config=[_step(options={"w": Watched()})]).cache_rules is None

    assert Watched.calls == []


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize(
    "options",
    [
        {"labels": {0: "cat", "other": "dog"}},
        {"k": {None: 1, "a": 2}},
        {"k": {(1, 2): "a"}},
        {"k": 10**5000},
        {"k": "\ud800"},
        {"k": {frozenset({1, "a"}): [b"x", bytearray(b"y"), {1, "a", None}]}},
    ],
)
def test_options_json_cannot_hold_scan_and_cache(target, cache_path, scan, options, caplog):
    caplog.set_level(logging.INFO, logger="dorsal")
    first = scan(target, options, "Quiet")
    second = scan(target, options, "Quiet")

    assert (first.source, second.source) == ("disk", "cache")
    assert all(len(s.record.annotations.__pydantic_extra__["open/generic"]) == 1 for s in (first, second))
    assert len(_rows(cache_path)) == 1


def _shared(depth: int) -> list:
    value: list = [1]
    for _ in range(depth):
        value = [value, value]
    return value


@pytest.mark.parametrize("scan", SCANS)
def test_options_that_share_their_parts_scan_and_cache_quickly(target, scan, caplog):
    caplog.set_level(logging.INFO, logger="dorsal")
    assert fingerprint(_shared(60)) != fingerprint(_shared(59))
    assert scan(target, {"k": _shared(60)}, "Quiet").source == "disk"
    assert scan(target, {"k": _shared(60)}, "Quiet").source == "cache"


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize(
    "options",
    [
        {"k": _self_containing_dict()},
        {"k": _self_containing_list()},
        {"k": _nested(5000)},
        {"k": lambda: 1},
        {"k": Point()},
        {"k": Watched()},
        {"k": {10**5000: lambda: 1}},
        {"k": {SECRET: lambda: 1}},
    ],
)
def test_options_that_cannot_be_fingerprinted_scan_without_reusing_the_cache(target, cache_path, scan, options, caplog):
    caplog.set_level(logging.DEBUG, logger="dorsal")

    assert LocalFile(target, model_runner_pipeline=[_step("Quiet", options=options)], use_cache=False)

    assert scan(target, options, "Quiet").source == "disk"
    assert scan(target, options, "Quiet").source == "disk"
    assert _rows(cache_path) == [(os.path.abspath(target), None)]
    skipped = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Not reusing cached records")]
    assert skipped and not any(SECRET in message for message in skipped)


def test_an_uncacheable_run_does_not_read_a_row_made_before(target, cache_path):
    options: dict[str, Any] = {"k": [1]}
    assert _via_local_file(target, options).source == "disk"
    options["k"].append(options)

    local_file = LocalFile(target, model_runner_pipeline=[_step(options=options)])

    assert local_file._source == "disk"
    assert _rows(cache_path) == [(os.path.abspath(target), None)]


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize(
    "first, second",
    [
        ({"k": {1: "a"}}, {"k": {"1": "a"}}),
        ({"k": {True: "a"}}, {"k": {"true": "a"}}),
        ({"k": (1, 2)}, {"k": [1, 2]}),
        ({"k": {"x": 1}}, {"k": Point()}),
        ({"k": 1}, {"k": True}),
        ({"k": 0.0}, {"k": -0.0}),
        ({"k": named_function}, {"k": other_named_function}),
    ],
)
def test_a_record_cached_with_some_options_is_not_served_for_others(target, scan, first, second):
    assert scan(target, first).source == "disk"
    assert scan(target, first).source == "cache"

    changed = scan(target, second)

    assert changed.source == "disk"
    assert _seen(changed) == repr(second)


@pytest.mark.parametrize("scan", SCANS)
def test_two_lambdas_never_share_a_cached_record(target, scan, cache_path):
    first = scan(target, {"k": lambda: 1})
    second = scan(target, {"k": lambda: 2})

    assert first.source == second.source == "disk"
    assert _rows(cache_path) == [(os.path.abspath(target), None)]


@pytest.mark.parametrize("scan", [_via_local_file, _via_reader])
def test_a_record_cached_with_some_base_model_options_is_not_served_for_others(target, scan):
    def pipeline(value: Any) -> list[dict[str, Any]]:
        return [
            {
                "annotation_model": ["dorsal.file.annotation_models", "FileCoreAnnotationModel"],
                "validation_model": ["dorsal.file.validators.base", "FileCoreValidationModelStrict"],
                "schema_id": "file/base",
                "options": {"calculate_similarity_hash": value},
            },
            _step(options={}),
        ]

    def run(value: Any) -> str | None:
        if scan is _via_local_file:
            return LocalFile(target, model_runner_pipeline=pipeline(value))._source
        reader = MetadataReader(model_config=pipeline(value), offline=True)
        [record], _ = reader.generate_processed_records_from_directory(str(Path(target).parent))
        return record.source

    assert run(True) == "disk"
    assert run(True) == "cache"
    assert run(1) == "disk"
    assert run(lambda: True) == "disk"
    assert run(1) == "disk"
    assert run(1) == "cache"


def test_the_cache_holds_a_hash_of_the_options_never_their_values(target, cache_path, caplog):
    caplog.set_level(logging.DEBUG, logger="dorsal")
    options = {"token": SECRET, "nested": {SECRET: [SECRET.encode()]}}

    assert LocalFile(target, model_runner_pipeline=[_step("Quiet", options=options)])._source == "disk"
    [(_, rules)] = _rows(cache_path)
    assert re.fullmatch(r"[0-9a-f]{64}", json.loads(rules)["pipeline"])
    assert SECRET.encode() not in cache_path.read_bytes()

    LocalFile(target, model_runner_pipeline=[_step("Quiet", options={**options, "fn": lambda: SECRET})])

    assert _rows(cache_path) == [(os.path.abspath(target), None)]
    assert SECRET.encode() not in cache_path.read_bytes()
    [skipped] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Not reusing cached records")]
    assert SECRET not in skipped


def _in_a_new_process(code: str, hash_seed: int, home: Path, cwd: Path) -> str:
    env = {**os.environ, "PYTHONHASHSEED": str(hash_seed), "HOME": str(home), "USERPROFILE": str(home)}
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).parent), env.get("PYTHONPATH", "")])
    done = subprocess.run([sys.executable, "-c", code], env=env, cwd=cwd, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return done.stdout.strip().splitlines()[-1]


def test_equal_options_have_the_same_rules_in_every_process(tmp_path):
    code = (
        "import sys\n"
        "from dorsal.file.model_runner import ModelRunner\n"
        f"import {__name__} as tests\n"
        "keys = ['b', 'a', 'c', 1, None, (1, 2)]\n"
        "if sys.flags.hash_randomization and hash('x') % 2: keys.reverse()\n"
        "options = {str(k): {k: set(map(str, range(20))) for k in keys} for k in keys}\n"
        "options['frozen'] = frozenset({'x', 'y', 'z', 1, 2.5})\n"
        "options['fn'] = tests.named_function\n"
        "print(ModelRunner([tests._step(options=options)]).cache_rules)\n"
    )

    outputs = {_in_a_new_process(code, seed, tmp_path, tmp_path) for seed in (1, 2, 3, 4)}

    [rules] = outputs
    assert rules != "None"


DORSAL_TOML = f"""
[[model_pipeline]]
annotation_model = ["{__name__}", "Quiet"]
validation_model = ["dorsal.file.validators.open_schema", "generic_validator"]
schema_id = "generic"
options = {{ labels = {{ b = "dog", a = "cat" }}, sizes = [3, 1.5, "x"], since = 2026-01-02T03:04:05Z, day = 2026-01-02, at = 03:04:05, nested = {{ deep = [{{ x = 1 }}, {{ y = [true, false] }}] }} }}
dependencies = [{{ type = "media_type", include = ["text", "audio", "image"] }}, {{ type = "extension", extensions = ["txt", "md", "pdf"] }}]
"""


def test_a_dorsal_toml_pipeline_with_options_hits_the_cache_across_processes(tmp_path, target):
    project = tmp_path / "project"
    project.mkdir()
    (project / "dorsal.toml").write_text(DORSAL_TOML, encoding="utf-8")
    rules = (
        "from dorsal.file.model_runner import ModelRunner\n"
        "runner = ModelRunner('default')\n"
        "assert runner.pipeline and runner.pipeline[-1].options['labels'] == {'b': 'dog', 'a': 'cat'}\n"
        "print(runner.cache_rules)\n"
    )
    scan = f"from dorsal.file.dorsal_file import LocalFile\nprint(LocalFile({target!r})._source)\n"

    assert len({_in_a_new_process(rules, seed, tmp_path, project) for seed in (1, 2, 3, 4)}) == 1
    assert [_in_a_new_process(scan, seed, tmp_path, project) for seed in (1, 2)] == ["disk", "cache"]


class BadEmbedding(AnnotationModel):
    id = "acme/embedding"
    version = "1.0"

    def main(self):
        return {"model": "m", "vector": [0.5, 2**60]}


def _unversioned(name: str) -> JsonSchemaValidator:
    schema = dict(oatschema.get_schema(name, "0.8.0"))
    schema.pop("x-version", None)
    schema.pop("version", None)
    return JsonSchemaValidator(schema)


UNVERSIONED_VALIDATOR = _unversioned("embedding")


def test_a_custom_validator_with_no_version_and_no_pin_leaves_its_record_unchecked_and_unpushable(target):
    step = {
        "annotation_model": {"module": __name__, "name": "BadEmbedding"},
        "validation_model": {"module": __name__, "name": "UNVERSIONED_VALIDATOR"},
        "schema_id": "embedding",
    }

    for mode in ("drop", "raise"):
        local_file = LocalFile(target, model_runner_pipeline=[step], use_cache=False, on_bad_number=mode)

        [annotation] = local_file.model.annotations.__pydantic_extra__["open/embedding"]
        assert annotation.schema_version is None
        assert annotation.record.vector == [0.5, 2**60]
        assert local_file.number_changes == []
        with pytest.raises(UnversionedAnnotationError):
            check_record_schema_versions([local_file.model])
