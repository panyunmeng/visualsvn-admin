/* Data-freshness chip for the indexing pipeline.
 *
 * Large installations refresh repository statistics in the background; this chip
 * tells the operator how fresh the numbers are and lets them force a rebuild.
 * Kept in its own file so the main SPA bundle stays untouched.
 */
(function () {
  'use strict';

  var POLL_MS = 60000;
  var timer = null;
  var refreshing = false;
  // NativeShell serves the SPA at /!/ with its API proxied to /!/api; the
  // standalone console uses /admin/api. Never hard-code /admin here: under
  // NativeShell that path is not proxied and the chip would get a 403.
  var API = window.__VSVSN_API_ROOT__ || '/admin/api';

  function el(id) { return document.getElementById(id); }

  function mount() {
    var bar = document.querySelector('.topbar') || document.querySelector('#header > div') || document.querySelector('header');
    if (!bar || el('vs-index-chip')) { return; }
    var chip = document.createElement('button');
    chip.id = 'vs-index-chip';
    chip.type = 'button';
    chip.className = 'vs-index-chip';
    chip.title = '仓库统计由后台索引，点击可立即重建';
    chip.innerHTML = '<span class="vs-index-dot"></span><span class="vs-index-text">索引…</span>';
    var anchor = el('account-menu');
    if (anchor) { bar.insertBefore(chip, anchor); } else { bar.appendChild(chip); }
    chip.addEventListener('click', refresh);
  }

  function setState(text, title, busy, stale) {
    var chip = el('vs-index-chip');
    if (!chip) { return; }
    chip.querySelector('.vs-index-text').textContent = text;
    if (title) { chip.title = title; }
    chip.classList.toggle('is-busy', !!busy);
    chip.classList.toggle('is-stale', !!stale);
  }

  function describe(status) {
    if (status.running) {
      return {
        text: '索引中 ' + status.done + '/' + status.total,
        title: '正在后台重建仓库索引',
        busy: true,
      };
    }
    var stamp = (status.last_scan_at || '').replace('T', ' ');
    var time = stamp ? stamp.slice(11, 16) : '—';
    return {
      text: '索引 ' + time,
      title: '上次索引：' + (stamp || '未知')
        + '\n仓库数：' + (status.total || 0)
        + '\n耗时：' + (status.last_duration || 0) + ' 秒'
        + '\n刷新间隔：' + (status.interval || 0) + ' 秒'
        + '\n点击立即重建，Shift+点击清理并重建',
      busy: false,
      stale: status.last_error ? true : false,
    };
  }

  function load() {
    fetch(API + '/index/status', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (resp) { return resp.ok ? resp.json() : Promise.reject(resp.status); })
      .then(function (data) {
        if (!data || data.can_refresh !== true) {
          var existing = el('vs-index-chip');
          if (existing) existing.remove();
          if (timer) { clearInterval(timer); timer = null; }
          return;
        }
        mount();
        var status = (data && data.status) || {};
        var info = describe(status);
        setState(info.text, info.title, info.busy, info.stale);
        if (status.running) {
          clearTimeout(timer);
          timer = setTimeout(load, 2000);
        }
      })
      .catch(function () {
        var existing = el('vs-index-chip');
        if (existing) existing.remove();
      });
  }

  function refresh(event) {
    if (refreshing) { return; }
    refreshing = true;
    setState('重建中…', '正在触发索引重建', true, false);
    fetch(API + '/index/refresh', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-VSVN-Console': '1' }
    })
      .then(function (resp) { return resp.ok ? resp.json() : Promise.reject(resp.status); })
      .then(function () {
        refreshing = false;
        clearTimeout(timer);
        timer = setTimeout(load, 1200);
      })
      .catch(function () {
        refreshing = false;
        setState('重建失败', '触发索引重建失败（需要管理员权限）', false, true);
      });
  }

  function init() {
    load();
    timer = setInterval(load, POLL_MS);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
