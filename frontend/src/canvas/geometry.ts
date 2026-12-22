import type { LayoutGroup, LayoutNodePos, LayoutResult, Rect, YubaEdge } from "../types";

export interface EdgeGeometry {
  x1: number;
  y1: number;
  cx: number;
  cy: number;
  x2: number;
  y2: number;
  /** Point on the curve at t = 0.5, where a label sits. */
  mx: number;
  my: number;
  /** Direction of the curve at its end, for the arrowhead. */
  angle: number;
}

/** Point where the ray from the rectangle's centre towards (tx, ty) leaves the rectangle (plus a small gap). */
export function clipToRect(r: Rect, tx: number, ty: number, gap = 3): { x: number; y: number } {
  const cx = r.x + r.w / 2;
  const cy = r.y + r.h / 2;
  const dx = tx - cx;
  const dy = ty - cy;
  if (dx === 0 && dy === 0) return { x: cx, y: cy };
  const hw = r.w / 2 + gap;
  const hh = r.h / 2 + gap;
  const s = Math.min(dx !== 0 ? hw / Math.abs(dx) : Infinity, dy !== 0 ? hh / Math.abs(dy) : Infinity);
  return { x: cx + dx * s, y: cy + dy * s };
}

/**
 * Gently curved edge between two boxes. Ends sit on the box borders (not the centres), so arrowheads
 * and labels stay visible instead of being painted over by the target box.
 */
export function edgeGeometry(a: Rect, b: Rect): EdgeGeometry {
  const ax = a.x + a.w / 2;
  const ay = a.y + a.h / 2;
  const bx = b.x + b.w / 2;
  const by = b.y + b.h / 2;
  const dx = bx - ax;
  const dy = by - ay;
  const dist = Math.hypot(dx, dy) || 1;
  const bend = Math.min(36, dist * 0.12);
  const cx = (ax + bx) / 2 - (dy / dist) * bend;
  const cy = (ay + by) / 2 + (dx / dist) * bend;
  const p1 = clipToRect(a, cx, cy);
  const p2 = clipToRect(b, cx, cy);
  return {
    x1: p1.x,
    y1: p1.y,
    cx,
    cy,
    x2: p2.x,
    y2: p2.y,
    mx: 0.25 * p1.x + 0.5 * cx + 0.25 * p2.x,
    my: 0.25 * p1.y + 0.5 * cy + 0.25 * p2.y,
    angle: Math.atan2(p2.y - cy, p2.x - cx),
  };
}

/** Where a line with an arrowhead of length `size` stops, so a thick line never pokes out of the head's tip. */
export function lineEnd(g: EdgeGeometry, size: number): { x: number; y: number } {
  const back = Math.min(size * 0.9, Math.hypot(g.x2 - g.x1, g.y2 - g.y1) * 0.6);
  return { x: g.x2 - back * Math.cos(g.angle), y: g.y2 - back * Math.sin(g.angle) };
}

/** Rectangle an edge endpoint attaches to: the node itself, or the collapsed group that hides it. */
export function endpointRect(id: string, layout: LayoutResult): Rect | undefined {
  const pos = layout.nodePositions.get(id);
  if (pos) return pos;
  const proxy = layout.nodeProxy.get(id);
  return proxy ? layout.groupById.get(proxy) : undefined;
}

/** Every box except the diagram root can be collapsed, as long as it holds resources. */
export function isCollapsible(g: LayoutGroup): boolean {
  return g.kind !== "root" && g.nodeCount > 0;
}

/** The [+] / [−] button in a group header (world coordinates). */
export function groupToggleRect(g: Rect): Rect {
  return { x: g.x + g.w - 28, y: g.y + 6, w: 18, h: 18 };
}

export function hitGroupToggle(g: LayoutGroup, wx: number, wy: number): boolean {
  if (!isCollapsible(g)) return false;
  const r = groupToggleRect(g);
  const slop = 4;
  return wx >= r.x - slop && wx <= r.x + r.w + slop && wy >= r.y - slop && wy <= r.y + r.h + slop;
}

export interface VisibleEdge {
  /** First underlying edge; its kind, label and diff status style the line. */
  edge: YubaEdge;
  /** Visible endpoints: a node id, or the collapsed group standing in for hidden nodes. */
  sourceId: string;
  targetId: string;
  sp: Rect;
  tp: Rect;
  /** Underlying edges merged into this line (> 1 only for edges into collapsed boxes). */
  count: number;
  /** OR of `flagsOf` over the merged edges. */
  flags: number;
}

/**
 * Edges as drawn: edges between visible nodes pass through; edges into collapsed boxes are rerouted
 * to the box and merged into one line per (source box, target box, kind), dropping those whose ends
 * fall into the same box. O(E).
 */
export function visibleEdges(
  edges: YubaEdge[],
  layout: LayoutResult,
  hiddenNodeIds: Set<string>,
  flagsOf?: (e: YubaEdge) => number,
): VisibleEdge[] {
  const out: VisibleEdge[] = [];
  const merged = new Map<string, VisibleEdge>();
  for (let i = 0; i < edges.length; i++) {
    const e = edges[i];
    if (hiddenNodeIds.has(e.source) || hiddenNodeIds.has(e.target)) continue;
    const sProxy = layout.nodeProxy.get(e.source);
    const tProxy = layout.nodeProxy.get(e.target);
    const sourceId = sProxy ?? e.source;
    const targetId = tProxy ?? e.target;
    if (sourceId === targetId) continue;
    const sp = endpointRect(e.source, layout);
    const tp = endpointRect(e.target, layout);
    if (!sp || !tp) continue;
    const flags = flagsOf ? flagsOf(e) : 0;
    if (sProxy === undefined && tProxy === undefined) {
      out.push({ edge: e, sourceId, targetId, sp, tp, count: 1, flags });
      continue;
    }
    const key = `${e.kind}\u0000${sourceId}\u0000${targetId}`;
    const prev = merged.get(key);
    if (prev) {
      prev.count++;
      prev.flags |= flags;
      continue;
    }
    const v: VisibleEdge = { edge: e, sourceId, targetId, sp, tp, count: 1, flags };
    merged.set(key, v);
    out.push(v);
  }
  return out;
}

const KIND_NOUN: Record<string, string> = { value_flow: "refs", ordering: "deps" };

/** Badge text of a merged edge, e.g. "42 refs" or "14 traffic". */
export function mergedEdgeLabel(kind: string, count: number): string {
  return `${count} ${KIND_NOUN[kind] ?? kind}`;
}

/** Stroke width factor of a merged edge: grows with the count, capped. */
export function mergedEdgeWidth(count: number): number {
  return count <= 1 ? 1 : Math.min(2.6, 1 + Math.log2(count) * 0.4);
}

const CELL = 256;

/**
 * Uniform-grid index over node boxes: built in O(N), answers point queries in O(1) on average,
 * so hover and click stay cheap at 100k nodes.
 */
export class NodeHitIndex {
  private cells = new Map<number, LayoutNodePos[]>();

  constructor(positions: Iterable<LayoutNodePos>) {
    for (const p of positions) {
      const x0 = Math.floor(p.x / CELL);
      const x1 = Math.floor((p.x + p.w) / CELL);
      const y0 = Math.floor(p.y / CELL);
      const y1 = Math.floor((p.y + p.h) / CELL);
      for (let cx = x0; cx <= x1; cx++) {
        for (let cy = y0; cy <= y1; cy++) {
          const key = cellKey(cx, cy);
          const list = this.cells.get(key);
          if (list) list.push(p);
          else this.cells.set(key, [p]);
        }
      }
    }
  }

  hit(wx: number, wy: number, hidden?: Set<string>): LayoutNodePos | null {
    const list = this.cells.get(cellKey(Math.floor(wx / CELL), Math.floor(wy / CELL)));
    if (!list) return null;
    for (const p of list) {
      if (hidden?.has(p.id)) continue;
      if (wx >= p.x && wx <= p.x + p.w && wy >= p.y && wy <= p.y + p.h) return p;
    }
    return null;
  }
}

function cellKey(cx: number, cy: number): number {
  // Pack two signed cell coordinates (|c| < 2^20) into one safe integer key.
  return (cx + 0x100000) * 0x200000 + (cy + 0x100000);
}
