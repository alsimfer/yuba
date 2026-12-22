import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { YubaApp } from "../src/app";
import { DiagramAnimator, FLOW_MS, MAX_FLOW_EDGES } from "../src/canvas/animator";
import { NodeHitIndex } from "../src/canvas/geometry";
import { computeLayout } from "../src/layout/engine";
import type { YubaEdge, YubaNode } from "../src/types";

const node = (id: string, modulePath = ""): YubaNode => ({
  id,
  label: id,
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
  varRefs: ["root:size"],
  localRefs: [],
});

const GROUP = "mod:module.m";
const nodes = [node("a"), node("b", "module.m"), node("alone")];
const edge = (i: number): YubaEdge => ({ id: `e${i}`, source: "a", target: "b", kind: "value_flow", label: "" });

/** The app's real paint loop on a stub canvas, without the DOM the constructor builds. */
function loopApp(edges: YubaEdge[] = [edge(0)], collapsed: string[] = []) {
  const layout = computeLayout(nodes, [], edges, { groupMode: "modules", collapsedGroups: new Set(collapsed) });
  const ctx = new Proxy({} as Record<string, unknown>, {
    get: (target, key: string) => (key in target ? target[key] : () => (key === "measureText" ? { width: 10 } : undefined)),
  });
  const app = Object.create(YubaApp.prototype);
  Object.assign(app, {
    payload: { nodes, edges: { valueFlow: edges, ordering: [], semantic: [] } },
    nodesById: new Map(nodes.map((n) => [n.id, n])),
    animator: new DiagramAnimator(),
    layout,
    hitIndex: new NodeHitIndex(layout.nodePositions.values()),
    vp: { x: 20, y: 20, zoom: 1 },
    theme: "light",
    edgeMode: "valueFlow",
    selectedNodeId: null,
    selectedGroupId: null,
    blastRadiusSourceId: null,
    activeVariableKey: null,
    hoveredNodeId: null,
    hoveredGroupId: null,
    hiddenCache: new Set(),
    drawQueued: false,
    zoomLabel: { textContent: "" },
    canvas: { width: 0, height: 0, clientWidth: 1600, clientHeight: 1200, getContext: () => ctx },
  });
  return app;
}

/** One burst at 16 ms per frame, including the last frame, which paints the edges without dashes. */
const BURST_FRAMES = Math.ceil(FLOW_MS / 16) + 1;

describe("edge-flow frame loop", () => {
  let queue: FrameRequestCallback[] = [];
  let now = 0;
  let reducedMotion = false;
  const doc = { hidden: false };

  /** Run at most `max` animation frames; returns how many the app asked for. */
  const run = (max: number): number => {
    let frames = 0;
    while (queue.length > 0 && frames < max) {
      const callbacks = queue;
      queue = [];
      now += 16;
      for (const cb of callbacks) cb(now);
      frames++;
    }
    return frames;
  };

  beforeEach(() => {
    queue = [];
    now = 0;
    reducedMotion = false;
    doc.hidden = false;
    vi.stubGlobal("document", doc);
    vi.stubGlobal("performance", { now: () => now });
    vi.stubGlobal("window", {
      devicePixelRatio: 1,
      matchMedia: () => ({ matches: reducedMotion }),
      requestAnimationFrame: (cb: FrameRequestCallback) => queue.push(cb),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ["selected node", { selectedNodeId: "a" }],
    ["blast radius", { blastRadiusSourceId: "a" }],
    ["variable", { activeVariableKey: "root:size" }],
    ["hovered node", { hoveredNodeId: "b" }],
    ["selected group", { selectedGroupId: GROUP }],
    ["hovered collapsed group", { hoveredGroupId: GROUP }, [GROUP]],
  ])("runs for FLOW_MS for a %s, then rests, and stops early once it is cleared", (_, focus, collapsed: string[] = []) => {
    const app = loopApp(undefined, collapsed);
    Object.assign(app, focus);
    app.draw();
    expect(run(1000)).toBe(BURST_FRAMES);

    // A repaint of the same highlight (pan, zoom) does not start it again.
    app.draw();
    expect(run(1000)).toBe(1);

    const clear = () => {
      for (const key of Object.keys(focus)) app[key] = null;
      app.draw();
    };
    clear();
    expect(run(1000)).toBe(1);

    Object.assign(app, focus);
    app.draw();
    expect(run(10)).toBe(10);
    clear();
    expect(run(1000)).toBe(1);
  });

  it("starts again when the highlight changes, but not when the pointer crosses an open group", () => {
    const app = loopApp();
    app.selectedNodeId = "a";
    app.draw();
    run(100);

    app.hoveredNodeId = "b";
    app.draw();
    expect(run(1000)).toBe(BURST_FRAMES);

    app.hoveredNodeId = null;
    app.draw();
    run(1000);
    app.hoveredGroupId = GROUP;
    app.draw();
    expect(run(1000)).toBe(1);
  });

  it("paints once and rests when no edge is lit", () => {
    const cases: Array<[object, YubaEdge[]?]> = [
      [{}],
      [{ selectedNodeId: "alone" }],
      [{ hoveredGroupId: GROUP }], // an open group lights nothing on hover
      [{ selectedNodeId: "a", hoveredNodeId: "b", edgeMode: "none" }],
      [{ selectedNodeId: "a" }, Array.from({ length: MAX_FLOW_EDGES + 1 }, (_, i) => edge(i))],
    ];
    for (const [focus, edges] of cases) {
      const app = loopApp(edges);
      Object.assign(app, focus);
      app.draw();
      expect(run(100)).toBe(1);
    }
  });

  it("paints once and rests with reduced motion", () => {
    reducedMotion = true;
    const app = loopApp();
    app.selectedNodeId = "a";
    app.draw();
    expect(run(100)).toBe(1);
  });

  it("rests in a hidden tab and resumes when it is visible again", () => {
    const app = loopApp();
    app.selectedNodeId = "a";
    app.draw();
    run(10);

    now += 5;
    doc.hidden = true;
    app.onVisibilityChange();
    expect(run(100)).toBe(1);

    now += 60_000;
    doc.hidden = false;
    app.onVisibilityChange();
    expect(run(1000)).toBe(BURST_FRAMES - 10);

    // After the burst, coming back to the tab schedules nothing.
    doc.hidden = true;
    app.onVisibilityChange();
    now += 60_000;
    doc.hidden = false;
    app.onVisibilityChange();
    expect(run(100)).toBe(0);
  });
});
