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
import math
import os
import re
import uuid
import warnings
from datetime import datetime
from decimal import Decimal
from typing import Any

import oatschema
import pytest
from pydantic import BaseModel, ConfigDict, Field
from typer.testing import CliRunner

from dorsal.client import DorsalClient
from dorsal.common import constants
from dorsal.common.exceptions import RejectedAnnotationError
from dorsal.common.model import AnnotationModel
from dorsal.common.validators.json_schema import JsonSchemaValidator
from dorsal.file.collection.local import LocalFileCollection
from dorsal.file.dorsal_file import LocalFile
from dorsal.file.file_annotator import FILE_ANNOTATOR
from dorsal.file.helpers import build_location_record
from dorsal.file.index.extractors import registry
from dorsal.file.index.dorsal_index import DorsalIndex
from dorsal.file.integrity import check_record_schema_versions
from dorsal.file.metadata_reader import MetadataReader
from dorsal.file.model_runner import ModelRunner
from dorsal.file.sharding import build_annotation_or_annotationgroup, reassemble_record
from dorsal.file.validators.file_record import (
    Annotation,
    AnnotationGroup,
    FileRecordStrict,
    GenericFileAnnotation,
    annotation_record_payload,
)

BASE_URL = "https://api.example.com"
HUB_OK = {"total": 1, "success": 1, "error": 0, "unauthorized": 0, "results": []}
SOURCE = {"type": "Model", "id": "acme/hand", "version": "1.0", "execution_id": "23456781-1234-5678-1234-567812345678"}
POINT = {"type": "Point", "coordinates": [1.0, 2.0]}
GEO = {
    "properties": {"type": "Feature", "geometry": POINT, "properties": None},
    "geometry": {"type": "Feature", "geometry": None, "properties": {"name": "x"}},
    "both": {"type": "Feature", "geometry": None, "properties": None},
}
VERSIONS = ["0.8.0", "0.9.0"]
PLACES_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "where": {"anyOf": [{"type": "null"}, {"type": "string", "maxLength": 64}]},
        "count": {"type": "integer"},
        "notes": {"type": "object"},
    },
    "required": ["where", "count"],
}
PLACES_RECORD = {"where": None, "count": 1, "notes": {"seen": None}}
PLACES_VALIDATOR = JsonSchemaValidator(PLACES_SCHEMA)

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


class Output(AnnotationModel):
    id = "acme/output"
    version = "1.0"
    output: Any = None

    def main(self):
        return copy.deepcopy(Output.output)


class GeoPydantic(BaseModel):
    type: str
    geometry: dict[str, Any] | None = None
    properties: dict[str, Any] | None = None


class PlainRecord(BaseModel):
    model_config = ConfigDict(extra="allow")


def _step(schema_id: str = "geolocation", **extra: Any) -> dict[str, Any]:
    return {
        "annotation_model": {"module": __name__, "name": "Output"},
        "validation_model": {
            "module": "dorsal.file.validators.open_schema",
            "name": f"{schema_id.replace('-', '_')}_validator",
        },
        "schema_id": schema_id,
        **extra,
    }


def _places_step() -> dict[str, Any]:
    return {
        "annotation_model": {"module": __name__, "name": "Output"},
        "validation_model": {"module": __name__, "name": "PLACES_VALIDATOR"},
        "schema_id": "acme/places",
    }


@pytest.fixture
def data_dir(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    (directory / "a.txt").write_text("a")
    (directory / "b.txt").write_text("b")
    return directory


@pytest.fixture
def target(data_dir):
    return str(data_dir / "a.txt")


@pytest.fixture
def client() -> DorsalClient:
    return DorsalClient(api_key="x" * 40, base_url=BASE_URL)


@pytest.fixture
def hub(requests_mock):
    requests_mock.post(f"{BASE_URL}/v1/files/private", json=HUB_OK, status_code=201)
    requests_mock.post(f"{BASE_URL}/v1/files/public", json=HUB_OK, status_code=201)
    requests_mock.post(
        re.compile(f"{BASE_URL}/v1/files/[0-9a-f]+/.*"),
        json={"total": 1, "success": 1, "error": 0, "dataset_id": "open/geolocation", "results": []},
        status_code=201,
    )
    return requests_mock


@pytest.fixture
def output():
    def set_output(value: Any) -> None:
        Output.output = value

    yield set_output
    Output.output = None


def _held(local_file: LocalFile, dataset: str = "open/geolocation") -> list[dict[str, Any]]:
    return [item.record.model_dump() for item in local_file.model.annotations.__pydantic_extra__[dataset]]


def _batch_records(hub, dataset: str = "open/geolocation") -> list[dict[str, Any]]:
    return [
        item["record"]
        for request in hub.request_history
        if request.path.endswith(("/files/private", "/files/public"))
        for record in request.json()
        for item in record["annotations"].get(dataset, [])
    ]


def _heavy(mocker) -> None:
    mocker.patch.object(constants, "API_MAX_RECORD_SIZE_BYTES", 10)
    mocker.patch.object(constants, "API_RECORD_HEADROOM_BYTES", 0)


def _cli(*args: str):
    from dorsal.cli import app

    with warnings.catch_warnings():
        return CliRunner().invoke(app, list(args))


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("case", list(GEO))
def test_a_scanned_geolocation_record_keeps_its_nulls_through_every_step(target, tmp_path, output, case, version):
    record = GEO[case]
    assert oatschema.is_valid(record, "geolocation", version)
    output(record)
    pipeline = [_step(schema_version=version)]

    scanned = LocalFile(target, model_runner_pipeline=pipeline)
    assert scanned._source == "disk"
    assert _held(scanned) == [record]
    assert scanned.model.annotations.__pydantic_extra__["open/geolocation"][0].schema_version == version

    assert scanned.to_dict()["annotations"]["open/geolocation"][0]["record"] == record
    assert scanned.to_dict(mode="json")["annotations"]["open/geolocation"][0]["record"] == record
    assert json.loads(scanned.to_json())["annotations"]["open/geolocation"][0]["record"] == record
    assert json.loads(scanned.model_dump_json(exclude_none=True))["annotations"]["open/geolocation"][0]["record"] == (
        record
    )

    saved = tmp_path / "saved.json"
    scanned.save(saved)
    assert json.loads(saved.read_text())["annotations"]["open/geolocation"][0]["record"] == record
    loaded = LocalFile.from_json(saved)
    assert _held(loaded) == [record]
    assert loaded.to_dict() == scanned.to_dict()

    cached = LocalFile(target, model_runner_pipeline=pipeline)
    assert cached._source == "cache"
    assert _held(cached) == [record]
    assert cached.to_dict()["annotations"] == scanned.to_dict()["annotations"]


@pytest.mark.parametrize("case", list(GEO))
@pytest.mark.parametrize("source", ["disk", "cache", "from_json"])
def test_push_sends_the_geolocation_record_it_validated(target, tmp_path, client, hub, output, case, source):
    record = GEO[case]
    output(record)
    pipeline = [_step(schema_version="0.8.0")]
    local_file = LocalFile(target, client=client, model_runner_pipeline=pipeline)
    if source == "cache":
        local_file = LocalFile(target, client=client, model_runner_pipeline=pipeline)
        assert local_file._source == "cache"
    elif source == "from_json":
        local_file.save(tmp_path / "saved.json")
        local_file = LocalFile.from_json(tmp_path / "saved.json")
        local_file._client = client

    local_file.push()

    assert _batch_records(hub) == [record]
    assert oatschema.is_valid(_batch_records(hub)[0], "geolocation", "0.8.0")


@pytest.mark.parametrize("case", list(GEO))
def test_a_heavy_push_sends_the_geolocation_record_it_validated(target, client, hub, mocker, output, case):
    output(GEO[case])
    local_file = LocalFile(target, client=client, model_runner_pipeline=[_step(schema_version="0.8.0")])
    _heavy(mocker)

    local_file.push()

    [lite, appended] = hub.request_history
    assert "open/geolocation" not in lite.json()[0]["annotations"]
    assert appended.json()["record"] == GEO[case]


def test_index_directory_sends_the_geolocation_records_it_validated(data_dir, client, hub, output):
    output(GEO["both"])
    pipeline = [_step(schema_version="0.9.0")]
    MetadataReader(model_config=pipeline, client=client).scan_directory(str(data_dir))

    MetadataReader(model_config=pipeline, client=client).index_directory(str(data_dir))

    assert _batch_records(hub) == [GEO["both"], GEO["both"]]


def test_reader_index_file_sends_the_geolocation_record_it_validated(target, client, hub, output):
    output(GEO["properties"])

    MetadataReader(model_config=[_step(schema_version="0.8.0")], client=client).index_file(target)

    assert _batch_records(hub) == [GEO["properties"]]


def test_a_collection_keeps_and_pushes_the_geolocation_record(data_dir, client, hub, output, tmp_path):
    output(GEO["geometry"])
    collection = LocalFileCollection(
        str(data_dir), client=client, model_runner_pipeline=[_step(schema_version="0.8.0")], use_cache=False
    )

    results = collection.to_dict()["results"]
    assert [result["annotations"]["open/geolocation"][0]["record"] for result in results] == [GEO["geometry"]] * 2
    exported = json.loads(collection.to_json())
    assert [r["annotations"]["open/geolocation"][0]["record"] for r in exported["results"]] == [GEO["geometry"]] * 2

    collection.push()

    assert _batch_records(hub) == [GEO["geometry"]] * 2


def test_cli_scan_json_shows_the_geolocation_record(data_dir, mocker, output):
    output(GEO["both"])
    mocker.patch(
        "dorsal.common.config.load_config",
        return_value=({"model_pipeline": [_step(schema_version="0.8.0")]}, data_dir),
    )

    result = _cli("scan", str(data_dir / "a.txt"), "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["annotations"]["open/geolocation"][0]["record"] == GEO["both"]


def test_a_non_oats_record_keeps_its_top_level_null_through_every_step(target, tmp_path, client, hub, output):
    output(PLACES_RECORD)
    pipeline = [_places_step()]

    scanned = LocalFile(target, client=client, model_runner_pipeline=pipeline)
    assert _held(scanned, "acme/places") == [PLACES_RECORD]
    assert scanned.to_dict()["annotations"]["acme/places"][0]["record"] == PLACES_RECORD
    scanned.save(tmp_path / "saved.json")
    assert _held(LocalFile.from_json(tmp_path / "saved.json"), "acme/places") == [PLACES_RECORD]
    cached = LocalFile(target, client=client, model_runner_pipeline=pipeline)
    assert cached._source == "cache"
    assert _held(cached, "acme/places") == [PLACES_RECORD]

    cached.push()

    assert _batch_records(hub, "acme/places") == [PLACES_RECORD]


def test_a_manual_non_oats_record_keeps_its_top_level_null(target):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False, offline=True)

    local_file.add_annotation("acme/places", dict(PLACES_RECORD))

    assert _held(local_file, "acme/places") == [PLACES_RECORD]
    assert local_file.to_dict()["annotations"]["acme/places"][0]["record"] == PLACES_RECORD


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("case", list(GEO))
def test_a_manual_geolocation_record_keeps_its_nulls_and_pushes(target, client, hub, case, version):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)

    local_file.add_annotation("geolocation", copy.deepcopy(GEO[case]), source="me", schema_version=version)
    local_file.push()

    assert _held(local_file) == [GEO[case]]
    assert _batch_records(hub) == [GEO[case]]


def test_add_location_without_properties_builds_an_empty_properties_object(target, tmp_path, client, hub):
    assert build_location_record(longitude=1.0, latitude=2.0) == {
        "type": "Feature",
        "geometry": POINT,
        "properties": {},
    }
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_location(longitude=1.0, latitude=2.0, schema_version="0.8.0")
    local_file.save(tmp_path / "saved.json")
    loaded = LocalFile.from_json(tmp_path / "saved.json")
    loaded._client = client

    local_file.push()
    loaded.push()

    expected = {"type": "Feature", "geometry": POINT, "properties": {}}
    assert _batch_records(hub) == [expected, expected]
    assert oatschema.is_valid(expected, "geolocation", "0.8.0")


def test_a_cache_row_made_before_records_kept_their_nulls_is_not_served(target, output):
    output(GEO["properties"])
    pipeline = [_step(schema_version="0.8.0")]
    made = LocalFile(target, model_runner_pipeline=pipeline)
    stripped = json.loads(made.model.model_dump_json(by_alias=True))
    del stripped["annotations"]["open/geolocation"][0]["record"]["properties"]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(constants, "CACHE_RULES_VERSION", 2)
        DorsalIndex().upsert_record(
            path=target,
            modified_time=os.path.getmtime(target),
            record=FileRecordStrict.model_validate(stripped),
            on_bad_number="drop",
            rules=ModelRunner(pipeline_config=pipeline).cache_rules,
        )
        assert LocalFile(target, model_runner_pipeline=pipeline)._source == "cache"

    rescanned = LocalFile(target, model_runner_pipeline=pipeline)

    assert rescanned._source == "disk"
    assert _held(rescanned) == [GEO["properties"]]


def _capture_checked(mocker) -> list[dict[str, Any]]:
    checked: list[dict[str, Any]] = []
    real = oatschema.check_numbers

    def capture(record, *args, **kwargs):
        checked.append(json.loads(json.dumps(record)))
        return real(record, *args, **kwargs)

    mocker.patch.object(oatschema, "check_numbers", side_effect=capture)
    return checked


def _with_a_tuple(local_file: LocalFile) -> None:
    record = local_file.get_annotations("geolocation")[0].record
    record.geometry = {"type": "Point", "coordinates": (1.0, 2.0)}


def test_the_push_check_checks_exactly_what_a_push_sends(target, client, hub, mocker):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", dict(GEO["properties"]), source="me", schema_version="0.8.0")
    _with_a_tuple(local_file)
    checked = _capture_checked(mocker)

    local_file.push()

    assert checked == _batch_records(hub) == [GEO["properties"]]


def test_the_push_check_checks_exactly_what_a_heavy_push_sends(target, client, hub, mocker):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", dict(GEO["properties"]), source="me", schema_version="0.8.0")
    _with_a_tuple(local_file)
    checked = _capture_checked(mocker)
    _heavy(mocker)

    local_file.push()

    assert checked == [hub.request_history[1].json()["record"]] == [GEO["properties"]]


def _sharded_group() -> AnnotationGroup:
    blocks = [{"text": "word " * 800, "block_type": "text"} for _ in range(600)]
    group = build_annotation_or_annotationgroup(
        schema_id="document-extraction",
        record_data={"blocks": blocks, "producer": "x", "unit": "pt"},
        source=SOURCE,
        schema_version="0.8.0",
    )
    assert isinstance(group, AnnotationGroup)
    last = group.annotations[-1].record
    last.blocks[-1]["polygon"] = ({"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1})
    return group


def _sent_group(body: dict[str, Any]) -> dict[str, Any]:
    _, record = reassemble_record(AnnotationGroup.model_validate(body))
    return record


@pytest.mark.parametrize("heavy", [False, True], ids=["batch", "heavy"])
def test_the_push_check_checks_exactly_what_a_sharded_push_sends(target, client, hub, mocker, heavy):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.model.annotations.__pydantic_extra__["open/document-extraction"] = [_sharded_group()]
    checked = _capture_checked(mocker)
    if heavy:
        _heavy(mocker)

    local_file.push()

    if heavy:
        sent_body = hub.request_history[1].json()
    else:
        sent_body = hub.request_history[0].json()[0]["annotations"]["open/document-extraction"][0]
    assert len(sent_body["annotations"]) > 1
    assert checked == [_sent_group(sent_body)]
    assert len(checked[0]["blocks"]) == 600
    assert checked[0]["blocks"][-1]["polygon"] == [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 1, "y": 1}]


def test_index_directory_checks_exactly_what_it_sends(data_dir, client, hub, mocker, output):
    output(GEO["both"])
    pipeline = [_step(schema_version="0.8.0")]
    MetadataReader(model_config=pipeline, client=client).scan_directory(str(data_dir))
    checked = _capture_checked(mocker)

    MetadataReader(model_config=pipeline, client=client).index_directory(str(data_dir))

    assert checked == _batch_records(hub) == [GEO["both"], GEO["both"]]


def test_the_client_checks_exactly_what_it_sends(client, hub, mocker):
    annotation = Annotation(
        record={"type": "Feature", "geometry": {"type": "Point", "coordinates": (1.0, 2.0)}, "properties": None},
        source=SOURCE,
        schema_id="open/geolocation",
        schema_version="0.8.0",
    )
    checked = _capture_checked(mocker)

    client.add_file_annotation(file_hash="a" * 64, schema_id="geolocation", annotation=annotation)

    assert checked == [hub.request_history[0].json()["record"]] == [GEO["properties"]]


def test_the_check_still_refuses_a_number_json_cannot_carry(target, client, hub):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", dict(GEO["geometry"]), source="me", schema_version="0.8.0")
    local_file.get_annotations("geolocation")[0].record.properties["x"] = math.inf

    with pytest.raises(RejectedAnnotationError) as err:
        local_file.push()

    assert err.value.problems[0]["reason"] == "… is not a finite number"
    assert hub.request_history == []


def test_a_converted_record_keeps_its_nulls(target):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", dict(GEO["properties"]), source="me", schema_version="0.8.0")
    local_file.get_annotations("geolocation")[0].record.geometry = {"type": "Point", "coordinates": [-0.0, 2.0]}

    [sent] = check_record_schema_versions([local_file.model])

    [annotation] = sent.annotations.__pydantic_extra__["open/geolocation"]
    assert annotation_record_payload(annotation.record) == {
        "type": "Feature",
        "geometry": POINT | {"coordinates": [0.0, 2.0]},
        "properties": None,
    }


RECORDS_WITHOUT_TOP_LEVEL_NULLS = [
    {"data": {"a": None, "b": [None, 1]}, "description": "d"},
    {"labels": [{"label": "cat", "score": 0.5, "attributes": {"x": None}}], "vocabulary": ["cat"]},
    {"model": "m", "response_data": "é ✓", "attributes": {}},
    {"points": [{"value": None, "timestamp": "2026-01-01T00:00:00Z"}]},
    {},
]


@pytest.mark.parametrize("record", RECORDS_WITHOUT_TOP_LEVEL_NULLS)
@pytest.mark.parametrize("mode", ["python", "json"])
def test_a_record_without_a_top_level_null_dumps_as_before(record, mode):
    kept, plain = GenericFileAnnotation(**record), PlainRecord(**record)

    for kwargs in ({}, {"exclude_none": True}, {"exclude_none": True, "by_alias": True}):
        assert kept.model_dump(mode=mode, **kwargs) == plain.model_dump(mode=mode, **kwargs)
        assert kept.model_dump_json(**kwargs) == plain.model_dump_json(**kwargs)


def test_a_record_keeps_its_key_order_and_honours_include_and_exclude():
    record = GenericFileAnnotation(a=None, b=1, c=None, d={"e": None})

    assert list(record.model_dump(exclude_none=True)) == ["a", "b", "c", "d"]
    assert record.model_dump_json(exclude_none=True) == '{"a":null,"b":1,"c":null,"d":{"e":null}}'
    assert record.model_dump(exclude_none=True, exclude={"a"}) == {"b": 1, "c": None, "d": {"e": None}}
    assert record.model_dump(exclude_none=True, exclude={"a": True}) == {"b": 1, "c": None, "d": {"e": None}}
    assert record.model_dump(exclude_none=True, exclude={"a": ...}) == {"b": 1, "c": None, "d": {"e": None}}
    assert record.model_dump(exclude_none=True, include={"c", "b"}) == {"b": 1, "c": None}


def test_envelopes_still_leave_out_their_unset_fields():
    annotation = Annotation(record=GEO["both"], source=SOURCE, schema_id="open/geolocation")

    dumped = annotation.model_dump(mode="json", exclude_none=True)

    assert dumped == {"record": GEO["both"], "source": SOURCE, "schema_id": "open/geolocation"}


def test_core_records_still_leave_out_their_unset_fields(target):
    local_file = LocalFile(target, model_runner_pipeline=[], use_cache=False)
    base = local_file.model.annotations.file_base.record
    unset = [name for name, value in base if value is None]
    assert unset

    dumped = local_file.to_dict()["annotations"]["file/base"]["record"]

    assert not set(unset) & set(dumped)


def test_a_pydantic_validator_record_still_leaves_out_its_unset_fields(target, output):
    output(GEO["properties"])
    step = {
        "annotation_model": {"module": __name__, "name": "Output"},
        "validation_model": {"module": __name__, "name": "GeoPydantic"},
        "schema_id": "acme/geo",
    }

    local_file = LocalFile(target, model_runner_pipeline=[step], use_cache=False)

    assert _held(local_file, "acme/geo") == [{"type": "Feature", "geometry": POINT}]


def test_exclude_none_false_still_keeps_every_null(target, output):
    output(GEO["both"])
    local_file = LocalFile(target, model_runner_pipeline=[_step(schema_version="0.8.0")], use_cache=False)

    dumped = local_file.to_dict(exclude_none=False)

    assert dumped["annotations"]["open/geolocation"][0]["record"] == GEO["both"]
    assert dumped["annotations"]["open/geolocation"][0]["private"] is None


def test_the_payload_is_what_a_record_serializes_to_in_a_file_record(target, output):
    output(GEO["both"])
    local_file = LocalFile(target, model_runner_pipeline=[_step(schema_version="0.8.0")], use_cache=False)
    [annotation] = local_file.model.annotations.__pydantic_extra__["open/geolocation"]

    whole = local_file.model.model_dump(mode="json", by_alias=True, exclude_none=True)

    assert whole["annotations"]["open/geolocation"][0]["record"] == annotation_record_payload(annotation.record)


def test_a_dumped_record_shares_nothing_with_the_record():
    record = GenericFileAnnotation(data={"a": [1, {"b": None}]}, where=None)

    dumped = record.model_dump(exclude_none=True)
    dumped["data"]["a"][1]["b"] = 2
    dumped["where"] = 3

    assert record.model_dump() == {"data": {"a": [1, {"b": None}]}, "where": None}


def test_a_manual_dict_checked_by_a_pydantic_validator_still_leaves_out_its_nulls():
    [annotation], _ = FILE_ANNOTATOR.make_checked_manual_annotation(
        annotation=dict(GEO["properties"]),
        schema_id="acme/geo",
        source_id="me",
        validator=GeoPydantic,
        private=None,
    )

    assert annotation.record.model_dump() == {"type": "Feature", "geometry": POINT}


def test_the_local_index_reads_a_record_with_top_level_nulls(target, output):
    for schema_id in ("dorsal/arxiv", "open/classification", "open/ranking", "open/regression"):
        registry.extract(schema_id, {"authors": None, "categories": None, "labels": None, "results": None})
    output(GEO["both"])

    local_file = LocalFile(target, model_runner_pipeline=[_step(schema_version="0.8.0")])

    assert _held(local_file) == [GEO["both"]]


def test_the_api_keeps_record_nulls_with_model_dump_exclude_none(target, output, mocker):
    from dorsal.api.file import search_user_files
    from dorsal.common.validators import Pagination
    from dorsal.file.validators.file_record import FileSearchResponse

    output(GEO["both"])
    local_file = LocalFile(target, model_runner_pipeline=[_step(schema_version="0.8.0")], use_cache=False)
    result = json.loads(local_file.model.model_dump_json(by_alias=True))
    result["date_created"] = result["date_modified"] = "2026-01-01T00:00:00Z"
    pages = Pagination(
        current_page=1,
        record_count=1,
        page_count=1,
        per_page=25,
        has_next=False,
        has_prev=False,
        start_index=1,
        end_index=1,
    )
    response = FileSearchResponse(results=[result], errors=[], pagination=pages, api_version="1")
    mocker.patch.object(DorsalClient, "search_files", return_value=response)

    found = search_user_files("x", api_key="x" * 40, mode="dict", model_dump_exclude_none=True)

    assert found["results"][0]["annotations"]["open/geolocation"][0]["record"] == GEO["both"]
    assert "private" not in found["results"][0]["annotations"]["open/geolocation"][0]


def test_run_model_and_export_record_give_the_record_with_its_nulls(target, output):
    from dorsal.api.adapters import export_record
    from dorsal.file.model_runner import run_model

    output(GEO["both"])

    [result] = run_model(Output, target, schema_id="geolocation", schema_version="0.8.0")

    assert result.records == [GEO["both"]]
    assert result.model_dump(exclude_none=True)["records"] == [GEO["both"]]
    exported = export_record(GenericFileAnnotation(**GEO["both"]), "geolocation", "json", schema_version="0.8.0")
    assert json.loads(exported) == GEO["both"]


EDITABLE = {"type": "Feature", "geometry": POINT, "properties": {"name": "x"}}
NUMPY_SENT = {"int64": 3, "float32": 1.5}
NOT_JSON = {"decimal": Decimal("1.5"), "datetime": datetime(2020, 1, 1), "uuid": uuid.UUID(int=1)}
NOT_FINITE = {"nan": math.nan, "inf": math.inf, "-inf": -math.inf}
REFUSED = {
    **{kind: "no exact JSON form" for kind in NOT_JSON},
    **{kind: "is not a finite number" for kind in NOT_FINITE},
}
VALUE_KINDS = [*NUMPY_SENT, *REFUSED]


def _value(kind: str) -> Any:
    if kind in NOT_JSON:
        return NOT_JSON[kind]
    if kind in NOT_FINITE:
        return NOT_FINITE[kind]
    np = pytest.importorskip("numpy")
    return {"int64": np.int64(3), "float32": np.float32(1.5)}[kind]


def _edit_geolocation(record: FileRecordStrict, value: Any) -> None:
    for annotation in record.annotations.__pydantic_extra__["open/geolocation"]:
        annotation.record.properties["x"] = value


def _pushes_as_main_did(kind: str, push, sent, hub) -> None:
    if kind in NUMPY_SENT:
        push()
        values = sent()
        assert values and all(value == NUMPY_SENT[kind] for value in values)
        assert all(type(value) is type(NUMPY_SENT[kind]) for value in values)
        return
    with pytest.raises(RejectedAnnotationError) as err:
        push()
    assert all(REFUSED[kind] in problem["reason"] for problem in err.value.problems)
    assert hub.request_history == []


def _sent_x(hub) -> list[Any]:
    return [record["properties"]["x"] for record in _batch_records(hub)]


def _edited_local_file(target, client, kind: str) -> LocalFile:
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", copy.deepcopy(EDITABLE), source="me", schema_version="0.8.0")
    _edit_geolocation(local_file.model, _value(kind))
    return local_file


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_a_push_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(target, client, hub, kind):
    local_file = _edited_local_file(target, client, kind)

    _pushes_as_main_did(kind, local_file.push, lambda: _sent_x(hub), hub)


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_a_heavy_push_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(
    target, client, hub, mocker, kind
):
    local_file = _edited_local_file(target, client, kind)
    _heavy(mocker)

    def sent() -> list[Any]:
        return [
            request.json()["record"]["properties"]["x"]
            for request in hub.request_history
            if request.path.endswith("/open/geolocation")
        ]

    _pushes_as_main_did(kind, local_file.push, sent, hub)


@pytest.mark.parametrize("heavy", [False, True], ids=["batch", "heavy"])
@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_a_sharded_push_refuses_numpy_values_and_values_json_has_no_exact_form_for(
    target, client, hub, mocker, kind, heavy
):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    group = _sharded_group()
    group.annotations[-1].record.blocks[-1]["attributes"] = {"x": _value(kind)}
    local_file.model.annotations.__pydantic_extra__["open/document-extraction"] = [group]
    if heavy:
        _heavy(mocker)

    def sent() -> list[Any]:
        bodies = [
            request.json() for request in hub.request_history if request.path.endswith("/open/document-extraction")
        ] + [
            record["annotations"]["open/document-extraction"][0]
            for request in hub.request_history
            if request.path.endswith("/files/private")
            for record in request.json()
            if "open/document-extraction" in record["annotations"]
        ]
        return [_sent_group(body)["blocks"][-1]["attributes"]["x"] for body in bodies]

    if kind in REFUSED:
        _pushes_as_main_did(kind, local_file.push, sent, hub)
        return
    with pytest.raises(RejectedAnnotationError) as err:
        local_file.push()
    assert f"Unable to serialize unknown type: <class 'numpy.{kind}'>" in err.value.problems[0]["reason"]
    assert hub.request_history == []


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_the_client_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(client, hub, kind):
    annotation = Annotation(
        record=copy.deepcopy(EDITABLE), source=SOURCE, schema_id="open/geolocation", schema_version="0.8.0"
    )
    annotation.record.properties["x"] = _value(kind)

    def push() -> None:
        client.add_file_annotation(file_hash="a" * 64, schema_id="geolocation", annotation=annotation)

    _pushes_as_main_did(
        kind, push, lambda: [request.json()["record"]["properties"]["x"] for request in hub.request_history], hub
    )


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_the_client_batch_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(
    target, client, hub, kind
):
    local_file = _edited_local_file(target, client, kind)

    def push() -> None:
        client.index_private_file_records(file_records=[local_file.model])

    _pushes_as_main_did(kind, push, lambda: _sent_x(hub), hub)


def _edited_before_the_check(mocker, value: Any) -> None:
    from dorsal.client import dorsal_client
    from dorsal.file import integrity

    real = integrity.check_record_schema_versions
    edited = False

    def edit_then_check(records, *args, **kwargs):
        nonlocal edited
        if not edited:
            records = list(records)
            for record in records:
                _edit_geolocation(record, value)
            edited = True
        return real(records, *args, **kwargs)

    mocker.patch.object(integrity, "check_record_schema_versions", side_effect=edit_then_check)
    mocker.patch.object(dorsal_client, "check_record_schema_versions", side_effect=edit_then_check)


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_index_file_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(
    target, client, hub, mocker, output, kind
):
    output(EDITABLE)
    reader = MetadataReader(model_config=[_step(schema_version="0.8.0")], client=client)
    _edited_before_the_check(mocker, _value(kind))

    _pushes_as_main_did(kind, lambda: reader.index_file(target), lambda: _sent_x(hub), hub)


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_index_directory_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(
    data_dir, client, hub, mocker, output, kind
):
    output(EDITABLE)
    reader = MetadataReader(model_config=[_step(schema_version="0.8.0")], client=client)
    _edited_before_the_check(mocker, _value(kind))

    _pushes_as_main_did(kind, lambda: reader.index_directory(str(data_dir)), lambda: _sent_x(hub), hub)


@pytest.mark.parametrize("kind", VALUE_KINDS)
def test_a_collection_push_converts_numpy_values_and_refuses_values_json_has_no_exact_form_for(
    data_dir, client, hub, mocker, output, kind
):
    output(EDITABLE)
    collection = LocalFileCollection(
        str(data_dir), client=client, model_runner_pipeline=[_step(schema_version="0.8.0")], use_cache=False
    )
    _edited_before_the_check(mocker, _value(kind))

    _pushes_as_main_did(kind, collection.push, lambda: _sent_x(hub), hub)


class Nested(BaseModel):
    a: int | None = None
    b_field: int = Field(2, alias="bAlias")


NESTED_SENT = {"bAlias": 2}


class Box(BaseModel):
    x: float = 0.0
    y: float = 0.0
    box_width: float = Field(1.0, alias="width")
    height: float = 1.0
    note: str | None = None


BOX_SENT = {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}


def _with_a_nested_model(record: GenericFileAnnotation) -> None:
    record.properties["x"] = Nested(bAlias=2)


@pytest.mark.parametrize("heavy", [False, True], ids=["batch", "heavy"])
def test_the_push_check_reads_a_nested_model_as_it_is_sent(target, client, hub, mocker, heavy):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    local_file.add_annotation("geolocation", copy.deepcopy(EDITABLE), source="me", schema_version="0.8.0")
    _with_a_nested_model(local_file.get_annotations("geolocation")[0].record)
    checked = _capture_checked(mocker)
    if heavy:
        _heavy(mocker)

    local_file.push()

    sent = [hub.request_history[1].json()["record"]] if heavy else _batch_records(hub)
    assert [record["properties"]["x"] for record in checked] == [sent[0]["properties"]["x"]] == [NESTED_SENT]


def test_the_client_check_reads_a_nested_model_as_it_is_sent(client, hub, mocker):
    annotation = Annotation(
        record=copy.deepcopy(EDITABLE), source=SOURCE, schema_id="open/geolocation", schema_version="0.8.0"
    )
    _with_a_nested_model(annotation.record)
    checked = _capture_checked(mocker)

    client.add_file_annotation(file_hash="a" * 64, schema_id="geolocation", annotation=annotation)

    assert checked[0]["properties"]["x"] == hub.request_history[0].json()["record"]["properties"]["x"] == NESTED_SENT


@pytest.mark.parametrize("heavy", [False, True], ids=["batch", "heavy"])
def test_the_sharded_check_reads_a_nested_model_as_it_is_sent(target, client, hub, mocker, heavy):
    local_file = LocalFile(target, client=client, model_runner_pipeline=[], use_cache=False)
    group = _sharded_group()
    group.annotations[-1].record.blocks[-1]["box"] = Box()
    local_file.model.annotations.__pydantic_extra__["open/document-extraction"] = [group]
    checked = _capture_checked(mocker)
    if heavy:
        _heavy(mocker)

    local_file.push()

    if heavy:
        sent_body = hub.request_history[1].json()
    else:
        sent_body = hub.request_history[0].json()[0]["annotations"]["open/document-extraction"][0]
    sent = _sent_group(sent_body)["blocks"][-1]["box"]
    assert checked[0]["blocks"][-1]["box"] == sent == BOX_SENT
