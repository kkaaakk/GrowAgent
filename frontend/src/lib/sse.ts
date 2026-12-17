/**
 * Incremental SSE frame parser for POST /chat streaming responses.
 * Handles arbitrary chunk boundaries, CRLF/LF, multiline data fields and comments.
 */

export interface SseFrame {
  event: string;
  data: string;
  id?: string;
}

export class SseParser {
  private buffer = "";

  /** Feed a decoded text chunk and return every complete frame in order. */
  push(chunk: string): SseFrame[] {
    this.buffer += chunk;
    const frames: SseFrame[] = [];
    // SSE events are separated by a blank line. Normalize CRLF first.
    this.buffer = this.buffer.replace(/\r\n/g, "\n");
    let boundary = this.buffer.indexOf("\n\n");
    while (boundary !== -1) {
      const raw = this.buffer.slice(0, boundary);
      this.buffer = this.buffer.slice(boundary + 2);
      const frame = parseRawFrame(raw);
      if (frame) frames.push(frame);
      boundary = this.buffer.indexOf("\n\n");
    }
    return frames;
  }

  /** Flush a trailing frame when the stream ends without a final blank line. */
  flush(): SseFrame[] {
    const raw = this.buffer.trim();
    this.buffer = "";
    if (!raw) return [];
    const frame = parseRawFrame(raw);
    return frame ? [frame] : [];
  }
}

function parseRawFrame(raw: string): SseFrame | null {
  let event = "message";
  let id: string | undefined;
  const dataLines: string[] = [];
  for (const line of raw.split("\n")) {
    if (!line || line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value;
    else if (field === "data") dataLines.push(value);
    else if (field === "id") id = value;
  }
  if (dataLines.length === 0) return null;
  return { event, data: dataLines.join("\n"), id };
}

/** Parse one JSON data payload, tolerating malformed frames without killing the stream. */
export function parseFrameJson<T>(frame: SseFrame): T | null {
  try {
    return JSON.parse(frame.data) as T;
  } catch {
    return null;
  }
}
