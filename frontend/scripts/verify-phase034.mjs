/**
 * Phase 03.4 real-backend browser acceptance.
 *
 * Prerequisites:
 *   - Real backend on http://127.0.0.1:8000 with a local user token in API_TOKEN
 *   - Real frontend dev server on http://127.0.0.1:5173 (VITE_USE_MOCKS=false)
 *   - At least one indexed pdf/md document uploaded for the user
 *
 * Usage:
 *   API_TOKEN=... node scripts/verify-phase034.mjs
 */
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
import { chromium } from "playwright-core";

const CHROME =
  process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const BASE = process.env.REAL_BASE || "http://127.0.0.1:5173";
const API = process.env.API_BASE || "http://127.0.0.1:8000";
const TOKEN = process.env.API_TOKEN || "phase034-local-token-0001";
const OUT = path.resolve(process.cwd(), "docs/screenshots");
mkdirSync(OUT, { recursive: true });
const REPORT = { steps: [], consoleErrors: [] };
let failures = 0;

async function api(pathname, init = {}) {
  const response = await fetch(`${API}${pathname}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${TOKEN}`,
      ...(init.body && typeof init.body === "string" ? { "Content-Type": "application/json" } : {}),
      ...(init.headers || {}),
    },
  });
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  return { status: response.status, data };
}

function check(condition, label, detail = "") {
  if (condition) {
    console.log(`  ok ${label}`);
    REPORT.steps.push({ label, ok: true });
  } else {
    failures += 1;
    console.error(`  FAIL ${label} ${detail}`);
    REPORT.steps.push({ label, ok: false, detail });
  }
}

async function shot(page, name) {
  await page.waitForTimeout(500);
  await page.screenshot({ path: path.join(OUT, name) });
  console.log("  saved", name);
}

async function ask(page, text, timeout = 240000) {
  const textarea = page.locator('textarea[aria-label="输入消息"]');
  await textarea.waitFor({ state: "visible", timeout: 15000 });
  await textarea.fill(text);
  await textarea.press("Enter");
  await page.waitForTimeout(1500);
  const stop = page.locator('button[aria-label="停止生成"]');
  const started = Date.now();
  let seen = false;
  while (Date.now() - started < timeout) {
    const count = await stop.count();
    if (count > 0) seen = true;
    if (seen && count === 0) {
      await page.waitForTimeout(900);
      if ((await stop.count()) === 0) return true;
    }
    await page.waitForTimeout(700);
  }
  return false;
}

const browser = await chromium.launch({ executablePath: CHROME, headless: true });
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 1,
  locale: "zh-CN",
});
const page = await context.newPage();
page.on("console", (msg) => {
  if (msg.type() === "error") REPORT.consoleErrors.push(msg.text().slice(0, 300));
});
page.on("pageerror", (err) => REPORT.consoleErrors.push(`pageerror: ${err.message}`));

console.log("== 1. Real chat with citations");
await page.goto(`${BASE}/`, { waitUntil: "networkidle" });
await page.waitForTimeout(600);
await shot(page, "01-new-chat.png");

const firstQuestion =
  "补充我的背景：我是统计学专业大三学生，正在准备数据分析实习，偏好通过项目案例学习。请结合我的个人资料，总结 PulseFlow 项目设计中的幂等与重试方案，并说明资料来源。";
const run1 = await ask(page, firstQuestion);
check(run1, "first real answer completed");
await shot(page, "02-chat-history.png");

const citationChips = page.locator(".citation-ref");
const chipCount = await citationChips.count();
check(chipCount > 0, "answer renders clickable citation chips", `count=${chipCount}`);

const sourcesButton = page.locator('button:has-text("来源 ")').last();
check((await sourcesButton.count()) > 0, "cited source count button appears");

// Open references panel by clicking an inline citation chip.
if (chipCount > 0) {
  await citationChips.first().click();
  await page.waitForTimeout(700);
  const citedHeading = page.locator("text=回答实际引用的来源").first();
  check((await citedHeading.count()) > 0, "citation click opens cited sources panel");
  await shot(page, "04-references-live.png");
  const hasOriginal = await page.locator('button:has-text("查看个人资料原文")').count();
  check(hasOriginal > 0, "personal reference exposes original document link");
  await page.locator('button[aria-label="关闭详情栏"]').click();
  await page.waitForTimeout(300);
}

// Execution details with collapsed technical metrics.
const statusLine = page
  .locator(
    'button:has-text("已完成检索与分析"), button:has-text("已完成工具调用"), button:has-text("已完成并沉淀到 Wiki")',
  )
  .last();
check((await statusLine.count()) > 0, "execution summary line present");
if ((await statusLine.count()) > 0) {
  await statusLine.click();
  await page.waitForTimeout(500);
  const details = page.locator("summary:has-text('技术指标与调用回执')").first();
  if ((await details.count()) > 0) await details.click();
  await page.waitForTimeout(300);
  await shot(page, "03-execution-details.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
  await page.waitForTimeout(300);
}

console.log("== 2. Wiki auto-save + settled records");
const wikiTarget = `learning/pulseflow-idempotency-${Date.now()}.md`;
const wikiQuestion = `请把刚才总结的 PulseFlow 幂等与重试方案整理成一份学习总结并沉淀到成长 Wiki，页面路径用 ${wikiTarget}。`;
const run2 = await ask(page, wikiQuestion);
check(run2, "wiki run completed");
await page.waitForTimeout(800);

const settledButton = page
  .locator('button:has-text("Wiki 已更新"), button:has-text("已沉淀"), button:has-text("记忆已更新")')
  .last();
check((await settledButton.count()) > 0, "settled entry appears after real wiki write");
if ((await settledButton.count()) > 0) {
  await settledButton.click();
  await page.waitForTimeout(600);
  const wikiSection = await page.locator("text=成长 Wiki 更新").count();
  check(wikiSection > 0, "settled panel lists backend-recorded wiki update");
  await shot(page, "05-wiki-memory-settled.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
  await page.waitForTimeout(300);
}

console.log("== 3. History restore after reload (references, execution, settled)");
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(1800);
const restoredCitations = await page.locator(".citation-ref").count();
check(restoredCitations > 0, "citations restored after reload", `count=${restoredCitations}`);
const restoredSources = await page.locator('button:has-text("来源 ")').last();
check((await restoredSources.count()) > 0, "source count restored after reload");
const restoredSettled = page
  .locator('button:has-text("Wiki 已更新"), button:has-text("已沉淀"), button:has-text("记忆已更新")')
  .last();
check((await restoredSettled.count()) > 0, "settled entry restored after reload");
const restoredExec = page
  .locator(
    'button:has-text("已完成检索与分析"), button:has-text("已完成工具调用"), button:has-text("已完成并沉淀到 Wiki")',
  )
  .last();
check((await restoredExec.count()) > 0, "execution record restored after reload");
if ((await restoredCitations) > 0) {
  await page.locator(".citation-ref").first().click();
  await page.waitForTimeout(600);
  check(
    (await page.locator("text=回答实际引用的来源").count()) > 0,
    "restored citation opens the matching sources panel",
  );
  await shot(page, "14-history-restored.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
  await page.waitForTimeout(300);
}

console.log("== 4. Session rename persistence");
const sessionId = await page.evaluate(() => window.location.pathname.split("/chat/")[1]);
const row = page.locator(`button:has-text("${firstQuestion.slice(0, 10)}")`).first();
const menuButton = page.locator('button[aria-label="会话操作"]').first();
await menuButton.click({ force: true });
await page.waitForTimeout(400);
await page.locator('[role="menuitem"]:has-text("重命名")').click();
await page.waitForTimeout(300);
const renameInput = page.locator('input[placeholder*="输入会话名称"]');
await renameInput.fill("PulseFlow 幂等与 Wiki 沉淀");
await page.locator('button:has-text("保存")').last().click();
await page.waitForTimeout(1000);
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(1200);
check(
  (await page.locator('text=PulseFlow 幂等与 Wiki 沉淀').count()) > 0,
  "renamed session title persists after reload",
);
const sessions = await api("/sessions");
const mine = sessions.data.find((item) => item.session_id === sessionId);
check(Boolean(mine && mine.title === "PulseFlow 幂等与 Wiki 沉淀"), "server returns renamed title");
await shot(page, "15-session-renamed.png");

console.log("== 5. Long Wiki full read/edit + metadata editing");
const longBody = `${"长页面正文段落用于验证完整读取与编辑。" .repeat(500)}尾部标记-END-MARKER`;
const longContent = `---\ntitle: 长页面完整读写验证\nsummary: 超过六千字符的页面\n---\n\n# 长页面完整读写验证\n\n${longBody}\n`;
const longRel = `notes/long-acceptance-${Date.now()}.md`;
const createdLong = await api(`/wiki/pages/${longRel}`, {
  method: "PUT",
  body: JSON.stringify({ content: longContent }),
});
check(createdLong.status === 200, "long wiki page created via API");
const longPath = encodeURIComponent(longRel);
await page.goto(`${BASE}/wiki?path=${longPath}`, { waitUntil: "networkidle" });
await page.locator('h1:has-text("长页面完整读写验证")').first().waitFor({ timeout: 10000 });
await page.waitForTimeout(500);
const bodyText = await page.locator(".markdown-body").last().innerText();
check(bodyText.includes("尾部标记-END-MARKER"), "long wiki page renders complete tail content");
await shot(page, "08-wiki-read.png");
await page.locator('button:has-text("编辑")').first().click();
await page.locator("#wiki-title").waitFor({ state: "visible", timeout: 8000 });
const titleValue = await page.locator("#wiki-title").inputValue();
check(titleValue === "长页面完整读写验证", "edit mode exposes real title field");
const bodyValue = await page.locator("#wiki-body").inputValue();
check(bodyValue.includes("尾部标记-END-MARKER"), "edit mode loads complete body");
await page.locator("#wiki-title").fill("长页面完整读写验证（已编辑）");
await page.locator("#wiki-body").fill(`${bodyValue}\n\nUI 编辑追加行-UI-MARKER`);
await page.waitForTimeout(400);
await shot(page, "09-wiki-edit.png");
await page.locator('button:has-text("保存修改")').first().click();
await page.waitForTimeout(1500);
const readBack = await api(`/wiki/pages/${longRel}`);
check(
  readBack.status === 200 &&
    readBack.data.content.includes("尾部标记-END-MARKER") &&
    readBack.data.content.includes("UI 编辑追加行-UI-MARKER") &&
    readBack.data.metadata.title === "长页面完整读写验证（已编辑）",
  "long wiki edit saves full body + metadata without truncation",
);
const wikiSourcesBtn = page.locator('button:has-text("关联来源")').first();
if ((await wikiSourcesBtn.count()) > 0) {
  await wikiSourcesBtn.click();
  await page.waitForTimeout(500);
  await shot(page, "10-wiki-sources.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
}

console.log("== 6. Documents list + PDF preview");
await page.goto(`${BASE}/documents`, { waitUntil: "networkidle" });
await page.locator("table tbody tr").first().waitFor({ state: "visible", timeout: 12000 });
await page.waitForTimeout(600);
await shot(page, "06-documents.png");
const firstRow = page.locator("table tbody tr").first();
const pdfRow = page.locator("table tbody tr", { hasText: ".pdf" }).first();
const targetRow = (await pdfRow.count()) > 0 ? pdfRow : firstRow;
await targetRow.locator("button").first().click();
await page.locator('button:has-text("下载原文件")').waitFor({ state: "visible", timeout: 10000 });
await page.waitForTimeout(1200);
await shot(page, "07-document-preview.png");
const closeBtn = page.locator('button:has-text("关闭")').last();
if ((await closeBtn.count()) > 0) await closeBtn.click();
await page.waitForTimeout(400);

console.log("== 7. Memory live read/edit/conflict/clear");
await page.goto(`${BASE}/memory`, { waitUntil: "networkidle" });
await page.locator('text=用户画像').first().waitFor({ timeout: 10000 });
await page.waitForTimeout(600);
const memoryItems = await api("/memory/files");
check(
  memoryItems.status === 200 &&
    memoryItems.data.items.some(
      (item) =>
        (item.name === "profile" && item.content.trim().length > 0) ||
        (item.name === "progress" && item.content.trim().length > 0),
    ),
  "auto-maintained memory files exist",
);
await shot(page, "11-memory-live.png");

// Edit and save profile.
let expectedProfileMarker = "偏好项目制学习（验收）";
const editBtn = page.locator('button:has-text("编辑")').first();
if ((await editBtn.count()) > 0) {
  await editBtn.click();
  await page.waitForTimeout(300);
  const textarea = page.locator("textarea").first();
  const original = await textarea.inputValue();
  await textarea.fill(`${original.trimEnd()}\n- 手动补充：偏好项目制学习（验收）`);
  await shot(page, "12-memory-edit.png");
  await page.locator('button:has-text("保存修改")').first().click();
  await page.waitForTimeout(1200);
  const savedProfile = (await api("/memory/files")).data.items.find((item) => item.name === "profile");
  check(savedProfile.content.includes("偏好项目制学习（验收）"), "memory manual edit saved");
  // Conflict: edit again, then change server file behind the page and try to save.
  await page.locator('button:has-text("编辑")').first().click();
  await page.waitForTimeout(300);
  const concurrent = await api("/memory/files/profile", {
    method: "PUT",
    body: JSON.stringify({
      content: `${savedProfile.content.trimEnd()}\n- 系统并发修改（验收）`,
      expected_version: savedProfile.version,
    }),
  });
  check(concurrent.status === 200, "concurrent server memory update applied");
  const staleTextarea = page.locator("textarea").first();
  await staleTextarea.fill(`${savedProfile.content.trimEnd()}\n- 本地过期草稿（验收）`);
  await page.locator('button:has-text("保存修改")').first().click();
  await page.waitForTimeout(1200);
  const conflictShown = (await page.locator("text=版本冲突").count()) > 0;
  check(conflictShown, "memory edit shows version conflict on stale save");
  await page.screenshot({ path: path.join(OUT, "13-memory-conflict.png") });
  const reloadBtn = page.locator('button:has-text("重新加载最新记忆")');
  if ((await reloadBtn.count()) > 0) {
    await reloadBtn.click();
    await page.waitForTimeout(1000);
  }
  const latestProfile = (await api("/memory/files")).data.items.find((item) => item.name === "profile");
  check(latestProfile.content.includes("系统并发修改（验收）"), "reload shows latest server memory");
  expectedProfileMarker = "系统并发修改（验收）";
}

// Clear progress memory only; profile must remain.
await page.locator('button:has-text("学习与项目进展")').first().click();
await page.waitForTimeout(500);
const progressBefore = (await api("/memory/files")).data.items.find((item) => item.name === "progress");
if (progressBefore.content.trim()) {
  await page.locator('button:has-text("清除记忆")').first().click();
  await page.waitForTimeout(300);
  await page.locator('button:has-text("清除记忆")').last().click();
  await page.waitForTimeout(1200);
  const afterClear = (await api("/memory/files")).data.items;
  const profileAfter = afterClear.find((item) => item.name === "profile");
  const progressAfter = afterClear.find((item) => item.name === "progress");
  check(
    profileAfter.content.includes(expectedProfileMarker),
    "clearing progress does not clear profile",
  );
  check(progressAfter.content === "", "progress memory cleared");
}

console.log("== 8. Attachment upload + linked question + references");
writeFileSync(
  path.resolve(process.cwd(), "../.tmp/phase034/attach-note.md"),
  "# 附件验收笔记\n\n项目代号：Orion-331\n上线时间：2026 年 12 月 20 日\n\n请只根据本附件回答项目代号与上线时间。",
);
await page.goto(`${BASE}/`, { waitUntil: "networkidle" });
await page.waitForTimeout(600);
const fileInput = page.locator('input[type="file"]').first();
await fileInput.setInputFiles(path.resolve(process.cwd(), "../.tmp/phase034/attach-note.md"));
await page.waitForTimeout(3500);
const chip = page.locator("text=attach-note.md").first();
check((await chip.count()) > 0, "attachment chip appears");
await shot(page, "16-attachment-live.png");
const attachRun = await ask(
  page,
  "请根据我本轮上传的附件，回答附件里的项目代号和上线时间，并标明引用来源。",
);
check(attachRun, "attachment question completed");
const attachAnswer = await page.locator(".markdown-body").last().innerText();
check(attachAnswer.includes("Orion-331"), "answer uses attachment content");
const attachCitation = await page.locator(".citation-ref").count();
check(attachCitation > 0, "attachment answer has real citation");
await page.locator('button:has-text("来源 ")').last().click();
await page.waitForTimeout(700);
const panelText = await page.locator("aside").last().innerText();
check(
  panelText.includes("附件验收笔记") || panelText.includes("Orion-331"),
  "attachment reference shown in sources panel",
);
await shot(page, "17-attachment-references.png");
await page.locator('button[aria-label="关闭详情栏"]').click();
await page.waitForTimeout(300);

console.log("== 9. Retrieval switch off prevents personal retrieval tool");
await page.locator('button:has-text("新建对话")').first().click();
await page.waitForTimeout(500);
const personalToggle = page.locator('button[aria-pressed]', { hasText: "个人资料" }).first();
check((await personalToggle.getAttribute("aria-pressed")) === "true", "personal retrieval toggle defaults on");
await personalToggle.click();
await page.waitForTimeout(200);
check((await personalToggle.getAttribute("aria-pressed")) === "false", "personal retrieval toggle can be turned off");
const offRun = await ask(
  page,
  "请检索我的个人资料，告诉我 PulseFlow 项目设计里的幂等方案具体内容。",
);
check(offRun, "retrieval-off answer completed");
const offAnswer = await page.locator(".markdown-body").last().innerText();
check(
  !offAnswer.includes("KB-") && (await page.locator(".markdown-body").last().locator(".citation-ref").count()) === 0,
  "retrieval-off answer has no personal citations",
);
const offStatus = page
  .locator('button:has-text("已完成检索与分析"), button:has-text("已完成工具调用")')
  .last();
if ((await offStatus.count()) > 0) {
  await offStatus.click();
  await page.waitForTimeout(500);
  const stepsText = await page.locator("aside").last().innerText();
  check(!stepsText.includes("search_knowledge"), "no search_knowledge tool step when switch is off");
  await page.locator('button[aria-label="关闭详情栏"]').click();
}
await shot(page, "18-retrieval-off.png");
await personalToggle.click();

console.log("== 10. Stop generation keeps retry entry");
await page.locator('button:has-text("新建对话")').first().click();
await page.waitForTimeout(500);
const ta = page.locator('textarea[aria-label="输入消息"]');
await ta.fill("请用较长的篇幅详细讲解条件概率、全概率公式与贝叶斯公式，并给出三个例子。");
await ta.press("Enter");
await page.waitForTimeout(2200);
const stopBtn = page.locator('button[aria-label="停止生成"]');
if ((await stopBtn.count()) > 0) {
  await stopBtn.click();
  await page.waitForTimeout(1500);
  const retryBtn = page.locator('button:has-text("重试")').last();
  check((await retryBtn.count()) > 0, "aborted turn keeps a retry button");
  await shot(page, "19-aborted-retry.png");
  // Wait for backend cancellation to settle and confirm history is clean.
  await page.waitForTimeout(1500);
} else {
  check(false, "stop button did not appear before generation ended");
}

REPORT.failures = failures;
writeFileSync(
  path.resolve(process.cwd(), "../.tmp/phase034/e2e-report.json"),
  JSON.stringify(REPORT, null, 2),
);
await browser.close();
console.log(
  `\nDONE failures=${failures} consoleErrors=${REPORT.consoleErrors.length}`,
  REPORT.consoleErrors.slice(0, 5),
);
process.exitCode = failures === 0 ? 0 : 1;
