// Optional browser smoke test against tests/preview_incidents.py on loopback.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
async function check() {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_BIN || undefined });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.goto("http://127.0.0.1:8766/incidents#leaf-102");
    await page.getByLabel("lab 访问令牌").fill("lab-replay");
    await page.getByRole("button", { name: "进入工作台" }).click();
    await page.getByText("端口映射已确认", { exact: true }).waitFor();
    const timeline = page
      .locator("section")
      .filter({ has: page.getByRole("heading", { name: "日志时间线" }) });
    assert.equal(await timeline.locator("summary").count(), 5);
    assert.match(await page.locator(".endpoints").innerText(), /Ethernet5/);
    assert.match(await page.locator(".diff pre").innerText(), /\+  description uplink to lab-spine-a/);
    await page.locator('a[href="#red-leaf-102"]').click();
    await page.getByText("其他 VRF 的直连路由", { exact: false }).waitFor();
    assert.equal(await timeline.locator("summary").count(), 4);
    assert.equal(await page.locator(".endpoints").count(), 0);
    assert.ok(!(await page.locator("#detail").innerText()).includes("Ethernet5"));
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
