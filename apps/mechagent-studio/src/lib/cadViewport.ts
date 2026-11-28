import * as THREE from "three";
import type { CADFaceRole } from "../hooks/useCADCaseDraft";
import type { CADPreview, CADSurfacePreview } from "../types";

export type CADView = {
  surface: CADSurfacePreview;
  geometry: CADPreview["geometry"];
  faceOrders: ReadonlyMap<string, number>;
  roles: Record<string, CADFaceRole>;
  activeFace?: string;
  onSelectFace: (face: string) => void;
};


type CADPalette = Record<"neutral" | "edge" | "fixed" | "loaded" | "selected", THREE.Color>;

const CAD_ACTOR_NAME = "cad-surface";

export function buildCADActor(surface: CADSurfacePreview, origin: [number, number, number]) {
  const actor = new THREE.Group();
  actor.name = CAD_ACTOR_NAME;
  actor.position.fromArray(origin);
  for (const [face, triangles] of Object.entries(surface.faces)) {
    // 局部索引只在同一个 CAD 面内共享法向，保留相邻面的折边。
    const positions: number[] = [];
    const localIndices = new Map<number, number>();
    const indices = triangles.flatMap((triangle) => triangle.map((index) => {
      const existing = localIndices.get(index);
      if (existing !== undefined) return existing;
      const next = localIndices.size;
      localIndices.set(index, next);
      const [x, y, z] = surface.vertices[index];
      positions.push(x - origin[0], y - origin[1], z - origin[2]);
      return next;
    }));
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.Float32BufferAttribute(positions, 3));
    geometry.setIndex(indices);
    geometry.computeVertexNormals();
    const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({
      side: THREE.DoubleSide, roughness: 0.75, polygonOffset: true, polygonOffsetFactor: 1,
    }));
    mesh.name = face;
    mesh.add(new THREE.LineSegments(new THREE.EdgesGeometry(geometry, 180), new THREE.LineBasicMaterial()));
    actor.add(mesh);
  }
  return actor;
}

export function applyCADColors(root: THREE.Group, cad: CADView | undefined, palette: CADPalette) {
  const actor = root.getObjectByName(CAD_ACTOR_NAME);
  if (!actor || !cad) return;
  const { neutral, edge, fixed, loaded, selected } = palette;
  for (const face of actor.children) {
    if (!(face instanceof THREE.Mesh) || !(face.material instanceof THREE.MeshStandardMaterial)) continue;
    const role = cad.roles[face.name];
    const color = role === "fixed" ? fixed : role === "loaded" ? loaded : neutral;
    const active = face.name === cad.activeFace;
    face.material.color.copy(color);
    if (active) face.material.color.lerp(selected, 0.45);
    const outline = face.children[0];
    if (outline instanceof THREE.LineSegments && outline.material instanceof THREE.LineBasicMaterial) {
      outline.material.color.copy(active ? selected : edge);
    }
  }
}

export function bindCADPicking(
  canvas: HTMLCanvasElement, camera: THREE.PerspectiveCamera, root: THREE.Group,
  currentCAD: () => CADView | undefined,
) {
  const ray = new THREE.Raycaster();
  let start: { pointer: number; x: number; y: number } | undefined;
  const down = (event: PointerEvent) => {
    const cad = currentCAD();
    start = event.isPrimary && event.button === 0 && cad?.faceOrders.size
      ? { pointer: event.pointerId, x: event.clientX, y: event.clientY } : undefined;
  };
  const move = (event: PointerEvent) => {
    if (start?.pointer === event.pointerId && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 5) {
      start = undefined;
    }
  };
  const cancel = () => { start = undefined; };
  const up = (event: PointerEvent) => {
    move(event);
    const click = start?.pointer === event.pointerId;
    cancel();
    const cad = currentCAD();
    const actor = root.getObjectByName(CAD_ACTOR_NAME);
    if (!click || !cad || !actor) return;
    const rect = canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    camera.updateMatrixWorld();
    actor.updateWorldMatrix(true, true);
    ray.setFromCamera(new THREE.Vector2(
      2 * (event.clientX - rect.left) / rect.width - 1,
      1 - 2 * (event.clientY - rect.top) / rect.height,
    ), camera);
    // 只采用最前方实际可见的面，忽略背景、网格线和实体背面。
    const face = ray.intersectObjects(actor.children, false)[0]?.object.name;
    if (face && cad.faceOrders.has(face)) cad.onSelectFace(face);
  };
  canvas.addEventListener("pointerdown", down);
  canvas.addEventListener("pointermove", move);
  canvas.addEventListener("pointerup", up);
  canvas.addEventListener("pointercancel", cancel);
  return () => {
    canvas.removeEventListener("pointerdown", down);
    canvas.removeEventListener("pointermove", move);
    canvas.removeEventListener("pointerup", up);
    canvas.removeEventListener("pointercancel", cancel);
  };
}
