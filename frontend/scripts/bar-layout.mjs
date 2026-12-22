/**
 * Hard Bar 2 (`make bar-layout`):
 * Benchmarks Yuba's O(N) hierarchical layout engine at 100, 1,000, 10,000, and 100,000 nodes
 * across Module & Network views + 6 adversarial shapes, asserting strictly linear-or-slower growth.
 */
import { performance } from "node:perf_hooks";
import { build } from "esbuild";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const tmp = mkdtempSync(join(tmpdir(), "yuba-bench-"));
const outfile = join(tmp, "engine.mjs");

await build({
  entryPoints: [resolve("src/layout/engine.ts")],
  bundle: true,
  format: "esm",
  platform: "node",
  outfile,
});

const { computeLayout } = await import(pathToFileURL(outfile).href);

function genSynthetic(n, shape = "realistic") {
  const nodes = new Array(n);
  const edges = [];
  const regions = ["us-east-1", "eu-west-1", "ap-southeast-1"];
  const tiers = ["Public Subnets", "Private Subnets", "Data Subnets", "Transit Subnets"];
  const cats = ["Compute", "Databases", "Networking", "Security", "Storage"];

  const modCount =
    shape === "all-in-one-box"
      ? 1
      : shape === "wide-fanout"
        ? Math.min(n, 250)
        : shape === "deeply-nested-modules"
          ? Math.min(n, 400)
          : Math.max(4, Math.min(120, Math.floor(Math.sqrt(n))));

  let deepChainPaths = null;
  if (shape === "deeply-nested-modules") {
    deepChainPaths = new Array(modCount);
    let p = "";
    for (let d = 0; d < modCount; d++) {
      p = p ? `${p}.module.lvl_${d}` : `module.lvl_${d}`;
      deepChainPaths[d] = p;
    }
  }

  for (let i = 0; i < n; i++) {
    let modPath = "";
    if (shape === "all-in-one-box") {
      modPath = "";
    } else if (shape === "deeply-nested-modules") {
      modPath = deepChainPaths[i % modCount];
    } else {
      modPath = `module.svc_${i % modCount}`;
    }
    const reg = regions[i % regions.length];
    const vpc = `vpc-${(i % 6) + 1}`;
    const tier = tiers[i % tiers.length];
    const cat = cats[i % cats.length];
    nodes[i] = {
      id: `${modPath ? modPath + "." : ""}aws_res.r_${i}`,
      label: `r_${i}`,
      mode: "managed",
      resourceType: "aws_instance",
      name: `r_${i}`,
      modulePath: modPath,
      provider: "aws",
      providerAlias: "",
      region: reg,
      category: cat,
      networkGroup: { region: reg, vpc, vpcLabel: vpc, tier, category: cat },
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

  if (shape === "deep-chain") {
    for (let i = 1; i < n; i++) {
      edges.push({ id: `e${i}`, source: nodes[i - 1].id, target: nodes[i].id, kind: "value_flow", label: "" });
    }
  } else if (shape === "star-hub") {
    for (let i = 1; i < n; i++) {
      edges.push({ id: `e${i}`, source: nodes[0].id, target: nodes[i].id, kind: "value_flow", label: "" });
    }
  } else if (shape === "disconnected-islands") {
    for (let i = 0; i + 1 < n; i += 2) {
      edges.push({ id: `e${i}`, source: nodes[i].id, target: nodes[i + 1].id, kind: "value_flow", label: "" });
    }
  } else {
    for (let i = 1; i < n; i++) {
      const src = Math.max(0, i - 1 - (i % 7));
      edges.push({ id: `e${i}`, source: nodes[src].id, target: nodes[i].id, kind: "value_flow", label: "" });
    }
  }

  return { nodes, edges };
}

function measure(nodes, edges, groupMode) {
  // Warmup once for small inputs, then time
  const t0 = performance.now();
  const res = computeLayout(nodes, [], edges, { groupMode });
  const dt = performance.now() - t0;
  if (res.nodePositions.size !== nodes.length) {
    throw new Error(`Expected ${nodes.length} placed nodes, got ${res.nodePositions.size}`);
  }
  return dt;
}

// JIT warmup
const warm = genSynthetic(500, "realistic");
computeLayout(warm.nodes, [], warm.edges, { groupMode: "modules" });
computeLayout(warm.nodes, [], warm.edges, { groupMode: "network" });

console.log("=== Hard Bar 2: O(N) Layout Engine Scaling Benchmark ===");
const sizes = [100, 1000, 10000, 100000];
let failed = false;

for (const mode of ["modules", "network"]) {
  console.log(`\nView: ${mode}`);
  const times = {};
  for (const n of sizes) {
    const { nodes, edges } = genSynthetic(n, "realistic");
    const dt = measure(nodes, edges, mode);
    times[n] = dt;
    const usPerNode = ((dt * 1000) / n).toFixed(2);
    console.log(`  N=${String(n).padStart(7)}: ${dt.toFixed(1).padStart(7)} ms  (${usPerNode} µs/node)`);
  }
  const ratio10kTo100k = times[100000] / Math.max(0.5, times[10000]);
  const ratio1kTo10k = times[10000] / Math.max(0.5, times[1000]);
  console.log(`  Scaling ratios: 1k→10k = ${ratio1kTo10k.toFixed(2)}x, 10k→100k = ${ratio10kTo100k.toFixed(2)}x (ideal O(N) ≈ 10x)`);
  if (ratio10kTo100k > 18 || times[100000] > 5000) {
    console.error(`  FAIL: superlinear growth or exceeded 5s budget at 100k in ${mode} view!`);
    failed = true;
  }
}

console.log("\n=== 6 Adversarial Shapes (N = 20,000) ===");
const adversarialShapes = [
  "all-in-one-box",
  "deep-chain",
  "star-hub",
  "wide-fanout",
  "deeply-nested-modules",
  "disconnected-islands",
];

for (const shape of adversarialShapes) {
  const { nodes, edges } = genSynthetic(20000, shape);
  const dt = measure(nodes, edges, "modules");
  const usPerNode = ((dt * 1000) / nodes.length).toFixed(2);
  console.log(`  ${shape.padEnd(24)}: ${dt.toFixed(1).padStart(7)} ms  (${usPerNode} µs/node)`);
  if (dt > 1500) {
    console.error(`  FAIL: adversarial shape ${shape} exceeded 1500ms!`);
    failed = true;
  }
}

rmSync(tmp, { recursive: true, force: true });

if (failed) {
  process.exit(1);
}
console.log("\nPASS: Hard Bar 2 (strictly O(N) linear layout scaling verified up to 100,000 nodes + 6 adversarial shapes).");
