import { acceptsSingleDollarMath } from "../../common/markdownRemarkPlugins";

// remark-math only reads `$…$` and `$$…$$`, and treats `$$` like a fence that
// has to sit on its own lines. Models write `\(…\)`, `\[…\]`, bare `\begin{…}`
// and looser `$$` blocks, so the source is rewritten into that one shape right
// before parsing. Rendering only: storage, copy and export keep the raw text.

const MATH_SYNTAX = /\\[([]|\$\$|\\begin\{|\|/;
const PLACEHOLDER_CHARS = /[\u{F0000}-\u{F001F}]/u;
const PLACEHOLDER = /\u{F0000}[\u{F0010}-\u{F0019}]+\u{F0001}/gu;
const ONLY_PLACEHOLDERS = /^(?:\u{F0000}[\u{F0010}-\u{F0019}]+\u{F0001})+$/u;
const CONTAINER_PREFIX = /^([ \t>]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)?)(.*)$/;
const FENCE_OPEN =
  /^([ \t>]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)?)(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE = /^([ \t>]*)(`+|~+)[ \t]*$/;
const LIST_ITEM = /^([ \t>]*)(?:[-*+]|\d{1,9}[.)])[ \t]+/;
const BLANK = /^[>\s]*$/;
// Lines that can only start a new block end any loosely written formula.
const BLOCK_START =
  /^(?:#{1,6}(?:[ \t]|$)|`{3,}|~{3,}|\||<\w|<\/|<!--|[-*_=]{3,}[ \t]*$)/;
// Regex shorthand, a quantified class or group, anchors: a regular expression.
const REGEX_GROUP =
  /\\[dwsDW](?![a-zA-Z])|^\?|\[[^\]\n]*\][+*?{]|\)[+*?{]|\.\*|^\^|\$$|^\{\d+(?:,\d*)?\}$/;
// An escaped bracket or parenthesis right after a name indexes into it.
const INDEXED = /[\w)\]}]/;
// `\tag` and these environments throw unless KaTeX runs in display mode.
const DISPLAY_ONLY =
  /\\tag\*?[ \t]*\{|\\begin[ \t]*\{(align|alignat|gather|equation|split|CD)\*?\}/;
const CITATION_SYNTAX = /[\\^_={}+]/;
const LABEL = /\\label[ \t]*\{[^{}]*\}/g;
// Sticky: these only ever match at the index they are given.
const ENVIRONMENT_NAME = /\\(begin|end)\{([a-zA-Z]+\*?)\}/y;
const COMMAND = /\\[a-zA-Z]+/y;
const COLUMN_SPEC = /\{([a-zA-Z]+\*?)\}(\{[^{}]*\})?/y;
const DELIMITER_KIND = new Map<string, TokenKind>([
  ["(", "parenOpen"],
  [")", "parenClose"],
  ["[", "bracketOpen"],
  ["]", "bracketClose"],
]);
// Inside these commands `\vert` is undefined, so pipes become `\textbar`.
const TEXT_MODE_COMMANDS = new Set([
  "\\hbox",
  "\\mbox",
  "\\text",
  "\\textbf",
  "\\textit",
  "\\textmd",
  "\\textnormal",
  "\\textrm",
  "\\textsf",
  "\\texttt",
  "\\textup",
]);
// Environments whose first brace group is a column layout rather than content.
const SPEC_ENVIRONMENTS = new Set(["array", "darray", "subarray"]);
const KATEX_ENVIRONMENTS = new Set([
  "CD",
  "align",
  "align*",
  "aligned",
  "alignedat",
  "alignat",
  "alignat*",
  "array",
  "Bmatrix",
  "Bmatrix*",
  "bmatrix",
  "bmatrix*",
  "cases",
  "cases*",
  "darray",
  "dcases",
  "dcases*",
  "drcases",
  "drcases*",
  "equation",
  "equation*",
  "gather",
  "gather*",
  "gathered",
  "matrix",
  "matrix*",
  "pmatrix",
  "pmatrix*",
  "rcases",
  "rcases*",
  "smallmatrix",
  "split",
  "subarray",
  "Vmatrix",
  "Vmatrix*",
  "vmatrix",
  "vmatrix*",
]);
// A display block left unclosed for this many lines is not repaired.
const MAX_DISPLAY_LINES = 50;

type Line = { text: string; eol: string };
type Range = [number, number];
type TokenKind =
  | "parenOpen"
  | "parenClose"
  | "bracketOpen"
  | "bracketClose"
  | "display"
  | "begin"
  | "end";

type Token = { kind: TokenKind; start: number; end: number; env?: string };
type MathSpan = { start: number; end: number; delimiter: number };
type Event = { start: number; end: number; token?: Token; span?: MathSpan };
type Closer = { index: number; start: number; end: number };
type Search = Closer | "boundary" | "end";
type Fence = {
  char: string;
  size: number;
  prefix: string;
  column: number;
  root: boolean;
  start: number;
};

/** Replaces `[start, end)` of the protected source, or marks math still open. */
type Construct =
  | { kind: "rewrite"; start: number; end: number; text: string }
  | { kind: "open"; start: number };

type Scan = {
  lines: Line[];
  starts: number[];
  tableLines: boolean[];
  listColumns: number[];
  constructs: Construct[];
  pending: Array<{ index: number; from: number }>;
};

function splitLines(markdown: string): Line[] {
  const lines: Line[] = [];
  let start = 0;
  for (
    let newline = markdown.indexOf("\n");
    newline !== -1;
    newline = markdown.indexOf("\n", start)
  ) {
    const crlf = markdown[newline - 1] === "\r";
    lines.push({
      text: markdown.slice(start, crlf ? newline - 1 : newline),
      eol: crlf ? "\r\n" : "\n",
    });
    start = newline + 1;
  }
  if (start < markdown.length)
    lines.push({ text: markdown.slice(start), eol: "" });
  return lines;
}

function lineStarts(lines: Line[]): number[] {
  const starts: number[] = [];
  lines.reduce((offset, line) => {
    starts.push(offset);
    return offset + line.text.length + line.eol.length;
  }, 0);
  return starts;
}

/** Splits a list marker or quote marker off the start of a line. */
function splitPrefix(text: string): [string, string] {
  const match = CONTAINER_PREFIX.exec(text)!;
  return [match[1], match[2]];
}

/** The same container without its list marker, for the lines below it. */
function continuationPrefix(prefix: string): string {
  return prefix.replace(
    /([-*+]|\d{1,9}[.)])([ \t]+)$/,
    (_match, marker: string, spaces: string) =>
      " ".repeat(marker.length) + spaces,
  );
}

function isCodeLine(text: string): boolean {
  const [, rest] = splitPrefix(text);
  return rest !== "" && ONLY_PLACEHOLDERS.test(rest);
}

function endsOpenMath(text: string): boolean {
  const [, rest] = splitPrefix(text);
  return (
    rest === "" ||
    ONLY_PLACEHOLDERS.test(rest) ||
    BLOCK_START.test(rest) ||
    // A list marker opens a sibling item.
    LIST_ITEM.test(text)
  );
}

/**
 * `\[…\]` without LaTeX is a citation number, an author-year reference, a
 * character class or a regex, not a formula.
 */
function isCitation(body: string): boolean {
  if (
    /^\^?[a-zA-Z0-9\\]*-[a-zA-Z0-9\\]+\??$/.test(body) ||
    REGEX_GROUP.test(body)
  )
    return true;
  if (CITATION_SYNTAX.test(body)) return false;
  return (
    /\d|[.*?|[\]]/.test(body) || (/\s/.test(body) && /[a-zA-Z]{2,}/.test(body))
  );
}

/** Length of the space that opens `text`. */
function leadOut(text: string): number {
  return /^[ \t]*/.exec(text)![0].length;
}

function stripLabel(text: string): string {
  if (!text.includes("\\label")) return text;
  const [prefix] = splitPrefix(text);
  let out = "";
  let cursor = 0;
  for (const match of text.matchAll(LABEL)) {
    const start = match.index;
    const after = start + match[0].length;
    out += text.slice(cursor, start);
    // A label that opens the line takes its separating space with it; between
    // content a single space is kept.
    cursor =
      start === prefix.length
        ? after + /^[ \t]*/.exec(text.slice(after))![0].length
        : text[start - 1] === " " && text[after] === " "
          ? after + 1
          : after;
  }
  const stripped = out + text.slice(cursor);
  return stripped === text ? text : stripped.trimEnd();
}

/** Leading indentation and quote markers, as comparable tokens. */
function prefixTokens(text: string): string[] {
  const tokens: string[] = [];
  const pattern = /[ \t]+|>/y;
  for (let at = 0; at < text.length; ) {
    pattern.lastIndex = at;
    const match = pattern.exec(text)?.[0];
    if (!match) break;
    tokens.push(match);
    at += match.length;
  }
  return tokens;
}

/**
 * Whether a line continues the list item or quote that `continuation`
 * describes.
 */
function continuesContainer(text: string, continuation: string): boolean {
  const line = prefixTokens(text);
  const needed = prefixTokens(continuation);
  // Up to three spaces may precede a quote marker.
  if (needed[0] === ">" && line[0] !== ">" && (line[0]?.length ?? 0) <= 3)
    line.shift();
  return needed.every((token, at) =>
    token === ">"
      ? line[at] === ">"
      : line[at] !== ">" && (line[at]?.length ?? 0) >= token.length,
  );
}

/**
 * Indents a formula line so it stays inside the opener's list item or quote.
 */
function fitContainer(text: string, continuation: string): string {
  if (continuation === "" || continuesContainer(text, continuation))
    return text;
  const quoted =
    continuation.includes(">") && /^[ \t]*>/.test(text)
      ? text.replace(/^[ \t]*>[ \t]*/, "")
      : text.trimStart();
  return continuation + quoted;
}

/** The list item content column in effect on each line; 0 outside any item. */
function listContentColumns(lines: Line[]): number[] {
  const columns: number[] = [];
  let column = 0;
  for (const { text } of lines) {
    const item = LIST_ITEM.exec(text);
    const indent = text.match(/^[ \t>]*/)![0].length;
    if (item) column = item[0].length;
    else if (!BLANK.test(text) && indent < column) column = 0;
    columns.push(column);
  }
  return columns;
}

// ---- literal protection -----------------------------------------------------

function closesFence(text: string, fence: Fence): boolean {
  const match = FENCE_CLOSE.exec(text);
  if (!match || match[2][0] !== fence.char || match[2].length < fence.size)
    return false;
  const markers = (prefix: string) => prefix.replace(/[ \t]/g, "");
  if (markers(match[1]) !== markers(fence.prefix)) return false;
  const column = match[1].length;
  return fence.root
    ? column <= 3
    : column >= fence.column && column <= fence.column + 3;
}

/** Fenced blocks and inline code spans, as source offsets. */
function codeRanges(
  markdown: string,
  lines: Line[],
  starts: number[],
): Range[] {
  const fenced: Range[] = [];
  const listColumns = listContentColumns(lines);
  let fence: Fence | null = null;
  for (let index = 0; index < lines.length; index++) {
    const text = lines[index].text;
    if (fence) {
      if (closesFence(text, fence)) {
        fenced.push([fence.start, starts[index] + text.length]);
        fence = null;
      }
      continue;
    }
    const open = FENCE_OPEN.exec(text);
    if (!open || (open[2][0] === "`" && open[3].includes("`"))) continue;
    const column = open[1].length;
    const listColumn = listColumns[index];
    fence = {
      char: open[2][0],
      size: open[2].length,
      prefix: open[1],
      column,
      // Root fences may be indented up to three spaces; inside a container the
      // closing fence has to line up with the opening one.
      root: !open[1].includes(">") && !(listColumn > 0 && column >= listColumn),
      start: starts[index] + column,
    };
  }
  if (fence) fenced.push([fence.start, markdown.length]);

  const blanks = [0];
  for (let index = 0; index < lines.length; index++)
    blanks[index + 1] = blanks[index] + (BLANK.test(lines[index].text) ? 1 : 0);
  const lineOf = (offset: number) => {
    let low = 0;
    let high = starts.length - 1;
    while (low < high) {
      const middle = (low + high + 1) >> 1;
      if (starts[middle] <= offset) low = middle;
      else high = middle - 1;
    }
    return low;
  };

  // Inline code may span lines, but never a blank line or a fenced block.
  const code: Range[] = [];
  const scan = (from: number, to: number) => {
    let start = from;
    while (start < to) {
      if (markdown[start] !== "`") {
        start++;
        continue;
      }
      let end = start;
      while (markdown[end] === "`") end++;
      let skip = end;
      for (let close = end; close < to; ) {
        if (markdown[close] !== "`") {
          close++;
          continue;
        }
        let after = close;
        while (markdown[after] === "`") after++;
        if (after - close === end - start) {
          if (blanks[lineOf(close)] === blanks[lineOf(start) + 1]) {
            code.push([start, after]);
            // The closing run belongs to this span, not to a next one.
            skip = after;
          }
          break;
        }
        close = after;
      }
      start = skip;
    }
  };
  let regionStart = 0;
  for (const [from, to] of [...fenced, [markdown.length, markdown.length]]) {
    scan(regionStart, from);
    regionStart = to;
  }
  return [...code, ...fenced].sort((a, b) => a[0] - b[0]);
}

const AUTOLINK = /<[a-zA-Z][a-zA-Z0-9+.-]{1,31}:[^<>\s]*>/g;
// GFM links a bare address up to the next whitespace, punctuation included.
const BARE_URL = /(?:https?:\/\/|www\.)[^\s<]+/g;
const DEFINITION = /^ {0,3}\[[^\]]*\]:[ \t]*/;

/** The `)` closing the link destination that opens at `open`; `\(` is an escape. */
function destinationEnd(text: string, open: number): number {
  for (let at = open + 1, depth = 1; at < text.length; at++) {
    const char = text[at];
    if (char === "\\") at++;
    else if (char === "(") depth++;
    else if (char === ")" && --depth === 0) return at;
  }
  return -1;
}

/**
 * Link destinations, autolinks and bare addresses, where `\(` escapes a
 * parenthesis of a URL rather than opening math. Code wins where the two
 * overlap, as it does in the parser.
 */
function literalRanges(
  lines: Line[],
  starts: number[],
  code: Range[],
): Range[] {
  const literals: Range[] = [];
  const overlaps = ([from, to]: Range) =>
    code.some(([start, end]) => from < end && start < to);
  for (let index = 0; index < lines.length; index++) {
    const text = lines[index].text;
    const base = starts[index];
    const add = (from: number, to: number) => {
      const range: Range = [base + from, base + to];
      if (to > from && !overlaps(range)) literals.push(range);
    };
    for (
      let at = text.indexOf("](");
      at !== -1;
      at = text.indexOf("](", at + 1)
    ) {
      const end = destinationEnd(text, at + 1);
      if (end !== -1) add(at + 2, end);
    }
    for (const match of text.matchAll(AUTOLINK))
      add(match.index!, match.index! + match[0].length);
    for (const match of text.matchAll(BARE_URL))
      add(match.index!, match.index! + match[0].length);
    const definition = DEFINITION.exec(text);
    if (definition) {
      const from = definition[0].length;
      const spaced = text.slice(from).search(/\s/);
      const end =
        text[from] === "<"
          ? text.indexOf(">", from) + 1
          : spaced === -1
            ? text.length
            : from + spaced;
      add(from, end);
    }
  }
  return literals;
}

/**
 * Swaps fenced blocks, inline code and link destinations for placeholders no
 * rewrite can touch.
 */
function protectCode(markdown: string): {
  text: string;
  restore(text: string): string;
} {
  const lines = splitLines(markdown);
  const starts = lineStarts(lines);
  const code = codeRanges(markdown, lines, starts);
  const literals = literalRanges(lines, starts, code);
  const originals: string[] = [];
  const encode = (value: string) =>
    String.fromCodePoint(
      0xf0000,
      ...[...String(originals.push(value) - 1)].map(
        (digit) => 0xf0010 + Number(digit),
      ),
      0xf0001,
    );
  let text = "";
  let cursor = 0;
  // Ranges that start inside the previous one are dropped; of two that start
  // together the longer one wins.
  const ranges = [...code, ...literals].sort(
    (a, b) => a[0] - b[0] || b[1] - a[1],
  );
  for (const [start, end] of ranges) {
    if (start < cursor) continue;
    text +=
      markdown.slice(cursor, start) +
      markdown.slice(start, end).split("\n").map(encode).join("\n");
    cursor = end;
  }
  return {
    text: text + markdown.slice(cursor),
    restore: (value) => {
      if (originals.length === 0) return value;
      return value.replace(PLACEHOLDER, (placeholder) => {
        const id = [...placeholder]
          .filter((char) => char >= "\u{F0010}" && char <= "\u{F0019}")
          .map((char) => char.codePointAt(0)! - 0xf0010)
          .join("");
        return originals[Number(id)];
      });
    },
  };
}

// ---- tokens and formulas ----------------------------------------------------

function nextToken(text: string, from: number): Token | null {
  for (let index = from; index < text.length; index++) {
    const char = text[index];
    if (char === "$") {
      let end = index;
      while (text[end] === "$") end++;
      // Only a run of exactly two dollars delimits a block.
      if (end - index === 2) return { kind: "display", start: index, end };
      index = end - 1;
      continue;
    }
    if (char !== "\\") continue;
    ENVIRONMENT_NAME.lastIndex = index;
    const environment = ENVIRONMENT_NAME.exec(text);
    if (environment)
      return {
        kind: environment[1] === "begin" ? "begin" : "end",
        env: environment[2],
        start: index,
        end: index + environment[0].length,
      };
    const kind = DELIMITER_KIND.get(text[index + 1]);
    if (kind) return { kind, start: index, end: index + 2 };
    // `\\` and every other escape: the next character cannot open math.
    index++;
  }
  return null;
}

function nextTokenOf(
  text: string,
  from: number,
  kind: TokenKind,
): Token | null {
  for (
    let token = nextToken(text, from);
    token;
    token = nextToken(text, token.end)
  )
    if (token.kind === kind) return token;
  return null;
}

/** The formulas on one line, paired exactly as the dollar tokenizer does. */
function mathSpans(text: string): MathSpan[] {
  const spans: MathSpan[] = [];
  let start = 0;
  while (start < text.length) {
    if (text[start] === "\\") {
      start += 2;
      continue;
    }
    let end = start;
    while (text[end] === "$") end++;
    if (end === start) {
      start++;
      continue;
    }
    const delimiter = end - start;
    let close = -1;
    for (let index = end; index < text.length && close === -1; ) {
      if (text[index] !== "$") {
        index++;
        continue;
      }
      let after = index;
      while (text[after] === "$") after++;
      // Runs of another size are content, not a closing delimiter.
      if (after - index === delimiter) close = index;
      index = after;
    }
    if (close === -1) {
      start = end;
    } else if (
      delimiter > 1 ||
      acceptsSingleDollarMath(
        text.slice(start + delimiter, close + delimiter),
        close + delimiter < text.length
          ? text.charCodeAt(close + delimiter)
          : null,
      )
    ) {
      spans.push({ start, end: close + delimiter, delimiter });
      start = close + delimiter;
    } else {
      // A rejected pair leaves its closing dollar free to open the next one.
      start = close;
    }
  }
  return spans;
}

function lineEvents(line: string, from: number): Event[] {
  const singles = mathSpans(line).filter((span) => span.delimiter === 1);
  const events: Event[] = singles.map<Event>((span) => ({
    start: span.start,
    end: span.end,
    span,
  }));
  for (
    let token = nextToken(line, from);
    token;
    token = nextToken(line, token.end)
  ) {
    const inside = singles.some(
      (span) => span.start < token.start && token.start < span.end,
    );
    if (!inside) events.push({ start: token.start, end: token.end, token });
  }
  return events.sort((a, b) => a.start - b.start);
}

function isDelimiterRow(text: string): boolean {
  if (!text.includes("|")) return false;
  const cells = text.trim().split("|");
  if (cells[0] === "") cells.shift();
  if (cells[cells.length - 1] === "") cells.pop();
  return (
    cells.length > 0 && cells.every((cell) => /^:?-+:?$/.test(cell.trim()))
  );
}

function findTableLines(lines: Line[]): boolean[] {
  const flags: boolean[] = new Array(lines.length).fill(false);
  const isTableRow = (text: string) =>
    text.includes("|") && !BLANK.test(text) && !isCodeLine(text);
  for (let index = 1; index < lines.length; index++) {
    if (
      flags[index] ||
      isCodeLine(lines[index].text) ||
      !isDelimiterRow(lines[index].text) ||
      !lines[index - 1].text.includes("|")
    )
      continue;
    flags[index - 1] = flags[index] = true;
    for (
      let row = index + 1;
      row < lines.length && isTableRow(lines[row].text);
      row++
    )
      flags[row] = true;
  }
  return flags;
}

/** GFM splits table cells before math is parsed, so a raw pipe ends the cell. */
function protectPipes(tex: string): string {
  if (!tex.includes("|")) return tex;
  let out = "";
  // Whether each open brace group renders in text mode.
  const groups: boolean[] = [];
  let textMode = false;
  for (let index = 0; index < tex.length; ) {
    const char = tex[index];
    if (char === "\\") {
      COMMAND.lastIndex = index;
      const command = COMMAND.exec(tex)?.[0];
      if (!command) {
        // `\|` and other symbol escapes keep their meaning.
        out += tex.slice(index, index + 2);
        index += 2;
        continue;
      }
      out += command;
      index += command.length;
      if (command === "\\begin") {
        COLUMN_SPEC.lastIndex = index;
        const spec = COLUMN_SPEC.exec(tex);
        if (spec && SPEC_ENVIRONMENTS.has(spec[1])) {
          out += spec[0];
          index += spec[0].length;
        }
      } else if (TEXT_MODE_COMMANDS.has(command)) {
        textMode = true;
      }
      continue;
    }
    if (char === "|") {
      // A letter right after the command would be read as part of its name.
      const command = groups[groups.length - 1] ? "\\textbar" : "\\vert";
      out += command + (/[a-zA-Z]/.test(tex[index + 1] ?? "") ? " " : "");
      index++;
      continue;
    }
    if (char === "{")
      groups.push(textMode || groups[groups.length - 1] === true);
    else if (char === "}") groups.pop();
    else if (char !== " " && char !== "\t") textMode = false;
    out += char;
    index++;
  }
  return out;
}

function protectTablePipes(line: string): string {
  const spans = mathSpans(line);
  if (!spans.some((span) => line.slice(span.start, span.end).includes("|")))
    return line;
  let out = "";
  let cursor = 0;
  for (const span of spans) {
    const formula = line.slice(span.start, span.end);
    if (!formula.includes("|")) continue;
    out +=
      line.slice(cursor, span.start) +
      formula.slice(0, span.delimiter) +
      protectPipes(formula.slice(span.delimiter, -span.delimiter)) +
      formula.slice(-span.delimiter);
    cursor = span.end;
  }
  return out + line.slice(cursor);
}

function applyRewrites(
  line: string,
  constructs: Construct[],
  first: number,
  base: number,
): string {
  let text = "";
  let cursor = 0;
  for (const construct of constructs.slice(first)) {
    if (construct.kind !== "rewrite") continue;
    text += line.slice(cursor, construct.start - base) + construct.text;
    cursor = construct.end - base;
  }
  return text + line.slice(cursor);
}

// ---- scanning ----------------------------------------------------------------

/** Finds the delimiter closing a block opened on `opener`. */
function findCloser(
  scan: Scan,
  opener: number,
  kind: TokenKind,
  bounded: boolean,
): Search {
  const { lines, tableLines } = scan;
  const last = Math.min(lines.length, opener + 1 + MAX_DISPLAY_LINES);
  for (let index = opener + 1; index < last; index++) {
    const text = lines[index].text;
    if (bounded && (tableLines[index] || endsOpenMath(text))) return "boundary";
    const singles = mathSpans(text).filter((span) => span.delimiter === 1);
    for (
      let token = nextToken(text, 0);
      token;
      token = nextToken(text, token.end)
    ) {
      const inside = singles.some(
        (span) => span.start < token.start && token.start < span.end,
      );
      if (!inside && token.kind === kind)
        return { index, start: token.start, end: token.end };
    }
  }
  // Running out of lines means the formula is still being written; running
  // into the line limit means it is not a formula block at all.
  return last < lines.length ? "boundary" : "end";
}

function findEnvironmentEnd(
  scan: Scan,
  opener: number,
  token: Token,
): Closer | null {
  const { lines } = scan;
  const matching = (candidate: Token | null) =>
    candidate?.kind === "end" && candidate.env === token.env ? candidate : null;
  const same = matching(nextTokenOf(lines[opener].text, token.end, "end"));
  if (same) return { index: opener, start: same.start, end: same.end };
  const last = Math.min(lines.length, opener + 1 + MAX_DISPLAY_LINES);
  for (let index = opener + 1; index < last; index++) {
    const text = lines[index].text;
    if (endsOpenMath(text)) return null;
    const [prefix] = splitPrefix(text);
    const end = matching(nextToken(text, prefix.length));
    if (end && end.start === prefix.length)
      return { index, start: end.start, end: end.end };
  }
  return null;
}

function scanLine(scan: Scan, index: number, from: number): number {
  const { lines, starts, tableLines, constructs, pending } = scan;
  const { text: line, eol } = lines[index];
  if (isCodeLine(line)) return index;
  const base = starts[index];
  const table = tableLines[index];
  const prefix = splitPrefix(line)[0];
  // A block only lasts while its lines stay inside the opener's list item or
  // quote, so under-indented formula lines are given the container's prefix.
  // Bare indentation at the root needs no such repair.
  const column = scan.listColumns[index];
  const continuation =
    continuationPrefix(prefix) !== prefix ||
    prefix.includes(">") ||
    (column > 0 && prefix.length >= column)
      ? continuationPrefix(prefix)
      : "";
  const newline = eol || "\n";
  const events = lineEvents(line, prefix.length);
  const first = constructs.length;
  let pos = from;

  // Opener events scan the rest of the line for their closer; with no closer
  // found, later openers of the same kind would repeat that whole scan.
  // Queries move forward, so a miss memoized at the earliest position covers
  // the rest; a query before it still scans for real.
  const noCloserPast = new Map<TokenKind, number>();
  const lineCloser = (at: number, kind: TokenKind): Token | null => {
    const exhausted = noCloserPast.get(kind);
    if (exhausted !== undefined && at >= exhausted) return null;
    const close = nextTokenOf(line, at, kind);
    if (!close) noCloserPast.set(kind, at);
    return close;
  };
  // `findCloser` reads only immutable scan state, so one result per kind and
  // bound serves every opener on the line.
  const closerMemo = new Map<string, Search>();
  const lineFindCloser = (kind: TokenKind, bounded: boolean): Search => {
    const key = `${kind}:${bounded}`;
    let found = closerMemo.get(key);
    if (found === undefined) {
      found = findCloser(scan, index, kind, bounded);
      closerMemo.set(key, found);
    }
    return found;
  };

  const rewrite = (start: number, end: number, text: string) =>
    constructs.push({ kind: "rewrite", start, end, text });
  const charBefore = (col: number) => {
    const last = constructs[constructs.length - 1];
    if (last?.kind === "rewrite" && last.end === base + col)
      return last.text.at(-1)!;
    return col > 0 ? line[col - 1] : "\n";
  };

  /**
   * Puts a `$$` opener and its closer on their own lines inside the container.
   */
  const block = (
    openCol: number,
    // Same-line content after the opener; `null` marks a fence meta string.
    lead: string | null,
    closer: Closer | null,
  ): void => {
    const before = line.slice(prefix.length, openCol).trimEnd();
    const meta = lead === null;
    let text = meta ? "" : before ? newline + continuation + "$$" : "$$";
    if (lead) text += newline + continuation + lead;
    const last = closer?.index ?? index;
    for (let row = index + 1; row < last; row++)
      text += newline + fitContainer(stripLabel(lines[row].text), continuation);
    let end = base + line.length;
    if (closer) {
      const closerLine = lines[closer.index].text;
      const content = closerLine.slice(0, closer.start);
      // A closer at the content start owns its line; otherwise the text
      // before it is the last content line.
      if (closer.start !== splitPrefix(closerLine)[0].length)
        text += newline + fitContainer(content.trimEnd(), continuation);
      text += newline + continuation + "$$";
      const trailing = closerLine.slice(closer.end);
      const indent = trailing.length - trailing.trimStart().length;
      if (trailing.trim()) {
        text += newline + continuation;
        pending.push({ index: closer.index, from: closer.end + indent });
      }
      end = starts[closer.index] + closer.end + indent;
    } else {
      text += newline + continuation + "$$";
    }
    // A fence meta string stays on the opening line; only what follows it is
    // rewritten.
    rewrite(
      meta ? base + line.length : base + prefix.length + before.length,
      end,
      text,
    );
  };

  /** Lifts inline math that only renders in display mode out of its sentence. */
  const lift = (openCol: number, body: string, closeEnd: number): number => {
    const before = line.slice(prefix.length, openCol).trimEnd();
    // The words after the formula reach as far as the next delimiter on the
    // line.
    const residualEnd =
      events.find((event) => event.start >= closeEnd)?.start ?? line.length;
    const trailing = line.slice(closeEnd, residualEnd);
    const indent = trailing.length - trailing.trimStart().length;
    const residual = trailing.trim();
    rewrite(
      base + prefix.length + before.length,
      base + closeEnd + indent,
      (before ? newline + continuation : "") +
        "$$" +
        newline +
        continuation +
        body.trim() +
        newline +
        continuation +
        "$$" +
        (residual ? newline + continuation : ""),
    );
    return residual ? closeEnd + indent : residualEnd;
  };

  for (let at = 0; at < events.length; at++) {
    const event = events[at];
    if (event.start < pos) continue;
    const token = event.token;
    if (!token) {
      const body = line.slice(event.start + 1, event.end - 1);
      if (!table && DISPLAY_ONLY.test(body))
        pos = lift(event.start, body, event.end);
      continue;
    }
    if (
      (token.kind === "parenOpen" || token.kind === "bracketOpen") &&
      INDEXED.test(charBefore(token.start))
    ) {
      pos = token.end;
      continue;
    }
    switch (token.kind) {
      case "parenOpen": {
        const close = lineCloser(token.end, "parenClose");
        const body = close ? line.slice(token.end, close.start) : "";
        if (!close || !body || REGEX_GROUP.test(body)) {
          if (!close && index === lines.length - 1)
            constructs.push({ kind: "open", start: base + token.start });
          else pos = token.end;
          continue;
        }
        // A dollar inside the formula would close single-dollar math early.
        const dollars = body.includes("$") ? "$$" : "$";
        rewrite(
          base + token.start,
          base + close.end,
          (charBefore(token.start) === "$" ? " " : "") +
            dollars +
            body.trim() +
            dollars +
            (line[close.end] === "$" ? " " : ""),
        );
        pos = close.end;
        continue;
      }
      case "parenClose":
      case "bracketClose":
      case "end":
        pos = token.end;
        continue;
      case "bracketOpen": {
        const close = lineCloser(token.end, "bracketClose");
        if (close) {
          const body = line.slice(token.end, close.start);
          if (isCitation(body)) pos = token.end;
          else if (
            token.start === prefix.length &&
            !line.slice(close.end).trim() &&
            !table
          ) {
            block(token.start, body.trim(), null);
            pos = close.end;
          } else {
            rewrite(
              base + token.start,
              base + close.end,
              (charBefore(token.start) === "$" ? " " : "") +
                "$$" +
                body.trim() +
                "$$" +
                (line[close.end] === "$" ? " " : ""),
            );
            pos = close.end;
          }
          continue;
        }
        if (table) {
          pos = token.end;
          continue;
        }
        const closer = lineFindCloser("bracketClose", true);
        if (closer === "boundary" || closer === "end") {
          if (closer === "end")
            constructs.push({ kind: "open", start: base + token.start });
          else pos = token.end;
          continue;
        }
        block(token.start, line.slice(token.end).trim(), closer);
        return closer.index;
      }
      case "begin": {
        if (
          table ||
          token.start !== prefix.length ||
          !KATEX_ENVIRONMENTS.has(token.env ?? "")
        ) {
          pos = token.end;
          continue;
        }
        const end = findEnvironmentEnd(scan, index, token);
        if (!end) {
          pos = token.end;
          continue;
        }
        // A closing fence has to sit on its own line, so whatever follows the
        // environment moves to the next one.
        if (end.index === index) {
          const tail = line.slice(end.end);
          rewrite(
            base + token.start,
            base + end.end + leadOut(tail),
            "$$" +
              newline +
              continuation +
              stripLabel(line.slice(token.start, end.end)) +
              newline +
              continuation +
              "$$" +
              (tail.trim() ? newline + continuation : ""),
          );
          pos = end.end + leadOut(tail);
          continue;
        }
        const closing = fitContainer(
          lines[end.index].text.slice(0, end.end),
          continuation,
        );
        const endPrefix = splitPrefix(closing)[0];
        const tail = lines[end.index].text.slice(end.end);
        let text =
          "$$" + newline + continuation + stripLabel(line.slice(token.start));
        for (let row = index + 1; row < end.index; row++)
          text +=
            newline + fitContainer(stripLabel(lines[row].text), continuation);
        text +=
          newline +
          stripLabel(closing) +
          newline +
          endPrefix +
          "$$" +
          (tail.trim() ? newline + endPrefix : "");
        const endAt = end.end + leadOut(tail);
        rewrite(base + token.start, starts[end.index] + endAt, text);
        if (tail.trim()) pending.push({ index: end.index, from: endAt });
        return end.index;
      }
      case "display": {
        const ownLine = token.start === prefix.length;
        const close = lineCloser(token.end, "display");
        if (close) {
          const body = line.slice(token.end, close.start);
          // Alone on its line the formula is a block; between words it stays
          // inline unless it only renders in display mode.
          const single = ownLine && !line.slice(close.end).trim() && !table;
          if (single) {
            block(token.start, body.trim(), null);
            pos = close.end;
          } else if (!table && DISPLAY_ONLY.test(body))
            pos = lift(token.start, body, close.end);
          else pos = close.end;
          continue;
        }
        if (table) {
          pos = token.end;
          continue;
        }
        const lead = line.slice(token.end).trim();
        // The rest of an opening fence line is parsed as fence meta and dropped,
        // so only what reads as a language tag is left in place.
        const meta = ownLine && /^[a-zA-Z]{2,}$/.test(lead);
        const closer = lineFindCloser("display", !ownLine);
        if (closer === "boundary" || closer === "end") {
          if (closer === "end")
            constructs.push({ kind: "open", start: base + token.start });
          else pos = token.end;
          continue;
        }
        block(token.start, meta ? null : lead, closer);
        return closer.index;
      }
    }
  }

  if (table && from === prefix.length) {
    const row = protectTablePipes(applyRewrites(line, constructs, first, base));
    if (row !== line) {
      constructs.length = first;
      rewrite(base, base + line.length, row);
    }
  }
  return index;
}

function scanMath(lines: Line[]): Construct[] {
  const scan: Scan = {
    lines,
    starts: lineStarts(lines),
    tableLines: findTableLines(lines),
    listColumns: listContentColumns(lines),
    constructs: [],
    pending: [],
  };
  for (let index = 0; index < scan.lines.length; index++) {
    const line = scan.lines[index].text;
    scan.pending.push({ index, from: splitPrefix(line)[0].length });
    for (let job = scan.pending.pop(); job; job = scan.pending.pop()) {
      index = scanLine(scan, job.index, job.from);
      if (scan.constructs.at(-1)?.kind === "open") return scan.constructs;
    }
  }
  return scan.constructs;
}

// ---- public API --------------------------------------------------------------

/**
 * Rewrites the math delimiters models emit into the one shape remark-math
 * parses.
 */
export function normalizeMathMarkdown(markdown: string): string {
  if (!MATH_SYNTAX.test(markdown) || PLACEHOLDER_CHARS.test(markdown))
    return markdown;
  const { text, restore } = protectCode(markdown);
  let out = "";
  let cursor = 0;
  for (const construct of scanMath(splitLines(text))) {
    if (
      construct.kind !== "rewrite" ||
      construct.text === text.slice(construct.start, construct.end)
    )
      continue;
    out += text.slice(cursor, construct.start) + construct.text;
    cursor = construct.end;
  }
  return cursor === 0 ? markdown : restore(out + text.slice(cursor));
}

/**
 * Streaming only: hides a `$$`, `\[` or `\(` that is still open at the end of
 * the text, so half-written TeX is never handed to KaTeX. Nothing is removed
 * once the delimiter closes or streaming ends.
 */
export function withholdIncompleteMath(markdown: string): string {
  if (!MATH_SYNTAX.test(markdown) || PLACEHOLDER_CHARS.test(markdown))
    return markdown;
  const { text, restore } = protectCode(markdown);
  const last = scanMath(splitLines(text)).at(-1);
  return last?.kind === "open" ? restore(text.slice(0, last.start)) : markdown;
}
