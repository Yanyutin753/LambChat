import { readFileSync } from "node:fs";
import { join } from "node:path";

type Locale = "en" | "zh" | "ja" | "ko" | "ru";
const LOCALES: Locale[] = ["en", "zh", "ja", "ko", "ru"];
const MITNC_ID_PATTERN = /MITNC-\d+\.\d+/g;

const repoRoot = join(import.meta.dirname, "../../../../");
const localesDir = join(repoRoot, "frontend/src/i18n/locales");

// 根 LICENSE 是协议版本的唯一来源：页脚文案跟着它走，升级协议时漏改任何语言都会失败。
const licenseSource = readFileSync(join(repoRoot, "LICENSE"), "utf8");
const licenseId = /SPDX-License-Identifier: LicenseRef-(MITNC-\d+\.\d+)/.exec(
  licenseSource,
)?.[1];

test("root LICENSE exposes a parsable MITNC identifier", () => {
  expect(licenseId).toMatch(/^MITNC-\d+\.\d+$/);
});

test.each(LOCALES)(
  "footer license copy follows the root LICENSE (%s)",
  (locale) => {
    const { footer } = JSON.parse(
      readFileSync(join(localesDir, `${locale}.json`), "utf8"),
    );

    expect(footer.mit).toBe(licenseId);

    const namedIds = footer.mitLicense.match(MITNC_ID_PATTERN) ?? [];
    expect(namedIds.length).toBeGreaterThan(0);
    expect(new Set(namedIds)).toEqual(new Set([licenseId]));
  },
);
