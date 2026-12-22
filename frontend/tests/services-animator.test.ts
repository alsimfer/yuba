import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DiagramAnimator,
  FLOW_DASH,
  FLOW_MS,
  FLOW_PERIOD,
  MAX_ANIMATED_ITEMS,
  MAX_FLOW_STEP_MS,
  easeOutCubic,
} from "../src/canvas/animator";
import { computeLayout } from "../src/layout/engine";
import {
  filterGraphByServices,
  nodeService,
  prominentServices,
  pruneHiddenFocus,
  toggleHiddenService,
} from "../src/layout/services";
import type { YubaModule, YubaNode } from "../src/types";

function makeNode(
  id: string,
  resourceType: string,
  modulePath = "",
  category = "Compute",
  provider = "aws",
  mode: YubaNode["mode"] = "managed",
): YubaNode {
  return {
    id,
    label: id.split(".").pop() || id,
    mode,
    resourceType,
    name: id,
    modulePath,
    provider,
    providerAlias: "",
    region: "us-east-1",
    category,
    networkGroup: { region: "us-east-1", vpc: "vpc-1", vpcLabel: "vpc-1", tier: "Private Subnets", category },
    file: "main.tf",
    line: 1,
    endLine: 5,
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
  };
}

function makeModule(path: string, parentPath = "", isPlaceholder = false): YubaModule {
  return {
    path,
    name: path ? path.split(".").pop() || path : "root",
    parentPath,
    source: isPlaceholder ? "terraform-aws-modules/eks/aws" : "./mod",
    sourceKind: isPlaceholder ? "remote_placeholder" : "local",
    version: "",
    ref: "",
    commit: "",
    isPlaceholder,
    error: "",
    comment: "",
    file: "",
    line: 1,
    variables: [],
    locals: [],
    outputs: [],
  };
}

describe("Top Service Pills & Graph Filtering", () => {
  it("classifies prominent AWS services consistently and ignores Internet node", () => {
    expect(nodeService(makeNode("a", "aws_s3_bucket_policy", "", "Storage"))).toEqual({
      key: "aws:s3",
      label: "S3",
    });
    expect(nodeService(makeNode("b", "aws_eks_node_group", "", "Compute"))).toEqual({
      key: "aws:eks",
      label: "EKS",
    });
    expect(nodeService(makeNode("c", "aws_ecr_repository", "", "Containers"))).toEqual({
      key: "aws:ecr",
      label: "ECR",
    });
    expect(nodeService(makeNode("d", "aws_iam_role_policy_attachment", "", "Security"))).toEqual({
      key: "aws:iam",
      label: "IAM",
    });
    expect(nodeService(makeNode("e", "aws_security_group_rule", "", "Networking"))).toEqual({
      key: "aws:vpc",
      label: "VPC",
    });
    expect(nodeService(makeNode("f", "aws_db_instance", "", "Database"))).toEqual({
      key: "aws:rds",
      label: "RDS",
    });
    expect(nodeService(makeNode("g", "aws_cloudwatch_log_group", "", "Observability"))).toEqual({
      key: "aws:cloudwatch",
      label: "CloudWatch",
    });
    expect(nodeService(makeNode("__internet__", "internet", "", "Edge", "internet", "internet"))).toBeNull();
  });

  it("separates EventBridge from CloudWatch and names common VPC, EC2 and account types", () => {
    const label = (type: string) => nodeService(makeNode("x", type))?.label;
    expect(nodeService(makeNode("x", "aws_cloudwatch_event_rule"))).toEqual({ key: "aws:events", label: "EventBridge" });
    expect(label("aws_cloudwatch_event_target")).toBe("EventBridge");
    expect(label("aws_cloudwatch_metric_alarm")).toBe("CloudWatch");
    expect(label("aws_ebs_volume")).toBe("EC2");
    expect(label("aws_volume_attachment")).toBe("EC2");
    expect(label("aws_customer_gateway")).toBe("VPC");
    expect(label("aws_vpn_connection")).toBe("VPC");
    expect(label("aws_main_route_table_association")).toBe("VPC");
    expect(label("aws_caller_identity")).toBe("AWS Account");
    expect(label("aws_availability_zones")).toBe("AWS Account");
    expect(label("aws_sesv2_email_identity")).toBe("SES");
    expect(label("aws_dlm_lifecycle_policy")).toBe("DLM");
  });

  it("extracts prominent services sorted by descending count", () => {
    const nodes = [
      makeNode("iam1", "aws_iam_role", "", "Security"),
      makeNode("iam2", "aws_iam_policy", "", "Security"),
      makeNode("iam3", "aws_iam_role_policy_attachment", "", "Security"),
      makeNode("s3_1", "aws_s3_bucket", "", "Storage"),
      makeNode("s3_2", "aws_s3_bucket_versioning", "", "Storage"),
      makeNode("eks1", "aws_eks_cluster", "", "Compute"),
    ];
    const pills = prominentServices(nodes, 2);
    expect(pills).toHaveLength(2);
    expect(pills[0]).toMatchObject({ key: "aws:iam", label: "IAM", count: 3, category: "Security" });
    expect(pills[1]).toMatchObject({ key: "aws:s3", label: "S3", count: 2, category: "Storage" });
  });

  it("removes toggled service blocks from layout and prunes empty modules", () => {
    const modules = [
      makeModule(""),
      makeModule("module.iam_only", ""),
      makeModule("module.app", ""),
      makeModule("module.remote_eks", "", true),
    ];
    const nodes = [
      makeNode("__internet__", "internet", "", "Edge", "internet", "internet"),
      makeNode("module.iam_only.aws_iam_role.r1", "aws_iam_role", "module.iam_only", "Security"),
      makeNode("module.app.aws_iam_policy.p1", "aws_iam_policy", "module.app", "Security"),
      makeNode("module.app.aws_eks_cluster.c1", "aws_eks_cluster", "module.app", "Compute"),
    ];

    // Zero-copy fast path when nothing is hidden
    const untouched = filterGraphByServices(nodes, modules, new Set());
    expect(untouched.nodes).toBe(nodes);
    expect(untouched.modules).toBe(modules);

    // Hide IAM: removes IAM nodes and prunes module.iam_only, keeps Internet, module.app, and remote placeholder
    const filtered = filterGraphByServices(nodes, modules, new Set(["aws:iam"]));
    expect(filtered.nodes.map((n) => n.id)).toEqual(["__internet__", "module.app.aws_eks_cluster.c1"]);
    expect(filtered.modules.map((m) => m.path)).toEqual(["", "module.app", "module.remote_eks"]);

    const layout = computeLayout(filtered.nodes, filtered.modules, [], { groupMode: "modules" });
    expect(layout.nodePositions.has("module.iam_only.aws_iam_role.r1")).toBe(false);
    expect(layout.nodePositions.has("module.app.aws_iam_policy.p1")).toBe(false);
    expect(layout.nodePositions.has("module.app.aws_eks_cluster.c1")).toBe(true);
    expect(layout.groupById.has("mod:module.iam_only")).toBe(false);
    expect(layout.groupById.has("mod:module.app")).toBe(true);
  });

  it("keeps the ancestors of a remote placeholder, with their labels", () => {
    const wrapper = { ...makeModule("module.wrap"), name: "wrap", source: "./modules/wrap" };
    const modules = [
      makeModule(""),
      wrapper,
      makeModule("module.wrap.module.mid", "module.wrap"),
      makeModule("module.wrap.module.mid.module.remote", "module.wrap.module.mid", true),
      makeModule("module.gone"),
    ];
    const nodes = [
      makeNode("module.wrap.aws_iam_role.r", "aws_iam_role", "module.wrap"),
      makeNode("module.gone.aws_iam_role.r", "aws_iam_role", "module.gone"),
    ];
    const filtered = filterGraphByServices(nodes, modules, new Set(["aws:iam"]));
    expect(filtered.nodes).toEqual([]);
    expect(filtered.modules.map((m) => m.path)).toEqual([
      "",
      "module.wrap",
      "module.wrap.module.mid",
      "module.wrap.module.mid.module.remote",
    ]);
    const layout = computeLayout(filtered.nodes, filtered.modules, [], { groupMode: "modules" });
    expect(layout.groupById.get("mod:module.wrap")).toMatchObject({ label: "wrap", subtitle: "./modules/wrap" });
  });

  it("solos one service among more than twelve and restores all on a second solo", () => {
    const nodes = Array.from({ length: 15 }, (_, i) => makeNode(`p${i}_thing.x`, `p${i}_thing`));
    const keys = prominentServices(nodes).map((p) => p.key);
    expect(keys).toHaveLength(15);

    const solo = toggleHiddenService(new Set([keys[14]]), keys, keys[14], true);
    expect(solo.size).toBe(14);
    expect(filterGraphByServices(nodes, [], solo).nodes.map((n) => nodeService(n)!.key)).toEqual([keys[14]]);
    expect(toggleHiddenService(solo, keys, keys[14], true).size).toBe(0);

    const before = new Set([keys[0]]);
    expect([...toggleHiddenService(before, keys, keys[1], false)]).toEqual([keys[0], keys[1]]);
    expect(toggleHiddenService(before, keys, keys[0], false).size).toBe(0);
    expect(before.size).toBe(1);
  });

  it("prunes selection, blast radius and link draft independently", () => {
    const byId = new Map(
      [
        makeNode("role", "aws_iam_role"),
        makeNode("bucket", "aws_s3_bucket"),
        makeNode("__internet__", "internet", "", "Edge", "internet", "internet"),
      ].map((n) => [n.id, n]),
    );
    const focus = { selectedNodeId: "role", blastRadiusSourceId: "bucket", linkDraftSourceId: "role" };
    expect(pruneHiddenFocus(focus, byId, new Set(["aws:iam"]))).toEqual({
      selectedNodeId: null,
      blastRadiusSourceId: "bucket",
      linkDraftSourceId: null,
    });
    expect(pruneHiddenFocus(focus, byId, new Set(["aws:s3"]))).toEqual({ ...focus, blastRadiusSourceId: null });
    expect(pruneHiddenFocus(focus, byId, new Set())).toEqual(focus);
    const pinned = { selectedNodeId: "__internet__", blastRadiusSourceId: null, linkDraftSourceId: null };
    expect(pruneHiddenFocus(pinned, byId, new Set(["aws:iam", "aws:s3"]))).toEqual(pinned);
  });
});

describe("DiagramAnimator", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("interpolates moving, entering, and exiting blocks and settles cleanly", () => {
    const modules = [makeModule(""), makeModule("module.app", "")];
    const nKeep = makeNode("module.app.aws_eks_cluster.c1", "aws_eks_cluster", "module.app", "Compute");
    const nDrop = makeNode("module.app.aws_s3_bucket.b1", "aws_s3_bucket", "module.app", "Storage");
    const nEnter = makeNode("module.app.aws_ecr_repository.r1", "aws_ecr_repository", "module.app", "Containers");

    const from = computeLayout([nDrop, nKeep], modules, [], { groupMode: "modules" });
    const to = computeLayout([nKeep, nEnter], modules, [], { groupMode: "modules" });

    const animator = new DiagramAnimator();
    animator.startLayout(from, to, 1000, 200);
    expect(animator.isLayoutAnimating()).toBe(true);

    const mid = animator.sampleLayout(to, 1100);
    expect(mid.active).toBe(true);
    expect(mid.exitingNodes.map((e) => e.pos.id)).toEqual([nDrop.id]);
    expect(mid.exitingNodes[0].alpha).toBeGreaterThan(0);
    expect(mid.exitingNodes[0].alpha).toBeLessThan(1);
    expect(mid.nodeAlpha?.get(nEnter.id)).toBeGreaterThan(0);
    expect(mid.nodeAlpha?.get(nEnter.id)).toBeLessThan(1);

    const keepFrom = from.nodePositions.get(nKeep.id)!;
    const keepTo = to.nodePositions.get(nKeep.id)!;
    const keepMid = mid.layout.nodePositions.get(nKeep.id)!;
    const expectedX = keepFrom.x + (keepTo.x - keepFrom.x) * easeOutCubic(0.5);
    expect(keepMid.x).toBeCloseTo(expectedX, 4);

    const done = animator.sampleLayout(to, 1250);
    expect(done.active).toBe(false);
    expect(done.layout).toBe(to);
    expect(done.exitingNodes).toEqual([]);
    expect(animator.isLayoutAnimating()).toBe(false);
  });

  it("clamps a frame timestamp before the start instead of producing negative alpha", () => {
    const modules = [makeModule("")];
    const a = makeNode("a", "aws_eks_cluster");
    const b = makeNode("b", "aws_s3_bucket");
    const from = computeLayout([a], modules, [], { groupMode: "modules" });
    const to = computeLayout([b], modules, [], { groupMode: "modules" });
    const animator = new DiagramAnimator();
    animator.startLayout(from, to, 1000, 200);
    const early = animator.sampleLayout(to, 990);
    expect(early.active).toBe(true);
    expect(early.nodeAlpha?.get("b")).toBe(0);
    expect(early.exitingNodes.map((e) => e.alpha)).toEqual([1]);
    expect(early.exitingNodes[0].pos.x).toBeCloseTo(from.nodePositions.get("a")!.x, 6);
  });

  it("continues from the current opacity and position when a transition is interrupted", () => {
    const modules = [makeModule("")];
    const a = makeNode("a", "aws_eks_cluster");
    const b = makeNode("b", "aws_s3_bucket");
    const onlyA = computeLayout([a], modules, [], { groupMode: "modules" });
    const onlyB = computeLayout([b], modules, [], { groupMode: "modules" });
    const back = computeLayout([a], modules, [], { groupMode: "modules" });

    const animator = new DiagramAnimator();
    animator.startLayout(onlyA, onlyB, 0, 200);
    const mid = animator.sampleLayout(onlyB, 60);
    const aAlpha = mid.exitingNodes[0].alpha;
    const bAlpha = mid.nodeAlpha!.get("b")!;
    expect(aAlpha).toBeGreaterThan(0);
    expect(aAlpha).toBeLessThan(1);

    // `a` turns around, half-visible `b` leaves again: neither may jump.
    animator.startLayout(mid.layout, back, 60, 200, mid);
    const resumed = animator.sampleLayout(back, 60);
    expect(resumed.nodeAlpha?.get("a")).toBeCloseTo(aAlpha, 6);
    expect(resumed.layout.nodePositions.get("a")!.x).toBeCloseTo(mid.exitingNodes[0].pos.x, 6);
    expect(resumed.exitingNodes.map((e) => e.pos.id)).toEqual(["b"]);
    expect(resumed.exitingNodes[0].alpha).toBeCloseTo(bAlpha, 6);

    // Something still fading out of the first transition keeps fading in the second one.
    const empty = computeLayout([], modules, [], { groupMode: "modules" });
    animator.startLayout(mid.layout, empty, 60, 200, mid);
    const fading = animator.sampleLayout(empty, 60);
    expect(fading.exitingNodes.map((e) => e.pos.id).sort()).toEqual(["a", "b"]);
    expect(fading.exitingNodes.find((e) => e.pos.id === "a")!.alpha).toBeCloseTo(aAlpha, 6);
  });

  it("keeps a toggled box anchored when layout and camera share clock and duration", () => {
    const nodes = Array.from({ length: 12 }, (_, i) => makeNode(`module.m${i % 3}.x${i}`, "aws_instance", `module.m${i % 3}`));
    const open = computeLayout(nodes, [], [], { groupMode: "modules" });
    const id = "mod:module.m1";
    const closed = computeLayout(nodes, [], [], { groupMode: "modules", collapsedGroups: new Set(["mod:module.m0", id]) });
    const before = open.groupById.get(id)!;
    const after = closed.groupById.get(id)!;
    expect(before.x !== after.x || before.y !== after.y).toBe(true);

    const vp = { x: 30, y: 20, zoom: 0.8 };
    const animator = new DiagramAnimator();
    animator.startLayout(open, closed, 0, 260);
    animator.startCamera(
      vp,
      { zoom: 0.8, x: vp.x + (before.x - after.x) * 0.8, y: vp.y + (before.y - after.y) * 0.8 },
      0,
      260,
    );
    for (const t of [0, 70, 180, 259, 300]) {
      const g = animator.sampleLayout(closed, t).layout.groupById.get(id)!;
      const cam = animator.sampleCamera({ ...vp, x: vp.x + (before.x - after.x) * 0.8, y: vp.y + (before.y - after.y) * 0.8 }, t).vp;
      expect(g.x * cam.zoom + cam.x).toBeCloseTo(before.x * vp.zoom + vp.x, 6);
      expect(g.y * cam.zoom + cam.y).toBeCloseTo(before.y * vp.zoom + vp.y, 6);
    }
  });

  it("moves the edge flow for FLOW_MS after a highlight change and wraps at the dash period", () => {
    expect(FLOW_MS).toBe(3000);
    expect(FLOW_PERIOD).toBe(FLOW_DASH[0] + FLOW_DASH[1]);
    const animator = new DiagramAnimator();
    expect(animator.sampleFlow(null, 0)).toBeNull();
    let last = animator.sampleFlow("a", 100)!;
    expect(last).toBe(0);
    for (let t = 116; t < 100 + FLOW_MS; t += 16) {
      const phase = animator.sampleFlow("a", t)!;
      expect(phase).toBeLessThan(FLOW_PERIOD);
      expect((phase - last + FLOW_PERIOD) % FLOW_PERIOD).toBeCloseTo(16 * 0.022, 6);
      last = phase;
    }
    expect(animator.sampleFlow("a", 100 + FLOW_MS)).toBeNull();
    expect(animator.sampleFlow("a", 60_000)).toBeNull();

    expect(animator.sampleFlow("b", 60_016)).not.toBeNull();
    expect(animator.sampleFlow("b", 60_016 + FLOW_MS)).toBeNull();

    // The same highlight again after none is a change, too.
    expect(animator.sampleFlow(null, 70_000)).toBeNull();
    expect(animator.sampleFlow("b", 70_016)).not.toBeNull();
  });

  it("resumes the edge flow after a pause without a jump, also for an earlier frame timestamp", () => {
    const animator = new DiagramAnimator();
    animator.sampleFlow("a", 0);
    const before = animator.sampleFlow("a", 50)!;
    animator.pauseFlow(60);
    expect(animator.resumeFlow(1e6)).toBe(true);
    const after = animator.sampleFlow("a", 1e6)!;
    expect(after - before).toBeCloseTo(MAX_FLOW_STEP_MS * 0.022, 6);
    expect(animator.sampleFlow("a", 1e6 - 5)).toBe(after);

    // 60 ms had passed before the pause; the rest of the burst follows it.
    expect(animator.sampleFlow("a", 1e6 + FLOW_MS - 61)).not.toBeNull();
    expect(animator.sampleFlow("a", 1e6 + FLOW_MS - 60)).toBeNull();
    animator.pauseFlow(2e6);
    expect(animator.resumeFlow(3e6)).toBe(false);
  });

  it("draws no edge flow with reduced motion", () => {
    vi.stubGlobal("window", { matchMedia: () => ({ matches: true }) });
    const animator = new DiagramAnimator();
    expect(animator.sampleFlow("a", 0)).toBeNull();
    expect(animator.sampleFlow("a", 16)).toBeNull();
    animator.pauseFlow(20);
    expect(animator.resumeFlow(30)).toBe(false);
  });

  it("skips layout morphing when visible counts exceed MAX_ANIMATED_ITEMS", () => {
    const modules = [makeModule("")];
    const nodes: YubaNode[] = [];
    for (let i = 0; i < MAX_ANIMATED_ITEMS + 20; i++) {
      nodes.push(makeNode(`aws_s3_bucket.b${i}`, "aws_s3_bucket", "", "Storage"));
    }
    const from = computeLayout(nodes, modules, [], { groupMode: "modules" });
    const to = computeLayout(nodes.slice(0, MAX_ANIMATED_ITEMS + 10), modules, [], { groupMode: "modules" });

    const animator = new DiagramAnimator();
    animator.startLayout(from, to, 0, 200);
    expect(animator.isLayoutAnimating()).toBe(false);
  });

  it("eases camera viewport smoothly and cancels immediately on demand", () => {
    const animator = new DiagramAnimator();
    const start = animator.startCamera({ x: 0, y: 0, zoom: 1 }, { x: 100, y: 200, zoom: 2 }, 500, 200);
    expect(start).toEqual({ x: 0, y: 0, zoom: 1 });
    expect(animator.isCameraAnimating()).toBe(true);

    const mid = animator.sampleCamera(start, 600);
    expect(mid.active).toBe(true);
    expect(mid.vp.x).toBeCloseTo(100 * easeOutCubic(0.5), 4);
    expect(mid.vp.zoom).toBeCloseTo(1 + easeOutCubic(0.5), 4);

    expect(animator.getCameraTarget()).toEqual({ x: 100, y: 200, zoom: 2 });
    animator.cancelCamera();
    expect(animator.getCameraTarget()).toBeNull();
    expect(animator.isCameraAnimating()).toBe(false);
    const afterCancel = animator.sampleCamera(mid.vp, 650);
    expect(afterCancel.active).toBe(false);
    expect(afterCancel.vp).toEqual(mid.vp);
  });
});
