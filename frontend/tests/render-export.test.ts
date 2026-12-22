import { describe, expect, it } from "vitest";
import { defaultSlot, variableLabel } from "../src/app";
import { ARROW_RATIO, LabelGrid, drawnEdges, edgeStyle, type EdgeFocus } from "../src/canvas/edges";
import { NodeHitIndex, clipToRect, edgeGeometry, endpointRect, mergedEdgeWidth, visibleEdges } from "../src/canvas/geometry";
import { FLOW_DASH, MAX_FLOW_EDGES } from "../src/canvas/animator";
import { hitTestNode, renderCanvas, type RenderState } from "../src/canvas/renderer";
import { getThemePalette } from "../src/canvas/theme";
import { PNG_MAX_AREA, PNG_MAX_SIDE, buildSvgString, exportSize } from "../src/export/export";
import { computeLayout } from "../src/layout/engine";
import type { YubaEdge, YubaNode } from "../src/types";

function node(id: string, modulePath = "", extra: Partial<YubaNode> = {}): YubaNode {
  return {
    id,
    label: id.split(".").pop() || id,
    mode: "managed",
    resourceType: "aws_instance",
    name: id,
    modulePath,
    provider: "aws",
    providerAlias: "",
    region: "us-east-1",
    category: "Compute",
    networkGroup: { region: "us-east-1", vpc: "v", vpcLabel: "v", tier: "Private Subnets", category: "Compute" },
    file: "main.tf",
    line: 1,
    endLine: 2,
    comment: "",
    tags: {},
    lifecycle: {},
    provisioners: [],
    dependsOn: [],
    unknownCount: false,
    attributes: {},
    sensitiveAttrs: [],
    varRefs: [],
    localRefs: [],
    ...extra,
  };
}

const edge = (source: string, target: string, kind = "value_flow", label = ""): YubaEdge => ({
  id: `${source}->${target}`,
  source,
  target,
  kind,
  label,
});

describe("edge geometry", () => {
  it("ends edges on box borders so arrowheads are not hidden under the target", () => {
    const a = { x: 0, y: 0, w: 200, h: 60 };
    const b = { x: 600, y: 0, w: 200, h: 60 };
    const g = edgeGeometry(a, b);
    expect(g.x1).toBeGreaterThanOrEqual(200);
    expect(g.x2).toBeLessThanOrEqual(600);
    const inside = (r: typeof a, x: number, y: number) => x > r.x && x < r.x + r.w && y > r.y && y < r.y + r.h;
    expect(inside(a, g.x1, g.y1)).toBe(false);
    expect(inside(b, g.x2, g.y2)).toBe(false);
    const p = clipToRect(a, 100, 500, 0);
    expect(p).toEqual({ x: 100, y: 60 });
  });
});

describe("hit index", () => {
  it("answers exactly like a linear scan", () => {
    const nodes = Array.from({ length: 300 }, (_, i) => node(`module.m${i % 7}.aws_instance.r${i}`, `module.m${i % 7}`));
    const layout = computeLayout(nodes, [], [], { groupMode: "modules" });
    const index = new NodeHitIndex(layout.nodePositions.values());
    const hidden = new Set([nodes[3].id]);
    const b = layout.bounds;
    let seed = 7;
    const rnd = () => ((seed = (seed * 16807) % 2147483647) / 2147483647);
    let hits = 0;
    for (let i = 0; i < 4000; i++) {
      const x = b.x + rnd() * b.w;
      const y = b.y + rnd() * b.h;
      const fast = hitTestNode(x, y, layout, hidden, index);
      const slow = hitTestNode(x, y, layout, hidden);
      expect(fast?.id ?? null).toBe(slow?.id ?? null);
      if (slow) hits++;
    }
    expect(hits).toBeGreaterThan(100);
  });
});

describe("collapsed groups", () => {
  it("redirects edges of hidden nodes to the outermost collapsed box", () => {
    const nodes = [
      node("module.a.module.b.aws_instance.x", "module.a.module.b"),
      node("module.a.aws_instance.y", "module.a"),
      node("aws_instance.root"),
    ];
    const layout = computeLayout(nodes, [], [], {
      groupMode: "modules",
      collapsedGroups: new Set(["mod:module.a", "mod:module.a.module.b"]),
    });
    expect(layout.nodeProxy.get("module.a.module.b.aws_instance.x")).toBe("mod:module.a");
    expect(layout.nodeProxy.get("module.a.aws_instance.y")).toBe("mod:module.a");
    expect(layout.nodeProxy.has("aws_instance.root")).toBe(false);
    expect(endpointRect("module.a.aws_instance.y", layout)).toBe(layout.groupById.get("mod:module.a"));
    expect(layout.groupById.size).toBe(layout.groups.length);
  });
});

describe("edge aggregation", () => {
  // Root: 4 visible cards; module.a holds 6 resources (one category box), module.b 5.
  const nodes = [
    node("aws_instance.x"),
    node("aws_instance.y"),
    ...Array.from({ length: 6 }, (_, i) => node(`module.a.aws_instance.a${i}`, "module.a")),
    ...Array.from({ length: 5 }, (_, i) => node(`module.b.aws_instance.b${i}`, "module.b")),
  ];
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const edges: YubaEdge[] = [
    ...Array.from({ length: 6 }, (_, i) => edge("aws_instance.x", `module.a.aws_instance.a${i}`)),
    ...Array.from({ length: 5 }, (_, i) => edge(`module.a.aws_instance.a${i}`, `module.b.aws_instance.b${i}`)),
    edge("module.a.aws_instance.a0", "module.b.aws_instance.b1", "traffic", "tcp/443"),
    edge("module.a.aws_instance.a0", "module.a.aws_instance.a1"),
    edge("aws_instance.x", "aws_instance.y"),
  ];
  const collapsed = new Set(["mod:module.a", "mod:module.b"]);

  it("merges edges per (box, box, kind) and drops edges inside one box", () => {
    const layout = computeLayout(nodes, [], edges, { groupMode: "modules", collapsedGroups: collapsed });
    const vis = visibleEdges(edges, layout, new Set(), (e) => (e.target === "module.a.aws_instance.a2" ? 1 : 0));
    const summary = vis.map((v) => `${v.sourceId}>${v.targetId}:${v.edge.kind}:${v.count}:${v.flags}`);
    expect(summary).toEqual([
      "aws_instance.x>mod:module.a:value_flow:6:1",
      "mod:module.a>mod:module.b:value_flow:5:0",
      "mod:module.a>mod:module.b:traffic:1:0",
      "aws_instance.x>aws_instance.y:value_flow:1:0",
    ]);
    // Hidden (filtered) endpoints drop their edges.
    expect(visibleEdges(edges, layout, new Set(["aws_instance.x"])).length).toBe(2);
  });

  const layout = computeLayout(nodes, [], edges, { groupMode: "modules", collapsedGroups: collapsed });
  const NO_FOCUS: EdgeFocus = { selectedNodeId: null, selectedGroupId: null, highlightedNodes: null };
  const pathCount = (svg: string) => svg.match(/<path [^>]*fill="none"/g)?.length ?? 0;

  it("keeps an unselected SVG free of badges, labels and arrowheads", () => {
    const svg = buildSvgString(layout, byId, edges, "valueFlow", new Set());
    expect(pathCount(svg)).toBe(4);
    expect(svg).not.toMatch(/marker| refs<|tcp\/443/);
  });

  it("badges only the edges of a selection or blast radius in SVG, and none with Edges = None", () => {
    const selected = { ...NO_FOCUS, selectedNodeId: "aws_instance.x", hoveredGroupId: "mod:module.b" };
    const svg = buildSvgString(layout, byId, edges, "valueFlow", new Set(), "light", selected);
    expect(pathCount(svg)).toBe(4);
    expect(svg.match(/marker-end/g)?.length).toBe(2);
    expect(svg).toContain(">6 refs<");
    expect(svg).not.toContain(">5 refs<"); // hovered, but exports ignore the pointer
    // Collapsed boxes cover the lines, labels cover the boxes.
    expect(svg.lastIndexOf('fill="none"')).toBeLessThan(svg.indexOf(">a [+ 6]<"));
    expect(svg.indexOf(">6 refs<")).toBeGreaterThan(svg.indexOf(">a [+ 6]<"));

    const blast = { ...NO_FOCUS, highlightedNodes: new Set(nodes.filter((n) => n.modulePath).map((n) => n.id)) };
    const blastSvg = buildSvgString(layout, byId, edges, "valueFlow", new Set(), "dark", blast);
    expect(blastSvg.match(/marker-end/g)?.length).toBe(2);
    expect(blastSvg).toContain(">5 refs<");
    expect(blastSvg).not.toContain(">6 refs<");
    expect(blastSvg).toContain(`fill="${getThemePalette("dark").edgeLabelBg}" fill-opacity="0.95"`);

    const none = buildSvgString(layout, byId, edges, "none", new Set(), "light", selected);
    expect(pathCount(none)).toBe(0);
    expect(none).not.toMatch(/marker|refs/);
  });

  const roles = (focus: Partial<EdgeFocus>, l = layout) =>
    drawnEdges(edges, l, new Set(), { ...NO_FOCUS, ...focus }).map((v) => v.role);

  it("lights the edges of a hovered card or collapsed group and mutes the rest", () => {
    // Order: x>a (6 refs), a>b (5 refs), a>b traffic, x>y
    expect(roles({})).toEqual(["rest", "rest", "rest", "rest"]);
    expect(roles({ hoveredNodeId: "aws_instance.y" })).toEqual(["muted", "muted", "muted", "up"]);
    expect(roles({ hoveredGroupId: "mod:module.a" })).toEqual(["up", "down", "down", "muted"]);
    // Boxes that are not on screen and open groups light nothing.
    expect(roles({ hoveredNodeId: "module.a.aws_instance.a0" })).toEqual(["rest", "rest", "rest", "rest"]);
    const open = computeLayout(nodes, [], edges, { groupMode: "modules" });
    expect(new Set(roles({ hoveredGroupId: "mod:module.a" }, open))).toEqual(new Set(["rest"]));
  });

  it("adds the hovered box to a selection without recolouring the selection's edges", () => {
    const sel = { selectedNodeId: "aws_instance.x" };
    expect(roles(sel)).toEqual(["down", "muted", "muted", "down"]);
    expect(roles({ ...sel, hoveredGroupId: "mod:module.a" })).toEqual(["down", "down", "down", "down"]);
    const lines = drawnEdges(edges, layout, new Set(), { ...NO_FOCUS, ...sel, hoveredGroupId: "mod:module.b" });
    expect(lines.map((v) => [v.picked, v.hovered])).toEqual([[true, false], [false, true], [false, true], [true, false]]);
  });

  it("lights the edges crossing the border of a selected group, open or collapsed", () => {
    expect(roles({ selectedGroupId: "mod:module.b" })).toEqual(["muted", "up", "up", "muted"]);
    expect(roles({ selectedGroupId: "mod:gone" })).toEqual(["rest", "rest", "rest", "rest"]);
    const open = computeLayout(nodes, [], edges, { groupMode: "modules" });
    const lines = drawnEdges(edges, open, new Set(), { ...NO_FOCUS, selectedGroupId: "mod:module.a" });
    for (const v of lines) {
      const [from, to] = [v.sourceId, v.targetId].map((id) => id.startsWith("module.a."));
      expect(v.role).toBe(from && to ? "rest" : to ? "up" : from ? "down" : "muted");
    }
    // A variable's reach replaces the module's own edges.
    const reach = { selectedGroupId: "mod:module.b", highlightedNodes: new Set(["aws_instance.x", "aws_instance.y"]) };
    expect(roles(reach)).toEqual(["muted", "muted", "muted", "reached"]);
  });

  it("styles ambient edges as hairlines and lit edges at full strength in both themes", () => {
    for (const theme of ["light", "dark"] as const) {
      const pal = getThemePalette(theme);
      const style = (focus: Partial<EdgeFocus>) =>
        drawnEdges(edges, layout, new Set(), { ...NO_FOCUS, ...focus }).map((v) => edgeStyle(v, pal));
      const [ref, , traffic] = style({});
      expect(ref).toMatchObject({ width: 1, arrow: 0, label: "", stroke: pal.edge.value_flow });
      expect(ref.alpha).toBeGreaterThanOrEqual(0.1);
      expect(ref.alpha).toBeLessThanOrEqual(0.14);
      expect(traffic).toMatchObject({ arrow: 0, label: "", stroke: pal.edge.traffic });
      expect(traffic.alpha).toBeGreaterThan(ref.alpha);

      const [up, down, hotTraffic, muted] = style({ hoveredGroupId: "mod:module.a" });
      expect(up).toMatchObject({ stroke: pal.upstream, label: "6 refs", width: 2.3 * mergedEdgeWidth(6) });
      expect(up.arrow).toBeCloseTo(up.width * ARROW_RATIO);
      expect(down).toMatchObject({ stroke: pal.downstream, label: "5 refs" });
      expect(hotTraffic).toMatchObject({ stroke: pal.edge.traffic, label: "tcp/443" });
      expect(muted.alpha).toBeLessThan(ref.alpha);
      expect(muted).toMatchObject({ arrow: 0, label: "" });
    }
  });

  it("keeps custom, user-drawn and diff edges above plain refs at rest", () => {
    const pal = getThemePalette("dark");
    const rest = (e: YubaEdge) =>
      edgeStyle(drawnEdges([e], layout, new Set(), NO_FOCUS)[0], pal).alpha;
    const plain = edge("aws_instance.x", "aws_instance.y");
    for (const e of [
      { ...plain, kind: "custom" },
      { ...plain, id: "user:1", kind: "routing" },
      { ...plain, diffStatus: "added" as const },
    ]) {
      expect(rest(e)).toBeGreaterThan(rest(plain));
    }
  });

  it("gives an occupied label spot to the first claim only", () => {
    const grid = new LabelGrid();
    expect(grid.claim(0, 0, 40, 16)).toBe(true);
    expect(grid.claim(30, 8, 70, 24)).toBe(false);
    expect(grid.claim(64, 0, 90, 16)).toBe(true);
  });
});

describe("SVG export", () => {
  const hostile = '</svg><script>alert(1)</script>"&';
  const nodes = [node("aws_instance.a", "", { label: hostile }), node("aws_instance.b"), node("module.c.aws_instance.d", "module.c")];
  const edges = [edge("aws_instance.a", "aws_instance.b", "traffic", hostile), edge("aws_instance.b", "module.c.aws_instance.d")];
  const byId = new Map(nodes.map((n) => [n.id, n]));

  it("draws zero edges when Edges = None", () => {
    const layout = computeLayout(nodes, [], edges, { groupMode: "modules" });
    const svg = buildSvgString(layout, byId, edges, "none", new Set());
    expect(svg).not.toContain("marker-end");
    expect(svg).not.toContain("<marker");
  });

  it("escapes labels, colours edges by kind and follows collapsed boxes", () => {
    const layout = computeLayout(nodes, [], edges, { groupMode: "modules", collapsedGroups: new Set(["mod:module.c"]) });
    const svg = buildSvgString(layout, byId, edges, "valueFlow", new Set());
    expect(svg).not.toContain("<script>");
    expect(svg).toContain("&lt;/svg&gt;");
    expect(svg.match(/<path [^>]*fill="none"/g)?.length).toBe(2);
    expect(svg).toContain('stroke="#ea580c"');
    // The hostile edge label is drawn, escaped, once its edge is lit.
    const lit = buildSvgString(layout, byId, edges, "valueFlow", new Set(), "light", {
      selectedNodeId: "aws_instance.a",
      selectedGroupId: null,
      highlightedNodes: null,
    });
    expect(lit).toContain('marker-end="url(#arr-ea580c)"');
    expect(lit).not.toContain("<script>");
  });

  it("keeps the SVG aspect ratio and PNG within browser canvas limits", () => {
    const layout = computeLayout(nodes, [], [], { groupMode: "modules" });
    const svg = buildSvgString(layout, byId, [], "valueFlow", new Set());
    const [, , vbW, vbH] = svg.match(/viewBox="([-\d.]+) ([-\d.]+) ([\d.]+) ([\d.]+)"/)!.slice(1).map(Number);
    const w = Number(svg.match(/ width="(\d+)"/)![1]);
    const h = Number(svg.match(/ height="(\d+)"/)![1]);
    expect(Math.abs(w / h - vbW / vbH)).toBeLessThan(0.01);

    const big = exportSize({ w: 60000, h: 9000 });
    expect(big.w).toBeLessThanOrEqual(PNG_MAX_SIDE);
    expect(big.w * big.h).toBeLessThanOrEqual(PNG_MAX_AREA);
    expect(exportSize({ w: 800, h: 600 }).scale).toBe(2);
  });
});

/** Canvas stand-in that records what the renderer draws. */
function recordingCanvas() {
  const calls: Array<{ name: string; args: unknown[]; shadowBlur: number }> = [];
  const colors = new Set<unknown>();
  const props: Record<string, unknown> = { globalAlpha: 1, shadowBlur: 0 };
  let dimmedCards = 0;
  const ctx = new Proxy(props, {
    get(target, key: string) {
      if (key in target) return target[key];
      return (...args: unknown[]) => {
        calls.push({ name: key, args, shadowBlur: target.shadowBlur as number });
        if (key === "restore") Object.assign(target, { shadowBlur: 0, globalAlpha: 1 });
        return key === "measureText" ? { width: String(args[0]).length * 6 } : undefined;
      };
    },
    set(target, key: string, value) {
      target[key] = value;
      if (key === "globalAlpha" && value === 0.25) dimmedCards++;
      if (key === "fillStyle" || key === "strokeStyle") colors.add(value);
      return true;
    },
  });
  const canvas = { width: 0, height: 0, getContext: () => ctx } as unknown as HTMLCanvasElement;
  const count = (name: string) => calls.filter((c) => c.name === name).length;
  /** World-space dash patterns of the drawn edge flow, recognised by their dash/gap ratio. */
  const flowPatterns = () =>
    calls
      .filter((c) => c.name === "setLineDash")
      .map((c) => c.args[0] as number[])
      .filter(([dash, gap]) => dash > 0 && Math.abs(gap / dash - FLOW_DASH[1] / FLOW_DASH[0]) < 1e-6);
  const flowDashes = () => flowPatterns().length;
  return { canvas, calls, colors, count, flowPatterns, flowDashes, dimmed: () => dimmedCards };
}

describe("canvas renderer", () => {
  const nodes = [node("aws_instance.a"), node("aws_instance.b"), node("aws_instance.c")];
  const edges = [edge("aws_instance.a", "aws_instance.b"), edge("aws_instance.b", "aws_instance.c", "traffic", "tcp/443")];
  const layout = computeLayout(nodes, [], edges, { groupMode: "modules" });
  const vp = { x: 20, y: 20, zoom: 1 };
  const size = { width: 1600, height: 1200, dpr: 1 };

  const state = (extra: Partial<RenderState> = {}): RenderState => ({
    theme: "light",
    layout,
    nodesById: new Map(nodes.map((n) => [n.id, n])),
    edges,
    edgeMode: "valueFlow",
    selectedNodeId: "aws_instance.b",
    selectedGroupId: null,
    hoveredNodeId: null,
    highlightedNodes: null,
    upstreamNodes: new Set(["aws_instance.a"]),
    downstreamNodes: new Set(["aws_instance.c"]),
    hiddenNodeIds: new Set(),
    linkDraftSourceId: null,
    pointerWorld: null,
    dragState: null,
    edgeFlowPhase: 0,
    ...extra,
  });

  it("reports animated flow only while dashes are drawn, including phase 0", () => {
    const on = recordingCanvas();
    expect(renderCanvas(on.canvas, vp, state(), size)).toBe(true);
    expect(on.flowDashes()).toBe(2);

    const cases: Array<[Partial<RenderState>, object]> = [
      [{ edgeFlowPhase: null }, {}],
      [{ selectedNodeId: null }, {}],
      [{}, { exportMode: true }],
    ];
    for (const [extra, opts] of cases) {
      const off = recordingCanvas();
      expect(renderCanvas(off.canvas, vp, state(extra), { ...size, ...opts })).toBe(false);
      expect(off.flowDashes()).toBe(0);
    }
  });

  it("animates the edges of every kind of highlight", () => {
    const none = { selectedNodeId: null };
    const cases: Array<[Partial<RenderState>, number]> = [
      [{ ...none, hoveredNodeId: "aws_instance.a" }, 1],
      [{ ...none, hoveredNodeId: "aws_instance.b" }, 2],
      [{ ...none, highlightedNodes: new Set(["aws_instance.a", "aws_instance.b"]) }, 1],
      [{ selectedNodeId: "aws_instance.a", hoveredNodeId: "aws_instance.c" }, 2],
    ];
    for (const [extra, dashes] of cases) {
      const rec = recordingCanvas();
      expect(renderCanvas(rec.canvas, vp, state(extra), size)).toBe(true);
      expect(rec.flowDashes()).toBe(dashes);
    }
  });

  it("keeps the flow at a readable on-screen size when zoomed out", () => {
    for (const zoom of [0.4, 0.2, 0.06]) {
      const rec = recordingCanvas();
      expect(renderCanvas(rec.canvas, { ...vp, zoom }, state(), size)).toBe(true);
      expect(rec.flowDashes()).toBe(2);
      for (const [dash, gap] of rec.flowPatterns()) {
        expect(dash * zoom).toBeCloseTo(FLOW_DASH[0] * 0.8, 6);
        expect(gap * zoom).toBeCloseTo(FLOW_DASH[1] * 0.8, 6);
      }
    }
  });

  it("animates highlighted edges up to the cap and none above it, selected or hovered", () => {
    expect(MAX_FLOW_EDGES).toBe(30);
    const some = (n: number) => Array.from({ length: n }, (_, i) => ({ ...edges[0], id: `e${i}` }));
    for (const extra of [{}, { selectedNodeId: null, hoveredNodeId: "aws_instance.a" }]) {
      const atCap = recordingCanvas();
      expect(renderCanvas(atCap.canvas, vp, state({ ...extra, edges: some(MAX_FLOW_EDGES) }), size)).toBe(true);
      expect(atCap.flowDashes()).toBe(MAX_FLOW_EDGES);

      const above = recordingCanvas();
      expect(renderCanvas(above.canvas, vp, state({ ...extra, edges: some(MAX_FLOW_EDGES + 1) }), size)).toBe(false);
      expect(above.flowDashes()).toBe(0);
      expect(above.count("quadraticCurveTo")).toBe(MAX_FLOW_EDGES + 1);
    }
  });

  it("draws zero edges with Edges = None despite selection, flow phase and exiting boxes, in both themes", () => {
    const pos = layout.nodePositions.get("aws_instance.a")!;
    const group = { ...layout.groups[0], id: "mod:module.gone", kind: "module" as const };
    for (const theme of ["light", "dark"] as const) {
      const rec = recordingCanvas();
      const drew = renderCanvas(
        rec.canvas,
        vp,
        state({
          theme,
          edgeMode: "none",
          edgeFlowPhase: 7,
          hoveredNodeId: "aws_instance.a",
          highlightedNodes: new Set(nodes.map((n) => n.id)),
          exitingGroups: [{ group, alpha: 0.5 }],
          exitingNodes: [{ pos, alpha: 0.5 }],
        }),
        size,
      );
      expect(drew).toBe(false);
      expect(rec.count("quadraticCurveTo")).toBe(0);
      expect(rec.flowDashes()).toBe(0);
      expect(rec.count("fillText")).toBeGreaterThan(0);
    }
  });

  it("draws labels and arrowheads only for lit edges, at any zoom", () => {
    const texts = (extra: Partial<RenderState>, zoom = 1, opts = {}) => {
      const rec = recordingCanvas();
      const still = state({ selectedNodeId: null, edgeFlowPhase: null, ...extra });
      const drewFlow = renderCanvas(rec.canvas, { ...vp, zoom }, still, { ...size, ...opts });
      expect(rec.count("quadraticCurveTo")).toBe(extra.edgeMode === "none" ? 0 : 2);
      expect(drewFlow).toBe(false);
      return rec.calls.filter((c) => c.name === "fillText").map((c) => c.args[0]);
    };
    const hover = { hoveredNodeId: "aws_instance.c" };
    expect(texts({})).not.toContain("tcp/443");
    expect(texts(hover)).toContain("tcp/443");
    expect(texts(hover, 0.3)).toContain("tcp/443");
    expect(texts({ hoveredNodeId: "aws_instance.a" })).not.toContain("tcp/443");
    expect(texts(hover, 1, { exportMode: true })).not.toContain("tcp/443");
    expect(texts({ ...hover, edgeMode: "none" })).not.toContain("tcp/443");
  });

  it("brings a dimmed box and its neighbours back while it is hovered", () => {
    const alphas = (hoveredNodeId: string | null) => {
      const rec = recordingCanvas();
      renderCanvas(rec.canvas, vp, state({ highlightedNodes: new Set(["aws_instance.a"]), hoveredNodeId }), size);
      return rec.dimmed();
    };
    expect(alphas(null)).toBe(2);
    expect(alphas("aws_instance.c")).toBe(0);
  });

  it("blurs a shadow only for the selected and hovered card", () => {
    const blurred = (extra: Partial<RenderState>) => {
      const rec = recordingCanvas();
      renderCanvas(rec.canvas, vp, state(extra), size);
      return rec.calls.some((c) => c.name === "fill" && c.shadowBlur > 0);
    };
    expect(blurred({ selectedNodeId: null })).toBe(false);
    expect(blurred({})).toBe(true);
    expect(blurred({ selectedNodeId: null, hoveredNodeId: "aws_instance.a" })).toBe(true);
  });

  it("paints with the palette of the active theme", () => {
    const light = recordingCanvas();
    const dark = recordingCanvas();
    renderCanvas(light.canvas, vp, state({ edgeFlowPhase: null }), size);
    renderCanvas(dark.canvas, vp, state({ theme: "dark", edgeFlowPhase: null }), size);
    const [pl, pd] = [getThemePalette("light"), getThemePalette("dark")];
    for (const key of ["canvasBg", "cardFill", "cardTitle", "upstream", "selected"] as const) {
      expect(light.colors.has(pl[key])).toBe(true);
      expect(dark.colors.has(pd[key])).toBe(true);
      expect(dark.colors.has(pl[key])).toBe(false);
    }
  });
});

describe("themed SVG export", () => {
  const nodes = [
    node("aws_instance.a", "", { diffStatus: "added" }),
    node("__internet__", "", { mode: "internet", category: "Edge" }),
    ...Array.from({ length: 5 }, (_, i) => node(`module.m.aws_instance.n${i}`, "module.m")),
  ];
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const edges = [edge("aws_instance.a", "module.m.aws_instance.n0"), edge("__internet__", "aws_instance.a", "traffic", "tcp/443")];
  const layout = computeLayout(nodes, [], edges, { groupMode: "modules", collapsedGroups: new Set(["mod:module.m"]) });
  const svg = (theme?: "light" | "dark", mode: "valueFlow" | "none" = "valueFlow") =>
    buildSvgString(layout, byId, edges, mode, new Set(), theme);

  it("uses the dark palette throughout, with no light surfaces left", () => {
    const dark = getThemePalette("dark");
    const out = svg("dark");
    for (const color of [
      dark.canvasBg,
      dark.groups.module.headerBg,
      dark.cardTitle,
      dark.diff.added.fill,
      dark.internetFill,
      dark.edge.traffic,
    ]) {
      expect(out).toContain(`"${color}"`);
    }
    for (const color of ["#ffffff", "#f8fafc", "#eef2ff"]) expect(out).not.toContain(color);
    expect(out).not.toMatch(/undefined|rgba|NaN/);
  });

  it("defaults to the light canvas palette", () => {
    const light = getThemePalette("light");
    const out = svg();
    expect(out).toBe(svg("light"));
    expect(out).toContain(`fill="${light.groups.module.fill}" fill-opacity="${light.groups.module.fillOpacity}"`);
    expect(out).toContain(`stroke="${light.groups.module.stroke}"`);
    expect(out).not.toMatch(/undefined|rgba|NaN/);
  });

  it("draws zero edges with Edges = None in both themes", () => {
    for (const theme of ["light", "dark"] as const) {
      const { edge: colors } = getThemePalette(theme);
      expect(svg(theme)).toContain(`stroke="${colors.traffic}" stroke-opacity`);
      expect(svg(theme, "none")).not.toMatch(/marker|tcp\/443|stroke-opacity/);
    }
  });
});

describe("app helpers", () => {
  it("formats module variables and default bands", () => {
    expect(variableLabel("region")).toBe("var.region");
    expect(variableLabel('module.app["eu"].region')).toBe('module.app["eu"].var.region');
    expect(defaultSlot("__internet__")).toBe("top");
    expect(defaultSlot("aws_instance.a")).toBe("center");
  });
});
