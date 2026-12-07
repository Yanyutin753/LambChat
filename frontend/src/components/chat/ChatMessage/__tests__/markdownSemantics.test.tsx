/** @vitest-environment jsdom */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { MarkdownContent } from "../MarkdownContent";

afterEach(cleanup);

test.each([
  "一个月 81~108 块，一年 985~1314 块。",
  "108~144 度，×0.75 就是 81~108 元/月。",
  "日常 150~200W，能往 130~150W 靠。",
  "一个月 81～108 块，一年 985～1314 块。",
  "~普通文本~",
])("Markdown preserves literal tildes in %s", (content) => {
  const { container } = render(<MarkdownContent content={content} />);
  expect(container.querySelector("del")).toBeNull();
  expect(container).toHaveTextContent(content);
});

test("Markdown keeps double-tilde strikethrough next to Chinese text", () => {
  const { container } = render(
    <MarkdownContent content="原价~~（已作废）~~，现价 81~108 元，功耗 130~150W。" />,
  );
  expect(container.querySelectorAll("del")).toHaveLength(1);
  expect(container.querySelector("del")).toHaveTextContent("（已作废）");
  expect(container).toHaveTextContent("现价 81~108 元，功耗 130~150W。");
});

test("ordered Markdown lists preserve their starting number", () => {
  render(
    <MarkdownContent
      content={"3. Review the results\n4. Publish the report"}
    />,
  );
  expect(screen.getByRole("list")).toHaveAttribute("start", "3");
});

test("Markdown tables preserve numeric column alignment", () => {
  render(
    <MarkdownContent
      content={
        "| Name | Size | Status |\n| :--- | ---: | :---: |\n| Cache | 3.3G | Ready |"
      }
    />,
  );
  expect(screen.getByRole("columnheader", { name: "Size" })).toHaveStyle({
    textAlign: "right",
  });
  expect(screen.getByRole("cell", { name: "3.3G" })).toHaveStyle({
    textAlign: "right",
  });
  expect(screen.getByRole("cell", { name: "Ready" })).toHaveStyle({
    textAlign: "center",
  });
});

test("dollar prices in Chinese prose keep their text and Markdown emphasis", () => {
  const content = [
    "**这台（2GB Ryzen/i9，$19.99/年）本身价格确实便宜。** $20/年跑测试机可以。",
    "开盘价只到 **11/27 23:59 EST**，之后**每天涨 $1**，11/30 结束。",
    "要买的话趁今天（11/26）还是开盘价，**明天午夜 EST 起每天 +$1**；$49.99 那档到 11/30 会变 $52.99。",
  ].join("\n\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(container.querySelector(".katex")).toBeNull();
  expect(
    screen.getByText("这台（2GB Ryzen/i9，$19.99/年）本身价格确实便宜。")
      .tagName,
  ).toBe("STRONG");
  expect(screen.getByText("每天涨 $1").tagName).toBe("STRONG");
  expect(screen.getByText("明天午夜 EST 起每天 +$1").tagName).toBe("STRONG");
  expect(container).toHaveTextContent("；$49.99 那档到 11/30 会变 $52.99。");
});

test("dollar prices stay literal in headings, tables and lists", () => {
  const content = [
    "## $50/年可以买到 $49.99 的方案",
    "| 方案 | 价格 |",
    "| --- | --- |",
    "| 主机 | **$19.99**（原价 $24.99） |",
    "",
    "- 预算 $50，实付 **$47.98**",
  ].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(container.querySelector(".katex")).toBeNull();
  expect(
    screen.getByRole("heading", { name: "$50/年可以买到 $49.99 的方案" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("cell", { name: "$19.99（原价 $24.99）" }),
  ).toBeInTheDocument();
  expect(screen.getByRole("listitem")).toHaveTextContent(
    "预算 $50，实付 $47.98",
  );
});

test("Markdown retains inline and display math alongside dollar prices", () => {
  const content = [
    "价格 $19.99，公式 $x^2$，再付 $20。",
    "双美元行内公式 $$y+1$$ 和数字公式 $2+2$。",
    "",
    "$$",
    "z^3",
    "$$",
    "",
    "代码 `$19.99 $20`，转义 \\$30，链接 [账单](https://example.com/$40)。",
  ].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(
    Array.from(
      container.querySelectorAll("annotation"),
      (node) => node.textContent,
    ),
  ).toEqual(["x^2", "y+1", "2+2", "z^3"]);
  expect(container.querySelector(".katex-display")).toBeInTheDocument();
  expect(container.querySelector("code")).toHaveTextContent("$19.99 $20");
  expect(container).toHaveTextContent("转义 $30");
  expect(screen.getByRole("link", { name: "账单" })).toHaveAttribute(
    "href",
    "https://example.com/$40",
  );
});

test("single-dollar math requires non-whitespace next to both delimiters", () => {
  const content = [
    "Text $ x$.",
    "Text $y $.",
    "The fee is $ and the formula is $x^2$.",
    "Prices range from $20,000 to $30,000.",
    "Double-dollar math keeps spaces: $$ y^2 $$.",
  ].join("\n\n");
  const { container } = render(<MarkdownContent content={content} />);
  expect(
    Array.from(
      container.querySelectorAll("annotation"),
      (node) => node.textContent,
    ),
  ).toEqual(["x^2", "y^2"]);
  expect(container).toHaveTextContent("Text $ x$.");
  expect(container).toHaveTextContent("Text $y $.");
  expect(container).toHaveTextContent("Prices range from $20,000 to $30,000.");
});

const mathSources = (container: HTMLElement) =>
  Array.from(
    container.querySelectorAll("annotation"),
    (node) => node.textContent,
  );

test("LaTeX bracket delimiters render as math", () => {
  const { container } = render(
    <MarkdownContent
      content={String.raw`行内公式 \(x^2\)，块内公式 \[y = 1\]。`}
    />,
  );

  expect(mathSources(container)).toEqual(["x^2", "y = 1"]);
  expect(container.textContent).not.toContain("\\(");
});

test("escaped brackets glued to a name keep their text", () => {
  const content = String.raw`用 arr\[i\] 访问元素。`;
  const { container } = render(<MarkdownContent content={content} />);

  expect(container.querySelector(".katex")).toBeNull();
  expect(container.textContent).toBe("用 arr[i] 访问元素。");
});

test("escaped parentheses in a link destination keep the URL", () => {
  const content = String.raw`[文档](https://example.com/agents\(2024\))`;
  const { container } = render(<MarkdownContent content={content} />);

  expect(screen.getByRole("link", { name: "文档" })).toHaveAttribute(
    "href",
    "https://example.com/agents(2024)",
  );
  expect(container.querySelector(".katex")).toBeNull();
});

test("a price followed by fullwidth punctuation does not pair with the next formula", () => {
  const content = "¥100、$5、\\(x\\)、$10、\\(y\\)。";
  const { container } = render(<MarkdownContent content={content} />);

  expect(mathSources(container)).toEqual(["x", "y"]);
  expect(container.textContent).toContain("¥100、$5、");
  expect(container.textContent).toContain("、$10、");
});

test("an escaped dollar inside a formula renders", () => {
  const { container } = render(
    <MarkdownContent content={String.raw`公式 \(x\$y\)。`} />,
  );

  expect(mathSources(container)).toEqual([String.raw`x\$y`]);
  expect(container.querySelector(".katex-error")).toBeNull();
});

test("adjacent inline code spans keep their content", () => {
  const content = "用 `$$` 和 `\\(x\\)` 说明，行内公式 \\(y\\)。";
  const { container } = render(<MarkdownContent content={content} />);

  expect(
    Array.from(container.querySelectorAll("code"), (n) => n.textContent),
  ).toEqual(["$$", "\\(x\\)"]);
  expect(mathSources(container)).toEqual(["y"]);
});

test("GPT-style bracket formulas all render", () => {
  const display = [
    String.raw`\mathrm{Attention}(Q,K,V)`,
    String.raw`\mathrm{softmax}\left(\frac{QK^\top}{\sqrt{d}}\right)V`,
  ];
  const content = [
    "FlashAttention 是一种更省显存、通常也更快的注意力计算方法。它不改变注意力公式的结果（在数学上等价；实际浮点计算会有微小误差），主要改变的是计算顺序和数据读写方式。",
    "",
    "先看普通注意力",
    "",
    String.raw`给定查询 \(Q\)、键 \(K\)、值 \(V\)，注意力计算为：`,
    "",
    "\\[",
    ...display,
    "\\]",
    "",
    String.raw`其中 \(QK^\top\) 会产生一个 \(N\times N\) 的注意力分数矩阵，\(N\) 是序列长度。`,
  ].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(container.querySelector(".katex-error")).toBeNull();
  expect(mathSources(container)).toEqual([
    "Q",
    "K",
    "V",
    display.join("\n"),
    String.raw`QK^\top`,
    String.raw`N\times N`,
    "N",
  ]);
});

test("display math attached to a list item no longer swallows the next item", () => {
  const content = ["- 公式：$$", "x = 1", "$$", "- 下一项"].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(mathSources(container)).toEqual(["x = 1"]);
  expect(container.querySelector(".katex-display")).toBeInTheDocument();
  expect(screen.getAllByRole("listitem")).toHaveLength(2);
  expect(screen.getAllByRole("listitem")[1]).toHaveTextContent("下一项");
});

test("display math attached to a quote line no longer swallows the text after it", () => {
  const content = ["> 公式：$$", "> x = 1", "> $$", "> 后续"].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(mathSources(container)).toEqual(["x = 1"]);
  expect(container.querySelector("blockquote")).toHaveTextContent("后续");
});

test("display math inside a quoted list keeps both items", () => {
  const content = ["> - 公式：$$", "> x = 1", "> $$", "> - 下一项"].join("\n");
  const { container } = render(<MarkdownContent content={content} />);

  expect(mathSources(container)).toEqual(["x = 1"]);
  const items = screen.getAllByRole("listitem");
  expect(items).toHaveLength(2);
  expect(items[1]).toHaveTextContent("下一项");
});

test("no streamed frame ever shows a KaTeX parse error", () => {
  const document =
    "根据题意，分式为\n$$\n\\frac{a}{b} + \\sqrt{x}\n$$\n\n其中 \\(x > 0\\)。\n\n- 公式：$$\ny = 2\n$$\n- 下一项";

  for (let end = 0; end <= document.length; end++) {
    const { container, unmount } = render(
      <MarkdownContent content={document.slice(0, end)} isStreaming />,
    );
    expect(container.querySelector(".katex-error")).toBeNull();
    unmount();
  }
});

test("tagged single-line display math renders as a block without errors", () => {
  const { container } = render(
    <MarkdownContent content={String.raw`$$E = mc^2 \tag{1}$$`} />,
  );

  expect(mathSources(container)).toEqual([String.raw`E = mc^2 \tag{1}`]);
  expect(container.querySelector(".katex-display")).toBeInTheDocument();
  expect(container.querySelector(".katex-error")).toBeNull();
});

test("pipes inside table math stay within their cells", () => {
  const content = "| 条件概率 | 绝对值 |\n| --- | --- |\n| $P(A|B)$ | $|x|$ |";
  const { container } = render(<MarkdownContent content={content} />);

  expect(screen.getAllByRole("cell")).toHaveLength(2);
  expect(mathSources(container)).toEqual([
    String.raw`P(A\vert B)`,
    String.raw`\vert x\vert`,
  ]);
});

test("bracket delimiters converted inside a table cell keep their pipe", () => {
  const content = "| 条件概率 |\n| --- |\n| \\(P(A|B)\\) |";
  const { container } = render(<MarkdownContent content={content} />);

  expect(screen.getAllByRole("cell")).toHaveLength(1);
  expect(mathSources(container)).toEqual([String.raw`P(A\vert B)`]);
});

test("equation labels no longer render as red text", () => {
  const { container } = render(
    <MarkdownContent
      content={"$$\n\\begin{align}\\label{eq:1} a &= b \\end{align}\n$$"}
    />,
  );

  expect(mathSources(container)).toEqual([
    String.raw`\begin{align} a &= b \end{align}`,
  ]);
  expect(container.querySelector(".katex-error")).toBeNull();
});

test("text after a bare environment is not swallowed by the formula", () => {
  const formula = String.raw`\begin{aligned} a &= b \\ \end{aligned}`;
  const { container } = render(
    <MarkdownContent content={formula + " 其中 a 为常数\n\n后续段落。"} />,
  );

  expect(mathSources(container)).toEqual([formula]);
  expect(container.querySelector(".katex-display")).toBeInTheDocument();
  expect(container.querySelector(".katex-error")).toBeNull();
  expect(container.textContent).toContain("其中 a 为常数");
  expect(container.textContent).toContain("后续段落。");
});

test("a dollar price in Chinese prose does not pair with the next formula", () => {
  const content =
    "售价 $19.99，数量为\\(x\\)件，收益 $\\text{利润} > 0$ 元。变量 $中文$ 的值。";
  const { container } = render(<MarkdownContent content={content} />);

  expect(mathSources(container)).toEqual(["x", String.raw`\text{利润} > 0`]);
  expect(container.textContent).toContain("售价 $19.99，数量为");
  expect(container.textContent).toContain("变量 $中文$ 的值。");
});

test("streaming withholds a trailing unclosed formula until it closes", () => {
  const partial = "根据题意，分式为\n$$\n\\frac{a}{b";
  const { container, rerender } = render(
    <MarkdownContent content={partial} isStreaming />,
  );

  expect(container.textContent).toBe("根据题意，分式为");
  expect(container.querySelector(".katex-error")).toBeNull();

  rerender(<MarkdownContent content={`${partial}}\n$$`} isStreaming />);

  expect(
    container.querySelector(".katex-display annotation"),
  ).toHaveTextContent("\\frac{a}{b}");
  expect(container.querySelector(".katex-error")).toBeNull();
});

test("finished messages render an unclosed formula as written", () => {
  const { container } = render(
    <MarkdownContent content={"根据题意\n$$\n\\frac{a}{b"} />,
  );

  expect(container.querySelector(".katex-error")).not.toBeNull();
});

test("KaTeX parse errors and unknown commands use the theme error color", () => {
  const { container } = render(
    <MarkdownContent content={String.raw`$\tag{1}$ 和 $\foo{x}$`} />,
  );

  const colored = Array.from(
    container.querySelectorAll<HTMLElement>(".katex [style]"),
  ).filter((node) => node.getAttribute("style")?.includes("color:"));
  expect(colored.length).toBeGreaterThan(1);
  expect(container.querySelector(".katex-error")).not.toBeNull();
  for (const node of colored) {
    expect(node.getAttribute("style")).toContain("color: var(--theme-error)");
  }
});
