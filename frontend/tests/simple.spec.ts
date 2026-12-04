import { expect, test } from "@playwright/test";
import fs from "node:fs";
import path from "node:path";

// The defaults a new user gets: automatic analysis and the simple view. Real 4K HDR tripod footage, nothing mocked.
test.use({ storageState: { cookies: [], origins: [] } });
const CLIP = path.resolve(import.meta.dirname, "../../data/tripod_nov09/originals/IMG_7238.MOV");

test("upload, automatic analysis, simple view, and two-click route setup", async ({ page, request }) => {
  test.skip(!fs.existsSync(CLIP), "Tripod footage is private and not present");
  test.setTimeout(480_000);
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await page.setViewportSize({ width: 1280, height: 1500 });
  await page.goto("/");
  await expect(page.getByTestId("auto-analyze")).toBeChecked();
  await page.getByTestId("file-input").setInputFiles(CLIP);

  // No bounds screen and no Analyze button: the review appears by itself.
  await expect(page.getByRole("heading", { name: /Opportunities \(\d+\)/ })).toBeVisible({ timeout: 300_000 });
  await expect(page.getByTestId("start-analysis")).toHaveCount(0);
  const attemptId = page.url().split("/").pop()!;
  const attempt = await (await request.get(`/api/attempts/${attemptId}`)).json();
  expect(attempt.analyses).toHaveLength(1);
  expect(attempt.analyses[0].attempt_bounds_ms).toEqual({ start: 0, end: attempt.duration_ms });
  const runId = attempt.analyses[0].id;

  // First view: the main opportunities with their timeline markers, without the evidence panels.
  await expect(page.getByTestId("tab-moments")).toHaveAttribute("aria-selected", "true");
  await expect(page.getByTestId("timeline-event")).toHaveCount(0);
  await expect(page.getByTestId("movement-chart")).toHaveCount(0);
  const coaching = await (await request.get(`/api/analyses/${runId}/coaching`)).json();
  expect(await page.getByTestId("cue-card").count()).toBe(coaching.top_card_ids.length);
  expect(coaching.top_card_ids.length).toBeLessThanOrEqual(5);
  if (coaching.cards.length > coaching.top_card_ids.length) {
    await page.getByTestId("toggle-all-cards").click();
    await expect(page.getByTestId("cue-card")).toHaveCount(coaching.cards.length);
  }
  await expect(page.getByTestId("timeline-cue")).toHaveCount(coaching.cards.length);
  await page.getByTestId("tab-evidence").click();
  await expect(page.getByTestId("glance")).toContainText("hand moves tracked");
  await page.getByTestId("tab-route").click();

  // Route setup: a box around the climb, a box around one hold, a click on the start, then save.
  await page.getByTestId("route-setup-open").click();
  const svg = page.getByTestId("route-setup-svg");
  await expect(svg).toBeVisible({ timeout: 60_000 });
  await svg.scrollIntoViewIfNeeded();
  const clickAt = async (x: number, y: number) => {
    const point = await svg.evaluate((node, [px, py]) => {
      const s = node as SVGSVGElement;
      const p = new DOMPoint(px * s.viewBox.baseVal.width, py * s.viewBox.baseVal.height).matrixTransform(s.getScreenCTM()!);
      return { x: p.x, y: p.y };
    }, [x, y]);
    await page.mouse.click(point.x, point.y);
  };
  const dragBox = async (x0: number, y0: number, x1: number, y1: number) => {
    const at = (x: number, y: number) => svg.evaluate((node, [px, py]) => {
      const s = node as SVGSVGElement;
      const p = new DOMPoint(px * s.viewBox.baseVal.width, py * s.viewBox.baseVal.height).matrixTransform(s.getScreenCTM()!);
      return { x: p.x, y: p.y };
    }, [x, y]);
    const a = await at(x0, y0), b = await at(x1, y1);
    await page.mouse.move(a.x, a.y); await page.mouse.down(); await page.mouse.move((a.x + b.x) / 2, (a.y + b.y) / 2); await page.mouse.move(b.x, b.y); await page.mouse.up();
  };
  await clickAt(0.5, 0.5);                                    // a click is not a box around the climb
  await expect(page.getByTestId("route-setup").getByRole("alert")).toContainText("Drag a box around your whole climb");
  await dragBox(0.03, 0.03, 0.97, 0.97);
  await expect(page.getByTestId("route-region")).toHaveCount(1);
  await expect(page.getByTestId("route-step")).toContainText("Step 2 of 3");
  await dragBox(0.414, 0.632, 0.474, 0.666);                  // a box around a saturated blue hold of this route
  await expect(page.getByTestId("proposed-hold").first()).toBeVisible({ timeout: 30_000 });
  const proposed = await page.getByTestId("proposed-hold").count();
  console.log(`proposed holds ${proposed}`);
  expect(proposed).toBeGreaterThanOrEqual(6);
  await expect(page.locator('[data-testid="proposed-hold"][data-role="finish"]')).toHaveCount(1);
  await expect(page.locator('[data-testid="proposed-hold"][data-role="start"]')).toHaveCount(0);   // start is never guessed
  await expect(page.getByTestId("route-save")).toBeDisabled();
  await expect(page.getByTestId("route-step")).toContainText("Step 3 of 3");
  expect((await (await request.get(`/api/attempts/${attemptId}/hold-maps`)).json())).toHaveLength(0);   // nothing saved yet
  await page.locator('[data-testid="proposed-hold"][data-role=""]').first().click({ timeout: 10_000 });    // any plain route hold as the start
  await expect(page.locator('[data-testid="proposed-hold"][data-role="start"]')).toHaveCount(1);
  // Any hold can be made the finish by clicking through start to finish; the proposed finish then becomes a route hold.
  const holdsNow = page.getByTestId("proposed-hold");
  const target = await svg.evaluate((node) => {
    const circles = [...node.querySelectorAll('[data-testid="proposed-hold"]')];
    let best = -1;
    circles.forEach((c, i) => { if (c.getAttribute("data-role") === "" && (best < 0 || Number(c.getAttribute("cy")) < Number(circles[best].getAttribute("cy")))) best = i; });
    const view = (node as SVGSVGElement).viewBox.baseVal;
    return { index: best, x: Number(circles[best].getAttribute("cx")) / view.width, y: Number(circles[best].getAttribute("cy")) / view.height };
  });
  const oldFinish = await svg.evaluate((node) => [...node.querySelectorAll('[data-testid="proposed-hold"]')].findIndex((c) => c.getAttribute("data-role") === "finish"));
  await holdsNow.nth(target.index).click({ timeout: 10_000 });
  await expect(holdsNow.nth(target.index)).toHaveAttribute("data-role", "start");
  await holdsNow.nth(target.index).click({ timeout: 10_000 });
  await expect(holdsNow.nth(target.index)).toHaveAttribute("data-role", "finish");
  await expect(holdsNow.nth(oldFinish)).toHaveAttribute("data-role", "");
  await expect(page.locator('[data-testid="proposed-hold"][data-role="finish"]')).toHaveCount(1);
  // A hold the color match missed can be added by clicking bare wall; it is saved with the rest.
  const bare = await svg.evaluate((node) => {
    const s = node as SVGSVGElement, w = s.viewBox.baseVal.width, h = s.viewBox.baseVal.height;
    const centers = [...s.querySelectorAll("circle")].map((c) => [Number(c.getAttribute("cx")) / w, Number(c.getAttribute("cy")) / h]);
    const spots = [[0.1, 0.1], [0.9, 0.1], [0.1, 0.5], [0.9, 0.5], [0.1, 0.9], [0.9, 0.9], [0.5, 0.1]];
    return spots.find(([x, y]) => centers.every(([cx, cy]) => Math.hypot(cx - x, cy - y) > 0.12))!;
  });
  await clickAt(bare[0], bare[1]);
  await expect(page.locator('[data-testid="proposed-hold"][data-added="true"]')).toHaveCount(1);
  await expect(page.getByTestId("proposed-hold")).toHaveCount(proposed + 1);
  await page.getByTestId("route-save").click();

  // The saved route appears on the wall, is checked against the video, and feeds the route panels.
  await expect(page.getByTestId("beta-figure")).toBeVisible({ timeout: 60_000 });
  // The replay plays on the wall picture with the climber removed, not on the video frame.
  const wall = page.getByTestId("beta-wall").first();
  await expect(wall).toHaveAttribute("data-clean", "1");
  await expect(wall).toHaveAttribute("src", /\/api\/hold-maps\/[0-9a-f]+\/wall-image$/);
  await expect.poll(() => wall.evaluate((img) => (img as HTMLImageElement).naturalWidth), { timeout: 30_000 }).toBeGreaterThan(0);
  const maps = await (await request.get(`/api/attempts/${attemptId}/hold-maps`)).json();
  expect(maps).toHaveLength(1);
  expect(maps[0].holds).toHaveLength(proposed + 1);
  expect(maps[0].holds.filter((h: { role: string }) => h.role === "start")).toHaveLength(1);
  const finishes = maps[0].holds.filter((h: { role: string; use: string }) => h.role === "finish");
  expect(finishes).toHaveLength(1);
  expect(["hand", "both"]).toContain(finishes[0].use);
  expect(finishes[0].x).toBeCloseTo(target.x, 3);   // the hold chosen as finish, not the proposed one
  expect(finishes[0].y).toBeCloseTo(target.y, 3);
  await expect(page.getByTestId("observed-route")).toBeVisible({ timeout: 60_000 });
  const after = await (await request.get(`/api/analyses/${runId}/coaching`)).json();
  console.log(`alignment ${after.hold_map.alignment.status}; visits ${after.observed_route.visits.length}; unvisited ${after.observed_route.unvisited.length}; uses ${maps[0].holds.filter((h: { use: string }) => h.use).length}/${maps[0].holds.length}`);
  expect(after.hold_map.alignment.status).toBe("fixed_verified");
  const beta = await (await request.get(`/api/analyses/${runId}/candidate-beta`)).json();
  console.log(`candidate status ${beta.status}; candidates ${beta.candidates.length}; needs ${JSON.stringify(beta.needs)}`);
  expect(["ready", "no_candidate"]).toContain(beta.status);
  // Distances on this real wall are measured on the wall plane recovered from its bolt holes.
  console.log(`perspective ${JSON.stringify({ applied: beta.perspective.applied, bolts: beta.perspective.bolts_used, change: beta.perspective.scale_change, tilt: beta.perspective.tilt?.angle_to_camera_deg, reason: beta.perspective.reason })}`);
  expect(beta.perspective.applied).toBe(true);
  expect(beta.perspective.bolts_used).toBeGreaterThan(100);
  expect(beta.perspective.scale_change).toBeGreaterThan(1.1);
  await expect(page.getByTestId("perspective-note")).toHaveAttribute("data-applied", "yes");
  await expect(page.getByTestId("perspective-note")).toContainText("square grid");
  const uncorrected = await (await request.get(`/api/analyses/${runId}/candidate-beta?rectify=false`)).json();
  expect(uncorrected.perspective.applied).toBe(false);
  const editor = await page.context().newPage();
  await editor.goto(`/#/holds/${attemptId}`);
  await editor.getByRole("button", { name: /Open map/ }).click();
  await editor.getByTestId("grid-toggle").check();
  await expect(editor.getByTestId("grid-point").first()).toBeVisible({ timeout: 60_000 });
  expect(await editor.getByTestId("grid-point").count()).toBeGreaterThan(100);
  await editor.close();

  // The evidence tab brings the limb tracks and chart, and a reload returns to the opportunities.
  await page.getByTestId("tab-evidence").click();
  await expect(page.getByTestId("timeline-event").first()).toBeVisible();
  await expect(page.getByTestId("movement-chart")).toBeVisible();
  await page.reload();
  await expect(page.getByTestId("cue-card").first()).toBeVisible({ timeout: 30_000 });

  await page.setViewportSize({ width: 390, height: 800 });
  await expect(page.getByTestId("cue-card").first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBeLessThanOrEqual(0);
  expect(errors).toEqual([]);
  page.on("dialog", (dialog) => dialog.accept());
  await page.getByTestId("attempt-menu").click();
  await page.getByRole("button", { name: "Delete attempt" }).click();
  await expect(page.getByRole("heading", { name: /Your attempts/ })).toBeVisible();
});
