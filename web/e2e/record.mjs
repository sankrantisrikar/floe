// Records the guided demo as it runs against the real API. Called by
// scripts/record_media.py, which starts the server and converts the video.
import { chromium } from "@playwright/test";
import { rename } from "node:fs/promises";

const [url, out] = process.argv.slice(2);
const size = { width: 1280, height: 800 };
const browser = await chromium.launch();

const shots = await browser.newPage({ viewport: size, deviceScaleFactor: 2 });
const context = await browser.newContext({ viewport: size, recordVideo: { dir: out, size } });
const page = await context.newPage();
const t0 = Date.now();
await page.goto(`${url}/?theme=light`);
await page.getByRole("heading", { name: "No ride trips table yet" }).waitFor();
await page.waitForTimeout(1500);
await page.getByRole("button", { name: "Start guided demo" }).click();
const marks = {};
for (let i = 1; i <= 7; i++) {
  await page.getByText(`Step ${i} of 7`).waitFor({ timeout: 60_000 });
  marks[i] = (Date.now() - t0) / 1000;
}
await page.getByText("That is the tour").waitFor({ timeout: 60_000 });
await page.waitForTimeout(1500);
marks.end = (Date.now() - t0) / 1000;
const video = page.video();
await context.close();
await rename(await video.path(), `${out}/demo.webm`);

// Screenshots of the table the tour just built, then a fresh race on it.
for (const theme of ["light", "dark"]) {
  await shots.goto(`${url}/?theme=${theme}&tab=writers`);
  await shots.getByRole("button", { name: "Run writers" }).click();
  await shots.locator(".claim-map").waitFor();
  await shots.waitForTimeout(800);
  await shots.screenshot({ path: `${out}/explorer-${theme}.png` });
}
await shots.goto(`${url}/?theme=light&tab=writers`);
await fetch(`${url}/api/demo/reset?dataset=trips`, { method: "POST", headers: { "Content-Type": "application/json" }, body: '{"batches":4,"rows":500}' });
await shots.reload();
await shots.getByRole("button", { name: "Race two updates to one row" }).click();
await shots.locator(".outcome").waitFor();
await shots.waitForTimeout(800);
await shots.screenshot({ path: `${out}/conflict.png` });
await shots.getByRole("button", { name: "See the change" }).click();
await shots.locator(".cells").waitFor();
await shots.waitForTimeout(300);
await shots.screenshot({ path: `${out}/diff.png` });
await browser.close();
console.log(JSON.stringify(marks));
