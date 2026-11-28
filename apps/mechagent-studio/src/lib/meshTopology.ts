import type { VisualizationScene } from "../types";

type Edge = [number, number];
type Triangle = [number, number, number];
type Mesh = Pick<VisualizationScene, "geometry_type" | "mesh" | "nodes" | "elements">;
type Element = Mesh["elements"][number];

type Surface = {
  triangles: Triangle[];
  edges: Edge[];
  nodes: number[];
  tetrahedral: boolean;
};

// 每个面的顺序为三个角点、对应 12、23、31 边上的中边节点。
const TETRA_FACES = [[0, 2, 1, 6, 5, 4], [0, 1, 3, 4, 8, 7], [1, 2, 3, 5, 9, 8], [2, 0, 3, 6, 7, 9]];
const HEX_FACES = [
  [0, 3, 2, 1], [4, 5, 6, 7], [0, 1, 5, 4],
  [1, 2, 6, 5], [2, 3, 7, 6], [3, 0, 4, 7],
];

function elementType(element: Element, scene: Mesh) {
  if (element.type) return element.type.toUpperCase();
  // 存档场景没有单元级类型；S4 请求的旧网格可以同时含三角壳。
  if (scene.geometry_type.toLowerCase() === "plate" && element.nodes.length === 3) return "S3";
  return scene.mesh.element_type.toUpperCase();
}

function facesForElement(element: Element, type: string): number[][] {
  const { nodes } = element;
  if (type === "S3" && nodes.length === 3) return [nodes];
  if (["S4", "S4R", "CPS4"].includes(type) && nodes.length === 4) return [nodes];
  if ((type === "C3D8" || type === "C3D8R") && nodes.length === 8) {
    return HEX_FACES.map((face) => face.map((i) => nodes[i]));
  }
  if (type === "C3D4" && nodes.length === 4) return TETRA_FACES.map((face) => face.slice(0, 3).map((i) => nodes[i]));
  if (type === "C3D10" && nodes.length === 10) {
    return TETRA_FACES.map((face) => face.map((i) => nodes[i]));
  }
  return [];
}

export function meshSurface(scene: Mesh): Surface {
  const boundary = new Map<string, { nodes: number[]; count: number }>();
  const shellFaces: number[][] = [];
  const available = new Set(scene.nodes.map((node) => node.id));
  let tetrahedral = false;

  for (const element of scene.elements) {
    if (!element.nodes.every((id) => available.has(id))) continue;
    const type = elementType(element, scene);
    const faces = facesForElement(element, type);
    tetrahedral ||= faces.length > 0 && (type === "C3D4" || type === "C3D10");
    for (const face of faces) {
      if (!type.startsWith("C3D")) {
        shellFaces.push(face);
        continue;
      }
      // 完整连接相同且由多个实体共享的面属于内部，不参与外表面绘制。
      const key = [...face].sort((a, b) => a - b).join(",");
      const previous = boundary.get(key);
      if (previous) previous.count += 1;
      else boundary.set(key, { nodes: face, count: 1 });
    }
  }

  const triangles: Triangle[] = [];
  const edges = new Map<string, Edge>();
  const nodes = new Set<number>();
  for (const { nodes: face, count } of boundary.values()) {
    if (count === 1) shellFaces.push(face);
  }
  for (const face of shellFaces) {
    const [a, b, c, d, e, f] = face;
    // 二次面用真实中边节点划分为四个平面片，线框沿边界的半边绘制。
    if (face.length === 6) triangles.push([a, d, f], [d, b, e], [f, e, c], [d, e, f]);
    else {
      triangles.push([a, b, c]);
      if (face.length === 4) triangles.push([a, c, d]);
    }
    const perimeter = face.length === 6 ? [a, d, b, e, c, f] : face;
    for (let i = 0; i < perimeter.length; i++) {
      const start = perimeter[i];
      const end = perimeter[(i + 1) % perimeter.length];
      const key = start < end ? `${start},${end}` : `${end},${start}`;
      edges.set(key, [start, end]);
      nodes.add(start);
    }
  }
  return { triangles, edges: [...edges.values()], nodes: [...nodes], tetrahedral };
}
