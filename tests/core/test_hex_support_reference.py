"""核对六面体独立装配、支承虚功和归档输入契约。"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from itertools import product
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pytest
from scripts.check_hex_support_reference import main
from scripts.hex_reference import convergence
from scripts.hex_reference.archive import read_studio_block
from scripts.hex_reference.basis import BASIS_FILE, FaceBreakpoints, SupportBasis, build_basis
from scripts.hex_reference.convergence import MeshStudyAxis, mesh_study
from scripts.hex_reference.elasticity import (
    Axes,
    ElasticBlock,
    Integration,
    _element_stiffness,
    face_axis_integrals,
    project_support,
    refined_support,
    solve_block,
    transfer_support,
)
from scripts.hex_reference.evaluation import (
    SupportGrid,
    _evaluate_case,
    _mirrored_section,
    _solve_discrete,
    engineering_difference,
)

from mechagent import StructuredCaseInput
from mechagent.core.adapters.abaqus import _configure_abaqus_step
from mechagent.core.adapters.calculix import _configure_static_step, _solid_static_inp
from mechagent.core.exceptions import SolverError
from mechagent.core.models import (
    ElementType,
    LoadStepSpec,
    StructuredRootRefinement,
    StructuredSectionDivisions,
)
from mechagent.core.results import compute_physical_case_digest
from mechagent.core.solver import compile_case_steps
from mechagent.core.structured_hex import plan_structured_model, structured_hex_inp_lines
from mechagent.core.validation import tc05_model_params
from mechagent.evidence import atomic_json, sha256, verify_manifest, write_manifest


def test_regional_diagnostics_keep_every_violation_and_reject_incomplete_coverage() -> None:
    nodes = {
        index: (0.0, float(y), float(z))
        for index, (y, z) in enumerate(product(range(3), repeat=2), 1)
    }
    grid = SupportGrid(nodes, set(product(nodes, range(1, 4))))
    reference = np.zeros((3, 3, 3))
    reference[0, 0, 0] = 4000.0
    values = reference.copy()
    values[0, 0, 0] += 2.0  # 最大绝对差小于该分量的相对阈值。
    values[0, 0, 2] = 0.006
    values[0, 1, 1] = 0.02
    values[1, 0, 2] = 0.03
    values[1, 1, :2] = 0.01
    values[1, 1, 2] = 0.005
    left, right = grid.field(values, 1.0), grid.field(reference, 1.0)
    report = engineering_difference(grid, left, right)
    assert report["status"] == "failed" and report["exceeded_dofs"] == 5
    assert report["max_difference"]["dof"] == 1
    assert report["largest_violation"]["position_mm"] == [0, 1, 0]
    grouped = report["regional_exceedances"]
    assert {key: row["exceeded_by_dof"] for key, row in grouped.items()} == {
        "corner": [0, 0, 1],
        "y_edge": [0, 1, 0],
        "z_edge": [0, 0, 1],
        "interior": [1, 1, 0],
    }
    assert sum(len(row["violations"]) for row in grouped.values()) == 5
    assert grouped["corner"]["expected_by_dof"] == [4, 4, 4]
    assert grouped["interior"]["violations"][1]["position_mm"] == [0, 1, 1]
    left["values"].pop("5")
    incomplete = engineering_difference(grid, left, right)
    assert incomplete["status"] == "unverified" and incomplete["compared_dofs"] == 24
    assert "regional_exceedances" not in incomplete


@pytest.mark.parametrize(
    ("order", "integration"),
    [(1, "full"), (1, "mean_dilatation"), (1, "c3d8r_calculix"), (1, "c3d8r_abaqus"), (2, "full")],
)
def test_zero_poisson_block_recovers_affine_displacement_and_traction(
    order: Literal[1, 2], integration: Integration
) -> None:
    axes: Axes = ((0.0, 0.7, 2.0), (0.0, 0.2, 1.0), (0.0, 0.5, 1.2))
    model = ElasticBlock((2.0, 1.0, 1.2), 1200.0, 0.0, -36.0)
    result = solve_block(axes, model, order=order, integration=integration)
    stress = model.force_n / 1.2
    ux = result.axes[0] * stress / model.young_mpa
    assert np.allclose(result.displacement_mm[..., 0], ux[:, None, None], rtol=0, atol=1e-10)
    assert np.max(np.abs(result.displacement_mm[..., 1:])) < 1e-10
    # 均布反力在每个轴上的积分权重应与相邻区间长度成比例。
    w_y = face_axis_integrals(np.asarray(axes[1]), order)
    w_z = face_axis_integrals(np.asarray(axes[2]), order)
    assert np.allclose(result.support_reaction_n[..., 0], -stress * np.outer(w_y, w_z), atol=1e-8)
    assert np.max(np.abs(result.support_reaction_n[..., 1:])) < 1e-8


@pytest.mark.parametrize("integration", ["c3d8r_calculix", "c3d8r_abaqus"])
def test_reduced_brick_restores_non_affine_modes_without_stiffening_rigid_motion(
    integration: Integration,
) -> None:
    widths = np.array([2.0, 3.0, 5.0])
    young, poisson = 210000, 0.30
    mu, bulk = young / (2 * (1 + poisson)), young / (3 * (1 - 2 * poisson))
    matrix = _element_stiffness(widths, mu, bulk, 1, integration)
    x, y, z = 2 * np.indices((2, 2, 2)).reshape(3, -1) - 1
    # 非立方体可区分方向刚度；四种非仿射形状须独立稳定。
    modes = np.kron(np.column_stack((x * y, x * z, y * z, x * y * z)), np.eye(3))
    if integration == "c3d8r_calculix":
        modal = np.repeat(0.02 * young * 30 * (1 / 4 + 1 / 9 + 1 / 25), 3)
    else:
        modal = 0.004714 * mu * 30 / np.array([4, 9, 25])
    np.testing.assert_allclose(matrix @ modes, modes * np.tile(modal, 4), rtol=1e-13, atol=1e-9)
    rigid = np.cross([2, -3, 5], np.column_stack((x, y, z)) * widths / 2) + [7, 4, -1]
    np.testing.assert_allclose(matrix @ rigid.ravel(), 0, rtol=0, atol=2e-8)
    assert np.count_nonzero(np.linalg.eigvalsh(matrix) > 1e-7) == 18


def test_quadratic_tensor_solution_matches_independent_element_assembly() -> None:
    dimensions = (3.5, 2.0, 1.25)
    model = ElasticBlock(dimensions, 1900.0, 0.3, 72.0)
    result = solve_block(((0.0, 3.5), (0.0, 2.0), (0.0, 1.25)), model, order=2)
    matrix = _element_stiffness(
        np.asarray(dimensions),
        model.young_mpa / (2 * (1 + model.poisson)),
        model.young_mpa / (3 * (1 - 2 * model.poisson)),
        2,
        "full",
    )
    load = np.zeros((3, 3, 3, 3))
    load[-1, :, :, 0] = 2 * np.outer([1, 4, 1], [1, 4, 1])
    free = np.zeros(load.size)
    free[27:] = np.linalg.solve(matrix[27:, 27:], load.ravel()[27:])
    direct_reaction = (matrix @ free - load.ravel())[:27].reshape(3, 3, 3)
    assert np.allclose(result.displacement_mm.ravel(), free, rtol=0, atol=1e-10)
    assert np.allclose(result.support_reaction_n, direct_reaction, rtol=0, atol=1e-8)


def test_quarter_symmetry_recovers_full_domain_at_positive_poisson() -> None:
    model = ElasticBlock((3.0, 2.0, 1.5), 2500.0, 0.3, 24.0)
    full = solve_block(((0.0, 0.5, 3.0), (0.0, 1.0, 2.0), (0.0, 0.75, 1.5)), model, order=2)
    quarter = solve_block(
        ((0.0, 0.5, 3.0), (1.0, 2.0), (0.75, 1.5)), model, order=2, symmetry_quarter=True
    )
    # 非零泊松比下的横向反力检验反射分量，零泊松比用例不能覆盖该约束。
    assert np.max(np.abs(full.support_reaction_n[..., 1:])) > 0.1
    assert np.allclose(
        full.support_reaction_n[3:, 3:], quarter.support_reaction_n[1:, 1:], atol=1e-8
    )
    assert np.allclose(
        full.support_reaction_n[1, 3:], quarter.support_reaction_n[1, 1:] * [1, -1, 1], atol=1e-8
    )
    assert np.allclose(full.displacement_mm[:, 2:, 2:], quarter.displacement_mm, atol=1e-10)
    assert full.support_reaction_n.sum(axis=(0, 1)) == pytest.approx((-24.0, 0.0, 0.0), abs=1e-8)


def test_projected_reaction_preserves_virtual_work_and_total_force() -> None:
    model = ElasticBlock((3.0, 2.0, 1.5), 2500.0, 0.3, 24.0)
    y = (0.0, 0.6, 2.0)
    z = (0.0, 1.0, 1.5)
    fine = refined_support(model, y, z, 2)
    projected = project_support(fine, np.asarray(y), np.asarray(z))

    def work(points_y: Any, points_z: Any, reactions: Any) -> float:
        def travel(a: float, b: float) -> tuple[float, float, float]:
            # 斜率在原网格的 Y=0.6 与 Z=1.0 处变化，覆盖分段双线性情况。
            return (abs(a - 0.6) * (1 + 2 * abs(b - 1)), b - a, a + b)

        return sum(
            float(np.dot(travel(a, b), reactions[i, j]))
            for (i, a), (j, b) in product(enumerate(points_y), enumerate(points_z))
        )

    assert projected.sum(axis=(0, 1)) == pytest.approx((-24.0, 0.0, 0.0), abs=1e-8)
    assert work(y, z, projected) == pytest.approx(work(*fine.axes, fine.reaction_n), abs=1e-10)


def test_rounded_symmetric_nodes_do_not_create_sliver_reference_cells() -> None:
    model = ElasticBlock((0.4, 0.1, 0.12), 1900.0, 0.3, 3.0)
    y = tuple(float(f"{0.1 * i / 7:.12g}") for i in range(8))
    z = (0.0, 0.06, 0.12)
    refined = refined_support(model, y, z, 2)
    assert np.diff(refined.axes[0]).min() > 1e-6
    reaction = project_support(refined, np.asarray(y), np.asarray(z))
    assert reaction.sum(axis=(0, 1)) == pytest.approx((-3.0, 0.0, 0.0), abs=1e-8)


@dataclass(frozen=True)
class ArchiveFixture:
    root: Path
    deck: Path
    fields: Path
    details: dict[str, Any]
    versions: dict[str, str]

    def write(self) -> None:
        write_manifest(
            self.root,
            status="failed",
            details=self.details,
            tool_versions=self.versions,
        )


@pytest.fixture
def archive(tmp_path: Path) -> ArchiveFixture:
    return _archive_fixture(tmp_path / "archive")


def _archive_fixture(
    root: Path,
    *,
    section_cells: int | None = None,
    axial_cells: int | None = None,
    root_refinement: StructuredRootRefinement | None = None,
    element_type: ElementType = ElementType.C3D8,
    reaction_factor: float = 1.0,
    versions: dict[str, str] | None = None,
) -> ArchiveFixture:
    versions = versions or {"calculix": "fixture", "abaqus": "fixture"}
    model = tc05_model_params()
    dimensions = {"length": 2.0, "width": 1.0, "height": 1.0}
    model.geometry.dimensions = dimensions
    model.material.nu = 0.0
    model.mesh.element_type = element_type
    if axial_cells is not None:
        model.mesh.seed_size = dimensions["length"] / axial_cells
    model.mesh.root_refinement = root_refinement
    if section_cells is not None:
        model.mesh.section_divisions = StructuredSectionDivisions(y=section_cells, z=section_cells)
    model.loads[0].magnitude = 120.0
    case = model.to_simulation_case(provenance_confidence=1.0)
    case.load_steps = [
        LoadStepSpec(step_id="load", sequence=1, duration=0.75),
        LoadStepSpec(step_id="unload", sequence=2, load_scale=0, duration=1.25),
    ]
    plan = plan_structured_model(model)
    nodes, cells = plan.build()
    count = section_cells or 1
    # 泊松比为零时支承面为均匀单轴应力，端点只承担相邻单元的一半边宽。
    weights = {
        label: ((0.5 if y in {0, 1} else 1) * (0.5 if z in {0, 1} else 1)) / count**2
        for label, (x, y, z) in nodes.items()
        if x == 0
    }
    mesh = "\n".join(structured_hex_inp_lines(nodes, cells, element_type=element_type)) + "\n"
    input_nodes = {label: [float(f"{value:.12g}") for value in xyz] for label, xyz in nodes.items()}
    physical_digest = compute_physical_case_digest(case)
    prefix, sections, _ = compile_case_steps(case, case.load_steps, _solid_static_inp)
    backends = {}
    backend_specs: tuple[tuple[Literal["abaqus", "calculix"], str, str, str], ...] = (
        ("abaqus", "a" * 32, "RF", "odb"),
        ("calculix", "c" * 32, "FORC - generated CLOAD", "frd"),
    )
    for backend, slug, reaction_source, native_extension in backend_specs:
        job = root / "runtime" / "jobs" / slug
        runs = job / "runs"
        runs.mkdir(parents=True)
        result = job / "results" / "0"
        result.mkdir(parents=True)
        deck_file = runs / "TC-05.inp"
        mesh_file = runs / "TC-05_mesh.inp"
        mesh_file.write_text(mesh, encoding="utf-8")
        compiled = [
            _configure_static_step(section, step.duration)
            if backend == "calculix"
            else _configure_abaqus_step(section, step, capture_points=False)
            for section, step in zip(sections, case.load_steps, strict=True)
        ]
        deck_file.write_text(prefix + "".join(compiled), encoding="utf-8")
        atomic_json(
            runs / "submitted-case.json",
            StructuredCaseInput(case=case, solver=backend).model_dump(mode="json"),
        )
        # 可移植夹具只验证归档契约；真实原生文件由求解验收提供。
        (runs / f"TC-05.{native_extension}").write_bytes(b"archive fixture")
        mesh_digest = sha256(mesh_file)
        frames = [
            {
                "step_index": step.sequence,
                "frame_index": 1,
                "frame_role": "solution",
                "total_time": time,
                "reaction_force": {
                    "source": reaction_source,
                    "location": "node",
                    "unit": "N",
                    "components": ["RF1", "RF2", "RF3"],
                    "values": {
                        key: [-120.0 * weight * step.load_scale * reaction_factor, 0, 0]
                        for key, weight in weights.items()
                    },
                },
                "displacement": {
                    "location": "node",
                    "unit": "mm",
                    "components": ["U1", "U2", "U3"],
                    "values": {
                        key: [120 * x * step.load_scale / model.material.E, 0, 0]
                        for key, (x, _, _) in nodes.items()
                    },
                },
            }
            for time, step in zip((0.75, 2.0), case.load_steps, strict=True)
        ]
        fields = result / "fields.json"
        atomic_json(
            fields,
            {
                "load_steps": [step.model_dump(mode="json") for step in case.load_steps],
                "input_mesh_sha256": mesh_digest,
                "physical_case_digest": physical_digest,
                "coordinate_system": case.coordinate_system.model_dump(mode="json"),
                "units": case.units.model_dump(mode="json"),
                "nodes": nodes,
                "mesh_nodes": input_nodes,
                "element_types": dict.fromkeys(range(1, len(cells) + 1), element_type.value),
                "elements": dict(enumerate(cells, start=1)),
                "field_history": frames,
            },
        )
        backends[backend] = {
            "job_id": slug,
            "version": versions[backend],
            "input_physical_case_digest": physical_digest,
            "physical_case_digest": physical_digest,
            "input_mesh_sha256": mesh_digest,
            **({"mesh": plan.layout_metadata()} if model.mesh.has_structured_layout else {}),
        }
    fixture = ArchiveFixture(
        root, deck_file, fields, {"status": "failed", "backends": backends}, versions
    )
    fixture.write()
    return fixture


def test_reference_cli_preserves_source_and_emits_verified_report(
    archive: ArchiveFixture, tmp_path: Path
) -> None:
    output = tmp_path / "results"
    original_digest = sha256(archive.root / "manifest.json")
    code = main(
        [
            str(archive.root),
            "--output-dir",
            str(output),
            "--divisions",
            "1",
            "--divisions",
            "2",
            "--divisions",
            "4",
        ]
    )
    assert code == 0
    assert not verify_manifest(
        output / "manifest.json", require_provenance=True, require_passed=True
    )
    assert sha256(archive.root / "manifest.json") == original_digest
    report = json.loads((output / "hex-support-reference.json").read_bytes())
    case = report["reference_groups"][0]["cases"][0]
    assert case["source_manifest_sha256"] == original_digest
    assert [row["force_n"] for row in case["frames"]] == [120, 0]
    assert all(row["same_discretization"]["status"] == "passed" for row in case["frames"])


@pytest.mark.parametrize(
    ("element", "factor", "abaqus_version", "expected"),
    [
        (ElementType.C3D8, 1.0, "2023", "passed"),
        (ElementType.C3D8, 2.0, "2023", "failed"),
        (ElementType.C3D8R, 1.0, "2023", "passed"),
        (ElementType.C3D8R, 2.0, "2023", "failed"),
        (ElementType.C3D8R, 1.0, "2025", "unverified"),
    ],
)
def test_same_mesh_cli_separates_discretization_from_engineering_reference(
    tmp_path: Path, element: ElementType, factor: float, abaqus_version: str, expected: str
) -> None:
    archive = _archive_fixture(
        tmp_path / "archive",
        element_type=element,
        reaction_factor=factor,
        versions={"calculix": "2.23", "abaqus": abaqus_version},
    )
    output = tmp_path / "same-mesh"
    code = main([str(archive.root), "--same-mesh-only", "--output-dir", str(output)])

    assert code == (0 if expected == "passed" else 1)
    assert not verify_manifest(output / "manifest.json", require_provenance=True)
    report = json.loads((output / "hex-support-reference.json").read_bytes())
    assert report["status"] == expected
    group = report["reference_groups"][0]
    assert "reference_levels" not in group
    frame = group["cases"][0]["frames"][0]
    assert frame["same_discretization"]["status"] == expected
    assert "engineering" not in frame
    if element == ElementType.C3D8R:
        backends = frame["same_discretization"]["backends"]
        assert backends["calculix"]["reference_method"] == "c3d8r_calculix"
        if abaqus_version == "2023":
            assert backends["abaqus"]["reference_method"] == "c3d8r_abaqus"
        else:
            assert backends["abaqus"] == {
                "status": "unverified",
                "reason": "solver_version_not_verified",
            }
            assert backends["calculix"]["status"] == "passed"


@pytest.mark.parametrize(
    "integration", ["full", "mean_dilatation", "c3d8r_calculix", "c3d8r_abaqus"]
)
def test_mirrored_first_order_solution_recovers_full_discrete_fields(
    integration: Integration,
) -> None:
    axes: Axes = (
        (0, 0.2, 0.5, 1, 2),
        (0, 0.125, 0.5, 0.875, 1),
        (0, 0.25, 0.75, 1.25, 1.5),
    )
    block = ElasticBlock((2, 1, 1.5), 20000, 0.30, 30)
    mirrored = _mirrored_section(axes)
    assert mirrored is not None
    full = solve_block(axes, block, order=1, integration=integration)
    quarter = _solve_discrete(axes, block, integration, mirrored[0])
    np.testing.assert_allclose(quarter.displacement_mm, full.displacement_mm, atol=1e-12, rtol=0)
    np.testing.assert_allclose(
        quarter.support_reaction_n, full.support_reaction_n, atol=1e-10, rtol=0
    )


@pytest.mark.parametrize("y", [(0, 0.25, 0.75, 1), (0, 0.1, 0.5, 0.8, 1)])
def test_unmatched_cross_section_requires_full_discrete_grid(y: tuple[float, ...]) -> None:
    assert _mirrored_section(((0, 1), y, (0, 0.5, 1))) is None


def test_archive_accepts_native_frd_time_rounding(archive: ArchiveFixture) -> None:
    fields = json.loads(archive.fields.read_bytes())
    fields["field_history"][0]["total_time"] = 0.7500015
    atomic_json(archive.fields, fields)
    archive.write()
    result = read_studio_block(archive.root)
    assert result.backends["calculix"][1][0].total_time == 0.7500015
    assert result.backends["abaqus"][1][0].total_time == 0.75


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("ROOT, 1, 3, 0.", "ROOT, 1, 2, 0.", "固定端"),
        ("*CLOAD, OP=NEW\n", "*CLOAD, OP=MOD\n", "载荷卡片"),
        ("*NODE FILE\n", "*CLOAD, OP=MOD\n2, 1, 5\n*NODE FILE\n", "载荷卡片"),
        ("*CLOAD, OP=NEW\n*NODE FILE\n", "*CLOAD, OP=NEW\n2, 1, 30\n*NODE FILE\n", "均匀轴向载荷"),
        ("*STEP\n*STATIC\n", "*CLOAD, OP=NEW\n*STEP\n*STATIC\n", "载荷卡片"),
        ("0.75, 0.75, 0.75, 0.75", "0.75, 1.0, 0.75, 0.75", "输入时长"),
    ],
)
def test_rehashed_archive_rejects_incompatible_input(
    archive: ArchiveFixture, old: str, new: str, message: str
) -> None:
    original = archive.deck.read_text(encoding="utf-8")
    assert old in original
    archive.deck.write_text(original.replace(old, new, 1), encoding="utf-8")
    archive.write()
    with pytest.raises(ValueError, match=message):
        read_studio_block(archive.root)


@pytest.mark.parametrize(
    "defect", ["unexpected_node", "wrong_connectivity", "missing_frame", "changed_time"]
)
def test_rehashed_archive_rejects_incompatible_result(archive: ArchiveFixture, defect: str) -> None:
    fields = json.loads(archive.fields.read_bytes())
    if defect == "unexpected_node":
        fields["nodes"]["77"] = [1, 1, 1]
    elif defect == "wrong_connectivity":
        fields["elements"]["1"][0] = 1.5
    elif defect == "missing_frame":
        fields["field_history"].pop()
    else:
        fields["field_history"][0]["total_time"] = 0.5
    atomic_json(archive.fields, fields)
    archive.write()
    with pytest.raises((ValueError, SolverError)):
        read_studio_block(archive.root)


def test_unstable_reference_does_not_authorize_engineering_verdict(archive: ArchiveFixture) -> None:
    case = read_studio_block(archive.root)
    levels = [np.full((2, 2, 3), value, dtype=np.float64) for value in (90.0, 30.0, 30.0)]
    output = _evaluate_case(case, levels, (1, 2, 4))
    full = output["frames"][0]
    assert full["reference_stability"]["status"] == "unverified"
    assert full["engineering"]["abaqus"]["observed"]["status"] == "failed"
    assert full["engineering"]["abaqus"]["status"] == "unverified"


def test_native_support_transfer_uses_coordinates_and_rejects_missing_breaks() -> None:
    fine = np.array([0.0, 0.5, 1.0])
    coarse = np.array([0.0, 1.0])
    force = np.zeros((3, 3, 3))
    force[1, 1] = (8, -4, 2)
    transferred = transfer_support((fine, fine), force, (coarse, coarse))
    assert np.allclose(transferred, np.broadcast_to([2, -1, 0.5], (2, 2, 3)))
    with pytest.raises(ValueError, match="全部断点"):
        transfer_support((fine, fine), force, (np.array([0.0, 0.4, 1.0]), coarse))
    with pytest.raises(ValueError, match="同一支承面"):
        transfer_support((fine, fine), force, (coarse + 0.1, coarse))


@pytest.mark.parametrize("axis", ["section", "axial", "combined"])
def test_cross_mesh_study_keeps_coverage_balance_and_local_error_separate(
    tmp_path: Path, axis: MeshStudyAxis
) -> None:
    sources = [
        _archive_fixture(
            tmp_path / str(section),
            section_cells=1 if axis == "axial" else section,
            axial_cells=layers if axis != "section" else None,
        )
        for section, layers in zip((1, 2, 4), (3, 5, 8), strict=True)
    ]
    output = tmp_path / "study"
    assert (
        main(
            [
                *(str(source.root) for source in sources),
                "--mesh-study",
                axis,
                "--divisions",
                "1",
                "--divisions",
                "2",
                "--divisions",
                "4",
                "--output-dir",
                str(output),
            ]
        )
        == 0
    )
    assert not verify_manifest(
        output / "manifest.json", require_provenance=True, require_passed=True
    )
    group = json.loads((output / "hex-support-reference.json").read_bytes())["reference_groups"][0]
    assert [level["source_manifest_sha256"] for level in group["cases"]] == [
        sha256(source.root / "manifest.json") for source in sources
    ]
    assert group["mesh_study"] == axis
    assert group["common_support"]["dofs"] == 12
    assert all(
        observation["engineering"]["observed"]["compared_dofs"] == 12
        for frame in group["frames"]
        for sample in frame["observations"]
        for observation in sample.values()
    )

    blocks = [read_studio_block(source.root) for source in sources]
    finest = blocks[-1]
    version, frames = finest.backends["calculix"]
    field = frames[0].fields["reaction_force"]
    labels = (str(finest.labels[0, 0, 0]), str(finest.labels[0, 1, 1]))
    field["values"][labels[0]][0] += 2
    field["values"][labels[1]][0] -= 2
    observed = mesh_study(blocks, (1, 2, 4), axis)["frames"][0]
    assert observed["observations"][-1]["calculix"]["balance"]["status"] == "passed"
    assert observed["observations"][-1]["calculix"]["engineering"]["status"] == "failed"
    assert observed["adjacent_mesh"]["calculix"]["status"] == "failed"

    del field["values"][labels[1]]
    observed = mesh_study(blocks, (1, 2, 4), axis)["frames"][0]
    missing_one = 0.75 if axis == "axial" else 0.96
    assert observed["observations"][-1]["calculix"]["transfer"]["coverage"] == pytest.approx(
        missing_one
    )
    assert observed["status"] == "unverified"

    if axis == "axial":
        with pytest.raises(ValueError, match="截面对照"):
            mesh_study(blocks, (1, 2, 4), "section")
    else:
        with pytest.raises(ValueError, match="轴向对照"):
            mesh_study(blocks, (1, 2, 4), "axial")
    if axis != "combined":
        with pytest.raises(ValueError, match="联合对照"):
            mesh_study(blocks, (1, 2, 4), "combined")
    different_ends = replace(finest, steps=(finest.steps[0],))
    with pytest.raises(ValueError, match="载荷历史"):
        mesh_study([*blocks[:-1], different_ends], (1, 2, 4), axis)
    different_version = replace(
        finest, backends={**finest.backends, "calculix": (version + "-diff", frames)}
    )
    with pytest.raises(ValueError, match="求解器版本"):
        mesh_study([*blocks[:-1], different_version], (1, 2, 4), axis)


@pytest.mark.parametrize("axis", ["axial", "combined"])
def test_mesh_study_rejects_local_coarsening_despite_more_layers(
    tmp_path: Path, axis: Literal["axial", "combined"]
) -> None:
    sections = (2, 2, 2) if axis == "axial" else (1, 2, 4)
    initial = _archive_fixture(
        tmp_path / "initial",
        section_cells=sections[0],
        axial_cells=2,
        root_refinement=StructuredRootRefinement(size=0.125, depth=1.0),
    )
    middle = _archive_fixture(tmp_path / "middle", section_cells=sections[1], axial_cells=14)
    fine = _archive_fixture(tmp_path / "fine", section_cells=sections[2], axial_cells=16)
    blocks = [read_studio_block(case.root) for case in (initial, middle, fine)]
    # 14 层均匀网格的层数增加，但在固定端的层厚超过原有 0.125 mm。
    assert len(blocks[1].axes[0]) > len(blocks[0].axes[0])
    assert blocks[1].axes[0][1] > blocks[0].axes[0][1]
    with pytest.raises(ValueError, match="层厚不得增大"):
        mesh_study(blocks, (1, 2, 4), axis)


def test_rehashed_archive_checks_section_metadata_against_input_mesh(tmp_path: Path) -> None:
    fixture = _archive_fixture(tmp_path / "section", section_cells=2)
    case = read_studio_block(fixture.root)
    assert case.mesh_layout == {"section_divisions": {"y": 2, "z": 2}}
    fixture.details["backends"]["calculix"]["mesh"]["section_divisions"]["z"] = 4
    fixture.write()
    with pytest.raises(ValueError, match="结构化划分"):
        read_studio_block(fixture.root)


@pytest.fixture
def element_archives(tmp_path: Path) -> list[ArchiveFixture]:
    return [
        _archive_fixture(
            tmp_path / f"{kind.value}-{layers}",
            section_cells=1,
            axial_cells=layers,
            element_type=kind,
        )
        for layers in (3, 5, 8)
        for kind in (ElementType.C3D8, ElementType.C3D8R)
    ]


def _axial_args(archives: list[ArchiveFixture], output: Path, *options: str) -> list[str]:
    return [
        *(str(item.root) for item in archives),
        "--mesh-study",
        "axial",
        "--divisions",
        "1",
        "--divisions",
        "2",
        "--divisions",
        "4",
        "--output-dir",
        str(output),
        *options,
    ]


def test_element_pair_replays_a_single_reference_without_solving_again(
    tmp_path: Path, element_archives: list[ArchiveFixture], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def counted(
        block: ElasticBlock, axes: FaceBreakpoints, divisions: tuple[int, ...]
    ) -> SupportBasis:
        nonlocal calls
        calls += 1
        return build_basis(block, axes, divisions)

    monkeypatch.setattr(convergence, "build_basis", counted)
    source, replay = tmp_path / "paired", tmp_path / "replay"
    assert main(_axial_args(element_archives, source, "--compare-elements")) == 0
    assert calls == 1
    source_manifest = source / "manifest.json"
    assert (
        main(
            _axial_args(
                element_archives,
                replay,
                "--compare-elements",
                "--reference-manifest",
                str(source_manifest),
            )
        )
        == 0
    )
    assert calls == 1
    assert (source / BASIS_FILE).is_file() and not (replay / BASIS_FILE).exists()
    assert not verify_manifest(
        replay / "manifest.json", require_provenance=True, require_passed=True
    )
    report = json.loads((replay / "hex-support-reference.json").read_bytes())
    original = json.loads((source / "hex-support-reference.json").read_bytes())
    assert report["reference_source_manifest_sha256"] == sha256(source_manifest)
    assert report["reference_groups"] == original["reference_groups"]
    assert report["element_comparison"] == original["element_comparison"]
    full, reduced = report["reference_groups"]
    assert (full["element_type"], reduced["element_type"]) == ("C3D8", "C3D8R")
    for idx, pair in enumerate(report["element_comparison"]["mesh_pairs"]):
        a, b = full["cases"][idx], reduced["cases"][idx]
        assert a["mesh_sha256"] != b["mesh_sha256"]
        assert a["grid_sha256"] == b["grid_sha256"] == pair["grid_sha256"]
        assert all(
            row["status"] == "passed" and row["compared_dofs"] == 12
            for frame in pair["frames"]
            for row in frame["comparisons"].values()
        )


def test_element_pair_fails_when_reference_passes_but_direct_difference_exceeds(
    tmp_path: Path,
) -> None:
    archives = [
        _archive_fixture(
            tmp_path / f"{kind.value}-{layers}",
            section_cells=1,
            axial_cells=layers,
            element_type=kind,
            reaction_factor=factor,
        )
        for layers in (3, 5, 8)
        for kind, factor in ((ElementType.C3D8, 1.0075), (ElementType.C3D8R, 0.9925))
    ]
    output = tmp_path / "comparison"
    assert main(_axial_args(archives, output, "--compare-elements")) == 1
    report = json.loads((output / "hex-support-reference.json").read_bytes())
    assert [group["status"] for group in report["reference_groups"]] == ["passed", "passed"]
    assert report["element_comparison"]["status"] == report["status"] == "failed"
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["status"] == "failed"


def test_element_pair_rejects_different_input_grid(
    tmp_path: Path, element_archives: list[ArchiveFixture]
) -> None:
    element_archives[3] = _archive_fixture(
        tmp_path / "different-grid",
        section_cells=1,
        axial_cells=6,
        element_type=ElementType.C3D8R,
    )
    output = tmp_path / "rejected"
    assert main(_axial_args(element_archives, output, "--compare-elements")) == 1
    report = json.loads((output / "hex-support-reference.json").read_bytes())
    assert "INP 节点与单元连接" in report["diagnostic"]["message"]
    assert not (output / BASIS_FILE).exists()


@pytest.mark.parametrize("defect", ["model", "face", "method", "shape", "stability"])
def test_replayed_reference_requires_current_model_and_rechecks_each_level(
    tmp_path: Path, element_archives: list[ArchiveFixture], defect: str
) -> None:
    cases = element_archives[::2]
    source, output = tmp_path / "basis", tmp_path / "read"
    assert main(_axial_args(cases, source)) == 0
    basis_file = source / BASIS_FILE
    payload = json.loads(basis_file.read_bytes())
    if defect == "model":
        payload["block"]["poisson"] = 0.3
    elif defect == "face":
        payload["breakpoints_mm"][0].insert(1, 0.5)
    elif defect == "method":
        payload["method_sha256"]["tensor.py"] = "0" * 64
    elif defect == "shape":
        payload["levels"][0]["projected_reactions_n"].pop()
    else:
        # 互换等虚功权重的位置上的少量反力，合力和试虚功不变，逐分量稳定性改变。
        projection = payload["levels"][1]["projected_reactions_n"]
        projection[0][1][0] += 1
        projection[1][0][0] -= 1
    atomic_json(basis_file, payload)
    manifest = write_manifest(source, status="passed", details={"reference_basis": BASIS_FILE})
    assert main(_axial_args(cases, output, "--reference-manifest", str(manifest))) == 1
    report = json.loads((output / "hex-support-reference.json").read_bytes())
    if defect == "stability":
        assert report["status"] == "unverified"
        group = report["reference_groups"][0]
        assert all(row["transfer"]["status"] == "passed" for row in group["reference_levels"])
        assert group["frames"][0]["reference_stability"]["status"] == "unverified"
        assert (
            group["frames"][0]["observations"][-1]["calculix"]["engineering"]["status"]
            == "unverified"
        )
    else:
        assert report["status"] == "failed"
        assert "参考数据" in report["diagnostic"]["message"]
