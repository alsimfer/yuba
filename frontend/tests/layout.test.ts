import { describe, expect, it } from "vitest";
import { computeLayout, defaultCollapsedGroups } from "../src/layout/engine";
import type { YubaEdge, YubaModule, YubaNode } from "../src/types";

function makeNode(
  id: string,
  modulePath = "",
  vpc = "vpc-1",
  tier = "Private Subnets",
  category = "Compute",
  resourceType = "aws_instance",
): YubaNode {
  return {
    id,
    label: id.split(".").pop() || id,
    mode: "managed",
    resourceType,
    name: id,
    modulePath,
    provider: "aws",
    providerAlias: "",
    region: "us-east-1",
    category,
    networkGroup: { region: "us-east-1", vpc, vpcLabel: vpc, tier, category },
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

function rectsOverlap(
  a: { x: number; y: number; w: number; h: number },
  b: { x: number; y: number; w: number; h: number },
): boolean {
  return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
}

describe("Yuba O(N) Layout Engine", () => {
  it("lays out nodes in Modules view with zero overlaps", () => {
    const modules: YubaModule[] = [
      { path: "", name: "root", parentPath: "", source: ".", sourceKind: "local", version: "", ref: "", commit: "", isPlaceholder: false, error: "", comment: "", file: "", line: 1, variables: [], locals: [], outputs: [] },
      { path: "module.net", name: "net", parentPath: "", source: "./net", sourceKind: "local", version: "", ref: "", commit: "", isPlaceholder: false, error: "", comment: "", file: "", line: 1, variables: [], locals: [], outputs: [] },
      { path: "module.app", name: "app", parentPath: "", source: "./app", sourceKind: "local", version: "", ref: "", commit: "", isPlaceholder: false, error: "", comment: "", file: "", line: 1, variables: [], locals: [], outputs: [] },
      { path: "module.remote_box", name: "remote_box", parentPath: "", source: "terraform-aws-modules/vpc/aws", sourceKind: "remote_placeholder", version: "5.0.0", ref: "", commit: "", isPlaceholder: true, error: "", comment: "", file: "", line: 1, variables: [], locals: [], outputs: [] },
    ];
    const nodes: YubaNode[] = [];
    for (let i = 0; i < 12; i++) nodes.push(makeNode(`module.net.aws_subnet.s${i}`, "module.net"));
    for (let i = 0; i < 10; i++) nodes.push(makeNode(`module.app.aws_instance.a${i}`, "module.app"));
    const edges: YubaEdge[] = [
      { id: "e1", source: "module.net.aws_subnet.s0", target: "module.app.aws_instance.a0", kind: "value_flow", label: "subnet_id" },
    ];

    const res = computeLayout(nodes, modules, edges, { groupMode: "modules" });
    expect(res.nodePositions.size).toBe(22);
    expect(res.groups.some((g) => g.kind === "placeholder")).toBe(true);

    const arr = Array.from(res.nodePositions.values());
    for (let i = 0; i < arr.length; i++) {
      for (let j = i + 1; j < arr.length; j++) {
        expect(rectsOverlap(arr[i], arr[j])).toBe(false);
      }
    }
  });

  it("respects top/center/bottom placement slots and relative leftOf constraints", () => {
    const nodes = [makeNode("a"), makeNode("b"), makeNode("c"), makeNode("d")];
    const res = computeLayout(nodes, [], [], {
      groupMode: "modules",
      layoutConfig: {
        version: "1",
        constraints: {
          d: { slot: "top" },
          a: { slot: "bottom" },
          c: { slot: "center", leftOf: "b" },
        },
        pins: {},
      },
    });
    const pa = res.nodePositions.get("a")!;
    const pb = res.nodePositions.get("b")!;
    const pc = res.nodePositions.get("c")!;
    const pd = res.nodePositions.get("d")!;
    expect(pd.y).toBeLessThan(pc.y);
    expect(pc.y).toBeLessThan(pa.y);
    expect(pc.x).toBeLessThan(pb.x);
  });

  it("lays out Network view with Region -> VPC -> Tier -> Category hierarchy", () => {
    const nodes = [
      makeNode("n1", "", "vpc-a", "Public Subnets", "Networking"),
      makeNode("n2", "", "vpc-a", "Private Subnets", "Compute"),
      makeNode("n3", "", "vpc-a", "Data Subnets", "Databases"),
    ];
    const res = computeLayout(nodes, [], [], { groupMode: "network" });
    expect(res.nodePositions.size).toBe(3);
    expect(res.groups.some((g) => g.kind === "region")).toBe(true);
    expect(res.groups.some((g) => g.kind === "vpc")).toBe(true);
    expect(res.groups.some((g) => g.kind === "tier")).toBe(true);
    expect(res.groups.some((g) => g.kind === "category")).toBe(true);
  });

  it("hides descendant nodes cleanly when a group is collapsed", () => {
    const nodes = [makeNode("module.net.a", "module.net"), makeNode("module.net.b", "module.net")];
    const res = computeLayout(nodes, [], [], {
      groupMode: "modules",
      collapsedGroups: new Set(["mod:module.net"]),
    });
    expect(res.nodePositions.size).toBe(0);
    const modGroup = res.groups.find((g) => g.id === "mod:module.net")!;
    expect(modGroup.collapsed).toBe(true);
    expect(modGroup.nodeCount).toBe(2);
  });
});

function mod(path: string, isPlaceholder = false): YubaModule {
  return {
    path,
    name: path.split(".").pop() || "root",
    parentPath: "",
    source: isPlaceholder ? "terraform-aws-modules/eks/aws" : ".",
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

/** Root: 20 ECR repos + 15 repo policies + 1 bucket (Storage), 5 IAM roles, Internet; one small module. */
function realisticRepo(): { nodes: YubaNode[]; modules: YubaModule[] } {
  const nodes: YubaNode[] = [];
  for (let i = 0; i < 20; i++) nodes.push(makeNode(`aws_ecr_repository.r${i}`, "", "v", "t", "Storage", "aws_ecr_repository"));
  for (let i = 0; i < 15; i++)
    nodes.push(makeNode(`aws_ecr_repository_policy.p${i}`, "", "v", "t", "Storage", "aws_ecr_repository_policy"));
  nodes.push(makeNode("aws_s3_bucket.logs", "", "v", "t", "Storage", "aws_s3_bucket"));
  for (let i = 0; i < 5; i++) nodes.push(makeNode(`aws_iam_role.r${i}`, "", "v", "t", "Identity & IAM", "aws_iam_role"));
  nodes.push({ ...makeNode("__internet__"), mode: "internet", resourceType: "internet" });
  nodes.push(makeNode("module.small.aws_instance.a", "module.small"));
  nodes.push(makeNode("module.small.aws_instance.b", "module.small"));
  return { nodes, modules: [mod(""), mod("module.small"), mod("module.eks", true)] };
}

describe("grouping and default collapse", () => {
  it("groups module resources by category and large mixed categories by resource type", () => {
    const { nodes, modules } = realisticRepo();
    const res = computeLayout(nodes, modules, [], { groupMode: "modules" });
    const byId = res.groupById;
    const storage = byId.get("mod:|cat:Storage")!;
    expect(storage.kind).toBe("category");
    expect(storage.nodeCount).toBe(36);
    expect(storage.category).toBe("Storage");
    expect(byId.get("mod:|cat:Storage|type:aws_ecr_repository")!.nodeCount).toBe(20);
    expect(byId.get("mod:|cat:Storage|type:aws_ecr_repository_policy")!.kind).toBe("type");
    // A single bucket stays a loose card inside Storage instead of a one-item box.
    expect(byId.has("mod:|cat:Storage|type:aws_s3_bucket")).toBe(false);
    expect(res.nodePositions.get("aws_s3_bucket.logs")!.groupId).toBe("mod:|cat:Storage");
    // Small categories are not split; tiny modules stay flat; Internet stays a loose root card.
    expect(byId.get("mod:|cat:Identity & IAM")!.nodeCount).toBe(5);
    expect(res.groups.some((g) => g.parentId === "mod:|cat:Identity & IAM")).toBe(false);
    expect(res.groups.some((g) => g.parentId === "mod:module.small")).toBe(false);
    expect(res.nodePositions.get("__internet__")!.groupId).toBe("mod:");
    // Categories come largest first, before child modules.
    const rootChildren = res.groups.filter((g) => g.parentId === "mod:").map((g) => g.id);
    expect(rootChildren.slice(0, 2)).toEqual(["mod:|cat:Storage", "mod:|cat:Identity & IAM"]);
    expect(res.nodePositions.size).toBe(nodes.length);
  });

  it("splits large mixed categories by resource type in the Network view", () => {
    const nodes: YubaNode[] = [];
    for (let i = 0; i < 10; i++) nodes.push(makeNode(`aws_s3_bucket.b${i}`, "", "v", "Data Subnets", "Storage", "aws_s3_bucket"));
    for (let i = 0; i < 5; i++) nodes.push(makeNode(`aws_ecr_repository.r${i}`, "", "v", "Data Subnets", "Storage", "aws_ecr_repository"));
    const res = computeLayout(nodes, [], [], { groupMode: "network" });
    const cat = res.groups.find((g) => g.kind === "category")!;
    const types = res.groups.filter((g) => g.kind === "type");
    expect(types.map((g) => g.parentId)).toEqual([cat.id, cat.id]);
    expect(types.map((g) => g.nodeCount)).toEqual([10, 5]);
  });

  it("collapses modules, categories and types in Modules view, keeping the root and empty placeholders open", () => {
    const { nodes, modules } = realisticRepo();
    const collapsed = defaultCollapsedGroups(nodes, modules, "modules");
    expect(collapsed.has("mod:")).toBe(false);
    expect(collapsed.has("mod:module.eks")).toBe(false);
    expect(collapsed.has("mod:module.small")).toBe(true);
    expect(collapsed.has("mod:|cat:Storage")).toBe(true);
    expect(collapsed.has("mod:|cat:Storage|type:aws_ecr_repository")).toBe(true);

    const res = computeLayout(nodes, modules, [], { groupMode: "modules", collapsedGroups: collapsed });
    // Only the Internet card is visible; everything else sits in a handful of boxes.
    expect(Array.from(res.nodePositions.keys())).toEqual(["__internet__"]);
    expect(res.groups.filter((g) => g.parentId === "mod:").length).toBe(4);
    expect(res.groups.every((g) => g.parentId === null || g.parentId === "mod:")).toBe(true);
    expect(res.nodeProxy.get("aws_ecr_repository.r3")).toBe("mod:|cat:Storage");
  });

  it("collapses categories but keeps region, VPC and tier open in Network view", () => {
    const { nodes, modules } = realisticRepo();
    const collapsed = defaultCollapsedGroups(nodes, modules, "network");
    const res = computeLayout(nodes, modules, [], { groupMode: "network", collapsedGroups: collapsed });
    const kinds = new Set(res.groups.map((g) => g.kind));
    expect(kinds.has("region") && kinds.has("vpc") && kinds.has("tier") && kinds.has("category")).toBe(true);
    expect(kinds.has("type")).toBe(false);
    expect(res.groups.filter((g) => g.kind === "category").every((g) => g.collapsed)).toBe(true);
    expect(res.groups.filter((g) => g.kind !== "category").every((g) => !g.collapsed)).toBe(true);
  });

  it("keeps boxes around a single resource open", () => {
    const nodes = Array.from({ length: 30 }, (_, i) => makeNode(`aws_instance.i${i}`));
    nodes.push(makeNode("aws_cloudwatch_log_group.lone", "", "vpc-1", "Private Subnets", "Observability"));
    const collapsed = defaultCollapsedGroups(nodes, [], "network");
    const ids = Array.from(collapsed);
    expect(ids.length).toBe(1);
    expect(ids[0].endsWith("|cat:Compute")).toBe(true);
  });

  it("opens small diagrams fully expanded unless asked to collapse", () => {
    const nodes = [makeNode("a"), makeNode("b"), makeNode("c"), makeNode("d")];
    expect(defaultCollapsedGroups(nodes, [], "modules").size).toBe(0);
    expect(Array.from(defaultCollapsedGroups(nodes, [], "modules", 0))).toEqual(["mod:|cat:Compute"]);
  });
});
