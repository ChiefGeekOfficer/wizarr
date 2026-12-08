// Automatic checks read link status only. Account creation/linking stays explicit.
(() => {
    const panel = document.querySelector('[data-connect-poll]');
    let cancelPolling = () => {};
    let restorePolling = () => {};
    if (panel) {
        const message = panel.querySelector('[data-poll-message]');
        const countdown = panel.querySelector('[data-poll-countdown]');
        const lastCheck = panel.querySelector('[data-poll-last-check]');
        const resume = panel.querySelector('[data-poll-resume]');
        const storageKey = `emby-connect-poll:${location.pathname}`;
        const budget = 10 * 60 * 1000;
        let started = Date.now();
        try {
            started = Number(sessionStorage.getItem(storageKey)) || started;
            sessionStorage.setItem(storageKey, String(started));
        } catch (_) { /* Storage may be unavailable in private browsers. */ }
        let deadline = Date.now() + 15000;
        let timer;
        let request;
        let failures = 0;
        let stopped = false;
        let statusText = 'Waiting for confirmation from Emby.';
        const paused = () => document.hidden || !navigator.onLine;
        const cancelRequest = () => {
            if (request) request.abort();
        };
        const stop = (text, canResume = false) => {
            stopped = true;
            clearTimeout(timer);
            cancelRequest();
            panel.removeAttribute('aria-busy');
            message.textContent = text;
            countdown.textContent = '';
            resume.hidden = !canResume;
        };
        const retryDelay = (response, data) => {
            const header = response?.headers.get('Retry-After');
            const headerDelay = header && (/^\d+$/.test(header)
                ? Number(header) : Math.max(0, (Date.parse(header) - Date.now()) / 1000));
            return Math.max(15, Number(data.retry_after) || 0, headerDelay || 0,
                failures ? Math.min(120, 15 * 2 ** failures) : 0);
        };
        const tick = () => {
            clearTimeout(timer);
            if (stopped) return;
            if (Date.now() - started >= budget) {
                stop('Automatic checks paused after 10 minutes. You can resume or use the button below.', true);
                return;
            }
            if (paused()) {
                cancelRequest();
                message.textContent = !navigator.onLine
                    ? 'Checks paused while offline. They resume when you reconnect.'
                    : 'Checks paused while this page is in the background.';
                countdown.textContent = '';
            } else if (!request && Date.now() >= deadline) {
                check();
            } else if (!request) {
                message.textContent = statusText;
                countdown.textContent = `Next automatic check in ${Math.max(1, Math.ceil((deadline - Date.now()) / 1000))} seconds.`;
            }
            timer = setTimeout(tick, 1000);
        };
        const check = async () => {
            const controller = new AbortController();
            request = controller;
            panel.setAttribute('aria-busy', 'true');
            message.textContent = 'Checking your link with Emby…';
            countdown.textContent = '';
            let timedOut = false;
            let response;
            const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 15000);
            try {
                response = await fetch(panel.dataset.statusUrl, {
                    method: 'POST', credentials: 'same-origin', cache: 'no-store',
                    headers: {
                        'Accept': 'application/json',
                        'X-CSRFToken': document.querySelector('input[name="csrf_token"]')?.value || ''
                    },
                    signal: controller.signal
                });
                if ([400, 403, 404].includes(response.status)) {
                    stop(response.status === 400
                        ? 'This page needs refreshing before checks can continue. Refresh it to resume.'
                        : 'This setup session is no longer available. Reopen your invitation or contact your inviter.');
                    return;
                }
                const data = await response.json();
                if (stopped || controller.signal.aborted) return;
                if (!response.ok && !['busy', 'expired', 'error'].includes(data.outcome)) {
                    throw new Error('Status unavailable');
                }
                if (['pin_expired', 'wrong_account', 'pin_error'].includes(data.outcome)) {
                    const pin = document.querySelector('[data-connect-pin]');
                    const start = document.querySelector('[data-connect-pin-start]');
                    const manual = document.querySelector('[data-connect-manual-check]');
                    if (pin) pin.hidden = true;
                    if (start) start.hidden = false;
                    if (manual) manual.hidden = true;
                    stop(data.outcome === 'pin_error'
                        ? 'PIN verification could not finish. Choose Verify with Emby Connect to try a new code.'
                        : data.outcome === 'pin_expired'
                        ? 'This PIN expired. Choose Verify with Emby Connect to get a new code.'
                        : 'That is a different Connect account. Choose Verify with Emby Connect again and sign in with the account linked to this invitation.');
                    return;
                }
                if (data.outcome === 'expired') {
                    stop('This setup session has expired. Reopen your invitation or contact your inviter.');
                    return;
                }
                if (['complete', 'support'].includes(data.outcome) ||
                    (typeof data.state === 'string' && data.state !== panel.dataset.state &&
                    !['busy', 'error'].includes(data.outcome))) {
                    stop('Updating your setup status…');
                    location.reload();
                    return;
                }
                failures = data.outcome === 'error' ? failures + 1 : 0;
                if (data.outcome === 'retry_required') {
                    statusText = 'Finish signup and confirm your email, then press the link button below. Automatic checks cannot create or link your Connect account.';
                } else if (data.outcome === 'error') {
                    statusText = 'Emby could not be reached. We’ll try checking again shortly.';
                } else if (data.outcome === 'busy') {
                    statusText = 'Another check is in progress. Waiting to check again.';
                } else {
                    statusText = 'Still waiting for Emby to confirm your link.';
                }
                if (data.checked_at && Number.isFinite(Date.parse(data.checked_at))) {
                    lastCheck.textContent = `Last checked at ${new Date(data.checked_at).toLocaleTimeString()}.`;
                }
                deadline = Date.now() + retryDelay(response, data) * 1000;
            } catch (_) {
                if (!stopped && (!controller.signal.aborted || timedOut)) {
                    failures += 1;
                    statusText = 'Unable to check right now. We’ll try again shortly.';
                    deadline = Date.now() + retryDelay(response, {}) * 1000;
                }
            } finally {
                clearTimeout(timeout);
                if (request === controller) request = null;
                panel.removeAttribute('aria-busy');
                tick();
            }
        };
        const resumeAfterPause = () => {
            if (!paused()) deadline = Date.now() + 15000;
            tick();
        };
        document.addEventListener('visibilitychange', resumeAfterPause);
        window.addEventListener('online', resumeAfterPause);
        window.addEventListener('offline', tick);
        resume.addEventListener('click', () => {
            started = Date.now();
            try { sessionStorage.setItem(storageKey, String(started)); } catch (_) {}
            stopped = false;
            resume.hidden = true;
            deadline = Date.now() + 15000;
            tick();
        });
        cancelPolling = () => stop('Continuing with your request…');
        restorePolling = () => {
            stopped = false;
            deadline = Date.now() + 15000;
            tick();
        };
        document.querySelector('[data-connect-pin-start]')?.addEventListener('submit', () => {
            try { sessionStorage.removeItem(storageKey); } catch (_) {}
        });
        window.addEventListener('pagehide', cancelPolling);
        panel.hidden = false;
        tick();
    }
    document.querySelectorAll('[data-connect-submit]').forEach(form => {
        const button = form.querySelector('button[type="submit"]');
        const status = form.querySelector('[data-submit-status]');
        const idleLabel = button.textContent;
        const reset = event => {
            button.disabled = false;
            button.textContent = idleLabel;
            form.removeAttribute('aria-busy');
            status.hidden = true;
            if (event.persisted) restorePolling();
        };
        form.addEventListener('submit', event => {
            if (event.defaultPrevented) return;
            if (button.disabled) {
                event.preventDefault();
                return;
            }
            cancelPolling();
            button.disabled = true;
            button.textContent = button.dataset.busyLabel;
            form.setAttribute('aria-busy', 'true');
            status.hidden = false;
        });
        window.addEventListener('pageshow', reset);
    });
})();
