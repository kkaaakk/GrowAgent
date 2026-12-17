import { describe, expect, it } from "vitest";
import {
  buildPageContent,
  normalizeWikiPath,
  splitFrontMatter,
  stripFrontMatter,
  suggestWikiPath,
} from "./markdown";

describe("markdown helpers", () => {
  it("splits and strips YAML front matter", () => {
    const raw = "---\ntitle: 标题\ntags: [a, b]\n---\n\n# 正文\n\n内容";
    const { frontMatter, body } = splitFrontMatter(raw);
    expect(frontMatter).toContain("title: 标题");
    expect(body.trim()).toBe("# 正文\n\n内容");
    expect(stripFrontMatter(raw)).toBe("# 正文\n\n内容");
  });

  it("leaves content without front matter unchanged", () => {
    const raw = "# 只有正文\n\n内容";
    expect(splitFrontMatter(raw).frontMatter).toBeNull();
    expect(stripFrontMatter(raw)).toBe(raw);
  });

  it("builds front matter with title, summary and tags for new pages", () => {
    const content = buildPageContent({
      title: "条件概率：学习笔记",
      summary: "用篮球例子理解",
      tags: ["概率论", " 学习笔记 "],
      body: "# 条件概率\n\n正文",
    });
    expect(content).toContain("title: 条件概率：学习笔记");
    expect(content).toContain("tags: [概率论, 学习笔记]");
    expect(stripFrontMatter(content).trim()).toBe("# 条件概率\n\n正文");
  });

  it("suggests and normalizes relative wiki paths", () => {
    expect(suggestWikiPath("PulseFlow 幂等设计")).toBe("notes/pulseflow-幂等设计.md");
    expect(suggestWikiPath("  ")).toBe("notes/untitled.md");
    expect(normalizeWikiPath("wiki/learning/notes.md")).toBe("learning/notes.md");
    expect(normalizeWikiPath("/projects/a.md")).toBe("projects/a.md");
  });
});
