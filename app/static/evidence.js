(() => {
  'use strict';

  const element = (tag, className, text) => {
    const result = document.createElement(tag);
    if (className) result.className = className;
    if (text !== undefined) result.textContent = text;
    return result;
  };
  const button = (text, action) => {
    const result = element('button', 'btn secondary small', text);
    result.type = 'button';
    result.addEventListener('click', action);
    return result;
  };

  function pagePayload(source, quote) {
    const pdf = source.metadata.pdf;
    const payload = {document_id: source.document_id, asset: pdf.asset, page: pdf.page};
    if (source.chunk_id) payload.chunk_id = source.chunk_id;
    if (quote && [...quote].length <= 1200) payload.quote = quote;
    return payload;
  }

  async function loadPage(target, source, quote, request) {
    const status = element('p', 'p1-meta evidence-page-status', '正在载入 PDF 原页…');
    status.setAttribute('role', 'status');
    target.replaceChildren(status);
    try {
      const result = await request('/api/source-pdf/page', {method: 'POST', body: JSON.stringify(pagePayload(source, quote))});
      if (!target.contains(status)) return;
      const frame = element('div', 'evidence-page-frame');
      const image = element('img');
      image.alt = 'PDF 原件第 ' + result.page + ' 页';
      image.src = 'data:image/png;base64,' + result.image;
      frame.append(image);
      if (result.highlight.length) {
        for (const [left, top, width, height] of result.highlight) {
          const mark = element('span', 'evidence-highlight');
          mark.setAttribute('aria-hidden', 'true');
          mark.style.left = left * 100 + '%';
          mark.style.top = top * 100 + '%';
          mark.style.width = width * 100 + '%';
          mark.style.height = height * 100 + '%';
          frame.append(mark);
        }
        status.textContent = '已高亮原文对应位置。';
      } else {
        status.textContent = source.chunk_id ? '已定位到原页，此片段无法精确高亮。' : 'PDF 原页';
      }
      target.prepend(frame);
    } catch (error) {
      if (target.contains(status)) {
        status.className = 'inline-error';
        status.textContent = error.message;
      }
    }
  }

  function openPage(source, request, quote) {
    const pdf = source?.metadata?.pdf;
    if (!pdf?.asset || !pdf.page) return false;
    const dialog = document.querySelector('#source-pdf-dialog');
    if (!dialog) return false;
    dialog.querySelector('#source-pdf-title').textContent = (source.title || 'PDF 原件') + ' · 第 ' + pdf.page + ' 页';
    dialog.querySelector('#source-pdf-excerpt').textContent = quote || source.text || '';
    dialog.querySelector('#source-pdf-excerpt').hidden = !(quote || source.text);
    if (!dialog.open) dialog.showModal();
    loadPage(dialog.querySelector('#source-pdf-page'), source, quote, request);
    return true;
  }

  function sourceButton(source, request, quote) {
    const page = source?.metadata?.pdf?.page;
    return page ? button('查看 PDF 第 ' + page + ' 页', () => openPage(source, request, quote)) : null;
  }

  function auditPane(record, request) {
    const pane = element('div', 'evidence-audit');
    const status = element('p', 'p1-meta', '正在读取解析片段…');
    status.setAttribute('role', 'status');
    pane.append(status);
    request('/api/documents/' + encodeURIComponent(record.id) + '/fragments').then(result => {
      if (result.revision !== record.revision) {
        status.textContent = '资料已更新，请刷新审核页后再核对。';
        return;
      }
      const pdf = result.pdf;
      const controls = element('div', 'evidence-controls');
      const columns = element('div', pdf ? 'evidence-audit-columns' : 'evidence-audit-text');
      const original = element('div', 'evidence-original');
      const detail = element('div', 'evidence-fragment');
      const fragment = element('select');
      fragment.setAttribute('aria-label', '解析片段');
      const excerpt = element('pre', 'audit-source-text evidence-excerpt');
      excerpt.tabIndex = 0;
      const page = element('input');
      page.type = 'number';
      page.min = '1';
      page.setAttribute('aria-label', 'PDF 页码');
      let available = [];
      const draw = () => {
        const selected = available[fragment.selectedIndex];
        excerpt.textContent = selected?.text || '本页没有解析片段。';
        if (pdf) {
          const source = selected || {document_id: record.id, metadata: {pdf: {asset: pdf.asset, page: Number(page.value)}}};
          loadPage(original, source, '', request);
        }
      };
      const pageChanged = () => {
        const number = Math.trunc(Number(page.value)) || 1;
        page.value = String(pdf ? Math.min(pdf.page_count, Math.max(1, number)) : 1);
        available = pdf ? result.chunks.filter(chunk => chunk.metadata?.pdf?.page === Number(page.value)) : result.chunks;
        fragment.replaceChildren();
        for (const [index, chunk] of available.entries()) {
          const section = chunk.metadata?.chunk?.section;
          const number = (chunk.metadata?.chunk?.ordinal ?? index) + 1;
          fragment.append(element('option', '', '片段 ' + number + (section ? ' · ' + section : '')));
        }
        fragment.disabled = !available.length;
        draw();
      };
      if (pdf) {
        page.max = String(pdf.page_count);
        page.value = String(result.chunks[0]?.metadata?.pdf?.page || 1);
        const previous = button('上一页', () => move(-1));
        const next = button('下一页', () => move(1));
        function updatePage() {
          pageChanged();
          previous.disabled = Number(page.value) === 1;
          next.disabled = Number(page.value) === pdf.page_count;
        }
        function move(step) {
          page.value = String(Number(page.value) + step);
          updatePage();
        }
        page.addEventListener('change', updatePage);
        page.addEventListener('keydown', event => {
          if (event.key === 'Enter') {
            event.preventDefault();
            updatePage();
          }
        });
        controls.append(previous, page, element('span', 'p1-meta', '共 ' + pdf.page_count + ' 页'), next);
        const originalColumn = element('section', 'evidence-original-column');
        originalColumn.append(element('h4', '', 'PDF 原页'), original);
        columns.append(originalColumn);
        updatePage();
      } else {
        pageChanged();
      }
      fragment.addEventListener('change', draw);
      detail.append(element('h4', '', '解析片段'), fragment, excerpt);
      columns.append(detail);
      pane.replaceChildren(controls, columns);
    }).catch(error => { status.textContent = error.message; });
    return pane;
  }

  function initRetrieval(request) {
    const form = document.querySelector('#retrieval-test-form');
    if (!form) return;
    const results = document.querySelector('#retrieval-test-results');
    const status = document.querySelector('#retrieval-test-status');
    const output = document.querySelector('#retrieval-test-summary');
    const submit = form.querySelector('button[type="submit"]');
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (submit.disabled) return;
      const data = new FormData(form);
      const question = data.get('question').trim();
      if (!question) {
        status.textContent = '请输入要检索的问题。';
        return;
      }
      const filters = {};
      for (const field of ['status', 'medical_review', 'version', 'document_id', 'population']) {
        const value = data.get(field)?.trim();
        if (value) filters[field] = value;
      }
      submit.disabled = true;
      submit.textContent = '检索中…';
      status.textContent = '正在检索片段…';
      output.replaceChildren();
      results.replaceChildren();
      try {
        const response = await request('/api/retrieve?include_diagnostics=true', {
          method: 'POST',
          signal: AbortSignal.timeout(90000),
          body: JSON.stringify({question, top_k: Number(data.get('top_k')), filters}),
        });
        const info = response.diagnostics || {};
        const names = {baseline: '词法检索', hybrid: '词法与向量融合', 'hybrid-rerank': '混合检索与重排', 'baseline-rerank': '词法检索与重排'};
        const states = {disabled: '关闭', not_run: '未运行', applied: '已应用', fallback: '已回退'};
        const selected = {current: '现行', archived: '归档', approved: '已通过', pending: '待审核', rejected: '已退回', not_applicable: '不适用'};
        const facts = [['实际策略', names[info.strategy] || '—'], ['请求策略', names[info.requested_mode] || '—'],
          ['耗时', Number.isFinite(info.latency_ms) ? info.latency_ms + ' ms' : '—'], ['候选片段', info.candidate_count ?? '—'],
          ['向量', states[info.embedding_status] || '—'], ['重排', states[info.rerank_status] || '—']];
        for (const [label, value] of facts) {
          const metric = element('div');
          metric.append(element('dt', '', label), element('dd', '', String(value)));
          output.append(metric);
        }
        status.textContent = response.sources.length ? '返回 ' + response.sources.length + ' 个片段，按最终排序展示。' : '没有命中片段。可调整问题或筛选条件。';
        for (const source of response.sources) {
          const card = element('article', 'retrieval-result');
          const rank = source.retrieval || {};
          const header = element('div', 'retrieval-result-heading');
          header.append(element('h3', '', source.title), element('span', 'count-badge', String(source.id)));
          card.append(header, element('p', 'p1-meta', [source.document_id, source.version || '未标版本',
            selected[source.status], selected[source.medical_review]].filter(Boolean).join(' · ')),
          element('p', 'source-text', source.text),
          element('p', 'p1-meta', ['词法 ' + (rank.lexical_rank ?? '—'), '全文 ' + (rank.fts_rank ?? '—'),
            '向量 ' + (rank.vector_rank ?? '—'), '融合 ' + (rank.fused_rank ?? '—'), '重排 ' + (rank.rerank_rank ?? '—')].join(' · ')));
          const link = sourceButton(source, request);
          if (link) card.append(link);
          results.append(card);
        }
      } catch (error) {
        status.textContent = error.name === 'TimeoutError' ? '检索超时，请检查检索模型后重试。' : error.message;
      } finally {
        submit.disabled = false;
        submit.textContent = '运行检索';
      }
    });
  }

  window.medciteEvidence = {auditPane, initRetrieval, openPage, sourceButton};
})();
