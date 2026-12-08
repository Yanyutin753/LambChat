import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { expect, test } from "vitest";

test("Markdown loads the stylesheet matching the KaTeX renderer", () => {
  const app = createRequire(import.meta.url);
  const renderer = createRequire(app.resolve("rehype-katex"))("katex");
  const css = readFileSync(app.resolve("katex/dist/katex.min.css"), "utf8");

  const version = css.match(/\.katex-version::?after\s*\{\s*content:\s*"([^"]+)"/)?.[1];
  expect(version).toBe(renderer.version);
});
