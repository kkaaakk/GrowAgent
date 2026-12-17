/**
 * Split a Wiki page into its YAML-ish front matter and Markdown body.
 * The backend owns metadata normalization; this helper only separates the
 * front matter block for display and strips it before saving an edited body
 * (the backend preserves existing metadata when editing with expected_version).
 */
export function splitFrontMatter(content: string): { frontMatter: string | null; body: string } {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(content);
  if (!match) return { frontMatter: null, body: content };
  return { frontMatter: match[1] ?? "", body: content.slice(match[0].length) };
}

export function stripFrontMatter(content: string): string {
  return splitFrontMatter(content).body.replace(/^\s+/, "");
}

/** Build front matter for a newly created Wiki page (title/summary/tags). */
export function buildPageContent(input: {
  title: string;
  summary?: string;
  tags?: string[];
  body: string;
}): string {
  const tags = (input.tags ?? []).map((tag) => tag.trim()).filter(Boolean);
  const lines = ["---", `title: ${yamlScalar(input.title)}`];
  if (input.summary?.trim()) lines.push(`summary: ${yamlScalar(input.summary.trim())}`);
  if (tags.length) {
    lines.push(`tags: [${tags.map((tag) => yamlScalar(tag)).join(", ")}]`);
  }
  lines.push("---", "", input.body.trim(), "");
  return lines.join("\n");
}

function yamlScalar(value: string): string {
  const text = value.replace(/\r?\n/g, " ").trim();
  if (
    text === "" ||
    /[:#[\]{}&*!|>'"%@`,]/.test(text) ||
    /^(true|false|null|yes|no|on|off)$/i.test(text) ||
    /^[\d.+-]+$/.test(text)
  ) {
    return JSON.stringify(text);
  }
  return text;
}

/** Suggest a relative `.md` path from a title, keeping CJK characters. */
export function suggestWikiPath(title: string): string {
  const slug = title
    .trim()
    .toLowerCase()
    .replace(/[\\/:*?"<>|]+/g, "")
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 48);
  return `notes/${slug || "untitled"}.md`;
}

export function normalizeWikiPath(input: string): string {
  return input.trim().replace(/^wiki\//, "").replace(/^\/+/, "");
}

/** Extract a page title fallback from Markdown body. */
export function deriveTitleFromBody(body: string): string {
  for (const raw of body.split(/\r?\n/)) {
    const line = raw.trim();
    if (!line) continue;
    if (line.startsWith("#")) return line.replace(/^#+/, "").trim();
    return line.slice(0, 60);
  }
  return "";
}
