"""评价独立线弹性参考、投影反力和归档解帧。"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from itertools import pairwise, product
from typing import Any, TypedDict

import numpy as np
from scripts.hex_reference.archive import NativeBlock, Point
from scripts.hex_reference.elasticity import (
    Axes,
    BlockSolution,
    ElasticBlock,
    FloatArray,
    Integration,
    SupportReference,
    project_support,
    refined_support,
    residual_limit_n,
    solve_block,
)

from mechagent.core.compare import (
    SUPPORT_REACTION_TOLERANCE,
    FieldErrorTolerance,
    SupportReactionComparison,
    SupportReactionDifference,
    compare_support_reactions,
)
from mechagent.core.integration_points import finite_value
from mechagent.core.models import ElementType
from mechagent.core.results import CaseEndFrame

# 同网格复现的阈值留出 FRD 和 ODB 的输出舍入量；不代替工程误差阈值。
_SAME_REACTION = FieldErrorTolerance(absolute=0.005, relative=1e-5)
_SAME_DISPLACEMENT = FieldErrorTolerance(absolute=1e-8, relative=1e-5)
_STABILITY = FieldErrorTolerance(
    absolute=SUPPORT_REACTION_TOLERANCE.absolute / 2,
    relative=SUPPORT_REACTION_TOLERANCE.relative / 2,
)
_FULL_FORMULATIONS: dict[str, Integration] = {"calculix": "full", "abaqus": "mean_dilatation"}
# 默认截面控制由归档读取器核对；缩减积分的稳定化仅对有证据的版本选用。
_REDUCED_FORMULATIONS: dict[tuple[str, str], Integration] = {
    ("calculix", "2.23"): "c3d8r_calculix",
    ("abaqus", "2023"): "c3d8r_abaqus",
}
_NATIVE_REACTION_SOURCE = {"calculix": "FORC - generated CLOAD", "abaqus": "RF"}


class RegionalExceedance(TypedDict):
    """一个支承区域的三个分量计数和完整超限明细。"""

    expected_by_dof: list[int]
    exceeded_by_dof: list[int]
    violations: list[dict[str, Any]]


@dataclass(frozen=True)
class SupportGrid:
    """原网格的固定端节点及全约束分量，扁平顺序对应投影值。"""

    nodes: dict[int, Point]
    dofs: set[tuple[int, int]]

    @classmethod
    def from_case(cls, case: NativeBlock) -> SupportGrid:
        x, y, z = case.axes
        nodes = {case.labels[x[0], py, pz]: (x[0], py, pz) for py, pz in product(y, z)}
        return cls(nodes, {(node, dof) for node, dof in product(nodes, range(1, 4))})

    def field(self, reference: FloatArray, scale: float) -> dict[str, Any]:
        values = scale * reference.reshape(-1, 3)
        return {
            "location": "node",
            "unit": "N",
            "components": ["rf1", "rf2", "rf3"],
            "values": {
                str(node): row.tolist() for node, row in zip(self.nodes, values, strict=True)
            },
        }

    def compare(
        self,
        left: dict[str, Any] | None,
        right: dict[str, Any] | None,
        tolerance: FieldErrorTolerance,
        *,
        on_violation: Callable[[SupportReactionDifference], None] | None = None,
    ) -> SupportReactionComparison:
        return compare_support_reactions(
            left,
            right,
            nodes=self.nodes,
            constrained=self.dofs,
            tolerance=tolerance,
            on_violation=on_violation,
        )

    def regional_exceedances(
        self, violations: Sequence[SupportReactionDifference]
    ) -> dict[str, RegionalExceedance]:
        """按公共面角点、两类边缘和面内记录各平动分量的超限项。"""

        y = [point[1] for point in self.nodes.values()]
        z = [point[2] for point in self.nodes.values()]
        y_end, z_end = {min(y), max(y)}, {min(z), max(z)}
        regions = {
            (True, True): "corner",
            (True, False): "y_edge",
            (False, True): "z_edge",
            (False, False): "interior",
        }
        node_region = {
            label: regions[py in y_end, pz in z_end] for label, (_, py, pz) in self.nodes.items()
        }
        rows: dict[str, RegionalExceedance] = {
            name: {"expected_by_dof": [0, 0, 0], "exceeded_by_dof": [0, 0, 0], "violations": []}
            for name in regions.values()
        }
        for label, dof in self.dofs:
            rows[node_region[label]]["expected_by_dof"][dof - 1] += 1
        for value in violations:
            row = rows[node_region[value.node]]
            row["exceeded_by_dof"][value.dof - 1] += 1
            row["violations"].append(value.model_dump(mode="json"))
        return rows


def combined_status(*states: str) -> str:
    if "failed" in states:
        return "failed"
    return "unverified" if "unverified" in states else "passed"


def criteria() -> dict[str, Any]:
    return {
        "same_discretization": {
            "reaction_n": _SAME_REACTION.model_dump(),
            "displacement_mm": _SAME_DISPLACEMENT.model_dump(),
        },
        "reference_stability": {
            **_STABILITY.model_dump(),
            "finest_successive_pairs": 2,
        },
        "engineering_reaction_n": SUPPORT_REACTION_TOLERANCE.model_dump(),
    }


def evidence_groups(
    cases: list[NativeBlock], divisions: tuple[int, ...] | None
) -> Iterator[dict[str, Any]]:
    """按连续问题分组复现原网格；有细分序列时共享细化参考。"""
    grouped: dict[ElasticBlock, list[NativeBlock]] = defaultdict(list)
    for case in cases:
        grouped[case.block].append(case)
    for model, rows in grouped.items():
        reference_details: dict[str, Any] = {}
        projections: list[list[FloatArray]] = [[] for _ in rows]
        if divisions is not None:
            y = tuple(sorted({edge for case in rows for edge in case.axes[1]}))
            z = tuple(sorted({edge for case in rows for edge in case.axes[2]}))
            levels = []
            for level in divisions:
                reference = refined_support(model, y, z, level)
                levels.append(reference_level(level, reference))
                # 只保留原支承格点的系数，细网格结果不进入下一档求解。
                for case, data in zip(rows, projections, strict=True):
                    data.append(
                        project_support(
                            reference, np.asarray(case.axes[1]), np.asarray(case.axes[2])
                        )
                    )
            reference_details = {
                "transverse_breakpoints_mm": {"y": y, "z": z},
                "reference_levels": levels,
            }
        reports = [
            _evaluate_case(case, values, divisions)
            for case, values in zip(rows, projections, strict=True)
        ]
        yield {
            "status": combined_status(*(row["status"] for row in reports)),
            "model": asdict(model),
            **reference_details,
            "cases": reports,
        }


def reference_level(level: int, reference: SupportReference) -> dict[str, Any]:
    return {
        "divisions": level,
        "quarter_elements": reference.elements,
        "free_residual_n": reference.free_residual_n,
        "support_resultant_n": reference.reaction_n.sum(axis=(0, 1)).tolist(),
    }


def reference_stability(
    grid: SupportGrid, reactions: Sequence[dict[str, Any]], divisions: tuple[int, ...]
) -> dict[str, Any]:
    """两对最细相邻档的变化均须满足半工程误差阈值。"""

    changes = [
        {
            "from_divisions": divisions[i - 1],
            "to_divisions": divisions[i],
            **grid.compare(reactions[i - 1], reactions[i], _STABILITY).model_dump(
                mode="json", exclude_none=True
            ),
        }
        for i in range(1, len(divisions))
    ]
    stable = len(changes) >= 2 and all(row["status"] == "passed" for row in changes[-2:])
    return {"status": "passed" if stable else "unverified", "changes": changes}


def engineering_difference(
    grid: SupportGrid, left: dict[str, Any] | None, right: dict[str, Any] | None
) -> dict[str, Any]:
    """使用同一反力阈值给出汇总和完整覆盖时的超限位置。"""

    violations: list[SupportReactionDifference] = []
    compared = grid.compare(left, right, SUPPORT_REACTION_TOLERANCE, on_violation=violations.append)
    report = compared.model_dump(mode="json", exclude_none=True)
    if compared.status != "unverified":
        report["regional_exceedances"] = grid.regional_exceedances(violations)
    return report


def compare_engineering(
    grid: SupportGrid,
    native: dict[str, Any] | None,
    reference: dict[str, Any],
    stability: dict[str, Any],
) -> dict[str, Any]:
    observed = engineering_difference(grid, native, reference)
    stable = stability["status"] == "passed"
    return {
        "status": observed["status"] if stable else "unverified",
        **({} if stable else {"reason": "reference_not_stable"}),
        "observed": observed,
    }


def _mirrored_section(axes: Axes) -> tuple[Axes, float] | None:
    """两条截面中线均须穿过格点，且所有横向间隔成镜像配对。"""

    x, y, z = axes
    middle_axes: list[tuple[float, ...]] = []
    errors: list[float] = []
    for axis in (y, z):
        middle = len(axis) // 2
        center = (axis[0] + axis[-1]) / 2
        if len(axis) < 3 or len(axis) % 2 == 0 or axis[middle] != center:
            return None
        error = max(abs(a + b - 2 * center) for a, b in zip(axis, reversed(axis), strict=True))
        # 以最窄层厚约束 INP 坐标舍入误差，排除实际不对称的截面网格。
        if error > 1e-10 * min(b - a for a, b in pairwise(axis)):
            return None
        middle_axes.append(axis[middle:])
        errors.append(error)
    return (x, middle_axes[0], middle_axes[1]), max(errors)


def _solve_discrete(
    axes: Axes, block: ElasticBlock, integration: Integration, quarter_axes: Axes | None
) -> BlockSolution:
    if quarter_axes is None:
        return solve_block(axes, block, order=1, integration=integration)
    quarter = solve_block(
        quarter_axes, block, order=1, integration=integration, symmetry_quarter=True
    )
    x, y, z = axes
    displacement = np.zeros((len(x), len(y), len(z), 3))
    reaction = np.zeros((len(y), len(z), 3))
    ix = np.arange(len(x))
    cy, cz = len(y) // 2, len(z) // 2
    for sy, sz in product((-1, 1), repeat=2):
        iy, iz = cy + sy * np.arange(cy + 1), cz + sz * np.arange(cz + 1)
        direction = np.array([1, sy, sz])
        # 镜像改变对应横向分量的符号；公共支承节点叠加各子域的结点力。
        displacement[np.ix_(ix, iy, iz)] = quarter.displacement_mm * direction
        reaction[np.ix_(iy, iz)] += quarter.support_reaction_n * direction
    if abs(math.fsum(reaction[:, :, 0].ravel()) + block.force_n) > residual_limit_n(block.force_n):
        raise RuntimeError("镜像恢复的全截面反力未满足轴向合力校核。")
    return BlockSolution(
        (np.asarray(x), np.asarray(y), np.asarray(z)),
        displacement,
        reaction,
        quarter.free_residual_n,
    )


def _evaluate_case(
    case: NativeBlock, projected: Sequence[FloatArray], divisions: tuple[int, ...] | None
) -> dict[str, Any]:
    grid = SupportGrid.from_case(case)
    methods = {
        name: method
        for name, (version, _) in case.backends.items()
        if (
            method := _FULL_FORMULATIONS.get(name)
            if case.element_type == ElementType.C3D8.value
            else _REDUCED_FORMULATIONS.get((name, version))
        )
        is not None
    }
    discrete: dict[Integration, BlockSolution] = {}
    domain: dict[str, Any] = {}
    if methods:
        mirrored = _mirrored_section(case.axes)
        quarter_axes = mirrored[0] if mirrored is not None else None
        domain = (
            {"kind": "full"}
            if mirrored is None
            else {
                "kind": "quarter",
                "max_mirror_error_mm": mirrored[1],
            }
        )
        discrete = {
            name: _solve_discrete(case.axes, case.block, name, quarter_axes)
            for name in dict.fromkeys(methods.values())
        }
    _, base_frames = case.backends["calculix"]
    frames: list[dict[str, Any]] = []
    for index, frame in enumerate(base_frames):
        scale = frame.step.load_scale
        same = _same_discretization(case, grid, methods, discrete, index, scale)
        result = {
            "status": same["status"],
            "step_id": frame.step.step_id,
            "sequence": frame.step.sequence,
            "increment": frame.increment,
            "total_time": frame.total_time,
            "force_n": scale * case.block.force_n,
            "same_discretization": same,
        }
        if divisions is not None:
            reactions = [grid.field(field, scale) for field in projected]
            stability = reference_stability(grid, reactions, divisions)
            engineering = {
                name: compare_engineering(
                    grid, native_reactions(name, history[index]), reactions[-1], stability
                )
                for name, (_, history) in case.backends.items()
            }
            statuses = [row["status"] for row in engineering.values()]
            if discrete:
                statuses.append(same["status"])
            result.update(
                status=combined_status(*statuses),
                reference_stability=stability,
                projected_reference=reactions[-1],
                engineering=engineering,
            )
        frames.append(result)
    return {
        "status": combined_status(*(frame["status"] for frame in frames)),
        "source": case.manifest.parent.name,
        "source_manifest_sha256": case.manifest_sha256,
        "physical_case_digest": case.physical_case_digest,
        "input_mesh_sha256": case.mesh_digest,
        "element_type": case.element_type,
        "mesh_node_count": len(case.labels),
        "mesh_element_count": math.prod(len(axis) - 1 for axis in case.axes),
        **case.mesh_layout,
        "support_nodes_mm": grid.nodes,
        **({"same_mesh_domain": domain} if domain else {}),
        "backend_versions": {name: version for name, (version, _) in case.backends.items()},
        "frames": frames,
    }


def native_reactions(backend: str, frame: CaseEndFrame) -> dict[str, Any] | None:
    field = frame.fields.get("reaction_force")
    if isinstance(field, dict) and field.get("source") == _NATIVE_REACTION_SOURCE[backend]:
        return field
    return None


def _same_discretization(
    case: NativeBlock,
    grid: SupportGrid,
    methods: dict[str, Integration],
    solutions: dict[Integration, BlockSolution],
    frame: int,
    scale: float,
) -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = {}
    for name, (_, history) in case.backends.items():
        expected = methods.get(name)
        if expected is None:
            results[name] = {"status": "unverified", "reason": "solver_version_not_verified"}
            continue
        sample = history[frame]
        metrics: dict[str, dict[str, Any]] = {}
        for method, solution in solutions.items():
            reference = grid.field(solution.support_reaction_n, scale)
            reaction = grid.compare(native_reactions(name, sample), reference, _SAME_REACTION)
            displacement = _displacement_difference(case, sample, solution.displacement_mm * scale)
            metrics[method] = {
                "status": combined_status(reaction.status, displacement["status"]),
                "reaction": reaction.model_dump(mode="json", exclude_none=True),
                "displacement": displacement,
                "max_free_residual_n": solution.free_residual_n * abs(scale),
            }
        results[name] = {
            "status": metrics[expected]["status"],
            "reference_method": expected,
            "comparisons": metrics,
        }
    return {
        "status": combined_status(*(row["status"] for row in results.values())),
        "backends": results,
    }


def _displacement_difference(
    case: NativeBlock, frame: CaseEndFrame, reference: FloatArray
) -> dict[str, Any]:
    field = frame.fields.get("displacement")
    values = {}
    if isinstance(field, dict) and field.get("location") == "node" and field.get("unit") == "mm":
        components = field.get("components")
        if (
            isinstance(components, list)
            and tuple(str(v).lower() for v in components)
            in {("ux", "uy", "uz"), ("u1", "u2", "u3")}
            and isinstance(field.get("values"), dict)
        ):
            values = field["values"]
    compared = exceeded = 0
    maximum: dict[str, Any] | None = None
    for point, vector in zip(product(*case.axes), reference.reshape(-1, 3), strict=True):
        label = case.labels[point]
        actual = values.get(str(label))
        if not isinstance(actual, list) or len(actual) != 3:
            continue
        for dof, (native, expected) in enumerate(zip(actual, vector, strict=True), start=1):
            if not finite_value(native):
                continue
            error = abs(native - float(expected))
            if not finite_value(error):
                continue
            compared += 1
            limit = max(
                _SAME_DISPLACEMENT.absolute,
                _SAME_DISPLACEMENT.relative * max(abs(native), abs(expected)),
            )
            exceeded += int(error > limit)
            if maximum is None or error > maximum["absolute_error_mm"]:
                maximum = {
                    "node": label,
                    "position_mm": point,
                    "dof": dof,
                    "absolute_error_mm": error,
                }
    count = 3 * len(case.labels)
    return {
        "status": "unverified" if compared != count else "failed" if exceeded else "passed",
        "expected_dofs": count,
        "compared_dofs": compared,
        "coverage": compared / count,
        "exceeded_dofs": exceeded,
        "max_difference": maximum,
    }
