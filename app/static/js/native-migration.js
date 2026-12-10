(() => {
  const root = document.getElementById('native-results');
  if (!root) return;
  let stream, timer, controller, stopped = false, version = '', generation = 0;
  function active() { return root.querySelector('[data-active]')?.dataset.active === 'true'; }
  function status(message) {
    const indicator = document.getElementById('native-live-status');
    if (indicator) indicator.textContent = message;
  }
  function close() {
    generation += 1;
    stream?.close(); stream = null;
    controller?.abort(); controller = null;
    clearTimeout(timer); timer = null;
  }
  function schedule(callback, delay) {
    const current = generation;
    timer = setTimeout(() => { if (current === generation && !stopped) callback(); }, delay);
  }
  function accept(data, current) {
    if (current !== generation || stopped || document.hidden) return;
    if (typeof data.html !== 'string' || typeof data.version !== 'string' || typeof data.active !== 'boolean') return;
    if (data.version !== version) { root.innerHTML = data.html; version = data.version; }
    if (!data.active) close();
  }
  async function poll() {
    if (stopped || document.hidden || !active()) return;
    const current = generation;
    const pending = new AbortController();
    controller = pending;
    status('Live connection unavailable. Checking for updates every 5 seconds.');
    try {
      const response = await fetch(root.dataset.statusUrl, {
        credentials: 'same-origin', cache: 'no-store', signal: pending.signal,
      });
      if (current !== generation || stopped) return;
      if (response.status === 401 || response.status === 403 || response.redirected) {
        stopped = true; close();
        status('Status checks stopped. Reload this page and sign in again.');
        return;
      }
      if (response.ok) {
        const data = await response.json();
        accept(data, current);
        if (current === generation) status('Live connection unavailable. Checking for updates every 5 seconds.');
      }
    } catch (_) { /* Keep the saved result visible on network errors. */ }
    finally {
      if (controller === pending) controller = null;
    }
    if (current === generation && !stopped && !document.hidden && active()) schedule(poll, 5000);
  }
  function connect() {
    close();
    if (stopped || document.hidden || !active()) return;
    if (!window.EventSource) { poll(); return; }
    const current = generation;
    const connection = new EventSource(root.dataset.eventsUrl);
    stream = connection;
    status('Connecting for live updates…');
    connection.onopen = () => {
      if (current === generation) status('Live updates connected. Waiting for the background worker.');
    };
    connection.addEventListener('status', event => {
      if (current !== generation) return;
      try {
        accept(JSON.parse(event.data), current);
        if (current === generation) status('Live updates connected. Waiting for the background worker.');
      } catch (_) { close(); poll(); }
    });
    connection.addEventListener('renew', () => {
      if (current !== generation) return;
      close(); schedule(connect, 1000);
    });
    connection.onerror = () => {
      if (current !== generation) return;
      close();
      status('Live connection interrupted. Checking for updates shortly.');
      schedule(poll, 3000);
    };
  }
  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); else connect(); });
  window.addEventListener('pagehide', () => { stopped = true; close(); });
  connect();
})();
