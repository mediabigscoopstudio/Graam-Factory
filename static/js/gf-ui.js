// Graam Factory UI kit: dialogs and toast dismissal. Plain JS, no dependencies, no CDN.
(function () {
  'use strict';

  // A button with data-gf-dialog="<id>" opens the <dialog> with that id.
  document.addEventListener('click', function (event) {
    var opener = event.target.closest('[data-gf-dialog]');
    if (opener) {
      var dialog = document.getElementById(opener.getAttribute('data-gf-dialog'));
      if (dialog && typeof dialog.showModal === 'function') {
        event.preventDefault();
        dialog.showModal();
      }
      return;
    }
    var closer = event.target.closest('[data-gf-close]');
    if (closer) {
      var owner = closer.closest('dialog');
      if (owner) { owner.close(); }
      var toast = closer.closest('.gf-toast');
      if (toast) { toast.remove(); }
    }
  });

  // Toasts fade away on their own after a while; errors stay until dismissed. Also runs after a live page swap.
  function fadeToasts() {
    document.querySelectorAll('.gf-toast--success, .gf-toast--info').forEach(function (toast) {
      if (toast.getAttribute('data-timer')) { return; }
      toast.setAttribute('data-timer', '1');
      setTimeout(function () { toast.remove(); }, 6000);
    });
  }
  fadeToasts();
  document.addEventListener('gf:swapped', fadeToasts);

  // Storage screen: selection bar and typed-word confirmation. Delegated, so it works after a live page swap.
  function storageRefresh(form) {
    var picks = form.querySelectorAll('.pick'), n = 0, bytes = 0;
    var all = form.querySelector('#pick-all'), bar = form.querySelector('#selected-bar'), btn = form.querySelector('#delete-btn');
    picks.forEach(function (p) { if (p.checked) { n++; bytes += parseInt(p.getAttribute('data-bytes'), 10) || 0; } });
    form.querySelectorAll('[data-filter]').forEach(function (f) { f.disabled = !(all && all.checked); });
    var every = all && all.checked;
    if (bar) { bar.textContent = every ? 'All matching files selected' : n + ' selected · ' + (bytes / 1048576).toFixed(2) + ' MB'; }
    if (btn) { btn.disabled = !(every || n > 0); }
  }
  document.addEventListener('change', function (event) {
    var t = event.target, form = t.closest && t.closest('#media-form');
    if (!form) { return; }
    if (t.id === 'pick-page') { form.querySelectorAll('.pick').forEach(function (p) { p.checked = t.checked; }); }
    storageRefresh(form);
  });
  document.addEventListener('input', function (event) {
    var t = event.target;
    if (t.matches && t.matches('[data-type-to-confirm]')) {
      var btn = document.querySelector(t.getAttribute('data-confirm-button'));
      if (btn) { btn.disabled = t.value.trim() !== t.getAttribute('data-type-to-confirm'); }
    }
  });
  function storageInit() { var form = document.getElementById('media-form'); if (form) { storageRefresh(form); } }
  document.addEventListener('DOMContentLoaded', storageInit);
  document.addEventListener('gf:swapped', storageInit);
})();
