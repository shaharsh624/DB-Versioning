import { expect, test, type Page } from "@playwright/test";

// Driven by tests/integration/test_web_e2e.py: a real pgv server, real PostgreSQL, two commits pushed.
const PASSWORD = process.env.PGV_E2E_PASSWORD!;
const SECRET = process.env.PGV_E2E_SECRET!;

async function signIn(page: Page, user: string) {
  await page.goto("/");
  await page.getByLabel("Username").fill(user);
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Repositories" })).toBeVisible();
}

async function openLatestCommit(page: Page) {
  await page.getByRole("link", { name: "shop" }).click();
  await expect(page.getByRole("cell", { name: "change the secret" })).toBeVisible();
  await page.getByRole("row", { name: /change the secret/ }).getByRole("link").click();
  await expect(page.getByRole("heading", { name: "change the secret" })).toBeVisible();
}

test("a reader with view_data browses history and sees the changed values", async ({ page }) => {
  await signIn(page, "erin");
  await openLatestCommit(page);
  await expect(page.getByText(SECRET)).toBeVisible();
  await expect(page.getByText("Row values hidden")).toHaveCount(0);
  await page.getByRole("button", { name: "Sign out" }).click();
  await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
});

test("a reader without view_data sees which rows changed, never a value", async ({ page }) => {
  await signIn(page, "dana");
  await openLatestCommit(page);
  await expect(page.getByText("Row values hidden")).toBeVisible();
  expect(await page.content()).not.toContain(SECRET);
});

test("a wrong password is refused", async ({ page }) => {
  await page.goto("/");
  await page.getByLabel("Username").fill("erin");
  await page.getByLabel("Password").fill("not the password at all");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByText("wrong username or password")).toBeVisible();
});

test("a writer opens a merge request, sees a clean preview and merges it", async ({ page }) => {
  await signIn(page, "alice");
  await page.getByRole("link", { name: "shop" }).click();
  await page.getByRole("link", { name: "New merge request" }).click();
  await page.getByRole("textbox", { name: "Merge", exact: true }).click();
  await page.getByRole("option", { name: "feature" }).click();
  await page.getByLabel("Title").fill("Bring in the feature");
  await page.getByRole("button", { name: "Open merge request" }).click();
  await expect(page.getByRole("heading", { name: /Bring in the feature/ })).toBeVisible();
  await expect(page.getByText("clean", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Merge", exact: true }).click();
  await expect(page.getByText("Merged", { exact: true })).toBeVisible();
});

test("a writer resolves a conflict in the browser, then merges", async ({ page }) => {
  await signIn(page, "alice");
  await page.getByRole("link", { name: "shop" }).click();
  await page.getByRole("link", { name: "New merge request" }).click();
  await page.getByRole("textbox", { name: "Merge", exact: true }).click();
  await page.getByRole("option", { name: "clash" }).click();
  await page.getByLabel("Title").fill("Clashing notes");
  await page.getByRole("button", { name: "Open merge request" }).click();
  await expect(page.getByText("modify/modify", { exact: true })).toBeVisible();
  await page.getByText("theirs", { exact: true }).click();
  await page.getByRole("button", { name: "Save resolution" }).click();
  await expect(page.getByText("Every conflict has a resolution")).toBeVisible();
  await page.getByRole("button", { name: "Run preview" }).click();
  await expect(page.getByText("clean", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Merge", exact: true }).click();
  await expect(page.getByText("Merged", { exact: true })).toBeVisible();
});
