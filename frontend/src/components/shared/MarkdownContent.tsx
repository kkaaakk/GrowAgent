import * as React from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";
import rehypeHighlight from "rehype-highlight";
import { Check, Copy } from "lucide-react";
import { citationNumber, linkCitations } from "@/lib/citations";
import { cn, copyText } from "@/lib/utils";
import type { ReferenceItem } from "@/types/api";

function flattenText(node: React.ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(flattenText).join("");
  if (React.isValidElement(node)) {
    return flattenText((node.props as { children?: React.ReactNode }).children);
  }
  return "";
}

function CodeBlock({
  children,
  code,
  language,
}: {
  children: React.ReactNode;
  code: string;
  language: string;
}) {
  const [copied, setCopied] = React.useState(false);
  const timer = React.useRef<number | null>(null);
  React.useEffect(
    () => () => {
      if (timer.current) window.clearTimeout(timer.current);
    },
    [],
  );
  const onCopy = async () => {
    const ok = await copyText(code);
    if (!ok) return;
    setCopied(true);
    if (timer.current) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), 1600);
  };
  return (
    <div className="code-block">
      <div className="code-block__bar">
        <span>{language || "text"}</span>
        <button
          type="button"
          onClick={onCopy}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
          aria-label="复制代码"
        >
          {copied ? <Check className="h-3 w-3 text-primary" /> : <Copy className="h-3 w-3" />}
          {copied ? "已复制" : "复制"}
        </button>
      </div>
      <pre>{children}</pre>
    </div>
  );
}

function buildComponents(
  references: ReferenceItem[] | undefined,
  onCitationClick: ((token: string) => void) | undefined,
) {
  return {
    pre({ children }: { children?: React.ReactNode }) {
      const child = React.Children.toArray(children)[0];
      let language = "";
      if (React.isValidElement(child)) {
        const className = (child.props as { className?: string }).className ?? "";
        const match = /language-([\w+-]+)/.exec(className);
        if (match) language = match[1];
      }
      const code = flattenText(children).replace(/\n$/, "");
      return (
        <CodeBlock code={code} language={language}>
          {children}
        </CodeBlock>
      );
    },
    table({ children }: { children?: React.ReactNode }) {
      return (
        <div className="table-wrap">
          <table>{children}</table>
        </div>
      );
    },
    a({ children, href }: { children?: React.ReactNode; href?: string }) {
      if (href?.startsWith("grow-ref:")) {
        const token = href.slice("grow-ref:".length);
        const number = citationNumber(token, references);
        if (number == null) {
          // A citation that matches no real reference is fabricated or stale:
          // never present it as a source chip.
          return null;
        }
        const label = String(number);
        if (onCitationClick) {
          return (
            <button
              type="button"
              className="citation-ref"
              onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
                onCitationClick(token);
              }}
              title={`查看引用来源 ${token}`}
              aria-label={`查看引用来源 ${label}`}
            >
              {label}
            </button>
          );
        }
        return <span className="citation-ref">[{label}]</span>;
      }
      // Only allow safe link targets; never render javascript:/data: URLs.
      if (href && /^https?:\/\//i.test(href)) {
        return (
          <a href={href} target="_blank" rel="noreferrer noopener">
            {children}
          </a>
        );
      }
      if (href && /^(\/|#)/.test(href)) {
        return <a href={href}>{children}</a>;
      }
      return <span>{children}</span>;
    },
    input({ checked, type }: { checked?: boolean; type?: string }) {
      if (type === "checkbox") {
        return (
          <input
            type="checkbox"
            checked={Boolean(checked)}
            readOnly
            className="mr-1.5 inline-block h-3.5 w-3.5 translate-y-[2px] accent-[hsl(127_17%_36%)]"
          />
        );
      }
      return <input type={type} readOnly />;
    },
  };
}

export interface MarkdownContentProps {
  content: string;
  className?: string;
  /** Show a streaming caret at the end of the rendered document. */
  streaming?: boolean;
  /** Resolve and render bracketed evidence IDs as clickable chips. */
  references?: ReferenceItem[];
  onCitationClick?: (token: string) => void;
}

export const MarkdownContent = React.memo(function MarkdownContent({
  content,
  className,
  streaming,
  references,
  onCitationClick,
}: MarkdownContentProps) {
  const interactive = Boolean(onCitationClick);
  const rendered = React.useMemo(
    () => (interactive ? linkCitations(content) : content),
    [content, interactive],
  );
  const components = React.useMemo(
    () => buildComponents(references, onCitationClick),
    [references, onCitationClick],
  );
  return (
    <div className={cn("markdown-body", streaming && "stream-caret", className)}>
      <ReactMarkdown
        // Our custom anchor renderer validates protocols (http/https/relative/
        // grow-ref) and drops anything else, so generated citation links are
        // preserved instead of being stripped by the default URL transformer.
        urlTransform={(url) => url}
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[
          rehypeKatex,
          [rehypeHighlight, { detect: false, ignoreMissing: true }],
        ]}
        components={components}
      >
        {rendered}
      </ReactMarkdown>
    </div>
  );
});
