(() => {
    const byId = id => document.getElementById(id);
    const shell = document.querySelector('.notes-popup-shell');
    const tabs = byId('notes-popup-tabs-scroll');
    const buttons = [...tabs.querySelectorAll('[role=tab]')];
    const panel = byId('tab-content-panel');
    const search = byId('notes-search');
    const editor = byId('noteModal');
    const form = byId('noteModalForm');
    const fields = byId('note-fields');
    const save = byId('noteModalSaveBtn');
    const status = byId('note-status');
    const text = byId('noteTextArea');
    const addition = byId('notePopupAdditionArea');
    const assigned = byId('notePopupAssignedTo');
    const include = byId('reminderCheckbox');
    const owner = byId('notePopupReminderUser');
    const title = byId('reminderTitle');
    const date = byId('reminderDate');
    const completed = byId('reminderCompleted');
    const users = byId('activeUsersList');
    const currentUser = users.dataset.currentUserId;
    const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
    let tab, editing, baseline, loadingDetail, saving = false;
    let historyVersion = 0;
    const params = new URLSearchParams(location.search);
    let sourceNote = params.get('note');
    window.isPinned = false;

    for (const user of JSON.parse(users.dataset.users || '[]')) {
        for (const select of [assigned, owner]) select.add(new Option(user.username, user.id));
    }

    function message(value, error = false) {
        status.classList.toggle('text-danger', error);
        status.textContent = value;
    }

    async function request(url, body) {
        const headers = { 'X-Requested-With': 'XMLHttpRequest' };
        if (body) headers['X-CSRFToken'] = csrf;
        const response = await fetch(url, { method: body ? 'POST' : 'GET', headers, body });
        if (!response.headers.get('content-type')?.includes('application/json')) {
            throw new Error('Unexpected response. Check your connection and sign-in.');
        }
        const data = await response.json();
        if (!response.ok || !data.success) {
            throw new Error(data.error || Object.values(data.errors || {}).flat().join(' ') || 'Request failed.');
        }
        return data;
    }

    function snapshot() {
        return JSON.stringify([text.value, addition.value, assigned.value, include.checked,
            owner.value, title.value, date.value, completed.checked]);
    }

    function dirty() {
        return baseline !== undefined && snapshot() !== baseline;
    }

    function mayReplace() {
        return !saving && (!dirty() || confirm('Discard the unsaved changes to this note?'));
    }

    window.addEventListener('beforeunload', event => {
        if (saving || dirty()) {
            event.preventDefault();
            event.returnValue = true;
        }
    });

    function updateReminderFields() {
        byId('reminderFields').classList.toggle('d-none', !include.checked);
        include.setAttribute('aria-expanded', String(include.checked));
        title.required = date.required = owner.required = include.checked;
        save.textContent = editing ? 'Save changes' : (include.checked ? 'Save note & reminder' : 'Save note');
    }

    function setBusy(busy) {
        fields.disabled = save.disabled = busy;
        byId('note-cancel').disabled = saving;
        form.setAttribute('aria-busy', String(busy));
    }

    function highlight() {
        panel.querySelectorAll('.js-note-expand').forEach(body => {
            body.closest('article').classList.toggle('is-editing', body.dataset.noteId === String(editing?.note.id));
        });
    }

    function showEditor(data = null, focus = false) {
        loadingDetail = null;
        editing = data;
        const note = data?.note;
        const reminder = data?.reminder;
        const canManage = !data || data.permissions.can_manage_reminder;
        byId('note-target').textContent = shell.dataset.contract + '  /  ' + tab.textContent.trim();
        byId('noteModalTitle').textContent = note ? 'Edit note' : 'New note';
        byId('noteModalMeta').textContent = note
            ? 'Added by ' + note.created_by_username + (note.created_on ? ' on ' + new Date(note.created_on).toLocaleString() : '')
            : '';
        byId('notePopupAdditionWrap').classList.toggle('d-none', !note);
        byId('noteTextAreaLabel').textContent = note ? 'Existing note' : 'Note';
        byId('view-full-note').classList.toggle('d-none', !note);
        text.value = note?.note || '';
        addition.value = '';
        assigned.value = note?.assigned_to_id || note?.created_by_id || currentUser;
        byId('reminderSectionWrap').classList.toggle('d-none', !canManage);
        byId('reminderCompletedWrap').classList.toggle('d-none', !note);
        include.checked = canManage && !!reminder;
        owner.value = reminder?.reminder_user_id || currentUser;
        title.value = reminder?.reminder_title || '';
        date.value = reminder?.reminder_date || '';
        completed.checked = !!reminder?.reminder_completed;
        updateReminderFields();
        setBusy(false);
        baseline = snapshot();
        message('');
        highlight();
        form.scrollTop = 0;
        if (focus) {
            (note ? addition : text).focus({preventScroll: true});
            editor.scrollIntoView({block: 'nearest'});
        }
    }

    function filterHistory() {
        const query = search.value.trim().toLocaleLowerCase();
        const rows = panel.querySelectorAll('article');
        let count = 0;
        for (const row of rows) {
            const author = row.querySelector('.js-note-expand').dataset.noteCreatedBy;
            row.hidden = !(author + ' ' + row.textContent).toLocaleLowerCase().includes(query);
            if (!row.hidden) count++;
        }
        byId('notes-count').textContent = query ? count + ' of ' + rows.length + ' notes'
            : count + (count === 1 ? ' note' : ' notes') + ' · Newest first';
    }

    function activateScriptsInNotesTabPanel(container) {
        container.querySelectorAll('script').forEach(old => {
            const script = document.createElement('script');
            script.textContent = old.textContent;
            old.replaceWith(script);
        });
    }

    async function refreshHistory() {
        const version = ++historyVersion;
        byId('notes-count').textContent = 'Loading notes…';
        panel.replaceChildren();
        try {
            const data = await request(tab.dataset.tabUrl);
            if (version !== historyVersion) return;
            panel.innerHTML = data.notes_html;
            activateScriptsInNotesTabPanel(panel);
            filterHistory();
            highlight();
            panel.scrollTop = 0;
            if (sourceNote) {
                const card = [...panel.querySelectorAll('.js-note-expand')].find(el => el.dataset.noteId === sourceNote);
                sourceNote = null;
                if (card) {
                    card.scrollIntoView({ block: 'nearest' });
                    card.click();
                } else message('The linked note is no longer available.', true);
            }
        } catch (err) {
            if (version !== historyVersion) return;
            byId('notes-count').textContent = 'Could not load notes.';
            const retry = document.createElement('button');
            retry.className = 'btn btn-outline-secondary';
            retry.textContent = 'Try again';
            retry.addEventListener('click', refreshHistory);
            panel.replaceChildren(retry);
        }
    }

    function selectTab(button) {
        if (!button || tab === button || !mayReplace()) return;
        tab = button;
        for (const item of buttons) {
            item.classList.toggle('active', item === tab);
            item.setAttribute('aria-selected', String(item === tab));
        }
        tab.scrollIntoView({block: 'nearest', inline: 'nearest'});
        search.value = '';
        byId('tab-title-label').textContent = tab.textContent.trim() + ' notes';
        showEditor();
        refreshHistory();
    }

    async function editNote(id) {
        if (!loadingDetail && String(editing?.note.id) === id) {
            addition.focus();
            return;
        }
        if (!mayReplace()) return;
        const token = loadingDetail = {};
        setBusy(true);
        message('Loading note…');
        try {
            const data = await request(shell.dataset.detailUrl.replace('/0/', '/' + id + '/'));
            if (token !== loadingDetail) return;
            if (!data.permissions.can_edit) throw new Error('You cannot edit this note.');
            // Keep the full view in sync with the saved version loaded into the editor.
            showEditor(data, true);
            const selected = panel.querySelector('.is-editing .js-note-expand');
            if (selected) selected.dataset.noteText = data.note.note || '';
        } catch (err) {
            if (token !== loadingDetail) return;
            loadingDetail = null;
            setBusy(false);
            message(err.message, true);
        }
    }

    function updateFooter() {
        if (window.opener && !window.opener.closed) {
            try { window.opener.patchReminderFooterPill?.(); } catch { /* Opener navigated away. */ }
        }
    }
    window.patchReminderFooterPill = updateFooter;
    document.addEventListener('note-reminder-toggled', event => {
        if (String(editing?.reminder?.id) !== String(event.detail.reminder_id)) return;
        const clean = !dirty();
        completed.checked = event.detail.reminder_completed;
        if (clean) baseline = snapshot();
    });

    panel.addEventListener('click', async event => {
        const edit = event.target.closest('.js-popup-edit-note');
        if (edit) return editNote(edit.dataset.noteId);
        const remove = event.target.closest('.js-popup-delete-note');
        if (!remove || saving || loadingDetail) return;
        const id = remove.dataset.noteId;
        const selected = String(editing?.note.id) === id;
        if (selected && !mayReplace()) return;
        if (!confirm('Delete this note and any linked reminders?')) return;
        const originalTab = tab;
        saving = true;
        setBusy(true);
        remove.disabled = true;
        try {
            await request(shell.dataset.deleteUrl.replace('/0/', '/' + id + '/'), new FormData());
            updateFooter();
            if (tab !== originalTab) return;
            if (String(editing?.note.id) === id) showEditor();
            message('Note deleted.');
            refreshHistory();
        } catch (err) {
            message(err.message, true);
        } finally {
            saving = false;
            setBusy(false);
            remove.disabled = false;
        }
    });

    function timestamp() {
        const d = new Date();
        const pad = n => String(n).padStart(2, '0');
        const day = [pad(d.getMonth() + 1), pad(d.getDate()), d.getFullYear()].join('/');
        return '--- ' + day + ' ' + pad(d.getHours() % 12 || 12) + ':' + pad(d.getMinutes())
            + (d.getHours() >= 12 ? ' PM' : ' AM') + ' ---';
    }

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (saving || loadingDetail) return;
        if (!text.value.trim() && !addition.value.trim()) {
            message('Enter a note.', true);
            text.focus();
            return;
        }
        if (include.checked && !title.value.trim()) {
            message('Enter a reminder title.', true);
            title.focus();
            return;
        }
        const body = new FormData();
        let note = text.value;
        if (!editing) note = timestamp() + '\n' + note.trim();
        else if (addition.value.trim()) note = timestamp() + '\n' + addition.value.trim() + '\n\n' + note;
        body.set('note', note);
        body.set('assigned_to', assigned.value);
        let url;
        if (editing) {
            url = shell.dataset.updateUrl.replace('/0/', '/' + editing.note.id + '/');
            let action = 'none';
            if (editing.permissions.can_manage_reminder) {
                if (editing.reminder && !include.checked) {
                    if (!confirm('Delete the reminder linked to this note?')) return;
                    action = 'delete';
                } else if (include.checked && dirty()) action = editing.reminder ? 'update' : 'create';
            }
            if (editing.reminder) body.set('reminder_id', editing.reminder.id);
            body.set('reminder_action', action);
        } else {
            const target = tab.dataset;
            url = shell.dataset.addUrl.replace('/0/0/', '/' + target.contentTypeId + '/' + target.objectId + '/');
            if (target.tabType === 'finance') body.set('note_tag', 'finance');
            if (include.checked) body.set('create_reminder', 'on');
        }
        if (include.checked) {
            body.set('reminder_title', title.value.trim());
            body.set('reminder_text', note);
            body.set('reminder_date', date.value);
            body.set('reminder_user', owner.value);
            if (completed.checked) body.set('reminder_completed', 'on');
        }
        saving = true;
        setBusy(true);
        message('Saving…');
        try {
            await request(url, body);
            const saved = 'Saved to ' + tab.textContent.trim() + '.';
            search.value = '';
            showEditor();
            message(saved);
            refreshHistory();
            updateFooter();
        } catch (err) {
            message(err.message, true);
        } finally {
            saving = false;
            setBusy(false);
        }
    });

    include.addEventListener('change', () => {
        if (include.checked && !title.value.trim()) {
            const item = tab.dataset.itemNumber;
            title.value = (shell.dataset.contract + (item ? '-' + item : '')).slice(0, title.maxLength);
        }
        updateReminderFields();
        if (include.checked) byId('reminderFields').scrollIntoView({ block: 'nearest' });
    });
    form.addEventListener('input', () => message(dirty() ? 'Unsaved changes' : ''));
    form.addEventListener('keydown', event => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
            event.preventDefault();
            form.requestSubmit();
        }
    });
    search.addEventListener('input', filterHistory);
    byId('add-note-btn').addEventListener('click', () => {
        if (mayReplace()) showEditor(null, true);
    });
    byId('note-cancel').addEventListener('click', () => {
        if (mayReplace()) showEditor();
    });
    for (const button of buttons) button.addEventListener('click', () => selectTab(button));
    const left = byId('notes-popup-tabs-left');
    const right = byId('notes-popup-tabs-right');
    function arrows() {
        left.disabled = tabs.scrollLeft <= 1;
        right.disabled = tabs.scrollLeft >= tabs.scrollWidth - tabs.clientWidth - 1;
    }
    left.addEventListener('click', () => tabs.scrollBy({ left: -200, behavior: 'smooth' }));
    right.addEventListener('click', () => tabs.scrollBy({ left: 200, behavior: 'smooth' }));
    tabs.addEventListener('scroll', arrows);
    window.addEventListener('resize', arrows);
    const pin = byId('pin-toggle-btn');
    pin.addEventListener('click', () => {
        window.isPinned = !window.isPinned;
        pin.querySelector('.pin-icon-unpinned').classList.toggle('d-none', window.isPinned);
        pin.querySelector('.pin-icon-pinned').classList.toggle('d-none', !window.isPinned);
        pin.setAttribute('aria-pressed', String(window.isPinned));
        pin.title = window.isPinned ? 'Pinned to this contract' : 'Unpinned — follows active contract';
    });
    const line = params.get('tab') === 'clin' && buttons.find(button =>
        button.dataset.tabType === 'clin' && button.dataset.tabId === params.get('clin'));
    selectTab(line || buttons.find(button => button.classList.contains('active')) || buttons[0]);
    arrows();
})();
