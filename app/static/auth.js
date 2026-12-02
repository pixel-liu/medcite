/* Shared browser identity. Session credentials remain in an HttpOnly cookie. */
(() => {
  'use strict';
  const auth = {user: null, csrf: null};
  auth.headers = () => auth.csrf ? {'X-CSRF-Token': auth.csrf} : {};
  auth.notify = () => localStorage.setItem('medcite-auth-change', String(Date.now()));
  auth.ready = (async () => {
    try {
      const response = await fetch('/api/auth/me', {cache: 'no-store'});
      if (response.status === 401) return auth;
      if (!response.ok) throw new Error('无法读取账号信息，请刷新重试。');
      const result = await response.json();
      auth.user = result.user;
      auth.csrf = result.csrf_token;
      return auth;
    } catch (error) {
      auth.error = error.message;
      return auth;
    }
  })();
  auth.logout = async () => {
    const response = await fetch('/api/auth/logout', {method: 'POST', headers: auth.headers()});
    if (!response.ok) throw new Error('退出未完成，请刷新页面重试。');
    auth.notify();
    location.replace('/login');
  };
  window.medciteAuth = auth;
  window.addEventListener('storage', event => {
    if (event.key === 'medcite-auth-change') location.reload();
  });
  document.addEventListener('visibilitychange', async () => {
    if (document.hidden || location.pathname === '/login') return;
    const response = await fetch('/api/auth/me', {cache: 'no-store'}).catch(() => null);
    if (!response) return;
    const result = response.ok ? await response.json() : null;
    if ((result?.user?.id || null) !== (auth.user?.id || null)) location.reload();
  });
})();
