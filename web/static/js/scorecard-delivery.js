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

// Do not replace controls while someone is editing or reviewing a guarded action.
// The advisory stays outside the swap; read-only disclosures can refresh in place.
const openScorecardDetails = new WeakMap();
function keepScorecardControls(event) {
    const {target, xhr} = event.detail;
    if (!target.matches('[data-scorecard-overview]')) return;
    if (target.querySelector('details[data-scorecard-controls][open], form[data-posting], td :focus-visible:not(summary, a[id])') ||
        document.getElementById('scorecard-dispatch-form')?.dataset.posting) {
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
