import type { ReferenceItem } from "@/types/api";

/** Same shape the backend citation protocol accepts: KB-/WEB-/MCP- + 6..24 hex. */
export const CITATION_TOKEN_SOURCE = "(?:WEB|KB|MCP)-[0-9a-fA-F]{6,24}";
const CITATION_MARKER = new RegExp(`\\[(${CITATION_TOKEN_SOURCE})\\](?!\\()`, "g");
const CODE_SEGMENT = /(```[\s\S]*?```|`[^`\n]*`)/g;

/**
 * Turn bracketed `[KB-<id>]` tokens outside code spans/fences into internal markdown
 * links (`grow-ref:...`) that MarkdownContent renders as clickable citations.
 */
export function linkCitations(markdown: string): string {
  if (!markdown || !/\[(?:WEB|KB|MCP)-/.test(markdown)) return markdown;
  return markdown
    .split(CODE_SEGMENT)
    .map((part, index) =>
      index % 2 === 1
        ? part
        : part.replace(CITATION_MARKER, (_match, token: string) => `[${token}](grow-ref:${token})`),
    )
    .join("");
}

export function resolveReferenceId(
  token: string,
  references: ReferenceItem[] | undefined,
): string | null {
  if (!/^(?:WEB|KB|MCP)-[0-9a-f]{6,24}$/i.test(token)) return null;
  const lower = token.toLowerCase();
  const items = references ?? [];
  const exact = items.find((item) => item.id.toLowerCase() === lower);
  if (exact) return exact.id;
  const matches = items.filter((item) => item.id.toLowerCase().startsWith(lower));
  return matches.length === 1 ? matches[0].id : null;
}

export function citationNumber(
  token: string,
  references: ReferenceItem[] | undefined,
): number | null {
  const id = resolveReferenceId(token, references);
  if (!id) return null;
  const index = (references ?? []).findIndex((item) => item.id === id);
  return index >= 0 ? index + 1 : null;
}

export function shortCitationLabel(token: string): string {
  const [, prefix, hash] = /^((?:WEB|KB|MCP)-)([0-9a-fA-F]+)$/.exec(token) ?? [];
  if (!prefix || !hash) return token;
  return `${prefix}${hash.slice(0, 6)}`;
}
