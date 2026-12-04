import { expect, test } from "@playwright/test";
import { interruptNativeRun } from "./native-faults";
import { authenticatedRequest } from "./authenticated-request";

// 仅在显式指定的真实原生部署执行；每个来源模式都必须提供真实可访问资料。
test.skip(process.env.E2E_NATIVE_FULL !== "true", "设置 E2E_NATIVE_FULL=true 执行真实模型与搜索验收");
test.describe.configure({ mode: "serial" });

for (const mode of ["web", "documents", "hybrid", "specific"]) {
  test(`native ${mode}: approvals, report, reload, usage and publication`, async ({ page }, testInfo) => {
    const selections = JSON.parse(process.env.E2E_SOURCE_SELECTIONS ?? "{}");
    const overrides = JSON.parse(process.env.E2E_RUN_CONFIG ?? "{}");
    const runSeconds = Number(overrides.run_deadline_seconds ?? process.env.E2E_RUN_DEADLINE_SECONDS ?? 3600);
    const waitSeconds = Number(process.env.E2E_RESEARCH_TIMEOUT_SECONDS ?? runSeconds + 300);
    test.setTimeout((waitSeconds + 180) * 1000);
    const selection = selections[mode] ?? (mode === "web" ? { mode: "web" } : undefined);
    expect(selection, `E2E_SOURCE_SELECTIONS 缺少 ${mode} 的真实资料选择`).toBeTruthy();
    if (process.env.E2E_ADMIN_EMAIL && process.env.E2E_ADMIN_PASSWORD) {
      await page.goto("/login");
      await page.getByLabel(/邮箱/).fill(process.env.E2E_ADMIN_EMAIL);
      await page.locator('input[type="password"]').first().fill(process.env.E2E_ADMIN_PASSWORD);
      await page.getByRole("button", { name: /^(进入研究台|登录并继续)$/ }).click();
      await expect(page).toHaveURL(/\/research\/new$/);
    } else {
      expect(process.env.NEXT_PUBLIC_LOCAL_DEV_AUTH_BYPASS).toBe("true");
    }
    const api = authenticatedRequest(page);
    const created = await api.post("/api/research/runs", { data: {
      messages: [{ role: "user", content: process.env.E2E_RESEARCH_QUESTION ?? "基于所选资料比较 PostgreSQL 17 与 16 的查询规划变化，给出可核验引用。" }],
      source_selection: selection,
      configurable: { allow_clarification: false, enable_human_in_loop: true, enable_async_research: true, run_deadline_seconds: runSeconds, ...overrides },
    } });
    expect(created.ok(), await created.text()).toBeTruthy();
    const { run_id: runId } = await created.json();
    console.log(`Native E2E run: ${runId}`);
    let completed = false;
    let faultInjected = false;
    try {
      await page.goto(`/research/${runId}`);
      let snapshot;
      await expect.poll(async () => {
        const response = await api.get(`/api/research/runs/${runId}`);
        expect(response.ok()).toBeTruthy();
        snapshot = await response.json();
        expect(snapshot.engine).toBe("agentscope");
        expect(["failed", "cancelled"]).not.toContain(snapshot.status);
        const fault = process.env.E2E_FAULT_SCENARIO;
        if (fault && !faultInjected && snapshot.status === "running") {
          faultInjected = interruptNativeRun(runId, fault);
          if (faultInjected && fault === "api-gateway-kill") {
            // 等待旧租约自然过期，不修改 TTL、不清空 fence。
            await page.waitForTimeout(35_000);
            await expect.poll(async () => {
              try { return (await api.post(`/api/research/runs/${runId}/resume`, { data: {} })).status(); }
              catch { return 0; }
            }, { timeout: 90_000 }).toBe(202);
            await page.reload();
          }
        }
        if (snapshot.pending_human_action || snapshot.pending_security_approvals?.length) {
          const dialog = page.getByRole("dialog");
          if (!(await dialog.isVisible())) await page.getByRole("button", { name: /审批中心/ }).click();
          const approve = page.getByRole("button", { name: "批准并继续", exact: true });
          const allow = page.getByRole("button", { name: /^(允许一次|允许此次访问)$/ });
          if (await approve.isVisible()) await approve.click();
          else if (await allow.isVisible()) await allow.click();
        }
        return snapshot.status;
      }, { timeout: waitSeconds * 1000, intervals: [2000] }).toBe("completed");
      completed = true;
      if (process.env.E2E_FAULT_SCENARIO) expect(faultInjected, "故障窗口没有触发，不能记为通过").toBe(true);
      const final = await (await api.get(`/api/research/runs/${runId}`)).json();
      expect(final.output.markdown.length).toBeGreaterThan(100);
      expect(final.output.markdown).toMatch(/https?:\/\/|local:\/\/|\/documents\//);
      if (overrides.report_review_enabled) {
        expect(final.output.report_review?.decision).toBe("pass");
        expect(final.output.report_review?.degraded).not.toBe(true);
      }
      await page.reload();
      await page.getByRole("tab", { name: "报告", exact: true }).click();
      await expect(page.locator(".report-shell")).toContainText(final.output.markdown.replace(/^#+\s*/gm, "").slice(0, 15));
      const reportScreenshot = testInfo.outputPath("native-report.png");
      await page.screenshot({ path: reportScreenshot, fullPage: true });
      await testInfo.attach("native-report", { path: reportScreenshot, contentType: "image/png" });
      const usageResponse = await api.get(`/api/research/runs/${runId}/usage`);
      expect(usageResponse.ok()).toBeTruthy();
      const usage = await usageResponse.json();
      expect(usage.totals.calls.attempts).toBeGreaterThan(0);
      const publicationResponse = await api.post(`/api/research/runs/${runId}/publications`, { data: { format: "markdown" } });
      expect(publicationResponse.ok(), await publicationResponse.text()).toBeTruthy();
      const publication = await publicationResponse.json();
      await expect.poll(async () => (await (await api.get(`/api/research/runs/${runId}/publications/${publication.publication_id}`)).json()).status,
        { timeout: 120_000 }).toBe("completed");
      const download = await api.get(`/api/research/runs/${runId}/publications/${publication.publication_id}/download`);
      expect(download.ok()).toBeTruthy();
      expect((await download.body()).length).toBeGreaterThan(100);
      await testInfo.attach("native-e2e-evidence", { body: JSON.stringify({ runId, mode, engine: final.engine, usage, publication }), contentType: "application/json" });
    } finally {
      if (!completed) await api.post(`/api/research/runs/${runId}/cancel`);
    }
  });
}
