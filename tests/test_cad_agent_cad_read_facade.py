from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import importlib.util
from importlib import import_module
import math
import os
from pathlib import Path

import pytest

from cad_agent.candidate_revision import (
    build_candidate_revision,
    build_candidate_revision_state,
)
from cad_agent.drawing_contracts import canonical_json_sha256


_FIXTURE_MODULE = Path(__file__).with_name("test_cad_agent_candidate_revision.py")
_DRAWING_PATH = r"C:\temp\cad-agent-phase1-candidate\candidate.dwg"
_FOREIGN_DRAWING_PATH = r"C:\temp\cad-agent-phase1-candidate\foreign.dwg"


def _facade():
    try:
        return import_module("cad_agent.cad_read_facade")
    except ModuleNotFoundError as error:
        raise AssertionError("Phase 1 CAD read facade is not implemented") from error


def _candidate_fixtures(artifact_bytes: bytes | None = None) -> dict[str, object]:
    spec = importlib.util.spec_from_file_location("phase1_candidate_fixtures", _FIXTURE_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if artifact_bytes is not None:
        original = module._artifact_bytes
        module._artifact_bytes = lambda tag: (
            artifact_bytes if tag == "r3-candidate-child" else original(tag)
        )
    material = module._accepted_r3_material()
    candidate = build_candidate_revision(**module._valid_args(material=material))
    state = build_candidate_revision_state(
        candidate_revisions=[candidate],
        current_candidate_revision_sha256=candidate["candidate_revision_sha256"],
    )
    return {
        "drawing_reference": material["child_reference"],
        "drawing_observation": material["child_observation"],
        "artifact_bytes": material["child_bytes"],
        "parent_reference": material["parent_reference"],
        "accepted_transition_evidence_sha256": material[
            "accepted_transition_evidence_sha256"
        ],
        "candidate_state": state,
        "candidate": candidate,
    }


class _BoundFakeCadClient:
    def __init__(
        self,
        drawing_path: str = _DRAWING_PATH,
        fail_entity_get: bool = False,
    ) -> None:
        self._entities: dict[str, dict[str, object]] = {}
        self.fail_entity_get = fail_entity_get
        self._drawing_path = drawing_path

    def drawing_get_variables(self, names: list[str]) -> dict[str, object]:
        del names
        path = Path(self._drawing_path)
        return {"DWGPREFIX": str(path.parent) + "\\", "DWGNAME": path.name}

    def preload_entity(
        self,
        handle: str,
        entity_type: str,
        layer: str,
        geometry: dict[str, object],
    ) -> None:
        self._entities[handle] = {
            "handle": handle,
            "type": entity_type,
            "layer": layer,
            **geometry,
        }

    def entity_list(self, layer: str | None = None) -> list[dict[str, object]]:
        return [
            {
                "handle": entity["handle"],
                "type": entity["type"],
                "layer": entity["layer"],
            }
            for entity in self._entities.values()
            if layer is None or layer == entity["layer"]
        ]

    def entity_get(self, entity_id: str) -> dict[str, object]:
        if self.fail_entity_get:
            raise RuntimeError("entity get unavailable")
        return dict(self._entities[entity_id])


def _client(drawing_path: str = _DRAWING_PATH) -> _BoundFakeCadClient:
    client = _BoundFakeCadClient(drawing_path)
    client.preload_entity(
        "10",
        "LINE",
        "SHAFT",
        {"start": (0.0, 0.0), "end": (100.0, 0.0)},
    )
    client.preload_entity(
        "20",
        "LINE",
        "SHAFT",
        {"start": (0.0, 10.0), "end": (100.0, 10.0)},
    )
    client.preload_entity("30", "CIRCLE", "HOLE", {"center": (20.0, 5.0), "radius": 2.0})
    return client


class _MutationGuardedClient(_BoundFakeCadClient):
    def _forbid(self, *args: object, **kwargs: object) -> None:
        del args, kwargs
        raise AssertionError("CAD read facade invoked a mutation owner")

    drawing_close = _forbid
    drawing_save = _forbid
    drawing_save_as_dxf = _forbid
    block_update_attribute = _forbid
    entity_create_line = _forbid
    entity_create_circle = _forbid
    entity_create_arc = _forbid
    annotation_create_text = _forbid
    entity_erase = _forbid


def _bound_kwargs() -> dict[str, object]:
    fixtures = _candidate_fixtures()
    fixtures.pop("candidate")
    fixtures["drawing_path"] = _DRAWING_PATH
    return fixtures


def _dimension_source() -> dict[str, object]:
    return {
        "dimtype_raw": 32,
        "text_override_raw": "200",
        "dimension_style_name": "Standard",
        "definition_point_2_wcs": [0.0, 0.0, 0.0],
        "definition_point_3_wcs": [220.0, 0.0, 0.0],
        "rotation_deg": 0.0,
        "extrusion": [0.0, 0.0, 1.0],
        "extrusion_source": "DXF_DEFAULT",
        "cached_measurement_raw": 220.0,
        "dimlfac_effective": 1.0,
        "dimlfac_source": "DXF_DEFAULT",
    }


@pytest.mark.parametrize("batch", [False, True])
def test_query_dimension_source_keeps_override_separate_from_cache(batch: bool) -> None:
    class Client(_BoundFakeCadClient):
        def entity_get_many(self, handles: list[str]) -> list[dict[str, object]]:
            return [self.entity_get(handle) for handle in handles]

    client = Client() if batch else _BoundFakeCadClient()
    client.preload_entity("40", "DIMENSION", "0", {
        "dimension_source": _dimension_source(), "measurement": 999.0,
    })
    result = _facade().query_entities(
        client=client, **_bound_kwargs(), entity_type="DIMENSION",
        projection=("handle", "dimension_source"),
    )
    observed = result["entities"][0]["dimension_source"]
    assert observed["text_override_raw"] == "200"
    assert observed["cached_measurement_raw"] == 220.0
    assert observed["cached_measurement_status"] == "UNVERIFIED"
    assert observed["dimtype_base"] == 0
    assert observed["dimlfac_resolution_status"] == "RESOLVED"
    assert observed["interpreted_measurement_status"] == "NOT_COMPUTED"
    assert observed["feature_binding_status"] == "UNRESOLVED"
    assert "measurement" not in observed


@pytest.mark.parametrize("override", [None, "", " ", "<>", "R<> REF", "200"])
@pytest.mark.parametrize("cached", [None, -5.0, -1.0, 0.0, 220.0])
def test_dimension_source_preserves_tokens_and_unverified_cache(override, cached) -> None:
    source = _dimension_source()
    source.update(text_override_raw=override, cached_measurement_raw=cached)
    client = _BoundFakeCadClient()
    client.preload_entity("40", "DIMENSION", "0", {"dimension_source": source})
    result = _facade().query_entities(
        client=client, **_bound_kwargs(), projection=("dimension_source",),
    )
    observed = result["entities"][0]["dimension_source"]
    assert observed["text_override_raw"] == override
    assert observed["cached_measurement_raw"] == cached
    assert observed["cached_measurement_status"] == (
        "UNAVAILABLE" if cached is None else "UNVERIFIED"
    )


@pytest.mark.parametrize("entity_type,dimtype", [
    *[("DIMENSION", kind) for kind in range(2, 9)],
    ("DIMENSION", 16), ("ARC_DIMENSION", 0),
])
def test_dimension_source_does_not_interpret_other_dimension_types(entity_type: str, dimtype: int) -> None:
    source = _dimension_source()
    source["dimtype_raw"] = dimtype + 32
    client = _BoundFakeCadClient()
    client.preload_entity("40", entity_type, "0", {"dimension_source": source})
    result = _facade().query_entities(
        client=client, **_bound_kwargs(), projection=("dimension_source",),
    )
    observed = result["entities"][0]["dimension_source"]
    assert observed["dimtype_base"] == dimtype
    assert observed["interpreted_measurement_status"] == "UNSUPPORTED_DIM_TYPE"


@pytest.mark.parametrize("factor,provenance", [(2.5, "STYLE"), (-2.0, "ENTITY_OVERRIDE"), (None, "UNAVAILABLE")])
def test_dimension_source_keeps_factor_provenance_and_oblique_points(factor, provenance) -> None:
    source = _dimension_source()
    source.update(
        definition_point_3_wcs=[12.345678901234, 9.876543210987, 3.5],
        rotation_deg=32.812345678901,
        cached_measurement_raw=17.125,
        dimlfac_effective=factor,
        dimlfac_source=provenance,
    )
    client = _BoundFakeCadClient()
    client.preload_entity("40", "DIMENSION", "0", {"dimension_source": source})
    result = _facade().query_entities(
        client=client, **_bound_kwargs(), projection=("dimension_source",),
    )
    observed = result["entities"][0]["dimension_source"]
    assert observed["definition_point_3_wcs"] == source["definition_point_3_wcs"]
    assert observed["rotation_deg"] == source["rotation_deg"]
    assert observed["cached_measurement_raw"] == 17.125
    assert observed["dimlfac_effective"] == factor
    assert observed["dimlfac_source"] == provenance
    assert observed["dimlfac_resolution_status"] == ("UNAVAILABLE" if factor is None else "RESOLVED")


@pytest.mark.parametrize("field,value", [
    ("dimtype_raw", True), ("dimtype_raw", -1), ("dimtype_raw", 1.5),
    ("text_override_raw", 200), ("definition_point_2_wcs", [0, 0]),
    ("definition_point_3_wcs", [0, float("nan"), 0]),
    ("cached_measurement_raw", float("inf")), ("cached_measurement_raw", True),
    ("dimlfac_effective", float("nan")), ("dimlfac_source", "CURRENT_STYLE"),
    ("extrusion", [0, 0, 0]), ("rotation_deg", float("inf")),
    ("dimlfac_source", "UNAVAILABLE"), ("dimlfac_effective", None),
    ("dimlfac_effective", 2.0), ("extrusion", [0, 1, 0]),
    ("dimension_style_name", 12), ("dimtype_raw", 256),
    ("extrusion_source", "CURRENT_UCS"),
])
def test_dimension_source_rejects_malformed_facts(field: str, value: object) -> None:
    source = _dimension_source()
    source[field] = value
    client = _BoundFakeCadClient()
    client.preload_entity("40", "DIMENSION", "0", {"dimension_source": source})
    with pytest.raises(_facade().CadReadFacadeError, match="DIMENSION_SOURCE_INVALID"):
        _facade().query_entities(
            client=client, **_bound_kwargs(), projection=("dimension_source",),
        )


def test_dimension_source_rejects_non_dimension_entity() -> None:
    client = _BoundFakeCadClient()
    client.preload_entity("40", "LINE", "0", {"dimension_source": _dimension_source()})
    with pytest.raises(_facade().CadReadFacadeError, match="ENTITY_FIELD_UNAVAILABLE"):
        _facade().query_entities(
            client=client, **_bound_kwargs(), projection=("dimension_source",),
        )


@pytest.mark.autocad_mechanical
@pytest.mark.skipif(
    os.getenv("CAD_AGENT_FILE_IPC") != "1"
    or not all(os.getenv(name) for name in (
        "CAD_AGENT_FILE_IPC_DIR", "CAD_AGENT_AUTOCAD_HWND",
        "CAD_AGENT_AUTOCAD_LISP_PATH", "CAD_AGENT_DIM_SOURCE_DWG",
        "CAD_AGENT_DIM_SOURCE_SHA256",
    )),
    reason="requires explicit Mechanical FileIPC session and hash-pinned disposable DIM source",
)
def test_live_dimension_source_preserves_200_220_conflict() -> None:
    """Read an explicitly selected active disposable DWG with test-only lineage."""
    from cad_agent.cli import _live_client

    source = Path(os.environ["CAD_AGENT_DIM_SOURCE_DWG"])
    expected_hash = os.environ["CAD_AGENT_DIM_SOURCE_SHA256"].lower()
    original = source.read_bytes()
    assert sha256(original).hexdigest() == expected_hash
    client = _live_client(
        int(os.environ["CAD_AGENT_AUTOCAD_HWND"]),
        Path(os.environ["CAD_AGENT_AUTOCAD_LISP_PATH"]), 60.0,
    )
    bound = _candidate_fixtures(original)
    bound.pop("candidate")
    bound["drawing_path"] = str(source)
    result = _facade().query_entities(
        client=client, **bound, entity_type="DIMENSION",
        projection=("handle", "dimension_source"),
    )
    assert result["returned_count"] == result["total_count"] == 1
    assert client.last_exchange_evidence["claim_bound"]
    assert client.last_exchange_evidence["terminal"]
    assert client.last_exchange_evidence["ok"]
    entity = result["entities"][0]
    facts = entity["dimension_source"]
    single = client.entity_get(entity["handle"])["dimension_source"]
    assert all(facts[key] == value for key, value in single.items())
    assert facts["text_override_raw"] == "200"
    assert facts["cached_measurement_raw"] == 220.0
    assert facts["cached_measurement_status"] == "UNVERIFIED"
    assert facts["dimlfac_effective"] == 1.0
    assert math.dist(facts["definition_point_2_wcs"], facts["definition_point_3_wcs"]) == 220.0
    assert facts["interpreted_measurement_status"] == "NOT_COMPUTED"
    assert facts["feature_binding_status"] == "UNRESOLVED"
    assert source.read_bytes() == original


def test_observe_drawing_returns_exact_bound_identity_and_deterministic_summary() -> None:
    bound = _bound_kwargs()
    first = _facade().observe_drawing(client=_client(), **bound)
    second = _facade().observe_drawing(client=_client(), **bound)

    assert first == second
    assert first["operation"] == "observe_drawing"
    assert first["binding"]["drawing_id"] == bound["drawing_reference"]["drawing_id"]
    assert first["binding"]["artifact_sha256"] == bound["drawing_reference"]["artifact_sha256"]
    assert first["binding"]["candidate_revision_sha256"] == bound["candidate_state"][
        "current_candidate_revision_sha256"
    ]
    assert first["binding"]["candidate_state_sha256"] == bound["candidate_state"]["state_sha256"]
    assert first["binding"]["drawing_path"] == _DRAWING_PATH.casefold()
    assert first["summary"]["entity_count"] == 3
    assert first["summary"]["by_type"] == {"CIRCLE": 1, "LINE": 2}
    assert first["summary"]["by_layer"] == {"HOLE": 1, "SHAFT": 2}
    assert len(first["result_sha256"]) == 64


def test_validate_observe_drawing_result_accepts_owner_output_and_returns_copy() -> None:
    bound = _bound_kwargs()
    payload = _facade().observe_drawing(client=_client(), **bound)

    validated = _facade().validate_observe_drawing_result(payload)

    assert validated == payload
    assert validated is not payload
    assert validated["binding"] is not payload["binding"]


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("operation", "query_entities", "RESULT_SCHEMA_INVALID"),
        ("query_id", "cad-query-wrong", "RESULT_ID_MISMATCH"),
        ("result_sha256", "0" * 64, "RESULT_HASH_MISMATCH"),
    ],
)
def test_validate_observe_drawing_result_rejects_tampered_owner_output(
    field: str, value: object, error: str
) -> None:
    payload = _facade().observe_drawing(client=_client(), **_bound_kwargs())
    tampered = deepcopy(payload)
    tampered[field] = value

    with pytest.raises(_facade().CadReadFacadeError, match=error):
        _facade().validate_observe_drawing_result(tampered)


def test_validate_observe_drawing_result_rejects_extra_root_field() -> None:
    payload = _facade().observe_drawing(client=_client(), **_bound_kwargs())
    tampered = deepcopy(payload)
    tampered["unexpected"] = True

    with pytest.raises(_facade().CadReadFacadeError, match="RESULT_SCHEMA_INVALID"):
        _facade().validate_observe_drawing_result(tampered)


def test_validate_observe_drawing_result_rejects_malformed_binding_sha() -> None:
    payload = _facade().observe_drawing(client=_client(), **_bound_kwargs())
    tampered = deepcopy(payload)
    tampered["binding"]["artifact_sha256"] = "not-a-sha"

    with pytest.raises(_facade().CadReadFacadeError, match="RESULT_BINDING_INVALID"):
        _facade().validate_observe_drawing_result(tampered)


def test_validate_observe_drawing_result_rejects_oversized_summary_sample() -> None:
    payload = _facade().observe_drawing(client=_client(), **_bound_kwargs())
    tampered = deepcopy(payload)
    tampered["summary"]["sample_entities"] = [
        {"handle": str(index), "type": "LINE", "layer": "SHAFT"}
        for index in range(21)
    ]

    with pytest.raises(_facade().CadReadFacadeError, match="RESULT_SUMMARY_INVALID"):
        _facade().validate_observe_drawing_result(tampered)


def test_query_entities_filters_projects_and_bounds_results() -> None:
    bound = _bound_kwargs()
    result = _facade().query_entities(
        client=_client(),
        **bound,
        entity_type="LINE",
        layer="SHAFT",
        projection=("handle", "type", "layer", "start", "end"),
        limit=1,
    )

    assert result["operation"] == "query_entities"
    assert result["total_count"] == 2
    assert result["returned_count"] == 1
    assert result["truncated"] is True
    assert result["entities"] == [
        {
            "handle": "10",
            "type": "LINE",
            "layer": "SHAFT",
            "start": (0.0, 0.0),
            "end": (100.0, 0.0),
        }
    ]
    assert result["filters"] == {"entity_type": "LINE", "layer": "SHAFT"}
    assert result["projection"] == ["handle", "type", "layer", "start", "end"]


def test_query_entities_uses_optional_batch_projection_in_canonical_order() -> None:
    class _BatchClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self.entity_get_many_calls: list[list[str]] = []
            self.entity_get_calls = 0

        def entity_get(self, entity_id: str) -> dict[str, object]:
            self.entity_get_calls += 1
            return super().entity_get(entity_id)

        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            self.entity_get_many_calls.append(list(entity_ids))
            return [dict(self._entities[entity_id]) for entity_id in reversed(entity_ids)]

    client = _BatchClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )
    client.preload_entity(
        "20", "LINE", "SHAFT", {"start": (0.0, 10.0), "end": (100.0, 10.0)}
    )

    result = _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        entity_type="LINE",
        layer="SHAFT",
        projection=("handle", "type", "layer", "start", "end"),
        limit=2,
    )

    assert client.entity_get_many_calls == [["10", "20"]]
    assert client.entity_get_calls == 0
    assert [entity["handle"] for entity in result["entities"]] == ["10", "20"]
    assert result["returned_count"] == 2


def test_query_entities_rejects_incomplete_batch_projection() -> None:
    class _IncompleteBatchClient(_BoundFakeCadClient):
        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            return [dict(self._entities[entity_ids[0]])]

    client = _IncompleteBatchClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )
    client.preload_entity(
        "20", "LINE", "SHAFT", {"start": (0.0, 10.0), "end": (100.0, 10.0)}
    )

    with pytest.raises(_facade().CadReadFacadeError, match="ENTITY_GET_INVALID"):
        _facade().query_entities(
            client=client,
            **_bound_kwargs(),
            entity_type="LINE",
            layer="SHAFT",
            projection=("handle", "type", "layer", "start", "end"),
            limit=2,
        )


def test_query_entities_accepts_case_insensitive_batch_handle_and_canonicalizes_it() -> None:
    class _CaseBatchClient(_BoundFakeCadClient):
        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            return [
                {
                    **self._entities[entity_id],
                    "handle": entity_id.upper(),
                }
                for entity_id in reversed(entity_ids)
            ]

    client = _CaseBatchClient()
    client.preload_entity(
        "ab12", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )
    client.preload_entity(
        "cd34", "LINE", "SHAFT", {"start": (0.0, 10.0), "end": (100.0, 10.0)}
    )

    result = _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        entity_type="LINE",
        layer="SHAFT",
        projection=("handle", "type", "layer", "start", "end"),
        limit=2,
    )

    assert [entity["handle"] for entity in result["entities"]] == ["ab12", "cd34"]


def test_query_entities_without_batch_capability_keeps_per_entity_path() -> None:
    class _CountingClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self.entity_get_calls = 0

        def entity_get(self, entity_id: str) -> dict[str, object]:
            self.entity_get_calls += 1
            return super().entity_get(entity_id)

    client = _CountingClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )
    client.preload_entity(
        "20", "LINE", "SHAFT", {"start": (0.0, 10.0), "end": (100.0, 10.0)}
    )

    _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        entity_type="LINE",
        layer="SHAFT",
        projection=("handle", "type", "layer", "start", "end"),
        limit=2,
    )

    assert client.entity_get_calls == 2


def test_query_entities_falls_back_when_dispatcher_lacks_batch_command() -> None:
    class _UnsupportedBatchClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self.entity_get_calls = 0

        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            del entity_ids
            raise RuntimeError("IPC_COMMAND_UNSUPPORTED")

        def entity_get(self, entity_id: str) -> dict[str, object]:
            self.entity_get_calls += 1
            return super().entity_get(entity_id)

    client = _UnsupportedBatchClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )

    result = _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        entity_type="LINE",
        layer="SHAFT",
        projection=("handle", "type", "layer", "start", "end"),
    )

    assert result["returned_count"] == 1
    assert result["entities"][0]["handle"] == "10"
    assert client.entity_get_calls == 1


def test_query_entities_rejects_duplicate_index_handles_before_batch() -> None:
    class _DuplicateIndexClient(_BoundFakeCadClient):
        def entity_list(self, layer: str | None = None) -> list[dict[str, object]]:
            del layer
            entity = dict(self._entities["10"])
            return [entity, {**entity, "handle": "10"}]

    client = _DuplicateIndexClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
    )

    with pytest.raises(_facade().CadReadFacadeError, match="ENTITY_LIST_INVALID"):
        _facade().query_entities(
            client=client,
            **_bound_kwargs(),
            entity_type="LINE",
            layer="SHAFT",
            projection=("handle", "type", "layer", "start", "end"),
        )


def test_query_entities_batch_and_per_entity_paths_have_same_result_hash() -> None:
    class _BatchEquivalentClient(_BoundFakeCadClient):
        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            return [dict(self._entities[entity_id]) for entity_id in reversed(entity_ids)]

    batch_client = _BatchEquivalentClient()
    per_entity_client = _BoundFakeCadClient()
    for client in (batch_client, per_entity_client):
        client.preload_entity(
            "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (100.0, 0.0)}
        )
        client.preload_entity(
            "20", "LINE", "SHAFT", {"start": (0.0, 10.0), "end": (100.0, 10.0)}
        )

    kwargs = {
        **_bound_kwargs(),
        "entity_type": "LINE",
        "layer": "SHAFT",
        "projection": ("handle", "type", "layer", "start", "end"),
        "limit": 2,
    }
    batch_result = _facade().query_entities(client=batch_client, **kwargs)
    per_entity_result = _facade().query_entities(client=per_entity_client, **kwargs)

    assert batch_result["result_sha256"] == per_entity_result["result_sha256"]


def test_query_entities_over_batch_bound_uses_per_entity_fallback() -> None:
    class _OverBoundClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self.entity_get_calls = 0
            self.entity_get_many_calls = 0

        def entity_get(self, entity_id: str) -> dict[str, object]:
            self.entity_get_calls += 1
            return super().entity_get(entity_id)

        def entity_get_many(self, entity_ids: list[str]) -> list[dict[str, object]]:
            self.entity_get_many_calls += 1
            return [dict(self._entities[entity_id]) for entity_id in entity_ids]

    client = _OverBoundClient()
    for index in range(1, 66):
        handle = f"{index:X}"
        client.preload_entity(
            handle,
            "LINE",
            "BATCH",
            {"start": (float(index), 0.0), "end": (float(index) + 1.0, 1.0)},
        )

    result = _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        entity_type="LINE",
        layer="BATCH",
        projection=("handle", "type", "layer", "start", "end"),
        limit=65,
    )

    assert result["returned_count"] == 65
    assert client.entity_get_many_calls == 0
    assert client.entity_get_calls == 65


def test_query_rejects_stale_artifact_before_reading_entities() -> None:
    bound = _bound_kwargs()
    stale = deepcopy(bound)
    stale["artifact_bytes"] = b"stale-candidate-bytes"

    with pytest.raises(_facade().CadReadFacadeError, match="DRAWING_ARTIFACT_STALE"):
        _facade().query_entities(client=_client(), **stale)


def test_query_rejects_non_current_candidate_state() -> None:
    bound = _bound_kwargs()
    stale = deepcopy(bound)
    stale["state"] = build_candidate_revision_state(
        candidate_revisions=[_candidate_fixtures()["candidate"]],
        current_candidate_revision_sha256=None,
    )
    stale["candidate_state"] = stale.pop("state")

    with pytest.raises(_facade().CadReadFacadeError, match="CANDIDATE_NOT_CURRENT"):
        _facade().query_entities(client=_client(), **stale)


def test_query_rejects_candidate_with_unbound_transition_evidence() -> None:
    spec = importlib.util.spec_from_file_location(
        "phase1_transition_fixtures", _FIXTURE_MODULE
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    material = module._accepted_r3_material()
    args = module._valid_args(material=material, tag="unbound-transition")
    args["mutation_evidence"]["accepted_transition_evidence_sha256"] = "f" * 64
    args["mutation_evidence"]["evidence_sha256"] = canonical_json_sha256(
        {
            key: value
            for key, value in args["mutation_evidence"].items()
            if key != "evidence_sha256"
        }
    )
    candidate = build_candidate_revision(**args)
    bound = _bound_kwargs()
    bound["candidate_state"] = build_candidate_revision_state(
        candidate_revisions=[candidate],
        current_candidate_revision_sha256=candidate["candidate_revision_sha256"],
    )

    with pytest.raises(
        _facade().CadReadFacadeError, match="CANDIDATE_TRANSITION_MISMATCH"
    ):
        _facade().query_entities(client=_client(), **bound)


def test_query_rejects_candidate_with_conflicting_mutation_evidence() -> None:
    bound = _bound_kwargs()
    candidate = deepcopy(_candidate_fixtures()["candidate"])
    mutation = candidate["mutation_evidence"]
    mutation["accepted_transition_evidence_sha256"] = "f" * 64
    mutation["evidence_sha256"] = canonical_json_sha256(
        {
            key: value for key, value in mutation.items() if key != "evidence_sha256"
        }
    )
    candidate["revision_id"] = "candidate:" + canonical_json_sha256(
        {
            key: value
            for key, value in candidate.items()
            if key not in {"revision_id", "candidate_revision_sha256"}
        }
    )
    candidate["candidate_revision_sha256"] = canonical_json_sha256(
        {
            key: value
            for key, value in candidate.items()
            if key != "candidate_revision_sha256"
        }
    )
    bound["candidate_state"] = build_candidate_revision_state(
        candidate_revisions=[candidate],
        current_candidate_revision_sha256=candidate["candidate_revision_sha256"],
    )

    with pytest.raises(
        _facade().CadReadFacadeError, match="MUTATION_TRANSITION_MISMATCH"
    ):
        _facade().query_entities(client=_client(), **bound)


def test_query_rejects_foreign_client_drawing() -> None:
    with pytest.raises(_facade().CadReadFacadeError, match="DRAWING_IDENTITY_MISMATCH"):
        _facade().query_entities(
            client=_client(_FOREIGN_DRAWING_PATH), **_bound_kwargs()
        )


def test_query_rejects_active_drawing_change_during_read_epoch() -> None:
    class _FlippingClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self._identity_reads = 0

        def drawing_get_variables(self, names: list[str]) -> dict[str, object]:
            self._identity_reads += 1
            path = (
                _DRAWING_PATH
                if self._identity_reads == 1
                else _FOREIGN_DRAWING_PATH
            )
            return _BoundFakeCadClient(path).drawing_get_variables(names)

    client = _FlippingClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (1.0, 0.0)}
    )

    with pytest.raises(_facade().CadReadFacadeError, match="DRAWING_IDENTITY_MISMATCH"):
        _facade().query_entities(client=client, **_bound_kwargs())


@pytest.mark.parametrize("operation", ("observe_drawing", "query_entities"))
def test_read_rejects_active_drawing_change_after_payload_assembly(
    operation: str,
) -> None:
    class _LateFlippingClient(_BoundFakeCadClient):
        def __init__(self) -> None:
            super().__init__()
            self._identity_reads = 0

        def drawing_get_variables(self, names: list[str]) -> dict[str, object]:
            self._identity_reads += 1
            path = (
                _DRAWING_PATH
                if self._identity_reads <= 2
                else _FOREIGN_DRAWING_PATH
            )
            return _BoundFakeCadClient(path).drawing_get_variables(names)

    client = _LateFlippingClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (1.0, 0.0)}
    )
    bound = _bound_kwargs()

    with pytest.raises(_facade().CadReadFacadeError, match="DRAWING_IDENTITY_MISMATCH"):
        if operation == "observe_drawing":
            _facade().observe_drawing(client=client, **bound)
        else:
            _facade().query_entities(client=client, **bound)


def test_query_enforces_layer_filter_when_owner_ignores_filter() -> None:
    class _NoncompliantLayerClient(_BoundFakeCadClient):
        def entity_list(self, layer: str | None = None) -> list[dict[str, object]]:
            del layer
            return super().entity_list()

    client = _NoncompliantLayerClient()
    client.preload_entity(
        "10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (1.0, 0.0)}
    )
    client.preload_entity("30", "CIRCLE", "HOLE", {"center": (1.0, 1.0), "radius": 1.0})
    result = _facade().query_entities(
        client=client,
        **_bound_kwargs(),
        layer="SHAFT",
    )

    assert result["returned_count"] == 1
    assert all(entity["layer"] == "SHAFT" for entity in result["entities"])


def test_query_rejects_detail_identity_drift() -> None:
    bound = _bound_kwargs()

    class _ForeignDetailClient(_BoundFakeCadClient):
        def entity_get(self, entity_id: str) -> dict[str, object]:
            result = super().entity_get(entity_id)
            result["layer"] = "FOREIGN"
            return result

    client = _ForeignDetailClient(fail_entity_get=False)
    client.preload_entity("10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (1.0, 0.0)})

    with pytest.raises(_facade().CadReadFacadeError, match="ENTITY_IDENTITY_MISMATCH"):
        _facade().query_entities(
            client=client,
            **bound,
            entity_type="LINE",
            projection=("handle", "type", "layer", "start", "end"),
        )


def test_query_rejects_missing_projected_field() -> None:
    bound = _bound_kwargs()

    with pytest.raises(_facade().CadReadFacadeError, match="ENTITY_FIELD_UNAVAILABLE"):
        _facade().query_entities(
            client=_client(),
            **bound,
            entity_type="LINE",
            projection=("handle", "type", "layer", "content"),
        )


def test_read_facade_does_not_call_mutation_owners() -> None:
    bound = _bound_kwargs()
    client = _MutationGuardedClient(fail_entity_get=False)
    client.preload_entity("10", "LINE", "SHAFT", {"start": (0.0, 0.0), "end": (1.0, 0.0)})

    result = _facade().query_entities(client=client, **bound)

    assert result["returned_count"] == 1


@pytest.mark.parametrize(
    ("projection", "limit", "error"),
    [
        (("handle", "raw_lisp"), 10, "PROJECTION_UNSUPPORTED"),
        (("handle",), 0, "LIMIT_INVALID"),
        (("handle",), 101, "LIMIT_INVALID"),
    ],
)
def test_query_rejects_unbounded_or_unsupported_requests(
    projection: tuple[str, ...], limit: int, error: str
) -> None:
    with pytest.raises(_facade().CadReadFacadeError, match=error):
        _facade().query_entities(
            client=_client(),
            **_bound_kwargs(),
            projection=projection,
            limit=limit,
        )
