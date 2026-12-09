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

// Poll again after the editor closes; replacing an open form would discard its draft and reviewed token.
function keepScorecardControls(event) {
    const overview = event.detail.elt;
    if (overview.matches('[data-scorecard-overview]') && overview.querySelector('details[open], form[data-posting], td :focus-visible:not(summary)')) {
        event.preventDefault();
    }
}
document.addEventListener('htmx:beforeRequest', keepScorecardControls);
document.addEventListener('htmx:beforeSwap', keepScorecardControls);
