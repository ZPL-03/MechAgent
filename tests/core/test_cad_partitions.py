"""共节点材料分区的 CAD 回读、网格归属与求解输入门禁。"""

from __future__ import annotations

import json
from pathlib import Path

import gmsh
import pytest

from mechagent.config import MechAgentConfig
from mechagent.core.adapters import AbaqusAdapter, CalculiXAdapter
from mechagent.core.cad_mesh import prepare_cad_static
from mechagent.core.exceptions import SolverError
from mechagent.core.models import (
    CADPartitionSpec,
    ElementType,
    MaterialSpec,
    ModelParams,
    UnitSystem,
)
from mechagent.core.results import (
    compute_cad_continuum_digest,
    compute_cad_physics_digest,
    compute_case_digest,
    compute_physical_case_digest,
)
from mechagent.core.solver import SolverConfig
from mechagent.orchestrator.agents import GeometryAgent
from mechagent.orchestrator.agents.mesh import MeshAgent


def _write_two_solids(path: Path, *, share_face: bool) -> None:
    gmsh.initialize(interruptible=False)
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("two_solids")
        left = gmsh.model.occ.addBox(0, 0, 0, 12, 5, 5)
        right = gmsh.model.occ.addBox(12, 0, 0, 8, 5, 5)
        if share_face:
            gmsh.model.occ.fragment([(3, left)], [(3, right)])
        gmsh.model.occ.synchronize()
        gmsh.write(str(path))
    finally:
        gmsh.finalize()


def _model(path: Path) -> ModelParams:
    config = MechAgentConfig()
    geometry = GeometryAgent(config, path.parent / "cad")
    model = geometry.to_model_params(path, "材料钢，左端固定，右端承受10MPa轴向拉伸")
    mesh = model.mesh.model_copy(update={"element_type": ElementType.C3D4, "seed_size": 1.8})
    return model.model_copy(update={"mesh": mesh})


def _declare_partition(model: ModelParams, face_id: str | None = None) -> ModelParams:
    parts = sorted(model.metadata["cad_geometry"]["parts"], key=lambda part: part["bbox_min"][0])
    if face_id is None:
        shared = set(parts[0]["face_ids"]) & set(parts[1]["face_ids"])
        assert len(shared) == 1
        (face_id,) = shared
    partition = CADPartitionSpec(
        shared_face_ids=[face_id],
        materials={
            parts[0]["part_id"]: None,
            parts[1]["part_id"]: MaterialSpec(E=72000.0, nu=0.2, rho=2.7e-9),
        },
    )
    return ModelParams.model_validate({**model.model_dump(), "cad_partition": partition})


@pytest.fixture(scope="module")
def partition_model(tmp_path_factory: pytest.TempPathFactory) -> ModelParams:
    folder = tmp_path_factory.mktemp("cad-shared-brep")
    source = folder / "conformal.brep"
    _write_two_solids(source, share_face=True)
    return _declare_partition(_model(source))


@pytest.fixture(scope="module")
def partition_mesh(
    partition_model: ModelParams, tmp_path_factory: pytest.TempPathFactory
) -> ModelParams:
    folder = tmp_path_factory.mktemp("cad-partition-mesh")
    result = MeshAgent(MechAgentConfig(), folder).generate(partition_model)
    assert result.success, result.error_message
    assert result.mesh_file is not None
    assert result.provenance is not None
    assert result.provenance.connection_semantics == "shared_nodes"
    assert len(result.provenance.shared_face_ids) == 1
    return partition_model.model_copy(update={"mesh_file": result.mesh_file})


@pytest.mark.parametrize("element_type", [ElementType.C3D4, ElementType.C3D10])
def test_shared_brep_solids_compile_distinct_sections_with_complete_membership(
    partition_mesh: ModelParams, tmp_path: Path, element_type: ElementType
) -> None:
    if element_type is ElementType.C3D10:
        model = partition_mesh.model_copy(
            update={"mesh": partition_mesh.mesh.model_copy(update={"element_type": element_type})}
        )
        generated = MeshAgent(MechAgentConfig(), tmp_path / "quadratic").generate(model)
        assert generated.success, generated.error_message
        assert generated.metadata["face_map_schema_version"] == 3
        assert generated.quality["min_det_jac_mm3"] > 0.0
        partition_mesh = model.model_copy(update={"mesh_file": generated.mesh_file})
    cad = partition_mesh.metadata["cad_geometry"]
    assert cad["geometry_validation"]["execution_ready"] is True
    boundary = prepare_cad_static(partition_mesh)
    assembly = boundary.assembly
    assert assembly is not None
    assert len(assembly.interfaces) == 1
    assert {len(face) for faces in assembly.interfaces.values() for face in faces} == {
        6 if element_type is ElementType.C3D10 else 3
    }
    all_labels = [label for labels in assembly.element_ids_by_part.values() for label in labels]
    assert sorted(all_labels) == sorted(boundary.elements)
    nodes_by_part = [
        {node for label in labels for node in boundary.elements[label]}
        for labels in assembly.element_ids_by_part.values()
    ]
    interface_nodes = {
        node for faces in assembly.interfaces.values() for face in faces for node in face
    }
    assert set.intersection(*nodes_by_part) == interface_nodes
    assert {boundary.nodes[node][0] for node in interface_nodes} == {12.0}
    decks = []
    for name, adapter in (("ccx", CalculiXAdapter), ("abaqus", AbaqusAdapter)):
        solver = adapter(SolverConfig(work_dir=tmp_path / name))
        deck = solver.generate_input(partition_mesh).read_text(encoding="utf-8")
        decks.append(deck)
        for index, part in enumerate(sorted(assembly.element_ids_by_part), start=1):
            group, material_name = f"CAD_PART_{index}", f"CAD_MAT_{index}"
            group_rows = deck.split(f"*ELSET, ELSET={group}\n", 1)[1].split("*", 1)[0]
            assert [int(field) for field in group_rows.replace("\n", ",").split(",") if field] == (
                assembly.element_ids_by_part[part]
            )
            material = boundary.materials_by_part[part]
            assert (
                f"*MATERIAL, NAME={material_name}\n*ELASTIC\n{material.E:g}, {material.nu:g}"
                in deck
            )
            assert f"*SOLID SECTION, ELSET={group}, MATERIAL={material_name}" in deck
        assert "*SOLID SECTION, ELSET=EALL" not in deck
    assert decks[0].split("*STEP", 1)[0] == decks[1].split("*STEP", 1)[0]


def test_each_partition_material_uses_case_units_and_affects_physical_digest(
    partition_model: ModelParams,
) -> None:
    case = partition_model.to_simulation_case(provenance_confidence=1.0)
    assert case.model.cad_partition is not None
    unit_case = case.model_copy(update={"units": UnitSystem(stress="GPa", density="kg/m^3")})
    normalized = unit_case.to_model_params()
    assert normalized.cad_partition is not None
    original = case.model.cad_partition.materials_by_part(case.model.material)
    for part, material in normalized.cad_partition.materials_by_part(normalized.material).items():
        assert pytest.approx(original[part].E * 1000.0) == material.E
        assert material.rho == pytest.approx(original[part].rho * 1.0e-12, abs=0.0)
        assert material.nu == original[part].nu
    restored = type(case).model_validate_json(case.model_dump_json())
    assert compute_case_digest(restored) == compute_case_digest(case)
    changed = case.model.cad_partition.model_copy(
        update={
            "materials": {
                part: material.model_copy(update={"E": 90000.0})
                for part, material in original.items()
            }
        }
    )
    changed_case = case.model_copy(
        update={"model": case.model.model_copy(update={"cad_partition": changed})}
    )
    assert compute_physical_case_digest(changed_case) != compute_physical_case_digest(case)
    assert compute_cad_continuum_digest(changed_case) != compute_cad_continuum_digest(case)
    assert compute_cad_physics_digest(changed_case) != compute_cad_physics_digest(case)


def test_continuum_digest_separates_discretization_from_cad_and_load_identity(
    partition_mesh: ModelParams,
) -> None:
    case = partition_mesh.to_simulation_case(provenance_confidence=1.0)
    original = compute_cad_continuum_digest(case)
    assert original is not None
    cad = case.model.metadata["cad_geometry"]
    relocated = case.model.model_copy(
        update={
            "mesh_file": Path("other/grid.inp"),
            "mesh": case.model.mesh.model_copy(update={"seed_size": 1.2}),
            "metadata": {
                **case.model.metadata,
                "cad_geometry": {**cad, "source_path": "other/part.brep"},
            },
        }
    )
    independent = case.model_copy(update={"model": relocated})
    assert compute_physical_case_digest(independent) != compute_physical_case_digest(case)
    assert compute_cad_continuum_digest(independent) == original
    physics = compute_cad_physics_digest(case)
    quadratic = relocated.model_copy(
        update={"mesh": relocated.mesh.model_copy(update={"element_type": ElementType.C3D10})}
    )
    different_family = independent.model_copy(update={"model": quadratic})
    assert compute_cad_continuum_digest(different_family) != original
    assert physics is not None and compute_cad_physics_digest(different_family) == physics
    changed_source = relocated.model_copy(
        update={
            "metadata": {**relocated.metadata, "cad_geometry": {**cad, "source_sha256": "0" * 64}},
        }
    )
    assert (
        compute_cad_continuum_digest(case.model_copy(update={"model": changed_source})) != original
    )
    assert compute_cad_physics_digest(case.model_copy(update={"model": changed_source})) != physics
    changed_step = case.load_steps[0].model_copy(update={"load_scale": 0.5})
    assert (
        compute_cad_physics_digest(case.model_copy(update={"load_steps": [changed_step]}))
        != physics
    )
    assert (
        compute_cad_continuum_digest(case.model_copy(update={"load_steps": [changed_step]}))
        != original
    )


def test_shared_faces_without_case_declaration_remain_inspection_only(
    partition_model: ModelParams, tmp_path: Path
) -> None:
    model = partition_model.model_copy(update={"cad_partition": None})
    mesh = MeshAgent(MechAgentConfig(), tmp_path / "inspection").generate(model)
    assert mesh.success and mesh.provenance is not None, mesh.error_message
    assert mesh.provenance.connection_semantics == "shared_faces_unbound"
    assert mesh.provenance.shared_face_ids
    with pytest.raises(SolverError, match="材料分区"):
        CalculiXAdapter(SolverConfig(work_dir=tmp_path / "ccx")).generate_input(
            model.model_copy(update={"mesh_file": mesh.mesh_file})
        )


@pytest.mark.parametrize("suffix", ["brep", "step"])
def test_coincident_independent_solids_do_not_infer_connections(
    suffix: str, tmp_path: Path
) -> None:
    source = tmp_path / f"coincident.{suffix}"
    _write_two_solids(source, share_face=False)
    model = _model(source)
    mesh = MeshAgent(MechAgentConfig(), tmp_path / "inspection").generate(model)
    assert mesh.success and mesh.provenance is not None, mesh.error_message
    assert mesh.provenance.connection_semantics == "unconnected_parts"
    assert not mesh.provenance.shared_face_ids
    face = model.metadata["cad_geometry"]["parts"][0]["face_ids"][0]
    invalid = MeshAgent(MechAgentConfig(), tmp_path / "invalid").generate(
        _declare_partition(model, face)
    )
    assert not invalid.success and invalid.mesh_file is None
    assert ("共享面" if suffix == "brep" else "BREP") in (invalid.error_message or "")


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("incomplete", "未分配"),
        ("duplicate", "重复分配"),
        ("interface_missing", "未归属于共享 CAD 面"),
        ("interface_repeated", "面片归属或两侧邻接无效"),
    ],
)
def test_solver_rejects_corrupted_partition_records(
    partition_mesh: ModelParams, tmp_path: Path, fault: str, message: str
) -> None:
    assert partition_mesh.mesh_file is not None
    prefix = "** MECHAGENT_CAD_BOUNDARIES "
    lines = partition_mesh.mesh_file.read_text(encoding="utf-8").splitlines()
    record = json.loads("".join(line[len(prefix) :] for line in lines if line.startswith(prefix)))
    partition = record["assembly"]
    elements = next(iter(partition["element_ids_by_part"].values()))
    face = next(iter(partition["interfaces"].values()))
    if fault == "incomplete":
        elements.pop()
    elif fault == "duplicate":
        elements.append(elements[0])
    elif fault == "interface_missing":
        face.pop()
    elif fault == "interface_repeated":
        face.append(face[0])
    damaged = tmp_path / "damaged.inp"
    damaged.write_text(
        "\n".join(
            [prefix + json.dumps(record), *(line for line in lines if not line.startswith(prefix))]
        ),
        encoding="utf-8",
    )
    with pytest.raises(SolverError, match=message):
        AbaqusAdapter(SolverConfig(work_dir=tmp_path / "abaqus")).generate_input(
            partition_mesh.model_copy(update={"mesh_file": damaged})
        )
