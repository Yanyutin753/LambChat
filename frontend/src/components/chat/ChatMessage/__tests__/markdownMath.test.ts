import {
  normalizeMathMarkdown,
  withholdIncompleteMath,
} from "../markdownMath.ts";

const raw = String.raw;

// ---- 问题 1：\(…\)、\[…\] 与裸 \begin{…} ------------------------------

test("parenthesis delimiters become single-dollar math", () => {
  expect(normalizeMathMarkdown(raw`行内公式 \(x^2 + y^2 = z^2\) 结束。`)).toBe(
    raw`行内公式 $x^2 + y^2 = z^2$ 结束。`,
  );
  expect(normalizeMathMarkdown(raw`设 \( x \) 为变量。`)).toBe(
    raw`设 $x$ 为变量。`,
  );
  expect(normalizeMathMarkdown("数量为\\(x\\)件")).toBe("数量为$x$件");
});

test("empty parenthesis delimiters stay as written", () => {
  const content = raw`空 \(\) 不转换`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

test("regex groups written with escaped parentheses stay literal", () => {
  for (const content of [
    raw`分组用 \(\d+\) 匹配。`,
    raw`用 \(\w+\) 和 \(\s*\) 匹配。`,
    raw`内联分组 \(?:abc\)`,
    raw`标志 \(?i\) 忽略大小写`,
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("LaTeX commands that begin with a regex shorthand letter still convert", () => {
  expect(
    normalizeMathMarkdown(
      raw`\(x \dfrac{1}{2} + \sin \theta + \wp\) 和 \(a \swarrow b\)`,
    ),
  ).toBe(raw`$x \dfrac{1}{2} + \sin \theta + \wp$ 和 $a \swarrow b$`);
});

test("regex character classes and quantifiers stay literal", () => {
  for (const content of [
    raw`字符类 \([a-z]+\) 匹配小写字母。`,
    raw`取反 \([^0-9]*\) 以外`,
    raw`锚点 \({2,}\) 与 \((ab)+\)`,
    raw`邮箱 \([a-zA-Z0-9._%+-]+@example\.com\)`,
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("a set of digits with exponents is still math", () => {
  expect(normalizeMathMarkdown(raw`集合 \([0,1]^{n}\) 与 \(f(x)\)`)).toBe(
    raw`集合 $[0,1]^{n}$ 与 $f(x)$`,
  );
});

test("escaped brackets and parentheses glued to a name stay literal", () => {
  for (const content of [
    raw`用 arr\[i\] 访问元素，matrix\[i\]\[j\] 同理。`,
    raw`调用 printf\("%d", x\) 输出。`,
    raw`集合 a\[i + 1\] 的值`,
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("converted math never touches an adjacent dollar delimiter", () => {
  expect(
    normalizeMathMarkdown(raw`公式 \(a\)\(b\) 和 $c$ 以及 \(d\)$$e$$`),
  ).toBe(raw`公式 $a$ $b$ 和 $c$ 以及 $d$ $$e$$`);
  expect(normalizeMathMarkdown(raw`\(a\)\[b\]\(c\)`)).toBe(raw`$a$ $$b$$ $c$`);
});

test("double-escaped delimiters are left alone", () => {
  const content = raw`\\(x^2\\) 和 \\[y\\]`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

test("bracket delimiters on their own lines become a display block", () => {
  expect(normalizeMathMarkdown("公式：\n\\[\nx = 1\n\\]\n后续")).toBe(
    "公式：\n$$\nx = 1\n$$\n后续",
  );
  expect(normalizeMathMarkdown("公式：\n\\[ x = 1 \\]\n后续")).toBe(
    "公式：\n$$\nx = 1\n$$\n后续",
  );
});

test("trailing blanks after a bracket block do not keep it inline", () => {
  expect(normalizeMathMarkdown("公式：\n\\[ x = 1 \\]  \n后续")).toBe(
    "公式：\n$$\nx = 1\n$$\n后续",
  );
});

test("bracket display math closing on the content line is split into a block", () => {
  expect(normalizeMathMarkdown("公式：\\[\nx = 1 \\]\n后续")).toBe(
    "公式：\n$$\nx = 1\n$$\n后续",
  );
});

test("bracket delimiters inside a sentence become inline double-dollar math", () => {
  expect(normalizeMathMarkdown(raw`其中 \[a+b\] 表示和。`)).toBe(
    raw`其中 $$a+b$$ 表示和。`,
  );
});

test("bracketed citations and character classes stay literal", () => {
  for (const content of [
    raw`参考 \[1\] 和 \[2,3\] 的结论。`,
    raw`如 \[Smith 2020\] 所述。`,
    raw`字符类 \[a-z\]+ 匹配小写字母。`,
    raw`取反 \[^a-z\] 以外`,
    raw`用 \[.*?\] 匹配任意内容`,
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("a padded bracket formula is still math", () => {
  expect(normalizeMathMarkdown(raw`其中 \[ x \] 表示变量。`)).toBe(
    raw`其中 $$x$$ 表示变量。`,
  );
});

test("a bare LaTeX environment on its own lines is wrapped in a display block", () => {
  const body = "\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}";
  expect(normalizeMathMarkdown(body)).toBe("$$\n" + body + "\n$$");
});

test("bare environments inside list items keep the list indentation", () => {
  expect(
    normalizeMathMarkdown(
      "- 推导：\n  \\begin{aligned}\n  a &= b \\\\\n  \\end{aligned}\n- 下一项",
    ),
  ).toBe(
    "- 推导：\n  $$\n  \\begin{aligned}\n  a &= b \\\\\n  \\end{aligned}\n  $$\n- 下一项",
  );
});

test("text after a bare environment moves to the next line", () => {
  expect(
    normalizeMathMarkdown(
      "\\begin{aligned} a &= b \\\\ \\end{aligned} 其中 a 为常数\n后续",
    ),
  ).toBe(
    "$$\n\\begin{aligned} a &= b \\\\ \\end{aligned}\n$$\n其中 a 为常数\n后续",
  );
  expect(
    normalizeMathMarkdown(
      "\\begin{aligned}\na &= b\n\\end{aligned} 其中 a 为常数\n后续",
    ),
  ).toBe(
    "$$\n\\begin{aligned}\na &= b\n\\end{aligned}\n$$\n其中 a 为常数\n后续",
  );
});

test("a bare environment on a list item line stays inside the item", () => {
  expect(
    normalizeMathMarkdown(
      "- \\begin{aligned} a &= b \\\\ \\end{aligned}\n- 下一项",
    ),
  ).toBe("- $$\n  \\begin{aligned} a &= b \\\\ \\end{aligned}\n  $$\n- 下一项");
  expect(
    normalizeMathMarkdown(
      "- \\begin{aligned}\na &= b\n\\end{aligned}\n- 下一项",
    ),
  ).toBe(
    "- $$\n  \\begin{aligned}\n  a &= b\n  \\end{aligned}\n  $$\n- 下一项",
  );
});

test("a bare environment inside a sentence stays as written", () => {
  const content = raw`所以 \begin{pmatrix} a \\ b \end{pmatrix} 成立`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

test("unclosed delimiters stay as written", () => {
  for (const content of [
    raw`所以 \(x^2 + y`,
    raw`公式：\[`,
    "公式：\\[\nx = 1\n\n下一段",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

// ---- 问题 2：公式块写法不规范 ---------------------------------------------

test("a display opener attached to text moves to its own line", () => {
  expect(normalizeMathMarkdown("- 公式：$$\nx = 1\n$$\n- 下一项")).toBe(
    "- 公式：\n  $$\n  x = 1\n  $$\n- 下一项",
  );
  expect(normalizeMathMarkdown("> 公式：$$\n> x = 1\n> $$\n> 后续")).toBe(
    "> 公式：\n> $$\n> x = 1\n> $$\n> 后续",
  );
  expect(normalizeMathMarkdown("> 公式：$$\nx = 1\n$$\n后续")).toBe(
    "> 公式：\n> $$\n> x = 1\n> $$\n后续",
  );
});

test("formula lines are kept inside the opener's list item", () => {
  expect(normalizeMathMarkdown("- 公式：\n  $$\nx = 1\n  $$\n- 下一项")).toBe(
    "- 公式：\n  $$\n  x = 1\n  $$\n- 下一项",
  );
});

test("a display closer on the content line moves to its own line", () => {
  expect(normalizeMathMarkdown("公式：$$\nx = 1 $$")).toBe(
    "公式：\n$$\nx = 1\n$$",
  );
  expect(normalizeMathMarkdown("- 公式：$$\nx = 1 $$\n- 下一项")).toBe(
    "- 公式：\n  $$\n  x = 1\n  $$\n- 下一项",
  );
});

test("text after a display closer moves to the next line", () => {
  expect(
    normalizeMathMarkdown("公式：\n$$\nx = 1\n$$ 其中 x 为实数\n后续"),
  ).toBe("公式：\n$$\nx = 1\n$$\n其中 x 为实数\n后续");
});

test("content on the opening fence line moves to the next line", () => {
  expect(normalizeMathMarkdown("$$ x = 1\n$$")).toBe("$$\nx = 1\n$$");
  expect(normalizeMathMarkdown("- 公式：$$ x = 1\n  $$\n- 下一项")).toBe(
    "- 公式：\n  $$\n  x = 1\n  $$\n- 下一项",
  );
  expect(normalizeMathMarkdown("$$\\frac{a}{b}\n$$")).toBe(
    "$$\n\\frac{a}{b}\n$$",
  );
});

test("a language tag on the opening fence line stays where it is", () => {
  const content = "$$latex\n\\frac{a}{b}\n$$";
  expect(normalizeMathMarkdown(content)).toBe(content);
});

test("an under- or over-indented display closer gets the opener's indentation", () => {
  expect(
    normalizeMathMarkdown(
      "1. 勾股定理：\n   $$\n   a^2 + b^2 = c^2\n$$\n2. 下一项",
    ),
  ).toBe("1. 勾股定理：\n   $$\n   a^2 + b^2 = c^2\n   $$\n2. 下一项");
  expect(
    normalizeMathMarkdown("- 公式：\n     $$\n     x = 1\n      $$\n- 下一项"),
  ).toBe("- 公式：\n     $$\n     x = 1\n     $$\n- 下一项");
  expect(normalizeMathMarkdown("> 公式：\n> $$\n> x = 1\n$$\n> 后续")).toBe(
    "> 公式：\n> $$\n> x = 1\n> $$\n> 后续",
  );
});

test("a malformed display opener without a closer stays as written", () => {
  for (const content of [
    "- 公式：$$\nx = 1\n- 下一项",
    "公式：$$\nx = 1\n\n下一段",
    "> 公式：$$\n>\n> 后续",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("double-dollar math spanning lines becomes a display block", () => {
  expect(normalizeMathMarkdown("文字 $$a\n+b$$ 文字")).toBe(
    "文字\n$$\na\n+b\n$$\n文字",
  );
});

test("formula blocks keep the prefix of the quote or list they sit in", () => {
  expect(normalizeMathMarkdown("> - 公式：$$\n> x = 1\n> $$\n> - 下一项")).toBe(
    "> - 公式：\n>   $$\n>   x = 1\n>   $$\n> - 下一项",
  );
  expect(normalizeMathMarkdown("10. 公式：$$\nx = 1\n$$\n11. 下一项")).toBe(
    "10. 公式：\n    $$\n    x = 1\n    $$\n11. 下一项",
  );
  expect(normalizeMathMarkdown("- 结论 \\[\nx = 1\n\\]\n- 下一项")).toBe(
    "- 结论\n  $$\n  x = 1\n  $$\n- 下一项",
  );
});

test("inserted line breaks follow the document's line ending style", () => {
  expect(normalizeMathMarkdown("公式：$$\r\nx = 1\r\n$$\r\n后续")).toBe(
    "公式：\r\n$$\r\nx = 1\r\n$$\r\n后续",
  );
});

// ---- 问题 3：单行 $$…$$ 提升 ----------------------------------------------

test("a single-line display formula on its own line becomes a block", () => {
  expect(normalizeMathMarkdown(raw`$$\frac{a}{b} + \sum x_i$$`)).toBe(
    "$$\n" + raw`\frac{a}{b} + \sum x_i` + "\n$$",
  );
  expect(normalizeMathMarkdown(raw`$$E = mc^2 \tag{1}$$`)).toBe(
    "$$\n" + raw`E = mc^2 \tag{1}` + "\n$$",
  );
});

test("inline display-only math is lifted out of its sentence", () => {
  expect(normalizeMathMarkdown(raw`根据 $$E = mc^2 \tag{1}$$ 得。`)).toBe(
    "根据\n$$\n" + raw`E = mc^2 \tag{1}` + "\n$$\n得。",
  );
  expect(
    normalizeMathMarkdown(
      raw`根据 $\begin{equation} x = 1 \end{equation}$ 得。`,
    ),
  ).toBe(
    "根据\n$$\n" + raw`\begin{equation} x = 1 \end{equation}` + "\n$$\n得。",
  );
  expect(
    normalizeMathMarkdown(raw`- 带编号 $$a \tag{1}$$ 公式` + "\n- 下一项"),
  ).toBe("- 带编号\n  $$\n  " + raw`a \tag{1}` + "\n  $$\n  公式\n- 下一项");
});

test("inline double-dollar math surrounded by text stays inline", () => {
  const content = raw`结果 $$x = 1$$ 说明，$$y = 2$$ 亦是。`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

// ---- 问题 4：表格里的竖线 --------------------------------------------------

test("pipes inside table math stay within their cells", () => {
  expect(
    normalizeMathMarkdown(
      "| 条件概率 | 绝对值 |\n| --- | --- |\n| $P(A|B)$ | $|x|$ |",
    ),
  ).toBe(raw`| 条件概率 | 绝对值 |
| --- | --- |
| $P(A\vert B)$ | $\vert x\vert$ |`);
  expect(
    normalizeMathMarkdown(raw`| a | b |
| --- | --- |
| $\left| x \right|$ | $\text{a|b}$ |`),
  ).toBe(raw`| a | b |
| --- | --- |
| $\left\vert x \right\vert$ | $\text{a\textbar b}$ |`);
  expect(normalizeMathMarkdown("| a |\n| --- |\n| \\(P(A|B)\\) |")).toBe(
    raw`| a |
| --- |
| $P(A\vert B)$ |`,
  );
});

test("escaped pipes and array column specs are left alone in tables", () => {
  const content = raw`| a | b |
| --- | --- |
| $P(A\|B)$ | $\begin{array}{|c|} x \end{array}$ |`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

test("pipes in dollar prices never split a table row", () => {
  for (const content of [
    "| 方案 | 价格 | 备注 |\n| --- | --- | --- |\n| 主机 | $19.99 | 测试机 $20/年 |",
    "| 名称 | 价格 | 公式 |\n| --- | --- | --- |\n| 甲 | $5 | $a+b$ |",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("pipes in math outside tables stay as written", () => {
  const content = raw`$P(A|B)$ 和 $|x + 1|$`;
  expect(normalizeMathMarkdown(content)).toBe(content);
});

// ---- 问题 5：\label{} -------------------------------------------------------

test("equation labels are removed inside display blocks", () => {
  expect(normalizeMathMarkdown("$$\n\\label{eq:1} x^2\n$$")).toBe(
    "$$\nx^2\n$$",
  );
  expect(normalizeMathMarkdown("公式：$$\nx^2 \\label{eq:2}\n$$")).toBe(
    "公式：\n$$\nx^2\n$$",
  );
});

test("labels outside display blocks stay as written", () => {
  for (const content of [
    raw`\label{eq:1} 写在公式外`,
    raw`行内 $$x \label{eq:2} y$$ 不处理`,
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

// ---- 不动点 ----------------------------------------------------------------

test("well-formed and unclosed display blocks are returned verbatim", () => {
  for (const content of [
    "公式：\n\n$$\nx = 1\n$$\n\n后续",
    "- 公式：\n\n  $$\n  x = 1\n  $$\n\n- 下一项",
    "1. 勾股定理：\n   $$\n   a^2 + b^2 = c^2\n   $$\n2. 下一项",
    "> 公式：\n> $$\n> x = 1\n> $$\n> 后续",
    "1. 推导：\n   - 第一步：\n\n     $$\n     a = b\n     $$\n   - 第二步\n2. 结束",
    "$$asciimath\nx < y\n$$",
    "$$\na = b\n\nc = d\n$$",
    "根据题意\n$$\n\\frac{a}{b}",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("content that needs no math fix is returned as the same string", () => {
  for (const content of [
    "普通文本，没有公式。",
    "**加粗**、`代码`、价格 $19.99 和 [链接](https://example.com/a|b)。",
    "双美元行内公式 $$y+1$$ 和数字公式 $2+2$。",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
});

test("normalizing twice gives the same result", () => {
  for (const content of [
    "> - 公式：$$\n> x = 1\n> $$\n> - 下一项",
    "$$ x = 1\n$$\n\n后续",
    "公式：\n$$\nx = 1\n$$ 其中 x 为实数\n后续",
    "- 公式：$$ x = 1\n  $$\n- 下一项",
    "所以 \\[a + b\\] 成立。",
    "| a | b |\n| --- | --- |\n| $P(A|B)$ | \\(x\\) |",
    raw`根据 $\begin{equation} x = 1 \end{equation}$ 得。`,
    "给定 \\(Q\\)：\n\n\\[\n\\frac{a}{b}\n\\]\n\n其中 \\(N\\)。",
  ]) {
    const once = normalizeMathMarkdown(content);
    expect(normalizeMathMarkdown(once)).toBe(once);
  }
});

test("a stray display opener followed by many lines is left alone", () => {
  const content = [
    "$$",
    ...Array.from({ length: 60 }, (_, at) => `第 ${at} 行说明文字。`),
    "结束。",
  ].join("\n");
  expect(normalizeMathMarkdown(content)).toBe(content);
  expect(withholdIncompleteMath(content)).toBe(content);
});

test("text between two inline code spans is still scanned", () => {
  expect(normalizeMathMarkdown("用 `a` 和 \\(x\\) 与 `b` 说明。")).toBe(
    "用 `a` 和 $x$ 与 `b` 说明。",
  );
  expect(
    normalizeMathMarkdown("用 `$$` 和 `\\(x\\)` 说明，行内公式 \\(y\\)。"),
  ).toBe("用 `$$` 和 `\\(x\\)` 说明，行内公式 $y$。");
  expect(
    normalizeMathMarkdown("- `a` 和 \\(x\\)\n- `b` 与 \\(y\\)\n- 结束"),
  ).toBe("- `a` 和 $x$\n- `b` 与 $y$\n- 结束");
});

test("a dollar sign inside parenthesis math keeps the formula intact", () => {
  expect(normalizeMathMarkdown(raw`价格 \$5，公式 \(x\$y\) 不太对。`)).toBe(
    raw`价格 \$5，公式 $$x\$y$$ 不太对。`,
  );
  expect(normalizeMathMarkdown(raw`\(a\)\(x\$y\)$z$`)).toBe(
    raw`$a$ $$x\$y$$ $z$`,
  );
});

test("link destinations and autolinks are left as written", () => {
  for (const content of [
    raw`[Agent](https://en.wikipedia.org/wiki/Agent_\(software\))`,
    raw`[x](https://example.com/agents\(2024\))`,
    raw`![图](https://example.com/a_\(b\).png "标题 \(c\)")`,
    raw`见 <https://example.com/\(x\)> 链接。`,
    "[a]: https://example.com/\\(x\\)",
  ]) {
    expect(normalizeMathMarkdown(content)).toBe(content);
  }
  expect(
    normalizeMathMarkdown(
      "[a]: https://example.com/\\(x\\)\n\n[a] 与 \\(y\\)。",
    ),
  ).toBe("[a]: https://example.com/\\(x\\)\n\n[a] 与 $y$。");
  expect(
    normalizeMathMarkdown(raw`见 https://example.com/\(x\) 与 \(y\)。`),
  ).toBe(raw`见 https://example.com/\(x\) 与 $y$。`);
  expect(
    normalizeMathMarkdown(
      raw`[关于 \(x\) 的说明](https://example.com/a) 与 \(y\)`,
    ),
  ).toBe(raw`[关于 $x$ 的说明](https://example.com/a) 与 $y$`);
});

test("a price followed by fullwidth punctuation stays literal", () => {
  expect(normalizeMathMarkdown("¥100、$5、\\(x\\)、$10、\\(y\\)。")).toBe(
    "¥100、$5、$x$、$10、$y$。",
  );
});

test("fenced blocks and inline code are never rewritten", () => {
  const fenced = [
    "```latex",
    raw`\(x\) 和 \[y\]`,
    "$$ \\label{eq:1} $$",
    "```",
  ].join("\n");
  expect(normalizeMathMarkdown(fenced)).toBe(fenced);
  const indented = [
    "- 示例：",
    "    ```latex",
    raw`    \(x\)`,
    "    ```",
    raw`- 后续 \(y\)`,
  ].join("\n");
  expect(normalizeMathMarkdown(indented)).toBe(
    indented.replace(raw`\(y\)`, "$y$"),
  );
  const quoted = ["> ```latex", raw`> \(x\)`, "> ```"].join("\n");
  expect(normalizeMathMarkdown(quoted)).toBe(quoted);
  expect(normalizeMathMarkdown("用 `\\(x\\)` 和 `$$` 说明。")).toBe(
    "用 `\\(x\\)` 和 `$$` 说明。",
  );
});

// ---- 问题 6：流式期间暂缓渲染 ----------------------------------------------

test("streaming withholds a trailing unclosed formula", () => {
  expect(withholdIncompleteMath("$$\n\\frac{a}{b")).toBe("");
  expect(withholdIncompleteMath("根据题意\n$$\n\\frac{a}{b")).toBe(
    "根据题意\n",
  );
  expect(withholdIncompleteMath("公式：\\[\nx = 1")).toBe("公式：");
  expect(withholdIncompleteMath(raw`所以 \(x^2 + y`)).toBe("所以 ");
  expect(withholdIncompleteMath("- 公式：$$\nx = 1")).toBe("- 公式：");
});

test("streaming shows a formula as soon as it closes", () => {
  for (const content of [
    "$$\n\\frac{a}{b}\n$$\n后续",
    "所以 $$x$$ 是",
    raw`所以 \(x^2\) 成立`,
    "公式：\\[\nx = 1\n\\]",
    "- 公式：$$\nx = 1 $$",
  ]) {
    expect(withholdIncompleteMath(content)).toBe(content);
  }
});

test("streaming never withholds a lone single dollar", () => {
  const content = "运费 $10。";
  expect(withholdIncompleteMath(content)).toBe(content);
});

test("streaming ignores delimiters inside code", () => {
  for (const content of ["```latex\n$$\nx", "用 `$$` 说明，以及 `\\(x\\)`"]) {
    expect(withholdIncompleteMath(content)).toBe(content);
  }
});

test("a malformed opener followed by a block boundary is not withheld", () => {
  for (const content of ["- 公式：$$\nx\n\n后续", "公式：\\[\nx\n\n后续"]) {
    expect(withholdIncompleteMath(content)).toBe(content);
  }
});

test("withholding a streamed prefix only ever drops its tail", () => {
  const document = [
    "FlashAttention 更快。给定 \\(Q\\)、\\(K\\)，",
    "",
    "\\[",
    "\\mathrm{Attention}(Q,K,V)",
    "\\]",
    "",
    "$$",
    "a &= b \\\\",
    "c &= d",
    "$$",
    "",
    "- 公式：$$",
    "x = 1",
    "$$",
    "- 下一项",
    "",
    "| 条件概率 |",
    "| --- |",
    "| \\(P(A|B)\\) |",
    "",
    "结束 \\(x\\)。",
  ].join("\n");
  for (let end = 0; end <= document.length; end++) {
    const prefix = document.slice(0, end);
    expect(document.startsWith(withholdIncompleteMath(prefix))).toBe(true);
  }
});
