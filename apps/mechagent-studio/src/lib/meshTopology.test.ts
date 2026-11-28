import { describe, expect, it } from "vitest";
import type { VisualizationScene, VisualizationSceneElement } from "../types";
import { meshSurface } from "./meshTopology";

function sceneMesh(
  geometry_type: string,
  element_type: string,
  elements: VisualizationSceneElement[],
): Pick<VisualizationScene, "geometry_type" | "mesh" | "nodes" | "elements"> {
  const labels = [...new Set(elements.flatMap(({nodes}) => nodes))];
  return {
    geometry_type, elements,
    mesh: { element_type, node_count: labels.length, element_count: elements.length, seed_size: 1, source: "solver" },
    nodes: labels.map((id) => ({ id, position: [0, 0, 0], displacement: [0, 0, 0], scalar: 0 })),
  };
}

function edgeKeys(edges: [number, number][]) {
  return edges.map(([a, b]) => a < b ? `${a},${b}` : `${b},${a}`);
}

describe("meshSurface", () => {
  it("保留 C3D10 的中边节点但不绘制共享的内部曲面", () => {
    const first = [101, 102, 103, 104, 105, 106, 107, 108, 109, 110];
    const second = [101, 103, 102, 111, 107, 106, 105, 112, 113, 114];
    const surface = meshSurface(sceneMesh("solid", "C3D8R", [
      { id: 201, type: "C3D10", nodes: first },
      { id: 215, type: "C3D10", nodes: second },
    ]));
    const shared = new Set([101, 102, 103, 105, 106, 107]);
    expect(surface.tetrahedral).toBe(true);
    expect(surface.triangles).toHaveLength(24);
    expect(surface.triangles.some((face) => face.every((id) => shared.has(id)))).toBe(false);
    expect(surface.triangles.some((face) => face.includes(114))).toBe(true);
    const edges = edgeKeys(surface.edges);
    expect(edges).toHaveLength(18);
    expect(edges).toContain("101,105");
    expect(edges).toContain("102,105");
    expect(edges).not.toContain("101,102");
  });

  it.each(["C3D8", "C3D8R"])("只绘制 %s 规则六面体的外表面", (type) => {
    const surface = meshSurface(sceneMesh("solid", type, [
      { id: 11, type, nodes: [1, 2, 3, 4, 5, 6, 7, 8] },
      { id: 12, type, nodes: [2, 9, 10, 3, 6, 11, 12, 7] },
    ]));
    const interfaceNodes = new Set([2, 3, 6, 7]);
    expect(surface.triangles).toHaveLength(20);
    expect(surface.triangles.some((face) => face.every((id) => interfaceNodes.has(id)))).toBe(false);
  });

  it("按存档元素类型区分四节点四面体与四节点壳", () => {
    const element = { id: 1, nodes: [1, 2, 3, 4] };
    expect(meshSurface(sceneMesh("solid", "C3D4", [element])).triangles).toHaveLength(4);
    expect(meshSurface(sceneMesh("plate", "S4", [element])).triangles).toHaveLength(2);
    expect(meshSurface(sceneMesh("solid", "C3D8R", [element])).triangles).toHaveLength(0);
  });
});
