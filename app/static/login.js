(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  let registering = false;
  const rawNext = new URLSearchParams(location.search).get('next');
  const destination = ['/admin', '/docs', '/redoc'].includes(rawNext) ? rawNext : '/';
  function error(message) {
    $('#account-error').textContent = message;
    $('#account-error').hidden = !message;
  }
  $('#switch-mode').addEventListener('click', () => {
    registering = !registering;
    $('#account-title').textContent = registering ? '创建你的账号' : '登录 MedCite';
    $('#account-description').textContent = registering ? '创建普通用户账号，开始有来源的科普问答。' : '登录后，问答记录将保存到你的账号。';
    $('#display-name-field').hidden = !registering;
    $('#display-name').required = registering;
    $('#password').minLength = registering ? 10 : 1;
    $('#password').autocomplete = registering ? 'new-password' : 'current-password';
    $('#password-help').hidden = !registering;
    $('#switch-caption').textContent = registering ? '已有账号？' : '还没有账号？';
    $('#switch-mode').textContent = registering ? '返回登录' : '创建普通用户账号';
    $('#account-submit').textContent = registering ? '创建账号并开始' : '登录';
    error('');
  });
  $('#toggle-password').addEventListener('click', () => {
    const show = $('#password').type === 'password';
    $('#password').type = show ? 'text' : 'password';
    $('#toggle-password').textContent = show ? '隐藏' : '显示';
    $('#toggle-password').setAttribute('aria-pressed', String(show));
    $('#toggle-password').setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
  });
  $('#account-form').addEventListener('submit', async event => {
    event.preventDefault();
    const submit = $('#account-submit');
    if (submit.disabled) return;
    submit.disabled = true;
    $('#switch-mode').disabled = true;
    submit.textContent = registering ? '正在创建…' : '正在登录…';
    error('');
    try {
      const payload = {username: $('#username').value.trim(), password: $('#password').value};
      if (registering) payload.display_name = $('#display-name').value.trim();
      const response = await fetch(`/api/auth/${registering ? 'register' : 'login'}`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请检查账号、显示名称与密码格式。');
      window.medciteAuth.notify();
      const staff = result.user.roles.some(role => ['admin', 'curator', 'reviewer'].includes(role));
      location.replace(destination !== '/' && !staff ? '/' : destination);
    } catch (problem) {
      error(problem instanceof TypeError ? '无法连接服务，请稍后重试。' : problem.message);
    } finally {
      submit.disabled = false;
      $('#switch-mode').disabled = false;
      submit.textContent = registering ? '创建账号并开始' : '登录';
    }
  });
})();
