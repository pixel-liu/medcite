/* Offline review-flow acceptance test; never calls the language model. */
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

(async () => {
  const baseURL = process.env.UI_BASE_URL || 'http://127.0.0.1:8000';
  const artifacts = path.resolve(process.env.UI_ARTIFACT_DIR || '.pytest_cache/review-ui');
  await fs.mkdir(artifacts, { recursive: true });
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, locale: 'zh-CN' });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const id = `review-ui-${Date.now()}`;
  const originalText = '审核流程临时验收资料。\n' + '用于验证完整原文、审核状态和换行。'.repeat(70) + '\n全文结束标记 <script>alert(1)</script>';
  let saved;
  const save = async payload => {
    const response = await page.request.post(`${baseURL}/api/documents`, { data: payload });
    assert.equal(response.status(), 200);
    return response.json();
  };
  const reviewURL = `/api/documents/${id}/reviews`;
  const submitReview = async expectedStatus => {
    const response = page.waitForResponse(r => r.url().endsWith(reviewURL) && r.request().method() === 'POST');
    await page.locator('#audit-document-submit').click();
    const received = await response;
    assert.equal(received.status(), expectedStatus);
    await page.waitForFunction(() => !document.querySelector('#audit-document-submit').disabled);
    return received.json();
  };
  try {
    saved = await save({ id, title: '审核流程验收（临时）', text: originalText, version: 'v1' });
    await page.goto(`${baseURL}/#citations`);
    await page.locator('#audit-document-status').selectOption('all');
    await page.locator('.audit-row').filter({ hasText: saved.title }).click();
    await page.locator('.audit-history-loading').waitFor({ state: 'hidden' });
    assert.equal(await page.locator('.audit-source-text').textContent(), originalText);
    assert.equal(await page.locator('.audit-source-text script').count(), 0);
    await page.locator('#audit-reviewer').fill('界面验收审核人');
    const approved = await submitReview(200);
    assert.equal(approved.medical_review, 'approved');
    assert.match(await page.locator('.audit-history-version').first().textContent(), /适用于当前内容/);
    console.log('PASS full source, safe text rendering and approval');

    // Simulate another member changing the source while this reviewer sees v1.
    const payload = { id, title: saved.title, text: '另一位成员更新的资料全文。\n完整新版结尾。', version: 'v2', metadata: approved.metadata };
    saved = await save(payload);
    assert.equal(saved.medical_review, 'pending');
    await page.locator('#audit-review-notes').fill('保留这条意见供重新核对');
    await submitReview(409);
    assert.match(await page.locator('#audit-error').textContent(), /重新加载/);
    assert.equal(await page.locator('.audit-source-text').textContent(), payload.text);
    assert.equal(await page.locator('#audit-review-notes').inputValue(), '保留这条意见供重新核对');
    assert.match(await page.locator('.audit-history-version').first().textContent(), /历史内容/);
    await page.evaluate(() => scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, 'review-conflict-desktop.png'), fullPage: true, animations: 'disabled' });
    console.log('PASS stale approval rejected, current content refreshed and notes preserved');

    const reviewedAgain = await submitReview(200);
    assert.equal(reviewedAgain.medical_review, 'approved');
    const history = await (await page.request.get(`${baseURL}${reviewURL}`)).json();
    assert.equal(history.reviews.length, 2);
    assert.deepEqual(history.reviews.map(review => review.is_current), [false, true]);
    await page.evaluate(() => scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, 'review-desktop.png'), fullPage: true, animations: 'disabled' });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForFunction(() => document.querySelector('#app-sidebar').getBoundingClientRect().right <= 0);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await page.evaluate(() => scrollTo(0, 0));
    await page.screenshot({ path: path.join(artifacts, 'review-mobile.png'), fullPage: true, animations: 'disabled' });
    console.log('PASS new-content approval, versioned history and mobile layout');

    // Deletion while a review is open must clear the obsolete form.
    assert.equal((await page.request.delete(`${baseURL}/api/documents/${id}`)).status(), 200);
    await submitReview(404);
    assert.equal(await page.locator('#document-review-form').isHidden(), true);
    assert.match(await page.locator('#audit-document-title').textContent(), /已删除/);
    assert.deepEqual(errors, []);
    console.log('PASS deleted-source recovery and no browser errors');
  } finally {
    await page.request.delete(`${baseURL}/api/documents/${id}`).catch(() => {});
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
