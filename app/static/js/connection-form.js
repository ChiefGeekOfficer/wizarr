(function () {
    function update(form) {
        const options = form.querySelector('[data-connection-options]');
        if (!options) return;
        const types = JSON.parse(options.dataset.serverTypes);
        const seerr = form.elements.connection_type.value === 'overseerr';
        const platform = types[form.elements.media_server_id.value] || '';
        const native = ['jellyfin', 'emby'].includes(platform);
        const supported = ['plex', 'jellyfin', 'emby'].includes(platform);
        options.querySelectorAll('[data-platform]').forEach(function (section) {
            section.hidden = !seerr || !(section.dataset.platform.split(' ').includes(platform) || (!supported && section.dataset.platform === 'unsupported'));
        });
        options.querySelector('[data-seerr-info]').hidden = !seerr;
        options.querySelector('[data-seerr-provision]').hidden = !seerr;
        options.querySelector('[data-seerr-key-help]').hidden = !seerr;
        options.querySelector('[data-connection-api-key]').hidden = seerr && !native;
        form.elements.api_key.disabled = seerr && !native;
        form.elements.provision_plex_users.disabled = !seerr || platform !== 'plex';
        form.elements.provision_media_users.disabled = !seerr || !native;
        const watchlist = form.elements.enable_watchlist_sync;
        watchlist.disabled = !seerr || platform !== 'plex' || !form.elements.provision_plex_users.checked;
        if (watchlist.disabled) watchlist.checked = false;
    }
    function initialize() {
        document.querySelectorAll('form[data-connection-form]').forEach(update);
    }
    const tests = new WeakMap();
    const fingerprint = form => JSON.stringify(Array.from(new FormData(form).entries()));
    document.addEventListener('htmx:beforeRequest', function (event) {
        const button = event.detail.elt;
        const form = button.closest('form[data-connection-form]');
        if (form && button.getAttribute('hx-target') === '#test-result-area') {
            tests.set(event.detail.xhr, {form, fingerprint: fingerprint(form)});
        }
    });
    document.addEventListener('htmx:beforeSwap', function (event) {
        const test = tests.get(event.detail.xhr);
        if (test && (!test.form.isConnected || fingerprint(test.form) !== test.fingerprint)) {
            event.detail.shouldSwap = false;
        }
    });
    document.addEventListener('input', function (event) {
        const form = event.target.closest('form[data-connection-form]');
        if (form && ['url', 'api_key'].includes(event.target.name)) {
            const result = form.querySelector('#test-result-area');
            if (result) result.replaceChildren();
        }
    });
    document.addEventListener('change', function (event) {
        const form = event.target.closest('form[data-connection-form]');
        if (!form) return;
        if (['connection_type', 'media_server_id', 'provision_plex_users', 'provision_media_users', 'enable_watchlist_sync'].includes(event.target.name)) {
            update(form);
            const result = form.querySelector('#test-result-area');
            if (result) result.replaceChildren();
        }
    });
    document.addEventListener('DOMContentLoaded', initialize);
    document.addEventListener('htmx:load', initialize);
    initialize();
})();
