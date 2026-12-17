import { beforeEach, describe, expect, it } from "vitest";
import { mockFetch, resetMockState, setMockDelay } from "./mockServer";

function jsonRequest(path: string, method: string, body?: unknown) {
  return mockFetch(path, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body),
    headers: { "Content-Type": "application/json" },
  });
}

describe("mock server REST behaviours (dev-only)", () => {
  beforeEach(() => {
    resetMockState();
    setMockDelay(0);
  });

  it("serves seeded sessions and deletes them", async () => {
    const list = (await (await mockFetch("/sessions")).json()) as { session_id: string }[];
    expect(list.length).toBeGreaterThanOrEqual(2);
    const created = await jsonRequest("/sessions", "POST");
    expect(created.status).toBe(201);
    const { session_id } = (await created.json()) as { session_id: string };
    const deleted = await mockFetch(`/sessions/${session_id}`, { method: "DELETE" });
    expect(deleted.status).toBe(204);
    const missing = await mockFetch(`/sessions/${session_id}/history`);
    expect(missing.status).toBe(404);
  });

  it("enforces wiki version checks, creation conflicts and delete versions", async () => {
    const created = await jsonRequest("/wiki/pages/notes/test.md", "PUT", {
      content:
        "---\ntitle: 测试页面\nsummary: 摘要\ntags: [测试]\n---\n\n# 测试页面\n\n正文内容",
    });
    expect(created.status).toBe(200);
    const saved = (await created.json()) as { version: string; path: string };

    const conflict = await jsonRequest("/wiki/pages/notes/test.md", "PUT", {
      content: "---\ntitle: 覆盖失败\n---\n\n正文",
      expected_version: "0".repeat(64),
    });
    expect(conflict.status).toBe(409);

    const updated = await jsonRequest("/wiki/pages/notes/test.md", "PUT", {
      content: "新增的一段正文",
      expected_version: saved.version,
    });
    expect(updated.status).toBe(200);
    const updatedBody = (await updated.json()) as { version: string };
    expect(updatedBody.version).not.toBe(saved.version);

    const read = (await (await mockFetch("/wiki/pages/notes/test.md")).json()) as {
      metadata: { title: string; tags: string[] };
      content: string;
    };
    // Body-only edit preserves title/tags on the mock like the real backend.
    expect(read.metadata.title).toBe("测试页面");
    expect(read.metadata.tags).toEqual(["测试"]);
    expect(read.content).toContain("新增的一段正文");

    const deleteWithoutVersion = await mockFetch("/wiki/pages/notes/test.md", { method: "DELETE" });
    expect(deleteWithoutVersion.status).toBe(422);
    const deleted = await mockFetch(
      `/wiki/pages/notes/test.md?version=${updatedBody.version}`,
      { method: "DELETE" },
    );
    expect(deleted.status).toBe(200);
    expect((await mockFetch("/wiki/pages/notes/test.md")).status).toBe(404);
    const indexWrite = await jsonRequest("/wiki/pages/index.md", "PUT", { content: "x" });
    expect(indexWrite.status).toBe(422);
  });

  it("supports memory read, edit with optimistic version and clear (proposed contract)", async () => {
    const files = (await (await mockFetch("/memory/files")).json()) as {
      items: { name: string; content: string; version: string }[];
    };
    expect(files.items.map((item) => item.name)).toEqual(["profile", "progress"]);
    const profile = files.items[0];

    const stale = await jsonRequest("/memory/files/profile", "PUT", {
      content: "新内容",
      expected_version: "stale",
    });
    expect(stale.status).toBe(409);

    const saved = await jsonRequest("/memory/files/profile", "PUT", {
      content: "# 用户画像\n\n- 更新后的内容",
      expected_version: profile.version,
    });
    expect(saved.status).toBe(200);
    const savedFile = (await saved.json()) as { content: string; version: string };
    expect(savedFile.content).toContain("更新后的内容");

    const cleared = await mockFetch(
      `/memory/files/profile?version=${savedFile.version}`,
      { method: "DELETE" },
    );
    expect(cleared.status).toBe(200);
    const clearedFile = (await cleared.json()) as { content: string };
    expect(clearedFile.content).toBe("");
  });

  it("handles document upload, duplicate, reprocess failure and delete", async () => {
    const form = new FormData();
    form.append("file", new File(["# 我的新资料\n\n内容"], "新资料.md", { type: "text/markdown" }));
    form.append("title", "新资料");
    const uploaded = await mockFetch("/knowledge/documents", { method: "POST", body: form });
    expect(uploaded.status).toBe(201);
    const result = (await uploaded.json()) as { document: { document_id: string; processing_status: string } };
    expect(result.document.processing_status).toBe("ready");

    const duplicateForm = new FormData();
    duplicateForm.append("file", new File(["# 我的新资料\n\n内容"], "新资料.md", { type: "text/markdown" }));
    const duplicate = await mockFetch("/knowledge/documents", { method: "POST", body: duplicateForm });
    expect(duplicate.status).toBe(200);
    expect(((await duplicate.json()) as { duplicate: boolean }).duplicate).toBe(true);

    const failingForm = new FormData();
    failingForm.append("file", new File(["bad"], "fail-doc.pdf", { type: "application/pdf" }));
    const failing = await mockFetch("/knowledge/documents", { method: "POST", body: failingForm });
    const failingDoc = (await failing.json()) as {
      document: { document_id: string; processing_status: string; processing_error: string };
    };
    expect(failingDoc.document.processing_status).toBe("failed");
    expect(failingDoc.document.processing_error).toBeTruthy();

    const retried = await jsonRequest(
      `/knowledge/documents/${failingDoc.document.document_id}/reprocess`,
      "POST",
    );
    expect(retried.status).toBe(200);
    expect(((await retried.json()) as { processing_status: string }).processing_status).toBe("failed");

    const removed = await mockFetch(`/knowledge/documents/${result.document.document_id}`, {
      method: "DELETE",
    });
    expect(removed.status).toBe(204);
    expect((await mockFetch(`/knowledge/documents/${result.document.document_id}`)).status).toBe(404);
  });

  it("returns 409 when a session is busy with an active mock stream", async () => {
    setMockDelay(3);
    const session = await jsonRequest("/sessions", "POST");
    const sid = ((await session.json()) as { session_id: string }).session_id;
    const first = await jsonRequest("/chat", "POST", {
      session_id: sid,
      request_id: "r1",
      message: "用篮球例子讲讲条件概率",
      stream: true,
    });
    expect(first.status).toBe(200);
    const second = await jsonRequest("/chat", "POST", {
      session_id: sid,
      request_id: "r2",
      message: "另一个问题",
      stream: true,
    });
    expect(second.status).toBe(409);
    const secondBody = (await second.json()) as { detail: string };
    expect(secondBody.detail).toBe("Session busy");
    // Consume/cancel first stream so the busy flag is released.
    await first.body?.cancel();
    await new Promise((resolve) => setTimeout(resolve, 30));
  });
});
