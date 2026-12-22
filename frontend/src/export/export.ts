import { renderCanvas, type RenderState } from "../canvas/renderer";
import { ARROW_RATIO, LabelGrid, drawnEdges, edgeStyle, type EdgeFocus } from "../canvas/edges";
import { edgeGeometry, lineEnd } from "../canvas/geometry";
import { categoryAccent, getThemePalette, type ThemeName } from "../canvas/theme";
import type { EdgeMode, LayoutResult, YubaEdge, YubaNode } from "../types";

const FONT = "-apple-system,BlinkMacSystemFont,Inter,Segoe UI,sans-serif";
const MONO = "ui-monospace,SFMono-Regular,Menlo,monospace";
const PAD = 32;
/** Largest SVG width/height attribute; the viewBox keeps full resolution, so it stays sharp when zoomed. */
const SVG_MAX_SIDE = 4096;
/** Browsers refuse canvases beyond roughly 16k px per side or ~268M px area; stay well below. */
export const PNG_MAX_SIDE = 16384;
export const PNG_MAX_AREA = 64_000_000;

function escXml(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "");
}

function clip(text: string, max: number): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

function n2(v: number): string {
  return Number.isInteger(v) ? String(v) : v.toFixed(1);
}

/** Pixel size of an export: whole diagram at `scale`, capped so browsers can still allocate it. */
export function exportSize(bounds: { w: number; h: number }, scale = 2): { w: number; h: number; scale: number } {
  const bw = bounds.w + PAD * 2;
  const bh = bounds.h + PAD * 2;
  let s = scale;
  s = Math.min(s, PNG_MAX_SIDE / bw, PNG_MAX_SIDE / bh, Math.sqrt(PNG_MAX_AREA / (bw * bh)));
  return { w: Math.max(1, Math.floor(bw * s)), h: Math.max(1, Math.floor(bh * s)), scale: s };
}

export function buildSvgString(
  layout: LayoutResult,
  nodesById: Map<string, YubaNode>,
  edges: YubaEdge[],
  edgeMode: EdgeMode,
  hiddenNodeIds: Set<string>,
  theme: ThemeName = "light",
  /** Selection or blast radius whose edges stand out; the pointer position is ignored. */
  focus: EdgeFocus | null = null,
): string {
  const pal = getThemePalette(theme);
  const vbX = Math.floor(layout.bounds.x - PAD);
  const vbY = Math.floor(layout.bounds.y - PAD);
  const vbW = Math.ceil(layout.bounds.w + PAD * 2);
  const vbH = Math.ceil(layout.bounds.h + PAD * 2);
  const fit = Math.min(1, SVG_MAX_SIDE / Math.max(vbW, vbH));

  const parts: string[] = [];
  parts.push(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${vbX} ${vbY} ${vbW} ${vbH}" width="${Math.round(vbW * fit)}" height="${Math.round(vbH * fit)}" font-family="${FONT}">`,
  );
  parts.push(`<rect x="${vbX}" y="${vbY}" width="${vbW}" height="${vbH}" fill="${pal.canvasBg}"/>`);

  // Groups (parents first, as laid out); collapsed boxes go on top of the edges, as on screen
  const collapsedParts: string[] = [];
  for (const g of layout.groups) {
    const st = pal.groups[g.kind];
    const dash = st.dash ? ` stroke-dasharray="${st.dash.join(" ")}"` : "";
    const badge = g.collapsed ? ` [+ ${g.nodeCount}]` : g.nodeCount > 0 ? ` (${g.nodeCount})` : "";
    const maxChars = Math.max(4, Math.floor((g.w - 24) / 7));
    const box = `x="${n2(g.x)}" y="${n2(g.y)}" width="${n2(g.w)}" height="${n2(g.h)}" rx="10"`;
    (g.collapsed && g.kind !== "root" ? collapsedParts : parts).push(
      `<g>${g.collapsed ? `<rect ${box} fill="${pal.collapsedBase}"/>` : ""}` +
        `<rect ${box} fill="${st.fill}" fill-opacity="${st.fillOpacity}" stroke="${st.stroke}" stroke-width="1.2"${dash}/>` +
        (g.h > 30
          ? `<path d="M${n2(g.x)} ${n2(g.y + 30)}V${n2(g.y + 10)}a10 10 0 0 1 10 -10H${n2(g.x + g.w - 10)}a10 10 0 0 1 10 10V${n2(g.y + 30)}Z" fill="${st.headerBg}"/>` +
            `<text x="${n2(g.x + 12)}" y="${n2(g.y + 19)}" font-size="12" font-weight="600" fill="${st.title}">${escXml(clip(`${g.label}${badge}`, maxChars))}</text>`
          : "") +
        `</g>`,
    );
  }

  // Edges (respect strict edgeMode === "none")
  const labelParts: string[] = [];
  if (edgeMode !== "none") {
    const arrowColors = new Set<string>();
    const edgeParts: string[] = [];
    const labels: Array<{ text: string; x: number; y: number; color: string; count: number }> = [];
    const drawn = drawnEdges(edges, layout, hiddenNodeIds, {
      selectedNodeId: focus?.selectedNodeId ?? null,
      selectedGroupId: focus?.selectedGroupId ?? null,
      highlightedNodes: focus?.highlightedNodes ?? null,
    });
    for (const v of drawn) {
      const st = edgeStyle(v, pal);
      const geo = edgeGeometry(v.sp, v.tp);
      const end = lineEnd(geo, st.arrow);
      const dash = v.edge.diffStatus === "removed" || v.edge.ambiguous ? ` stroke-dasharray="5 4"` : "";
      if (st.arrow > 0) arrowColors.add(st.stroke);
      const arrow = st.arrow > 0 ? ` marker-end="url(#arr-${st.stroke.slice(1)})"` : "";
      edgeParts.push(
        `<path d="M${n2(geo.x1)} ${n2(geo.y1)}Q${n2(geo.cx)} ${n2(geo.cy)} ${n2(end.x)} ${n2(end.y)}" fill="none" stroke="${st.stroke}" stroke-opacity="${st.alpha}" stroke-width="${n2(st.width)}"${dash}${arrow}/>`,
      );
      if (st.label) labels.push({ text: clip(st.label, 40), x: geo.mx, y: geo.my, color: st.stroke, count: v.count });
    }
    labels.sort((a, b) => b.count - a.count);
    const grid = new LabelGrid();
    for (const lb of labels) {
      const hw = (lb.text.length * 5.8 + 10) / 2;
      if (!grid.claim(lb.x - hw, lb.y - 8, lb.x + hw, lb.y + 8)) continue;
      labelParts.push(
        `<rect x="${n2(lb.x - hw)}" y="${n2(lb.y - 8)}" width="${n2(hw * 2)}" height="16" rx="8" fill="${pal.edgeLabelBg}" fill-opacity="0.95" stroke="${lb.color}" stroke-width="0.8"/>` +
          `<text x="${n2(lb.x)}" y="${n2(lb.y + 3.5)}" font-size="10" font-weight="600" text-anchor="middle" fill="${lb.color}">${escXml(lb.text)}</text>`,
      );
    }
    if (arrowColors.size > 0) {
      parts.push(
        `<defs>${Array.from(arrowColors)
          .map(
            (c) =>
              `<marker id="arr-${c.slice(1)}" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="${ARROW_RATIO}" markerHeight="${ARROW_RATIO}" orient="auto"><path d="M0 0.5L10 5L0 9.5z" fill="${c}"/></marker>`,
          )
          .join("")}</defs>`,
      );
    }
    parts.push(...edgeParts);
  }

  parts.push(...collapsedParts);

  // Nodes
  for (const [id, pos] of layout.nodePositions) {
    if (hiddenNodeIds.has(id)) continue;
    const n = nodesById.get(id);
    if (!n) continue;
    const diff = n.diffStatus && n.diffStatus !== "unchanged" ? pal.diff[n.diffStatus] : null;
    const accent = n.mode === "internet" ? pal.internetAccent : categoryAccent(pal, n.category);
    const fill = n.mode === "internet" ? pal.internetFill : diff ? diff.fill : n.mode === "data" ? pal.cardDataFill : pal.cardFill;
    const dash = diff?.dash || n.mode === "data" ? ` stroke-dasharray="4 3"` : "";
    const maxChars = Math.max(4, Math.floor((pos.w - 22) / 7));
    const typeText = n.mode === "data" ? `data.${n.resourceType}` : n.resourceType;
    const meta: string[] = [];
    if (diff) meta.push(n.diffStatus!.toUpperCase());
    if (n.region && n.region !== "default") meta.push(n.region);
    if (n.sensitiveAttrs.length > 0) meta.push("sensitive");
    if (n.unknownCount) meta.push("count?");
    const clipId = `c${pos.x.toFixed(0)}_${pos.y.toFixed(0)}`.replace(/-/g, "m");
    parts.push(
      `<g><title>${escXml(n.id)}</title>` +
        `<clipPath id="${clipId}"><rect x="${n2(pos.x)}" y="${n2(pos.y)}" width="${n2(pos.w)}" height="${n2(pos.h)}" rx="8"/></clipPath>` +
        `<rect x="${n2(pos.x)}" y="${n2(pos.y)}" width="${n2(pos.w)}" height="${n2(pos.h)}" rx="8" fill="${fill}" stroke="${diff ? diff.stroke : pal.cardStroke}" stroke-width="1.2"${dash}/>` +
        `<rect x="${n2(pos.x)}" y="${n2(pos.y)}" width="5" height="${n2(pos.h)}" fill="${accent}" clip-path="url(#${clipId})"/>` +
        `<text x="${n2(pos.x + 13)}" y="${n2(pos.y + 22)}" font-size="12" font-weight="600" fill="${pal.cardTitle}">${escXml(clip(n.label, maxChars))}</text>` +
        `<text x="${n2(pos.x + 13)}" y="${n2(pos.y + 39)}" font-size="10.5" font-family="${MONO}" fill="${pal.cardType}">${escXml(clip(typeText, maxChars + 2))}</text>` +
        (meta.length
          ? `<text x="${n2(pos.x + 13)}" y="${n2(pos.y + 54)}" font-size="9.5" font-weight="500" fill="${diff ? diff.stroke : pal.cardMeta}">${escXml(clip(meta.join(" · "), maxChars + 4))}</text>`
          : "") +
        `</g>`,
    );
  }

  // Edge labels on top of the boxes, as on screen
  parts.push(...labelParts);
  parts.push("</svg>");
  return parts.join("\n");
}

export function downloadBlob(filename: string, blob: Blob): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function downloadTextFile(filename: string, content: string, mime: string): void {
  downloadBlob(filename, new Blob([content], { type: mime }));
}

/**
 * Render the whole diagram (not only the visible viewport) into an offscreen canvas at up to 2x,
 * with full text detail, and download it. Resolves to the scale used (below 2 for very large diagrams).
 */
export function exportDiagramPng(state: RenderState, filename: string): Promise<number> {
  const b = state.layout.bounds;
  const size = exportSize(b, 2);
  const canvas = document.createElement("canvas");
  canvas.width = size.w;
  canvas.height = size.h;
  renderCanvas(
    canvas,
    { x: (PAD - b.x) * size.scale, y: (PAD - b.y) * size.scale, zoom: size.scale },
    state,
    { width: size.w, height: size.h, dpr: 1, exportMode: true },
  );
  return new Promise((resolve, reject) => {
    canvas.toBlob((blob) => {
      if (!blob) {
        reject(new Error("the browser could not encode this PNG"));
        return;
      }
      downloadBlob(filename, blob);
      resolve(size.scale);
    }, "image/png");
  });
}
