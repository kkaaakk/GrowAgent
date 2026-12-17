/**
 * Capture the Phase 03F browser verification screenshots.
 *
 * Prerequisites (both dev servers must be running):
 *   1. Real backend mode:  VITE_API_TOKEN=<token> VITE_USE_MOCKS=false npx vite --port 5173
 *      with the FastAPI backend on VITE_PROXY_TARGET (default http://127.0.0.1:8000)
 *      and a workspace containing a few personal documents + Wiki pages.
 *   2. Mock demo mode:     VITE_USE_MOCKS=true npx vite --port 5174
 *
 * Usage:
 *   CHROME_PATH="/path/to/chrome" node scripts/capture-screenshots.mjs
 *
 * The script only drives the UI and writes PNG files to docs/screenshots/.
 * Mock-mode screenshots always show the visible "演示数据 · Mock" indicators.
 */
import { mkdirSync } from "node:fs";
import path from "node:path";
import { chromium } from "playwright-core";

const CHROME =
  process.env.CHROME_PATH ||
  "C:/Program Files/Google/Chrome/Application/chrome.exe";
const REAL = process.env.REAL_BASE || "http://127.0.0.1:5173";
const MOCK = process.env.MOCK_BASE || "http://127.0.0.1:5174";
const OUT = path.resolve(process.cwd(), "docs/screenshots");
mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ executablePath: CHROME, headless: true });
let failures = 0;

function track(page, label) {
  const errors = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(`[console] ${msg.text().slice(0, 300)}`);
  });
  page.on("pageerror", (err) => errors.push(`[pageerror] ${err.message}`));
  return {
    errors,
    report() {
      if (errors.length) {
        failures += 1;
        console.log(`  !! ${label} console errors:`, JSON.stringify(errors));
      } else {
        console.log(`  ok ${label}: no console errors`);
      }
      errors.length = 0;
    },
  };
}

async function shot(page, name) {
  await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(OUT, name) });
  console.log("  saved", name);
}

async function waitStreamEnd(page, timeout = 150000) {
  await page
    .locator('button[aria-label="停止生成"]')
    .first()
    .waitFor({ state: "visible", timeout: 12000 })
    .catch(() => undefined);
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const stop = await page.locator('button[aria-label="停止生成"]').count();
    if (stop === 0) {
      await page.waitForTimeout(1000);
      if ((await page.locator('button[aria-label="停止生成"]').count()) === 0) return true;
    }
    await page.waitForTimeout(600);
  }
  return false;
}

async function sendMessage(page, text) {
  const textarea = page.locator('textarea[aria-label="输入消息"]');
  await textarea.waitFor({ state: "visible", timeout: 8000 });
  await textarea.fill(text);
  await textarea.press("Enter");
}

/* ------------------------------ Real backend ------------------------------ */

console.log("== Real backend mode:", REAL);
{
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
    locale: "zh-CN",
  });
  const page = await context.newPage();
  const tracker = track(page, "real");

  await page.goto(`${REAL}/`, { waitUntil: "networkidle" });
  await sendMessage(
    page,
    "请先检索我的个人资料，再给出具体建议：数据分析实习岗位需要重点准备什么？",
  );
  const ok1 = await waitStreamEnd(page);
  console.log("  real run 1 finished:", ok1);
  await page.waitForTimeout(900);
  await shot(page, "02-chat-history.png");

  const statusLine = page
    .locator('button:has-text("已完成检索与分析"), button:has-text("已完成工具调用"), button:has-text("已完成并沉淀到 Wiki")')
    .last();
  if ((await statusLine.count()) > 0) {
    await statusLine.click();
    await page.waitForTimeout(500);
    await shot(page, "03-execution-details.png");
    await page.locator('button:has-text("引用来源")').last().click();
    await page.waitForTimeout(400);
    await shot(page, "04-references-live.png");
    await page.locator('button[aria-label="关闭详情栏"]').click();
  } else {
    console.log("  !! no execution status line found after run 1");
    failures += 1;
  }

  // Follow-up that asks the real Agent to distil a Wiki page.
  await sendMessage(
    page,
    "请把刚才讨论的数据分析实习准备建议整理并保存到成长 Wiki，页面路径用 career/data-analysis-intern-guide.md。",
  );
  const ok2 = await waitStreamEnd(page);
  console.log("  real run 2 (wiki) finished:", ok2);
  await page.waitForTimeout(1000);
  const settled = page
    .locator('button:has-text("已沉淀"), button:has-text("Wiki 已更新"), button:has-text("记忆已更新")')
    .last();
  if ((await settled.count()) > 0) {
    await settled.click();
    await page.waitForTimeout(500);
    await shot(page, "05-wiki-memory-settled.png");
    const openEntry = page.locator('button:has-text("打开条目")').first();
    if ((await openEntry.count()) > 0) {
      await openEntry.click();
      await page.waitForTimeout(1200);
    } else {
      await page.locator('button[aria-label="关闭详情栏"]').click();
    }
  } else {
    console.log("  !! no wiki/memory settled entry found after run 2");
    failures += 1;
    await page.locator('button[aria-label="关闭详情栏"]').click().catch(() => undefined);
  }

  // Back to the new-chat home page (sidebar now has real history).
  await page.locator('button:has-text("新建对话")').first().click();
  await page.waitForTimeout(600);
  await shot(page, "01-new-chat.png");

  // Documents page + real original-file preview dialog.
  await page.goto(`${REAL}/documents`, { waitUntil: "networkidle" });
  await page.locator("table tbody tr").first().waitFor({ state: "visible", timeout: 10000 });
  await page.waitForTimeout(500);
  await shot(page, "06-documents.png");
  await page.locator("table tbody tr").first().locator("button").first().click();
  await page.locator('button:has-text("下载原文件")').waitFor({ state: "visible", timeout: 10000 });
  await page.waitForTimeout(900);
  await shot(page, "07-document-preview.png");
  await page.locator('button:has-text("关闭")').last().click();
  await page.waitForTimeout(300);

  // Wiki read + edit.
  const wikiPath = encodeURIComponent("learning/conditional-probability.md");
  await page.goto(`${REAL}/wiki?path=${wikiPath}`, { waitUntil: "networkidle" });
  await page.locator('h1:has-text("条件概率与贝叶斯公式学习笔记")').waitFor({ timeout: 10000 });
  await page.waitForTimeout(500);
  await shot(page, "08-wiki-read.png");
  await page.locator('button:has-text("编辑")').first().click();
  await page.locator("#wiki-body").waitFor({ state: "visible", timeout: 8000 });
  await page.waitForTimeout(500);
  await shot(page, "09-wiki-edit.png");

  // Wiki sources panel (page opened from the settled panel above carries a
  // real session/run source created by the backend).
  await page.goto(`${REAL}/wiki?path=${encodeURIComponent("career/data-analysis-prep.md")}`, {
    waitUntil: "networkidle",
  });
  await page.locator('button:has-text("关联来源")').waitFor({ timeout: 10000 });
  await page.locator('button:has-text("关联来源")').click();
  await page.waitForTimeout(600);
  await shot(page, "10-wiki-sources.png");

  // Memory page in real mode (honest "interface pending" state).
  await page.goto(`${REAL}/memory`, { waitUntil: "networkidle" });
  await page.locator('text=接口待联调').waitFor({ timeout: 8000 });
  await page.waitForTimeout(400);
  await shot(page, "11-memory-pending-live.png");

  tracker.report();
  await context.close();
}

/* --------------------------- Mock demo mode --------------------------- */

console.log("== Mock demo mode:", MOCK);
{
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
    locale: "zh-CN",
  });
  const page = await context.newPage();
  const tracker = track(page, "mock");

  // Memory page (full UI, visible mock banner).
  await page.goto(`${MOCK}/memory`, { waitUntil: "networkidle" });
  await page.locator('text=用户画像').first().waitFor({ timeout: 8000 });
  await shot(page, "12-memory-mock.png");

  // Chat with references -> open rich reference detail panel.
  await page.goto(`${MOCK}/`, { waitUntil: "networkidle" });
  await sendMessage(page, "结合我的资料，分析数据分析实习要准备什么？");
  console.log("  mock run 1 finished:", await waitStreamEnd(page, 40000));
  await page.waitForTimeout(700);
  const sourceBtn = page.locator('button:has-text("来源 2")').last();
  if ((await sourceBtn.count()) > 0) {
    await sourceBtn.click();
    await page.waitForTimeout(500);
    await shot(page, "13-references-panel-mock.png");
    await page.locator('button[aria-label="关闭详情栏"]').click();
  } else {
    console.log("  !! mock references entry not found");
    failures += 1;
  }

  // Wiki update notice + settled detail.
  await sendMessage(page, "请把这次条件概率的学习总结沉淀到 Wiki 里。");
  console.log("  mock run 2 (wiki) finished:", await waitStreamEnd(page, 40000));
  await page.waitForTimeout(800);
  const wikiCue = page.locator('button:has-text("Wiki 已更新"), button:has-text("已沉淀")').last();
  if ((await wikiCue.count()) > 0) {
    await wikiCue.click();
    await page.waitForTimeout(500);
    await shot(page, "14-wiki-update-mock.png");
    await page.locator('button[aria-label="关闭详情栏"]').click();
  } else {
    console.log("  !! mock wiki update cue not found");
    failures += 1;
  }

  // Manager multi-agent run: reset preamble + parallel delegation steps.
  await page.locator('button:has-text("新建对话")').first().click();
  await page.waitForTimeout(400);
  await sendMessage(page, "帮我做一个同时兼顾学习与求职的本周计划");
  console.log("  mock run 3 (manager) finished:", await waitStreamEnd(page, 40000));
  await page.waitForTimeout(700);
  const managerLine = page.locator('button:has-text("已完成多 Agent 协作")').last();
  if ((await managerLine.count()) > 0) {
    await managerLine.click();
    await page.waitForTimeout(500);
    await shot(page, "15-manager-execution-mock.png");
  } else {
    console.log("  !! mock manager execution line not found");
    failures += 1;
  }

  tracker.report();
  await context.close();
}

await browser.close();
console.log(failures === 0 ? "ALL SCREENSHOTS CAPTURED" : `DONE WITH ${failures} FAILURES`);
process.exitCode = failures === 0 ? 0 : 1;
