import { describe, expect, it } from "vitest";
import { parseFrameJson, SseParser } from "./sse";

describe("SseParser", () => {
  it("parses frames split across arbitrary chunk boundaries", () => {
    const parser = new SseParser();
    const full = 'event: start\ndata: {"run_id":"r1"}\n\nevent: delta\ndata: {"text":"你"}\n\n';
    const frames = [];
    for (let i = 0; i < full.length; i += 5) {
      frames.push(...parser.push(full.slice(i, i + 5)));
    }
    expect(frames).toHaveLength(2);
    expect(frames[0]).toEqual({ event: "start", data: '{"run_id":"r1"}' });
    expect(frames[1].event).toBe("delta");
    expect(parseFrameJson<{ text: string }>(frames[1])).toEqual({ text: "你" });
  });

  it("normalizes CRLF and joins multiline data fields", () => {
    const parser = new SseParser();
    const frames = parser.push("event: delta\r\ndata: line1\r\ndata: line2\r\n\r\n");
    expect(frames).toEqual([{ event: "delta", data: "line1\nline2" }]);
  });

  it("ignores comment lines and frames without data", () => {
    const parser = new SseParser();
    const frames = parser.push(": keep-alive\n\nevent: ping\n\n");
    expect(frames).toEqual([]);
  });

  it("supports id fields and flushing a trailing frame", () => {
    const parser = new SseParser();
    parser.push("id: 7\nevent: tool\ndata: {\"name\":\"write_file\"}");
    expect(parser.flush()).toEqual([
      { event: "tool", id: "7", data: '{"name":"write_file"}' },
    ]);
    expect(parser.flush()).toEqual([]);
  });

  it("returns null for malformed JSON without throwing", () => {
    expect(parseFrameJson({ event: "delta", data: "{not json" })).toBeNull();
  });
});
