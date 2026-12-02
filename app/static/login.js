(() => {
  'use strict';
  const $ = selector => document.querySelector(selector);
  let registering = false;
  const rawNext = new URLSearchParams(location.search).get('next');
  const destination = ['/admin', '/docs', '/redoc'].includes(rawNext) ? rawNext : '/';
  const staffDestination = destination !== '/';
  const loginTitle = staffDestination ? '登录管理端' : '登录 MedCite';
  const loginDescription = staffDestination ? '工作人员使用已分配的账号登录管理端。' : '登录后，问答记录将保存到你的账号。';
  $('#account-title').textContent = loginTitle;
  $('#account-description').textContent = loginDescription;
  $('#staff-access-note').hidden = staffDestination;
  document.title = `${loginTitle} · MedCite`;
  function error(message) {
    $('#account-error').textContent = message;
    $('#account-error').hidden = !message;
  }
  function hidePassword() {
    $('#password').type = 'password';
    $('#toggle-password').textContent = '显示';
    $('#toggle-password').setAttribute('aria-pressed', 'false');
    $('#toggle-password').setAttribute('aria-label', '显示密码');
  }
  $('#switch-mode').addEventListener('click', () => {
    registering = !registering;
    $('#account-title').textContent = registering ? '创建你的账号' : loginTitle;
    $('#account-description').textContent = registering ? '创建普通用户账号，开始有来源的科普问答。' : loginDescription;
    document.title = `${registering ? '创建账号' : loginTitle} · MedCite`;
    $('#display-name-field').hidden = !registering;
    $('#display-name').required = registering;
    $('#username-help').hidden = !registering;
    $('#password').minLength = registering ? 10 : 1;
    $('#password').autocomplete = registering ? 'new-password' : 'current-password';
    $('#password').placeholder = registering ? '设置 10–128 位密码' : '输入密码';
    $('#password-help').hidden = !registering;
    if (registering) $('#password').setAttribute('aria-describedby', 'password-help');
    else $('#password').removeAttribute('aria-describedby');
    $('#caps-lock-note').hidden = true;
    $('#password-recovery').hidden = registering;
    $('#password-recovery').open = false;
    $('#account-assistance').hidden = registering;
    $('#staff-access-note').hidden = staffDestination || registering;
    $('#switch-caption').textContent = registering ? '已有账号？' : '还没有账号？';
    $('#switch-mode').textContent = registering ? '返回登录' : '创建普通用户账号';
    $('#account-submit').textContent = registering ? '创建账号并开始' : '登录';
    hidePassword();
    $('#username').removeAttribute('aria-invalid');
    $('#password').removeAttribute('aria-invalid');
    error('');
    const nextField = !$('#username').value ? '#username' : registering ? '#display-name' : '#password';
    $(nextField).focus({preventScroll: true});
  });
  $('#toggle-password').addEventListener('click', () => {
    const show = $('#password').type === 'password';
    $('#password').type = show ? 'text' : 'password';
    $('#toggle-password').textContent = show ? '隐藏' : '显示';
    $('#toggle-password').setAttribute('aria-pressed', String(show));
    $('#toggle-password').setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
  });
  $('#username').addEventListener('invalid', () => {
    $('#username-help').hidden = false;
    $('#username').setAttribute('aria-invalid', 'true');
  });
  $('#password').addEventListener('invalid', () => $('#password').setAttribute('aria-invalid', 'true'));
  for (const field of ['#username', '#password', '#display-name']) {
    $(field).addEventListener('input', () => {
      $(field).removeAttribute('aria-invalid');
      error('');
    });
  }
  for (const event of ['keydown', 'keyup']) {
    $('#password').addEventListener(event, key => {
      $('#caps-lock-note').hidden = !key.getModifierState('CapsLock');
    });
  }
  $('#password').addEventListener('blur', () => { $('#caps-lock-note').hidden = true; });
  $('#account-form').addEventListener('submit', async event => {
    event.preventDefault();
    const submit = $('#account-submit');
    if (submit.disabled) return;
    submit.disabled = true;
    $('#switch-mode').disabled = true;
    $('#account-form').setAttribute('aria-busy', 'true');
    submit.textContent = registering ? '正在创建…' : '正在登录…';
    error('');
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const payload = {username: $('#username').value.trim(), password: $('#password').value};
      if (registering) payload.display_name = $('#display-name').value.trim();
      const response = await fetch(`/api/auth/${registering ? 'register' : 'login'}`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
        signal: controller.signal,
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : response.status >= 500 ? '登录服务暂时不可用，请稍后重试。' : '请检查账号、显示名称与密码格式。');
      if (!result.user || !Array.isArray(result.user.roles)) throw new Error('账号信息未能完整返回，请重新登录。');
      window.medciteAuth.notify();
      const staff = result.user.roles.some(role => ['admin', 'curator', 'reviewer'].includes(role));
      location.replace(destination !== '/' && !staff ? '/' : destination);
    } catch (problem) {
      error(problem.name === 'AbortError' ? '请求等待超时，请重试。' : problem instanceof TypeError ? '无法连接服务，请稍后重试。' : problem.message);
      $('#account-error').focus();
    } finally {
      clearTimeout(timeout);
      submit.disabled = false;
      $('#switch-mode').disabled = false;
      $('#account-form').setAttribute('aria-busy', 'false');
      submit.textContent = registering ? '创建账号并开始' : '登录';
    }
  });
})();
