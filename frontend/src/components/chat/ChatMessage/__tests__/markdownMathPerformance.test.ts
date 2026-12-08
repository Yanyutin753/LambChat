import {
  normalizeMathMarkdown,
  withholdIncompleteMath,
} from "../markdownMath.ts";

// 未闭合的 \( 或 \[ 长串曾让 scanLine 对每个 opener 做全行重扫（O(k²)），
// 流式渲染下主线程卡死数秒。这里锁定修复后的线性耗时，
// 以及「找不到闭合符就不改写」的既有行为。

const unclosedParens = `${"\\(x ".repeat(12000)}\ntail line\ntail2`;
const unclosedBrackets = `${"\\[c ".repeat(12000)}\ntail`;
const unclosedWithhold = `${"\\(x ".repeat(12000)}\ntail`;

test("unclosed parenthesis runs on one line stay linear", () => {
  const start = performance.now();
  const out = normalizeMathMarkdown(unclosedParens);
  const elapsed = performance.now() - start;
  expect(elapsed).toBeLessThan(500);
  expect(out).toBe(unclosedParens);
});

test("unclosed bracket runs on one line stay linear", () => {
  const start = performance.now();
  const out = normalizeMathMarkdown(unclosedBrackets);
  const elapsed = performance.now() - start;
  expect(elapsed).toBeLessThan(500);
  expect(out).toBe(unclosedBrackets);
});

test("withholding incomplete math stays linear on unclosed runs", () => {
  const start = performance.now();
  const out = withholdIncompleteMath(unclosedWithhold);
  const elapsed = performance.now() - start;
  expect(elapsed).toBeLessThan(500);
  expect(out).toBe(unclosedWithhold);
});
