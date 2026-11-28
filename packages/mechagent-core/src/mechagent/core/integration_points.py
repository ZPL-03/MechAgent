"""线弹性实体的原生积分点场契约。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypeGuard

POINT_COORDINATES = "coordinates_ip"
GLOBAL_CARTESIAN = "global_cartesian"
POINT_FIELD_UNITS = {"stress": "MPa", "strain": "", "strain_energy_density": "N/mm^2"}
TENSOR_AXES = ("xx", "yy", "zz", "xy", "yz", "xz")
_NUMBERED_AXES = ("11", "22", "33", "12", "23", "13")
_AXIS_ALIASES = dict(zip(_NUMBERED_AXES, TENSOR_AXES, strict=True))


def integration_point_field(fields: Mapping[str, Any], quantity: str) -> Any:
    """按位置读取物理量，节点场和积分点场可使用同一物理量名。"""

    for key in (f"{quantity}_ip", quantity):
        field = fields.get(key)
        if isinstance(field, Mapping) and field.get("location") == "integration_point":
            return field
    return None


def finite_value(value: Any) -> TypeGuard[float | int]:
    if type(value) not in (float, int):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # 超出浮点表示范围的整数不是有效的求解输出值。
        return False


def point_coordinate_rows(field: Any) -> dict[str, Any] | None:
    """读取全局毫米坐标记录；点的有效性由使用者按覆盖范围校验。"""

    if (
        not isinstance(field, dict)
        or field.get("location") != "integration_point"
        or field.get("basis") != GLOBAL_CARTESIAN
        or field.get("unit") != "mm"
        or field.get("components") != ["x", "y", "z"]
    ):
        return None
    values = field.get("values")
    return values if isinstance(values, dict) else None


def tensor_axes(component: str, quantity: str) -> str | None:
    prefix = {"strain": "e", "stress": "s"}.get(quantity)
    if not prefix or not component.lower().startswith(prefix):
        return None
    axes = component[1:].lower()
    return _AXIS_ALIASES.get(axes, axes) if axes in (*_NUMBERED_AXES, *TENSOR_AXES) else None


@dataclass(frozen=True)
class PointTensorTransform:
    """全局对称张量的分量顺序与剪应变换算规则。"""

    order: tuple[int, ...]
    engineering_shear: bool

    @classmethod
    def from_field(cls, field: Mapping[str, Any], quantity: str) -> PointTensorTransform | None:
        components = field.get("components")
        if (
            field.get("basis") != GLOBAL_CARTESIAN
            or not isinstance(components, (list, tuple))
            or len(components) != 6
            or not all(isinstance(component, str) for component in components)
        ):
            return None
        axes = [tensor_axes(component, quantity) for component in components]
        if set(axes) != set(TENSOR_AXES):
            return None
        shear = field.get("shear_convention")
        if quantity == "strain" and shear not in ("tensor", "engineering"):
            return None
        return cls(
            tuple(axes.index(axis) for axis in TENSOR_AXES),
            quantity == "strain" and shear == "engineering",
        )

    def value(self, vector: Any) -> tuple[float, ...] | None:
        if (
            not isinstance(vector, (list, tuple))
            or len(vector) != 6
            or not all(finite_value(item) for item in vector)
        ):
            return None
        return tuple(
            vector[index] * (0.5 if self.engineering_shear and i >= 3 else 1.0)
            for i, index in enumerate(self.order)
        )


def canonical_point_tensor(field: Mapping[str, Any], quantity: str) -> dict[str, Any] | None:
    """统一全局六分量张量顺序；工程剪应变折算为张量剪应变。"""

    transform = PointTensorTransform.from_field(field, quantity)
    values = field.get("values")
    if transform is None or not isinstance(values, Mapping) or not values:
        return None
    canonical: dict[str, list[float]] = {}
    for label, vector in values.items():
        converted = transform.value(vector)
        if converted is None:
            return None
        canonical[label] = list(converted)
    prefix = "e" if quantity == "strain" else "s"
    return {
        **field,
        "components": [prefix + axis for axis in TENSOR_AXES],
        **({"shear_convention": "tensor"} if quantity == "strain" else {}),
        "values": canonical,
    }
