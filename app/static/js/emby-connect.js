// These forms submit only on user action; no polling or automatic link retries.
(() => {
    const forms = document.querySelectorAll('[data-connect-submit]');
    forms.forEach(form => {
        const button = form.querySelector('button[type="submit"]');
        const status = form.querySelector('[data-submit-status]');
        const idleLabel = button.textContent;
        const reset = () => {
            button.disabled = false;
            button.textContent = idleLabel;
            form.removeAttribute('aria-busy');
            status.hidden = true;
        };
        // Native validation runs first. Leave invalid forms editable.
        form.addEventListener('submit', event => {
            if (event.defaultPrevented) return;
            if (button.disabled) {
                event.preventDefault();
                return;
            }
            button.disabled = true;
            button.textContent = button.dataset.busyLabel;
            form.setAttribute('aria-busy', 'true');
            status.hidden = false;
        });
        // Restore controls when Back returns a page from the browser cache.
        window.addEventListener('pageshow', reset);
    });
})();
