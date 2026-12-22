import { describe, expect, it } from "vitest";
import { apiUrl, attributeHtml, bindingHtml, hubControlsHtml } from "../src/app";

const CHIP = `<span class="chip sensitive">(sensitive)</span>`;

describe("hub toolbar and API base", () => {
  it("links back to the list only when the hub serves the diagram", () => {
    expect(hubControlsHtml(null)).toBe("");
    const html = hubControlsHtml("/");
    expect(html).toContain(`href="/"`);
    expect(html).toContain("← Infras");
    expect(html).toContain(`id="btn-reload"`);
    expect(hubControlsHtml(`/"><script>`)).not.toContain("<script>");
  });

  it("scopes saves to the diagram and keeps the single-repo endpoints", () => {
    expect(apiUrl("/api", "layout")).toBe("/api/layout");
    expect(apiUrl("/api/d/vpc-example/staging", "links")).toBe("/api/d/vpc-example/staging/links");
    expect(apiUrl("/api/d/x/", "reload")).toBe("/api/d/x/reload");
  });
});

describe("sensitive values in the inspector", () => {
  it("shows only the chip for a hidden attribute, whatever value came with it", () => {
    expect(attributeHtml("password", "(sensitive)", [])).toBe(CHIP);
    expect(attributeHtml("password", "hunter2", ["password"])).toBe(CHIP);
    expect(attributeHtml("data", { a: "hunter2" }, ["data"])).toBe(CHIP);
  });

  it("puts chips in place of hidden parts and escapes the rest", () => {
    expect(attributeHtml("env", { PW: "(sensitive)", M: "<b>" }, ["env.PW"])).toBe(
      `{&quot;PW&quot;:${CHIP},&quot;M&quot;:&quot;&lt;b&gt;&quot;}`,
    );
    expect(attributeHtml("user_data", "export A=(sensitive)\necho", ["user_data.*"])).toBe(`export A=${CHIP}\necho`);
    expect(attributeHtml("cidr", "10.0.0.0/16", [])).toBe("10.0.0.0/16");
    expect(attributeHtml("gone", undefined, [])).toBe("");
  });

  it("never shows the display text of a sensitive variable, local or output", () => {
    expect(bindingHtml({ sensitive: true, display: "hunter2" })).toBe(CHIP);
    expect(bindingHtml({ sensitive: false, display: "(sensitive)" })).toBe(CHIP);
    expect(bindingHtml({ sensitive: false, display: "a<b" })).toBe("a&lt;b");
  });
});
