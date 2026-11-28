"""覆盖结构化案例的执行边界、幂等提交及终态重试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from mechagent import MechAgent, StructuredCaseInput
from mechagent.config import StudioSettings
from mechagent.core.models import LoadStepSpec
from mechagent.core.validation import tc05_model_params
from mechagent.runtime.manager import JobManager
from mechagent.runtime.store import JobStore
from mechagent.ui.server import create_studio_app


def _body() -> dict[str, Any]:
    case = tc05_model_params().to_simulation_case(provenance_confidence=1.0)
    case.load_steps = [
        LoadStepSpec(step_id="load", sequence=1, load_scale=1),
        LoadStepSpec(step_id="unload", sequence=2, load_scale=0),
    ]
    return StructuredCaseInput(case=case).model_dump(mode="json")


def test_structured_preflight_normalizes_units_and_blocks_unsupported_inputs(
    tmp_path: Path,
) -> None:
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf-8")
    app = create_studio_app(config, studio_settings=StudioSettings(database=tmp_path / "jobs.db"))
    with TestClient(app) as client:
        body = _body()
        body["case"]["units"] = {"length": "cm", "force": "kN", "stress": "GPa"}
        model = body["case"]["model"]
        model["geometry"]["dimensions"] = {"length": 20.0, "width": 2.0, "height": 2.0}
        model["mesh"]["seed_size"] = 1.0
        model["loads"][0]["magnitude"] = 4.0
        model["material"]["E"] = 210.0
        preflight = client.post("/api/v1/cases/inspect", json=body)
        assert preflight.status_code == 200
        result = preflight.json()
        assert result["mesh"] == {
            "element_type": "C3D8R",
            "node_count": 189,
            "element_count": 80,
            "quality": {"min_edge_ratio": 1.0, "threshold": 0.3},
        }
        assert (
            result["input_physical_case_digest"]
            == client.post("/api/v1/cases/inspect", json=_body()).json()[
                "input_physical_case_digest"
            ]
        )
        model["mesh"]["element_type"] = "C3D8"
        full = client.post("/api/v1/cases/inspect", json=body)
        assert full.status_code == 200
        full_info = full.json()
        assert full_info["mesh"] == {**result["mesh"], "element_type": "C3D8"}
        assert full_info["input_physical_case_digest"] != result["input_physical_case_digest"]
        model["mesh"]["element_type"] = "C3D10"
        assert client.post("/api/v1/cases/inspect", json=body).status_code == 422
        model["mesh"]["element_type"] = "C3D8R"
        assert not client.get("/api/v1/jobs").json()["jobs"]

        model["mesh_file"] = "protected/model.inp"
        blocked = client.post("/api/v1/cases/jobs", json=body)
        assert blocked.status_code == 422
        assert "protected/model.inp" not in blocked.text
        model["mesh_file"] = None
        model["bcs"][0]["values"][0] = 1.0
        assert client.post("/api/v1/cases/jobs", json=body).status_code == 422
        model["bcs"][0]["values"][0] = 0.0
        model["mesh"]["seed_size"] = 0.001
        assert client.post("/api/v1/cases/jobs", json=body).status_code == 422
        assert not client.get("/api/v1/jobs").json()["jobs"]


def test_structured_preflight_applies_backend_output_schedule_and_frame_budget(
    tmp_path: Path,
) -> None:
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf-8")
    settings = StudioSettings(database=tmp_path / "jobs.db")
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        body = _body()
        step = body["case"]["load_steps"][0]
        step.update(increments=5, output_interval=2)
        blocked = client.post("/api/v1/cases/inspect", json=body)
        assert blocked.status_code == 422
        assert "单个求解增量" in blocked.text
        body["solver"] = "abaqus"
        response = client.post("/api/v1/cases/inspect", json=body)
        assert response.status_code == 200
        assert response.json()["steps"][0]["increments"] == 5
        assert response.json()["steps"][0]["output_interval"] == 2
        step.update(increments=100, output_interval=1)
        body["case"]["model"]["mesh"]["seed_size"] = 2.0
        blocked = client.post("/api/v1/cases/inspect", json=body)
        assert blocked.status_code == 422
        assert "结果帧数" in blocked.text
        step["output_interval"] = 50
        assert client.post("/api/v1/cases/inspect", json=body).status_code == 200


def test_structured_root_refinement_preflight_uses_canonical_units_and_frame_budget(
    tmp_path: Path,
) -> None:
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf-8")
    settings = StudioSettings(database=tmp_path / "jobs.db")
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        body = _body()
        case = body["case"]
        case["units"] = {"length": "cm", "force": "kN", "stress": "GPa"}
        model = case["model"]
        model["geometry"]["dimensions"] = {"length": 20, "width": 2, "height": 2}
        model["loads"][0]["magnitude"] = 4
        model["material"]["E"] = 210
        mesh = model["mesh"]
        mesh["seed_size"] = 0.5
        mesh["root_refinement"] = {"size": 0.25, "depth": 1.7}
        response = client.post("/api/v1/cases/inspect", json=body)
        assert response.status_code == 200, response.text
        observed = response.json()["mesh"]
        assert (observed["node_count"], observed["element_count"]) == (1125, 704)
        assert observed["root_refinement"] == {
            "requested_depth_mm": 17,
            "requested_size_mm": 2.5,
            "refined_depth_mm": 20,
            "refined_layer_size_mm": 2.5,
            "refined_layer_count": 8,
            "transition_end_mm": 25,
            "transition_layer_count": 1,
            "base_axial_layers": 40,
            "axial_layers": 44,
        }

        mesh["root_refinement"]["depth"] = 19.6
        invalid_depth = client.post("/api/v1/cases/inspect", json=body)
        assert invalid_depth.status_code == 422 and "用于过渡" in invalid_depth.text
        mesh["root_refinement"] = {"size": 0.25, "depth": 2}
        body["solver"] = "abaqus"
        case["load_steps"][0].update(increments=92, output_interval=1)
        too_many_frames = client.post("/api/v1/cases/inspect", json=body)
        assert too_many_frames.status_code == 422 and "结果帧数" in too_many_frames.text
        del mesh["root_refinement"]
        assert client.post("/api/v1/cases/inspect", json=body).status_code == 200


def test_structured_section_axes_follow_case_counts_and_limit_the_frame_budget(
    tmp_path: Path,
) -> None:
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf-8")
    settings = StudioSettings(database=tmp_path / "jobs.db")
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        body = _body()
        case = body["case"]
        case["units"] = {"length": "cm", "force": "kN", "stress": "GPa"}
        model = case["model"]
        model["geometry"]["dimensions"] = {"length": 20, "width": 2, "height": 2}
        model["loads"][0]["magnitude"] = 4
        model["material"]["E"] = 210
        mesh = model["mesh"]
        mesh.update(seed_size=0.5, section_divisions={"y": 4, "z": 8})
        response = client.post("/api/v1/cases/inspect", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["mesh"] == {
            "element_type": "C3D8R",
            "node_count": 1845,
            "element_count": 1280,
            "section_divisions": {"y": 4, "z": 8},
            "quality": {"min_edge_ratio": 0.5, "threshold": 0.3},
        }
        for invalid in (0, -1, 4.0, "4", True):
            mesh["section_divisions"]["y"] = invalid
            assert client.post("/api/v1/cases/inspect", json=body).status_code == 422
        mesh["section_divisions"] = {"y": 4, "z": 8}
        mesh["root_refinement"] = {"size": 0.25, "depth": 2}
        case["load_steps"][0].update(increments=49, output_interval=1)
        body["solver"] = "abaqus"
        denied = client.post("/api/v1/cases/jobs", json=body)
        assert denied.status_code == 422 and "结果帧数" in denied.text
        assert not client.get("/api/v1/jobs").json()["jobs"]
        case["load_steps"][0]["output_interval"] = 2
        combined = client.post("/api/v1/cases/inspect", json=body)
        assert combined.status_code == 200, combined.text
        observed = combined.json()["mesh"]
        assert (observed["node_count"], observed["element_count"]) == (2025, 1408)
        assert observed["root_refinement"]["axial_layers"] == 44
        mesh["section_edge_refinement"] = {"y_layers": 1, "z_layers": 0}
        refined = client.post("/api/v1/cases/inspect", json=body)
        assert refined.status_code == 200, refined.text
        actual = refined.json()["mesh"]
        assert (actual["node_count"], actual["element_count"]) == (2835, 2112)
        assert actual["section_divisions"] == {"y": 6, "z": 8}
        assert actual["section_edge_refinement"] == {
            "y_layers": 1,
            "z_layers": 0,
            "min_y_layer_size_mm": 2.5,
            "min_z_layer_size_mm": 2.5,
        }
        mesh["section_edge_refinement"]["y_offset"] = 1
        interior = client.post("/api/v1/cases/inspect", json=body)
        assert interior.status_code == 200, interior.text
        inside = interior.json()
        assert inside["mesh"]["section_edge_refinement"] == actual["section_edge_refinement"] | {
            "y_offset": 1
        }
        assert inside["input_physical_case_digest"] != refined.json()["input_physical_case_digest"]
        assert inside["mesh"]["quality"] == actual["quality"]
        for invalid in (3, -1, 1.0, "1", True, 0):
            mesh["section_edge_refinement"]["y_layers"] = invalid
            assert client.post("/api/v1/cases/inspect", json=body).status_code == 422


def test_structured_preflight_uses_deployment_mesh_quality_before_queueing(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(JobManager, "start", lambda _self: None)
    config = tmp_path / "settings.json"
    config.write_text(json.dumps({"mesher": {"min_quality": 0.7}}), encoding="utf-8")
    settings = StudioSettings(database=tmp_path / "jobs.db")
    body = _body()
    body["case"]["model"]["mesh"].update(seed_size=2.74, section_divisions={"y": 12, "z": 12})
    submission = StructuredCaseInput.model_validate(body)
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        for endpoint in ("inspect", "jobs"):
            denied = client.post(f"/api/v1/cases/{endpoint}", json=body)
            assert denied.status_code == 422, denied.text
            assert "min_edge_ratio=0.608333" in denied.text and "0.7" in denied.text
        assert not client.get("/api/v1/jobs").json()["jobs"]
        with pytest.raises(ValueError, match="min_edge_ratio=0.608333"):
            MechAgent.from_config(config).inspect_case(submission)
        config.write_text(json.dumps({"mesher": {"min_quality": 0.3}}), encoding="utf-8")
        inspected = client.post("/api/v1/cases/inspect", json=body)
        assert inspected.status_code == 200, inspected.text
        assert inspected.json()["mesh"]["quality"] == pytest.approx(
            {"min_edge_ratio": 73 / 120, "threshold": 0.3}
        )


def test_structured_budget_uses_deployment_limit_in_sdk_and_http(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    monkeypatch.setattr(JobManager, "start", lambda _self: None)
    config = tmp_path / "settings.json"
    settings = StudioSettings(database=tmp_path / "jobs.db")
    body = _body()
    body["solver"] = "abaqus"
    body["case"]["load_steps"][0].update(increments=5, output_interval=1)
    body["case"]["model"]["mesh"].update(seed_size=2, section_divisions={"y": 12, "z": 12})
    submission = StructuredCaseInput.model_validate(body)
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        config.write_text(
            json.dumps({"output": {"static_node_frame_limit": 136_551}}), encoding="utf-8"
        )
        rejected = client.post("/api/v1/cases/jobs", json=body)
        assert rejected.status_code == 422 and "136551" in rejected.text
        assert not client.get("/api/v1/jobs").json()["jobs"]
        config.write_text(
            json.dumps({"output": {"static_node_frame_limit": 136_552}}), encoding="utf-8"
        )
        observed = client.post("/api/v1/cases/inspect", json=body)
        assert observed.status_code == 200, observed.text
        assert observed.json() == MechAgent.from_config(config).inspect_case(submission)
        assert observed.json()["output_budget"] == {
            "estimated_frames": 8,
            "node_frame_limit": 136_552,
            "estimated_node_frames": 136_552,
        }
        # 作业输入不能覆盖服务端预算。
        assert (
            client.post(
                "/api/v1/cases/jobs", json={**body, "static_node_frame_limit": 160_000}
            ).status_code
            == 422
        )
        queued = client.post("/api/v1/cases/jobs", json=body)
        assert queued.status_code == 202, queued.text


def test_structured_job_uses_shared_scope_queue_and_retry(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    # 暂停调度以检查数据库中的真实提交和取消，不依赖商业许可证。
    monkeypatch.setattr(JobManager, "start", lambda _self: None)
    config = tmp_path / "settings.json"
    config.write_text("{}", encoding="utf-8")
    settings = StudioSettings(
        database=tmp_path / "jobs.db",
        auth_required=True,
        auth_subject="engineer",
        auth_organization="lab",
        auth_roles=["runner"],
        auth_projects=["engineering"],
        auth_api_key_sha256=hashlib.sha256(b"case-test-key").hexdigest(),
    )
    app = create_studio_app(config, studio_settings=settings)
    headers = {"Authorization": "Bearer case-test-key", "Idempotency-Key": "test-structured-case"}
    body = {**_body(), "project_id": "engineering", "solver": "abaqus"}
    with TestClient(app) as client:
        assert client.post("/api/v1/cases/inspect", json=body).status_code == 401
        forbidden = client.post(
            "/api/v1/cases/jobs", json={**body, "project_id": "other"}, headers=headers
        )
        assert forbidden.status_code == 403
        accepted = client.post("/api/v1/cases/jobs", json=body, headers=headers)
        assert accepted.status_code == 202
        job = accepted.json()
        assert job["status"] == "queued" and job["input_kind"] == "case"
        assert job["request"] == "TC-05" and not job["use_llm_agents"]
        job_id = job["job_id"]
        repeated = client.post("/api/v1/cases/jobs", json=body, headers=headers)
        assert repeated.json()["job_id"] == job_id
        conflict = client.post(
            "/api/v1/cases/jobs", json={**body, "solver": "calculix"}, headers=headers
        )
        assert conflict.status_code == 409
        assert (
            client.post(f"/api/v1/jobs/{job_id}/cancel", headers=headers).json()["status"]
            == "cancelled"
        )

    with TestClient(app) as client:
        retry = client.post(
            f"/api/v1/jobs/{job_id}/retry", headers={"Authorization": headers["Authorization"]}
        )
        assert retry.status_code == 202
        assert retry.json()["parent_job_id"] == job_id
        assert retry.json()["input_kind"] == "case"
        store = JobStore(settings.database)
        saved = store.get(retry.json()["job_id"])["case_input_json"]
        assert saved == store.get(job_id)["case_input_json"]
        assert StructuredCaseInput.model_validate_json(saved).solver == "abaqus"
