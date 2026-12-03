// Graam Factory live pages for the master and seller dashboards. Plain JS, no dependencies.
//
// 1. Links and forms inside #gf-live work without a page reload: the new page is fetched and swapped in, the scroll
//    position stays where it was (after a button press) or goes to the top (after opening another page), and the
//    address bar and Back button keep working.
// 2. The page quietly checks for new data every few seconds and swaps it in only when something changed, so lists,
//    counts and statuses stay current without anyone pressing reload. It never swaps while someone is typing,
//    has a dialog open, or the tab is hidden.
// Anything that cannot be swapped (a login page, a file, another site) falls back to a normal page load.
(function () {
  'use strict';
  var root = document.getElementById('gf-live');
  if (!root || !window.fetch || !window.DOMParser || !window.history || !history.pushState) { return; }

  var POLL_MS = 12000;
  var NO_LIVE_PREFIXES = ['/admin/'];
  var busy = false, dirty = false, lastHash = null, pollTimer = null, bar = null;

  // ----- small helpers -----------------------------------------------------------------------------------------
  function sameOrigin(url) { try { return new URL(url, location.href).origin === location.origin; } catch (e) { return false; } }
  function excluded(url) {
    var path = new URL(url, location.href).pathname;
    return NO_LIVE_PREFIXES.some(function (p) { return path.indexOf(p) === 0; });
  }
  function progress(on) {
    if (!bar) { bar = document.createElement('div'); bar.className = 'gf-progress'; document.body.appendChild(bar); }
    bar.classList.toggle('is-on', !!on);
  }
  function toast(text, tone) {
    var box = root.querySelector('.gf-toasts');
    if (!box) { box = document.createElement('div'); box.className = 'gf-toasts'; box.setAttribute('aria-live', 'polite'); root.appendChild(box); }
    var t = document.createElement('div');
    t.className = 'gf-toast gf-toast--' + (tone || 'error');
    t.setAttribute('role', tone === 'success' ? 'status' : 'alert');
    var span = document.createElement('span'); span.textContent = text;
    var close = document.createElement('button'); close.type = 'button'; close.className = 'gf-toast-close';
    close.setAttribute('data-gf-close', ''); close.setAttribute('aria-label', 'Dismiss message'); close.textContent = '×';
    t.appendChild(span); t.appendChild(close); box.appendChild(t);
  }
  // Compare pages without the one thing that changes on every render: the masked CSRF token.
  function fingerprint(liveNode) {
    var copy = liveNode.cloneNode(true);
    var toasts = copy.querySelector('.gf-toasts'); if (toasts) { toasts.remove(); }
    return copy.innerHTML.replace(/(name="csrfmiddlewaretoken"[^>]*value=")[^"]*/g, '$1');
  }
  function userIsBusy() {
    if (document.hidden || busy || dirty) { return true; }
    if (document.querySelector('dialog[open]')) { return true; }
    var a = document.activeElement;
    return !!(a && root.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName) && a.type !== 'button' && a.type !== 'submit');
  }

  // ----- fetching and swapping ---------------------------------------------------------------------------------
  function load(url, options) {
    var init = { credentials: 'same-origin', redirect: 'follow', headers: { 'X-GF-Live': '1' } };
    if (options) { for (var k in options) { init[k] = options[k]; } }
    return fetch(url, init).then(function (r) {
      var type = r.headers.get('content-type') || '';
      if (type.indexOf('text/html') < 0 || !sameOrigin(r.url)) { return { plain: true, url: r.url, redirected: r.redirected }; }
      return r.text().then(function (text) { return { url: r.url, status: r.status, text: text, redirected: r.redirected }; });
    });
  }
  function parse(res) {
    var doc = new DOMParser().parseFromString(res.text, 'text/html');
    return { doc: doc, live: doc.getElementById('gf-live') };
  }
  function swapIn(parsed, keepToasts) {
    var before = [].map.call(root.querySelectorAll('.gf-stat-value'), function (el) { return el.textContent; });
    var oldToasts = root.querySelector('.gf-toasts');
    var fresh = parsed.live.cloneNode(true);
    var freshToasts = fresh.querySelector('.gf-toasts');
    if (keepToasts && freshToasts) { freshToasts.remove(); }
    root.innerHTML = fresh.innerHTML;
    if (keepToasts && oldToasts) { root.appendChild(oldToasts); }
    if (keepToasts && freshToasts && freshToasts.children.length) {
      var box = root.querySelector('.gf-toasts');
      while (freshToasts.firstChild) { box.appendChild(freshToasts.firstChild); }
    }
    document.title = parsed.doc.title || document.title;
    // A number that changed lights up for a moment, so a live change is easy to spot.
    root.querySelectorAll('.gf-stat-value').forEach(function (el, i) {
      if (before.length === root.querySelectorAll('.gf-stat-value').length && before[i] !== el.textContent) { el.classList.add('gf-flash'); }
    });
    stamp();
    dirty = false;
    lastHash = fingerprint(parsed.live);
    document.dispatchEvent(new CustomEvent('gf:swapped'));
  }
  function samePage(url) { var u = new URL(url, location.href); return u.pathname === location.pathname; }
  function showWhole(res) {
    // Not a dashboard page. A redirect means we followed one on the way: go there. Otherwise show what came back.
    if (res.plain || res.redirected) { location.assign(res.url); return; }
    document.open(); document.write(res.text); document.close();
  }

  // Open a page without reloading. `keep` leaves the scroll position alone.
  function navigate(url, opts) {
    opts = opts || {};
    var y = window.scrollY;
    progress(true); busy = true;
    return load(url).then(function (res) {
      var parsed = res.plain ? null : parse(res);
      if (!parsed || !parsed.live) { showWhole(res); return; }
      swapIn(parsed, false);
      if (opts.push !== false && res.url !== location.href) { history.pushState({ gf: 1 }, '', res.url); }
      else if (opts.replace) { history.replaceState({ gf: 1 }, '', res.url); }
      if (opts.keep) { window.scrollTo(0, y); } else {
        window.scrollTo(0, 0);
        var main = document.getElementById('main'); if (main) { main.focus({ preventScroll: true }); }
      }
    }).catch(function () { location.assign(url); }).then(function () { busy = false; progress(false); schedule(); });
  }

  // ----- clicks and form submits -------------------------------------------------------------------------------
  document.addEventListener('click', function (event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) { return; }
    var a = event.target.closest && event.target.closest('a[href]');
    if (!a || !root.contains(a)) { return; }
    if ((a.target && a.target !== '_self') || a.hasAttribute('download') || a.hasAttribute('data-gf-full')) { return; }
    var href = a.getAttribute('href');
    if (!href || href.charAt(0) === '#' || /^(mailto|tel|javascript):/i.test(href)) { return; }
    if (!sameOrigin(a.href) || excluded(a.href)) { return; }
    var target = new URL(a.href, location.href);
    if (target.pathname === location.pathname && target.search === location.search && target.hash) { return; }
    event.preventDefault();
    navigate(target.href, { keep: samePage(target.href) && target.search === location.search });
  });

  document.addEventListener('submit', function (event) {
    var form = event.target;
    if (event.defaultPrevented || !form || !root.contains(form) || form.hasAttribute('data-gf-full')) { return; }
    if (form.target && form.target !== '_self') { return; }
    var submitter = event.submitter;
    var method = ((submitter && submitter.formMethod) || form.method || 'get').toLowerCase();
    var action = new URL((submitter && submitter.getAttribute('formaction')) || form.getAttribute('action') || location.href, location.href);
    if (action.origin !== location.origin || excluded(action.href)) { return; }
    event.preventDefault();

    if (method === 'get') {
      var params = new URLSearchParams();
      new FormData(form).forEach(function (v, k) { if (typeof v === 'string' && v !== '') { params.append(k, v); } });
      action.search = params.toString();
      navigate(action.href, { keep: true });
      return;
    }

    var data = new FormData(form);
    if (submitter && submitter.name) { data.append(submitter.name, submitter.value); }
    var label = submitter && submitter.tagName === 'BUTTON' ? submitter.textContent : null;
    if (submitter) { submitter.disabled = true; if (label !== null) { submitter.setAttribute('data-label', label); submitter.textContent = 'Working…'; } }
    var y = window.scrollY;
    progress(true); busy = true;
    load(action.href, { method: 'POST', body: data }).then(function (res) {
      var parsed = res.plain ? null : parse(res);
      if (!parsed || !parsed.live) { showWhole(res); return; }
      var here = samePage(res.url);
      swapIn(parsed, false);
      if (res.url !== location.href) { history.pushState({ gf: 1 }, '', res.url); }
      if (here) { window.scrollTo(0, y); } else { window.scrollTo(0, 0); }
    }).catch(function () {
      if (submitter) { submitter.disabled = false; if (label !== null) { submitter.textContent = submitter.getAttribute('data-label'); } }
      toast('Could not reach the server. Check your connection and try again.', 'error');
    }).then(function () { busy = false; progress(false); schedule(); });
  });

  window.addEventListener('popstate', function () {
    if (!sameOrigin(location.href)) { return; }
    navigate(location.href, { push: false });
  });

  // Typing in a form that saves something pauses the live refresh, so nothing is lost mid-sentence.
  root.addEventListener('input', function (event) {
    var f = event.target.form;
    if (f && (f.method || 'get').toLowerCase() === 'post') { dirty = true; }
  });
  root.addEventListener('change', function (event) {
    var f = event.target.form;
    if (f && (f.method || 'get').toLowerCase() === 'post') { dirty = true; }
  });

  // ----- live refresh ------------------------------------------------------------------------------------------
  function everyMs() {
    // A page can ask to be checked more often (the master overview does) with data-gf-live-every="3000".
    var el = root.querySelector('[data-gf-live-every]');
    var ms = el ? parseInt(el.getAttribute('data-gf-live-every'), 10) : 0;
    return ms >= 2000 ? ms : POLL_MS;
  }
  function stamp() {
    var now = new Date(), pad = function (n) { return (n < 10 ? '0' : '') + n; };
    root.querySelectorAll('[data-gf-live-clock]').forEach(function (el) {
      el.textContent = pad(now.getHours()) + ':' + pad(now.getMinutes()) + ':' + pad(now.getSeconds());
    });
  }
  function schedule() { clearTimeout(pollTimer); pollTimer = setTimeout(poll, everyMs()); }
  function poll() {
    if (userIsBusy() || excluded(location.href)) { schedule(); return; }
    busy = true;
    var shownUrl = location.href;
    load(shownUrl).then(function (res) {
      if (res.plain) { return; }                         // a file or another site: leave the page as it is
      var parsed = parse(res);
      if (!parsed.live) { if (res.redirected) { location.assign(res.url); } return; }   // signed out: go to the login page
      if (location.href !== shownUrl) { return; }        // the person went elsewhere meanwhile
      var moved = res.url !== shownUrl;                  // for example a waiting page that became the dashboard
      var hash = fingerprint(parsed.live);
      if (lastHash === null && !moved) { lastHash = hash; return; }
      if (!moved && hash === lastHash) { stamp(); mergeToasts(parsed); return; }
      if (userIsBusy()) { mergeToasts(parsed); return; }
      var y = window.scrollY;
      swapIn(parsed, true);
      if (moved) { history.replaceState({ gf: 1 }, '', res.url); }
      window.scrollTo(0, y);
    }).catch(function () { /* offline for a moment: try again next time */ })
      .then(function () { busy = false; schedule(); });
  }
  // A notice that arrived while we could not swap must still be shown (it is only sent once).
  function mergeToasts(parsed) {
    var fresh = parsed.live.querySelector('.gf-toasts');
    if (!fresh || !fresh.children.length) { return; }
    var box = root.querySelector('.gf-toasts');
    if (!box) { box = document.createElement('div'); box.className = 'gf-toasts'; box.setAttribute('aria-live', 'polite'); root.appendChild(box); }
    while (fresh.firstChild) { box.appendChild(fresh.firstChild); }
    document.dispatchEvent(new CustomEvent('gf:swapped'));
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) { schedule(); } });

  history.replaceState({ gf: 1 }, '', location.href);
  schedule();
})();
