import { expect, test } from "@playwright/test";

// The explorer in a real browser against the real API. The first version of the
// dashboard passed its API tests while every time-travel click failed, because
// only a browser rounds 62-bit ids; these tests click.

test.beforeEach(async ({ page, request }) => {
  const r = await request.post("/api/demo/reset?dataset=trips", { data: { batches: 4, rows: 500 } });
  expect(r.ok()).toBeTruthy();
  await page.goto("/");
  await expect(page.locator(".commit")).toHaveCount(5);
});

test.afterEach(async ({ page }) => {
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("an older snapshot opens, and rolling back restores it", async ({ page }) => {
  await page.locator("button.commit").last().click();
  await expect(page.locator(".status")).toContainText("Reading v2");
  await expect(page.locator("#panel")).toContainText("1 file, 500 rows");
  await page.getByRole("button", { name: "Roll back to v2" }).click();
  await expect(page.locator(".status")).toContainText("v6, current. 500 rows");
});

test("a race on one row has one winner, and the diff shows its one changed cell", async ({ page }) => {
  await page.getByRole("tab", { name: "Writers" }).click();
  await page.getByRole("button", { name: "Race two updates to one row" }).click();
  await expect(page.locator(".claim-map .won")).toHaveCount(1);
  await expect(page.locator(".claim-map .lost")).toHaveCount(1);
  await expect(page.locator(".verdict.refused")).toHaveCount(1);
  const winner = page.locator(".lane", { has: page.locator(".verdict.committed") });
  const value = await winner.locator("p strong").innerText();
  await page.getByRole("button", { name: "See the change" }).click();
  await expect(page.locator(".cells tbody tr")).toHaveCount(1);
  await expect(page.locator(".cells ins")).toHaveText(value);
});

test("every version claimed by concurrent writers has exactly one winner", async ({ page }) => {
  await page.getByRole("tab", { name: "Writers" }).click();
  await page.getByRole("button", { name: "Run writers" }).click();
  await expect(page.locator(".claim-map")).toBeVisible();
  const winners = await page.locator(".claim-map").evaluate((t) => {
    const n = t.querySelectorAll("thead th").length - 1;
    return Array.from({ length: n }, (_, i) => t.querySelectorAll(`tbody td:nth-child(${i + 2}) .won`).length);
  });
  expect(winners).toHaveLength(24);
  expect(winners.every((n) => n === 1)).toBe(true);
});

test("tabs work from the keyboard", async ({ page }) => {
  await page.getByRole("tab", { name: "Rows and files" }).focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("tab", { name: "Changes" })).toBeFocused();
  await expect(page.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");
});

test("a filter that does not parse says so and keeps the page usable", async ({ page }) => {
  await page.getByRole("tab", { name: "Scan plan" }).click();
  await page.getByLabel("Filter").fill("fare >");
  await page.getByRole("button", { name: "Plan scan" }).click();
  await expect(page.locator(".problem")).toBeVisible();
  await page.locator(".chip").nth(2).click();
  await expect(page.locator("#panel")).toContainText("3 of 4 files skipped");
});

for (const ds of ["trips", "payments", "orders"]) {
  test(`the guided demo runs to the end on ${ds}`, async ({ page }) => {
    await page.goto(`/?dataset=${ds}&demo=1`);
    const titles = ["Create a table", "Two writers, one row", "What changed", "Four writers at once", "Change the schema", "Go back in time", "The evidence"];
    const landmarks = [".part", ".claim-map.wide", ".cells ins", ".claim-map:not(.wide)", ".schema-diff", ".status:has-text('Reading v2')", "#tests-title"];
    for (const [i, title] of titles.entries()) {
      await expect(page.locator(".demo-text strong")).toHaveText(title);
      await expect(page.locator(landmarks[i]).first()).toBeVisible();
      await expect(page.getByRole("alert")).toHaveCount(0);
      await page.getByRole("button", { name: "Next" }).click();
    }
    await expect(page.locator(".demo-text strong")).toHaveText("That is the tour");
  });
}

test("a load that fails during a reset leaves no error behind", async ({ page }) => {
  // The page reads the table while the reset deletes it; forced here, a matter of timing in real use.
  let failed = 0;
  await page.route("**/api/trips/summary", async (route) => {
    if (failed++) return route.continue();
    await route.fulfill({ status: 400, json: { error: "NotFound", message: "metadata/v5.metadata.json" } });
  });
  await page.goto("/?dataset=trips");
  await expect(page.getByRole("alert")).toContainText("metadata/v5");
  await page.request.post("/api/trips/append", { data: {} });
  await expect(page.locator("button.commit").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("the page does not scroll sideways on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (const tab of await page.getByRole("tab").all()) {
    await tab.click();
    const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    expect(over).toBeLessThanOrEqual(0);
  }
});
