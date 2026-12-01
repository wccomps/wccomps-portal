const reportDownload = document.getElementById('private-report-download');
if (reportDownload && location.hash) {
    const grant = location.hash.slice(1);
    history.replaceState(null, '', location.pathname);
    if (/^[0-9a-f]{32}:[A-Za-z0-9_-]{43}$/.test(grant)) {
        reportDownload.elements.namedItem('grant').value = grant;
        reportDownload.hidden = false;
        const button = reportDownload.querySelector('button');
        const status = document.getElementById('report-download-status');
        reportDownload.addEventListener('submit', async (event) => {
            event.preventDefault();
            button.disabled = true;
            status.textContent = '';
            try {
                const response = await fetch(location.pathname, {
                    method: 'POST',
                    body: new FormData(reportDownload),
                    mode: 'cors',
                    redirect: 'error',
                    referrerPolicy: 'no-referrer',
                });
                if (!response.ok || response.headers.get('Content-Type') !== 'application/pdf') throw new Error();
                const url = URL.createObjectURL(await response.blob());
                const download = document.createElement('a');
                download.href = url;
                download.download = 'final-scorecard.pdf';
                download.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
            } catch {
                status.textContent = 'Download unavailable. Reopen the original private link or ask the event organizer.';
            } finally {
                button.disabled = false;
            }
        });
        document.getElementById('report-link-required').hidden = true;
    }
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
