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

function updateAddressControls(input) {
    const label = input.nextElementSibling;
    if (label?.matches('[data-scorecard-original]')) label.hidden = !addressEdited(input);
    const row = input.closest('tr');
    row.querySelector('[value="save_team"]').hidden = !hasAddressEdits(row);
}
function refreshAddressControls() {
    const overview = document.querySelector(scorecardOverview);
    if (!overview) return;
    overview.querySelectorAll(scorecardAddress).forEach(updateAddressControls);
    updateBulkQueue(overview);
}

document.addEventListener('input', (event) => {
    if (!event.target.matches(scorecardAddress)) return;
    const overview = event.target.closest(scorecardOverview);
    if (!overview) return;
    updateAddressControls(event.target);
    updateBulkQueue(overview);
});

document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.isComposing && event.target.matches(scorecardAddress) &&
        event.target.form?.matches('[data-scorecard-team]')) {
        event.preventDefault();
    }
});

function addScorecardEmail(add) {
    const form = add.form;
    const count = form.elements.namedItem('address_count');
    count.value = String(Number(count.value) + 1);
    const wrapper = document.createElement('div');
    wrapper.className = 'mt-10';
    const input = document.getElementById(form.id + '-email-1').cloneNode();
    input.id = `${form.id}-email-${count.value}`;
    input.defaultValue = input.value = '';
    if (count.value === form.dataset.addressLimit) add.hidden = true;
    input.setAttribute('aria-label', `Email ${count.value} for ${form.dataset.teamLabel}`);
    input.dataset.scorecardExtra = '';
    wrapper.append(input);
    form.closest('tr').querySelector('[data-scorecard-email-slots]').append(wrapper);
    return input;
}

document.addEventListener('click', (event) => {
    const add = event.target.closest('[data-scorecard-add]');
    if (add && !add.form.dataset.posting) addScorecardEmail(add).focus();
});

function filledAddresses(form) {
    return new FormData(form).getAll('addresses').map(value => value.trim()).filter(Boolean);
}

// Supply the actual destinations before utils.js reads the button's confirmation question.
window.addEventListener('click', (event) => {
    const button = event.target.closest('[data-scorecard-send]');
    if (button) {
        const form = button.form;
        const addresses = filledAddresses(form);
        const {teamLabel, schoolName} = form.dataset;
        const resend = button.dataset.scorecardSend === 'resend';
        button.dataset.confirm = addresses.length ?
            `${resend ? 'Resend' : 'Send'} the current scorecard and advisory for ${teamLabel} (${schoolName}) to ${addresses.join(', ')}?${button.dataset.possibleDuplicate === 'yes' ? ' This may duplicate earlier mail.' : ''}` :
            '';
    } else if (event.target.closest(`${scorecardBulk} button[type="submit"]`)) {
        const overview = event.target.closest(scorecardOverview);
        if (hasAddressEdits(overview)) {
            updateBulkQueue(overview);
            event.preventDefault();
            event.stopImmediatePropagation();
            return;
        }
    }
    const submit = event.target.closest('button[type="submit"]');
    const overview = submit?.closest(scorecardOverview);
    if (!overview) return;
    const guard = submit.form.dataset.confirm ? submit.form : submit;
    if (!button) {
        guard.dataset.question ??= guard.dataset.confirm || '';
        guard.dataset.confirm = guard.dataset.question;
    }
    const drafts = new Set(Array.from(overview.querySelectorAll('[data-stale-draft]'), note => note.dataset.staleDraft));
    for (const input of overview.querySelectorAll(scorecardAddress)) {
        if (input.form !== submit.form && addressEdited(input)) drafts.add(input.form.dataset.teamLabel);
    }
    if (drafts.size) {
        guard.dataset.confirm = `${guard.dataset.confirm} Discard unsaved address edits for ${[...drafts].join(', ')}?`.trim();
    }
}, true);

document.addEventListener('submit', (event) => {
    const form = event.target;
    if (form.matches(scorecardBulk) && hasAddressEdits(form.closest(scorecardOverview))) {
        event.preventDefault();
    } else if (event.submitter?.value === 'send_team' && form.matches('[data-scorecard-team]') && !filledAddresses(form).length) {
        event.preventDefault();
        const input = document.getElementById(form.id + '-email-1');
        input.setCustomValidity('Enter at least one email address before sending.');
        input.reportValidity();
        input.setCustomValidity('');
    }
});

document.addEventListener('formdata', (event) => {
    if (event.target.matches('[data-scorecard-team]') && event.formData.get('action') === 'send_team') {
        const advisory = document.getElementById('id_custom_message');
        if (advisory) event.formData.set('custom_message', advisory.value);
    }
}, true);

function keepScorecardControls(event) {
    const {target} = event.detail;
    if (!target.matches(scorecardOverview)) return;
    if (target.querySelector('#scorecard-advisory:focus-within, form[data-posting], #email_preview :focus-visible:not(summary, tr, input[name="addresses"])')) {
        event.preventDefault();
    } else if (event.type === 'htmx:beforeSwap') {
        target.dataset.focusedEmail = target.querySelector(`${scorecardAddress}:focus`)?.id || '';
    }
}

document.addEventListener('htmx:beforeRequest', keepScorecardControls);
document.addEventListener('htmx:beforeSwap', keepScorecardControls);
document.addEventListener('htmx:afterSwap', (event) => {
    // After an outerHTML swap the request target still holds the old controls.
    const previous = event.detail.target;
    if (!previous.matches(scorecardOverview)) return;
    for (const form of previous.querySelectorAll('[data-scorecard-team]')) {
        const oldRow = form.closest('tr');
        if (!hasAddressEdits(oldRow) && !oldRow.querySelector('[data-scorecard-extra]')) continue;
        const row = document.getElementById(oldRow.id);
        if (!row) continue;
        const current = document.getElementById(form.id);
        const unchanged = current?.elements.namedItem('token').value === form.elements.namedItem('token').value;
        for (const input of oldRow.querySelectorAll(scorecardAddress)) {
            if (unchanged && (addressEdited(input) || 'scorecardExtra' in input.dataset)) {
                const field = document.getElementById(input.id) ?? addScorecardEmail(row.querySelector('[data-scorecard-add]'));
                field.value = input.value;
                if (input.id === previous.dataset.focusedEmail) {
                    field.focus({preventScroll: true});
                    field.setSelectionRange(input.selectionStart, input.selectionEnd, input.selectionDirection);
                }
            } else if (!unchanged && addressEdited(input)) {
                const note = document.createElement('div');
                note.dataset.staleDraft = form.dataset.teamLabel;
                note.setAttribute('role', 'status');
                note.textContent = `Row changed. Unsaved ${input.getAttribute('aria-label')}: ${input.value || '(cleared)'}`;
                document.getElementById(row.id + '-feedback').append(note);
            }
        }
    }
    refreshAddressControls();
    for (const open of previous.querySelectorAll('details[data-scorecard-passive][open]')) {
        const detail = document.getElementById(open.id);
        if (detail) detail.open = true;
    }
});

refreshAddressControls();
window.addEventListener('pageshow', refreshAddressControls);
