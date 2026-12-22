import type {
  EdgeMode,
  LayoutGroup,
  LayoutNodePos,
  LayoutResult,
  Rect,
  YubaEdge,
  YubaNode,
} from "../types";
import { FLOW_DASH, MAX_FLOW_EDGES, type ExitingGroup, type ExitingNode } from "./animator";
import { ARROW_RATIO, LabelGrid, drawnEdges, edgeStyle } from "./edges";
import { edgeGeometry, groupToggleRect, isCollapsible, lineEnd, type NodeHitIndex } from "./geometry";
import { categoryAccent, getThemePalette, type ThemeName } from "./theme";

export interface Viewport {
  x: number; // world offset X in screen pixels
  y: number; // world offset Y in screen pixels
  zoom: number;
}

export interface RenderState {
  theme: ThemeName;
  layout: LayoutResult;
  nodesById: Map<string, YubaNode>;
  edges: YubaEdge[];
  edgeMode: EdgeMode;
  selectedNodeId: string | null;
  selectedGroupId: string | null;
  hoveredNodeId: string | null;
  hoveredGroupId?: string | null;
  highlightedNodes: Set<string> | null; // non-null dims all other nodes (blast radius, variable reachability, filter)
  upstreamNodes: Set<string>;
  downstreamNodes: Set<string>;
  hiddenNodeIds: Set<string>;
  linkDraftSourceId: string | null;
  pointerWorld: { x: number; y: number } | null;
  dragState: {
    kind: "node" | "group";
    id: string;
    targetSiblingId: string | null;
    curX: number;
    curY: number;
  } | null;
  groupAlpha?: Map<string, number> | null;
  nodeAlpha?: Map<string, number> | null;
  exitingGroups?: ExitingGroup[];
  exitingNodes?: ExitingNode[];
  /** Dash phase (unscaled px, below FLOW_PERIOD) of the directional flow on highlighted edges; null draws none. */
  edgeFlowPhase?: number | null;
}

export interface RenderOptions {
  /** Explicit surface size (offscreen export); defaults to the canvas' CSS size and devicePixelRatio. */
  width?: number;
  height?: number;
  dpr?: number;
  /** Full detail at any zoom, no background grid, no edge thinning: for image export. */
  exportMode?: boolean;
}

function roundRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number,
): void {
  const rad = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.moveTo(x + rad, y);
  ctx.arcTo(x + w, y, x + w, y + h, rad);
  ctx.arcTo(x + w, y + h, x, y + h, rad);
  ctx.arcTo(x, y + h, x, y, rad);
  ctx.arcTo(x, y, x + w, y, rad);
  ctx.closePath();
}

function truncateText(ctx: CanvasRenderingContext2D, text: string, maxW: number): string {
  if (maxW <= 12) return "";
  if (ctx.measureText(text).width <= maxW) return text;
  let lo = 0;
  let hi = text.length;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (ctx.measureText(text.slice(0, mid) + "…").width <= maxW) lo = mid;
    else hi = mid - 1;
  }
  return lo > 0 ? text.slice(0, lo) + "…" : "";
}

/** Paint one frame. Returns whether animated edge-flow dashes were drawn, i.e. whether another frame is needed. */
export function renderCanvas(
  canvas: HTMLCanvasElement,
  vp: Viewport,
  state: RenderState,
  opts: RenderOptions = {},
): boolean {
  const ctx = canvas.getContext("2d");
  if (!ctx) return false;
  const pal = getThemePalette(state.theme);
  let drewFlow = false;

  const exportMode = opts.exportMode === true;
  const dpr = opts.dpr ?? (window.devicePixelRatio || 1);
  const cssW = opts.width ?? canvas.clientWidth;
  const cssH = opts.height ?? canvas.clientHeight;
  if (canvas.width !== Math.round(cssW * dpr) || canvas.height !== Math.round(cssH * dpr)) {
    canvas.width = Math.round(cssW * dpr);
    canvas.height = Math.round(cssH * dpr);
  }

  ctx.save();
  ctx.scale(dpr, dpr);

  // Clean architectural dot grid background
  ctx.fillStyle = pal.canvasBg;
  ctx.fillRect(0, 0, cssW, cssH);

  if (!exportMode && vp.zoom >= 0.35) {
    const step = 28 * vp.zoom;
    const ox = ((vp.x % step) + step) % step;
    const oy = ((vp.y % step) + step) % step;
    ctx.fillStyle = pal.gridDot;
    for (let x = ox; x < cssW; x += step) {
      for (let y = oy; y < cssH; y += step) {
        ctx.fillRect(x, y, 1.5, 1.5);
      }
    }
  }

  // World bounds visible in viewport (for frustum culling)
  const viewMinX = -vp.x / vp.zoom - 60;
  const viewMinY = -vp.y / vp.zoom - 60;
  const viewMaxX = (cssW - vp.x) / vp.zoom + 60;
  const viewMaxY = (cssH - vp.y) / vp.zoom + 60;

  ctx.translate(vp.x, vp.y);
  ctx.scale(vp.zoom, vp.zoom);

  const lodDetail = exportMode || vp.zoom >= 0.42;
  const lodText = exportMode || vp.zoom >= 0.28;
  // Selection dims unrelated boxes only while relations are drawn; with Edges = None nothing is dimmed.
  const dimOnSelect = state.edgeMode !== "none";

  // 1. Draw Groups (ordered by depth from layout engine); collapsed boxes are painted after the edges,
  // like resource cards, so lines end at their border instead of crossing them.
  const groups = state.layout.groups;
  const collapsedBoxes: LayoutGroup[] = [];
  const drawGroup = (g: LayoutGroup, alphaMul = 1): void => {
    const st = pal.groups[g.kind];
    const isSel = state.selectedGroupId === g.id;
    const isHov = !exportMode && state.hoveredGroupId === g.id && isCollapsible(g);

    ctx.save();
    if (alphaMul < 1) ctx.globalAlpha *= alphaMul;
    roundRect(ctx, g.x, g.y, g.w, g.h, 10);
    if (g.collapsed) {
      if (isHov) {
        ctx.shadowColor = pal.collapsedShadowHover;
        ctx.shadowBlur = 14;
        ctx.shadowOffsetY = 3;
      }
      ctx.fillStyle = pal.collapsedBase;
      ctx.fill();
      ctx.shadowColor = "transparent";
    }
    ctx.fillStyle = st.fillCss;
    ctx.fill();
    ctx.lineWidth = isSel ? 2.2 / Math.min(1, vp.zoom) : isHov ? 1.6 : 1.1;
    ctx.strokeStyle = isSel ? pal.selected : isHov ? pal.hovered : st.stroke;
    if (st.dash) ctx.setLineDash(st.dash);
    ctx.stroke();
    ctx.setLineDash([]);

    const accent = g.category ? categoryAccent(pal, g.category) : null;
    if (accent && g.h > 30) {
      // Category colour stripe along the left border
      ctx.save();
      roundRect(ctx, g.x, g.y, g.w, g.h, 10);
      ctx.clip();
      ctx.fillStyle = accent;
      ctx.fillRect(g.x, g.y, 4, g.h);
      ctx.restore();
    }

    // Header bar
    if (lodText && g.h > 30) {
      const hh = Math.min(30, g.h);
      ctx.save();
      roundRect(ctx, g.x, g.y, g.w, hh, 10);
      ctx.clip();
      ctx.fillStyle = st.headerBg;
      ctx.fillRect(g.x, g.y, g.w, hh);
      if (accent) {
        ctx.fillStyle = accent;
        ctx.fillRect(g.x, g.y, 4, hh);
      }
      ctx.restore();

      ctx.textBaseline = "middle";
      let titleMaxW = g.w - 24;
      if (isCollapsible(g)) {
        // [+] / [−] toggle and resource count pill on the right of the header
        const tr = groupToggleRect(g);
        roundRect(ctx, tr.x, tr.y, tr.w, tr.h, 5);
        ctx.fillStyle = g.collapsed ? (accent ?? st.toggle) : isHov ? pal.toggleBgHover : pal.toggleBg;
        ctx.fill();
        ctx.lineWidth = 1.2;
        ctx.strokeStyle = isHov && !g.collapsed ? pal.hovered : accent ?? (g.collapsed ? st.toggle : st.stroke);
        ctx.stroke();
        ctx.strokeStyle = g.collapsed ? pal.toggleIcon : st.title;
        ctx.lineWidth = 1.8;
        ctx.lineCap = "round";
        const mx = tr.x + tr.w / 2;
        const my = tr.y + tr.h / 2;
        ctx.beginPath();
        ctx.moveTo(mx - 4.5, my);
        ctx.lineTo(mx + 4.5, my);
        if (g.collapsed) {
          ctx.moveTo(mx, my - 4.5);
          ctx.lineTo(mx, my + 4.5);
        }
        ctx.stroke();
        ctx.lineCap = "butt";

        ctx.font = "600 10.5px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
        const countText = String(g.nodeCount);
        const pw = ctx.measureText(countText).width + 12;
        const px0 = tr.x - 6 - pw;
        if (px0 > g.x + 60) {
          roundRect(ctx, px0, g.y + 7, pw, 16, 8);
          ctx.fillStyle = pal.badgeBg;
          ctx.fill();
          ctx.fillStyle = st.title;
          ctx.textAlign = "center";
          ctx.fillText(countText, px0 + pw / 2, g.y + 15.5);
          ctx.textAlign = "left";
          titleMaxW = px0 - 8 - (g.x + 12);
        } else {
          titleMaxW = tr.x - 6 - (g.x + 12);
        }
      }

      ctx.font = "600 12px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
      ctx.fillStyle = st.title;
      const badge = g.kind === "root" && g.nodeCount > 0 ? ` (${g.nodeCount})` : "";
      const title = truncateText(ctx, `${g.label}${badge}`, titleMaxW);
      ctx.fillText(title, g.x + 12, g.y + 15);

      if (g.collapsed && lodDetail) {
        ctx.font = "11px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
        ctx.fillStyle = pal.groupSubtitle;
        const plural = g.nodeCount === 1 ? "resource" : "resources";
        const body = g.subtitle || `${g.nodeCount} ${plural} · click to expand`;
        ctx.fillText(truncateText(ctx, body, g.w - 24), g.x + 12, g.y + 47);
      } else if (g.kind === "placeholder" && lodDetail && g.subtitle) {
        ctx.font = "11px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
        ctx.fillStyle = pal.groupSubtitle;
        ctx.fillText(truncateText(ctx, g.subtitle, g.w - 24), g.x + 12, g.y + 54);
      }
    }
    ctx.restore();
  };
  for (let i = 0; i < groups.length; i++) {
    const g = groups[i];
    if (g.x + g.w < viewMinX || g.x > viewMaxX || g.y + g.h < viewMinY || g.y > viewMaxY) {
      continue;
    }
    if (g.collapsed && g.kind !== "root") collapsedBoxes.push(g);
    else drawGroup(g, state.groupAlpha?.get(g.id) ?? 1);
  }

  // Exiting groups fading out during layout transitions
  if (!exportMode && state.exitingGroups && state.exitingGroups.length > 0) {
    for (let i = 0; i < state.exitingGroups.length; i++) {
      const eg = state.exitingGroups[i];
      const g = eg.group;
      if (g.x + g.w < viewMinX || g.x > viewMaxX || g.y + g.h < viewMinY || g.y > viewMaxY) continue;
      drawGroup(g, eg.alpha);
    }
  }

  // 2. Draw Edges (STRICT: when edgeMode === "none", draw ZERO edges even for selected node!)
  const edgeLabels: Array<{ text: string; x: number; y: number; color: string; scale: number; priority: number }> = [];
  // The hovered box and its neighbours are shown at full opacity even when a selection dims them.
  const hoverLit = new Set<string>();
  if (state.edgeMode !== "none") {
    const edges = state.edges;

    // Limit dense background edges when zoomed way out with 10k+ nodes, always draw selected node's edges
    const maxAmbientEdges = !exportMode && edges.length > 4000 && !state.selectedNodeId ? 2500 : edges.length;
    let drawnAmbient = 0;
    const drawn = drawnEdges(
      edges,
      state.layout,
      state.hiddenNodeIds,
      exportMode ? { ...state, hoveredNodeId: null, hoveredGroupId: null } : state,
    );

    // Arrowheads, labels and flow dashes keep their on-screen size when zoomed out.
    const scale = exportMode ? 1 : Math.max(1, 0.8 / vp.zoom);
    const flowDash = FLOW_DASH.map((d) => d * scale);
    let flowPhase = exportMode ? null : state.edgeFlowPhase ?? null;
    if (flowPhase !== null) {
      // A dense highlight (busy hub, large blast radius) stays still: marching dashes on it read as pulsating.
      let lit = 0;
      for (let i = 0; i < drawn.length; i++) if (drawn[i].picked || drawn[i].hovered) lit++;
      if (lit > MAX_FLOW_EDGES) flowPhase = null;
    }

    for (let i = 0; i < drawn.length; i++) {
      const v = drawn[i];
      if (v.hovered) hoverLit.add(v.sourceId).add(v.targetId);
      const geo = edgeGeometry(v.sp, v.tp);

      // Frustum cull edge bounding box (control point included)
      if (
        Math.max(geo.x1, geo.x2, geo.cx) < viewMinX ||
        Math.min(geo.x1, geo.x2, geo.cx) > viewMaxX ||
        Math.max(geo.y1, geo.y2, geo.cy) < viewMinY ||
        Math.min(geo.y1, geo.y2, geo.cy) > viewMaxY
      ) {
        continue;
      }

      if (v.role === "rest" || v.role === "muted") {
        if (drawnAmbient >= maxAmbientEdges) continue;
        drawnAmbient++;
      }

      const style = edgeStyle(v, pal);
      // Keep lines at least ~1 device pixel wide when zoomed out.
      const minWorld = 0.9 / Math.max(vp.zoom, 0.01);
      const lineW = Math.max(style.width, Math.min(minWorld, style.width * 2.5));
      // Edges of the focused box keep a readable arrowhead and label at any zoom; a blast radius only up close.
      const direct = v.role === "up" || v.role === "down";
      const annotated = style.arrow > 0 && (lodDetail || direct);
      const arrow = annotated ? Math.max(style.arrow * scale, lineW * ARROW_RATIO) : 0;
      const end = lineEnd(geo, arrow);
      ctx.save();
      ctx.globalAlpha = style.alpha;
      ctx.strokeStyle = style.stroke;
      ctx.fillStyle = style.stroke;
      ctx.lineWidth = lineW;
      if (v.edge.diffStatus === "removed" || v.edge.ambiguous) ctx.setLineDash([5, 4]);

      ctx.beginPath();
      ctx.moveTo(geo.x1, geo.y1);
      ctx.quadraticCurveTo(geo.cx, geo.cy, end.x, end.y);
      ctx.stroke();

      // Subtle animated directional flow overlay on the edges lit by the selection or the pointer
      if ((v.picked || v.hovered) && flowPhase !== null) {
        drewFlow = true;
        ctx.save();
        ctx.globalAlpha = 0.55;
        ctx.strokeStyle = pal.edgeFlow;
        ctx.lineWidth = Math.min(lineW, Math.max(1.2 * scale, lineW * 0.55));
        ctx.setLineDash(flowDash);
        ctx.lineDashOffset = -flowPhase * scale;
        ctx.beginPath();
        ctx.moveTo(geo.x1, geo.y1);
        ctx.quadraticCurveTo(geo.cx, geo.cy, end.x, end.y);
        ctx.stroke();
        ctx.restore();
      }
      ctx.setLineDash([]);

      if (annotated) {
        const ang = geo.angle;
        ctx.beginPath();
        ctx.moveTo(geo.x2, geo.y2);
        ctx.lineTo(geo.x2 - arrow * Math.cos(ang - 0.42), geo.y2 - arrow * Math.sin(ang - 0.42));
        ctx.lineTo(geo.x2 - arrow * Math.cos(ang + 0.42), geo.y2 - arrow * Math.sin(ang + 0.42));
        ctx.closePath();
        ctx.fill();

        // Painted after the boxes so labels stay readable
        if (style.label) {
          edgeLabels.push({
            text: style.label,
            x: geo.mx,
            y: geo.my,
            color: style.stroke,
            scale,
            priority: (v.hovered ? 2e9 : direct ? 1e9 : 0) + v.count,
          });
        }
      }
      ctx.restore();
    }
  }

  for (let i = 0; i < collapsedBoxes.length; i++) {
    const cg = collapsedBoxes[i];
    drawGroup(cg, state.groupAlpha?.get(cg.id) ?? 1);
  }

  // 3. Draw Nodes (frustum culled + LOD)
  const drawNodeCard = (nid: string, pos: LayoutNodePos, alphaOverride = 1): void => {
    if (pos.x + pos.w < viewMinX || pos.x > viewMaxX || pos.y + pos.h < viewMinY || pos.y > viewMaxY) {
      return;
    }
    const node = state.nodesById.get(nid);
    if (!node) return;

    const isSel = state.selectedNodeId === nid;
    const isHov = state.hoveredNodeId === nid;
    const isUp = state.upstreamNodes.has(nid);
    const isDown = state.downstreamNodes.has(nid);
    const dimmed =
      !hoverLit.has(nid) &&
      (state.highlightedNodes !== null
        ? !state.highlightedNodes.has(nid)
        : dimOnSelect && state.selectedNodeId !== null && !isSel && !isUp && !isDown);

    const accent =
      node.mode === "internet"
        ? pal.internetAccent
        : categoryAccent(pal, node.category);
    const diffStyle = node.diffStatus ? pal.diff[node.diffStatus] : null;

    ctx.save();
    if (alphaOverride < 1) ctx.globalAlpha *= alphaOverride;
    if (dimmed) ctx.globalAlpha *= 0.25;

    if (!lodDetail) {
      const changed = diffStyle && node.diffStatus !== "unchanged";
      if (pos.w * vp.zoom < 44) {
        // Fast LOD block when zoomed far out
        ctx.fillStyle = isSel ? pal.selected : changed ? diffStyle.stroke : accent;
        ctx.fillRect(pos.x, pos.y, pos.w, pos.h);
        ctx.restore();
        return;
      }
      // Compact card: still a readable label, drawn at a constant on-screen size.
      const px = 1 / vp.zoom;
      ctx.fillStyle = node.mode === "internet" ? pal.internetFill : changed ? diffStyle.fill : pal.cardFill;
      ctx.fillRect(pos.x, pos.y, pos.w, pos.h);
      ctx.fillStyle = accent;
      ctx.fillRect(pos.x, pos.y, 3 * px, pos.h);
      ctx.lineWidth = (isSel ? 2 : 1) * px;
      ctx.strokeStyle = isSel ? pal.selected : isUp ? pal.upstream : isDown ? pal.downstream : changed ? diffStyle.stroke : pal.cardStrokeCompact;
      ctx.strokeRect(pos.x, pos.y, pos.w, pos.h);
      if (pos.h * vp.zoom >= 11) {
        ctx.font = `600 ${9.5 * px}px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif`;
        ctx.fillStyle = pal.cardTitle;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(truncateText(ctx, node.label, pos.w - 10 * px), pos.x + 6 * px, pos.y + pos.h / 2);
      }
      ctx.restore();
      return;
    }

    // Elevation shadow only on the hovered or selected card: blurring every card is too slow on dense graphs.
    if (!exportMode && (isSel || isHov)) {
      ctx.shadowColor = isSel ? pal.shadowSelected : pal.shadowHovered;
      ctx.shadowBlur = isSel ? 14 : 9;
      ctx.shadowOffsetY = isSel ? 3 : 2;
    }

    roundRect(ctx, pos.x, pos.y, pos.w, pos.h, 8);
    ctx.fillStyle =
      node.mode === "internet"
        ? pal.internetFill
        : diffStyle
          ? diffStyle.fill
          : node.mode === "data"
            ? pal.cardDataFill
            : pal.cardFill;
    ctx.fill();
    ctx.shadowColor = "transparent";

    // Border color
    let border = diffStyle && node.diffStatus !== "unchanged" ? diffStyle.stroke : pal.cardStroke;
    let bw = 1.1;
    if (isSel) {
      border = pal.selected;
      bw = 2.2;
    } else if (isUp) {
      border = pal.upstream;
      bw = 1.9;
    } else if (isDown) {
      border = pal.downstream;
      bw = 1.9;
    } else if (isHov) {
      border = pal.hovered;
      bw = 1.6;
    }

    ctx.lineWidth = bw;
    ctx.strokeStyle = border;
    if (diffStyle?.dash || node.mode === "data") ctx.setLineDash([4, 3]);
    ctx.stroke();
    ctx.setLineDash([]);

    // Left accent stripe
    ctx.save();
    roundRect(ctx, pos.x, pos.y, pos.w, pos.h, 8);
    ctx.clip();
    ctx.fillStyle = accent;
    ctx.fillRect(pos.x, pos.y, 4, pos.h);
    ctx.restore();

    // Text
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.font = "600 12px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
    ctx.fillStyle = pal.cardTitle;
    ctx.fillText(truncateText(ctx, node.label, pos.w - 22), pos.x + 12, pos.y + 11);

    ctx.font = "10.5px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.fillStyle = pal.cardType;
    const typeText = node.mode === "data" ? `data.${node.resourceType}` : node.resourceType;
    ctx.fillText(truncateText(ctx, typeText, pos.w - 22), pos.x + 12, pos.y + 29);

    // Bottom subtle metadata strip (region / diff badge / sensitive lock)
    const metaParts: string[] = [];
    if (node.diffStatus && node.diffStatus !== "unchanged") metaParts.push(node.diffStatus.toUpperCase());
    if (node.region && node.region !== "default") metaParts.push(node.region);
    if (node.sensitiveAttrs.length > 0) metaParts.push("sensitive");
    if (node.unknownCount) metaParts.push("count?");
    if (metaParts.length > 0) {
      ctx.font = "500 9.5px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif";
      ctx.fillStyle = node.diffStatus && node.diffStatus !== "unchanged" ? border : pal.cardMeta;
      ctx.fillText(truncateText(ctx, metaParts.join(" · "), pos.w - 22), pos.x + 12, pos.y + 45);
    }

    ctx.restore();
  };

  for (const [nid, pos] of state.layout.nodePositions) {
    if (state.hiddenNodeIds.has(nid)) continue;
    drawNodeCard(nid, pos, state.nodeAlpha?.get(nid) ?? 1);
  }
  if (!exportMode && state.exitingNodes && state.exitingNodes.length > 0) {
    for (let i = 0; i < state.exitingNodes.length; i++) {
      const en = state.exitingNodes[i];
      if (state.hiddenNodeIds.has(en.pos.id)) continue;
      drawNodeCard(en.pos.id, en.pos, en.alpha);
    }
  }

  // 3b. Edge labels on top of the boxes
  if (edgeLabels.length > 0) {
    ctx.save();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    // Edges of the hovered box, then of the selection, then larger merges first; an overlapping label is skipped.
    edgeLabels.sort((a, b) => b.priority - a.priority);
    const grid = new LabelGrid();
    for (const lb of edgeLabels) {
      const k = lb.scale;
      ctx.font = `600 ${10 * k}px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif`;
      const text = lb.text.length > 40 ? `${lb.text.slice(0, 39)}…` : lb.text;
      const hw = ctx.measureText(text).width / 2 + 5 * k;
      const hh = 8 * k;
      const free = grid.claim(
        (lb.x - hw) * vp.zoom + vp.x,
        (lb.y - hh) * vp.zoom + vp.y,
        (lb.x + hw) * vp.zoom + vp.x,
        (lb.y + hh) * vp.zoom + vp.y,
      );
      if (!free) continue;
      ctx.globalAlpha = 0.95;
      ctx.fillStyle = `${pal.edgeLabelBg}f2`;
      roundRect(ctx, lb.x - hw, lb.y - hh, hw * 2, hh * 2, hh);
      ctx.fill();
      ctx.strokeStyle = lb.color;
      ctx.lineWidth = 0.8 * k;
      ctx.stroke();
      ctx.fillStyle = lb.color;
      ctx.fillText(text, lb.x, lb.y);
    }
    ctx.restore();
  }

  // 4a. Overview: group titles at a constant on-screen size once the in-box headers are too small to read
  if (!lodText) {
    const px = 1 / vp.zoom;
    ctx.save();
    ctx.font = `600 ${11 * px}px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif`;
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.lineJoin = "round";
    ctx.lineWidth = 3 * px;
    ctx.strokeStyle = pal.titleHalo;
    // Nested boxes share a top-left corner when zoomed out: outer titles win, colliding inner ones are skipped.
    const CELL = 12;
    const taken = new Set<number>();
    for (let i = 0; i < groups.length; i++) {
      const g = groups[i];
      if (g.kind === "root" || g.w * vp.zoom < 70 || g.h * vp.zoom < 16) continue;
      if (g.x + g.w < viewMinX || g.x > viewMaxX || g.y + g.h < viewMinY || g.y > viewMaxY) continue;
      const badge = g.collapsed ? ` [+ ${g.nodeCount}]` : "";
      const title = truncateText(ctx, `${g.label}${badge}`, g.w - 12 * px);
      if (!title) continue;
      const sx = (g.x + 5 * px) * vp.zoom + vp.x;
      const sy = (g.y + 3 * px) * vp.zoom + vp.y;
      const sw = ctx.measureText(title).width * vp.zoom;
      const c0 = Math.floor(sx / CELL);
      const c1 = Math.floor((sx + sw) / CELL);
      const r0 = Math.floor(sy / CELL);
      const r1 = Math.floor((sy + 12) / CELL);
      let free = true;
      for (let cx = c0; cx <= c1 && free; cx++) {
        for (let cy = r0; cy <= r1; cy++) {
          if (taken.has(cx * 100003 + cy)) {
            free = false;
            break;
          }
        }
      }
      if (!free) continue;
      for (let cx = c0; cx <= c1; cx++) for (let cy = r0; cy <= r1; cy++) taken.add(cx * 100003 + cy);
      ctx.strokeText(title, g.x + 5 * px, g.y + 3 * px);
      ctx.fillStyle = pal.groups[g.kind].title;
      ctx.fillText(title, g.x + 5 * px, g.y + 3 * px);
    }
    ctx.restore();
  }

  // 4. Draft custom link line
  if (state.linkDraftSourceId && state.pointerWorld) {
    const sp = state.layout.nodePositions.get(state.linkDraftSourceId);
    if (sp) {
      ctx.save();
      ctx.strokeStyle = pal.linkDraft;
      ctx.lineWidth = 2.2;
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      ctx.moveTo(sp.x + sp.w / 2, sp.y + sp.h / 2);
      ctx.lineTo(state.pointerWorld.x, state.pointerWorld.y);
      ctx.stroke();
      ctx.restore();
    }
  }

  // 5. Drag-and-drop relative placement: ghost of the dragged box, drop marker, or a hint when not droppable
  if (state.dragState) {
    const ds = state.dragState;
    const src: Rect | undefined =
      ds.kind === "node" ? state.layout.nodePositions.get(ds.id) : state.layout.groupById.get(ds.id);
    const target: Rect | undefined = ds.targetSiblingId
      ? ds.kind === "node"
        ? state.layout.nodePositions.get(ds.targetSiblingId)
        : state.layout.groupById.get(ds.targetSiblingId)
      : undefined;
    const px = 1 / Math.max(vp.zoom, 0.05);
    ctx.save();
    if (src) {
      // Source outline stays put; a translucent ghost follows the pointer.
      ctx.setLineDash([6 * px, 4 * px]);
      ctx.strokeStyle = pal.dragOutline;
      ctx.lineWidth = 1.5 * px;
      roundRect(ctx, src.x, src.y, src.w, src.h, 8);
      ctx.stroke();
      ctx.setLineDash([]);
      const gw = Math.min(src.w, 260);
      const gh = Math.min(src.h, 70);
      ctx.globalAlpha = 0.55;
      ctx.fillStyle = pal.dragGhostFill;
      roundRect(ctx, ds.curX - gw / 2, ds.curY - gh / 2, gw, gh, 8);
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.strokeStyle = pal.dragAccent;
      ctx.stroke();
    }
    const pill = (text: string, x: number, y: number, bg: string) => {
      ctx.font = `600 ${11 * px}px -apple-system, BlinkMacSystemFont, 'Inter', sans-serif`;
      const tw = ctx.measureText(text).width;
      ctx.fillStyle = bg;
      roundRect(ctx, x, y - 10 * px, tw + 14 * px, 20 * px, 10 * px);
      ctx.fill();
      ctx.fillStyle = pal.dragPillText;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(text, x + 7 * px, y);
    };
    if (target) {
      ctx.strokeStyle = pal.dragAccent;
      ctx.lineWidth = 2 * px;
      roundRect(ctx, target.x, target.y, target.w, target.h, 8);
      ctx.stroke();
      ctx.lineWidth = 4 * px;
      ctx.lineCap = "round";
      ctx.beginPath();
      ctx.moveTo(target.x - 8 * px, target.y - 4 * px);
      ctx.lineTo(target.x - 8 * px, target.y + target.h + 4 * px);
      ctx.stroke();
      pill("Place left of this", target.x - 8 * px, target.y - 16 * px, pal.dragPillBg);
    } else {
      pill("Drop on a box in the same group", ds.curX + 14 * px, ds.curY + 24 * px, pal.dragPillMutedBg);
    }
    ctx.restore();
  }

  ctx.restore();
  return drewFlow;
}

export function hitTestNode(
  wx: number,
  wy: number,
  layout: LayoutResult,
  hiddenNodeIds: Set<string>,
  index?: NodeHitIndex,
): LayoutNodePos | null {
  if (index) return index.hit(wx, wy, hiddenNodeIds);
  for (const [id, pos] of layout.nodePositions) {
    if (hiddenNodeIds.has(id)) continue;
    if (wx >= pos.x && wx <= pos.x + pos.w && wy >= pos.y && wy <= pos.y + pos.h) {
      return pos;
    }
  }
  return null;
}

export function hitTestGroup(wx: number, wy: number, layout: LayoutResult): LayoutGroup | null {
  // Search deepest groups first
  let best: LayoutGroup | null = null;
  for (let i = 0; i < layout.groups.length; i++) {
    const g = layout.groups[i];
    if (g.kind === "root") continue;
    if (wx >= g.x && wx <= g.x + g.w && wy >= g.y && wy <= g.y + g.h) {
      if (!best || g.depth >= best.depth) best = g;
    }
  }
  return best;
}
