const notices = document.getElementById('scorecard-notices');
const feedbackSlot = document.getElementById(`${location.hash.slice(1)}-feedback`);
if (notices?.childElementCount && feedbackSlot) {
    feedbackSlot.append(notices);
    notices.scrollIntoView({block: 'nearest'});
}

document.addEventListener('formdata', (event) => {
    if (event.target.dataset.scorecardAdvisory === 'true') {
        event.formData.set('custom_message', document.getElementById('id_custom_message').value);
    }
}, true);

// A swap would discard an open draft or replace the action's reviewed token.
const openScorecardDetails = new WeakMap();
function keepScorecardControls(event) {
    const {target, xhr} = event.detail;
    if (!target.matches('[data-scorecard-overview]')) return;
    if (target.querySelector('#scorecard-advisory:focus-within, details[data-scorecard-controls][open], form[data-posting], #email_preview :focus-visible:not(summary, tr)')) {
        event.preventDefault();
    } else if (event.type === 'htmx:beforeSwap') {
        const open = target.querySelectorAll('details[data-scorecard-passive][open]');
        if (open.length) openScorecardDetails.set(xhr, Array.from(open, detail => detail.id));
    }
}
document.addEventListener('htmx:beforeRequest', keepScorecardControls);
document.addEventListener('htmx:beforeSwap', keepScorecardControls);
document.addEventListener('htmx:afterSwap', (event) => {
    const open = openScorecardDetails.get(event.detail.xhr);
    if (!open) return;
    openScorecardDetails.delete(event.detail.xhr);
    for (const id of open) {
        const detail = document.getElementById(id);
        if (detail) detail.open = true;
    }
});
