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

const scorecardSummary = '[data-scorecard-summary]';
const scorecardState = '[data-scorecard-state]';
const scorecardRegions = `${scorecardSummary}, ${scorecardState}`;
const renderedRegions = new WeakMap();

function regionMarkup(region) {
    // Django masks the same CSRF token differently on every response.
    return region.outerHTML.replace(/(name="csrfmiddlewaretoken" value=")[^"]+"/g, '$1"');
}

function rememberRegions(root) {
    for (const region of root.querySelectorAll(scorecardRegions)) {
        renderedRegions.set(region, regionMarkup(region));
    }
}

function replaceRegion(current, next) {
    const open = new Set(Array.from(current.querySelectorAll('details[open]'), detail => detail.id));
    for (const detail of next.querySelectorAll('details')) detail.open = open.has(detail.id);
    current.replaceWith(next);
}

function refreshRegion(current, next) {
    const markup = regionMarkup(next);
    if (renderedRegions.get(current) !== markup) {
        renderedRegions.set(next, markup);
        replaceRegion(current, next);
    }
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
    const current = overview.querySelector('[data-scorecard-distribution]');
    const next = snapshot.querySelector('[data-scorecard-distribution]');
    const body = current.querySelector('tbody');
    const nextBody = next.querySelector('tbody');
    const drafts = overview.querySelector('[data-scorecard-drafts]');
    if (!body || !nextBody) {
        if (current.innerHTML !== next.innerHTML) {
            for (const row of body?.rows ?? []) retireEditor(row, drafts);
            rememberRegions(next);
            current.replaceWith(next);
        }
        return;
    }

    const rows = new Map(Array.from(body.rows, row => [row.id, row]));
    const nextRows = Array.from(nextBody.rows);
    const nextIds = new Set(nextRows.map(row => row.id));
    for (const [id, row] of rows) {
        if (!nextIds.has(id)) {
            retireEditor(row, drafts);
            row.remove();
        }
    }
    nextRows.forEach((incoming, index) => {
        let row = rows.get(incoming.id);
        if (row && row.dataset.scorecardRow === incoming.dataset.scorecardRow) {
            const regions = row.querySelectorAll(scorecardState);
            incoming.querySelectorAll(scorecardState).forEach((region, i) => refreshRegion(regions[i], region));
        } else {
            rememberRegions(incoming);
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
    refreshRegion(overview.querySelector(scorecardSummary), snapshot.querySelector(scorecardSummary));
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

const overview = document.querySelector(scorecardOverview);
if (overview) rememberRegions(overview);
refreshAddressControls();
window.addEventListener('pageshow', refreshAddressControls);
