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
    for (const input of overview.querySelectorAll(scorecardAddress)) {
        if (addressEdited(input)) return true;
    }
    return false;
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

document.addEventListener('click', (event) => {
    const add = event.target.closest('[data-scorecard-add]');
    if (!add) return;
    const form = add.form;
    if (form.dataset.posting) return;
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
    input.focus();
});

// Supply the actual destinations before utils.js reads the button's confirmation question.
window.addEventListener('click', (event) => {
    const button = event.target.closest('[data-scorecard-send]');
    if (button) {
        const form = button.form;
        const addresses = [];
        for (const control of form.elements) {
            if (control.name === 'addresses' && control.value.trim()) addresses.push(control.value.trim());
        }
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
    } else if (form.matches('[data-scorecard-team]') && event.submitter?.value === 'send_team' &&
        !Array.prototype.some.call(form.elements, control => control.name === 'addresses' && control.value.trim())) {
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

const scorecardSwapState = new WeakMap();
function keepScorecardControls(event) {
    const {target, xhr} = event.detail;
    if (!target.matches(scorecardOverview)) return;
    if (target.querySelector('#scorecard-advisory:focus-within, form[data-posting], #email_preview :focus-visible:not(summary, tr, input[name="addresses"])')) {
        event.preventDefault();
        return;
    }
    if (event.type !== 'htmx:beforeSwap' || !event.detail.shouldSwap) return;

    const focused = document.activeElement.matches(scorecardAddress) && target.contains(document.activeElement) ?
        document.activeElement : null;
    const open = Array.from(target.querySelectorAll('details[data-scorecard-passive][open]'), detail => detail.id);
    let fragment;
    for (const input of target.querySelectorAll(scorecardAddress)) {
        if (!addressEdited(input) && !('scorecardExtra' in input.dataset)) continue;
        if (!fragment) {
            fragment = document.createElement('template');
            fragment.innerHTML = event.detail.serverResponse;
        }
        const row = input.closest('tr');
        const replacement = fragment.content.getElementById(row.id);
        if (!replacement) continue;
        const token = replacement.querySelector('[data-scorecard-team] [name="token"]');
        if (token?.value !== input.form.elements.namedItem('token').value) {
            if (addressEdited(input)) {
                const note = document.createElement('div');
                note.dataset.staleDraft = input.form.dataset.teamLabel;
                note.setAttribute('role', 'status');
                note.textContent = `Row changed. Unsaved ${input.getAttribute('aria-label')}: ${input.value || '(cleared)'}`;
                document.getElementById(row.id + '-feedback').append(note);
            }
            continue;
        }
        // The preserved row already contains its feedback node; don't move it separately.
        replacement.querySelectorAll('[hx-preserve]').forEach(child => child.removeAttribute('hx-preserve'));
        replacement.setAttribute('hx-preserve', '');
    }
    if (fragment) event.detail.serverResponse = fragment.innerHTML;
    if (focused || open.length) scorecardSwapState.set(xhr, {focused, open});
}

document.addEventListener('htmx:beforeRequest', keepScorecardControls);
document.addEventListener('htmx:beforeSwap', keepScorecardControls);
document.addEventListener('htmx:afterSwap', (event) => {
    if (!event.detail.target.matches(scorecardOverview)) return;
    refreshAddressControls();
    const state = scorecardSwapState.get(event.detail.xhr);
    if (!state) return;
    scorecardSwapState.delete(event.detail.xhr);
    for (const id of state.open) {
        const detail = document.getElementById(id);
        if (detail) detail.open = true;
    }
    if (state.focused && document.activeElement === document.body) {
        document.getElementById(state.focused.id)?.focus({preventScroll: true});
    }
});

refreshAddressControls();
window.addEventListener('pageshow', refreshAddressControls);
