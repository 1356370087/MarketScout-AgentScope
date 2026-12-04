import { expect, test } from "@playwright/test";
import { authenticatedRequest } from "./authenticated-request";

const email = process.env.E2E_ADMIN_EMAIL;
const password = process.env.E2E_ADMIN_PASSWORD;

test.describe("self-hosted IAM", () => {
  test.skip(!email || !password, "Set E2E_ADMIN_EMAIL and E2E_ADMIN_PASSWORD for live IAM E2E");

  test("logs in through BFF, exposes no JWT, and opens admin control plane", async ({ page, context }) => {
    await page.goto("/login");
    await page.getByLabel(/邮箱/).fill(email!);
    await page.locator('input[type="password"]').first().fill(password!);
    await page.getByRole("button", { name: /^(进入研究台|登录并继续)$/ }).click();
    await expect(page).toHaveURL(/\/research\/new$/);
    if ((page.viewportSize()?.width ?? 1440) < 768) {
      await page.getByRole("button", { name: "打开导航" }).click();
      await expect(page.getByRole("dialog", { name: "导航", exact: true })).toBeVisible();
    }
    const identityResponse = await authenticatedRequest(page).get("/api/iam/auth/me");
    expect(identityResponse.ok()).toBeTruthy();
    const identity = await identityResponse.json();
    await expect(page.getByText(identity.display_name || identity.email, { exact: true }).filter({ visible: true })).toBeVisible();

    const cookies = await context.cookies();
    expect(cookies.find((cookie) => cookie.name === "odr.access")?.httpOnly).toBe(true);
    expect(cookies.find((cookie) => cookie.name === "odr.refresh")?.httpOnly).toBe(true);
    const browserStorage = await page.evaluate(() => JSON.stringify({ local: { ...localStorage }, session: { ...sessionStorage } }));
    expect(browserStorage).not.toContain("eyJ");

    await page.getByRole("link", { name: "切换到管理后台" }).filter({ visible: true }).click();
    if ((page.viewportSize()?.width ?? 1440) < 740) {
      await page.getByRole("button", { name: "切换管理导航" }).click();
    }
    await page.getByRole("link", { name: "成员与权限", exact: true }).click();
    await expect(page.getByRole("heading", { name: "成员与权限" })).toBeVisible();
    await expect(page.getByText(email!, { exact: true }).filter({ visible: true }).first()).toBeVisible();
  });

  test("creates a real research run when explicitly enabled", async ({ page }) => {
    test.skip(process.env.E2E_RUN_RESEARCH !== "true", "Set E2E_RUN_RESEARCH=true for the paid live model run");
    await page.goto("/login");
    await page.getByLabel(/邮箱/).fill(email!);
    await page.locator('input[type="password"]').first().fill(password!);
    await page.getByRole("button", { name: /^(进入研究台|登录并继续)$/ }).click();
    await page.getByLabel("研究问题").fill("请比较 2025 年 PostgreSQL 17 与 16 在 JSON 与查询规划方面的关键变化，并给出可核验来源。");
    await page.getByRole("button", { name: /启动研究/ }).click();
    const capabilities = await (await authenticatedRequest(page).get("/api/research/capabilities")).json();
    if (capabilities.managed_configuration) {
      await page.getByRole("button", { name: "确认配置并启动" }).click();
    }
    await expect(page).toHaveURL(/\/research\/[^/]+$/);
    await expect(page.getByText(/已连接|连接中|运行中/).first()).toBeVisible({ timeout: 20_000 });
  });
});
