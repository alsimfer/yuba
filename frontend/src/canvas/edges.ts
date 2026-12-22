import type { LayoutResult, YubaEdge } from "../types";
import { mergedEdgeLabel, mergedEdgeWidth, visibleEdges, type VisibleEdge } from "./geometry";
import type { ThemePalette } from "./theme";

/** What the user points at or has picked; decides which edges are lit. */
export interface EdgeFocus {
  selectedNodeId: string | null;
  selectedGroupId: string | null;
  hoveredNodeId?: string | null;
  hoveredGroupId?: string | null;
  /** Blast radius or variable reach: edges between two of these nodes are lit. */
  highlightedNodes: Set<string> | null;
}

/** `up` / `down` touch the selected or hovered box, `reached` lies inside a blast radius, the rest is ambient. */
export type EdgeRole = "up" | "down" | "reached" | "rest" | "muted";

export interface DrawnEdge extends VisibleEdge {
  role: EdgeRole;
  /** Lit by the selection or blast radius, not only by the pointer. */
  picked: boolean;
  /** Touches the hovered box. */
  hovered: boolean;
}

export interface EdgeStyle {
  stroke: string;
  alpha: number;
  width: number;
  /** Arrowhead length, 0 for none. */
  arrow: number;
  label: string;
}

/** Arrowhead length per line width. */
export const ARROW_RATIO = 3;

const UP = 1;
const DOWN = 2;
const REACHED = 4;

/** The hovered box if its edges can be lit: a visible card or a collapsed group, never an open group. */
function hoverTarget(layout: LayoutResult, focus: EdgeFocus): string | null {
  const { hoveredNodeId, hoveredGroupId } = focus;
  if (hoveredNodeId && layout.nodePositions.has(hoveredNodeId)) return hoveredNodeId;
  if (hoveredGroupId && layout.groupById.get(hoveredGroupId)?.collapsed) return hoveredGroupId;
  return null;
}

/** The selected group with every visible group inside it, or null without one. */
function selectedGroups(layout: LayoutResult, focus: EdgeFocus): Set<string> | null {
  const id = focus.selectedGroupId;
  // A variable's reach is narrower than its module, so it wins over the module's own edges.
  if (!id || focus.highlightedNodes) return null;
  const group = layout.groupById.get(id);
  if (!group || group.kind === "root") return null;
  const inside = new Set([id]);
  // Parents come before their children in `layout.groups`.
  for (const g of layout.groups) if (g.parentId !== null && inside.has(g.parentId)) inside.add(g.id);
  return inside;
}

/** Visible edges with their role in the current focus. O(N + E). */
export function drawnEdges(
  edges: YubaEdge[],
  layout: LayoutResult,
  hiddenNodeIds: Set<string>,
  focus: EdgeFocus,
): DrawnEdge[] {
  const sel = focus.selectedNodeId;
  const hl = focus.highlightedNodes;
  const hover = hoverTarget(layout, focus);
  const groups = selectedGroups(layout, focus);
  const inGroup = (id: string): boolean =>
    groups !== null && (groups.has(id) || groups.has(layout.nodePositions.get(id)?.groupId ?? ""));
  const ambient: EdgeRole = sel || hl || hover || groups ? "muted" : "rest";

  return visibleEdges(edges, layout, hiddenNodeIds, (e) =>
    (sel !== null && e.target === sel ? UP : 0) |
    (sel !== null && e.source === sel ? DOWN : 0) |
    (hl !== null && hl.has(e.source) && hl.has(e.target) ? REACHED : 0),
  ).map((v) => {
    let flags = v.flags;
    let inside = false;
    if (groups !== null) {
      const from = inGroup(v.sourceId);
      const to = inGroup(v.targetId);
      inside = from && to;
      if (to && !from) flags |= UP;
      else if (from && !to) flags |= DOWN;
    }
    const hoverFlag = hover === null ? 0 : v.targetId === hover ? UP : v.sourceId === hover ? DOWN : 0;
    // The selection's own direction wins, so hovering never recolours its edges.
    const dir = flags & (UP | DOWN) || hoverFlag;
    let role: EdgeRole = inside && hover === null ? "rest" : ambient;
    if (dir & UP) role = "up";
    else if (dir & DOWN) role = "down";
    else if (flags & REACHED) role = "reached";
    return { ...v, role, picked: flags !== 0, hovered: hoverFlag !== 0 };
  });
}

/** Traffic, hand-drawn links and diff changes carry a message of their own, so they stay a step above the rest. */
function isAccent(e: YubaEdge): boolean {
  return (
    e.kind === "traffic" ||
    e.kind === "custom" ||
    e.id.startsWith("user:") ||
    e.diffStatus === "added" ||
    e.diffStatus === "removed"
  );
}

/** One look for the canvas and both exports. Ambient edges are hairlines without arrowhead, badge or count width. */
export function edgeStyle(v: DrawnEdge, pal: ThemePalette): EdgeStyle {
  const e = v.edge;
  const lit = v.role !== "rest" && v.role !== "muted";
  let stroke = pal.edge[e.kind] ?? pal.edgeDefault;
  if (e.diffStatus === "added" || e.diffStatus === "removed") stroke = pal.diff[e.diffStatus].stroke;
  else if (v.role === "up" && e.kind !== "traffic") stroke = pal.upstream;
  else if (v.role === "down" && e.kind !== "traffic") stroke = pal.downstream;

  if (!lit) {
    const alpha = isAccent(e) ? pal.edgeAccentAlpha : pal.edgeAmbientAlpha;
    return { stroke, alpha: alpha[v.role as "rest" | "muted"], width: isAccent(e) ? 1.3 : 1, arrow: 0, label: "" };
  }
  const direct = v.role !== "reached";
  const width = (direct ? 2.3 : 2) * mergedEdgeWidth(v.count);
  return {
    stroke,
    alpha: direct ? 0.95 : 0.85,
    width,
    arrow: width * ARROW_RATIO,
    label: v.count > 1 ? mergedEdgeLabel(e.kind, v.count) : e.label,
  };
}

const CELL = 8;

/** Occupancy grid that keeps edge labels from overlapping: the first label to claim a spot gets it. */
export class LabelGrid {
  private taken = new Set<number>();

  claim(x0: number, y0: number, x1: number, y1: number): boolean {
    const cells: number[] = [];
    for (let cx = Math.floor(x0 / CELL); cx <= Math.floor(x1 / CELL); cx++) {
      for (let cy = Math.floor(y0 / CELL); cy <= Math.floor(y1 / CELL); cy++) {
        const key = cx * 100003 + cy;
        if (this.taken.has(key)) return false;
        cells.push(key);
      }
    }
    for (const key of cells) this.taken.add(key);
    return true;
  }
}
