import type {
  GroupMode,
  LayoutConfig,
  LayoutGroup,
  LayoutNodePos,
  LayoutResult,
  PlacementConstraint,
  PlacementSlot,
  YubaEdge,
  YubaModule,
  YubaNode,
} from "../types";

export const NODE_W = 216;
export const NODE_H = 62;
export const NODE_GAP_X = 20;
export const NODE_GAP_Y = 16;
export const GROUP_PAD_X = 18;
export const GROUP_PAD_TOP = 38;
export const GROUP_PAD_BOTTOM = 18;
export const GROUP_GAP_X = 28;
export const GROUP_GAP_Y = 26;
export const COLLAPSED_W = 240;
export const COLLAPSED_H = 64;
/** A module with at least this many direct resources gets one sub-box per category. */
export const CATEGORY_GROUP_MIN_NODES = 4;
/** A category box with more resources than this (of several types) gets one sub-box per resource type. */
export const TYPE_SPLIT_MAX_FLAT = 12;
/** Diagrams smaller than this open fully expanded. */
export const DEFAULT_COLLAPSE_MIN_NODES = 25;

interface InternalGroup {
  id: string;
  label: string;
  subtitle: string;
  kind: LayoutGroup["kind"];
  parentId: string | null;
  depth: number;
  modulePath?: string;
  category?: string;
  collapsed: boolean;
  childGroupIds: string[];
  nodeIds: string[];
  // Computed relative to parent during bottom-up pass, then shifted top-down
  relX: number;
  relY: number;
  x: number;
  y: number;
  w: number;
  h: number;
  totalNodes: number;
  // Relative node offsets inside this group
  nodeRelPos: Array<{ id: string; rx: number; ry: number }>;
}

const TIER_ORDER: Record<string, number> = {
  External: 0,
  "VPC Core": 1,
  "Public Subnets": 2,
  "Private Subnets": 3,
  "Data Subnets": 4,
  "Transit Subnets": 5,
  "Account / Regional": 9,
};

function tierRank(tier: string): number {
  const exact = TIER_ORDER[tier];
  if (exact !== undefined) return exact;
  if (tier.startsWith("Other ")) return 7;
  return 6;
}

/**
 * Apply explicit `leftOf` relative constraints in strictly O(K) time using a
 * doubly-linked index list over the item array (zero quadratic splices).
 */
function applyRelativeOrder(
  ids: string[],
  constraints: Record<string, PlacementConstraint>,
): string[] {
  const n = ids.length;
  if (n <= 1) return ids;

  let hasAny = false;
  for (let i = 0; i < n; i++) {
    const c = constraints[ids[i]];
    if (c && c.leftOf) {
      hasAny = true;
      break;
    }
  }
  if (!hasAny) return ids;

  const idxOf = new Map<string, number>();
  const prev = new Int32Array(n);
  const next = new Int32Array(n);
  for (let i = 0; i < n; i++) {
    idxOf.set(ids[i], i);
    prev[i] = i - 1;
    next[i] = i + 1 < n ? i + 1 : -1;
  }
  let head = 0;

  for (let i = 0; i < n; i++) {
    const c = constraints[ids[i]];
    if (!c || !c.leftOf) continue;
    const t = idxOf.get(c.leftOf);
    if (t === undefined || t === i) continue;
    // Already immediately left of target?
    if (next[i] === t) continue;

    // Unlink i
    const pi = prev[i];
    const ni = next[i];
    if (pi !== -1) next[pi] = ni;
    else head = ni;
    if (ni !== -1) prev[ni] = pi;

    // Insert i immediately before t
    const pt = prev[t];
    prev[i] = pt;
    next[i] = t;
    if (pt !== -1) next[pt] = i;
    else head = i;
    prev[t] = i;
  }

  const out: string[] = new Array(n);
  let cur = head;
  let k = 0;
  while (cur !== -1 && k < n) {
    out[k++] = ids[cur];
    cur = next[cur];
  }
  return k === n ? out : ids;
}

/**
 * Partition item IDs into top / center / bottom bands in O(K) time.
 */
function partitionSlots(
  ids: string[],
  constraints: Record<string, PlacementConstraint>,
  defaultSlotFn?: (id: string) => PlacementSlot,
): { top: string[]; center: string[]; bottom: string[] } {
  const top: string[] = [];
  const center: string[] = [];
  const bottom: string[] = [];
  for (let i = 0; i < ids.length; i++) {
    const id = ids[i];
    const slot = constraints[id]?.slot ?? (defaultSlotFn ? defaultSlotFn(id) : "center");
    if (slot === "top") top.push(id);
    else if (slot === "bottom") bottom.push(id);
    else center.push(id);
  }
  return {
    top: applyRelativeOrder(top, constraints),
    center: applyRelativeOrder(center, constraints),
    bottom: applyRelativeOrder(bottom, constraints),
  };
}

/**
 * Compute lightweight topological ranks in O(N + E) via bounded Kahn's algorithm.
 * Cycles are broken cleanly in O(1) amortized; returns Int32Array indexed by node order.
 */
function computeFlowRanks(nodes: YubaNode[], edges: YubaEdge[]): Int32Array {
  const n = nodes.length;
  const rank = new Int32Array(n);
  if (n === 0 || edges.length === 0) return rank;

  const idToIdx = new Map<string, number>();
  for (let i = 0; i < n; i++) idToIdx.set(nodes[i].id, i);

  // CSR adjacency list (typed arrays -> minimal GC even at 100k nodes)
  const outDeg = new Int32Array(n);
  const inDeg = new Int32Array(n);
  const srcIdx = new Int32Array(edges.length);
  const dstIdx = new Int32Array(edges.length);
  let validEdges = 0;

  for (let i = 0; i < edges.length; i++) {
    const e = edges[i];
    const s = idToIdx.get(e.source);
    const t = idToIdx.get(e.target);
    if (s !== undefined && t !== undefined && s !== t) {
      srcIdx[validEdges] = s;
      dstIdx[validEdges] = t;
      outDeg[s]++;
      inDeg[t]++;
      validEdges++;
    }
  }

  const head = new Int32Array(n + 1);
  for (let i = 0; i < n; i++) head[i + 1] = head[i] + outDeg[i];
  const cursor = head.slice(0, n);
  const adj = new Int32Array(validEdges);
  for (let i = 0; i < validEdges; i++) {
    const s = srcIdx[i];
    adj[cursor[s]++] = dstIdx[i];
  }

  const queue = new Int32Array(n);
  let qh = 0;
  let qt = 0;
  for (let i = 0; i < n; i++) {
    if (inDeg[i] === 0) queue[qt++] = i;
  }

  while (qh < qt) {
    const u = queue[qh++];
    const nextRank = rank[u] + 1;
    const start = head[u];
    const end = head[u + 1];
    for (let p = start; p < end; p++) {
      const v = adj[p];
      if (nextRank > rank[v]) rank[v] = nextRank;
      if (--inDeg[v] === 0) queue[qt++] = v;
    }
  }
  return rank;
}

/**
 * Bucket-sort node indices by rank inside a group in strictly O(K) time (counting sort on bounded buckets).
 */
function orderNodesByRank(
  nodeIds: string[],
  idToIdx: Map<string, number>,
  ranks: Int32Array,
): string[] {
  const k = nodeIds.length;
  if (k <= 1) return nodeIds;
  let minR = 0x7fffffff;
  let maxR = -1;
  for (let i = 0; i < k; i++) {
    const r = ranks[idToIdx.get(nodeIds[i]) ?? 0];
    if (r < minR) minR = r;
    if (r > maxR) maxR = r;
  }
  const span = maxR - minR + 1;
  if (span <= 1) return nodeIds;

  // Cap bucket count at 64 so even a 100k-deep chain stays strictly O(K) with tiny memory!
  const bucketCount = span <= 64 ? span : 64;
  const counts = new Int32Array(bucketCount);
  const bOf = new Int32Array(k);
  const scale = bucketCount / span;
  for (let i = 0; i < k; i++) {
    const r = ranks[idToIdx.get(nodeIds[i]) ?? 0] - minR;
    const b = span <= 64 ? r : Math.min(bucketCount - 1, Math.floor(r * scale));
    bOf[i] = b;
    counts[b]++;
  }
  const offsets = new Int32Array(bucketCount);
  for (let b = 1; b < bucketCount; b++) offsets[b] = offsets[b - 1] + counts[b - 1];
  const out: string[] = new Array(k);
  for (let i = 0; i < k; i++) {
    out[offsets[bOf[i]]++] = nodeIds[i];
  }
  return out;
}

function newGroup(
  id: string,
  label: string,
  subtitle: string,
  kind: LayoutGroup["kind"],
  parent: InternalGroup,
  collapsedGroups: Set<string>,
): InternalGroup {
  return {
    id,
    label,
    subtitle,
    kind,
    parentId: parent.id,
    depth: parent.depth + 1,
    collapsed: collapsedGroups.has(id),
    childGroupIds: [],
    nodeIds: [],
    relX: 0,
    relY: 0,
    x: 0,
    y: 0,
    w: 0,
    h: 0,
    totalNodes: 0,
    nodeRelPos: [],
  };
}

function typeKey(n: YubaNode): string {
  return n.mode === "data" ? `data.${n.resourceType}` : n.resourceType;
}

/** Bucket keys, largest bucket first (ties by name). K is the number of distinct categories or types. */
function keysBySize(buckets: Map<string, YubaNode[]>): string[] {
  return Array.from(buckets.keys()).sort((a, b) => {
    const d = buckets.get(b)!.length - buckets.get(a)!.length;
    return d !== 0 ? d : a < b ? -1 : a > b ? 1 : 0;
  });
}

/**
 * Fill a category box with its resources. Large boxes of mixed types get one sub-box per resource type
 * (types with a single resource stay loose cards). O(members).
 */
function fillCategory(
  cat: InternalGroup,
  members: YubaNode[],
  groups: Map<string, InternalGroup>,
  collapsedGroups: Set<string>,
): void {
  let byType: Map<string, YubaNode[]> | null = null;
  if (members.length > TYPE_SPLIT_MAX_FLAT) {
    byType = new Map();
    for (let i = 0; i < members.length; i++) {
      const k = typeKey(members[i]);
      const list = byType.get(k);
      if (list) list.push(members[i]);
      else byType.set(k, [members[i]]);
    }
  }
  if (!byType || byType.size < 2) {
    for (let i = 0; i < members.length; i++) cat.nodeIds.push(members[i].id);
    return;
  }
  const keys = keysBySize(byType);
  for (let k = 0; k < keys.length; k++) {
    const list = byType.get(keys[k])!;
    if (list.length < 2) {
      cat.nodeIds.push(list[0].id);
      continue;
    }
    const tg = newGroup(`${cat.id}|type:${keys[k]}`, keys[k], "", "type", cat, collapsedGroups);
    tg.category = cat.category;
    for (let i = 0; i < list.length; i++) tg.nodeIds.push(list[i].id);
    groups.set(tg.id, tg);
    cat.childGroupIds.push(tg.id);
  }
}

/**
 * Split a module's direct resources into category boxes (largest first, before child modules).
 * Internet stays a loose card; modules with fewer than CATEGORY_GROUP_MIN_NODES resources stay flat.
 */
function groupModuleByCategory(
  mod: InternalGroup,
  members: YubaNode[],
  groups: Map<string, InternalGroup>,
  collapsedGroups: Set<string>,
): void {
  const byCat = new Map<string, YubaNode[]>();
  let grouped = 0;
  for (let i = 0; i < members.length; i++) {
    const n = members[i];
    if (n.mode === "internet") {
      mod.nodeIds.push(n.id);
      continue;
    }
    grouped++;
    const c = n.category || "Other";
    const list = byCat.get(c);
    if (list) list.push(n);
    else byCat.set(c, [n]);
  }
  if (grouped < CATEGORY_GROUP_MIN_NODES) {
    for (const list of byCat.values()) for (let i = 0; i < list.length; i++) mod.nodeIds.push(list[i].id);
    return;
  }
  const childModules = mod.childGroupIds;
  mod.childGroupIds = [];
  const keys = keysBySize(byCat);
  for (let k = 0; k < keys.length; k++) {
    const cg = newGroup(`${mod.id}|cat:${keys[k]}`, keys[k], "", "category", mod, collapsedGroups);
    cg.category = keys[k];
    groups.set(cg.id, cg);
    mod.childGroupIds.push(cg.id);
    fillCategory(cg, byCat.get(keys[k])!, groups, collapsedGroups);
  }
  for (let i = 0; i < childModules.length; i++) mod.childGroupIds.push(childModules[i]);
}

function buildModuleTree(
  nodes: YubaNode[],
  modules: YubaModule[],
  collapsedGroups: Set<string>,
): { rootId: string; groups: Map<string, InternalGroup> } {
  const groups = new Map<string, InternalGroup>();
  const rootId = "mod:";
  groups.set(rootId, {
    id: rootId,
    label: "Root Module",
    subtitle: "",
    kind: "root",
    parentId: null,
    depth: 0,
    modulePath: "",
    collapsed: false,
    childGroupIds: [],
    nodeIds: [],
    relX: 0,
    relY: 0,
    x: 0,
    y: 0,
    w: 0,
    h: 0,
    totalNodes: 0,
    nodeRelPos: [],
  });

  const ensureModGroup = (mpath: string, mod?: YubaModule): InternalGroup => {
    const gid = `mod:${mpath}`;
    const existing = groups.get(gid);
    if (existing) return existing;

    const parentPath = mod ? mod.parentPath : inferParentModulePath(mpath);
    const parent = parentPath === "" && mpath === "" ? null : ensureModGroup(parentPath);
    const label = mod ? mod.name : mpath.split(".").pop() || mpath;
    let subtitle = "";
    if (mod) {
      if (mod.isPlaceholder) {
        subtitle = `Remote (${mod.source}${mod.ref ? ` @ ${mod.ref}` : ""}) — run with --fetch`;
      } else if (mod.version) {
        subtitle = `${mod.source} (${mod.version})`;
      } else if (mod.commit) {
        subtitle = `${mod.source} @ ${mod.commit}`;
      } else if (mod.source && mod.source !== ".") {
        subtitle = mod.source;
      }
    }

    const g: InternalGroup = {
      id: gid,
      label: mpath === "" ? "Root Module" : label,
      subtitle,
      kind: mod?.isPlaceholder ? "placeholder" : mpath === "" ? "root" : "module",
      parentId: parent ? parent.id : null,
      depth: parent ? parent.depth + 1 : 0,
      modulePath: mpath,
      collapsed: collapsedGroups.has(gid),
      childGroupIds: [],
      nodeIds: [],
      relX: 0,
      relY: 0,
      x: 0,
      y: 0,
      w: 0,
      h: 0,
      totalNodes: 0,
      nodeRelPos: [],
    };
    groups.set(gid, g);
    if (parent) parent.childGroupIds.push(gid);
    return g;
  };

  for (let i = 0; i < modules.length; i++) {
    const m = modules[i];
    if (m.path === "") {
      const root = groups.get(rootId)!;
      root.label = m.name || "Root Module";
      continue;
    }
    ensureModGroup(m.path, m);
  }

  const membersOf = new Map<InternalGroup, YubaNode[]>();
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i];
    const g = ensureModGroup(n.modulePath || "");
    const list = membersOf.get(g);
    if (list) list.push(n);
    else membersOf.set(g, [n]);
  }
  for (const [g, members] of membersOf) groupModuleByCategory(g, members, groups, collapsedGroups);

  return { rootId, groups };
}

function inferParentModulePath(mpath: string): string {
  const idx = mpath.lastIndexOf(".module.");
  if (idx === -1) return "";
  return mpath.slice(0, idx);
}

function buildNetworkTree(
  nodes: YubaNode[],
  collapsedGroups: Set<string>,
): { rootId: string; groups: Map<string, InternalGroup> } {
  const groups = new Map<string, InternalGroup>();
  const rootId = "net:root";
  groups.set(rootId, {
    id: rootId,
    label: "Network Architecture",
    subtitle: "Region → VPC → Subnets → Category",
    kind: "root",
    parentId: null,
    depth: 0,
    collapsed: false,
    childGroupIds: [],
    nodeIds: [],
    relX: 0,
    relY: 0,
    x: 0,
    y: 0,
    w: 0,
    h: 0,
    totalNodes: 0,
    nodeRelPos: [],
  });

  const getOrCreate = (
    id: string,
    label: string,
    subtitle: string,
    kind: LayoutGroup["kind"],
    parentId: string,
  ): InternalGroup => {
    const existing = groups.get(id);
    if (existing) return existing;
    const parent = groups.get(parentId)!;
    const g: InternalGroup = {
      id,
      label,
      subtitle,
      kind,
      parentId,
      depth: parent.depth + 1,
      collapsed: collapsedGroups.has(id),
      childGroupIds: [],
      nodeIds: [],
      relX: 0,
      relY: 0,
      x: 0,
      y: 0,
      w: 0,
      h: 0,
      totalNodes: 0,
      nodeRelPos: [],
    };
    groups.set(id, g);
    parent.childGroupIds.push(id);
    return g;
  };

  const catMembers = new Map<InternalGroup, YubaNode[]>();
  for (let i = 0; i < nodes.length; i++) {
    const n = nodes[i];
    if (n.mode === "internet") {
      const ext = getOrCreate("net:internet", "Internet", "0.0.0.0/0 · ::/0", "tier", rootId);
      ext.nodeIds.push(n.id);
      continue;
    }
    const ng = n.networkGroup;
    const regId = `net:reg:${ng.region}`;
    const regLabel = ng.region === "global" ? "Global" : ng.region === "default" ? "Default Region" : ng.region;
    getOrCreate(regId, regLabel, "Region", "region", rootId);

    const vpcId = `${regId}|vpc:${ng.vpc}`;
    getOrCreate(vpcId, ng.vpcLabel || ng.vpc, ng.vpc === "__no_vpc__" ? "" : "VPC", "vpc", regId);

    const tierId = `${vpcId}|tier:${ng.tier}`;
    getOrCreate(tierId, ng.tier, "", "tier", vpcId);

    // Sub-group by category when inside a tier
    const catId = `${tierId}|cat:${ng.category}`;
    const cat = getOrCreate(catId, ng.category, "", "category", tierId);
    cat.category = ng.category;
    const list = catMembers.get(cat);
    if (list) list.push(n);
    else catMembers.set(cat, [n]);
  }
  for (const [cat, members] of catMembers) fillCategory(cat, members, groups, collapsedGroups);

  // Order tier children naturally inside each VPC (Public -> Private -> Data -> Transit -> Other)
  for (const g of groups.values()) {
    if (g.kind === "vpc" && g.childGroupIds.length > 1) {
      g.childGroupIds.sort((a, b) => {
        const ga = groups.get(a)!;
        const gb = groups.get(b)!;
        return tierRank(ga.label) - tierRank(gb.label);
      });
    }
  }

  return { rootId, groups };
}

/**
 * Pack a list of nodes into a balanced grid band starting at (startX, startY).
 * Strictly O(items.length).
 */
function packNodeGrid(
  items: string[],
  startX: number,
  startY: number,
  outPos: Array<{ id: string; rx: number; ry: number }>,
): { w: number; h: number } {
  const count = items.length;
  if (count === 0) return { w: 0, h: 0 };
  // Target balanced aspect ratio (~1.5 width:height in pixels)
  const cols = Math.max(1, Math.min(count, Math.ceil(Math.sqrt(count * 1.1))));
  const rows = Math.ceil(count / cols);
  for (let i = 0; i < count; i++) {
    const col = i % cols;
    const row = (i / cols) | 0;
    outPos.push({
      id: items[i],
      rx: startX + col * (NODE_W + NODE_GAP_X),
      ry: startY + row * (NODE_H + NODE_GAP_Y),
    });
  }
  const w = cols * NODE_W + (cols - 1) * NODE_GAP_X;
  const h = rows * NODE_H + (rows - 1) * NODE_GAP_Y;
  return { w, h };
}

/**
 * Pack child groups into shelf rows in strictly O(childIds.length) time.
 */
function packChildGroups(
  childIds: string[],
  groups: Map<string, InternalGroup>,
  startX: number,
  startY: number,
): { w: number; h: number } {
  const count = childIds.length;
  if (count === 0) return { w: 0, h: 0 };

  let totalArea = 0;
  let maxChildW = 0;
  for (let i = 0; i < count; i++) {
    const cg = groups.get(childIds[i])!;
    totalArea += (cg.w + GROUP_GAP_X) * (cg.h + GROUP_GAP_Y);
    if (cg.w > maxChildW) maxChildW = cg.w;
  }
  const targetRowW = Math.max(maxChildW, Math.sqrt(totalArea * 1.55));

  let curX = startX;
  let curY = startY;
  let rowH = 0;
  let maxRowRight = startX;

  for (let i = 0; i < count; i++) {
    const cg = groups.get(childIds[i])!;
    if (curX > startX && curX - startX + cg.w > targetRowW) {
      curX = startX;
      curY += rowH + GROUP_GAP_Y;
      rowH = 0;
    }
    cg.relX = curX;
    cg.relY = curY;
    curX += cg.w + GROUP_GAP_X;
    if (curX - GROUP_GAP_X > maxRowRight) maxRowRight = curX - GROUP_GAP_X;
    if (cg.h > rowH) rowH = cg.h;
  }

  return {
    w: maxRowRight - startX,
    h: curY - startY + rowH,
  };
}

/**
 * Main O(N + E) hierarchical constraint-based layout entrypoint.
 */
export function computeLayout(
  nodes: YubaNode[],
  modules: YubaModule[],
  edges: YubaEdge[],
  options: {
    groupMode: GroupMode;
    layoutConfig?: LayoutConfig;
    collapsedGroups?: Set<string>;
  },
): LayoutResult {
  const t0 = typeof performance !== "undefined" ? performance.now() : Date.now();
  const constraints = options.layoutConfig?.constraints ?? {};
  const collapsedGroups = options.collapsedGroups ?? new Set<string>();

  const idToIdx = new Map<string, number>();
  for (let i = 0; i < nodes.length; i++) idToIdx.set(nodes[i].id, i);

  const ranks = computeFlowRanks(nodes, edges);
  const { rootId, groups } =
    options.groupMode === "network"
      ? buildNetworkTree(nodes, collapsedGroups)
      : buildModuleTree(nodes, modules, collapsedGroups);

  // Iterative pre-order traversal -> reverse gives safe post-order (no stack overflow on 10k depth!)
  const order: InternalGroup[] = [];
  const stack: InternalGroup[] = [groups.get(rootId)!];
  while (stack.length > 0) {
    const g = stack.pop()!;
    order.push(g);
    for (let i = g.childGroupIds.length - 1; i >= 0; i--) {
      stack.push(groups.get(g.childGroupIds[i])!);
    }
  }

  // Bottom-up size & internal placement pass: O(N + G)
  for (let i = order.length - 1; i >= 0; i--) {
    const g = order[i];
    let totalNodes = g.nodeIds.length;
    for (let c = 0; c < g.childGroupIds.length; c++) {
      totalNodes += groups.get(g.childGroupIds[c])!.totalNodes;
    }
    g.totalNodes = totalNodes;

    if (g.collapsed && g.id !== rootId) {
      g.w = Math.min(360, Math.max(COLLAPSED_W, g.label.length * 7.2 + 110));
      g.h = COLLAPSED_H;
      continue;
    }

    // Empty remote placeholder box
    if (g.kind === "placeholder" && g.nodeIds.length === 0 && g.childGroupIds.length === 0) {
      g.w = 290;
      g.h = 92;
      continue;
    }

    // Rank & partition leaf nodes inside this group
    const rankedNodes = orderNodesByRank(g.nodeIds, idToIdx, ranks);
    const nodeBands = partitionSlots(rankedNodes, constraints, (id) =>
      id === "__internet__" ? "top" : "center",
    );

    // Partition child groups inside this group
    const childBands = partitionSlots(g.childGroupIds, constraints, (cid) => {
      if (cid === "net:internet") return "top";
      return "center";
    });

    let curY = GROUP_PAD_TOP;
    let contentW = 0;
    const innerX = GROUP_PAD_X;

    const placeBand = (nList: string[], gList: string[]) => {
      if (nList.length > 0) {
        const res = packNodeGrid(nList, innerX, curY, g.nodeRelPos);
        if (res.w > contentW) contentW = res.w;
        curY += res.h + GROUP_GAP_Y;
      }
      if (gList.length > 0) {
        const res = packChildGroups(gList, groups, innerX, curY);
        if (res.w > contentW) contentW = res.w;
        curY += res.h + GROUP_GAP_Y;
      }
    };

    placeBand(nodeBands.top, childBands.top);
    placeBand(nodeBands.center, childBands.center);
    placeBand(nodeBands.bottom, childBands.bottom);

    if (curY > GROUP_PAD_TOP) curY -= GROUP_GAP_Y;
    else curY += 36; // empty group height

    const minLabelW = Math.min(340, Math.max(180, g.label.length * 8.5 + 48));
    g.w = Math.max(minLabelW, contentW + GROUP_PAD_X * 2);
    g.h = curY + GROUP_PAD_BOTTOM;
  }

  // Top-down world coordinate pass (iterative pre-order): O(N + G)
  const outGroups: LayoutGroup[] = [];
  const groupById = new Map<string, LayoutGroup>();
  const nodePositions = new Map<string, LayoutNodePos>();
  const nodeProxy = new Map<string, string>();
  // Hidden group id -> id of the visible collapsed ancestor that stands in for it.
  const proxyOfGroup = new Map<string, string>();

  for (let i = 0; i < order.length; i++) {
    const g = order[i];
    const parentProxy = g.parentId !== null ? proxyOfGroup.get(g.parentId) : undefined;
    if (parentProxy !== undefined) {
      // Inside a collapsed box: edges to these nodes end at the collapsed box instead of vanishing.
      proxyOfGroup.set(g.id, parentProxy);
      for (let k = 0; k < g.nodeIds.length; k++) nodeProxy.set(g.nodeIds[k], parentProxy);
      continue;
    }
    if (g.parentId !== null) {
      const parent = groups.get(g.parentId)!;
      g.x = parent.x + g.relX;
      g.y = parent.y + g.relY;
    } else {
      g.x = 0;
      g.y = 0;
    }

    const outGroup: LayoutGroup = {
      id: g.id,
      label: g.label,
      subtitle: g.subtitle,
      kind: g.kind,
      parentId: g.parentId,
      depth: g.depth,
      x: g.x,
      y: g.y,
      w: g.w,
      h: g.h,
      nodeCount: g.totalNodes,
      collapsed: g.collapsed,
      modulePath: g.modulePath,
      category: g.category,
    };
    outGroups.push(outGroup);
    groupById.set(g.id, outGroup);

    if (g.collapsed && g.id !== rootId) {
      proxyOfGroup.set(g.id, g.id);
      for (let k = 0; k < g.nodeIds.length; k++) nodeProxy.set(g.nodeIds[k], g.id);
      continue;
    }

    for (let k = 0; k < g.nodeRelPos.length; k++) {
      const np = g.nodeRelPos[k];
      nodePositions.set(np.id, {
        id: np.id,
        groupId: g.id,
        x: g.x + np.rx,
        y: g.y + np.ry,
        w: NODE_W,
        h: NODE_H,
      });
    }
  }

  const root = groups.get(rootId)!;
  const durationMs = (typeof performance !== "undefined" ? performance.now() : Date.now()) - t0;

  return {
    groups: outGroups,
    groupById,
    nodePositions,
    nodeProxy,
    bounds: { x: root.x, y: root.y, w: root.w, h: root.h },
    durationMs,
  };
}

const COLLAPSED_BY_DEFAULT: Record<GroupMode, ReadonlySet<LayoutGroup["kind"]>> = {
  // Root stays open; child modules, categories and resource types start as boxes.
  modules: new Set<LayoutGroup["kind"]>(["module", "placeholder", "category", "type"]),
  // Region, VPC and subnet tier stay open so the network topology is visible.
  network: new Set<LayoutGroup["kind"]>(["category", "type"]),
};

/**
 * Groups that start collapsed in a view, so large diagrams open as a grouped overview. Boxes with
 * fewer than two resources (e.g. empty remote placeholders) stay open, and diagrams below `minNodes`
 * open fully expanded.
 * O(N).
 */
export function defaultCollapsedGroups(
  nodes: YubaNode[],
  modules: YubaModule[],
  groupMode: GroupMode,
  minNodes = DEFAULT_COLLAPSE_MIN_NODES,
): Set<string> {
  const out = new Set<string>();
  if (nodes.length < minNodes) return out;
  const none = new Set<string>();
  const { groups } = groupMode === "network" ? buildNetworkTree(nodes, none) : buildModuleTree(nodes, modules, none);
  // Parents are created before their children, so reverse creation order sums subtree sizes bottom-up.
  const list = Array.from(groups.values());
  const total = new Map<string, number>();
  for (let i = list.length - 1; i >= 0; i--) {
    const g = list[i];
    let t = g.nodeIds.length;
    for (let c = 0; c < g.childGroupIds.length; c++) t += total.get(g.childGroupIds[c]) ?? 0;
    total.set(g.id, t);
  }
  const kinds = COLLAPSED_BY_DEFAULT[groupMode];
  for (let i = 0; i < list.length; i++) {
    const g = list[i];
    // A box around a single resource (or none) is no smaller than the card itself: keep it open.
    if (kinds.has(g.kind) && total.get(g.id)! >= 2) out.add(g.id);
  }
  return out;
}
