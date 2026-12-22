import { CAMERA_ANIM_MS, DiagramAnimator, LAYOUT_ANIM_MS, type AnimationFrame } from "./canvas/animator";
import { NodeHitIndex, hitGroupToggle, isCollapsible } from "./canvas/geometry";
import {
  hitTestGroup,
  hitTestNode,
  renderCanvas,
  type RenderState,
  type Viewport,
} from "./canvas/renderer";
import { THEME_STORAGE_KEY, categoryAccent, getThemePalette, parseThemeName, type ThemeName } from "./canvas/theme";
import { buildSvgString, downloadTextFile, exportDiagramPng } from "./export/export";
import { computeLayout, defaultCollapsedGroups } from "./layout/engine";
import {
  filterGraphByServices,
  nodeService,
  prominentServices,
  pruneHiddenFocus,
  toggleHiddenService,
  type ServicePill,
} from "./layout/services";
import type {
  EdgeMode,
  GroupMode,
  LayoutConfig,
  LayoutGroup,
  LayoutNodePos,
  LayoutResult,
  PlacementConstraint,
  PlacementSlot,
  UserLink,
  YubaEdge,
  YubaGraphPayload,
  YubaModule,
  YubaNode,
} from "./types";

interface HistorySnapshot {
  layout: LayoutConfig;
  userLinks: UserLink[];
}

interface FilterState {
  provider: string;
  region: string;
  tagQuery: string;
  linkKinds: Set<string>;
  diffOnly: boolean;
}

/** Services shown before the "+N more" pill. */
const MAX_SERVICE_PILLS = 12;

const THEME_ICON: Record<ThemeName, string> = {
  light: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.5 14.2A8.5 8.5 0 1 1 9.8 3.5a6.8 6.8 0 0 0 10.7 10.7z"/></svg>`,
  dark: `<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.5 1.5M17.2 17.2l1.5 1.5M5.3 18.7l1.5-1.5M17.2 6.8l1.5-1.5"/></svg>`,
};

const NO_NODES = new Set<string>();

const ALL_LINK_KINDS = ["placement", "routing", "permissions", "security", "storage", "traffic", "custom"];

function cloneJson<T>(v: T): T {
  return JSON.parse(JSON.stringify(v));
}

function isTextEntry(el: Element | null): boolean {
  if (!el) return false;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (el as HTMLElement).isContentEditable;
}

/** `module.app.region` -> `module.app.var.region`; root `region` -> `var.region`. */
export function variableLabel(key: string): string {
  const dot = key.lastIndexOf(".");
  return dot === -1 ? `var.${key}` : `${key.slice(0, dot)}.var.${key.slice(dot + 1)}`;
}

/** Default band of an item when it has no explicit slot (the Internet is pinned on top). */
export function defaultSlot(id: string): PlacementSlot {
  return id === "__internet__" || id === "net:internet" ? "top" : "center";
}

/** Group ids from a share-link parameter (JSON array of strings); anything else yields []. */
export function parseIdList(raw: string | null): string[] {
  if (!raw) return [];
  try {
    const v: unknown = JSON.parse(raw);
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

/** Theme chosen by the user earlier; storage may be blocked (e.g. in a sandboxed iframe). */
function storedTheme(): ThemeName | null {
  try {
    return parseThemeName(window.localStorage.getItem(THEME_STORAGE_KEY));
  } catch {
    return null;
  }
}

/** Values the server replaces secrets with (`REDACTED` in redact.py). */
const REDACTED = "(sensitive)";
const SENSITIVE_CHIP = `<span class="chip sensitive">${REDACTED}</span>`;

/** Attribute cell: a chip for a hidden value, and chips in place of hidden parts of a longer one. */
export function attributeHtml(name: string, value: unknown, sensitiveAttrs: string[]): string {
  if (value === REDACTED || sensitiveAttrs.includes(name)) return SENSITIVE_CHIP;
  const text = escHtml(typeof value === "string" ? value : (JSON.stringify(value) ?? ""));
  return text.replace(/&quot;\(sensitive\)&quot;|\(sensitive\)/g, SENSITIVE_CHIP);
}

/** Variable, local or output value; `display` is never used when the value is marked sensitive. */
export function bindingHtml(b: { sensitive: boolean; display: string }): string {
  return attributeHtml("", b.sensitive ? REDACTED : b.display, []);
}

/** Endpoint of this diagram: `/api/layout`, or `/api/d/<slug>/layout` in the hub. */
export function apiUrl(apiBase: string, action: "layout" | "links" | "reload"): string {
  return `${apiBase.replace(/\/+$/, "")}/${action}`;
}

/** Link back to the list of infras and the re-evaluate button; empty outside the hub. */
export function hubControlsHtml(hubUrl: string | null): string {
  if (!hubUrl) return "";
  return `<a id="hub-link" class="hub-link" href="${escHtml(hubUrl)}" title="All infrastructures">← Infras</a>
    <button id="btn-reload" class="tb-btn icon-btn" title="Re-evaluate from disk" aria-label="Re-evaluate from disk"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 6.3"/><path d="M20 4.5V11h-6.5"/></svg></button>`;
}

export interface ServerOptions {
  apiBase: string;
  hubUrl: string | null;
}

function escHtml(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export class YubaApp {
  private payload: YubaGraphPayload;
  private mode: "static" | "server";
  private server: ServerOptions;
  private rootEl: HTMLElement;

  private nodesById = new Map<string, YubaNode>();
  private modulesByPath = new Map<string, YubaModule>();
  /** Every service in the graph, largest first; the bar shows the first MAX_SERVICE_PILLS until expanded. */
  private servicePills: ServicePill[] = [];
  private servicesExpanded = false;
  private hiddenServices = new Set<string>();

  private readonly systemDark = window.matchMedia("(prefers-color-scheme: dark)");
  private theme: ThemeName = this.systemDark.matches ? "dark" : "light";
  /** Theme picked by the user or a share link, as opposed to following the system. */
  private themeChosen = false;

  private groupMode: GroupMode = "modules";
  private edgeMode: EdgeMode = "valueFlow";
  // Collapsed boxes per view: filled with the grouped overview the first time a view is shown,
  // then kept, so switching views never resets what the user opened or closed.
  private collapsedByMode: Partial<Record<GroupMode, Set<string>>> = {};
  private defaultCollapsedByMode: Partial<Record<GroupMode, Set<string>>> = {};
  private lastToggleAt = 0;
  private layoutConfig: LayoutConfig;
  private userLinks: UserLink[];

  private layout!: LayoutResult;
  /** Layout as last painted; differs from `layout` while a transition runs. */
  private shownLayout: LayoutResult | null = null;
  private vp: Viewport = { x: 40, y: 40, zoom: 0.85 };
  private animator = new DiagramAnimator();

  private selectedNodeId: string | null = null;
  private selectedGroupId: string | null = null;
  private inspectedModulePath: string | null = null;
  private moduleTab: "variables" | "locals" | "outputs" = "variables";
  private activeVariableKey: string | null = null;
  private blastRadiusSourceId: string | null = null;
  private linkDraftSourceId: string | null = null;
  private showDiagnosticsPanel = false;

  private hoveredNodeId: string | null = null;
  private hoveredGroupId: string | null = null;
  private pointerWorld: { x: number; y: number } | null = null;
  /** Pointer position while it is over the canvas, and the view it was last hit-tested against. */
  private pointerClient: { x: number; y: number } | null = null;
  private hoverView: { layout: LayoutResult; vp: Viewport } | null = null;

  private filters: FilterState = {
    provider: "",
    region: "",
    tagQuery: "",
    linkKinds: new Set(ALL_LINK_KINDS),
    diffOnly: false,
  };

  private undoStack: HistorySnapshot[] = [];
  private redoStack: HistorySnapshot[] = [];
  private toastTimer: number | null = null;
  private lastFailedSave: (() => Promise<void>) | null = null;
  // Saves run one after another so an older request can never overwrite a newer one on disk.
  private saveChain: Promise<void> = Promise.resolve();

  // Per-frame caches (invalidated when their inputs change)
  private hitIndex: NodeHitIndex | null = null;
  private hiddenCache: Set<string> | null = null;
  private blastCache: { id: string; semantic: YubaEdge[]; reach: Set<string> } | null = null;
  private semanticCache: { source: YubaEdge[]; kinds: string; edges: YubaEdge[] } | null = null;
  private neighbourCache: { id: string; edges: YubaEdge[]; upstream: Set<string>; downstream: Set<string> } | null =
    null;
  private variableCache: { key: string; reach: Set<string> } | null = null;
  private drawQueued = false;
  private searchActiveIdx = -1;

  // DOM refs
  private canvas!: HTMLCanvasElement;
  private searchInput!: HTMLInputElement;
  private searchDropdown!: HTMLElement;
  private inspectorEl!: HTMLElement;
  private toastEl!: HTMLElement;
  private bannerEl!: HTMLElement;
  private serviceBarEl: HTMLElement | null = null;
  private brandMetaEl!: HTMLElement;
  private themeBtn!: HTMLButtonElement;
  private filterPopover!: HTMLElement;
  private exportPopover!: HTMLElement;
  private undoBtn!: HTMLButtonElement;
  private redoBtn!: HTMLButtonElement;
  private zoomLabel!: HTMLElement;
  private edgeSelect!: HTMLSelectElement;

  // Pointer interaction state
  private isPanning = false;
  private panStartX = 0;
  private panStartY = 0;
  private panOrigX = 0;
  private panOrigY = 0;
  private pressedGroupId: string | null = null;
  private dragCandidate: {
    kind: "node" | "group";
    id: string;
    groupId: string;
    startClientX: number;
    startClientY: number;
    onToggle: boolean;
    active: boolean;
    targetSiblingId: string | null;
    curWorldX: number;
    curWorldY: number;
  } | null = null;

  constructor(
    rootEl: HTMLElement,
    payload: YubaGraphPayload,
    mode: "static" | "server",
    server: ServerOptions = { apiBase: "/api", hubUrl: null },
  ) {
    this.rootEl = rootEl;
    this.payload = payload;
    this.mode = mode;
    this.server = server;
    this.layoutConfig = cloneJson(payload.layout || { version: "1", constraints: {}, pins: {} });
    this.userLinks = cloneJson(payload.userLinks || []);

    for (const n of payload.nodes) this.nodesById.set(n.id, n);
    for (const m of payload.modules) this.modulesByPath.set(m.path, m);
    this.servicePills = prominentServices(payload.nodes);

    const stored = storedTheme();
    if (stored) this.chooseTheme(stored);
    this.restoreFromHash();
    this.mountDom();
    this.applyTheme();
    this.updateServiceBar();
    this.recomputeLayout(true, false);
    this.bindEvents();
    this.renderInspector();
    this.draw();
  }

  private activeGraph(): { nodes: YubaNode[]; modules: YubaModule[] } {
    return filterGraphByServices(this.payload.nodes, this.payload.modules, this.hiddenServices);
  }

  private get collapsedGroups(): Set<string> {
    let set = this.collapsedByMode[this.groupMode];
    if (!set) {
      set = new Set(this.defaultCollapsed(this.groupMode));
      this.collapsedByMode[this.groupMode] = set;
    }
    return set;
  }

  private defaultCollapsed(mode: GroupMode): Set<string> {
    let set = this.defaultCollapsedByMode[mode];
    if (!set) {
      set = defaultCollapsedGroups(this.payload.nodes, this.payload.modules, mode);
      this.defaultCollapsedByMode[mode] = set;
    }
    return set;
  }

  private chooseTheme(theme: ThemeName): void {
    this.theme = theme;
    this.themeChosen = true;
  }

  private applyTheme(): void {
    document.documentElement.dataset.theme = this.theme;
    const label = `Switch to ${this.theme === "dark" ? "light" : "dark"} theme`;
    this.themeBtn.innerHTML = THEME_ICON[this.theme];
    this.themeBtn.title = label;
    this.themeBtn.setAttribute("aria-label", label);
    this.renderServicePills();
    this.draw();
  }

  private toggleTheme(): void {
    this.chooseTheme(this.theme === "dark" ? "light" : "dark");
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, this.theme);
    } catch {
      // storage blocked: the choice lasts until the page is closed
    }
    // A theme in the opened share link would win over the new choice on reload.
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ""));
    if (params.has("theme")) {
      params.set("theme", this.theme);
      window.history.replaceState(null, "", `#${params.toString()}`);
    }
    this.applyTheme();
  }

  private toggleService(key: string, solo = false): void {
    const allKeys = this.servicePills.map((p) => p.key);
    this.hiddenServices = toggleHiddenService(this.hiddenServices, allKeys, key, solo);
    this.pruneHiddenState();
    this.updateServiceBar();
    this.relayoutAndFit();
  }

  private resetHiddenServices(): void {
    if (this.hiddenServices.size === 0) return;
    this.hiddenServices.clear();
    this.updateServiceBar();
    this.relayoutAndFit();
  }

  /** Selection, blast radius and link draft must not point at blocks that are no longer drawn. */
  private pruneHiddenState(): void {
    const { selectedNodeId, blastRadiusSourceId, linkDraftSourceId } = this;
    const kept = pruneHiddenFocus(
      { selectedNodeId, blastRadiusSourceId, linkDraftSourceId },
      this.nodesById,
      this.hiddenServices,
    );
    this.selectedNodeId = kept.selectedNodeId;
    this.blastRadiusSourceId = kept.blastRadiusSourceId;
    this.linkDraftSourceId = kept.linkDraftSourceId;
  }

  /** The inspector comes before the fit: opening or closing it changes the canvas width. */
  private relayoutAndFit(): void {
    this.recomputeLayout(false);
    this.renderInspector();
    this.fitToScreen(true);
    this.draw();
  }

  private renderServicePills(): void {
    const box = this.serviceBarEl?.querySelector<HTMLElement>(".service-pills-scroll");
    if (!box) return;
    const palette = getThemePalette(this.theme);
    const extra = this.servicePills.length - MAX_SERVICE_PILLS;
    const pills = this.servicesExpanded ? this.servicePills : this.servicePills.slice(0, MAX_SERVICE_PILLS);
    box.classList.toggle("expanded", this.servicesExpanded);
    box.innerHTML =
      pills
        .map(
          (pill) => `<button class="svc-pill" data-service="${escHtml(pill.key)}" data-label="${escHtml(pill.label)}">
            <span class="svc-dot" style="background:${categoryAccent(palette, pill.category)}"></span>
            <span class="svc-name">${escHtml(pill.label)}</span>
            <span class="svc-count">${pill.count}</span>
          </button>`,
        )
        .join("") +
      (extra > 0
        ? `<button id="btn-services-more" class="svc-more" aria-expanded="${this.servicesExpanded}"></button>`
        : "");
    this.updateServiceBar();
  }

  private updateServiceBar(): void {
    const activeCount = this.activeGraph().nodes.length;
    const totalCount = this.payload.nodes.length;
    const rootName = this.payload.meta.rootName || "Terraform";
    this.brandMetaEl.textContent =
      this.hiddenServices.size > 0 ? `${rootName} · ${activeCount}/${totalCount}` : `${rootName} · ${totalCount}`;
    this.brandMetaEl.title = rootName;
    if (!this.serviceBarEl) return;

    this.serviceBarEl.querySelectorAll<HTMLButtonElement>("button.svc-pill[data-service]").forEach((btn) => {
      const key = btn.dataset.service!;
      const hidden = this.hiddenServices.has(key);
      btn.classList.toggle("excluded", hidden);
      btn.setAttribute("aria-pressed", hidden ? "false" : "true");
      const label = btn.dataset.label || key;
      btn.title = hidden
        ? `Show ${label} blocks in diagram · Shift+click to solo`
        : `Remove ${label} blocks from diagram · Shift+click to solo`;
    });

    const moreBtn = this.serviceBarEl.querySelector<HTMLButtonElement>("#btn-services-more");
    if (moreBtn) {
      const extra = this.servicePills.slice(MAX_SERVICE_PILLS);
      const hiddenExtra = extra.filter((p) => this.hiddenServices.has(p.key)).length;
      moreBtn.textContent = this.servicesExpanded
        ? "Show less"
        : `+${extra.length} more${hiddenExtra > 0 ? ` · ${hiddenExtra} hidden` : ""}`;
      moreBtn.title = this.servicesExpanded ? "Show only the largest services" : "Show all services";
    }

    const resetBtn = this.serviceBarEl.querySelector<HTMLButtonElement>("#btn-services-reset")!;
    const hiddenCount = totalCount - activeCount;
    resetBtn.classList.toggle("hidden", this.hiddenServices.size === 0);
    resetBtn.textContent = hiddenCount > 0 ? `Show all (+${hiddenCount})` : "Show all";
  }

  /** Open or close one box, keeping it at the same place on screen (zooming out if it no longer fits). */
  private toggleGroup(id: string): void {
    const now = performance.now();
    this.vp = this.animator.sampleCamera(this.vp, now).vp;
    const before = this.animator.sampleLayout(this.layout, now).layout.groupById.get(id);
    const set = this.collapsedGroups;
    if (set.has(id)) set.delete(id);
    else set.add(id);
    this.lastToggleAt = now;
    const startMs = this.recomputeLayout(false);
    this.renderInspector();
    const after = this.layout.groupById.get(id);
    if (before && after) {
      const anchored: Viewport = {
        zoom: this.vp.zoom,
        x: this.vp.x + (before.x - after.x) * this.vp.zoom,
        y: this.vp.y + (before.y - after.y) * this.vp.zoom,
      };
      // Without a morph (large diagram, reduced motion) the box jumps now, so the camera has to jump with it.
      if (!this.animator.isLayoutAnimating()) this.vp = anchored;

      const rect = this.canvas.getBoundingClientRect();
      const sx = after.x * anchored.zoom + anchored.x;
      const sy = after.y * anchored.zoom + anchored.y;
      const overflows =
        sx + after.w * anchored.zoom > rect.width - 16 ||
        sy + after.h * anchored.zoom > rect.height - 16 ||
        sx < 0 ||
        sy < 0;
      let target = anchored;
      if (!after.collapsed && overflows) {
        const pad = 40;
        const zoom = Math.max(
          0.06,
          Math.min(anchored.zoom, (rect.width - pad * 2) / after.w, (rect.height - pad * 2) / after.h),
        );
        target = {
          zoom,
          x: rect.width / 2 - (after.x + after.w / 2) * zoom,
          y: rect.height / 2 - (after.y + after.h / 2) * zoom,
        };
      }
      // Same clock and easing as the layout morph: the toggled box stays put on screen in every frame.
      this.animateCameraTo(target, LAYOUT_ANIM_MS, startMs);
    }
    this.draw();
  }

  /** Back to the grouped overview of this view (also for diagrams small enough to open expanded). */
  private collapseAll(): void {
    // From the full graph, not the filtered one: boxes of hidden services must come back collapsed too.
    this.collapsedByMode[this.groupMode] = defaultCollapsedGroups(
      this.payload.nodes,
      this.payload.modules,
      this.groupMode,
      0,
    );
    this.relayoutAndFit();
  }

  private expandAll(): void {
    this.collapsedByMode[this.groupMode] = new Set();
    this.relayoutAndFit();
  }

  private restoreFromHash(): void {
    const hash = window.location.hash.replace(/^#/, "");
    if (!hash) return;
    const params = new URLSearchParams(hash);
    const theme = parseThemeName(params.get("theme"));
    if (theme) this.chooseTheme(theme);
    const gm = params.get("group");
    if (gm === "modules" || gm === "network") this.groupMode = gm;
    const hide = parseIdList(params.get("hide"));
    for (const svc of hide) this.hiddenServices.add(svc);
    // Boxes opened ("open") or closed ("fold") relative to the view's grouped overview
    const open = parseIdList(params.get("open"));
    const fold = parseIdList(params.get("fold"));
    if (open.length > 0 || fold.length > 0) {
      const set = this.collapsedGroups;
      for (const id of open) set.delete(id);
      for (const id of fold) set.add(id);
    }
    const em = params.get("edges");
    if (em === "valueFlow" || em === "ordering" || em === "semantic" || em === "none") this.edgeMode = em;
    const sel = params.get("select");
    if (sel && this.nodesById.has(sel)) {
      this.selectedNodeId = sel;
    }
    // "1" is the selected node itself, anything else the id of another node
    const blast = params.get("blast") === "1" ? sel : params.get("blast");
    if (blast && this.nodesById.has(blast)) this.blastRadiusSourceId = blast;
    this.pruneHiddenState();
    const vx = Number(params.get("x"));
    const vy = Number(params.get("y"));
    const vz = Number(params.get("z"));
    if (Number.isFinite(vx) && Number.isFinite(vy) && Number.isFinite(vz) && vz > 0.05) {
      this.vp = { x: vx, y: vy, zoom: vz };
    }
  }

  private buildShareHash(): string {
    const p = new URLSearchParams();
    p.set("group", this.groupMode);
    p.set("edges", this.edgeMode);
    if (this.themeChosen) p.set("theme", this.theme);
    if (this.hiddenServices.size > 0) p.set("hide", JSON.stringify(Array.from(this.hiddenServices)));
    const defaults = this.defaultCollapsed(this.groupMode);
    const current = this.collapsedGroups;
    const open = Array.from(defaults).filter((id) => !current.has(id));
    const fold = Array.from(current).filter((id) => !defaults.has(id));
    if (open.length > 0) p.set("open", JSON.stringify(open));
    if (fold.length > 0) p.set("fold", JSON.stringify(fold));
    if (this.selectedNodeId) p.set("select", this.selectedNodeId);
    if (this.blastRadiusSourceId) {
      p.set("blast", this.blastRadiusSourceId === this.selectedNodeId ? "1" : this.blastRadiusSourceId);
    }
    p.set("x", String(Math.round(this.vp.x)));
    p.set("y", String(Math.round(this.vp.y)));
    p.set("z", this.vp.zoom.toFixed(3));
    return `#${p.toString()}`;
  }

  private mountDom(): void {
    const diagCount = this.payload.diagnostics.length + this.payload.linkConflicts.length;
    const rootName = escHtml(this.payload.meta.rootName || "Terraform");
    const nodeCount = this.payload.nodes.length;

    // Geometric "Y" connected-nodes logo (NO Japanese characters!)
    const logoSvg = `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <rect width="24" height="24" rx="6" fill="#4f46e5"/>
      <line x1="6.5" y1="6.5" x2="12" y2="12.5" stroke="#e0e7ff" stroke-width="2" stroke-linecap="round"/>
      <line x1="17.5" y1="6.5" x2="12" y2="12.5" stroke="#e0e7ff" stroke-width="2" stroke-linecap="round"/>
      <line x1="12" y1="12.5" x2="12" y2="18.2" stroke="#e0e7ff" stroke-width="2" stroke-linecap="round"/>
      <circle cx="6.5" cy="6.5" r="2.2" fill="#ffffff"/>
      <circle cx="17.5" cy="6.5" r="2.2" fill="#ffffff"/>
      <circle cx="12" cy="12.5" r="2.2" fill="#a5b4fc"/>
      <circle cx="12" cy="18.2" r="2.2" fill="#ffffff"/>
    </svg>`;

    const providers = Array.from(new Set(this.payload.nodes.map((n) => n.provider).filter(Boolean))).sort();
    const regions = Array.from(new Set(this.payload.nodes.map((n) => n.region).filter(Boolean))).sort();

    // Also shown when a link hides services, so "Show all" is always reachable.
    const showServiceBar = this.servicePills.length >= 2 || this.hiddenServices.size > 0;
    const serviceBarHtml = showServiceBar
      ? `<div id="service-bar" class="service-bar" role="toolbar" aria-label="Toggle services">
          <span class="service-bar-label">Services</span>
          <div class="service-pills-scroll"></div>
          <button id="btn-services-reset" class="svc-reset hidden" title="Restore all hidden services">Show all</button>
        </div>`
      : "";

    this.rootEl.innerHTML = `
      <div class="layout-shell">
        <header class="topbar">
          ${hubControlsHtml(this.server.hubUrl)}
          <div class="brand">
            ${logoSvg}
            <span>Yuba</span>
            <span id="brand-meta" class="brand-meta">${rootName} · ${nodeCount}</span>
          </div>

          <div class="segmented" role="group" aria-label="Grouping">
            <button id="btn-group-modules" class="${this.groupMode === "modules" ? "active" : ""}">Modules</button>
            <button id="btn-group-network" class="${this.groupMode === "network" ? "active" : ""}">Network</button>
          </div>

          <div class="control-group">
            <span class="control-label">Edges</span>
            <select id="edge-mode-select" class="tb-select" aria-label="Edges">
              <option value="valueFlow" ${this.edgeMode === "valueFlow" ? "selected" : ""}>Value flow</option>
              <option value="ordering" ${this.edgeMode === "ordering" ? "selected" : ""}>All ordering</option>
              <option value="semantic" ${this.edgeMode === "semantic" ? "selected" : ""}>Semantic links</option>
              <option value="none" ${this.edgeMode === "none" ? "selected" : ""}>None</option>
            </select>
          </div>

          <div class="search-wrap">
            <svg class="search-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>
            </svg>
            <input id="search-input" class="search-input" type="search" placeholder="Search resources, types, modules, vars…  ( / )" autocomplete="off"/>
            <div id="search-dropdown" class="search-dropdown hidden"></div>
          </div>

          <div class="popover-anchor">
            <button id="btn-filter" class="tb-btn">Filter</button>
            <div id="filter-popover" class="popover hidden">
              <label class="field-label">Provider
                <select id="flt-provider">
                  <option value="">All providers</option>
                  ${providers.map((p) => `<option value="${escHtml(p)}">${escHtml(p)}</option>`).join("")}
                </select>
              </label>
              <label class="field-label">Region
                <select id="flt-region">
                  <option value="">All regions</option>
                  ${regions.map((r) => `<option value="${escHtml(r)}">${escHtml(r)}</option>`).join("")}
                </select>
              </label>
              <label class="field-label">Tag (key or key=value)
                <input id="flt-tag" type="text" placeholder="e.g. Environment=prod"/>
              </label>
              <div class="field-label">Semantic Link Kinds</div>
              <div id="flt-kinds" class="chip-list">
                ${ALL_LINK_KINDS.map((k) => `<label style="font-size:11px;display:inline-flex;align-items:center;gap:3px"><input type="checkbox" data-kind="${k}" checked/>${k}</label>`).join("")}
              </div>
              ${this.payload.diffSummary ? `<label style="font-size:12px;display:flex;align-items:center;gap:6px"><input id="flt-diff-only" type="checkbox"/>Show changed / added / removed only</label>` : ""}
              <button id="btn-flt-reset" class="tb-btn" style="justify-content:center">Reset filters</button>
            </div>
          </div>

          <button id="btn-variables" class="tb-btn">Variables</button>

          <button id="btn-collapse-all" class="tb-btn" title="Collapse into the grouped overview ( [ )">Collapse</button>
          <button id="btn-expand-all" class="tb-btn" title="Expand every box ( ] )">Expand</button>

          <button id="btn-undo" class="tb-btn icon-btn" title="Undo (Ctrl+Z)" disabled>↶</button>
          <button id="btn-redo" class="tb-btn icon-btn" title="Redo (Ctrl+Y)" disabled>↷</button>

          ${diagCount > 0 ? `<button id="btn-diags" class="tb-btn warn">⚠ ${diagCount}</button>` : ""}

          <div class="spacer"></div>

          <button id="btn-theme" class="tb-btn icon-btn"></button>

          <div class="popover-anchor">
            <button id="btn-export" class="tb-btn primary">Export ▾</button>
            <div id="export-popover" class="popover hidden">
              <button id="exp-svg" class="popover-menu-item">Export SVG<span>.svg</span></button>
              <button id="exp-png" class="popover-menu-item">Export PNG<span>.png</span></button>
              <button id="exp-link" class="popover-menu-item">Copy View Link<span>#hash</span></button>
              <button id="exp-layout" class="popover-menu-item">Download Layout<span>yuba.layout.json</span></button>
              <button id="exp-links" class="popover-menu-item">Download Links<span>yuba.links.json</span></button>
            </div>
          </div>
        </header>

        ${serviceBarHtml}

        <div class="workspace">
          <div class="canvas-stage">
            <canvas id="diagram-canvas"></canvas>
            <div id="mode-banner" class="mode-banner hidden"></div>
            <div id="toast" class="toast hidden"></div>

            <div class="canvas-controls">
              <div class="legend-bar">
                <span><i class="legend-dot" style="background:var(--blue)"></i>Upstream</span>
                <span><i class="legend-dot" style="background:var(--purple)"></i>Downstream</span>
                <span><i class="legend-dot" style="background:var(--orange)"></i>Traffic</span>
              </div>
              <div class="zoom-bar">
                <button id="btn-zoom-out" title="Zoom out">−</button>
                <button id="btn-zoom-reset" title="Fit to view"><span id="zoom-label">100%</span></button>
                <button id="btn-zoom-in" title="Zoom in">+</button>
                <button id="btn-fit" title="Fit diagram">Fit</button>
              </div>
            </div>
          </div>

          <aside id="inspector" class="inspector hidden"></aside>
        </div>
      </div>
    `;

    this.canvas = this.rootEl.querySelector("#diagram-canvas")!;
    this.searchInput = this.rootEl.querySelector("#search-input")!;
    this.searchDropdown = this.rootEl.querySelector("#search-dropdown")!;
    this.inspectorEl = this.rootEl.querySelector("#inspector")!;
    this.toastEl = this.rootEl.querySelector("#toast")!;
    this.bannerEl = this.rootEl.querySelector("#mode-banner")!;
    this.serviceBarEl = this.rootEl.querySelector("#service-bar");
    this.themeBtn = this.rootEl.querySelector("#btn-theme")!;
    this.brandMetaEl = this.rootEl.querySelector("#brand-meta")!;
    this.filterPopover = this.rootEl.querySelector("#filter-popover")!;
    this.exportPopover = this.rootEl.querySelector("#export-popover")!;
    this.undoBtn = this.rootEl.querySelector("#btn-undo")!;
    this.redoBtn = this.rootEl.querySelector("#btn-redo")!;
    this.zoomLabel = this.rootEl.querySelector("#zoom-label")!;
    this.edgeSelect = this.rootEl.querySelector("#edge-mode-select")!;
  }

  private currentEdges(): YubaEdge[] {
    if (this.edgeMode === "none") return [];
    if (this.edgeMode === "ordering") return this.payload.edges.ordering;
    if (this.edgeMode === "semantic") {
      const source = this.payload.edges.semantic;
      const kinds = Array.from(this.filters.linkKinds).join();
      if (this.semanticCache?.source !== source || this.semanticCache.kinds !== kinds) {
        this.semanticCache = { source, kinds, edges: source.filter((e) => this.filters.linkKinds.has(e.kind)) };
      }
      return this.semanticCache.edges;
    }
    return this.payload.edges.valueFlow;
  }

  private hiddenNodes(): Set<string> {
    if (!this.hiddenCache) this.hiddenCache = this.computeHiddenNodes();
    return this.hiddenCache;
  }

  private filtersChanged(): void {
    this.hiddenCache = null;
    this.draw();
  }

  private computeHiddenNodes(): Set<string> {
    const hidden = new Set<string>();
    const hasFilter =
      this.filters.provider !== "" ||
      this.filters.region !== "" ||
      this.filters.tagQuery.trim() !== "" ||
      this.filters.diffOnly;
    if (!hasFilter) return hidden;

    const tq = this.filters.tagQuery.trim().toLowerCase();
    for (const n of this.payload.nodes) {
      if (this.filters.provider && n.provider !== this.filters.provider) {
        hidden.add(n.id);
        continue;
      }
      if (this.filters.region && n.region !== this.filters.region) {
        hidden.add(n.id);
        continue;
      }
      if (this.filters.diffOnly && (!n.diffStatus || n.diffStatus === "unchanged")) {
        hidden.add(n.id);
        continue;
      }
      if (tq) {
        let matched = false;
        for (const [k, v] of Object.entries(n.tags)) {
          if (`${k}=${v}`.toLowerCase().includes(tq) || k.toLowerCase().includes(tq)) {
            matched = true;
            break;
          }
        }
        if (!matched) hidden.add(n.id);
      }
    }
    return hidden;
  }

  private blastRadius(startId: string): Set<string> {
    const semantic = this.payload.edges.semantic;
    if (this.blastCache?.id !== startId || this.blastCache.semantic !== semantic) {
      this.blastCache = { id: startId, semantic, reach: this.computeBlastRadius(startId) };
    }
    return this.blastCache.reach;
  }

  private neighbours(id: string, edges: YubaEdge[]): { upstream: Set<string>; downstream: Set<string> } {
    if (this.neighbourCache?.id !== id || this.neighbourCache.edges !== edges) {
      const upstream = new Set<string>();
      const downstream = new Set<string>();
      for (const e of edges) {
        if (e.target === id) upstream.add(e.source);
        if (e.source === id) downstream.add(e.target);
      }
      this.neighbourCache = { id, edges, upstream, downstream };
    }
    return this.neighbourCache;
  }

  private variableReach(key: string): Set<string> {
    if (this.variableCache?.key !== key) {
      const reach = new Set<string>();
      for (const n of this.payload.nodes) if (n.varRefs.includes(key)) reach.add(n.id);
      this.variableCache = { key, reach };
    }
    return this.variableCache.reach;
  }

  private computeBlastRadius(startId: string): Set<string> {
    const adj = new Map<string, string[]>();
    const addEdges = (list: YubaEdge[]) => {
      for (const e of list) {
        let arr = adj.get(e.source);
        if (!arr) {
          arr = [];
          adj.set(e.source, arr);
        }
        arr.push(e.target);
      }
    };
    addEdges(this.payload.edges.valueFlow);
    addEdges(this.payload.edges.semantic);

    const visited = new Set<string>([startId]);
    const queue = [startId];
    for (let head = 0; head < queue.length; head++) {
      const cur = queue[head];
      for (const nxt of adj.get(cur) || []) {
        if (!visited.has(nxt)) {
          visited.add(nxt);
          queue.push(nxt);
        }
      }
    }
    return visited;
  }

  private animateCameraTo(target: Viewport, durationMs = CAMERA_ANIM_MS, startMs = performance.now()): void {
    this.vp = this.animator.startCamera(this.vp, target, startMs, durationMs);
    this.zoomLabel.textContent = `${Math.round(this.vp.zoom * 100)}%`;
    this.draw();
  }

  /** Finish a running layout morph (with the camera move that belongs to it), or just stop a moving camera. */
  private settleAnimations(): void {
    if (this.animator.isLayoutAnimating()) {
      this.vp = this.animator.getCameraTarget() ?? this.vp;
      this.animator.cancelLayout();
      this.draw();
    }
    this.animator.cancelCamera();
  }

  /** Returns the start time of the layout morph, for camera moves that have to run in step with it. */
  private recomputeLayout(fitView: boolean, animate = true): number {
    const shown = animate && this.layout ? this.animator.sampleLayout(this.layout, performance.now()) : null;

    const { nodes, modules } = this.activeGraph();
    const edgesForRank = this.payload.edges.valueFlow;
    this.layout = computeLayout(nodes, modules, edgesForRank, {
      groupMode: this.groupMode,
      layoutConfig: this.layoutConfig,
      collapsedGroups: this.collapsedGroups,
    });
    this.hitIndex = new NodeHitIndex(this.layout.nodePositions.values());

    // Only now: a slow layout pass must not eat into the animation.
    const startMs = performance.now();
    if (shown) {
      this.animator.startLayout(shown.layout, this.layout, startMs, LAYOUT_ANIM_MS, shown);
    } else {
      this.animator.cancelLayout();
    }

    if (fitView && !window.location.hash.includes("z=")) {
      this.fitToScreen(false);
    }
    this.updateBanner();
    this.draw();
    return startMs;
  }

  private fitToScreen(animate = false): void {
    const rect = this.canvas.getBoundingClientRect();
    const w = rect.width || window.innerWidth;
    const h = rect.height || window.innerHeight - 92;
    const bw = Math.max(100, this.layout.bounds.w);
    const bh = Math.max(100, this.layout.bounds.h);
    const pad = 48;
    const zoom = Math.max(0.06, Math.min(1.15, Math.min((w - pad * 2) / bw, (h - pad * 2) / bh)));
    const target: Viewport = {
      zoom,
      x: (w - bw * zoom) / 2 - this.layout.bounds.x * zoom,
      y: (h - bh * zoom) / 2 - this.layout.bounds.y * zoom,
    };
    if (animate) {
      this.animateCameraTo(target);
    } else {
      this.animator.cancelCamera();
      this.vp = target;
      this.zoomLabel.textContent = `${Math.round(this.vp.zoom * 100)}%`;
    }
  }

  private focusNode(nodeId: string): void {
    // If the searched/linked node belongs to a service removed via the top pills, restore that service first.
    const node = this.nodesById.get(nodeId);
    const svc = node ? nodeService(node) : null;
    if (svc && this.hiddenServices.has(svc.key)) {
      this.hiddenServices.delete(svc.key);
      this.updateServiceBar();
      this.recomputeLayout(false, true);
      this.showToast(`Restored ${svc.label} blocks to focus resource`);
    }

    // A node inside collapsed boxes has no position: open the boxes around it first.
    let guard = 0;
    while (!this.layout.nodePositions.has(nodeId) && this.layout.nodeProxy.has(nodeId) && guard++ < 64) {
      this.collapsedGroups.delete(this.layout.nodeProxy.get(nodeId)!);
      this.recomputeLayout(false, true);
    }
    const pos = this.layout.nodePositions.get(nodeId);
    if (!pos) return;
    const rect = this.canvas.getBoundingClientRect();
    const zoom = Math.max(this.vp.zoom, 0.9);
    this.animateCameraTo({
      zoom,
      x: rect.width / 2 - (pos.x + pos.w / 2) * zoom,
      y: rect.height / 2 - (pos.y + pos.h / 2) * zoom,
    });
  }

  private screenToWorld(clientX: number, clientY: number): { x: number; y: number } {
    const rect = this.canvas.getBoundingClientRect();
    return {
      x: (clientX - rect.left - this.vp.x) / this.vp.zoom,
      y: (clientY - rect.top - this.vp.y) / this.vp.zoom,
    };
  }

  /** Resource under a world point, in the layout that is on screen right now. */
  private nodeAt(wx: number, wy: number): LayoutNodePos | null {
    const shown = this.shownLayout ?? this.layout;
    const index = shown === this.layout ? this.hitIndex ?? undefined : undefined;
    return hitTestNode(wx, wy, shown, this.hiddenNodes(), index);
  }

  private groupAt(wx: number, wy: number): LayoutGroup | null {
    return hitTestGroup(wx, wy, this.shownLayout ?? this.layout);
  }

  /** Hit-test the pointer; returns whether the hovered box changed. */
  private updateHover(): boolean {
    if (!this.pointerClient) return false;
    this.hoverView = { layout: this.layout, vp: { ...this.vp } };
    const w = this.screenToWorld(this.pointerClient.x, this.pointerClient.y);
    const hitN = this.nodeAt(w.x, w.y);
    const nextHov = hitN ? hitN.id : null;
    const hitG = hitN ? null : this.groupAt(w.x, w.y);
    const nextHovGroup = hitG && isCollapsible(hitG) ? hitG.id : null;
    const pointerTarget = Boolean(
      nextHov || (hitG && isCollapsible(hitG) && (hitG.collapsed || hitGroupToggle(hitG, w.x, w.y))),
    );
    this.canvas.classList.toggle("pointer", pointerTarget);
    if (nextHov === this.hoveredNodeId && nextHovGroup === this.hoveredGroupId) return false;
    this.hoveredNodeId = nextHov;
    this.hoveredGroupId = nextHovGroup;
    return true;
  }

  /** Boxes moved under a resting pointer (collapse, keyboard zoom, search): light what is there now. */
  private refreshHover(): void {
    const seen = this.hoverView;
    if (!seen || this.isPanning || this.dragCandidate || this.linkDraftSourceId) return;
    const { x, y, zoom } = this.vp;
    if (seen.layout === this.layout && seen.vp.x === x && seen.vp.y === y && seen.vp.zoom === zoom) return;
    this.updateHover();
  }

  /** Coalesce redraw requests into one paint per animation frame. */
  private draw(): void {
    if (this.drawQueued) return;
    this.drawQueued = true;
    window.requestAnimationFrame((now) => this.paintFrame(now));
  }

  private paintFrame(now: number): void {
    this.drawQueued = false;
    const cam = this.animator.sampleCamera(this.vp, now);
    this.vp = cam.vp;
    const animFrame = this.animator.sampleLayout(this.layout, now);
    this.shownLayout = animFrame.layout;
    if (!cam.active && !animFrame.active) this.refreshHover();
    const flowPhase = this.animator.sampleFlow(this.highlightKey(), now);

    this.zoomLabel.textContent = `${Math.round(this.vp.zoom * 100)}%`;
    const drewFlow = renderCanvas(this.canvas, this.vp, this.buildRenderState(animFrame, flowPhase));

    // The edge flow runs for FLOW_MS after a highlight change; in a hidden tab it rests until `visibilitychange`.
    if (cam.active || animFrame.active || (drewFlow && !document.hidden)) this.draw();
  }

  /** Identifies what is selected, traced or hovered and may light edges; null without any. */
  private highlightKey(): string | null {
    if (this.edgeMode === "none") return null;
    // An open group lights nothing on hover, so crossing one must not restart the flow.
    const hoveredGroup = this.hoveredGroupId ? this.layout.groupById.get(this.hoveredGroupId) : undefined;
    const parts = [
      this.selectedNodeId,
      this.selectedGroupId,
      this.blastRadiusSourceId,
      this.activeVariableKey,
      this.hoveredNodeId,
      hoveredGroup?.collapsed ? hoveredGroup.id : null,
    ];
    return parts.some(Boolean) ? JSON.stringify(parts) : null;
  }

  private onVisibilityChange(): void {
    const now = performance.now();
    if (document.hidden) this.animator.pauseFlow(now);
    else if (this.animator.resumeFlow(now)) this.draw();
  }

  private buildRenderState(animFrame?: AnimationFrame, edgeFlowPhase: number | null = null): RenderState {
    const edges = this.currentEdges();
    const hiddenNodeIds = this.hiddenNodes();
    const related =
      this.selectedNodeId && this.edgeMode !== "none" ? this.neighbours(this.selectedNodeId, edges) : null;

    let highlightedNodes: Set<string> | null = null;
    if (this.blastRadiusSourceId) highlightedNodes = this.blastRadius(this.blastRadiusSourceId);
    else if (this.activeVariableKey) highlightedNodes = this.variableReach(this.activeVariableKey);

    const state: RenderState = {
      theme: this.theme,
      layout: animFrame ? animFrame.layout : this.layout,
      nodesById: this.nodesById,
      edges,
      edgeMode: this.edgeMode,
      selectedNodeId: this.selectedNodeId,
      selectedGroupId: this.selectedGroupId,
      hoveredNodeId: this.hoveredNodeId,
      hoveredGroupId: this.hoveredGroupId,
      highlightedNodes,
      upstreamNodes: related?.upstream ?? NO_NODES,
      downstreamNodes: related?.downstream ?? NO_NODES,
      hiddenNodeIds,
      linkDraftSourceId: this.linkDraftSourceId,
      pointerWorld: this.pointerWorld,
      dragState:
        this.dragCandidate && this.dragCandidate.active
          ? {
              kind: this.dragCandidate.kind,
              id: this.dragCandidate.id,
              targetSiblingId: this.dragCandidate.targetSiblingId,
              curX: this.dragCandidate.curWorldX,
              curY: this.dragCandidate.curWorldY,
            }
          : null,
      groupAlpha: animFrame?.groupAlpha ?? null,
      nodeAlpha: animFrame?.nodeAlpha ?? null,
      exitingGroups: animFrame?.exitingGroups,
      exitingNodes: animFrame?.exitingNodes,
      edgeFlowPhase,
    };
    return state;
  }

  private updateBanner(): void {
    if (this.linkDraftSourceId) {
      const src = this.nodesById.get(this.linkDraftSourceId);
      this.bannerEl.innerHTML = `<span>Drawing link from <strong>${escHtml(src?.label || this.linkDraftSourceId)}</strong> — click a target resource</span><button id="banner-clear">Cancel</button>`;
      this.bannerEl.classList.remove("hidden");
      this.canvas.classList.add("link-mode");
    } else if (this.blastRadiusSourceId) {
      const br = this.blastRadius(this.blastRadiusSourceId);
      const src = this.nodesById.get(this.blastRadiusSourceId);
      this.bannerEl.innerHTML = `<span>Blast radius of <strong>${escHtml(src?.label || this.blastRadiusSourceId)}</strong>: ${br.size - 1} downstream resource(s)</span><button id="banner-clear">Clear</button>`;
      this.bannerEl.classList.remove("hidden");
      this.canvas.classList.remove("link-mode");
    } else if (this.activeVariableKey) {
      const reached = this.variableReach(this.activeVariableKey).size;
      this.bannerEl.innerHTML = `<span>Variable <code>${escHtml(variableLabel(this.activeVariableKey))}</code> reaches <strong>${reached}</strong> resource(s)</span><button id="banner-clear">Clear</button>`;
      this.bannerEl.classList.remove("hidden");
      this.canvas.classList.remove("link-mode");
    } else if (this.payload.diffSummary) {
      const ds = this.payload.diffSummary;
      this.bannerEl.innerHTML = `
        <span>Diff: <strong>${escHtml(ds.beforeLabel)}</strong> → <strong>${escHtml(ds.afterLabel)}</strong></span>
        <span class="diff-pill added">+${ds.counts.added} added</span>
        <span class="diff-pill removed">−${ds.counts.removed} removed</span>
        <span class="diff-pill changed">~${ds.counts.changed} changed</span>
        <span class="diff-pill moved">→${ds.counts.moved} moved</span>
      `;
      this.bannerEl.classList.remove("hidden");
      this.canvas.classList.remove("link-mode");
    } else {
      this.bannerEl.classList.add("hidden");
      this.canvas.classList.remove("link-mode");
    }

    const clearBtn = this.bannerEl.querySelector("#banner-clear");
    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        this.linkDraftSourceId = null;
        this.blastRadiusSourceId = null;
        this.activeVariableKey = null;
        this.updateBanner();
        this.renderInspector();
        this.draw();
      });
    }
  }

  private pushHistory(): void {
    this.undoStack.push({
      layout: cloneJson(this.layoutConfig),
      userLinks: cloneJson(this.userLinks),
    });
    if (this.undoStack.length > 50) this.undoStack.shift();
    this.redoStack = [];
    this.syncUndoButtons();
  }

  private syncUndoButtons(): void {
    this.undoBtn.disabled = this.undoStack.length === 0;
    this.redoBtn.disabled = this.redoStack.length === 0;
  }

  private async undo(): Promise<void> {
    const prev = this.undoStack.pop();
    if (!prev) return;
    this.redoStack.push({ layout: cloneJson(this.layoutConfig), userLinks: cloneJson(this.userLinks) });
    await this.restoreSnapshot(prev, "Reverted · Ctrl+Y to redo");
  }

  private async redo(): Promise<void> {
    const nxt = this.redoStack.pop();
    if (!nxt) return;
    this.undoStack.push({ layout: cloneJson(this.layoutConfig), userLinks: cloneJson(this.userLinks) });
    await this.restoreSnapshot(nxt, "Redone · Ctrl+Z to undo");
  }

  /** Apply an undo/redo snapshot and save whichever file it changes (layout, links or both). */
  private async restoreSnapshot(snap: HistorySnapshot, message: string): Promise<void> {
    const layoutChanged = JSON.stringify(snap.layout) !== JSON.stringify(this.layoutConfig);
    const linksChanged = JSON.stringify(snap.userLinks) !== JSON.stringify(this.userLinks);
    this.layoutConfig = snap.layout;
    this.userLinks = snap.userLinks;
    this.syncUndoButtons();
    if (layoutChanged) this.recomputeLayout(false);
    this.renderInspector();
    const saves: Promise<void>[] = [];
    if (layoutChanged) saves.push(this.persistLayout(message));
    if (linksChanged) saves.push(this.persistLinks(message));
    if (saves.length === 0) this.showToast(message);
    await Promise.all(saves);
  }

  /** Queue a save behind earlier ones; a failure shows a sticky toast with "Try again". */
  private enqueueSave(fn: () => Promise<void>): Promise<void> {
    const next = this.saveChain.then(fn, fn);
    this.saveChain = next.catch(() => undefined);
    return next;
  }

  private showToast(message: string, isError = false, retryFn?: () => Promise<void>): void {
    if (this.toastTimer !== null) {
      window.clearTimeout(this.toastTimer);
      this.toastTimer = null;
    }
    this.lastFailedSave = retryFn || null;
    this.toastEl.className = isError ? "toast error" : "toast";
    this.toastEl.innerHTML = isError
      ? `<span>${escHtml(message)}</span>${retryFn ? `<button id="toast-retry">Try again</button>` : ""}<button id="toast-dismiss">✕</button>`
      : `<span>${escHtml(message)}</span>`;

    if (isError) {
      this.toastEl.querySelector("#toast-retry")?.addEventListener("click", () => {
        if (this.lastFailedSave) void this.lastFailedSave();
      });
      this.toastEl.querySelector("#toast-dismiss")?.addEventListener("click", () => {
        this.toastEl.classList.add("hidden");
      });
    } else {
      // Auto-dismiss after 2.5s
      this.toastTimer = window.setTimeout(() => {
        this.toastEl.classList.add("hidden");
      }, 2500);
    }
  }

  /** Hub only: evaluate the configuration again and show the result (saved placements and links are kept). */
  private async reevaluate(btn: HTMLButtonElement): Promise<void> {
    btn.disabled = true;
    try {
      const resp = await fetch(apiUrl(this.server.apiBase, "reload"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      if (!resp.ok) throw new Error(await errorText(resp));
      window.location.reload();
    } catch (err) {
      btn.disabled = false;
      this.showToast(`Re-evaluation failed (${errMessage(err)})`, true);
    }
  }

  private async persistLayout(customMsg?: string): Promise<void> {
    if (this.mode !== "server") {
      this.showToast(customMsg || "Layout updated · Ctrl+Z to undo (Export to save yuba.layout.json)");
      return;
    }
    const doSave = async () => {
      try {
        const resp = await fetch(apiUrl(this.server.apiBase, "layout"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(this.layoutConfig),
        });
        if (!resp.ok) throw new Error(await errorText(resp));
        this.showToast(customMsg || "Saved to yuba.layout.json · Ctrl+Z to undo");
      } catch (err) {
        this.showToast(`Failed to save yuba.layout.json (${errMessage(err)})`, true, () => this.enqueueSave(doSave));
      }
    };
    await this.enqueueSave(doSave);
  }

  private async persistLinks(customMsg?: string): Promise<void> {
    // Also update local semantic edges immediately for static mode
    const nonCustom = this.payload.edges.semantic.filter((e) => !e.id.startsWith("user:"));
    const customEdges: YubaEdge[] = this.userLinks.map((l) => ({
      id: l.id,
      source: l.source,
      target: l.target,
      kind: l.kind || "custom",
      label: l.label || "custom link",
      note: l.note,
    }));
    this.payload.edges.semantic = [...nonCustom, ...customEdges];
    this.draw();

    if (this.mode !== "server") {
      this.showToast(customMsg || "Link updated · Ctrl+Z to undo (Export to save yuba.links.json)");
      return;
    }
    const doSave = async () => {
      try {
        const resp = await fetch(apiUrl(this.server.apiBase, "links"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ links: this.userLinks }),
        });
        if (!resp.ok) throw new Error(await errorText(resp));
        const data = await resp.json();
        if (Array.isArray(data.semanticEdges)) this.payload.edges.semantic = data.semanticEdges;
        if (Array.isArray(data.linkConflicts)) this.payload.linkConflicts = data.linkConflicts;
        this.draw();
        this.renderInspector();
        this.showToast(customMsg || "Saved to yuba.links.json · Ctrl+Z to undo");
      } catch (err) {
        this.showToast(`Failed to save yuba.links.json (${errMessage(err)})`, true, () => this.enqueueSave(doSave));
      }
    };
    await this.enqueueSave(doSave);
  }

  private setPlacement(targetId: string, slot: PlacementSlot | null): void {
    this.pushHistory();
    if (slot === null) {
      delete this.layoutConfig.constraints[targetId];
    } else {
      this.layoutConfig.constraints[targetId] = {
        ...(this.layoutConfig.constraints[targetId] || {}),
        slot,
      };
    }
    this.recomputeLayout(false);
    this.renderInspector();
    void this.persistLayout();
  }

  private applyRelativeLeftOf(movedId: string, targetSiblingId: string): void {
    if (movedId === targetSiblingId) return;
    this.pushHistory();
    // Join the target's band (Top/Center/Bottom), otherwise "left of" could not take effect.
    const targetSlot = this.layoutConfig.constraints[targetSiblingId]?.slot ?? defaultSlot(targetSiblingId);
    const next: PlacementConstraint = { ...(this.layoutConfig.constraints[movedId] || {}), leftOf: targetSiblingId };
    if (targetSlot === defaultSlot(movedId)) delete next.slot;
    else next.slot = targetSlot;
    this.layoutConfig.constraints[movedId] = next;
    this.recomputeLayout(false);
    this.renderInspector();
    void this.persistLayout();
  }

  private openSearchDropdown(query: string): void {
    const q = query.trim().toLowerCase();
    if (!q) {
      this.searchDropdown.classList.add("hidden");
      return;
    }

    type Hit =
      | { kind: "node"; node: YubaNode }
      | { kind: "var"; modPath: string; name: string; address: string; display: string; sensitive: boolean }
      | { kind: "local"; modPath: string; name: string; address: string; display: string; sensitive: boolean }
      | { kind: "output"; modPath: string; name: string; address: string; display: string; sensitive: boolean };

    const hits: Hit[] = [];
    for (const n of this.payload.nodes) {
      if (
        n.label.toLowerCase().includes(q) ||
        n.id.toLowerCase().includes(q) ||
        n.resourceType.toLowerCase().includes(q) ||
        n.modulePath.toLowerCase().includes(q)
      ) {
        hits.push({ kind: "node", node: n });
        if (hits.length >= 24) break;
      }
    }
    if (hits.length < 30) {
      for (const m of this.payload.modules) {
        for (const v of m.variables) {
          if (v.name.toLowerCase().includes(q) || v.address.toLowerCase().includes(q)) {
            hits.push({ kind: "var", modPath: m.path, name: v.name, address: v.address, display: v.display, sensitive: v.sensitive });
          }
        }
        for (const l of m.locals) {
          if (l.name.toLowerCase().includes(q) || l.address.toLowerCase().includes(q)) {
            hits.push({ kind: "local", modPath: m.path, name: l.name, address: l.address, display: l.display, sensitive: l.sensitive });
          }
        }
        for (const o of m.outputs) {
          if (o.name.toLowerCase().includes(q) || o.address.toLowerCase().includes(q)) {
            hits.push({ kind: "output", modPath: m.path, name: o.name, address: o.address, display: o.display, sensitive: o.sensitive });
          }
        }
        if (hits.length >= 35) break;
      }
    }

    if (hits.length === 0) {
      this.searchDropdown.innerHTML = `<div class="search-item"><span class="search-item-path">No matches for "${escHtml(query)}"</span></div>`;
      this.searchDropdown.classList.remove("hidden");
      return;
    }

    this.searchDropdown.innerHTML = hits
      .slice(0, 30)
      .map((h, i) => {
        if (h.kind === "node") {
          return `<div class="search-item" data-idx="${i}">
            <div class="search-item-top">
              <span class="search-item-name">${escHtml(h.node.label)}</span>
              <span class="search-item-type">${escHtml(h.node.resourceType)}</span>
            </div>
            <div class="search-item-path">${escHtml(h.node.modulePath || "root")} · ${escHtml(h.node.id)}</div>
          </div>`;
        }
        return `<div class="search-item" data-idx="${i}">
          <div class="search-item-top">
            <span class="search-item-name">${escHtml(h.address)}</span>
            <span class="search-item-type">${h.kind}</span>
          </div>
          <div class="search-item-path">${escHtml(h.modPath || "root")} = ${bindingHtml(h)}</div>
        </div>`;
      })
      .join("");
    this.searchDropdown.classList.remove("hidden");
    this.searchActiveIdx = -1;

    this.searchDropdown.querySelectorAll<HTMLElement>(".search-item[data-idx]").forEach((el) => {
      el.addEventListener("click", () => {
        const hit = hits[Number(el.dataset.idx)];
        // Close search dropdown cleanly on selection!
        this.searchDropdown.classList.add("hidden");
        this.searchInput.blur();
        if (hit.kind === "node") {
          this.selectedNodeId = hit.node.id;
          this.selectedGroupId = null;
          this.inspectedModulePath = null;
          this.showDiagnosticsPanel = false;
          this.focusNode(hit.node.id);
          this.renderInspector();
        } else {
          this.selectedNodeId = null;
          this.inspectedModulePath = hit.modPath;
          this.moduleTab = hit.kind === "var" ? "variables" : hit.kind === "local" ? "locals" : "outputs";
          if (hit.kind === "var") {
            const prefix = hit.modPath ? `${hit.modPath}.` : "";
            this.activeVariableKey = `${prefix}${hit.name}`;
          }
          this.updateBanner();
          this.renderInspector();
          this.draw();
        }
      });
    });
  }

  private renderInspector(): void {
    if (this.showDiagnosticsPanel) {
      this.renderDiagnosticsInspector();
      return;
    }
    if (this.selectedNodeId) {
      this.renderNodeInspector(this.selectedNodeId);
      return;
    }
    if (this.inspectedModulePath !== null) {
      this.renderModuleInspector(this.inspectedModulePath);
      return;
    }
    if (this.selectedGroupId) {
      const g = this.layout.groups.find((x) => x.id === this.selectedGroupId);
      if (g) {
        if (g.modulePath !== undefined) {
          this.renderModuleInspector(g.modulePath);
          return;
        }
        this.renderGenericGroupInspector(g);
        return;
      }
    }
    this.inspectorEl.classList.add("hidden");
  }

  private renderNodeInspector(nodeId: string): void {
    const n = this.nodesById.get(nodeId);
    if (!n) {
      this.inspectorEl.classList.add("hidden");
      return;
    }

    const slot = this.layoutConfig.constraints[nodeId]?.slot || "center";
    const hasCustomConstraint = Boolean(this.layoutConfig.constraints[nodeId]);
    const vfUp = this.payload.edges.valueFlow.filter((e) => e.target === nodeId);
    const vfDown = this.payload.edges.valueFlow.filter((e) => e.source === nodeId);
    const semRelated = this.payload.edges.semantic.filter((e) => e.source === nodeId || e.target === nodeId);
    const customLinks = this.userLinks.filter((l) => l.source === nodeId || l.target === nodeId);

    const attrsRows = Object.entries(n.attributes)
      .slice(0, 60)
      .map(([k, v]) => {
        return `<tr><td>${escHtml(k)}</td><td>${attributeHtml(k, v, n.sensitiveAttrs)}</td></tr>`;
      })
      .join("");

    this.inspectorEl.classList.remove("hidden");
    this.inspectorEl.innerHTML = `
      <div class="inspector-header">
        <div>
          <div class="inspector-title">${escHtml(n.label)}</div>
          <div class="inspector-sub">${escHtml(n.id)}</div>
        </div>
        <button id="insp-close" class="tb-btn" style="height:26px;padding:0 8px">✕</button>
      </div>
      <div class="inspector-body">
        ${n.comment ? `<div class="comment-box">${escHtml(n.comment)}</div>` : ""}

        <div class="action-row">
          <button id="btn-blast" class="tb-btn ${this.blastRadiusSourceId === nodeId ? "active" : ""}">Blast radius</button>
          <button id="btn-draw-link" class="tb-btn">Draw a link from here…</button>
        </div>

        <div>
          <div class="section-title">Placement</div>
          <div class="action-row">
            <div class="segmented">
              <button data-slot="top" class="${slot === "top" ? "active" : ""}">Top</button>
              <button data-slot="center" class="${slot === "center" ? "active" : ""}">Center</button>
              <button data-slot="bottom" class="${slot === "bottom" ? "active" : ""}">Bottom</button>
            </div>
            ${hasCustomConstraint ? `<button id="btn-reset-place" class="tb-btn">Reset</button>` : ""}
          </div>
          <div style="font-size:11px;color:var(--muted);margin-top:4px">Tip: drag a card onto another card in the same box to place it left of that card. Ctrl+Z / Ctrl+Y undo and redo.</div>
        </div>

        <div>
          <div class="section-title">Metadata</div>
          <table class="kv-table">
            <tr><td>type</td><td>${escHtml(n.resourceType)}</td></tr>
            <tr><td>module</td><td>${escHtml(n.modulePath || "root")}</td></tr>
            <tr><td>provider</td><td>${escHtml(n.provider + (n.providerAlias ? `.${n.providerAlias}` : ""))}</td></tr>
            <tr><td>region</td><td>${escHtml(n.region || "default")}</td></tr>
            <tr><td>network</td><td>${escHtml(n.networkGroup.vpcLabel)} / ${escHtml(n.networkGroup.tier)}</td></tr>
            ${n.file ? `<tr><td>source</td><td>${escHtml(n.file)}:${n.line}${n.endLine > n.line ? `-${n.endLine}` : ""}</td></tr>` : ""}
            ${n.diffStatus ? `<tr><td>diff</td><td><strong>${escHtml(n.diffStatus)}</strong>${n.diffDetail?.movedFrom ? ` (from ${escHtml(n.diffDetail.movedFrom)})` : ""}</td></tr>` : ""}
            ${n.provisioners.length ? `<tr><td>provisioners</td><td>${escHtml(n.provisioners.join(", "))}</td></tr>` : ""}
          </table>
        </div>

        ${
          Object.keys(n.tags).length > 0
            ? `<div><div class="section-title">Tags</div><div class="chip-list">${Object.entries(n.tags)
                .map(([k, v]) => `<span class="chip">${escHtml(k)}=${escHtml(v)}</span>`)
                .join("")}</div></div>`
            : ""
        }

        ${
          vfUp.length > 0
            ? `<div><div class="section-title">Upstream (${vfUp.length})</div><div class="chip-list">${vfUp
                .map((e) => `<button class="chip up" data-jump="${escHtml(e.source)}">${escHtml(this.nodesById.get(e.source)?.label || e.source)}${e.label ? ` · ${escHtml(e.label)}` : ""}</button>`)
                .join("")}</div></div>`
            : ""
        }

        ${
          vfDown.length > 0
            ? `<div><div class="section-title">Downstream (${vfDown.length})</div><div class="chip-list">${vfDown
                .map((e) => `<button class="chip down" data-jump="${escHtml(e.target)}">${escHtml(this.nodesById.get(e.target)?.label || e.target)}${e.label ? ` · ${escHtml(e.label)}` : ""}</button>`)
                .join("")}</div></div>`
            : ""
        }

        ${
          semRelated.length > 0
            ? `<div><div class="section-title">Semantic Links (${semRelated.length})</div><table class="kv-table">${semRelated
                .map((e) => {
                  const other = e.source === nodeId ? e.target : e.source;
                  const dir = e.source === nodeId ? "→" : "←";
                  return `<tr><td>${escHtml(e.kind)} ${dir}</td><td><a href="#" data-jump="${escHtml(other)}" style="color:var(--accent)">${escHtml(this.nodesById.get(other)?.label || other)}</a> (${escHtml(e.label)})</td></tr>`;
                })
                .join("")}</table></div>`
            : ""
        }

        ${
          customLinks.length > 0
            ? `<div><div class="section-title">Custom Links</div>${customLinks
                .map((l) => `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px"><span>${escHtml(l.label)} (${escHtml(l.kind)})</span><button class="tb-btn" data-del-link="${escHtml(l.id)}" style="height:24px;padding:0 7px">Remove</button></div>`)
                .join("")}</div>`
            : ""
        }

        <div>
          <div class="section-title">Attributes (${Object.keys(n.attributes).length})</div>
          <table class="kv-table">${attrsRows || `<tr><td colspan="2">No explicit attributes</td></tr>`}</table>
        </div>
      </div>
    `;

    this.inspectorEl.querySelector("#insp-close")?.addEventListener("click", () => {
      this.selectedNodeId = null;
      this.renderInspector();
      this.draw();
    });
    this.inspectorEl.querySelector("#btn-blast")?.addEventListener("click", () => {
      this.blastRadiusSourceId = this.blastRadiusSourceId === nodeId ? null : nodeId;
      this.activeVariableKey = null;
      this.updateBanner();
      this.renderInspector();
      this.draw();
    });
    this.inspectorEl.querySelector("#btn-draw-link")?.addEventListener("click", () => {
      this.linkDraftSourceId = nodeId;
      this.updateBanner();
      this.draw();
    });
    this.inspectorEl.querySelectorAll<HTMLButtonElement>("button[data-slot]").forEach((btn) => {
      btn.addEventListener("click", () => this.setPlacement(nodeId, btn.dataset.slot as PlacementSlot));
    });
    this.inspectorEl.querySelector("#btn-reset-place")?.addEventListener("click", () => this.setPlacement(nodeId, null));
    this.inspectorEl.querySelectorAll<HTMLElement>("[data-jump]").forEach((el) => {
      el.addEventListener("click", (ev) => {
        ev.preventDefault();
        const tid = el.dataset.jump!;
        if (this.nodesById.has(tid)) {
          this.selectedNodeId = tid;
          this.focusNode(tid);
          this.renderInspector();
        }
      });
    });
    this.inspectorEl.querySelectorAll<HTMLButtonElement>("button[data-del-link]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this.pushHistory();
        this.userLinks = this.userLinks.filter((l) => l.id !== btn.dataset.delLink);
        void this.persistLinks("Removed link · Ctrl+Z to undo");
        this.renderInspector();
      });
    });
  }

  private renderModuleInspector(modPath: string): void {
    const mod = this.modulesByPath.get(modPath);
    if (!mod) {
      this.inspectorEl.classList.add("hidden");
      return;
    }
    const gid = `mod:${modPath}`;
    const slot = this.layoutConfig.constraints[gid]?.slot || "center";
    const prefix = modPath ? `${modPath}.` : "";

    let tabHtml = "";
    if (this.moduleTab === "variables") {
      tabHtml =
        mod.variables.length === 0
          ? `<div style="color:var(--muted)">No input variables declared.</div>`
          : mod.variables
              .map((v) => {
                const vkey = `${prefix}${v.name}`;
                const active = this.activeVariableKey === vkey;
                return `<div class="var-card ${active ? "active" : ""}" data-varkey="${escHtml(vkey)}">
                  <div style="display:flex;justify-content:space-between;align-items:center">
                    <strong>var.${escHtml(v.name)}</strong>
                    <span class="chip">${v.consumers.length} reached</span>
                  </div>
                  <div style="font-family:monospace;font-size:11px;color:var(--accent);margin-top:3px">
                    ${bindingHtml(v)}
                  </div>
                  <div style="font-size:11px;color:var(--muted);margin-top:2px">
                    ${escHtml(v.type)} · origin: ${escHtml(v.origin)}
                  </div>
                  ${v.description ? `<div style="font-size:11px;color:var(--text-soft);margin-top:3px">${escHtml(v.description)}</div>` : ""}
                </div>`;
              })
              .join("");
    } else if (this.moduleTab === "locals") {
      tabHtml =
        mod.locals.length === 0
          ? `<div style="color:var(--muted)">No locals declared.</div>`
          : mod.locals
              .map(
                (l) => `<div class="var-card">
                  <div style="display:flex;justify-content:space-between"><strong>local.${escHtml(l.name)}</strong><span class="chip">${l.consumers.length} uses</span></div>
                  <div style="font-family:monospace;font-size:11px;color:var(--text-soft);margin-top:3px">${bindingHtml(l)}</div>
                </div>`,
              )
              .join("");
    } else {
      tabHtml =
        mod.outputs.length === 0
          ? `<div style="color:var(--muted)">No outputs declared.</div>`
          : mod.outputs
              .map(
                (o) => `<div class="var-card">
                  <strong>output.${escHtml(o.name)}</strong>
                  <div style="font-family:monospace;font-size:11px;color:var(--text-soft);margin-top:3px">${bindingHtml(o)}</div>
                  ${o.description ? `<div style="font-size:11px;color:var(--muted);margin-top:2px">${escHtml(o.description)}</div>` : ""}
                </div>`,
              )
              .join("");
    }

    this.inspectorEl.classList.remove("hidden");
    this.inspectorEl.innerHTML = `
      <div class="inspector-header">
        <div>
          <div class="inspector-title">${escHtml(mod.path ? mod.name : "Root Module")}</div>
          <div class="inspector-sub">${escHtml(mod.source)}${mod.ref ? ` @ ${escHtml(mod.ref)}` : ""}${mod.version ? ` (${escHtml(mod.version)})` : ""}</div>
        </div>
        <button id="insp-close" class="tb-btn" style="height:26px;padding:0 8px">✕</button>
      </div>
      <div class="inspector-body">
        ${mod.isPlaceholder ? `<div class="comment-box">Remote module placeholder — re-run with <code>--fetch</code> (or <code>FETCH=1</code>) to download and inspect its internals.</div>` : ""}
        ${mod.comment ? `<div class="comment-box">${escHtml(mod.comment)}</div>` : ""}

        ${
          modPath !== ""
            ? `<div class="action-row">
                <button id="btn-toggle-collapse" class="tb-btn">${this.collapsedGroups.has(gid) ? "Expand module" : "Collapse module"}</button>
                <div class="segmented">
                  <button data-gslot="top" class="${slot === "top" ? "active" : ""}">Top</button>
                  <button data-gslot="center" class="${slot === "center" ? "active" : ""}">Center</button>
                  <button data-gslot="bottom" class="${slot === "bottom" ? "active" : ""}">Bottom</button>
                </div>
              </div>`
            : ""
        }

        <div class="tabs">
          <button data-tab="variables" class="${this.moduleTab === "variables" ? "active" : ""}">Variables (${mod.variables.length})</button>
          <button data-tab="locals" class="${this.moduleTab === "locals" ? "active" : ""}">Locals (${mod.locals.length})</button>
          <button data-tab="outputs" class="${this.moduleTab === "outputs" ? "active" : ""}">Outputs (${mod.outputs.length})</button>
        </div>

        <div style="font-size:11px;color:var(--muted)">Click any variable to highlight every resource it reaches and dim everything else.</div>
        <div>${tabHtml}</div>
      </div>
    `;

    this.inspectorEl.querySelector("#insp-close")?.addEventListener("click", () => {
      this.inspectedModulePath = null;
      this.selectedGroupId = null;
      this.renderInspector();
      this.draw();
    });
    this.inspectorEl.querySelector("#btn-toggle-collapse")?.addEventListener("click", () => this.toggleGroup(gid));
    this.inspectorEl.querySelectorAll<HTMLButtonElement>("button[data-gslot]").forEach((btn) => {
      btn.addEventListener("click", () => this.setPlacement(gid, btn.dataset.gslot as PlacementSlot));
    });
    this.inspectorEl.querySelectorAll<HTMLButtonElement>(".tabs button[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this.moduleTab = btn.dataset.tab as "variables" | "locals" | "outputs";
        this.renderInspector();
      });
    });
    this.inspectorEl.querySelectorAll<HTMLElement>(".var-card[data-varkey]").forEach((el) => {
      el.addEventListener("click", () => {
        const key = el.dataset.varkey!;
        this.activeVariableKey = this.activeVariableKey === key ? null : key;
        this.blastRadiusSourceId = null;
        this.updateBanner();
        this.renderInspector();
        this.draw();
      });
    });
  }

  private renderGenericGroupInspector(g: LayoutGroup): void {
    const slot = this.layoutConfig.constraints[g.id]?.slot || "center";
    this.inspectorEl.classList.remove("hidden");
    this.inspectorEl.innerHTML = `
      <div class="inspector-header">
        <div>
          <div class="inspector-title">${escHtml(g.label)}</div>
          <div class="inspector-sub">${escHtml(g.kind === "type" ? "resource type" : g.kind)} · ${g.nodeCount} resource(s)</div>
        </div>
        <button id="insp-close" class="tb-btn" style="height:26px;padding:0 8px">✕</button>
      </div>
      <div class="inspector-body">
        <div class="action-row">
          ${isCollapsible(g) ? `<button id="btn-toggle-collapse" class="tb-btn">${g.collapsed ? "Expand box" : "Collapse box"}</button>` : ""}
          <div class="segmented">
            <button data-gslot="top" class="${slot === "top" ? "active" : ""}">Top</button>
            <button data-gslot="center" class="${slot === "center" ? "active" : ""}">Center</button>
            <button data-gslot="bottom" class="${slot === "bottom" ? "active" : ""}">Bottom</button>
          </div>
        </div>
      </div>
    `;
    this.inspectorEl.querySelector("#insp-close")?.addEventListener("click", () => {
      this.selectedGroupId = null;
      this.renderInspector();
      this.draw();
    });
    this.inspectorEl.querySelector("#btn-toggle-collapse")?.addEventListener("click", () => this.toggleGroup(g.id));
    this.inspectorEl.querySelectorAll<HTMLButtonElement>("button[data-gslot]").forEach((btn) => {
      btn.addEventListener("click", () => this.setPlacement(g.id, btn.dataset.gslot as PlacementSlot));
    });
  }

  private renderDiagnosticsInspector(): void {
    const conflicts = this.payload.linkConflicts;
    const diags = this.payload.diagnostics;
    this.inspectorEl.classList.remove("hidden");
    this.inspectorEl.innerHTML = `
      <div class="inspector-header">
        <div>
          <div class="inspector-title">Diagnostics & Link Conflicts</div>
          <div class="inspector-sub">${conflicts.length} conflict(s) · ${diags.length} diagnostic(s)</div>
        </div>
        <button id="insp-close" class="tb-btn" style="height:26px;padding:0 8px">✕</button>
      </div>
      <div class="inspector-body">
        ${
          conflicts.length > 0
            ? `<div><div class="section-title">Broken Custom Links (yuba.links.json)</div>${conflicts
                .map(
                  (c, idx) => `<div class="var-card">
                    <strong>${escHtml(c.link.label || c.link.id)}</strong>
                    <div style="font-size:11px;color:var(--red-text);margin-top:3px">${escHtml(c.reason)}</div>
                    <div style="margin-top:6px"><button class="tb-btn" data-drop-conflict="${idx}">Delete broken link</button></div>
                  </div>`,
                )
                .join("")}</div>`
            : ""
        }
        ${
          diags.length > 0
            ? `<div><div class="section-title">Parser / Evaluator Diagnostics</div>${diags
                .map(
                  (d) => `<div class="var-card">
                    <strong>[${escHtml(d.severity)}] ${escHtml(d.file)}:${d.line}</strong>
                    <div style="font-size:11px;color:var(--text-soft);margin-top:3px">${escHtml(d.message)}</div>
                  </div>`,
                )
                .join("")}</div>`
            : ""
        }
      </div>
    `;
    this.inspectorEl.querySelector("#insp-close")?.addEventListener("click", () => {
      this.showDiagnosticsPanel = false;
      this.renderInspector();
    });
    this.inspectorEl.querySelectorAll<HTMLButtonElement>("button[data-drop-conflict]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.dropConflict);
        const targetLink = this.payload.linkConflicts[idx]?.link;
        if (!targetLink) return;
        this.pushHistory();
        this.userLinks = this.userLinks.filter((l) => l.id !== targetLink.id);
        this.payload.linkConflicts.splice(idx, 1);
        void this.persistLinks("Deleted broken link · Ctrl+Z to undo");
        this.renderInspector();
      });
    });
  }

  private bindEvents(): void {
    // Grouping toggle
    this.rootEl.querySelector("#btn-group-modules")!.addEventListener("click", () => {
      if (this.groupMode === "modules") return;
      this.groupMode = "modules";
      this.rootEl.querySelector("#btn-group-modules")!.classList.add("active");
      this.rootEl.querySelector("#btn-group-network")!.classList.remove("active");
      this.recomputeLayout(false, true);
      this.fitToScreen(true);
    });
    this.rootEl.querySelector("#btn-group-network")!.addEventListener("click", () => {
      if (this.groupMode === "network") return;
      this.groupMode = "network";
      this.rootEl.querySelector("#btn-group-network")!.classList.add("active");
      this.rootEl.querySelector("#btn-group-modules")!.classList.remove("active");
      this.recomputeLayout(false, true);
      this.fitToScreen(true);
    });

    // Service pills: click removes/restores blocks, Shift+click solos. Delegated, as the pills are re-rendered.
    this.serviceBarEl?.addEventListener("click", (e) => {
      const btn = (e.target as HTMLElement).closest("button");
      if (!btn) return;
      if (btn.id === "btn-services-reset") {
        this.resetHiddenServices();
      } else if (btn.id === "btn-services-more") {
        this.servicesExpanded = !this.servicesExpanded;
        this.renderServicePills();
        this.serviceBarEl!.querySelector<HTMLButtonElement>("#btn-services-more")?.focus();
        this.draw();
      } else if (btn.dataset.service) {
        this.toggleService(btn.dataset.service, e.shiftKey);
      }
    });

    this.themeBtn.addEventListener("click", () => this.toggleTheme());
    const reloadBtn = this.rootEl.querySelector<HTMLButtonElement>("#btn-reload");
    reloadBtn?.addEventListener("click", () => void this.reevaluate(reloadBtn));
    this.systemDark.addEventListener("change", () => {
      if (this.themeChosen) return;
      this.theme = this.systemDark.matches ? "dark" : "light";
      this.applyTheme();
    });

    // Edge mode selector
    this.edgeSelect.addEventListener("change", () => {
      this.edgeMode = this.edgeSelect.value as EdgeMode;
      this.draw();
    });

    // Search
    this.searchInput.addEventListener("input", () => this.openSearchDropdown(this.searchInput.value));
    this.searchInput.addEventListener("keydown", (e) => {
      const items = Array.from(this.searchDropdown.querySelectorAll<HTMLElement>(".search-item[data-idx]"));
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        if (items.length === 0) return;
        e.preventDefault();
        const step = e.key === "ArrowDown" ? 1 : -1;
        this.searchActiveIdx = (this.searchActiveIdx + step + items.length) % items.length;
        items.forEach((el, i) => el.classList.toggle("active", i === this.searchActiveIdx));
        items[this.searchActiveIdx].scrollIntoView({ block: "nearest" });
      } else if (e.key === "Enter") {
        const pick = items[this.searchActiveIdx >= 0 ? this.searchActiveIdx : 0];
        if (pick) {
          e.preventDefault();
          pick.click();
        }
      } else if (e.key === "Escape") {
        this.searchDropdown.classList.add("hidden");
        this.searchInput.blur();
      }
    });
    this.searchInput.addEventListener("focus", () => {
      if (this.searchInput.value.trim()) this.openSearchDropdown(this.searchInput.value);
    });

    // Filter popover
    const btnFilter = this.rootEl.querySelector("#btn-filter")!;
    btnFilter.addEventListener("click", (e) => {
      e.stopPropagation();
      this.exportPopover.classList.add("hidden");
      this.filterPopover.classList.toggle("hidden");
    });
    this.filterPopover.addEventListener("click", (e) => e.stopPropagation());
    this.rootEl.querySelector("#flt-provider")!.addEventListener("change", (e) => {
      this.filters.provider = (e.target as HTMLSelectElement).value;
      this.filtersChanged();
    });
    this.rootEl.querySelector("#flt-region")!.addEventListener("change", (e) => {
      this.filters.region = (e.target as HTMLSelectElement).value;
      this.filtersChanged();
    });
    this.rootEl.querySelector("#flt-tag")!.addEventListener("input", (e) => {
      this.filters.tagQuery = (e.target as HTMLInputElement).value;
      this.filtersChanged();
    });
    this.rootEl.querySelectorAll<HTMLInputElement>("#flt-kinds input[data-kind]").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) this.filters.linkKinds.add(cb.dataset.kind!);
        else this.filters.linkKinds.delete(cb.dataset.kind!);
        this.draw();
      });
    });
    this.rootEl.querySelector("#flt-diff-only")?.addEventListener("change", (e) => {
      this.filters.diffOnly = (e.target as HTMLInputElement).checked;
      this.filtersChanged();
    });
    this.rootEl.querySelector("#btn-flt-reset")!.addEventListener("click", () => {
      this.filters.provider = "";
      this.filters.region = "";
      this.filters.tagQuery = "";
      this.filters.diffOnly = false;
      this.filters.linkKinds = new Set(ALL_LINK_KINDS);
      (this.rootEl.querySelector("#flt-provider") as HTMLSelectElement).value = "";
      (this.rootEl.querySelector("#flt-region") as HTMLSelectElement).value = "";
      (this.rootEl.querySelector("#flt-tag") as HTMLInputElement).value = "";
      this.rootEl.querySelectorAll<HTMLInputElement>("#flt-kinds input").forEach((cb) => (cb.checked = true));
      this.filtersChanged();
    });

    // Root Variables button
    this.rootEl.querySelector("#btn-collapse-all")!.addEventListener("click", () => this.collapseAll());
    this.rootEl.querySelector("#btn-expand-all")!.addEventListener("click", () => this.expandAll());
    this.rootEl.querySelector("#btn-variables")!.addEventListener("click", () => {
      this.selectedNodeId = null;
      this.selectedGroupId = null;
      this.showDiagnosticsPanel = false;
      this.inspectedModulePath = this.inspectedModulePath === "" ? null : "";
      this.moduleTab = "variables";
      this.renderInspector();
      this.draw();
    });

    // Diagnostics / Conflicts button
    this.rootEl.querySelector("#btn-diags")?.addEventListener("click", () => {
      this.showDiagnosticsPanel = !this.showDiagnosticsPanel;
      this.renderInspector();
    });

    // Zoom controls
    const zoomBy = (factor: number) => {
      const rect = this.canvas.getBoundingClientRect();
      const cx = rect.width / 2;
      const cy = rect.height / 2;
      // From where a running camera move will end, so quick repeated clicks add up.
      const base = this.animator.getCameraTarget() ?? this.vp;
      const nextZoom = Math.max(0.05, Math.min(3.0, base.zoom * factor));
      this.animateCameraTo(
        {
          zoom: nextZoom,
          x: cx - ((cx - base.x) / base.zoom) * nextZoom,
          y: cy - ((cy - base.y) / base.zoom) * nextZoom,
        },
        160,
      );
    };
    // Undo / Redo buttons & keyboard shortcuts
    this.undoBtn.addEventListener("click", () => void this.undo());
    this.redoBtn.addEventListener("click", () => void this.redo());
    window.addEventListener("keydown", (e) => {
      const mod = e.ctrlKey || e.metaKey;
      const key = e.key.toLowerCase();
      if (mod && (key === "z" || key === "y")) {
        if (isTextEntry(document.activeElement)) return;
        e.preventDefault();
        if (key === "y" || e.shiftKey) void this.redo();
        else void this.undo();
        return;
      }
      if (e.key === "Escape") {
        const popoverOpen =
          !this.filterPopover.classList.contains("hidden") ||
          !this.exportPopover.classList.contains("hidden") ||
          !this.searchDropdown.classList.contains("hidden");
        if (this.linkDraftSourceId || this.dragCandidate || popoverOpen) {
          this.linkDraftSourceId = null;
          this.dragCandidate = null;
        } else if (!isTextEntry(document.activeElement)) {
          // Second Escape clears selection and highlights.
          this.selectedNodeId = null;
          this.selectedGroupId = null;
          this.inspectedModulePath = null;
          this.blastRadiusSourceId = null;
          this.activeVariableKey = null;
          this.showDiagnosticsPanel = false;
          this.renderInspector();
        }
        this.searchDropdown.classList.add("hidden");
        this.filterPopover.classList.add("hidden");
        this.exportPopover.classList.add("hidden");
        this.updateBanner();
        this.draw();
        return;
      }
      if (mod || e.altKey || isTextEntry(document.activeElement)) return;
      if (e.key === "/") {
        e.preventDefault();
        this.searchInput.focus();
        this.searchInput.select();
      } else if (e.key === "+" || e.key === "=") {
        zoomBy(1.25);
      } else if (e.key === "-" || e.key === "_") {
        zoomBy(0.8);
      } else if (key === "f" || e.key === "0") {
        this.fitToScreen(true);
      } else if (e.key === "[") {
        this.collapseAll();
      } else if (e.key === "]") {
        this.expandAll();
      }
    });

    // Export popover
    this.rootEl.querySelector("#btn-export")!.addEventListener("click", (e) => {
      e.stopPropagation();
      this.filterPopover.classList.add("hidden");
      this.exportPopover.classList.toggle("hidden");
    });
    this.rootEl.querySelector("#exp-svg")!.addEventListener("click", () => {
      this.exportPopover.classList.add("hidden");
      const svg = buildSvgString(
        this.layout,
        this.nodesById,
        this.currentEdges(),
        this.edgeMode,
        this.hiddenNodes(),
        this.theme,
        this.buildRenderState(),
      );
      downloadTextFile(`${this.payload.meta.rootName || "yuba"}-diagram.svg`, svg, "image/svg+xml");
      this.showToast("Exported SVG diagram");
    });
    this.rootEl.querySelector("#exp-png")!.addEventListener("click", () => {
      this.exportPopover.classList.add("hidden");
      exportDiagramPng(this.buildRenderState(), `${this.payload.meta.rootName || "yuba"}-diagram.png`)
        .then((scale) =>
          this.showToast(
            scale < 1
              ? `Exported PNG at ${Math.round(scale * 100)}% (browser size limit) · use SVG for full detail`
              : "Exported PNG of the whole diagram",
          ),
        )
        .catch((err) => this.showToast(`PNG export failed (${errMessage(err)})`, true));
    });
    this.rootEl.querySelector("#exp-link")!.addEventListener("click", async () => {
      this.exportPopover.classList.add("hidden");
      const hash = this.buildShareHash();
      window.history.replaceState(null, "", hash);
      try {
        await navigator.clipboard.writeText(window.location.href);
        this.showToast("Copied shareable view link to clipboard");
      } catch {
        this.showToast("Updated URL hash for sharing");
      }
    });
    this.rootEl.querySelector("#exp-layout")!.addEventListener("click", () => {
      this.exportPopover.classList.add("hidden");
      downloadTextFile("yuba.layout.json", JSON.stringify(this.layoutConfig, null, 2) + "\n", "application/json");
    });
    this.rootEl.querySelector("#exp-links")!.addEventListener("click", () => {
      this.exportPopover.classList.add("hidden");
      downloadTextFile(
        "yuba.links.json",
        JSON.stringify({ version: "1", links: this.userLinks }, null, 2) + "\n",
        "application/json",
      );
    });

    // Close popovers on outside click
    document.addEventListener("click", (e) => {
      const target = e.target as Node;
      if (!this.searchDropdown.contains(target) && target !== this.searchInput) {
        this.searchDropdown.classList.add("hidden");
      }
      if (!this.filterPopover.contains(target) && target !== btnFilter) {
        this.filterPopover.classList.add("hidden");
      }
      this.exportPopover.classList.add("hidden");
    });

    this.rootEl.querySelector("#btn-zoom-in")!.addEventListener("click", () => zoomBy(1.25));
    this.rootEl.querySelector("#btn-zoom-out")!.addEventListener("click", () => zoomBy(0.8));
    this.rootEl.querySelector("#btn-zoom-reset")!.addEventListener("click", () => this.fitToScreen(true));
    this.rootEl.querySelector("#btn-fit")!.addEventListener("click", () => this.fitToScreen(true));

    // Canvas mouse wheel zoom around cursor
    this.canvas.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        this.settleAnimations();
        const rect = this.canvas.getBoundingClientRect();
        const mx = e.clientX - rect.left;
        const my = e.clientY - rect.top;
        // Proportional to the scroll distance: smooth on trackpads, one notch ~12% on a mouse wheel.
        const unit = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1;
        const factor = Math.min(1.5, Math.max(0.66, Math.exp(-e.deltaY * unit * 0.0011)));
        const nextZoom = Math.max(0.05, Math.min(3.5, this.vp.zoom * factor));
        this.vp.x = mx - ((mx - this.vp.x) / this.vp.zoom) * nextZoom;
        this.vp.y = my - ((my - this.vp.y) / this.vp.zoom) * nextZoom;
        this.vp.zoom = nextZoom;
        this.zoomLabel.textContent = `${Math.round(this.vp.zoom * 100)}%`;
        this.draw();
      },
      { passive: false },
    );

    // Canvas pointer down / move / up (pan, select, drag relative placement, custom link)
    this.canvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const w = this.screenToWorld(e.clientX, e.clientY);
      // Hit-test what is drawn under the cursor first, then finish running animations.
      const hitN = this.nodeAt(w.x, w.y);
      const hitG = hitN ? null : this.groupAt(w.x, w.y);
      this.settleAnimations();

      if (this.linkDraftSourceId) {
        if (hitN && hitN.id !== this.linkDraftSourceId) {
          const label = window.prompt("Link label (e.g. 'publishes events to', 'tcp/5432'):", "connects to");
          if (label !== null) {
            this.pushHistory();
            this.userLinks.push({
              id: `user:${Date.now()}`,
              source: this.linkDraftSourceId,
              target: hitN.id,
              kind: "custom",
              label: label.trim() || "custom link",
            });
            this.edgeMode = "semantic";
            this.edgeSelect.value = "semantic";
            void this.persistLinks();
          }
        }
        this.linkDraftSourceId = null;
        this.updateBanner();
        this.draw();
        return;
      }

      if (hitN) {
        this.dragCandidate = {
          kind: "node",
          id: hitN.id,
          groupId: hitN.groupId,
          startClientX: e.clientX,
          startClientY: e.clientY,
          onToggle: false,
          active: false,
          targetSiblingId: null,
          curWorldX: w.x,
          curWorldY: w.y,
        };
        return;
      }

      if (hitG && w.y - hitG.y <= 32) {
        this.dragCandidate = {
          kind: "group",
          id: hitG.id,
          groupId: hitG.parentId || "",
          startClientX: e.clientX,
          startClientY: e.clientY,
          onToggle: hitGroupToggle(hitG, w.x, w.y),
          active: false,
          targetSiblingId: null,
          curWorldX: w.x,
          curWorldY: w.y,
        };
        return;
      }

      this.pressedGroupId = hitG ? hitG.id : null;
      this.isPanning = true;
      this.panStartX = e.clientX;
      this.panStartY = e.clientY;
      this.panOrigX = this.vp.x;
      this.panOrigY = this.vp.y;
      this.canvas.classList.add("dragging");
    });

    this.canvas.addEventListener("pointerleave", () => {
      this.pointerClient = null;
      if (this.hoveredNodeId !== null || this.hoveredGroupId !== null) {
        this.hoveredNodeId = null;
        this.hoveredGroupId = null;
        this.canvas.classList.remove("pointer");
        this.draw();
      }
    });

    window.addEventListener("pointermove", (e) => {
      const w = this.screenToWorld(e.clientX, e.clientY);
      this.pointerWorld = w;

      if (this.dragCandidate) {
        const dist = Math.hypot(e.clientX - this.dragCandidate.startClientX, e.clientY - this.dragCandidate.startClientY);
        if (dist > 7) this.dragCandidate.active = true;
        if (this.dragCandidate.active) {
          this.dragCandidate.curWorldX = w.x;
          this.dragCandidate.curWorldY = w.y;
          if (this.dragCandidate.kind === "node") {
            const over = this.nodeAt(w.x, w.y);
            this.dragCandidate.targetSiblingId =
              over && over.id !== this.dragCandidate.id && over.groupId === this.dragCandidate.groupId ? over.id : null;
          } else {
            const overG = this.groupAt(w.x, w.y);
            this.dragCandidate.targetSiblingId =
              overG && overG.id !== this.dragCandidate.id && overG.parentId === this.dragCandidate.groupId
                ? overG.id
                : null;
          }
          this.draw();
        }
        return;
      }

      if (this.isPanning) {
        this.vp.x = this.panOrigX + (e.clientX - this.panStartX);
        this.vp.y = this.panOrigY + (e.clientY - this.panStartY);
        this.draw();
        return;
      }

      if (this.linkDraftSourceId) {
        this.draw();
        return;
      }

      // Over the toolbar, inspector or floating controls there is nothing to hover on the canvas.
      if (e.target !== this.canvas) return;

      this.pointerClient = { x: e.clientX, y: e.clientY };
      if (this.updateHover()) this.draw();
    });

    window.addEventListener("pointerup", (e) => {
      if (this.dragCandidate) {
        const dc = this.dragCandidate;
        this.dragCandidate = null;
        if (dc.active && dc.targetSiblingId) {
          this.applyRelativeLeftOf(dc.id, dc.targetSiblingId);
          return;
        }
        if (!dc.active) {
          if (dc.kind === "node") {
            this.selectedNodeId = dc.id;
            this.selectedGroupId = null;
            this.inspectedModulePath = null;
            this.showDiagnosticsPanel = false;
          } else {
            // Click on a collapsed box or on any [+] / [−] button opens / closes the box.
            const g = this.layout.groupById.get(dc.id);
            if (g && isCollapsible(g) && (g.collapsed || dc.onToggle)) {
              this.toggleGroup(g.id);
              return;
            }
            this.selectedGroupId = dc.id;
            this.selectedNodeId = null;
            this.showDiagnosticsPanel = false;
            this.inspectedModulePath = g?.modulePath !== undefined ? g.modulePath : null;
          }
          this.renderInspector();
          this.draw();
        } else {
          this.draw();
        }
        return;
      }

      if (this.isPanning) {
        const moved = Math.hypot(e.clientX - this.panStartX, e.clientY - this.panStartY);
        this.isPanning = false;
        this.canvas.classList.remove("dragging");
        if (moved < 5) {
          // Click on empty background or group interior
          const hitG = this.pressedGroupId ? this.layout.groupById.get(this.pressedGroupId) : undefined;
          if (hitG && hitG.collapsed && isCollapsible(hitG)) {
            this.toggleGroup(hitG.id);
            return;
          }
          if (hitG) {
            this.selectedNodeId = null;
            this.selectedGroupId = hitG.id;
            this.inspectedModulePath = hitG.modulePath !== undefined ? hitG.modulePath : null;
            this.showDiagnosticsPanel = false;
          } else {
            this.selectedNodeId = null;
            this.selectedGroupId = null;
            this.inspectedModulePath = null;
            this.showDiagnosticsPanel = false;
          }
          this.renderInspector();
          this.draw();
        }
      }
    });

    // Double-click inside an open box (not on a resource) collapses it.
    this.canvas.addEventListener("dblclick", (e) => {
      if (performance.now() - this.lastToggleAt < 500) return;
      const w = this.screenToWorld(e.clientX, e.clientY);
      if (this.nodeAt(w.x, w.y)) return;
      const g = this.groupAt(w.x, w.y);
      if (g && isCollapsible(g) && !g.collapsed) this.toggleGroup(g.id);
    });

    window.addEventListener("resize", () => this.draw());
    document.addEventListener("visibilitychange", () => this.onVisibilityChange());
  }
}

function errMessage(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

async function errorText(resp: Response): Promise<string> {
  try {
    const data = (await resp.json()) as { error?: string };
    if (data && typeof data.error === "string") return `HTTP ${resp.status}: ${data.error}`;
  } catch {
    // not JSON
  }
  return `HTTP ${resp.status}`;
}
