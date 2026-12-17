/**
 * Capture Mock-mode demo screenshots (dev-only synthetic data).
 *
 * Real-backend screenshots are produced by scripts/verify-phase034.mjs.
 * Mock mode must always show the visible "演示数据 · Mock" indicators.
 *
 * Usage:
 *   VITE_USE_MOCKS=true npx vite --port 5174
 *   MOCK_BASE=http://127.0.0.1:5174 node scripts/capture-screenshots.mjs
 */
import { mkdirSync } from "node:fs";
import path from "node:path";
import { chromium } from "playwright-core";

const CHROME =
  process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const MOCK = process.env.MOCK_BASE || "http://127.0.0.1:5174";
const OUT = path.resolve(process.cwd(), "docs/screenshots");
mkdirSync(OUT, { recursive: true });

const browser = await chromium.launch({ executablePath: CHROME, headless: true });
let failures = 0;
const consoleErrors = [];

function track(page) {
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text().slice(0, 300));
  });
  page.on("pageerror", (err) => consoleErrors.push(`pageerror: ${err.message}`));
}

async function shot(page, name) {
  await page.waitForTimeout(450);
  await page.screenshot({ path: path.join(OUT, name) });
  console.log("  saved", name);
}

async function waitStreamEnd(page, timeout = 40000) {
  await page
    .locator('button[aria-label="停止生成"]')
    .first()
    .waitFor({ state: "visible", timeout: 8000 })
    .catch(() => undefined);
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const stop = await page.locator('button[aria-label="停止生成"]').count();
    if (stop === 0) {
      await page.waitForTimeout(700);
      if ((await page.locator('button[aria-label="停止生成"]').count()) === 0) return true;
    }
    await page.waitForTimeout(400);
  }
  return false;
}

async function sendMessage(page, text) {
  const textarea = page.locator('textarea[aria-label="输入消息"]');
  await textarea.waitFor({ state: "visible", timeout: 8000 });
  await textarea.fill(text);
  await textarea.press("Enter");
}

function check(ok, label) {
  if (ok) console.log(`  ok ${label}`);
  else {
    failures += 1;
    console.error(`  FAIL ${label}`);
  }
}

console.log("== Mock demo mode:", MOCK);
const context = await browser.newContext({
  viewport: { width: 1440, height: 900 },
  deviceScaleFactor: 1,
  locale: "zh-CN",
});
const page = await context.newPage();
track(page);

// Memory page (full UI with mock indicator).
await page.goto(`${MOCK}/memory`, { waitUntil: "networkidle" });
await page.locator('text=用户画像').first().waitFor({ timeout: 8000 });
check((await page.locator('text=Mock 演示数据').count()) > 0, "memory page shows Mock badge");
await shot(page, "20-memory-mock.png");

// Chat with references -> click inline citation -> rich reference panel.
await page.goto(`${MOCK}/`, { waitUntil: "networkidle" });
await sendMessage(page, "结合我的资料，分析数据分析实习要准备什么？");
check(await waitStreamEnd(page), "mock career run completed");
await page.waitForTimeout(600);
check((await page.locator(".citation-ref").count()) > 0, "mock answer shows citation chips");
const sourceButton = page.locator('button:has-text("来源 ")').last();
check((await sourceButton.count()) > 0, "mock source count button appears");
if ((await sourceButton.count()) > 0) {
  await sourceButton.click();
  await page.waitForTimeout(500);
  await shot(page, "21-references-mock.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
  await page.waitForTimeout(300);
}

// Wiki update notice + backend-recorded update list.
await page.goto(`${MOCK}/`, { waitUntil: "networkidle" });
await sendMessage(page, "请把这次条件概率的学习总结沉淀到 Wiki 里。");
check(await waitStreamEnd(page), "mock wiki run completed");
await page.waitForTimeout(700);
const wikiCue = page
  .locator('button:has-text("Wiki 已更新"), button:has-text("已沉淀"), button:has-text("记忆已更新")')
  .last();
check((await wikiCue.count()) > 0, "mock wiki update entry appears");
if ((await wikiCue.count()) > 0) {
  await wikiCue.click();
  await page.waitForTimeout(500);
  await shot(page, "22-wiki-update-mock.png");
  await page.locator('button[aria-label="关闭详情栏"]').click();
}

// Manager multi-agent run: reset preamble + parallel delegation steps.
await page.goto(`${MOCK}/`, { waitUntil: "networkidle" });
await sendMessage(page, "帮我做一个同时兼顾学习与求职的本周计划");
check(await waitStreamEnd(page), "mock manager run completed");
await page.waitForTimeout(700);
const managerLine = page
  .locator(
    'button:has-text("已完成多 Agent 协作"), button:has-text("已完成工具调用"), button:has-text("已完成检索与分析")',
  )
  .last();
check((await managerLine.count()) > 0, "mock manager execution entry appears");
if ((await managerLine.count()) > 0) {
  await managerLine.click();
  await page.waitForTimeout(500);
  await shot(page, "23-manager-execution-mock.png");
}

// Settings dialog now hosts the Wiki auto-save switch.
await page.goto(`${MOCK}/`, { waitUntil: "networkidle" });
await page.locator('button:has-text("设置")').first().click();
await page.waitForTimeout(400);
await shot(page, "24-settings-mock.png");

check(consoleErrors.length === 0, `no mock console errors (${consoleErrors.length})`);
await context.close();
await browser.close();
console.log(failures === 0 ? "ALL MOCK SCREENSHOTS CAPTURED" : `DONE WITH ${failures} FAILURES`);
if (consoleErrors.length) console.log(consoleErrors.slice(0, 5));
process.exitCode = failures === 0 ? 0 : 1;
