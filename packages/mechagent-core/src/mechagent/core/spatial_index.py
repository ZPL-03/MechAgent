"""单元和边界面片的包围盒索引。"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

from mechagent.core.tetrahedral import Vec3


class _Bounded(Protocol):
    @property
    def bounds_min(self) -> Vec3: ...

    @property
    def bounds_max(self) -> Vec3: ...


_T = TypeVar("_T", bound=_Bounded)


@dataclass(frozen=True)
class BoundsTree(Generic[_T]):
    minimum: Vec3
    maximum: Vec3
    children: tuple[BoundsTree[_T], ...] = ()
    items: tuple[_T, ...] = ()

    @classmethod
    def build(cls, items: list[_T]) -> BoundsTree[_T]:
        minimum, _ = bounds([item.bounds_min for item in items])
        _, maximum = bounds([item.bounds_max for item in items])
        if len(items) <= 8:
            return cls(minimum, maximum, items=tuple(items))
        axis = max(range(3), key=lambda index: maximum[index] - minimum[index])
        ordered = sorted(items, key=lambda item: item.bounds_min[axis] + item.bounds_max[axis])
        middle = len(ordered) // 2
        return cls(minimum, maximum, (cls.build(ordered[:middle]), cls.build(ordered[middle:])))

    def candidates(self, point: Vec3, margin: float = 0.0) -> Iterator[_T]:
        # 距离上限扩大候选包围盒，实际点到几何的距离由调用方检查。
        if _inside(point, self.minimum, self.maximum, margin):
            for child in self.children:
                yield from child.candidates(point, margin)
            for item in self.items:
                if _inside(point, item.bounds_min, item.bounds_max, margin):
                    yield item


def _inside(point: Vec3, minimum: Vec3, maximum: Vec3, margin: float) -> bool:
    return all(
        low - margin <= x <= high + margin
        for x, low, high in zip(point, minimum, maximum, strict=True)
    )


def bounds(points: Sequence[Vec3]) -> tuple[Vec3, Vec3]:
    x, y, z = zip(*points, strict=True)
    return ((min(x), min(y), min(z)), (max(x), max(y), max(z)))


def isoparametric_bounds(
    points: Sequence[Vec3], corners: int, edges: Sequence[tuple[int, int]]
) -> tuple[Vec3, Vec3]:
    # 二次等参像在 Bernstein 控制点凸包内；仅用 Lagrange 节点不能界定曲面。
    control = list(points[:corners])
    for (i, j), midpoint in zip(edges, points[corners:], strict=True):
        x, y, z = (
            m + (m - a) / 2.0 + (m - b) / 2.0
            for a, b, m in zip(points[i], points[j], midpoint, strict=True)
        )
        control.append((x, y, z))
    return bounds(control)
