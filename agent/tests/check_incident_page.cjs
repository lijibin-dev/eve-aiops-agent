// Optional browser smoke test against tests/preview_incidents.py on loopback.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const withQwen = process.argv.includes("--with-qwen");
async function checkAdvice(page, vrf) {
  const button = page.getByRole("button", { name: "生成排查建议" });
  const [response] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/analyses?") && r.request().method() === "POST", { timeout: 140_000 }),
    button.click(),
  ]);
  assert.equal(response.status(), 200);
  const advice = await response.json();
  assert.equal(advice.status, "ready");
  const panel = page.locator("section").filter({ has: page.getByRole("heading", { name: "Qwen 排查建议" }) });
  await panel.getByRole("heading", { name: "建议核查顺序" }).waitFor();
  const refs = panel.locator(".references button");
  assert.ok(await refs.count() > 0);
  for (const id of new Set(["facts", "next_checks", "counterevidence", "hypotheses"].flatMap(
    (key) => advice[key].flatMap((item) => item.evidence_ids)
  ))) {
    const cited = panel.getByTitle(id, { exact: true }).first();
    await cited.click();
    assert.ok(await page.evaluate(() => document.activeElement?.closest("details")?.open));
    assert.ok((await page.locator("summary:focus").locator("..").innerText()).includes(id));
  }
  if (vrf === "RED") assert.ok(advice.missing_evidence.length > 0);
  await panel.getByLabel("反馈理由").fill("合成回放验收，证据引用可打开。");
  await panel.getByRole("button", { name: "保存反馈" }).click();
  await panel.getByText("有用 · lab-demo", { exact: false }).waitFor();
  await page.getByRole("button", { name: "刷新证据" }).click();
  const saved = panel.getByRole("button", { name: new RegExp(advice.job_id.slice(0, 8)) });
  await saved.click();
  await panel.getByText("有用 · lab-demo", { exact: false }).waitFor();
  console.log(vrf, advice.model_id, advice.job_id, advice.counterevidence.map((v) => v.text));
}
async function check() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN || undefined });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto("http://127.0.0.1:" + (process.env.PREVIEW_PORT || "8766") + "/incidents#leaf-102");
    await page.getByLabel("lab 访问令牌").fill("lab-replay");
    await page.getByRole("button", { name: "进入工作台" }).click();
    await page.getByText("端口映射已确认", { exact: true }).waitFor();
    const timeline = page
      .locator("section")
      .filter({ has: page.getByRole("heading", { name: "日志时间线" }) });
    assert.equal(await timeline.locator("summary").count(), 5);
    assert.match(await page.locator(".endpoints").innerText(), /Ethernet5/);
    if (process.argv.includes("--peer-removed")) {
      assert.match(await page.locator(".diff pre").innerText(), /-    neighbor 192\.0\.2\.1 remote-as 65101/);
      await page.getByText(/实际变更时刻及因果关系待查/).first().waitFor();
      const history = page.locator(".analysis-history button");
      await history.first().click();
      const finding = page.locator("li").filter({ hasText: "该差异是邻居中断的竞争解释" }).first();
      for (const [label, time] of [["事前配置", "09:40:00"], ["事后配置", "09:43:00"]]) {
        await finding.getByRole("button", { name: label, exact: true }).click();
        const focused = page.locator(".analysis-evidence details[open] summary:focus");
        assert.ok((await focused.innerText()).includes(time));
      }
      assert.deepEqual(errors, []);
      console.log("PASS peer removal, archived advice and both snapshot citations");
      return;
    }
    assert.match(await page.locator(".diff pre").innerText(), /\+  description uplink to lab-spine-a/);
    if (withQwen) {
      const analyses = "**/api/incidents/*/analyses?**";
      await page.route(analyses, (route) => route.fulfill({ status: 502, body: "{}" }), { times: 1 });
      await page.getByRole("button", { name: "生成排查建议" }).click();
      await page.getByText("模型未返回有效建议", { exact: false }).waitFor();
      assert.equal(await timeline.locator("summary").count(), 5);
      await checkAdvice(page, "BLUE");
    } else {
      await page.getByText("本地模型未配置", { exact: false }).waitFor();
    }
    await page.locator('a[href="#red-leaf-102"]').click();
    await page.getByText("其他 VRF 的直连路由", { exact: false }).waitFor();
    assert.equal(await timeline.locator("summary").count(), 4);
    assert.equal(await page.locator(".endpoints").count(), 0);
    assert.ok(!(await page.locator("#detail").innerText()).includes("Ethernet5"));
    if (withQwen) await checkAdvice(page, "RED");
    await page.setViewportSize({ width: 390, height: 844 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.getByRole("button", { name: "锁定" }).click();
    await page.getByLabel("lab 访问令牌").waitFor();
    assert.ok(!(await page.locator("body").innerText()).includes("192.0.2.1"));
    assert.deepEqual(errors, []);
    console.log("PASS BLUE / RED review, mobile layout and lock");
  } finally {
    await browser.close();
  }
}
check().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
