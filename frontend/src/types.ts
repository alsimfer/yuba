export type GroupMode = "modules" | "network";
export type EdgeMode = "valueFlow" | "ordering" | "semantic" | "none";
export type PlacementSlot = "top" | "center" | "bottom";
export type DiffStatus = "added" | "removed" | "changed" | "moved" | "unchanged";

export interface NetworkGroupInfo {
  region: string;
  vpc: string;
  vpcLabel: string;
  tier: string;
  category: string;
}

export interface YubaNode {
  id: string;
  label: string;
  mode: "managed" | "data" | "internet";
  resourceType: string;
  name: string;
  modulePath: string;
  provider: string;
  providerAlias: string;
  region: string;
  category: string;
  networkGroup: NetworkGroupInfo;
  file: string;
  line: number;
  endLine: number;
  comment: string;
  tags: Record<string, string>;
  lifecycle: Record<string, unknown>;
  provisioners: string[];
  dependsOn: string[];
  unknownCount: boolean;
  attributes: Record<string, unknown>;
  sensitiveAttrs: string[];
  varRefs: string[];
  localRefs: string[];
  diffStatus?: DiffStatus;
  diffDetail?: {
    movedFrom?: string;
    changedAttrs?: string[];
  };
}

export interface YubaVariable {
  name: string;
  address: string;
  value: unknown;
  display: string;
  sensitive: boolean;
  unknown: boolean;
  type: string;
  description: string;
  origin: string;
  file: string;
  line: number;
  consumers: string[];
}

export interface YubaLocal {
  name: string;
  address: string;
  value: unknown;
  display: string;
  sensitive: boolean;
  unknown: boolean;
  file: string;
  line: number;
  consumers: string[];
}

export interface YubaOutput {
  name: string;
  address: string;
  value: unknown;
  display: string;
  sensitive: boolean;
  unknown: boolean;
  description: string;
  file: string;
  line: number;
  upstream: string[];
}

export interface YubaModule {
  path: string;
  name: string;
  parentPath: string;
  source: string;
  sourceKind: string;
  version: string;
  ref: string;
  commit: string;
  isPlaceholder: boolean;
  error: string;
  comment: string;
  file: string;
  line: number;
  variables: YubaVariable[];
  locals: YubaLocal[];
  outputs: YubaOutput[];
}

export interface YubaEdge {
  id: string;
  source: string;
  target: string;
  kind: string;
  label: string;
  attrs?: string[];
  ruleId?: string;
  ambiguous?: boolean;
  note?: string;
  diffStatus?: DiffStatus;
}

export interface UserLink {
  id: string;
  source: string;
  target: string;
  kind: string;
  label: string;
  note?: string;
}

export interface LinkConflict {
  link: UserLink;
  resolvedSource: string;
  resolvedTarget: string;
  missing: string[];
  reason: string;
}

export interface PlacementConstraint {
  slot?: PlacementSlot;
  leftOf?: string;
}

export interface LayoutConfig {
  version: string;
  constraints: Record<string, PlacementConstraint>;
  pins: Record<string, { x: number; y: number }>;
}

export interface Diagnostic {
  severity: "error" | "warning" | "info";
  message: string;
  file: string;
  line: number;
}

export interface YubaGraphPayload {
  schemaVersion: string;
  meta: {
    rootName: string;
    generatedAt?: string; // left out by --deterministic
    counts: Record<string, number>;
  };
  nodes: YubaNode[];
  modules: YubaModule[];
  edges: {
    valueFlow: YubaEdge[];
    ordering: YubaEdge[];
    semantic: YubaEdge[];
  };
  moved: Array<{ from: string; to: string }>;
  linkConflicts: LinkConflict[];
  layout: LayoutConfig;
  userLinks: UserLink[];
  diagnostics: Diagnostic[];
  diffSummary?: {
    beforeLabel: string;
    afterLabel: string;
    counts: Record<DiffStatus, number>;
  };
}

export interface Rect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface LayoutGroup {
  id: string;
  label: string;
  subtitle: string;
  kind: "module" | "placeholder" | "region" | "vpc" | "tier" | "category" | "type" | "root";
  parentId: string | null;
  depth: number;
  x: number;
  y: number;
  w: number;
  h: number;
  nodeCount: number;
  collapsed: boolean;
  modulePath?: string;
  /** Resource category of a category or resource-type group (accent colour). */
  category?: string;
}

export interface LayoutNodePos {
  id: string;
  groupId: string;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface LayoutResult {
  groups: LayoutGroup[];
  groupById: Map<string, LayoutGroup>;
  nodePositions: Map<string, LayoutNodePos>;
  /** Node hidden inside a collapsed group -> that (outermost) collapsed group's id. */
  nodeProxy: Map<string, string>;
  bounds: Rect;
  durationMs: number;
}
