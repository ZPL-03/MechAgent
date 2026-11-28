"""验证 CAD 源文件、面确认与作业对象的生命周期。"""

from __future__ import annotations

import base64
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import gmsh
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from pytest import MonkeyPatch

from mechagent import CADCaseInput, CADPreview, MechAgent
from mechagent.config import MechAgentConfig, StudioSettings
from mechagent.core.cad_mesh import cad_shared_faces
from mechagent.core.results import compute_case_digest, compute_physical_case_digest
from mechagent.evidence import verify_manifest
from mechagent.orchestrator.cad_case import MAX_CAD_BYTES, prepare_cad_case
from mechagent.runtime.backup import backup_studio, restore_studio, verify_backup
from mechagent.runtime.manager import JobManager
from mechagent.runtime.store import IdempotencyError, JobInput, JobStore
from mechagent.ui.server import create_studio_app


def _write_brep(source: Path, *, second_solid: bool = False, shared: bool = False) -> Path:
    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("stock")
        occ = gmsh.model.occ
        left = occ.addBox(0, 0, 0, 20, 10, 10)
        if second_solid:
            right = occ.addBox(20, 0, 0, 10, 10, 10)
            if shared:
                occ.fragment([(3, left)], [(3, right)])
        occ.synchronize()
        gmsh.write(str(source))
    finally:
        gmsh.finalize()
    return source


@pytest.fixture
def solid(tmp_path: Path) -> Path:
    return _write_brep(tmp_path / "stock.brep")


def _case(preview: CADPreview) -> dict[str, Any]:
    faces = {region.name: region.topology_ids for region in preview.geometry.region_candidates}
    return {
        "case_id": "TEST-CAD",
        "source": preview.source.model_dump(mode="json"),
        "material": {"E": 200_000, "nu": 0.3, "rho": 7.85e-9},
        "seed_size": 4,
        "load": {"type": "force", "direction": [1, 0, 0], "magnitude": 100},
        "fixed_faces": faces["x_min"],
        "loaded_faces": faces["x_max"],
    }


def test_prepare_binds_reimported_faces_and_rejects_stale_bytes(solid: Path) -> None:
    settings = MechAgentConfig()
    preview = MechAgent(settings).inspect_cad(solid)
    case = CADCaseInput.model_validate(_case(preview))
    assert "cad_partition" not in case.canonical_json()
    assert "load_steps" not in case.canonical_json()
    prepared = prepare_cad_case(case, solid, settings)
    assert prepared.case.execution_ready
    assert len(prepared.case.load_steps) == 1
    assert prepared.case.load_steps[0].load_scale == 1
    assert prepared.mesher == "gmsh-cad-inp"
    assert prepared.case.model.metadata["cad_geometry"]["source_path"] == str(solid.resolve())
    assert prepared.case.regions["fixed"].topology_ids == list(case.fixed_faces)
    assert prepared.case.regions["loaded"].part_ids == [preview.geometry.parts[0].part_id]
    # 同一源文件跨工作目录运行时，完整案例身份保留路径，物理身份只绑定内容。
    equivalent = solid.with_name("copy.brep")
    equivalent.write_bytes(solid.read_bytes())
    copied = prepare_cad_case(case, equivalent, settings).case
    mesh = solid.with_suffix(".inp")
    mesh_identity = "a" * 64
    first = prepared.case.model_copy(
        update={"model": prepared.case.model.model_copy(update={"mesh_file": mesh})}
    )
    second = copied.model_copy(
        update={"model": copied.model.model_copy(update={"mesh_file": mesh.with_name("copy.inp")})}
    )
    assert compute_case_digest(first) != compute_case_digest(second)
    assert compute_physical_case_digest(first, input_mesh_sha256=mesh_identity) == (
        compute_physical_case_digest(second, input_mesh_sha256=mesh_identity)
    )
    assert compute_physical_case_digest(first, input_mesh_sha256=mesh_identity) != (
        compute_physical_case_digest(second, input_mesh_sha256="b" * 64)
    )
    solid.write_bytes(solid.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        prepare_cad_case(case, solid, settings)


@pytest.mark.parametrize("multistep", [False, True], ids=["default", "multistep"])
def test_cad_upload_authorization_exact_confirmation_and_restore(
    tmp_path: Path, solid: Path, monkeypatch: MonkeyPatch, multistep: bool
) -> None:
    # 使用持久队列而不启动求解器，覆盖取消前后的输入引用。
    monkeypatch.setattr(JobManager, "start", lambda _self: None)
    config = tmp_path / "studio.json"
    config.write_text("{}", encoding="utf-8")
    database = tmp_path / "runtime/jobs.sqlite3"
    settings = StudioSettings(
        database=database,
        auth_required=True,
        auth_subject="test-runner",
        auth_roles=["runner"],
        auth_projects=["cae"],
        auth_organization="lab",
        auth_api_key_sha256=hashlib.sha256(b"test-cad-key").hexdigest(),
    )
    auth = {"Authorization": "Bearer test-cad-key"}
    headers = {**auth, "Idempotency-Key": "cad-submit"}
    raw = solid.read_bytes()
    upload = base64.b64encode(raw).decode("ascii")
    scope = {"project_id": "cae", "organization": "lab"}
    request = {**scope, "format": "brep", "content_base64": upload}
    with TestClient(create_studio_app(config, studio_settings=settings)) as client:
        assert client.post("/api/v1/cad/inspect", json=request).status_code == 401
        assert (
            client.post(
                "/api/v1/cad/inspect", json={**request, "organization": "other"}, headers=auth
            ).status_code
            == 403
        )
        inspected = client.post("/api/v1/cad/inspect", json=request, headers=auth)
        assert inspected.status_code == 200
        assert str(tmp_path) not in inspected.text and "source_path" not in inspected.json()
        preview = CADPreview.model_validate(inspected.json())
        assert preview.source.sha256 == hashlib.sha256(raw).hexdigest()
        assert preview.geometry.solid_count == 1 and preview.geometry.face_count == 6
        assert not preview.solve_blockers
        # 关闭曲面接口扩展时，严格模型读取既有响应；开启时，面标识必须一致。
        tessellated = client.post(
            "/api/v1/cad/inspect", json={**request, "include_surface": True}, headers=auth
        )
        assert tessellated.status_code == 200
        surface_response = tessellated.json()
        assert surface_response["source"] == inspected.json()["source"]
        assert surface_response["geometry"] == inspected.json()["geometry"]
        assert surface_response["surface_diagnostic"] is None
        surface = surface_response["surface"]
        assert surface["schema_version"] == 1
        assert set(surface["faces"]) == set(preview.geometry.parts[0].face_ids)
        # 每个三角片必须落在其 CAD 面的包围盒内，且引用该预览的有效顶点。
        for face in (
            entity for entity in preview.geometry.topology_entities if entity.dimension == 2
        ):
            triangles = surface["faces"][face.stable_id]
            assert triangles
            for triangle in triangles:
                assert len(set(triangle)) == 3
                for index in triangle:
                    assert 0 <= index < len(surface["vertices"])
                    point = surface["vertices"][index]
                    assert all(
                        lower - 1e-9 <= coordinate <= upper + 1e-9
                        for coordinate, lower, upper in zip(
                            point, face.bbox_min, face.bbox_max, strict=True
                        )
                    )
        store = JobStore(database)
        assert store.prune_artifacts(older_than=time.time() + 1) == []
        case = _case(preview)
        if multistep:
            case["load_steps"] = [
                {"step_id": "release", "sequence": 2, "load_scale": 0, "duration": 0.5},
                {"step_id": "load", "sequence": 1, "duration": 0.25},
            ]
        body = {**scope, "case": case, "content_base64": upload}
        for changed in (
            {**case, "source": {**case["source"], "sha256": "0" * 64}},
            {**case, "source": {**case["source"], "topology_digest": "0" * 64}},
            {**case, "loaded_faces": [preview.geometry.parts[0].edge_ids[0]]},
            {**case, "loaded_faces": case["fixed_faces"]},
            {**case, "metadata": {"source_path": "other.brep"}},
            {**case, "seed_size": 0.01},
        ):
            failure = client.post("/api/v1/cad/jobs", json={**body, "case": changed}, headers=auth)
            assert failure.status_code == 422
            assert "other.brep" not in failure.text
        assert not client.get("/api/v1/jobs", params=scope, headers=auth).json()["jobs"]
        if multistep:
            # 0.3 mm 的包围盒划分约为 77,452 格，单步可提交，两步超出配额。
            dense = {**case, "seed_size": 0.3}
            assert (
                client.post(
                    "/api/v1/cad/jobs", json={**body, "case": dense}, headers=auth
                ).status_code
                == 422
            )
        queued = client.post("/api/v1/cad/jobs", json=body, headers=headers)
        assert queued.status_code == 202
        job_id = queued.json()["job_id"]
        assert queued.json()["status"] == "queued" and not queued.json()["use_llm_agents"]
        assert store.list_artifacts(job_id)[0]["sha256"] == preview.source.sha256
        assert not store.directory(job_id).exists()
        assert (
            client.post("/api/v1/cad/jobs", json=body, headers=headers).json()["job_id"] == job_id
        )
        if multistep:
            unload, load = case["load_steps"]
            reordered = {**body, "case": {**case, "load_steps": [load, unload]}}
            assert (
                client.post("/api/v1/cad/jobs", json=reordered, headers=headers).json()["job_id"]
                == job_id
            )
            update = {"load_steps": [{**unload, "duration": 1}, load]}
        else:
            update = {"load_steps": [{"step_id": "step-1", "load_scale": 0.5}]}
        changed = {**body, "case": {**case, **update}}
        assert client.post("/api/v1/cad/jobs", json=changed, headers=headers).status_code == 409

        url = f"/api/v1/jobs/{job_id}"
        assert client.get(f"{url}/artifacts", headers=auth).status_code == 409
        assert client.post(f"{url}/cancel", headers=auth).json()["status"] == "cancelled"
        evidence = client.get(f"{url}/evidence", headers=auth).json()
        assert evidence["valid"]
        assert any(
            item["path"] == preview.source.artifact_path and item["sha256"] == preview.source.sha256
            for item in evidence["manifest"]["artifacts"]
        )
    assert preview.source.sha256 not in store.prune_artifacts(older_than=time.time() + 1)
    snapshot = backup_studio(database, tmp_path / "backup")
    assert not verify_backup(snapshot)
    restored_path = restore_studio(snapshot, tmp_path / "restore")
    restored = JobStore(restored_path)
    original_case = CADCaseInput.model_validate_json(restored.get(job_id)["case_input_json"])
    assert original_case == CADCaseInput.model_validate(case)
    if multistep:
        assert original_case.load_steps is not None
        assert [step.step_id for step in original_case.load_steps] == ["load", "release"]
        prepared = prepare_cad_case(original_case, solid, MechAgentConfig())
        assert [step.load_scale for step in prepared.case.load_steps] == [1.0, 0.0]
        assert [step.duration for step in prepared.case.load_steps] == [0.25, 0.5]
        inspection = prepared.inspection()
        assert inspection["mesh"]["max_nodes"] == 50_000
        assert inspection["mesh"]["max_elements"] == 250_000
        assert inspection["output_budget"] == {
            "estimated_frames": 2,
            "estimated_node_frames": None,
            "node_frame_limit": 100_000,
            "element_frame_limit": 500_000,
        }
        dense_case = CADCaseInput.model_validate({**original_case.model_dump(), "seed_size": 0.3})
        with pytest.raises(ValueError, match="节点帧上限 100000"):
            prepare_cad_case(dense_case, solid, MechAgentConfig())
        expanded = MechAgentConfig.model_validate({"output": {"static_node_frame_limit": 160_000}})
        dense = prepare_cad_case(dense_case, solid, expanded).inspection()
        assert dense["mesh"]["max_nodes"] == 80_000
        assert dense["mesh"]["max_elements"] == 250_000
    restored_source = restored.directory(job_id) / preview.source.artifact_path
    restored_source.unlink()
    restored_settings = settings.model_copy(update={"database": restored_path})
    with TestClient(create_studio_app(config, studio_settings=restored_settings)) as client:
        downloaded = client.get(f"{url}/artifacts/{preview.source.artifact_path}", headers=auth)
        assert downloaded.status_code == 200 and downloaded.content == raw
        assert not verify_manifest(restored.directory(job_id) / "manifest.json")
        retried = client.post(f"{url}/retry", headers=auth)
        assert retried.status_code == 202 and retried.json()["parent_job_id"] == job_id
        assert retried.json()["job_id"] != job_id
        copied = restored.list_artifacts(retried.json()["job_id"])
        assert [item["sha256"] for item in copied] == [preview.source.sha256]


@pytest.mark.parametrize(
    ("steps", "message"),
    [
        ([], "at least 1 item"),
        ([{"step_id": f"step-{i}", "sequence": i} for i in range(1, 18)], "at most 16 items"),
        ([{"sequence": 2}], "连续编号"),
        ([{"step_id": "load"}, {"step_id": "LOAD", "sequence": 2}], "必须唯一"),
        ([{"nlgeom": True}], "线弹性静力"),
        ([{"increments": 2}], "单个求解增量"),
        ([{"load_case": "OTHER"}], "载荷类型"),
        ([{"load_scale": 1e308}], "有限数值"),
        ([{"duration": 1e50}, {"step_id": "second", "sequence": 2}], "严格递增"),
        ([{"result_fields": ["U"]}], "不能按步指定"),
    ],
)
def test_cad_rejects_invalid_static_steps(
    solid: Path, steps: list[dict[str, Any]], message: str
) -> None:
    preview = MechAgent(MechAgentConfig()).inspect_cad(solid)
    with pytest.raises(ValidationError, match=message):
        CADCaseInput.model_validate({**_case(preview), "load_steps": steps})


def test_cad_partition_checks_joint_faces_and_materials_before_enqueue(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """连通、确认和区域归属须在作业进入队列前成立。"""

    source = _write_brep(tmp_path / "partition.brep", second_solid=True, shared=True)
    config = MechAgentConfig()
    preview = MechAgent(config).inspect_cad(source)
    assert not preview.solve_blockers and preview.geometry.solid_count == 2
    topology = {entity.stable_id: entity for entity in preview.geometry.topology_entities}
    shared = cad_shared_faces(topology)
    (shared_face,) = shared
    parts = [part.part_id for part in preview.geometry.parts]
    faces = {region.name: region.topology_ids for region in preview.geometry.region_candidates}
    case = {
        **_case(preview),
        "fixed_faces": faces["y_min"],
        "cad_partition": {
            "materials": {parts[0]: None, parts[1]: {"E": 80_000, "nu": 0, "rho": 2.7e-9}},
            "shared_face_ids": [shared_face],
        },
    }
    selection = CADCaseInput.model_validate(case)
    prepared = prepare_cad_case(selection, source, config)
    assert prepared.case.regions["fixed"].part_ids == sorted(parts)
    assert len(prepared.case.regions["loaded"].part_ids) == 1
    assert prepared.case.model.cad_partition == selection.cad_partition

    # 使用队列入口核对无效证据不会留下作业或对象。
    monkeypatch.setattr(JobManager, "start", lambda _self: None)
    config_path = tmp_path / "studio.json"
    config_path.write_text("{}", encoding="utf-8")
    settings = StudioSettings(database=tmp_path / "runtime/jobs.sqlite3")
    store = JobStore(settings.database)
    body = {"case": case, "content_base64": base64.b64encode(source.read_bytes()).decode("ascii")}
    partition = case["cad_partition"]
    assert isinstance(partition, dict)
    with TestClient(create_studio_app(config_path, studio_settings=settings)) as client:
        for changed, reason in (
            ({**case, "cad_partition": None}, "必须确认共享面"),
            (
                {
                    **case,
                    "cad_partition": {**partition, "materials": {parts[0]: None, "other": None}},
                },
                "每个三维实体",
            ),
            (
                {**case, "cad_partition": {**partition, "shared_face_ids": faces["x_min"]}},
                "全部共享面",
            ),
            ({**case, "loaded_faces": [shared_face]}, "外部面 ID"),
        ):
            denied = client.post("/api/v1/cad/jobs", json={**body, "case": changed})
            assert denied.status_code == 422
            assert reason in denied.json()["detail"]
        assert not client.get("/api/v1/jobs").json()["jobs"]
        assert store.prune_artifacts(older_than=time.time() + 1) == []
        queued = client.post("/api/v1/cad/jobs", json=body)
        assert queued.status_code == 202
        row = store.get(queued.json()["job_id"])
        assert CADCaseInput.model_validate_json(row["case_input_json"]) == selection


def test_coincident_faces_without_shared_topology_cannot_form_a_cad_domain(tmp_path: Path) -> None:
    source = _write_brep(tmp_path / "coincident.brep", second_solid=True)
    settings = MechAgentConfig()
    preview = MechAgent(settings).inspect_cad(source)
    assert preview.geometry.solid_count == 2
    assert preview.geometry.face_count == 12
    assert preview.validation.execution_ready
    assert any("共享面连成同一求解域" in blocker for blocker in preview.solve_blockers)
    with pytest.raises(ValueError, match="共享面连成同一求解域"):
        prepare_cad_case(CADCaseInput.model_validate(_case(preview)), source, settings)


def test_cad_ingress_limits_body_before_native_import(tmp_path: Path) -> None:
    config = tmp_path / "studio.json"
    config.write_text("{}", encoding="utf-8")
    app = create_studio_app(config, studio_settings=StudioSettings(database=tmp_path / "jobs.db"))
    with TestClient(app) as client:
        url = "/api/v1/cad/inspect"
        assert client.post(url, content=b"xxxx").status_code == 415
        assert (
            client.post(url, json={"format": "step", "content_base64": "!!!!"}).status_code == 422
        )
        assert (
            client.post(url, json={"format": "step", "content_base64": "bW9kZWw="}).status_code
            == 422
        )
        data = iter([b" " * (1024 * 1024)] * 12)
        assert (
            client.post(url, content=data, headers={"Content-Type": "application/json"}).status_code
            == 413
        )
        oversized = base64.b64encode(b"a" * (MAX_CAD_BYTES + 1)).decode("ascii")
        rejected = client.post(url, json={"format": "step", "content_base64": oversized})
        assert rejected.status_code in (413, 422)


def test_object_write_pins_input_without_holding_queue_transaction(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "jobs.db")
    config = tmp_path / "studio.json"
    config.write_text("{}", encoding="utf-8")
    input_file = JobInput("inputs/source.step", b"cad source")
    object_written, allow_return = Event(), Event()
    put_bytes = store.artifacts.put_bytes

    def slow_write(content: bytes) -> str:
        digest = put_bytes(content)
        object_written.set()
        if not allow_return.wait(5):
            raise TimeoutError("测试对象写入屏障等待超时。")
        return digest

    monkeypatch.setattr(store.artifacts, "put_bytes", slow_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(
            store.submit,
            "CAD",
            False,
            config,
            max_queued=4,
            idempotency_key="cad",
            input_file=input_file,
        )
        try:
            assert object_written.wait(2)
            # 同一对象可见，尚未有可领取作业；保留标记使清理跳过该对象。
            assert store.claim(1) is None
            assert store.prune_artifacts(older_than=time.time() + 1) == []
        finally:
            allow_return.set()
        job = pending.result(timeout=5)
    assert (
        store.list_artifacts(job["job_id"])[0]["sha256"]
        == hashlib.sha256(input_file.content).hexdigest()
    )
    with pytest.raises(IdempotencyError, match="不同作业输入"):
        store.submit(
            "CAD",
            False,
            config,
            max_queued=4,
            idempotency_key="cad",
            input_file=JobInput("inputs/source.step", b"different source"),
        )
