import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { setTimeout as delay } from 'node:timers/promises';

const requireFrontend = createRequire(new URL('../../frontend/package.json', import.meta.url));
const { chromium } = requireFrontend('playwright');
const [base, original, target, scenario] = process.argv.slice(2);
const releaseRoute = '#/admin/releases';
const stableReleasePath = `/version-management/${releaseRoute}`;
const deploymentSessionPath = '/api/deployment/session/';
const deploymentJobsPath = '/api/deployment/jobs/';

async function readHealth(page, expectedVersion) {
  const response = await page.request.get('/deployment-health/');
  assert.equal(response.status(), 200);
  assert.deepEqual(await response.json(), { status: 'ok', version: expectedVersion });
}

async function verifyApplication(page, expectedVersion) {
  await readHealth(page, expectedVersion);
  // 使用页面自己的同源请求，沿用 Chrome 的回环 Cookie 策略。
  const { status, results } = await page.evaluate(async () => {
    const response = await fetch('/api/bots/');
    return { status: response.status, results: response.ok ? (await response.json()).results : [] };
  });
  assert.equal(status, 200);
  assert.ok(results.some((bot) => bot.name === process.env.BOT_SMOKE_RECORD && bot.enabled === false),
    'The SQLite record must survive the version switch.');
  const index = await page.request.get('/');
  assert.equal(index.status(), 200);
  const indexBytes = await index.body();
  const html = indexBytes.toString('utf8');
  const candidateDigest = process.env.BOT_SMOKE_CANDIDATE_INDEX_SHA256;
  if (expectedVersion === process.env.BOT_SMOKE_CANDIDATE && candidateDigest) {
    assert.equal(createHash('sha256').update(indexBytes).digest('hex'), candidateDigest);
  } else {
    assert.ok(html.includes(`<!-- bot-smoke-release:${expectedVersion} -->`));
  }
  const entry = await page.evaluate((html) => {
    const document = new DOMParser().parseFromString(html, 'text/html');
    return document.querySelector('script[type=module][src]')?.getAttribute('src');
  }, html);
  assert.ok(entry, 'The installed Vben build must supply a JavaScript entry point.');
  const asset = await page.request.get(entry);
  assert.equal(asset.status(), 200);
  assert.match(asset.headers()['content-type'], /javascript/);
}

async function stayInModule(page, operation) {
  const originalUrl = page.url();
  const originalPageCount = page.context().pages().length;
  const visited = [];
  function trackMainFrame(frame) {
    if (frame === page.mainFrame()) {
      visited.push(frame.url());
    }
  }
  page.on('framenavigated', trackMainFrame);
  try {
    await operation();
    assert.equal(page.url(), originalUrl);
    assert.equal(page.context().pages().length, originalPageCount);
    assert.deepEqual(visited, [], 'The operation must stay inside the mounted Vben module.');
  } finally {
    page.off('framenavigated', trackMainFrame);
  }
}

function waitForPost(page, path) {
  return page.waitForResponse((response) =>
    response.request().method() === 'POST' && new URL(response.url()).pathname === path);
}

async function reviewLegacyRecharge(page) {
  const bot = process.env.BOT_SMOKE_REVIEW_BOT;
  const order = process.env.BOT_SMOKE_REVIEW_ORDER;
  await page.goto(`/#/admin/commerce/recharges?bot=${bot}`);
  const row = page.getByRole('row').filter({ has: page.getByText(order, { exact: true }) });
  await row.getByRole('button', { name: /^详\s*情$/ }).click();
  const detail = page.getByRole('dialog', { name: '充值详情' });
  await detail.getByText(order, { exact: true }).waitFor({ state: 'visible' });
  await stayInModule(page, async () => {
    await detail.getByRole('button', { name: '审核到账申请', exact: true }).click();
    await detail.getByRole('radio', { name: /索引\s*4\b/ }).check();
    await detail.getByRole('button', { name: '核对入账', exact: true }).click();
    await detail.getByLabel('我已核验链上实际到账及申请人归属').check();
    const submitted = waitForPost(page, `/api/commerce/recharges/${order}/review/`);
    await detail.getByRole('button', { name: '确认入账', exact: true }).click();
    const response = await submitted;
    assert.equal(response.status(), 200);
    const result = await response.json();
    assert.equal(result.bot, Number(bot));
    assert.equal(result.order_number, order);
    assert.equal(result.status, 'credited');
    await detail.getByText('已入账', { exact: true }).waitFor({ state: 'visible' });
    await detail.getByText('历史申请', { exact: true }).waitFor({ state: 'visible' });
  });
}

async function waitForCurrentVersion(page, version) {
  await page.getByTestId('current-version').filter({ hasText: version }).waitFor({ state: 'visible' });
}

async function openStableModule(page) {
  await page.goto(stableReleasePath);
  assert.equal(page.url(), new URL(stableReleasePath, base).href);
}

async function login(page) {
  await page.getByLabel('管理员账号').fill(process.env.DJANGO_SUPERUSER_USERNAME);
  await page.getByLabel('密码', { exact: true }).fill(process.env.DJANGO_SUPERUSER_PASSWORD);
  await stayInModule(page, async () => {
    const submitted = waitForPost(page, deploymentSessionPath);
    await page.getByRole('button', { name: '登录版本管理', exact: true }).click();
    assert.equal((await submitted).status(), 200);
    await waitForCurrentVersion(page, original);
  });
}

async function changeVersion(page, action, version, status) {
  const updating = action === 'upgrade';
  await stayInModule(page, async () => {
    if (updating) {
      await page.getByTestId('upgrade-version').filter({ hasText: version }).waitFor({ state: 'visible' });
    } else {
      await page.getByLabel('回退目标版本').selectOption(version);
    }
    const buttonName = updating ? '在线升级' : '版本回退';
    await page.getByRole('button', { name: buttonName, exact: true }).click();
    const dialog = page.getByRole('dialog', { name: `确认${buttonName}`, exact: true });
    await dialog.getByText(version, { exact: false }).first().waitFor({ state: 'visible' });
    const confirmButton = updating ? '确认升级' : '确认回退';
    const submitted = waitForPost(page, deploymentJobsPath);
    await dialog.getByRole('button', { name: confirmButton, exact: true }).click();
    const response = await submitted;
    assert.equal(response.status(), 202);
    const { job } = await response.json();
    assert.ok(job.id, 'The version switch response must identify the accepted job.');
    assert.equal(job.action, action);
    assert.equal(job.target_version, version);
    const terminalJob = page.locator(`[data-testid="release-job"][data-job-id="${job.id}"]:is([data-status="succeeded"], [data-status="failed"])`);
    await terminalJob.waitFor({ state: 'visible', timeout: Number(process.env.BOT_SMOKE_JOB_TIMEOUT_MS ?? 300_000) });
    assert.equal(await terminalJob.getAttribute('data-status'), status, await terminalJob.textContent());
  });
}

const browser = await chromium.launch({
  executablePath: process.env.BOT_SMOKE_CHROME || undefined,
  headless: true,
});
try {
  const page = await browser.newPage({ baseURL: base });
  await openStableModule(page);
  assert.equal((await page.request.get(deploymentJobsPath)).status(), 401);
  await login(page);
  if (scenario === 'rollback-retry') {
    await verifyApplication(page, original);
    await changeVersion(page, 'rollback', target, 'succeeded');
    await waitForCurrentVersion(page, target);
    await verifyApplication(page, target);
    await changeVersion(page, 'upgrade', original, 'succeeded');
    await waitForCurrentVersion(page, original);
    await verifyApplication(page, original);
    console.log(`已验证回退至 ${target} 后再次升级至 ${original}，数据和会话保持有效。`);
  } else if (scenario === 'upgrade' || scenario === 'switch') {
    await verifyApplication(page, original);
    await changeVersion(page, 'upgrade', target, 'succeeded');
    await waitForCurrentVersion(page, target);
    await verifyApplication(page, target);
    const session = await page.evaluate(async () => {
      const response = await fetch('/api/backoffice/session/');
      return response.json();
    });
    assert.equal(session.authenticated, true);
    assert.ok(session.capabilities.includes('deployment.manage'));
    if (scenario === 'upgrade') {
      await reviewLegacyRecharge(page);
    }
    await page.goto('/#/admin/overview');
    const releaseMenu = page.getByRole('menuitem', { name: '版本管理', exact: true });
    await releaseMenu.click();
    await page.waitForURL((url) => url.pathname === '/' && url.hash === releaseRoute);
    await waitForCurrentVersion(page, target);
    if (scenario === 'switch') {
      await changeVersion(page, 'rollback', original, 'succeeded');
      await waitForCurrentVersion(page, original);
      await verifyApplication(page, original);
      await openStableModule(page);
      await waitForCurrentVersion(page, original);
      await page.getByTestId('upgrade-version').filter({ hasText: target }).waitFor({ state: 'visible' });
      await page.getByRole('button', { name: '在线升级', exact: true }).waitFor({ state: 'visible' });
      console.log(`已验证同迁移图升级至 ${target} 并回退至 ${original}，数据与会话仍然有效。`);
    } else {
      console.log(`已从 ${original} 升级至 ${target}，并在候选版本完成商城审核。`);
    }
  } else {
    assert.ok(['corrupt', 'incompatible', 'migration'].includes(scenario));
    await changeVersion(page, scenario === 'incompatible' ? 'rollback' : 'upgrade', target, 'failed');
    await waitForCurrentVersion(page, original);
    await verifyApplication(page, original);
    if (scenario === 'migration') {
      assert.match(await page.getByTestId('release-job').textContent(), /数据库迁移失败.*原版本已恢复运行/);
      console.log(`Browser verified a partial ${target} migration restored ${original} and the original SQLite data.`);
    } else if (scenario === 'incompatible') {
      assert.match(await page.getByTestId('release-job').textContent(), /迁移.*不兼容/);
      console.log(`Browser verified that ${target} cannot roll back the current schema.`);
    } else {
      assert.match(await page.getByTestId('release-job').textContent(), /发行制品大小或 SHA256 与清单不一致/);
      console.log(`Browser verified a corrupt ${target} download left ${original} healthy with unchanged data.`);
    }
  }
} finally {
  const closed = await Promise.race([
    browser.close().then(() => true),
    delay(10000).then(() => false),
  ]);
  if (!closed && browser.isConnected()) {
    throw new Error('Chrome did not disconnect after the smoke test.');
  }
}

// Playwright's request transport can keep Node alive after a connection reset.
process.exit(0);
