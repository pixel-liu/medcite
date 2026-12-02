/* Optional browser acceptance test. Set PLAYWRIGHT_MODULE when using a bundled runtime. */
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');

(async () => {
  const baseURL = process.env.UI_BASE_URL || 'http://127.0.0.1:8000';
  const artifacts = path.resolve(process.env.UI_ARTIFACT_DIR || '.pytest_cache/ui-smoke');
  await fs.mkdir(artifacts, { recursive: true });
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale: 'zh-CN' });
  const page = await context.newPage();
  const errors = [], created = [], results = [];
  page.on('pageerror', error => errors.push(error.message));
  const record = (name, detail) => { results.push({ name, detail }); console.log(`PASS ${name}`); };
  try {
    await page.goto(baseURL, { waitUntil: 'networkidle' });
    await page.locator('#doc-loading').waitFor({ state: 'hidden' });
    assert(await page.locator('#doc-table-body tr').count() > 0, 'Existing documents should load');
    const initialCount = Number(await page.locator('[data-stat="documents"]').first().textContent());
    await page.screenshot({ path: path.join(artifacts, 'documents-desktop.png'), fullPage: true, animations: 'disabled' });
    record('document library', { initialCount });

    await page.locator('.navigation [data-route="upload"]').click();
    await page.screenshot({ path: path.join(artifacts, 'upload-desktop.png'), fullPage: true, animations: 'disabled' });
    await page.locator('#file-input').setInputFiles({
      name: '界面验收科普资料.md', mimeType: 'text/markdown',
      buffer: Buffer.from('【开发验收用科普资料】\n高血压可能没有明显症状，不能根据有没有头痛来作个体诊断。了解血压需要测量，评估请咨询专业人员。本资料的校验代号是蓝鲸2026。'),
    });
    await page.locator('#upload-title').fill('界面验收资料（临时）');
    await page.locator('#upload-version').fill('ui-v1');
    const uploadResponse = page.waitForResponse(r => r.url().endsWith('/api/documents/upload') && r.request().method() === 'POST');
    await page.locator('#upload-submit').click();
    const uploaded = await uploadResponse;
    assert.equal(uploaded.status(), 202);
    const accepted = await uploaded.json();
    const documentId = accepted.document_id;
    assert(accepted.job_id && documentId);
    created.push(documentId);
    await page.locator('#upload-result').waitFor({ state: 'visible' });
    assert.match(await page.locator('#upload-result').textContent(), /1 份资料导入成功/);
    const jobResponse = await context.request.get(`${baseURL}/api/ingestion-jobs/${accepted.job_id}`);
    assert.equal(jobResponse.status(), 200);
    const job = await jobResponse.json();
    assert.equal(job.status, 'completed');
    assert(job.chunk_count > 0);
    record('file upload, parsing and persistence', { chunkCount: job.chunk_count });

    for (const [name, buffer, status, message] of [
      ['binary.txt', Buffer.from([0, 1, 2]), 422, /上传校验失败.*二进制/],
      ['spaces.md', Buffer.from('  \n  '), 202, /解析或入库失败/],
    ]) {
      await page.locator('#file-input').setInputFiles({ name, mimeType: 'text/plain', buffer });
      const response = page.waitForResponse(r => r.url().endsWith('/api/documents/upload') && r.request().method() === 'POST');
      await page.locator('#upload-submit').click();
      assert.equal((await response).status(), status);
      const row = page.locator('.file-item').filter({ hasText: name });
      const error = row.locator('.file-state.error');
      await error.waitFor();
      assert.match(await error.textContent(), message);
      await row.getByRole('button', { name: '移除' }).click();
    }
    record('separate upload validation and background parsing errors', {});

    await page.locator('.navigation [data-route="documents"]').click();
    await page.locator('#doc-search').fill('界面验收资料（临时）');
    assert.equal(await page.locator('#doc-table-body tr').count(), 1);
    await page.locator('#doc-table-body').getByRole('button', { name: '预览', exact: true }).click();
    assert.match(await page.locator('#document-dialog-text').textContent(), /蓝鲸2026/);
    await page.locator('#document-dialog-edit').click();
    await page.locator('#edit-title').fill('界面验收资料（已编辑）');
    const saveResponse = page.waitForResponse(r => r.url().endsWith('/api/documents') && r.request().method() === 'POST');
    await page.locator('#edit-submit').click();
    assert.equal((await saveResponse).status(), 200);
    await page.locator('#edit-dialog').waitFor({ state: 'hidden' });
    await page.locator('#doc-search').fill('界面验收资料');
    await page.locator('#doc-loading').waitFor({ state: 'hidden' });
    await page.locator('#doc-table-body').getByRole('button', { name: '归档', exact: true }).click();
    await page.locator('#doc-table-body .status-badge.archived').waitFor();
    assert.equal(await page.locator(`#chat-document option[value="${documentId}"]`).count(), 0);
    await page.locator('#doc-table-body').getByRole('button', { name: '恢复', exact: true }).click();
    await page.locator('#doc-table-body .status-badge.current').waitFor();
    record('preview, edit, archive and restore', {});

    await page.locator('.navigation [data-route="chat"]').click();
    await page.screenshot({ path: path.join(artifacts, 'chat-desktop.png'), fullPage: true, animations: 'disabled' });
    await page.locator('#chat-document').selectOption(documentId);
    await page.locator('#question-input').fill('资料为什么说不能只靠有没有头痛判断血压情况？');
    const answerResponse = page.waitForResponse(r => r.url().endsWith('/messages/stream'), { timeout: 160000 });
    await page.locator('#ask-submit').click();
    const answer = await answerResponse;
    assert.equal(answer.status(), 200);
    const final = (await answer.text()).match(/^event: final\r?\ndata: (.+)$/m);
    assert(final, 'The stream should include a final answer');
    const answered = JSON.parse(final[1]);
    assert.equal(answered.refused, false, 'The supplied explanation should be answerable');
    assert(answered.citation_ids.length > 0);
    assert(answered.sources.every(source => source.document_id === documentId));
    assert(answered.claims.length > 0 && answered.claims.every(claim => claim.evidence.length > 0));
    await page.locator('.message.assistant .citation-button').first().click();
    assert.equal(await page.locator('.source-card[open]').count(), 1);
    assert.match(await page.locator('.source-card[open] .source-text').textContent(), /蓝鲸2026/);
    await page.screenshot({ path: path.join(artifacts, 'answer-desktop.png'), fullPage: true, animations: 'disabled' });
    record('grounded model answer and citation expansion from uploaded document', { citationIds: answered.citation_ids });

    await page.locator('.navigation [data-route="upload"]').click();
    await page.locator('[data-import-mode="text"]').click();
    await page.locator('#upload-title').fill('文本导入验收（临时）');
    await page.locator('#paste-text').fill('这是一条只用于验证文本导入链路的临时资料，不代表医学建议。');
    const textResponse = page.waitForResponse(r => r.url().endsWith('/api/documents') && r.request().method() === 'POST');
    await page.locator('#upload-submit').click();
    const textUploaded = await textResponse;
    assert.equal(textUploaded.status(), 200);
    created.push((await textUploaded.json()).id);
    await page.locator('#upload-submit').waitFor({ state: 'visible' });
    await page.waitForFunction(() => !document.querySelector('#upload-submit').disabled);
    record('paste-text import', {});

    for (const route of ['overview', 'evaluations', 'citations', 'tasks', 'access', 'settings']) {
      await page.locator(`.navigation [data-route="${route}"]`).click();
      await page.locator(`#page-${route}`).waitFor({ state: 'visible' });
      assert(await page.locator(`#page-${route}`).isVisible());
      if (['tasks', 'access', 'settings'].includes(route)) assert.match(await page.locator(`#page-${route} .planned-badge`).textContent(), /规划中/);
    }
    record('all navigation modules', {});

    for (const id of [...created]) {
      await page.locator('.navigation [data-route="documents"]').click();
      await page.locator('#doc-search').fill(id);
      await page.locator('#doc-table-body').getByRole('button', { name: '删除', exact: true }).click();
      await page.locator('#confirm-dialog').waitFor({ state: 'visible' });
      const deletion = page.waitForResponse(r => r.request().method() === 'DELETE');
      await page.locator('#confirm-accept').click();
      assert.equal((await deletion).status(), 200);
      created.splice(created.indexOf(id), 1);
      await page.locator('#doc-empty').waitFor({ state: 'visible' });
    }
    await page.locator('#doc-search').fill('');
    assert.equal(Number(await page.locator('[data-stat="documents"]').first().textContent()), initialCount);
    record('delete confirmation and cleanup', {});

    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator('#sidebar-toggle').click();
    await page.locator('.navigation [data-route="chat"]').click();
    await page.locator('#sidebar-toggle[aria-expanded="false"]').waitFor();
    await page.locator('#new-chat').click();
    await page.screenshot({ path: path.join(artifacts, 'chat-mobile.png'), fullPage: true, animations: 'disabled' });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), 'Mobile page must not overflow horizontally');
    assert(await page.locator('#question-input').isVisible());
    record('mobile navigation and responsive layout', {});
    assert.deepEqual(errors, [], 'No browser JavaScript errors');
    await fs.writeFile(path.join(artifacts, 'results.json'), JSON.stringify({ passed: true, results, browserErrors: errors }, null, 2));
  } catch (error) {
    await page.screenshot({ path: path.join(artifacts, 'failure.png'), fullPage: true, animations: 'disabled' });
    await fs.writeFile(path.join(artifacts, 'results.json'), JSON.stringify({ passed: false, results, browserErrors: errors, error: String(error) }, null, 2));
    throw error;
  } finally {
    // Remove only the documents created by this acceptance run if a step failed.
    for (const id of created) await context.request.delete(`${baseURL}/api/documents/${encodeURIComponent(id)}`);
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
