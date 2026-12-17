import { describe, expect, it } from "vitest";
import {
  citationNumber,
  linkCitations,
  resolveReferenceId,
  shortCitationLabel,
} from "./citations";
import type { ReferenceItem } from "@/types/api";

const refs: ReferenceItem[] = [
  {
    id: "KB-abcdef0123456789abcdef01",
    kind: "personal",
    title: "课程笔记",
    snippet: "条件概率",
    cited: true,
  },
  {
    id: "WEB-1234567890abcdef12345678",
    kind: "web",
    title: "参考网页",
    snippet: "资料",
    cited: true,
  },
];

describe("citation links", () => {
  it("links only known-style tokens outside inline code and fences", () => {
    const source = "结论 [KB-abcdef01] 和 [WEB-12345678]。\n\n`[KB-deadbeef]`\n\n```\n[WEB-99999999]\n```";
    const linked = linkCitations(source);
    expect(linked).toContain("[KB-abcdef01](grow-ref:KB-abcdef01)");
    expect(linked).toContain("[WEB-12345678](grow-ref:WEB-12345678)");
    expect(linked).toContain("`[KB-deadbeef]`");
    expect(linked).toContain("[WEB-99999999]\n```");
  });

  it("does not double-link existing markdown links", () => {
    const source = "[KB-abcdef01](https://example.com)";
    expect(linkCitations(source)).toBe(source);
  });

  it("resolves unique prefixes and rejects ambiguous/unknown tokens", () => {
    expect(resolveReferenceId("KB-abcdef01", refs)).toBe(refs[0].id);
    expect(resolveReferenceId("KB-abc", refs)).toBeNull();
    expect(resolveReferenceId("KB-ffffffff", refs)).toBeNull();
    expect(citationNumber("WEB-12345678", refs)).toBe(2);
    expect(citationNumber("KB-ffffffff", refs)).toBeNull();
    expect(shortCitationLabel("KB-abcdef0123456789abcdef01")).toBe("KB-abcdef");
  });
});
