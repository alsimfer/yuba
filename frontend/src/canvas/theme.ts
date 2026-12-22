import type { DiffStatus, LayoutGroup } from "../types";

export type ThemeName = "light" | "dark";

export const THEME_STORAGE_KEY = "yuba.theme";

export interface GroupStyle {
  /** Opaque hex plus separate opacity, so SVG viewers without rgba() support render it too. */
  fill: string;
  fillOpacity: number;
  /** `fill` and `fillOpacity` combined, for canvas. */
  fillCss: string;
  stroke: string;
  headerBg: string;
  title: string;
  /** Background of the [+] button on a collapsed box without a category accent. */
  toggle: string;
  dash?: number[];
}

export interface DiffStyle {
  stroke: string;
  fill: string;
  dash?: number[];
}

/** Every colour used by the canvas renderer and the SVG/PNG exports. Edge, diff and card colours are `#rrggbb`. */
export interface ThemePalette {
  canvasBg: string;
  gridDot: string;
  selected: string;
  hovered: string;
  upstream: string;
  downstream: string;

  groups: Record<LayoutGroup["kind"], GroupStyle>;
  /** Opaque base under a collapsed box, so edges never shine through. */
  collapsedBase: string;
  collapsedShadowHover: string;
  groupSubtitle: string;
  badgeBg: string;
  toggleBg: string;
  toggleBgHover: string;
  /** Plus sign on the coloured [+] button. */
  toggleIcon: string;
  /** Halo behind group titles in the zoomed-out overview. */
  titleHalo: string;

  cardFill: string;
  cardDataFill: string;
  cardStroke: string;
  cardStrokeCompact: string;
  cardTitle: string;
  cardType: string;
  cardMeta: string;
  shadowSelected: string;
  shadowHovered: string;

  internetFill: string;
  internetAccent: string;
  categoryAccent: Record<string, string>;
  diff: Record<DiffStatus, DiffStyle>;

  edge: Record<string, string>;
  edgeDefault: string;
  /** Opacity of edges outside the focus: `rest` with nothing in focus, `muted` next to lit edges. */
  edgeAmbientAlpha: { rest: number; muted: number };
  /** The same for traffic, custom and diff edges. */
  edgeAccentAlpha: { rest: number; muted: number };
  edgeFlow: string;
  edgeLabelBg: string;

  linkDraft: string;
  dragOutline: string;
  dragGhostFill: string;
  dragAccent: string;
  dragPillBg: string;
  dragPillMutedBg: string;
  dragPillText: string;
}

function group(
  fill: string,
  fillOpacity: number,
  stroke: string,
  headerBg: string,
  title: string,
  toggle = stroke,
  dash?: number[],
): GroupStyle {
  const alpha = Math.round(fillOpacity * 255)
    .toString(16)
    .padStart(2, "0");
  return { fill, fillOpacity, fillCss: `${fill}${alpha}`, stroke, headerBg, title, toggle, dash };
}

const LIGHT: ThemePalette = {
  canvasBg: "#f8fafc",
  gridDot: "#e2e8f0",
  selected: "#4f46e5",
  hovered: "#6366f1",
  upstream: "#2563eb",
  downstream: "#7c3aed",

  groups: {
    root: group("#ffffff", 0.55, "#e2e8f0", "#f8fafc", "#0f172a"),
    module: group("#eef2ff", 0.42, "#a5b4fc", "#eef2ff", "#312e81"),
    placeholder: group("#f1f5f9", 0.55, "#cbd5e1", "#f1f5f9", "#475569", "#cbd5e1", [6, 4]),
    region: group("#f0f9ff", 0.42, "#7dd3fc", "#f0f9ff", "#0c4a6e"),
    vpc: group("#ecfdf5", 0.45, "#6ee7b7", "#ecfdf5", "#065f46"),
    tier: group("#fffbeb", 0.52, "#fcd34d", "#fffbeb", "#78350f"),
    category: group("#ffffff", 0.88, "#e2e8f0", "#f8fafc", "#334155"),
    type: group("#ffffff", 0.94, "#e2e8f0", "#ffffff", "#334155"),
  },
  collapsedBase: "#ffffff",
  collapsedShadowHover: "rgba(79, 70, 229, 0.16)",
  groupSubtitle: "#64748b",
  badgeBg: "rgba(15, 23, 42, 0.06)",
  toggleBg: "#ffffff",
  toggleBgHover: "#eef2ff",
  toggleIcon: "#ffffff",
  titleHalo: "rgba(255, 255, 255, 0.92)",

  cardFill: "#ffffff",
  cardDataFill: "#f8fafc",
  cardStroke: "#e2e8f0",
  cardStrokeCompact: "#cbd5e1",
  cardTitle: "#0f172a",
  cardType: "#64748b",
  cardMeta: "#94a3b8",
  shadowSelected: "rgba(79, 70, 229, 0.24)",
  shadowHovered: "rgba(15, 23, 42, 0.12)",

  internetFill: "#fff7ed",
  internetAccent: "#ea580c",
  categoryAccent: {
    Compute: "#4f46e5",
    Databases: "#0284c7",
    Networking: "#0d9488",
    Security: "#dc2626",
    Storage: "#d97706",
    "Identity & IAM": "#9333ea",
    "Messaging & Events": "#db2777",
    Observability: "#059669",
    Other: "#64748b",
  },
  diff: {
    added: { stroke: "#16a34a", fill: "#f0fdf4" },
    removed: { stroke: "#dc2626", fill: "#fef2f2", dash: [5, 3] },
    changed: { stroke: "#d97706", fill: "#fffbeb" },
    moved: { stroke: "#2563eb", fill: "#eff6ff" },
    unchanged: { stroke: "#cbd5e1", fill: "#ffffff" },
  },

  edge: {
    traffic: "#ea580c",
    routing: "#0891b2",
    permissions: "#059669",
    security: "#e11d48",
    placement: "#6366f1",
    storage: "#d97706",
    custom: "#db2777",
    value_flow: "#64748b",
    ordering: "#94a3b8",
  },
  edgeDefault: "#64748b",
  edgeAmbientAlpha: { rest: 0.14, muted: 0.06 },
  edgeAccentAlpha: { rest: 0.32, muted: 0.1 },
  edgeFlow: "#ffffff",
  edgeLabelBg: "#ffffff",

  linkDraft: "#db2777",
  dragOutline: "#6366f1",
  dragGhostFill: "#e0e7ff",
  dragAccent: "#4f46e5",
  dragPillBg: "#4f46e5",
  dragPillMutedBg: "#64748b",
  dragPillText: "#ffffff",
};

const DARK: ThemePalette = {
  canvasBg: "#0b1120",
  gridDot: "#1e293b",
  selected: "#818cf8",
  hovered: "#a5b4fc",
  upstream: "#60a5fa",
  downstream: "#a78bfa",

  groups: {
    root: group("#0f172a", 0.55, "#1e293b", "#111b30", "#e2e8f0", "#94a3b8"),
    module: group("#1e1b4b", 0.28, "#3b3f8f", "#191d3f", "#c7d2fe", "#818cf8"),
    placeholder: group("#1e293b", 0.4, "#475569", "#1a2436", "#a3b1c6", "#94a3b8", [6, 4]),
    region: group("#082f49", 0.3, "#1b5676", "#0c2438", "#bae6fd", "#38bdf8"),
    vpc: group("#022c22", 0.4, "#17614d", "#0a2a26", "#a7f3d0", "#34d399"),
    tier: group("#451a03", 0.2, "#77501a", "#271f14", "#fde68a", "#fbbf24"),
    category: group("#111a2e", 0.88, "#26344b", "#152036", "#cbd5e1", "#94a3b8"),
    type: group("#131d33", 0.94, "#26344b", "#17223a", "#cbd5e1", "#94a3b8"),
  },
  collapsedBase: "#111a2e",
  collapsedShadowHover: "rgba(129, 140, 248, 0.28)",
  groupSubtitle: "#94a3b8",
  badgeBg: "rgba(148, 163, 184, 0.16)",
  toggleBg: "#0f172a",
  toggleBgHover: "#26315c",
  toggleIcon: "#0b1120",
  titleHalo: "rgba(11, 17, 32, 0.92)",

  cardFill: "#1a2540",
  cardDataFill: "#141e34",
  cardStroke: "#334155",
  cardStrokeCompact: "#334155",
  cardTitle: "#e2e8f0",
  cardType: "#94a3b8",
  cardMeta: "#8494ab",
  shadowSelected: "rgba(129, 140, 248, 0.38)",
  shadowHovered: "rgba(0, 0, 0, 0.5)",

  internetFill: "#2b1a12",
  internetAccent: "#fb923c",
  categoryAccent: {
    Compute: "#818cf8",
    Databases: "#38bdf8",
    Networking: "#2dd4bf",
    Security: "#f87171",
    Storage: "#fbbf24",
    "Identity & IAM": "#c084fc",
    "Messaging & Events": "#f472b6",
    Observability: "#34d399",
    Other: "#94a3b8",
  },
  diff: {
    added: { stroke: "#4ade80", fill: "#0f2a1d" },
    removed: { stroke: "#f87171", fill: "#2e161b", dash: [5, 3] },
    changed: { stroke: "#fbbf24", fill: "#2c2212" },
    moved: { stroke: "#60a5fa", fill: "#112444" },
    unchanged: { stroke: "#334155", fill: "#1a2540" },
  },

  edge: {
    traffic: "#fb923c",
    routing: "#22d3ee",
    permissions: "#34d399",
    security: "#fb7185",
    placement: "#818cf8",
    storage: "#fbbf24",
    custom: "#f472b6",
    value_flow: "#94a3b8",
    ordering: "#64748b",
  },
  edgeDefault: "#94a3b8",
  edgeAmbientAlpha: { rest: 0.13, muted: 0.06 },
  edgeAccentAlpha: { rest: 0.32, muted: 0.1 },
  edgeFlow: "#ffffff",
  edgeLabelBg: "#0f172a",

  linkDraft: "#f472b6",
  dragOutline: "#818cf8",
  dragGhostFill: "#312e81",
  dragAccent: "#818cf8",
  dragPillBg: "#4f46e5",
  dragPillMutedBg: "#475569",
  dragPillText: "#ffffff",
};

export function getThemePalette(theme: ThemeName): ThemePalette {
  return theme === "dark" ? DARK : LIGHT;
}

export function parseThemeName(raw: string | null | undefined): ThemeName | null {
  return raw === "dark" || raw === "light" ? raw : null;
}

export function categoryAccent(palette: ThemePalette, category: string): string {
  return palette.categoryAccent[category] ?? palette.categoryAccent.Other;
}
