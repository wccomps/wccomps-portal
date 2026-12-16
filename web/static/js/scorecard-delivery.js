const notices = document.getElementById('scorecard-notices');
const feedbackSlot = document.getElementById(`${location.hash.slice(1)}-feedback`);
if (notices?.childElementCount && feedbackSlot) {
    feedbackSlot.append(notices);
    notices.scrollIntoView({block: 'nearest'});
}

const scorecardAddress = 'input[name="addresses"]';
const scorecardOverview = '[data-scorecard-overview]';
const scorecardBulk = '[data-scorecard-bulk]';

function addressEdited(input) {
    return input.value !== input.defaultValue;
}

function hasAddressEdits(overview) {
    return Array.prototype.some.call(overview.querySelectorAll(scorecardAddress), addressEdited);
}

function updateBulkQueue(overview) {
    const button = overview.querySelector(`${scorecardBulk} button[type="submit"]`);
    if (!button || button.form.dataset.posting) return;
    const blocked = hasAddressEdits(overview);
    button.disabled = blocked;
    overview.querySelector('#scorecard-bulk-draft').hidden = !blocked;
}

function updateAddressControls(row) {
    let edited = false;
    for (const input of row.querySelectorAll(scorecardAddress)) {
        const changed = addressEdited(input);
        const label = input.nextElementSibling;
        if (label?.matches('[data-scorecard-original]')) label.hidden = !changed;
        edited ||= changed;
    }
    row.querySelector('[value="save_team"]').hidden = !edited;
}
function refreshAddressControls() {
    const overview = document.querySelector(scorecardOverview);
    if (!overview) return;
    for (const form of overview.querySelectorAll('[data-scorecard-team]')) updateAddressControls(form.closest('tr'));
    updateBulkQueue(overview);
}

document.addEventListener('input', (event) => {
    if (!event.target.matches(scorecardAddress)) return;
    const overview = event.target.closest(scorecardOverview);
    if (!overview) return;
    updateAddressControls(event.target.closest('tr'));
    updateBulkQueue(overview);
});

document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing && event.target.matches(scorecardAddress) &&
        event.target.form?.matches('[data-scorecard-team]')) {
        event.preventDefault();
    }
});

document.addEventListener('click', (event) => {
    const add = event.target.closest('[data-scorecard-add]');
    if (!add || add.form.dataset.posting) return;
    const count = add.form.elements.address_count;
    const ordinal = Number(count.value) + 1;
    const input = add.closest('tr').querySelector(scorecardAddress).cloneNode(false);
    input.id = `${add.form.id}-email-${ordinal}`;
    input.setAttribute('aria-label', `Email ${ordinal} for ${add.form.dataset.teamLabel}`);
    input.value = input.defaultValue = '';
    const slot = document.createElement('div');
    slot.className = 'mt-10';
    slot.append(input);
    add.before(slot);
    count.value = ordinal;
    add.hidden = ordinal >= Number(add.dataset.scorecardAdd);
    input.focus();
});

// Build one question for utils.js before its document-level submit guard runs.
window.addEventListener('submit', (event) => {
    const {target: form, submitter} = event;
    const overview = form.closest(scorecardOverview);
    if (!overview || form.dataset.posting) return;
    if (form.matches(scorecardBulk) && hasAddressEdits(overview)) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
    }
    let question = submitter?.dataset.question || form.dataset.question || '';
    if (submitter?.value === 'send_team') {
        const addresses = new FormData(form).getAll('addresses').map(value => value.trim()).filter(Boolean);
        if (!addresses.length) {
            event.preventDefault();
            event.stopImmediatePropagation();
            const input = document.getElementById(form.id + '-email-1');
            input.setCustomValidity('Enter at least one email address before sending.');
            input.reportValidity();
            input.setCustomValidity('');
            return;
        }
        const {teamLabel, schoolName} = form.dataset;
        question = `${submitter.textContent.trim()} the current scorecard and advisory for ${teamLabel} (${schoolName}) to ${addresses.join(', ')}?`;
        if (submitter.dataset.possibleDuplicate === 'yes') question += ' This may duplicate earlier mail.';
    }
    const drafts = new Set(Array.from(overview.querySelectorAll('[data-stale-draft]'), note => note.dataset.staleDraft));
    for (const input of overview.querySelectorAll(scorecardAddress)) {
        if (input.form !== form && addressEdited(input)) drafts.add(input.form.dataset.teamLabel);
    }
    if (drafts.size) question += ` Discard unsaved address edits for ${[...drafts].join(', ')}?`;
    form.dataset.confirm = question.trim();
}, true);

document.addEventListener('formdata', (event) => {
    if (event.target.matches('[data-scorecard-team]') && event.formData.get('action') === 'send_team') {
        const advisory = document.getElementById('id_custom_message');
        if (advisory) event.formData.set('custom_message', advisory.value);
    }
}, true);

function replaceRegion(current, next) {
    for (const detail of current.querySelectorAll('details[open]')) {
        const replacement = next.querySelector(`#${CSS.escape(detail.id)}`);
        if (replacement) replacement.open = true;
    }
    current.replaceWith(next);
}

function retireEditor(row, drafts) {
    for (const input of row.querySelectorAll(scorecardAddress)) {
        if (!addressEdited(input)) continue;
        const note = document.createElement('div');
        note.dataset.staleDraft = input.form.dataset.teamLabel;
        note.setAttribute('role', 'status');
        note.className = 'text-warning';
        note.textContent = `${input.form.dataset.schoolName}: Row changed. Unsaved ${input.getAttribute('aria-label')}: ${input.value || '(cleared)'}`;
        drafts.append(note);
    }
}

function refreshDistribution(overview, snapshot) {
    const body = overview.querySelector('#email_preview tbody');
    const nextRows = Array.from(snapshot.querySelector('#email_preview tbody').rows);
    const drafts = overview.querySelector('[data-scorecard-drafts]');
    const rows = new Map(Array.from(body.rows, row => [row.id, row]));
    nextRows.forEach((incoming, index) => {
        let row = rows.get(incoming.id);
        rows.delete(incoming.id);
        if (!row || row.dataset.scorecardRow !== incoming.dataset.scorecardRow) {
            if (row) {
                retireEditor(row, drafts);
                incoming.querySelector('[data-scorecard-feedback]').replaceWith(row.querySelector('[data-scorecard-feedback]'));
                replaceRegion(row, incoming);
            }
            row = incoming;
        }
        const position = body.rows[index] ?? null;
        if (position !== row) body.insertBefore(row, position);
    });
    for (const removed of rows.values()) {
        retireEditor(removed, drafts);
        removed.remove();
    }
    overview.querySelector('[data-scorecard-distribution]').hidden = !nextRows.length;
}

document.addEventListener('htmx:beforeSwap', (event) => {
    const {target, shouldSwap, serverResponse} = event.detail;
    if (!target.matches('[data-scorecard-poll]') || !shouldSwap) return;
    event.preventDefault();
    const overview = target.closest(scorecardOverview);
    if (overview.querySelector('form[data-posting]')) return;
    const fragment = document.createElement('template');
    fragment.innerHTML = serverResponse;
    const snapshot = fragment.content.querySelector(scorecardOverview);
    if (!snapshot) return;

    const active = document.activeElement;
    const row = active.closest('[data-scorecard-row]');
    for (const selector of ['[data-scorecard-summary]', '[data-scorecard-empty]']) {
        overview.querySelector(selector).replaceWith(snapshot.querySelector(selector));
    }
    refreshDistribution(overview, snapshot);
    overview.querySelector('[data-scorecard-guidance]').hidden = snapshot.querySelector('[data-scorecard-guidance]').hidden;
    if (!snapshot.querySelector('#scorecard-advisory')) overview.querySelector('#scorecard-advisory')?.remove();
    if (!snapshot.querySelector('[data-scorecard-poll]')) target.remove();
    refreshAddressControls();

    if (active.isConnected) return;
    const control = active.id && !active.matches(scorecardAddress) && document.getElementById(active.id);
    if (control && !control.disabled && control.getClientRects().length) {
        control.focus({preventScroll: true});
    } else if (row) {
        const heading = document.getElementById(`${row.id}-heading`);
        (heading || overview.querySelector('[data-scorecard-drafts]').closest('fieldset')).focus({preventScroll: true});
    }
});

refreshAddressControls();
window.addEventListener('pageshow', refreshAddressControls);
