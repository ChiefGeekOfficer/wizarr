// Request state is separate from the last known account state. Only a real
// request may show "Checking"; no failed request re-enables stale setup actions.
(() => {
  function statusElement(event) {
    const element = event.detail?.elt;
    return element?.matches?.('.emby-account-status') && element.isConnected
      ? element : null;
  }

  document.addEventListener('htmx:beforeSend', (event) => {
    const element = statusElement(event);
    if (!element) return;
    element.dataset.requestState = 'loading';
    element.setAttribute('aria-busy', 'true');
    element.querySelectorAll('[data-connect-action], [data-status-refresh]')
      .forEach(button => { button.disabled = true; });
    const note = element.querySelector('[data-status-note]');
    note.hidden = false;
    note.textContent = element.dataset.loadingLabel;
  });

  function failed(event) {
    const element = statusElement(event);
    if (!element) return;
    element.dataset.requestState = 'error';
    element.setAttribute('aria-busy', 'false');
    const note = element.querySelector('[data-status-note]');
    note.hidden = false;
    note.textContent = element.dataset.errorLabel;
    const retry = element.querySelector('[data-status-refresh]');
    retry.disabled = false;
    retry.textContent = element.dataset.retryLabel;
  }

  // Success replaces the entire fragment with the server's fresh result.
  // A fragment still present after completion (including 204/no swap) failed
  // to supply a result and must not remain labelled as checking.
  document.addEventListener('htmx:afterRequest', failed);
  document.addEventListener('htmx:onLoadError', failed);
})();
