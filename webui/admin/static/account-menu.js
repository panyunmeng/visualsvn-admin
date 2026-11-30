/* Account menu: personal centre entry, account switch and logout.
 *
 * Two deployment shapes are supported:
 *  - session mode (standalone console): the console sets a signed session
 *    cookie, so logging out is a POST to /admin/api/logout + the login page.
 *  - NativeShell mode: Apache protects /!/ with HTTP Basic and the browser
 *    caches those credentials per origin. There is no server-side session to
 *    destroy, so the only reliable way to log out / switch user is to navigate
 *    to an address carrying a *bogus* credential: the browser drops the cached
 *    one and opens the Basic dialog again.
 */
(function () {
  'use strict';

  var open = false;

  function byId(id) { return document.getElementById(id); }

  function popup() { return byId('user-menu-pop'); }
  function trigger() { return byId('user-menu-btn'); }

  function setOpen(next) {
    var box = popup();
    var btn = trigger();
    if (!box || !btn) return;
    open = next;
    box.hidden = !next;
    btn.setAttribute('aria-expanded', next ? 'true' : 'false');
  }

  function nativeShell() {
    return window.__VSVSN_HASH_MODE__ === true;
  }

  function serverLogout() {
    var api = window.__VSVSN_API_ROOT__ || '/admin/api';
    fetch(api + '/logout', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-VSVN-Console': '1' },
    }).finally(function () {
      if (nativeShell()) {
        // A never-existing user: if the user *did* create an account named
        // "logout", a fixed bogus pair could silently log them in as it.
        var bogus = '__vsadmin_' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
        var url = location.protocol + '//' + encodeURIComponent(bogus) + ':x@' + location.host +
          '/!/?relogin=' + Date.now();
        try { location.replace(url); } catch (err) { location.reload(); }
        return;
      }
      location.replace('/login');
    });
  }

  function clickHandler(event) {
    var action = event.target.closest('[data-act]');
    if (action) {
      var kind = action.getAttribute('data-act');
      if (kind === 'logout') {
        setOpen(false);
        var msg = nativeShell()
          ? '退出登录需要浏览器重新认证：确定后浏览器会弹出登录框，直接点“取消”即可退出。\n若没有弹出登录框（仍自动登录），请清除本站点登录凭据，或改用无痕窗口。'
          : '确定退出登录？';
        if (window.confirm(msg)) {
          serverLogout();
        }
        return;
      }
      if (kind === 'switch-user') {
        setOpen(false);
        if (nativeShell() && !window.confirm(
          '切换账号需要浏览器重新认证：确定后浏览器会弹出登录框，请输入新账号。\n若没有弹出登录框，请使用无痕窗口或先清除本站点凭据。')) {
          return;
        }
        serverLogout();
        return;
      }
    }
    if (event.target.closest('#user-menu-btn')) {
      event.preventDefault();
      setOpen(!open);
      return;
    }
    var menu = byId('user-menu');
    if (open && menu && !menu.contains(event.target)) setOpen(false);
  }

  function keyHandler(event) {
    if (event.key === 'Escape' && open) {
      setOpen(false);
      var btn = trigger();
      if (btn) btn.focus();
    }
  }

  function init() {
    if (!popup()) return;
    // deep link for screenshots / support: /info?menu=1 opens the menu
    if (location.search.indexOf('menu=1') !== -1) setOpen(true);
    document.addEventListener('click', clickHandler);
    document.addEventListener('keydown', keyHandler);
    // close the menu whenever the route changes
    window.addEventListener('hashchange', function () { setOpen(false); });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
