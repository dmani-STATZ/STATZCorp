(() => {
    const app = document.querySelector('.dashboard');
    const rows = [...app.querySelectorAll('[data-row]')];
    const byId = id => document.getElementById(id);
    const status = byId('work-status');
    const dialog = byId('work-dialog');
    const form = byId('work-form');
    const confirm = byId('submit-action');
    const views = byId('views');
    const storageKey = 'statz.reminders.' + app.dataset.user + '.' + app.dataset.company;
    let selected, detail, pending, busy = false;

    function select(row, reveal = false) {
        if (!row || busy) return;
        if (selected) {
            selected.setAttribute('aria-pressed', 'false');
            detail.hidden = true;
        }
        selected = row;
        selected.setAttribute('aria-pressed', 'true');
        detail = byId(row.getAttribute('aria-controls'));
        detail.hidden = false;
        detail.parentElement.scrollTop = 0;
        if (reveal && matchMedia('(max-width: 760px)').matches) {
            detail.scrollIntoView({block: 'start'});
        }
    }
    rows.forEach(row => {
        row.addEventListener('click', () => select(row, true));
        // Rows are role="button" divs (they hold a contract link), so wire the keys a button gets for free.
        row.addEventListener('keydown', event => {
            if (event.target !== row || (event.key !== 'Enter' && event.key !== ' ')) return;
            event.preventDefault();
            select(row, true);
        });
    });
    // Contract / CLIN links load in the main ERP window when this popup has one; otherwise a new tab.
    app.addEventListener('click', event => {
        const link = event.target.closest('a[data-open-main]');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
        try {
            if (window.opener && !window.opener.closed) {
                event.preventDefault();
                window.opener.location.href = link.href;
                window.opener.focus();
            }
        } catch { /* Opener unreachable: fall back to the link's new tab. */ }
    });
    const result = new URLSearchParams(location.hash.slice(1));
    const nextIndex = Math.max(0, Math.min(Number(result.get('index')) || 0, rows.length - 1));
    select(rows[nextIndex]);
    const notices = {complete:'Reminder completed.', reopen:'Reminder reopened.', extend:'Due date updated.',
        add:'Reminder created.', edit:'Changes saved.', delete:'Reminder deleted.', reassign:'Reminder reassigned.'};
    if (Object.hasOwn(notices, result.get('saved'))) {
        status.textContent = notices[result.get('saved')];
        history.replaceState(null, '', location.pathname + location.search);
        selected?.focus({preventScroll: true});
        selected?.scrollIntoView({block: 'nearest'});
    }
    try { window.opener?.patchReminderFooterPill?.(); } catch { /* The opener may have navigated away. */ }

    function customDate() {
        const label = byId('custom-date');
        label.hidden = !!form.elements.days.value;
        label.querySelector('input').disabled = label.hidden;
    }
    form.elements.days.addEventListener('change', customDate);
    const headings = {add:'New reminder', edit:'Edit reminder', extend:'Extend reminder',
        reassign:'Reassign reminder', delete:'Delete reminder'};
    app.addEventListener('click', event => {
        const action = event.target.closest('[data-command]')?.dataset.command;
        if (!action || busy) return;
        if (action === 'complete' || action === 'reopen') {
            submit(action, new FormData());
            return;
        }
        pending = action;
        form.reset();
        byId('action-error').textContent = '';
        byId('action-name').textContent = headings[action];
        confirm.textContent = action === 'delete' ? 'Delete reminder' : 'Save';
        for (const group of form.querySelectorAll('fieldset')) {
            group.hidden = group.disabled = !group.dataset.fields.split(' ').includes(action);
        }
        if (action === 'edit') {
            form.elements.title.value = detail.querySelector('h2').textContent;
            form.querySelector('[data-fields="add edit"] input[type="date"]').value = detail.dataset.date;
            form.elements.text.value = detail.querySelector('.work-text').textContent;
        }
        customDate();
        dialog.showModal();
    });
    byId('cancel-action').addEventListener('click', () => dialog.close());
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
    form.addEventListener('submit', event => {
        event.preventDefault();
        submit(pending, new FormData(form));
    });

    async function submit(action, data) {
        if (busy) return;
        busy = true;
        app.setAttribute('aria-busy', 'true');
        confirm.disabled = byId('cancel-action').disabled = true;
        data.set('action', action);
        if (action !== 'add') {
            data.set('id', selected.dataset.row);
            data.set('original_date', detail.dataset.date);
            data.set('was_done', detail.dataset.done);
        }
        const output = dialog.open ? byId('action-error') : status;
        output.textContent = 'Saving…';
        try {
            const response = await fetch(location.pathname, {method:'POST', body:data, headers:{
                'X-CSRFToken':document.querySelector('[name=csrfmiddlewaretoken]').value,
                'X-Requested-With':'XMLHttpRequest'
            }});
            const body = await response.json().catch(() => ({}));
            if (!response.ok || !body.success) throw new Error(body.error || 'Unable to save. Refresh and try again.');
            const url = new URL(location.href);
            if (action === 'add') url.search = '?view=all';
            url.hash = new URLSearchParams({saved:action, index:Math.max(rows.indexOf(selected), 0)});
            // A fragment alone does not reload the list or its counts.
            history.replaceState(null, '', url);
            location.reload();
        } catch (error) {
            output.textContent = error.message;
            busy = false;
            app.removeAttribute('aria-busy');
            confirm.disabled = byId('cancel-action').disabled = false;
        }
    }

    // Save only filter settings in this browser, separately for each user and company.
    let saved = [];
    try {
        const stored = JSON.parse(localStorage.getItem(storageKey) || '[]');
        if (Array.isArray(stored)) saved = stored.filter(item => item && typeof item.name === 'string');
    } catch { /* Private browsing may disable storage. */ }
    function renderViews() {
        views.length = 1;
        const filters = byId('filters').elements;
        saved.forEach((item, i) => {
            const option = new Option(item.name, String(i));
            views.add(option);
            if (item.view === app.dataset.view && item.q === filters.q.value && item.source === filters.source.value) {
                option.selected = true;
            }
        });
        byId('forget-view').hidden = !views.value;
    }
    function persist(next) {
        try {
            localStorage.setItem(storageKey, JSON.stringify(next));
            saved = next;
            renderViews();
        } catch { status.textContent = 'This browser could not save your view.'; }
    }
    views.addEventListener('change', () => {
        if (!views.value) { byId('forget-view').hidden = true; return; }
        const {view, q, source} = saved[Number(views.value)];
        location.search = new URLSearchParams({view, q, source});
    });
    byId('save-view').addEventListener('click', () => {
        const name = prompt('Name this view for this browser')?.trim();
        if (!name) return;
        const {q, source} = byId('filters').elements;
        persist([...saved.filter(item => item.name !== name),
            {name, view:app.dataset.view, q:q.value, source:source.value}]);
    });
    byId('forget-view').addEventListener('click', () => {
        persist(saved.filter((_, i) => String(i) !== views.value));
    });
    renderViews();
})();
