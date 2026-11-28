"""Studio 视口对象保留原生帧身份、网格覆盖和作业读取权限。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mechagent.config import AuthPrincipalSettings, StudioSettings
from mechagent.evidence import verify_manifest
from mechagent.orchestrator.models import SolverRunSummary, TaskItem, TaskRunRecord, WorkflowResult
from mechagent.runtime.backup import backup_studio, restore_studio
from mechagent.runtime.store import JobStore
from mechagent.ui.result_archive import _node_groups, archive_workflow_results
from mechagent.ui.server import create_studio_app

_NODES = {"1": [0, 0, 0], "2": [1.0000001192092896, 0, 0], "3": [0, 1, 0], "4": [0, 0, 1]}


def _native_frame(
    increment: int, step: str, scale: float, *, incomplete: bool = False
) -> dict[str, Any]:
    return {
        "step_name": step,
        "frame_index": increment,
        "frame_role": "initial" if increment == 0 else "solution",
        "total_time": float(increment),
        "displacement": {
            "location": "node",
            "unit": "mm",
            "values": {
                label: [scale * int(label), 0.0, 0.0] for label in ("1", "2", "3") if incomplete
            }
            if incomplete
            else {label: [scale * int(label), 0.0, 0.0] for label in _NODES},
        },
        "stress": {
            "location": "integration_point",
            "source": "原生应力 S",
            "unit": "MPa",
            "values": {
                "1@ip1": [scale, 0.0, 0.0, 0.0, 0.0, 0.0],
            },
        },
    }


def _prepare_workflow(
    directory: Path, *, duplicate_frame: bool = False
) -> tuple[WorkflowResult, dict[str, Any]]:
    directory.mkdir(parents=True, exist_ok=True)
    inp = directory / "case.inp"
    inp.write_text(
        "*NODE\n1, 0, 0, 0\n2, 1.0000001, 0, 0\n3, 0, 1, 0\n4, 0, 0, 1\n"
        "*ELEMENT, TYPE=C3D4\n1, 1, 2, 3, 4\n",
        encoding="utf-8",
    )
    frames = [
        _native_frame(1, "unload", 0.0, incomplete=True),
        _native_frame(1, "load", 2.0),
        _native_frame(0, "load", 0.0),
    ]
    if duplicate_frame:
        frames.append(frames[1])
    solver = SolverRunSummary.from_mapping(
        {
            "success": True,
            "solver": "abaqus",
            "output_files": [str(inp)],
            "nodes": _NODES,
            "load_steps": [
                {"step_id": "load", "sequence": 1},
                {"step_id": "unload", "sequence": 2},
            ],
            "field_history": frames,
            "fields": {"stress": frames[0]["stress"]},
        }
    )
    workflow = WorkflowResult(
        success=True,
        request="线弹性验证",
        tasks=[
            TaskRunRecord(
                task=TaskItem(task_id="TASK_1", title="四面体", case_id="STATIC-SOLID"),
                solver_result=solver,
            )
        ],
    )
    summary = workflow.summary(include_solver_fields=False)
    summary["tasks"][0]["model_params"] = {
        "geometry": {
            "type": "solid",
            "dimensions": {
                "length": 1.0,
                "width": 1.0,
                "height": 1.0,
            },
        }
    }
    return workflow, summary


def test_job_recovers_analysis_frames_through_authorized_artifacts(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    source = JobStore(tmp_path / "source" / "jobs.sqlite3")
    job = source.submit("线弹性验证", False, config, max_queued=1, project_id="case-a")
    job_id = job["job_id"]
    claimed = source.claim(1)
    assert claimed and source.register(job_id, claimed["token"], 1, 1.0)
    directory = source.directory(job_id)
    workflow, summary = _prepare_workflow(directory)
    visual = archive_workflow_results(workflow, summary, directory)[0].to_dict()
    assert (
        "scene" not in visual
        and "field_history" not in summary["tasks"][0]["solver_result"]["values"]
    )
    archive = visual["archive"]
    assert [(f["step"], f["increment"], f["role"]) for f in archive["frames"]] == [
        (1, 0, "initial"),
        (1, 1, "solution"),
        (2, 1, "solution"),
    ]
    assert archive["frames"][2]["artifact"] is None
    assert source.finish(
        job_id,
        claimed["token"],
        "succeeded",
        record_evidence=True,
        result={
            "summary": summary,
            "visualizations": [visual],
        },
    )
    assert verify_manifest(directory / "manifest.json", require_provenance=True) == []
    backup_studio(source.database, tmp_path / "backup")
    database = restore_studio(tmp_path / "backup", tmp_path / "restored")
    restored = JobStore(database)
    artifact = archive["frames"][1]["artifact"]
    (restored.directory(job_id) / artifact).unlink()
    keys = {"reader": "test-case-a", "other": "test-case-b"}
    settings = StudioSettings(
        database=database,
        auth_required=True,
        auth_principals=[
            AuthPrincipalSettings(
                subject=subject,
                api_key_sha256=hashlib.sha256(token.encode()).hexdigest(),
                projects=[project],
            )
            for (subject, token), project in zip(keys.items(), ["case-a", "case-b"], strict=True)
        ],
    )
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        url = f"/api/v1/jobs/{job_id}"
        frame_url = f"{url}/artifacts/{artifact}"
        allowed = {"Authorization": "Bearer " + keys["reader"]}
        assert client.get(frame_url).status_code == 401
        assert (
            client.get(frame_url, headers={"Authorization": "Bearer " + keys["other"]}).status_code
            == 403
        )
        result = client.get(url, headers=allowed).json()["result"]
        assert result["visualizations"][0]["archive"] == archive
        mesh_response = client.get(f"{url}/artifacts/{archive['mesh_artifact']}", headers=allowed)
        assert mesh_response.status_code == 200
        mesh = mesh_response.json()
        assert all("fields" not in node and "displacement" not in node for node in mesh["nodes"])
        frame_response = client.get(frame_url, headers=allowed)
        assert frame_response.status_code == 200
        frame = frame_response.json()
        assert frame["mesh_sha256"] == hashlib.sha256(mesh_response.content).hexdigest()
        assert "nodes" not in frame and "elements" not in frame
        assert frame["displacements"][3] == [8.0, 0.0, 0.0]
        assert [field["key"] for field in frame["fields"]] == ["u_mag", "ux", "uy", "uz"]
        source_path = summary["tasks"][0]["solver_result"]["field_artifact"]
        fields_url = f"{url}/artifacts/{source_path}"
        full = client.get(fields_url, headers=allowed)
        assert full.is_success
        fields = full.json()
        # 索引按步排序，归档按适配器原始顺序写入；各范围须读取同一帧，包括缺少节点场的帧。
        for frame_index, expected_source_index in zip(archive["frames"], [2, 1, 0], strict=True):
            native = frame_index["native_fields"]
            assert native["artifact"] == source_path and native["field_keys"] == ["stress"]
            start, length = native["offset"], native["length"]
            requested = {"Range": f"bytes={start}-{start + length - 1}"}
            assert client.get(fields_url, headers=requested).status_code == 401
            raw = client.get(fields_url, headers={**allowed, **requested})
            assert raw.status_code == 206
            assert (
                raw.headers["content-range"]
                == f"bytes {start}-{start + length - 1}/{len(full.content)}"
            )
            assert raw.content == full.content[start : start + length]
            assert raw.json() == fields["field_history"][expected_source_index]
        assert not client.get(
            f"{url}/artifacts/results/0/frames/2.json", headers=allowed
        ).is_success


def test_ambiguous_frame_history_leaves_mesh_available(tmp_path: Path) -> None:
    workflow, summary = _prepare_workflow(tmp_path, duplicate_frame=True)
    archive = archive_workflow_results(workflow, summary, tmp_path)[0].to_dict()["archive"]
    assert archive["frames"] == [] and archive["diagnostic"]
    mesh = json.loads((tmp_path / archive["mesh_artifact"]).read_text(encoding="utf-8"))
    assert mesh["has_real_mesh"] and not mesh["has_real_results"]


@pytest.mark.parametrize("shifted", [False, True])
def test_calculix_sections_match_coordinates_without_label_order(shifted: bool) -> None:
    native = {
        "99": [0.0, -0.5, 0.0],
        "44": [1.0, -0.5, 0.0],
        "1": [0.0, 0.5, 0.0],
        "113": [1.1 if shifted else 1.0, 0.5, 0.0],
    }
    groups, projected = _node_groups(
        {7: (0.0, 0.0, 0.0), 3: (1.0, 0.0, 0.0)}, native, "beam", "calculix"
    )
    assert projected
    assert set(groups[7]) == {"1", "99"}
    assert set(groups[3]) == ({"44"} if shifted else {"44", "113"})
