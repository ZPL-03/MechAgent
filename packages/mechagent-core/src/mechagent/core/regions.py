"""案例和 CAD 适配器共享的区域名称规范。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeVar

_NodeLabel = TypeVar("_NodeLabel", int, str)

REGION_ALIASES: dict[str, tuple[str, ...]] = {
    "x_min": ("root", "fixed_end", "left_end"),
    "x_max": ("tip", "right_end", "loaded_end", "end_face", "free_end"),
    "z_max": ("top_surface", "top"),
    "z_min": ("bottom_surface", "bottom"),
}


def axial_end_tolerance(length: float) -> float:
    """用于识别 X 向端面的网格坐标公差。"""

    return max(1e-8, length * 1e-8)


def axial_end_nodes(
    nodes: Mapping[_NodeLabel, tuple[float, float, float]], *, upper: bool
) -> list[_NodeLabel]:
    """以完整网格的 x 极值定位轴向端面，端面公差随轴向长度变化。"""

    if not nodes:
        return []
    positions = [point[0] for point in nodes.values()]
    lower, higher = min(positions), max(positions)
    span = higher - lower
    if span <= 0:
        return []
    target = higher if upper else lower
    tolerance = axial_end_tolerance(span)
    return [label for label, point in nodes.items() if abs(point[0] - target) <= tolerance]


def normalize_region_name(value: str) -> str:
    """去除首尾空白并统一区域名称中的大小写、连接符和空格。"""

    return value.strip().lower().replace("-", "_").replace(" ", "_")


def canonical_region_name(value: str) -> str:
    """返回区域名称对应的规范拓扑区域名称。"""

    normalized = normalize_region_name(value)
    for canonical, aliases in REGION_ALIASES.items():
        if normalized == canonical or normalized in aliases:
            return canonical
    return normalized


def region_family(value: str) -> tuple[str, ...]:
    """返回规范区域及其兼容别名。"""

    canonical = canonical_region_name(value)
    return (canonical, *REGION_ALIASES.get(canonical, ()))
