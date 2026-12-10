/* Only display persisted status here. Mutations remain CSRF-protected POSTs. */
(() => {
  const page = document.getElementById('watchstate-page');
  if (!page) return;
  const content = document.getElementById('watchstate-content');
  const indicator = document.getElementById('watchstate-live-status');
  const reconnect = document.getElementById('watchstate-reconnect');
  let active = page.dataset.active === 'true';
  let jobActive = page.dataset.jobActive === 'true';
  let needsCheck = page.dataset.needsCheck === 'true';
  let version = page.dataset.version;
  let source = null;
  let generation = 0;
  let timer = null;
  let cooldown = null;
  let paused = false;
  let fetching = null;
  let discoveryFailed = false;
  let discovering = false;
  let discoveryRequested = false;
  const say = (message, retry = false) => {
    indicator.textContent = discoveryFailed ? 'Match refresh could not start. Use Retry match check when available. ' + message : message;
    indicator.hidden = !message;
    reconnect.hidden = !retry;
  };
  const stop = () => {
    generation += 1;
    if (source) source.close();
    source = null;
    window.clearTimeout(timer);
    timer = null;
  };
  const setCooldown = (seconds) => {
    window.clearTimeout(cooldown);
    if (!active && seconds > 0) cooldown = window.setTimeout(() => {
      const button = document.getElementById('watchstate-refresh');
      if (button && !active) button.disabled = false;
    }, seconds * 1000);
  };
  const localTimes = () => content.querySelectorAll('time[datetime]').forEach((node) => {
    const value = new Date(node.dateTime);
    if (!Number.isNaN(value.valueOf())) node.textContent = value.toLocaleString();
  });
  const showDiscoveryFailure = () => {
    const heading = document.getElementById('watchstate-discovery-heading');
    if (heading) heading.textContent = 'Could not refresh the match';
    document.querySelector('#watchstate-discovery-status .animate-pulse')?.classList.remove('animate-pulse');
    const feedback = document.getElementById('watchstate-discovery-feedback');
    if (feedback) feedback.textContent = jobActive ? 'The match refresh could not start. Retry when the current sync finishes.' : 'Use Retry match check to try again.';
    const button = document.getElementById('watchstate-refresh');
    if (button && !jobActive) { button.disabled = false; button.textContent = 'Retry match check'; }
  };
  const apply = (data) => {
    jobActive = !!data.job_active;
    needsCheck = data.needs_check;
    if (!needsCheck) { discoveryRequested = false; discoveryFailed = false; }
    active = discoveryFailed && needsCheck ? jobActive : data.active;
    if (data.version !== version) {
      // Active pages have no editable sync actions. Retain expanded diagnostics.
      const expanded = [...content.querySelectorAll('details')].map((node) => node.open);
      content.innerHTML = data.html;
      content.querySelectorAll('details').forEach((node, index) => {
        if (expanded[index]) node.open = true;
      });
      version = data.version;
      localTimes();
    }
    if (discoveryFailed && needsCheck) showDiscoveryFailure();
    setCooldown(data.retry_after);
    // A long operation may outlive the discovery cache. Start one protected
    // read-only discovery job rather than leaving an unchecked status spinning.
    if (needsCheck && !discovering && !discoveryRequested && !discoveryFailed) start();
    if (!active) {
      stop();
      say(discoveryFailed && needsCheck ? 'Sync status received; match refresh needs a retry.' : 'Status is up to date.');
    }
  };
  const poll = async () => {
    if (paused || fetching === generation || !active) return;
    const requestGeneration = generation;
    fetching = requestGeneration;
    try {
      const response = await fetch(page.dataset.statusUrl, {credentials: 'same-origin', headers: {Accept: 'application/json'}, cache: 'no-store'});
      if (!response.ok || response.redirected) throw new Error('status');
      const data = await response.json();
      if (requestGeneration !== generation) return;
      apply(data);
      if (active && !source && !discovering) say('Live connection unavailable. Checking status every 5 seconds.', true);
    } catch (_) {
      if (requestGeneration === generation) say('Status updates interrupted. Reconnecting automatically…', true);
    } finally {
      if (fetching === requestGeneration) fetching = null;
      if (requestGeneration === generation && active && !paused && !source && !discovering) timer = window.setTimeout(poll, 5000);
    }
  };
  const connect = () => {
    stop();
    if (!active || paused) return;
    say('Connecting to live status…');
    if (!window.EventSource) { poll(); return; }
    const connection = new EventSource(page.dataset.eventsUrl);
    source = connection;
    connection.onopen = () => {
      if (source === connection) say('Live updates connected. WatchState is checked in the background.');
    };
    connection.addEventListener('status', (event) => {
      if (source !== connection) return;
      try { apply(JSON.parse(event.data)); }
      catch (_) { stop(); poll(); }
    });
    connection.addEventListener('renew', () => {
      if (source !== connection) return;
      stop();
      if (active && !paused) timer = window.setTimeout(connect, 250);
    });
    connection.onerror = () => {
      if (source !== connection) return;
      stop();
      say('Live connection unavailable. Checking status every 5 seconds.', true);
      poll();
    };
  };
  reconnect.addEventListener('click', connect);
  const start = async () => {
    if (needsCheck) {
      discovering = true;
      discoveryRequested = true;
      stop();
      active = true;
      say('Starting the match check…');
      try {
        const response = await fetch(page.dataset.discoverUrl, {
          method: 'POST', credentials: 'same-origin',
          headers: {Accept: 'application/json', 'Content-Type': 'application/x-www-form-urlencoded'},
          body: new URLSearchParams({csrf_token: document.querySelector('meta[name="csrf-token"]').content})
        });
        if (!response.ok || response.redirected) throw new Error('discovery');
        needsCheck = false;
        discovering = false;
      } catch (_) {
        discovering = false;
        discoveryFailed = true;
        active = jobActive;
        say('The match check could not start. Use Retry match check to try again.');
        showDiscoveryFailure();
        if (jobActive) connect();
        return;
      }
    }
    connect();
  };
  document.addEventListener('visibilitychange', () => {
    paused = document.visibilityState !== 'visible';
    if (paused) stop();
    else connect();
  });
  window.addEventListener('pagehide', () => { paused = true; stop(); window.clearTimeout(cooldown); });
  window.addEventListener('pageshow', (event) => { if (event.persisted) { paused = false; connect(); } });
  localTimes();
  setCooldown(Number(page.dataset.retryAfter));
  start();
})();
