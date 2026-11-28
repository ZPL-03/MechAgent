"""核对离线比较使用的 CAD 归档、实际求解输入与原生结果。"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from mechagent.core.cad_mesh import CAD_INPUT_MESH_SHA256, CADStaticBoundaries, prepare_cad_static
from mechagent.core.models import ElementType, SimulationCase
from mechagent.core.results import (
    compute_cad_continuum_digest,
    compute_cad_physics_digest,
    compute_physical_case_digest,
    validate_cad_result_mesh,
)
from mechagent.evidence import sha256, verify_manifest


@dataclass(frozen=True)
class CADResultArchive:
    """从同一份清单读取的原生结果和已核对的输入网格。"""

    summary: dict[str, Any]
    result: dict[str, Any]
    mesh: CADStaticBoundaries
    case: SimulationCase


def read_cad_result_archive(path: Path, backend: str, min_quality: float) -> CADResultArchive:
    """允许从总体评价失败的归档读取仍有完整证据的后端结果。"""

    if backend not in ("abaqus", "calculix") or not 0.0 < min_quality <= 1.0:
        raise ValueError("归档校验要求受支持的后端和 (0, 1] 内的质量阈值。")
    manifest_sha256 = sha256(path)
    errors = verify_manifest(path, require_provenance=True)
    if errors:
        raise ValueError("; ".join(errors))
    manifest = _load_json_object(path, manifest_sha256)
    artifacts = {item["path"]: item["sha256"] for item in manifest["artifacts"]}
    source_digest = manifest["source_sha256"]
    source_file = _archive_filename(manifest["source"])
    if source_file not in artifacts or source_digest != artifacts[source_file]:
        raise ValueError("CAD 源文件摘要与清单产物不一致。")

    discretization = manifest.get("abaqus_discretization") if backend == "abaqus" else None
    archive_case = discretization if discretization is not None else manifest
    mesh = archive_case["mesh"]
    mesh_dir = "abaqus-mesh" if discretization is not None else "mesh"
    mesh_file = f"{mesh_dir}/{_archive_filename(mesh['file'])}"
    mesh_sha256 = artifacts.get(mesh_file)
    if not mesh_sha256 or mesh["sha256"] != mesh_sha256:
        raise ValueError("CAD 网格摘要与清单产物不一致。")
    metadata = mesh["metadata"]
    quality = mesh["quality"]["min_sicn"]
    if (
        metadata["quality_metric"] != "min_sicn"
        or metadata["direct_cad"] is not True
        or type(quality) not in (int, float)
        or not math.isfinite(quality)
        or not min_quality <= quality <= 1.0
    ):
        raise ValueError("CAD 网格未满足 minSICN 质量阈值。")

    case = SimulationCase.model_validate(archive_case["case"])
    min_det = mesh["quality"].get("min_det_jac_mm3")
    if case.model.mesh.element_type is ElementType.C3D10 and (
        type(min_det) not in (int, float) or not math.isfinite(min_det) or min_det <= 0.0
    ):
        raise ValueError("CAD 二次网格缺少正的最小雅可比行列式。")
    continuum = compute_cad_continuum_digest(case)
    physics = compute_cad_physics_digest(case)
    if continuum is None or case.model.metadata["cad_geometry"]["source_sha256"] != source_digest:
        raise ValueError("案例连续模型与 CAD 来源不一致。")
    version = manifest["provenance"]["tools"][backend]["version"]
    if not isinstance(version, str) or not version or version == "unavailable":
        raise ValueError("清单缺少可确认的求解器版本。")
    result_path = manifest["result_artifacts"][backend]
    if not isinstance(result_path, str) or result_path not in artifacts:
        raise ValueError("独立结果未列入清单。")
    result = _load_json_object(path.parent / result_path, artifacts[result_path])
    solver_input = f"{backend}/{_archive_filename(result['job_name'])}.inp"
    if (
        result.get("success") is not True
        or result.get("solver_version") != version
        or solver_input not in artifacts
        or result.get("input_sha256") != artifacts[solver_input]
        or result.get("cad_mesh_sha256") != mesh_sha256
        or result.get("cad_continuum_digest") != continuum
        or result.get("load_steps") != [step.model_dump(mode="json") for step in case.load_steps]
    ):
        raise ValueError("结果与求解输入、分析步、连续模型或网格身份不一致。")
    # 只含连续模型摘要的归档可用于同族比较；跨族摘要绑定完整物理身份。
    if "cad_physics_digest" in result and (
        result["cad_physics_digest"] != physics
        or result.get("physical_case_digest")
        != compute_physical_case_digest(case, input_mesh_sha256=mesh_sha256)
    ):
        raise ValueError("结果与案例的 CAD 物理身份不一致。")
    # 归档可移动；使用清单校验过的本地网格，不依赖执行时的绝对路径。
    model = case.to_step_model_params(case.load_steps[0].step_id)
    bound = prepare_cad_static(model.model_copy(update={"mesh_file": path.parent / mesh_file}))
    # 除了头部摘要，还核对编译到 INP 中的实际网格内容。
    deck = _verified_bytes(path.parent / solver_input, artifacts[solver_input]).decode("utf-8")
    deck_lines = deck.splitlines()
    if (
        bound.mesh_sha256 != mesh_sha256
        or deck_lines[:1] != ["*HEADING"]
        or deck_lines[2:3] != [CAD_INPUT_MESH_SHA256 + mesh_sha256]
        or deck_lines[3 : 3 + len(bound.mesh_lines)] != bound.mesh_lines
    ):
        raise ValueError("已执行 INP 中的网格与归档的 CAD 网格不一致。")
    validate_cad_result_mesh(result, bound)
    summary = {
        "manifest": str(path),
        "backend": backend,
        "archive": path.parent.name,
        "manifest_sha256": manifest_sha256,
        "result_path": result_path,
        "result_sha256": artifacts[result_path],
        "input_sha256": artifacts[solver_input],
        "source_sha256": source_digest,
        "cad_continuum_digest": continuum,
        "cad_physics_digest": result.get("cad_physics_digest"),
        "mesh_sha256": mesh_sha256,
        "mesh_digest": result.get("mesh_digest"),
        "mesh_spec": case.model.mesh.model_dump(mode="json"),
        "element_count": len(result["elements"]),
        "min_sicn": quality,
        **({"min_det_jac_mm3": min_det} if min_det is not None else {}),
        "volume_optimization": metadata.get("volume_optimization"),
        "solver_version": version,
    }
    return CADResultArchive(summary, result, bound, case)


def _archive_filename(path: object) -> str:
    if not isinstance(path, str) or not (name := PurePosixPath(path.replace("\\", "/")).name):
        raise ValueError("归档文件路径无效。")
    return name


def _verified_bytes(path: Path, digest: str) -> bytes:
    # 核对实际参与比较的字节，避免使用目录校验之后变动的文件。
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"文件与已校验的摘要不一致：{path}")
    return raw


def _load_json_object(path: Path, digest: str) -> dict[str, Any]:
    value = json.loads(_verified_bytes(path, digest))
    if not isinstance(value, dict):
        raise ValueError(f"JSON 必须是对象：{path}")
    return value
