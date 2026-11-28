"""固定端加密的轴向划分、边界语义和求解输入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechagent import StructuredCaseInput
from mechagent.core.adapters.abaqus import AbaqusAdapter
from mechagent.core.adapters.calculix import CalculiXAdapter
from mechagent.core.adapters.calculix_mesh import CalculiXInpMesher
from mechagent.core.adapters.static_inp import InpCard, fixed_translation_axes, iter_inp_cards
from mechagent.core.exceptions import SolverError
from mechagent.core.mesher import MeshConfig
from mechagent.core.models import (
    ElementType,
    StructuredRootRefinement,
    StructuredSectionDivisions,
    StructuredSectionEdgeRefinement,
)
from mechagent.core.regions import axial_end_nodes
from mechagent.core.results import compute_case_digest, compute_physical_case_digest
from mechagent.core.solver import SolverConfig
from mechagent.core.structured_hex import plan_structured_hex
from mechagent.core.validation import tc05_model_params


def test_local_splits_preserve_base_layers_and_limit_the_transition() -> None:
    baseline = plan_structured_hex(60, 20, 10, 10)
    plan = plan_structured_hex(
        60, 20, 10, 10, root_refinement=StructuredRootRefinement(size=1.3, depth=12)
    )
    base_x, base_y, base_z = baseline.axis_breakpoints()
    x, y, z = plan.axis_breakpoints()
    assert set(base_x) <= set(x)
    assert (y, z) == (base_y, base_z)
    assert x[:17] == [1.25 * i for i in range(17)]
    assert x[17:] == [22.5, 25, 30, 40, 50, 60]
    widths = [stop - start for start, stop in zip(x, x[1:], strict=False)]
    assert all(a <= b <= 2 * a for a, b in zip(widths, widths[1:], strict=False))
    nodes, elements = plan.build()
    assert len(nodes) == plan.node_count == 138
    assert len(elements) == plan.element_count == 44
    assert len(axial_end_nodes(nodes, upper=False)) == len(axial_end_nodes(nodes, upper=True)) == 6
    assert len({node for element in elements for node in element}) == len(nodes)


def test_section_edge_refinement_keeps_interior_and_base_breakpoints() -> None:
    section = StructuredSectionDivisions(y=4, z=5)
    coarse = plan_structured_hex(60, 20, 10, 10, section_divisions=section)
    plan = plan_structured_hex(
        60,
        20,
        10,
        10,
        section_divisions=section,
        section_edge_refinement=StructuredSectionEdgeRefinement(y_layers=1, z_layers=2),
    )
    expected_y = [0, 2.5, 5, 10, 15, 17.5, 20]
    expected_z = [0, 1, 2, 3, 4, 6, 7, 8, 9, 10]
    x, y, z = plan.axis_breakpoints()
    assert (x, y, z) == (coarse.axis_breakpoints()[0], expected_y, expected_z)
    assert plan.node_count == 490 and plan.element_count == 324
    with pytest.raises(ValueError, match="Y 向.*重叠"):
        plan_structured_hex(
            60,
            20,
            10,
            10,
            section_divisions=section,
            section_edge_refinement=StructuredSectionEdgeRefinement(y_layers=3),
        )


def test_section_offsets_keep_edge_widths_and_preserve_the_base_coordinates() -> None:
    layout = StructuredSectionDivisions(y=6, z=4)
    outer = plan_structured_hex(
        40,
        12,
        8,
        4,
        section_divisions=layout,
        section_edge_refinement=StructuredSectionEdgeRefinement(y_layers=1),
    )
    inner = plan_structured_hex(
        40,
        12,
        8,
        4,
        section_divisions=layout,
        section_edge_refinement=StructuredSectionEdgeRefinement(y_layers=1, y_offset=1),
    )
    assert outer.divisions == inner.divisions == (10, 8, 4)
    x, y, z = inner.axis_breakpoints()
    assert y == [0, 2, 3, 4, 6, 8, 9, 10, 12]
    assert (x, z) == (outer.axis_breakpoints()[0], outer.axis_breakpoints()[2])
    assert inner.layout_metadata()["section_edge_refinement"]["y_offset"] == 1
    with pytest.raises(ValueError, match="加密层不得重叠"):
        plan_structured_hex(
            40,
            12,
            8,
            4,
            section_divisions=layout,
            section_edge_refinement=StructuredSectionEdgeRefinement(y_layers=1, y_offset=3),
        )
    with pytest.raises(ValueError, match="未加密的方向"):
        StructuredSectionEdgeRefinement(y_layers=1, z_offset=1)


def test_planned_edge_ratio_matches_generated_cells_with_graded_axial_spacing(
    tmp_path: Path,
) -> None:
    model = tc05_model_params()
    model.mesh.seed_size = 5.0
    model.mesh.root_refinement = StructuredRootRefinement(size=0.625, depth=5)
    model.mesh.section_divisions = StructuredSectionDivisions(y=10, z=10)
    plan = plan_structured_hex(
        200,
        20,
        20,
        5.0,
        root_refinement=model.mesh.root_refinement,
        section_divisions=model.mesh.section_divisions,
    )
    result = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=5)).generate(model)
    assert result.success
    # X 向 0.625 mm 和 5 mm 的层不在同一单元，不能用同轴全域极值相除。
    assert plan.min_edge_ratio() == pytest.approx(0.3125)
    assert plan.min_edge_ratio() == pytest.approx(result.quality["min_edge_ratio"])


@pytest.mark.parametrize("element_type", [ElementType.C3D8, ElementType.C3D8R])
@pytest.mark.parametrize(
    ("refined", "section", "edge", "nodes_expected", "elements_expected"),
    [
        (True, False, False, 207, 88),
        (False, True, False, 504, 300),
        (True, True, False, 552, 330),
        (True, True, True, 828, 550),
    ],
)
def test_solver_decks_bind_the_declared_mesh_layout_and_end_faces(
    tmp_path: Path,
    element_type: ElementType,
    refined: bool,
    section: bool,
    edge: bool,
    nodes_expected: int,
    elements_expected: int,
) -> None:
    model = tc05_model_params()
    model.mesh.element_type = element_type
    if refined:
        model.mesh.root_refinement = StructuredRootRefinement(size=5, depth=15)
    if section:
        model.mesh.section_divisions = StructuredSectionDivisions(y=3, z=5)
    if edge:
        model.mesh.section_edge_refinement = StructuredSectionEdgeRefinement(y_layers=1)
    # 显式划分取案例种子尺寸；独立网格器配置不会改变求解输入。
    result = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=2)).generate(model)
    assert result.success and result.mesh_file is not None
    assert result.metadata["node_count"] == nodes_expected
    assert result.metadata["element_count"] == elements_expected
    assert result.metadata.get("section_divisions") == (
        {"y": 5 if edge else 3, "z": 5} if section else None
    )
    assert result.quality["min_edge_ratio"] == pytest.approx(
        1 / 3 if edge else 0.4 if section else 0.5
    )
    mesh = list(iter_inp_cards(result.mesh_file.read_text(encoding="utf-8").splitlines()))
    structural_cards = {"*NODE", "*ELEMENT", "*NSET", "*BOUNDARY", "*CLOAD"}
    reference: list[InpCard] | None = None
    for adapter_type in (CalculiXAdapter, AbaqusAdapter):
        solver = adapter_type(SolverConfig(work_dir=tmp_path))
        for mesh_file in (None, result.mesh_file):
            compiled = solver.generate_input(model.model_copy(update={"mesh_file": mesh_file}))
            cards = [
                card
                for card in iter_inp_cards(compiled.read_text(encoding="utf-8").splitlines())
                if card[0] in structural_cards
            ]
            assert cards[:2] == mesh
            reference = reference or cards
            assert cards == reference
    assert reference is not None
    nodes = {int(row.split(",")[0]): float(row.split(",")[1]) for row in reference[0][2]}
    assert fixed_translation_axes(reference) == {
        label: {0, 1, 2} for label, x in nodes.items() if x == 0
    }
    loads = {
        int(node): float(force) for node, _, force in (row.split(",") for row in reference[-1][2])
    }
    assert loads.keys() == {label for label, x in nodes.items() if x == 200}
    assert sum(loads.values()) == pytest.approx(4000)

    text = result.mesh_file.read_text(encoding="utf-8")
    off_grid = tmp_path / "off-grid.inp"
    node_row = "2, 5, 0, 0" if refined else "2, 10, 0, 0"
    off_grid.write_text(text.replace(node_row, "2, 6, 0, 0", 1), encoding="utf-8")
    wrong_connectivity = tmp_path / "wrong-connectivity.inp"
    first_element = mesh[1][2][0]
    label, first, second, remaining = first_element.split(", ", 3)
    wrong_connectivity.write_text(
        text.replace(first_element, f"{label}, {second}, {first}, {remaining}", 1),
        encoding="utf-8",
    )
    for adapter_type in (CalculiXAdapter, AbaqusAdapter):
        solver = adapter_type(SolverConfig(work_dir=tmp_path))
        for corrupted in (off_grid, wrong_connectivity):
            with pytest.raises(SolverError, match="坐标或连接.*结构化划分不一致"):
                solver.generate_input(model.model_copy(update={"mesh_file": corrupted}))


def test_layout_is_part_of_identity_and_old_case_json_remains_idempotent() -> None:
    case = tc05_model_params().to_simulation_case(provenance_confidence=1.0)
    base = StructuredCaseInput(case=case)
    old = base.model_dump(mode="json")
    del old["case"]["model"]["mesh"]["root_refinement"]
    del old["case"]["model"]["mesh"]["section_divisions"]
    del old["case"]["model"]["mesh"]["section_edge_refinement"]
    legacy_text = json.dumps(old, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert base.canonical_json() == legacy_text
    assert StructuredCaseInput.model_validate_json(legacy_text).case == case

    case.model.mesh.root_refinement = StructuredRootRefinement(size=5, depth=20)
    assert compute_case_digest(case) != compute_case_digest(
        StructuredCaseInput.model_validate(old).case
    )
    assert compute_physical_case_digest(case) != compute_physical_case_digest(
        StructuredCaseInput.model_validate(old).case
    )
    assert base.canonical_json() != legacy_text

    root_only = base.model_dump(mode="json")
    del root_only["case"]["model"]["mesh"]["section_divisions"]
    del root_only["case"]["model"]["mesh"]["section_edge_refinement"]
    root_text = json.dumps(root_only, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    root_case = StructuredCaseInput.model_validate_json(root_text)
    assert base.canonical_json() == root_text == root_case.canonical_json()
    case.model.mesh.section_divisions = StructuredSectionDivisions(y=8, z=4)
    assert base.canonical_json() != root_text
    assert compute_case_digest(case) != compute_case_digest(root_case.case)
    assert compute_physical_case_digest(case) != compute_physical_case_digest(root_case.case)
    section_case = StructuredCaseInput.model_validate_json(base.canonical_json())
    case.model.mesh.section_edge_refinement = StructuredSectionEdgeRefinement(z_layers=1)
    assert base.canonical_json() != section_case.canonical_json()
    assert compute_case_digest(case) != compute_case_digest(section_case.case)
    assert compute_physical_case_digest(case) != compute_physical_case_digest(section_case.case)

    edge_text = base.canonical_json()
    edge_case = StructuredCaseInput.model_validate_json(edge_text).case
    payload = json.loads(edge_text)
    layout = payload["case"]["model"]["mesh"]["section_edge_refinement"]
    assert layout == {"y_layers": 0, "z_layers": 1}
    layout.update(y_offset=0, z_offset=0)
    assert StructuredCaseInput.model_validate(payload).canonical_json() == edge_text
    case.model.mesh.section_edge_refinement = StructuredSectionEdgeRefinement(
        z_layers=1, z_offset=1
    )
    assert base.canonical_json() != edge_text
    assert compute_case_digest(case) != compute_case_digest(edge_case)
    assert compute_physical_case_digest(case) != compute_physical_case_digest(edge_case)
