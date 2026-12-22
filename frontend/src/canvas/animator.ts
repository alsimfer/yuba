import type { LayoutGroup, LayoutNodePos, LayoutResult, Rect } from "../types";
import type { Viewport } from "./renderer";

/** Skip per-box morphing above this visible count so massive diagrams stay 60fps. */
export const MAX_ANIMATED_ITEMS = 1500;
export const LAYOUT_ANIM_MS = 260;
export const CAMERA_ANIM_MS = 240;

/** Dash pattern of the edge flow; its phase must wrap at exactly one dash + gap, or the dashes jump. */
export const FLOW_DASH = [5, 13];
export const FLOW_PERIOD = FLOW_DASH[0] + FLOW_DASH[1];
const FLOW_PX_PER_MS = 0.022;
/** How long the dashes march after the highlight changed; then the diagram rests. */
export const FLOW_MS = 3000;
/** Longest step between two frames, so the dashes go on where they stopped after a pause (hidden tab). */
export const MAX_FLOW_STEP_MS = 100;
/** With more highlighted edges (merged curves) than this the flow is not animated at all: a dense hub would pulsate. */
export const MAX_FLOW_EDGES = 30;

export interface ExitingGroup {
  group: LayoutGroup;
  alpha: number;
}

export interface ExitingNode {
  pos: LayoutNodePos;
  alpha: number;
}

export interface AnimationFrame {
  layout: LayoutResult;
  groupAlpha: Map<string, number> | null;
  nodeAlpha: Map<string, number> | null;
  exitingGroups: ExitingGroup[];
  exitingNodes: ExitingNode[];
  active: boolean;
}

interface LayoutTransition {
  startMs: number;
  durationMs: number;
  from: LayoutResult;
  to: LayoutResult;
  /** Group ids in `from` that disappeared in `to`, with an optional destination rect to glide toward. */
  exitingGroups: Array<{ group: LayoutGroup; target: Rect | null; alpha: number }>;
  /** Node positions in `from` that disappeared in `to`, with an optional destination rect to glide toward. */
  exitingNodes: Array<{ pos: LayoutNodePos; target: Rect | null; alpha: number }>;
  /** Group ids in `to` that were absent in `from`, with an optional origin rect to emerge from. */
  enteringGroupFrom: Map<string, Rect>;
  /** Node ids in `to` that were absent in `from`, with an optional origin rect to emerge from. */
  enteringNodeFrom: Map<string, Rect>;
  /** Opacity at the start for boxes in `to` that are not fully opaque yet (0 for new ones). */
  groupStartAlpha: Map<string, number>;
  nodeStartAlpha: Map<string, number>;
}

interface CameraTransition {
  startMs: number;
  durationMs: number;
  from: Viewport;
  to: Viewport;
}

export function easeOutCubic(t: number): number {
  const inv = 1 - Math.max(0, Math.min(1, t));
  return 1 - inv * inv * inv;
}

export function prefersReducedMotion(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

function lerp(a: number, b: number, t: number): number {
  return a + (b - a) * t;
}

function centerRect(r: Rect, scale = 0.88): Rect {
  const w = r.w * scale;
  const h = r.h * scale;
  return { x: r.x + (r.w - w) / 2, y: r.y + (r.h - h) / 2, w, h };
}

/** Find the closest visible ancestor rect for a group id when it enters or exits a collapsed box. */
function ancestorRect(parentId: string | null, layout: LayoutResult): Rect | null {
  let cur = parentId;
  let guard = 0;
  while (cur && guard++ < 32) {
    const g = layout.groupById.get(cur);
    if (g) return g;
    const pipe = cur.lastIndexOf("|");
    cur = pipe > 0 ? cur.slice(0, pipe) : null;
  }
  return null;
}

export class DiagramAnimator {
  private layoutAnim: LayoutTransition | null = null;
  private cameraAnim: CameraTransition | null = null;
  private flowPhase = 0;
  private flowLastMs: number | null = null;
  private flowKey: string | null = null;
  private flowStartMs = 0;
  private flowPausedMs: number | null = null;

  /**
   * Morph from `from` to `to`. When this interrupts a running transition, `from` is its sampled layout and
   * `interrupted` the whole sampled frame, so half-faded boxes continue from their current opacity.
   */
  startLayout(
    from: LayoutResult | null,
    to: LayoutResult,
    now: number,
    durationMs = LAYOUT_ANIM_MS,
    interrupted: AnimationFrame | null = null,
  ): void {
    if (!from || prefersReducedMotion()) {
      this.layoutAnim = null;
      return;
    }
    const visibleCount =
      from.groups.length + from.nodePositions.size + to.groups.length + to.nodePositions.size;
    if (visibleCount > MAX_ANIMATED_ITEMS * 2) {
      this.layoutAnim = null;
      return;
    }

    const exitingGroups: LayoutTransition["exitingGroups"] = [];
    const exitingNodes: LayoutTransition["exitingNodes"] = [];
    const enteringGroupFrom = new Map<string, Rect>();
    const enteringNodeFrom = new Map<string, Rect>();
    const groupStartAlpha = new Map<string, number>();
    const nodeStartAlpha = new Map<string, number>();

    const leaveGroup = (group: LayoutGroup, alpha: number) =>
      exitingGroups.push({ group, target: ancestorRect(group.parentId, to), alpha });
    const leaveNode = (pos: LayoutNodePos, alpha: number) => {
      const proxyId = to.nodeProxy.get(pos.id);
      exitingNodes.push({ pos, target: proxyId ? to.groupById.get(proxyId) ?? null : null, alpha });
    };

    for (const g of from.groups) {
      if (g.kind === "root") continue;
      const alpha = interrupted?.groupAlpha?.get(g.id) ?? 1;
      if (!to.groupById.has(g.id)) leaveGroup(g, alpha);
      else if (alpha < 1) groupStartAlpha.set(g.id, alpha);
    }
    for (const [id, pos] of from.nodePositions) {
      const alpha = interrupted?.nodeAlpha?.get(id) ?? 1;
      if (!to.nodePositions.has(id)) leaveNode(pos, alpha);
      else if (alpha < 1) nodeStartAlpha.set(id, alpha);
    }

    for (const g of to.groups) {
      if (g.kind === "root" || from.groupById.has(g.id)) continue;
      enteringGroupFrom.set(g.id, centerRect(ancestorRect(g.parentId, from) ?? g, 0.92));
      groupStartAlpha.set(g.id, 0);
    }
    for (const [id, pos] of to.nodePositions) {
      if (from.nodePositions.has(id)) continue;
      const proxyId = from.nodeProxy.get(id);
      const origin = proxyId ? from.groupById.get(proxyId) : undefined;
      enteringNodeFrom.set(id, origin ? centerRect(origin, 0.85) : centerRect(pos, 0.92));
      nodeStartAlpha.set(id, 0);
    }

    // Boxes still fading out of the interrupted transition keep fading, or turn around if they come back.
    for (const { group, alpha } of interrupted?.exitingGroups ?? []) {
      if (to.groupById.has(group.id)) {
        enteringGroupFrom.set(group.id, group);
        groupStartAlpha.set(group.id, alpha);
      } else {
        leaveGroup(group, alpha);
      }
    }
    for (const { pos, alpha } of interrupted?.exitingNodes ?? []) {
      if (to.nodePositions.has(pos.id)) {
        enteringNodeFrom.set(pos.id, pos);
        nodeStartAlpha.set(pos.id, alpha);
      } else {
        leaveNode(pos, alpha);
      }
    }

    this.layoutAnim = {
      startMs: now,
      durationMs,
      from,
      to,
      exitingGroups,
      exitingNodes,
      enteringGroupFrom,
      enteringNodeFrom,
      groupStartAlpha,
      nodeStartAlpha,
    };
  }

  cancelLayout(): void {
    this.layoutAnim = null;
  }

  isLayoutAnimating(): boolean {
    return this.layoutAnim !== null;
  }

  sampleLayout(current: LayoutResult, now: number): AnimationFrame {
    const anim = this.layoutAnim;
    if (!anim || anim.to !== current) {
      this.layoutAnim = null;
      return {
        layout: current,
        groupAlpha: null,
        nodeAlpha: null,
        exitingGroups: [],
        exitingNodes: [],
        active: false,
      };
    }

    // A frame timestamp can lie slightly before the start (it marks the beginning of the frame).
    const rawT = anim.durationMs > 0 ? Math.max(0, (now - anim.startMs) / anim.durationMs) : 1;
    if (rawT >= 1) {
      this.layoutAnim = null;
      return {
        layout: current,
        groupAlpha: null,
        nodeAlpha: null,
        exitingGroups: [],
        exitingNodes: [],
        active: false,
      };
    }

    const t = easeOutCubic(rawT);
    const fadeIn = Math.min(1, rawT * 1.45);
    const fadeOut = Math.max(0, 1 - rawT * 1.65);

    const groups: LayoutGroup[] = new Array(current.groups.length);
    const groupById = new Map<string, LayoutGroup>();
    const groupAlpha = new Map<string, number>();

    for (let i = 0; i < current.groups.length; i++) {
      const tg = current.groups[i];
      const fg = anim.from.groupById.get(tg.id);
      let g: LayoutGroup;
      if (fg) {
        g = {
          ...tg,
          x: lerp(fg.x, tg.x, t),
          y: lerp(fg.y, tg.y, t),
          w: lerp(fg.w, tg.w, t),
          h: lerp(fg.h, tg.h, t),
        };
      } else {
        const origin = anim.enteringGroupFrom.get(tg.id);
        g = origin
          ? {
              ...tg,
              x: lerp(origin.x, tg.x, t),
              y: lerp(origin.y, tg.y, t),
              w: lerp(origin.w, tg.w, t),
              h: lerp(origin.h, tg.h, t),
            }
          : tg;
      }
      const a0 = anim.groupStartAlpha.get(tg.id);
      if (a0 !== undefined) groupAlpha.set(tg.id, lerp(a0, 1, fadeIn));
      groups[i] = g;
      groupById.set(g.id, g);
    }

    const nodePositions = new Map<string, LayoutNodePos>();
    const nodeAlpha = new Map<string, number>();
    for (const [id, tp] of current.nodePositions) {
      const fp = anim.from.nodePositions.get(id);
      if (fp) {
        nodePositions.set(id, {
          ...tp,
          x: lerp(fp.x, tp.x, t),
          y: lerp(fp.y, tp.y, t),
          w: lerp(fp.w, tp.w, t),
          h: lerp(fp.h, tp.h, t),
        });
      } else {
        const origin = anim.enteringNodeFrom.get(id);
        nodePositions.set(
          id,
          origin
            ? {
                ...tp,
                x: lerp(origin.x, tp.x, t),
                y: lerp(origin.y, tp.y, t),
                w: lerp(origin.w, tp.w, t),
                h: lerp(origin.h, tp.h, t),
              }
            : tp,
        );
      }
      const a0 = anim.nodeStartAlpha.get(id);
      if (a0 !== undefined) nodeAlpha.set(id, lerp(a0, 1, fadeIn));
    }

    const exitingGroups: ExitingGroup[] = [];
    if (fadeOut > 0.01) {
      for (let i = 0; i < anim.exitingGroups.length; i++) {
        const item = anim.exitingGroups[i];
        const fg = item.group;
        const tgt = item.target ? centerRect(item.target, 0.9) : centerRect(fg, 0.9);
        exitingGroups.push({
          group: {
            ...fg,
            x: lerp(fg.x, tgt.x, t),
            y: lerp(fg.y, tgt.y, t),
            w: lerp(fg.w, tgt.w, t),
            h: lerp(fg.h, tgt.h, t),
          },
          alpha: item.alpha * fadeOut,
        });
      }
    }

    const exitingNodes: ExitingNode[] = [];
    if (fadeOut > 0.01) {
      for (let i = 0; i < anim.exitingNodes.length; i++) {
        const item = anim.exitingNodes[i];
        const fp = item.pos;
        const tgt = item.target ? centerRect(item.target, 0.85) : centerRect(fp, 0.9);
        exitingNodes.push({
          pos: {
            ...fp,
            x: lerp(fp.x, tgt.x, t),
            y: lerp(fp.y, tgt.y, t),
            w: lerp(fp.w, tgt.w, t),
            h: lerp(fp.h, tgt.h, t),
          },
          alpha: item.alpha * fadeOut,
        });
      }
    }

    const root = groups[0];
    const layout: LayoutResult = {
      groups,
      groupById,
      nodePositions,
      nodeProxy: current.nodeProxy,
      bounds: root ? { x: root.x, y: root.y, w: root.w, h: root.h } : current.bounds,
      durationMs: current.durationMs,
    };

    return { layout, groupAlpha, nodeAlpha, exitingGroups, exitingNodes, active: true };
  }

  startCamera(from: Viewport, to: Viewport, now: number, durationMs = CAMERA_ANIM_MS): Viewport {
    const unchanged =
      Math.abs(from.x - to.x) < 0.5 && Math.abs(from.y - to.y) < 0.5 && Math.abs(from.zoom - to.zoom) < 0.001;
    if (unchanged || prefersReducedMotion()) {
      this.cameraAnim = null;
      return { ...to };
    }
    this.cameraAnim = {
      startMs: now,
      durationMs,
      from: { ...from },
      to: { ...to },
    };
    return { ...from };
  }

  cancelCamera(): void {
    this.cameraAnim = null;
  }

  isCameraAnimating(): boolean {
    return this.cameraAnim !== null;
  }

  /** Where the running camera animation ends, or null when the camera rests. */
  getCameraTarget(): Viewport | null {
    return this.cameraAnim ? { ...this.cameraAnim.to } : null;
  }

  /**
   * Dash phase of the edge flow, or null when none should be drawn: nothing highlighted (`key` null), reduced
   * motion, or FLOW_MS have passed since `key` last changed.
   */
  sampleFlow(key: string | null, now: number): number | null {
    if (key !== this.flowKey) {
      this.flowKey = key;
      this.flowStartMs = now;
    }
    if (!this.isFlowing(now)) return null;
    const step = Math.max(0, Math.min(MAX_FLOW_STEP_MS, now - (this.flowLastMs ?? now)));
    this.flowLastMs = now;
    this.flowPhase = (this.flowPhase + step * FLOW_PX_PER_MS) % FLOW_PERIOD;
    return this.flowPhase;
  }

  private isFlowing(now: number): boolean {
    return this.flowKey !== null && now - this.flowStartMs < FLOW_MS && !prefersReducedMotion();
  }

  /** The tab was hidden: time until `resumeFlow` does not count towards FLOW_MS. */
  pauseFlow(now: number): void {
    this.flowPausedMs ??= now;
  }

  /** The tab is visible again. Returns whether the flow has time left and needs a frame. */
  resumeFlow(now: number): boolean {
    if (this.flowPausedMs !== null) this.flowStartMs += now - Math.max(this.flowPausedMs, this.flowStartMs);
    this.flowPausedMs = null;
    return this.isFlowing(now);
  }

  sampleCamera(current: Viewport, now: number): { vp: Viewport; active: boolean } {
    const anim = this.cameraAnim;
    if (!anim) return { vp: current, active: false };
    const rawT = anim.durationMs > 0 ? (now - anim.startMs) / anim.durationMs : 1;
    if (rawT >= 1) {
      this.cameraAnim = null;
      return { vp: { ...anim.to }, active: false };
    }
    const t = easeOutCubic(rawT);
    return {
      vp: {
        x: lerp(anim.from.x, anim.to.x, t),
        y: lerp(anim.from.y, anim.to.y, t),
        zoom: lerp(anim.from.zoom, anim.to.zoom, t),
      },
      active: true,
    };
  }
}
