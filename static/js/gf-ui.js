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
})();
