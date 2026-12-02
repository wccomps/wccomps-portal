const reportDownload = document.getElementById('private-report-download');
if (reportDownload) {
    const field = reportDownload.elements.namedItem('grant');
    const button = reportDownload.querySelector('button');
    const status = document.getElementById('report-download-status');
    const required = document.getElementById('report-link-required');
    let pending;

    function readLink() {
        pending?.abort();
        pending = undefined;
        field.value = '';
        reportDownload.hidden = true;
        button.disabled = false;
        required.hidden = false;
        status.textContent = '';
        const fragment = location.hash.slice(1);
        if (!fragment) return;
        history.replaceState(null, '', location.pathname);
        field.value = fragment;
        reportDownload.hidden = false;
        required.hidden = true;
    }

    window.addEventListener('hashchange', readLink);
    readLink();
    reportDownload.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (!field.value || pending) return;
        const downloadRequest = new AbortController();
        pending = downloadRequest;
        button.disabled = true;
        status.textContent = '';
        try {
            const response = await fetch(location.pathname, {
                method: 'POST',
                headers: { 'X-CSRFToken': reportDownload.elements.namedItem('csrfmiddlewaretoken').value },
                body: new URLSearchParams({ grant: field.value }),
                redirect: 'error',
                referrerPolicy: 'no-referrer',
                signal: downloadRequest.signal,
            });
            if (!response.ok || response.headers.get('Content-Type') !== 'application/pdf') throw new Error();
            const pdf = await response.blob();
            if (pending !== downloadRequest) return;
            const url = URL.createObjectURL(pdf);
            const download = document.createElement('a');
            download.href = url;
            download.download = 'final-scorecard.pdf';
            download.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch {
            if (pending === downloadRequest) {
                status.textContent = 'Download unavailable. Reopen the original private link or ask the event organizer.';
            }
        } finally {
            if (pending === downloadRequest) {
                pending = undefined;
                button.disabled = false;
            }
        }
    });
}

const reportCopy = document.getElementById('copy-report-link');
reportCopy?.addEventListener('click', async () => {
    const input = document.getElementById('private-report-link');
    const status = document.getElementById('copy-report-status');
    try {
        await navigator.clipboard.writeText(input.value);
        status.textContent = 'Private link copied.';
    } catch {
        input.focus();
        input.select();
        status.textContent = 'Copy the selected private URL.';
    }
});
if (reportCopy) reportCopy.disabled = false;
