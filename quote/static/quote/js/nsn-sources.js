/* NSN Sources + Leads: panel fragments, hidden-row toggles, Hide modal, and the one lead drawer.
   Same fetch rules as supplier_research.js: 60 s abort, per-panel Retry, never inject a response
   that was redirected or not OK (a login page in a card). User text is never assembled into HTML here;
   only server-rendered fragments are inserted. */
(function () {
  'use strict';

  var TIMEOUT_MS = 60000;
  var SPINNER_HTML =
    '<div class="text-center text-body-secondary py-3">' +
    '<div class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></div>' +
    'Loading…</div>';
  var SESSION_MSG = 'Your session expired or you don’t have access — reload the page.';

  var root = document.getElementById('nsnSourcesRoot');
  var page = root ? root.getAttribute('data-page') : '';

  function toast(type, message) {
    if (typeof window.showToast === 'function') {
      window.showToast(type, message);
    }
  }

  // ── Panels ────────────────────────────────────────────────────────────────
  function showAlert(container, message, url) {
    container.textContent = '';
    var box = document.createElement('div');
    box.className = 'alert alert-danger d-flex flex-wrap align-items-center gap-3 mb-0';
    box.setAttribute('role', 'alert');
    var text = document.createElement('span');
    text.textContent = message;
    box.appendChild(text);
    if (url) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-outline-secondary btn-sm';
      btn.setAttribute('data-panel-reload', url);
      btn.textContent = 'Retry';
      box.appendChild(btn);
    }
    container.appendChild(box);
  }

  function loadPanel(container, url) {
    container.innerHTML = SPINNER_HTML;
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, TIMEOUT_MS);
    return fetch(url, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
      signal: controller.signal
    })
      .then(function (response) {
        if (response.redirected || response.status === 401 || response.status === 403) {
          showAlert(container, SESSION_MSG, null);
          return null;
        }
        if (!response.ok) {
          showAlert(container, response.status === 503
            ? 'The DLA catalog was being replaced. Try again in a minute.'
            : 'This section failed to load.', url);
          return null;
        }
        return response.text();
      })
      .then(function (html) {
        if (html !== null && html !== undefined) {
          container.innerHTML = html;
        }
      })
      .catch(function (err) {
        showAlert(container, err && err.name === 'AbortError'
          ? 'This section took too long to load.'
          : 'This section failed to load.', url);
      })
      .then(function () { clearTimeout(timer); });
  }

  function reloadPanels() {
    Array.prototype.forEach.call(document.querySelectorAll('[data-panel-url]'), function (container) {
      loadPanel(container, container.getAttribute('data-panel-url'));
    });
  }

  // ── Lead drawer ───────────────────────────────────────────────────────────
  var drawerEl = document.getElementById('leadDrawer');
  var drawerBody = drawerEl ? drawerEl.querySelector('[data-lead-drawer-body]') : null;
  var drawerTitle = drawerEl ? drawerEl.querySelector('.offcanvas-title') : null;
  var drawerController = null;
  var drawerSeq = 0;
  var drawerDirty = false;

  function drawer() {
    return window.bootstrap ? window.bootstrap.Offcanvas.getOrCreateInstance(drawerEl) : null;
  }

  function setDrawerHtml(html) {
    drawerBody.innerHTML = html;
    var inner = drawerBody.querySelector('[data-lead-drawer]');
    if (inner && drawerTitle) {
      drawerTitle.textContent = inner.getAttribute('data-title') || 'Lead';
    }
  }

  function drawerMessage(message, url) {
    drawerBody.textContent = '';
    var box = document.createElement('div');
    box.className = 'alert alert-danger d-flex flex-wrap align-items-center gap-3';
    var text = document.createElement('span');
    text.textContent = message;
    box.appendChild(text);
    if (url) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-outline-secondary btn-sm';
      btn.setAttribute('data-lead-open', url);
      btn.textContent = 'Retry';
      box.appendChild(btn);
    }
    drawerBody.appendChild(box);
  }

  function openDrawer(url) {
    if (!drawerEl || !drawerBody) { return; }
    if (drawerController) { drawerController.abort(); }
    var controller = new AbortController();
    drawerController = controller;
    var seq = ++drawerSeq;
    var timer = setTimeout(function () { controller.abort(); }, TIMEOUT_MS);
    if (drawerTitle) { drawerTitle.textContent = 'Lead'; }
    drawerBody.innerHTML = SPINNER_HTML;
    var oc = drawer();
    if (oc) { oc.show(); }
    fetch(url, {
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest' },
      signal: controller.signal
    })
      .then(function (response) {
        if (seq !== drawerSeq) { return null; }
        if (response.redirected || !response.ok) {
          drawerMessage(response.redirected || response.status === 403 ? SESSION_MSG : 'The lead failed to load.', response.redirected ? null : url);
          return null;
        }
        return response.text();
      })
      .then(function (html) {
        if (seq === drawerSeq && html !== null && html !== undefined) { setDrawerHtml(html); }
      })
      .catch(function (err) {
        if (seq !== drawerSeq || (err && err.name === 'AbortError' && controller !== drawerController)) { return; }
        drawerMessage(err && err.name === 'AbortError' ? 'The lead took too long to load.' : 'The lead failed to load.', url);
      })
      .then(function () { clearTimeout(timer); });
  }

  function clearErrors(form) {
    Array.prototype.forEach.call(form.querySelectorAll('[data-error-for]'), function (el) { el.textContent = ''; });
    Array.prototype.forEach.call(form.querySelectorAll('.is-invalid'), function (el) { el.classList.remove('is-invalid'); });
  }

  function showErrors(form, errors) {
    var unplaced = [];
    Object.keys(errors || {}).forEach(function (field) {
      var messages = (errors[field] || []).join(' ');
      var slot = form.querySelector('[data-error-for="' + field + '"]');
      var input = form.querySelector('[name="' + field + '"]');
      if (input) { input.classList.add('is-invalid'); }
      if (slot) { slot.textContent = messages; } else { unplaced.push(messages); }
    });
    if (unplaced.length) { toast('error', unplaced.join(' ')); }
  }

  function csrfToken(form) {
    var input = form.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function postForm(form) {
    var controller = new AbortController();
    var timer = setTimeout(function () { controller.abort(); }, TIMEOUT_MS);
    return fetch(form.getAttribute('action'), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'XMLHttpRequest', 'X-CSRFToken': csrfToken(form) },
      body: new FormData(form),
      signal: controller.signal
    }).then(function (response) {
      clearTimeout(timer);
      var type = response.headers.get('content-type') || '';
      if (response.redirected || type.indexOf('application/json') === -1) {
        return { status: response.status, data: null };
      }
      return response.json().then(function (data) { return { status: response.status, data: data }; });
    }, function (err) {
      clearTimeout(timer);
      throw err;
    });
  }

  var SAVED_MESSAGES = {
    'lead': 'Lead saved.',
    'contact': 'Contact saved.',
    'contact-remove': 'Contact removed.',
    'activity': 'Logged.'
  };

  function submitLeadForm(form) {
    if (form.getAttribute('data-busy') === '1') { return; }
    form.setAttribute('data-busy', '1');
    var buttons = form.querySelectorAll('button[type="submit"]');
    Array.prototype.forEach.call(buttons, function (b) { b.disabled = true; });
    clearErrors(form);
    var kind = form.getAttribute('data-lead-form');
    postForm(form)
      .then(function (result) {
        var data = result.data;
        if (!data) {
          toast('error', SESSION_MSG);
          return;
        }
        if (data.ok) {
          drawerDirty = true;
          setDrawerHtml(data.html);
          toast('success', SAVED_MESSAGES[kind] || 'Saved.');
          return;
        }
        if (result.status === 400 && data.errors) {
          showErrors(form, data.errors);
          return;
        }
        if (data.html) { setDrawerHtml(data.html); }
        toast('error', data.error || 'That did not save.');
      })
      .catch(function () {
        // Never retried automatically: the write may have committed.
        toast('error', 'No answer from the server. Reopen the lead to check whether it saved.');
      })
      .then(function () {
        form.removeAttribute('data-busy');
        Array.prototype.forEach.call(buttons, function (b) { b.disabled = false; });
      });
  }

  if (drawerEl) {
    drawerEl.addEventListener('hidden.bs.offcanvas', function () {
      if (drawerController) { drawerController.abort(); drawerController = null; }
      drawerSeq++;
      if (!drawerDirty) { return; }
      drawerDirty = false;
      if (page === 'leads') {
        window.location.reload();
      } else {
        reloadPanels();
      }
    });
  }

  // ── Hide modal ────────────────────────────────────────────────────────────
  var hideModalEl = document.getElementById('nsnHideModal');

  function openHide(cage, name) {
    if (!hideModalEl || !window.bootstrap) { return; }
    var form = hideModalEl.querySelector('form');
    clearErrors(form);
    form.querySelector('input[name="cage"]').value = cage;
    form.querySelector('input[name="reason"]').value = '';
    hideModalEl.querySelector('[data-hide-label]').textContent = name + ' (' + cage + ')';
    window.bootstrap.Modal.getOrCreateInstance(hideModalEl).show();
  }

  function submitHide(form) {
    if (form.getAttribute('data-busy') === '1') { return; }
    form.setAttribute('data-busy', '1');
    clearErrors(form);
    postForm(form)
      .then(function (result) {
        var data = result.data;
        if (!data) { toast('error', SESSION_MSG); return; }
        if (data.ok) {
          window.bootstrap.Modal.getOrCreateInstance(hideModalEl).hide();
          toast('success', data.cage + ' hidden.');
          reloadPanels();
          return;
        }
        if (data.errors) { showErrors(form, data.errors); } else { toast('error', data.error || 'Not hidden.'); }
      })
      .catch(function () { toast('error', 'No answer from the server. Reload to check whether it was hidden.'); })
      .then(function () { form.removeAttribute('data-busy'); });
  }

  // ── Delegated events ──────────────────────────────────────────────────────
  document.addEventListener('click', function (event) {
    var reload = event.target.closest('[data-panel-reload]');
    if (reload) {
      var container = reload.closest('[data-panel-url]');
      if (container) { loadPanel(container, reload.getAttribute('data-panel-reload')); }
      return;
    }
    var toggle = event.target.closest('[data-toggle-hidden]');
    if (toggle) {
      var group = toggle.getAttribute('data-toggle-hidden');
      var panel = toggle.closest('[data-panel-url]') || document;
      var showing = toggle.getAttribute('aria-pressed') === 'true';
      Array.prototype.forEach.call(panel.querySelectorAll('[data-hidden-group="' + group + '"]'), function (row) {
        row.classList.toggle('d-none', showing);
      });
      toggle.setAttribute('aria-pressed', showing ? 'false' : 'true');
      toggle.textContent = toggle.getAttribute(showing ? 'data-label-show' : 'data-label-hide');
      return;
    }
    var hide = event.target.closest('[data-hide-cage]');
    if (hide) {
      openHide(hide.getAttribute('data-hide-cage'), hide.getAttribute('data-hide-name') || '');
      return;
    }
    var open = event.target.closest('[data-lead-open]');
    if (open && !event.target.closest('a')) {
      openDrawer(open.getAttribute('data-lead-open'));
    }
  });

  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Enter') { return; }
    var row = event.target.closest && event.target.closest('tr[data-lead-open]');
    if (row && event.target === row) { openDrawer(row.getAttribute('data-lead-open')); }
  });

  document.addEventListener('submit', function (event) {
    var leadForm = event.target.closest('form[data-lead-form]');
    if (leadForm) {
      event.preventDefault();
      submitLeadForm(leadForm);
      return;
    }
    var hideForm = event.target.closest('form[data-hide-form]');
    if (hideForm) {
      event.preventDefault();
      submitHide(hideForm);
    }
  });

  function init() {
    reloadPanels();
    var openUrl = root ? root.getAttribute('data-open-url') : '';
    if (openUrl) { openDrawer(openUrl); }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
