import { expect, test } from "@playwright/test";

// The static site: no API, recorded answers, and it must say so.

test("says it is a recording and never calls an API", async ({ page }) => {
  const calls: string[] = [];
  page.on("request", (r) => new URL(r.url()).pathname.startsWith("/api") && calls.push(r.url()));
  await page.goto("/");
  await expect(page.locator(".replay-note")).toContainText("Recorded run.");
  await expect(page.getByRole("button", { name: "Append rows" })).toHaveCount(0);
  expect(calls).toEqual([]);
});

test("the recording label is on the first screen of a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(page.locator(".replay-note")).toBeInViewport({ ratio: 1 });
  await page.getByRole("button", { name: "Start guided demo" }).click();
  await expect(page.locator(".demo-controls")).toContainText("recorded");
});

test("every commit, tab and comparison in the finished run was recorded", async ({ page }) => {
  await page.goto("/");
  const commits = page.locator("button.commit");
  await expect(commits.first()).toBeVisible();
  const n = await commits.count();
  for (let i = 0; i < n; i++) {
    await commits.nth(i).click();
    for (const tab of await page.getByRole("tab").all()) {
      await tab.click();
      await expect(page.locator(".loading")).toHaveCount(0);
      await expect(page.locator(".problem")).toHaveCount(0);
    }
  }
  await commits.first().click();
  await page.getByRole("tab", { name: "Changes" }).click();
  for (const v of await page.locator("#diff-from option").evaluateAll((o) => o.map((x) => (x as HTMLOptionElement).value))) {
    await page.locator("#diff-from").selectOption(v);
    await expect(page.locator("[aria-busy=true]")).toHaveCount(0);
    await expect(page.locator(".problem")).toHaveCount(0);
  }
  await page.getByRole("tab", { name: "Scan plan" }).click();
  for (const chip of await page.locator(".chip").all()) {
    await chip.click();
    // The recorded schema renamed fare, so a filter on it is rightly refused.
    await expect(page.locator("#panel .lede, #panel .problem")).toHaveCount(1);
    await expect(page.locator("#panel")).not.toContainText("not in the recording");
  }
});

test("the guided demo plays through, twice", async ({ page }) => {
  await page.goto("/");
  for (let round = 0; round < 2; round++) {
    await page.getByRole("button", { name: "Start guided demo" }).click();
    for (let i = 1; i <= 7; i++) {
      await expect(page.locator(".demo-controls")).toContainText(`Step ${i} of 7, recorded`);
      await page.getByRole("button", { name: "Next" }).click();
      await expect(page.getByRole("alert")).toHaveCount(0);
    }
    await page.getByRole("button", { name: "Close" }).click();
  }
});
