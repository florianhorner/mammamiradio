async (page) => {
  const markerUrl = page.url();
  const markerIndex = markerUrl.indexOf('#');
  const baseUrl = markerIndex >= 0 ? markerUrl.slice(markerIndex + 1).replace(/\/+$/, '') : '';
  const requestPosts = [];
  const receiptPolls = [];
  const streamRequests = [];
  const statusPolls = [];
  const statusResponses = [];
  const streamFixture = 'mammamiradio/assets/demo/recovery/continuity_1.mp3';
  const songReceiptStorageKey = 'mmr.listener.songReceipt.v1';
  const receiptTokens = {
    reloadMatched: 'smoke-reload-matched',
    reloadNotMatched: 'smoke-reload-not-matched',
    expired404: 'smoke-expired-404',
    expired410: 'smoke-expired-410',
    transient: 'smoke-transient',
    immediate: 'smoke-immediate-terminal',
    staleFrame: 'smoke-stale-frame',
    lateLift: 'smoke-late-lift',
    notPlayable: 'smoke-not-playable',
    temporarilyUnavailable: 'smoke-temporarily-unavailable',
    trackingDeadline: 'smoke-tracking-deadline',
  };
  const receiptPlans = new Map();
  let requestScenario = 'success_shoutout';
  let streamScenario = 'audio';
  let sessionStopped = false;
  let idleStation = false;
  let casaScenario = 'recent';
  let homeEventAge = 12;
  let adExperimentScenario = 'empty';
  let nowStreamingScenario = 'music';
  let artworkSegment = null;
  let musicAttribution = null;
  let tracksPlayed = 5;
  let rotationTrackCount = 84;
  let conditionalStatusResponses = false;
  const serverStartedAtSec = Date.now() / 1000;
  // Deliberately stale: the hero must render the live rotation count instead.
  const currentSource = {
    kind: 'charts',
    label: 'Italian charts',
    track_count: 999,
  };
  const casaReceipts = {
    recent: [
      { label: 'One minute ritual', ago_min: 1, status: 'aired' },
      { label: 'Fifty-nine minute ritual', ago_min: 59, status: 'aired' },
      { label: 'One hour ritual', ago_min: 60, status: 'aired' },
      { label: 'Twenty-three hour ritual', ago_min: 1439, status: 'aired' },
      { label: 'Yesterday ritual', ago_min: 1440, status: 'aired' },
      { label: 'Late-yesterday ritual', ago_min: 2879, status: 'aired' },
      { label: 'Two-day ritual', ago_min: 2880, status: 'aired' },
      { label: 'Private dropped ritual', ago_min: 2, status: 'dropped' },
    ],
    stale: [
      { label: 'Yesterday ritual', ago_min: 1440, status: 'aired' },
      { label: 'Two-day ritual', ago_min: 2880, status: 'aired' },
      { label: 'Unknown-time ritual', status: 'aired' },
      { label: 'Private dropped ritual', ago_min: 2, status: 'dropped' },
    ],
    airing: [
      { label: 'Live ritual', ago_min: 3000, status: 'airing' },
      { label: 'Private dropped ritual', ago_min: 2, status: 'dropped' },
    ],
  };
  const hostileBrand = '<img src=x onerror="window.__adRosterXss=1">';
  const adExperiments = {
    empty: {
      scope: 'runtime',
      completed_breaks: 0,
      completed_spots: 0,
      brands: [],
    },
    one: {
      scope: 'runtime',
      completed_breaks: 1,
      completed_spots: 1,
      brands: [{ brand: 'Prezzoforte', completed_airings: 1 }],
    },
    many: {
      scope: 'runtime',
      completed_breaks: 2,
      completed_spots: 3,
      brands: [
        { brand: hostileBrand, completed_airings: 2 },
        { brand: 'TeleCuore', completed_airings: 1 },
      ],
    },
  };

  function assert(condition, message) {
    if (!condition) throw new Error(`player-smoke: ${message}`);
  }

  function weakStatusEtag(body) {
    let hash = 2166136261;
    for (let index = 0; index < body.length; index += 1) {
      hash ^= body.charCodeAt(index);
      hash = Math.imul(hash, 16777619);
    }
    return `W/"smoke-${(hash >>> 0).toString(16)}"`;
  }

  function semanticStatusEtag(payload) {
    const semantic = JSON.parse(JSON.stringify(payload));
    delete semantic.current_progress_sec;
    delete semantic.uptime_sec;
    if (semantic.runtime_health) delete semantic.runtime_health.queue_empty_elapsed_s;
    return weakStatusEtag(JSON.stringify(semantic));
  }

  function setReceiptPlan(token, plan) {
    receiptPlans.set(token, { index: 0, ...plan });
  }

  function searchingReceipt() {
    return { ok: true, type: 'song_request', song_resolution: 'searching' };
  }

  function matchedReceipt(track) {
    return { ok: true, type: 'song_request', song_resolution: 'matched', song_track: track };
  }

  function notMatchedReceipt() {
    return {
      ok: true,
      type: 'song_request',
      song_resolution: 'not_matched',
      outcome_reason: 'no_verified_match',
    };
  }

  function failedReceipt(songResolution, outcomeReason) {
    return {
      ok: true,
      type: 'song_request',
      song_resolution: songResolution,
      outcome_reason: outcomeReason,
    };
  }

  async function waitForRouteCount(getCount, expected, timeoutMs, message) {
    const deadline = Date.now() + timeoutMs;
    while (getCount() < expected && Date.now() < deadline) {
      await page.waitForTimeout(20);
    }
    assert(getCount() >= expected, message);
  }

  assert(/^https?:\/\//.test(baseUrl), `invalid PLAYER_SMOKE_URL marker: ${markerUrl}`);

  const httpOrigin = (value) => (value.match(/^https?:\/\/[^/]+/i) || [''])[0].toLowerCase();
  const baseOrigin = httpOrigin(baseUrl);
  const blockedOffOriginRequests = [];
  const pageErrors = [];
  page.on('pageerror', (error) => pageErrors.push(error.message || String(error)));
  await page.route('**/*', async (route) => {
    const requestUrl = route.request().url();
    const requestOrigin = httpOrigin(requestUrl);
    if (!requestOrigin || requestOrigin === baseOrigin) {
      await route.fallback();
      return;
    }
    blockedOffOriginRequests.push(requestUrl);
    await route.fulfill({ status: 204, contentType: 'text/plain', body: '' });
  });

  page.setDefaultTimeout(5000);
  page.setDefaultNavigationTimeout(10000);
  await page.emulateMedia({ reducedMotion: 'no-preference' });

  const liveStatusResponse = await page.request.get(`${baseUrl}/public-status`, { timeout: 5000 });
  assert(liveStatusResponse.ok(), `authoritative /public-status returned ${liveStatusResponse.status()}`);
  const liveStatus = await liveStatusResponse.json();
  const authoritativeName =
    (liveStatus.identity && liveStatus.identity.station_name) ||
    (liveStatus.brand && liveStatus.brand.station_name) ||
    '';
  assert(authoritativeName, 'authoritative /public-status has no station identity');

  await page.route('**/public-status', async (route) => {
    statusPolls.push(Date.now());
    const nowStreaming = sessionStopped
      ? { type: 'stopped', label: 'Session stopped', metadata: {}, started: serverStartedAtSec }
      : idleStation
        ? null
      : nowStreamingScenario === 'ad-roster'
        ? {
            type: 'ad',
            label: 'Ad break',
            metadata: { brands: ['Prezzoforte', 'TeleCuore'] },
            started: serverStartedAtSec,
          }
        : nowStreamingScenario === 'ad-generic'
          ? { type: 'ad', label: 'Ad break', metadata: {}, started: serverStartedAtSec }
          : { type: 'music', label: 'Mina — Città vuota', metadata: { music_attribution: musicAttribution }, started: serverStartedAtSec };
    const payload = {
      identity: { station_name: authoritativeName, source: 'player-smoke' },
      brand: { station_name: authoritativeName },
      capabilities: { ha: true },
      session_stopped: sessionStopped,
      uptime_sec: 3540,
      tracks_played: tracksPlayed,
      rotation_track_count: rotationTrackCount,
      current_source: currentSource,
      now_streaming: artworkSegment ?? nowStreaming,
      upcoming: [],
      upcoming_mode: 'building',
      current_progress_sec: sessionStopped || idleStation ? null : 10,
      current_duration_sec: sessionStopped || idleStation ? null : 180,
      ha_moments: {
        mood: '',
        weather: '',
        last_event_label: 'Morning launch',
        last_event_ago_min: homeEventAge,
        recent: casaReceipts[casaScenario],
      },
      ad_experiment: adExperiments[adExperimentScenario],
    };
    const body = JSON.stringify(payload);
    const responseEtag = semanticStatusEtag(payload);
    const requestEtag = route.request().headers()['if-none-match'] || '';
    const notModified = conditionalStatusResponses && requestEtag === responseEtag;
    const responseStatus = notModified ? 304 : 200;
    statusResponses.push({ requestEtag, responseEtag, status: responseStatus });
    if (notModified) {
      await route.fulfill({
        status: 304,
        headers: { ETag: responseEtag, 'Cache-Control': 'public, max-age=1' },
        body: '',
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      headers: { ETag: responseEtag, 'Cache-Control': 'public, max-age=1' },
      body,
    });
  });
  await page.route('**/public-listener-requests', async (route) => {
    await route.fulfill({ status: 200, contentType: 'application/json', body: '{"requests":[]}' });
  });
  await page.route('**/public-listener-requests/*', async (route) => {
    const token = decodeURIComponent(route.request().url().split('?', 1)[0].split('/').at(-1));
    const plan = receiptPlans.get(token);
    const step = plan
      ? (typeof plan.next === 'function' ? plan.next() : plan.steps[plan.index++])
      : null;
    receiptPolls.push({ token, step: plan ? plan.index : -1 });
    if (!step) {
      await route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: '{"ok":false,"error":"unexpected player-smoke receipt poll"}',
      });
      return;
    }
    if (step.hold) {
      await new Promise((resolve) => { step.release = resolve; });
    }
    if (step.abort) {
      await route.abort('failed');
      return;
    }
    await route.fulfill({
      status: step.status || 200,
      contentType: 'application/json',
      body: JSON.stringify(step.body || { ok: false, error: 'request_not_found' }),
    });
  });
  await page.route('**/api/listener-request', async (route) => {
    requestPosts.push({ scenario: requestScenario, body: route.request().postDataJSON() });
    if (requestScenario === 'network') {
      await route.abort('failed');
      return;
    }
    const responses = {
      success_shoutout: [200, { ok: true, type: 'shoutout' }],
      success_song: [200, { ok: true, type: 'song_request' }],
      song_reload_matched: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.reloadMatched, song_resolution: 'searching' },
      ],
      song_reload_not_matched: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.reloadNotMatched, song_resolution: 'searching' },
      ],
      song_expired_404: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.expired404, song_resolution: 'searching' },
      ],
      song_expired_410: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.expired410, song_resolution: 'searching' },
      ],
      song_transient: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.transient, song_resolution: 'searching' },
      ],
      song_immediate_terminal: [
        200,
        {
          ok: true,
          type: 'song_request',
          public_token: receiptTokens.immediate,
          song_resolution: 'not_matched',
          outcome_reason: 'no_verified_match',
        },
      ],
      song_stale_frame: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.staleFrame, song_resolution: 'searching' },
      ],
      song_late_lift: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.lateLift, song_resolution: 'searching' },
      ],
      song_not_playable: [
        200,
        { ok: true, type: 'song_request', public_token: receiptTokens.notPlayable, song_resolution: 'searching' },
      ],
      song_temporarily_unavailable: [
        200,
        {
          ok: true,
          type: 'song_request',
          public_token: receiptTokens.temporarilyUnavailable,
          song_resolution: 'searching',
        },
      ],
      rate_limited: [429, { ok: false, retry_after: 12 }],
      queue_full: [429, { ok: false, error: 'queue_full' }],
      declined: [400, { ok: false, error: 'request not accepted' }],
    };
    const [status, body] = responses[requestScenario] || responses.declined;
    await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.route('**/stream', async (route) => {
    streamRequests.push({ at: Date.now(), url: route.request().url() });
    if (streamScenario === 'abort') {
      await route.abort('failed');
      return;
    }
    if (streamScenario === 'delayed') await page.waitForTimeout(300);
    try {
      const path = streamScenario === 'artwork'
        ? 'mammamiradio/assets/starter/tracks/jamendo-1317779-stuttgart-97da800964e2.mp3'
        : streamFixture;
      await route.fulfill({ status: 200, contentType: 'audio/mpeg', path });
    } catch (_) {
      // A rapid second click can cancel the media request before the delayed
      // fixture is fulfilled. The cancellation is the behavior under test.
    }
  });

  await page.addInitScript(() => {
    const nativeSetTimeout = window.setTimeout.bind(window);
    const statusPollDelays = new Set([3000, 3500, 30000, 60000]);
    window.__playerSmokeAccelerateStatusPolls = true;
    window.__playerSmokeStatusPollDelays = [];
    window.__playerSmokeStatusTimeout = null;
    window.setTimeout = (callback, delay, ...args) => {
      const callbackSource = typeof callback === 'function'
        ? Function.prototype.toString.call(callback)
        : '';
      const isStatusPoll = callbackSource.includes('await fetchStatus()')
        && callbackSource.includes('_armStatusPoll');
      let effectiveDelay = delay;
      if (isStatusPoll && window.__playerSmokeAccelerateStatusPolls && statusPollDelays.has(delay)) {
        effectiveDelay = 40;
      } else if (!isStatusPoll && delay === 3000) {
        // Preserve the pre-existing receipt-smoke acceleration. Status timing
        // is controlled separately so the real stopped-resume cadence can run.
        effectiveDelay = 40;
      }
      const id = nativeSetTimeout(callback, effectiveDelay, ...args);
      if (isStatusPoll) {
        window.__playerSmokeStatusPollDelays.push(delay);
        window.__playerSmokeLastStatusPollDelay = delay;
        window.__playerSmokeStatusTimeout = id;
      }
      return id;
    };

    const nativeDateNow = Date.now.bind(Date);
    window.__playerSmokeWallClockOffsetMs = 0;
    Date.now = () => nativeDateNow() + window.__playerSmokeWallClockOffsetMs;

    const nativePerformanceNow = performance.now.bind(performance);
    window.__playerSmokeMonotonicOffsetMs = 0;
    Object.defineProperty(performance, 'now', {
      configurable: true,
      value: () => nativePerformanceNow() + window.__playerSmokeMonotonicOffsetMs,
    });

    window.__playerSmokeDocumentHidden = document.hidden;
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => window.__playerSmokeDocumentHidden,
    });

    const nativeRequestAnimationFrame = window.requestAnimationFrame.bind(window);
    const nativeCancelAnimationFrame = window.cancelAnimationFrame.bind(window);
    let nextHeldFrameId = -1;
    let heldRequestFrames = [];
    window.__playerSmokeHoldRequestFrames = false;
    window.__playerSmokeHeldRequestFrameCount = () => heldRequestFrames.length;
    window.__playerSmokeFlushRequestFrames = () => {
      const frames = heldRequestFrames;
      heldRequestFrames = [];
      frames.forEach(({ callback }) => callback(performance.now()));
    };
    window.requestAnimationFrame = (callback) => {
      if (!window.__playerSmokeHoldRequestFrames) return nativeRequestAnimationFrame(callback);
      const id = nextHeldFrameId--;
      heldRequestFrames.push({ id, callback });
      return id;
    };
    window.cancelAnimationFrame = (id) => {
      if (id >= 0) {
        nativeCancelAnimationFrame(id);
        return;
      }
      heldRequestFrames = heldRequestFrames.filter((frame) => frame.id !== id);
    };
    try { localStorage.setItem('stationName', '__stale_station_identity__'); } catch (_) {}

    const nativeJson = Response.prototype.json;
    Response.prototype.json = async function (...args) {
      const value = await Reflect.apply(nativeJson, this, args);
      const gate = window.__playerSmokeStatusJsonGate;
      if (gate && !gate.claimed && this.url && new URL(this.url).pathname.endsWith('/public-status')) {
        gate.claimed = true;
        gate.seen = true;
        await gate.promise;
      }
      return value;
    };
  });

  async function waitForLivePage() {
    await page.waitForFunction(
      () => document.body.dataset.state === 'live',
      null,
      { timeout: 5000 },
    );
  }

  async function loadFreshPage() {
    await page.goto(`${baseUrl}/`, { waitUntil: 'domcontentloaded', timeout: 10000 });
    await waitForLivePage();
  }

  async function reloadPage() {
    await page.reload({ waitUntil: 'domcontentloaded', timeout: 10000 });
    await waitForLivePage();
  }

  async function setDocumentVisibility(hidden) {
    await page.evaluate((nextHidden) => {
      window.__playerSmokeDocumentHidden = nextHidden;
      document.dispatchEvent(new Event('visibilitychange'));
    }, hidden);
  }

  async function expectStatusDelay(delay, message) {
    await page.waitForFunction(
      (expected) => window.__playerSmokeLastStatusPollDelay === expected,
      delay,
      { timeout: 2000, polling: 20 },
    ).catch(() => assert(false, message));
  }

  function parseTimecode(value) {
    const match = /^(\d+):(\d{2})$/.exec(value);
    return match ? Number(match[1]) * 60 + Number(match[2]) : null;
  }

  // A value that is expected to CHANGE proves itself: the wait can only succeed
  // once the new payload has rendered. A value expected NOT to move cannot, so
  // it passes settle — the page repolls /public-status every 3s, and a second
  // counted poll means the render for the first one has already landed.
  async function expectRotationStat(expected, message, { settle = false } = {}) {
    if (settle) {
      const before = statusPolls.length;
      await waitForRouteCount(
        () => statusPolls.length,
        before + 2,
        10000,
        `${message} (the page never refetched)`,
      );
    }
    await page.waitForFunction(
      (value) => (document.getElementById('stat-tracks')?.textContent || '').trim() === value,
      expected,
      { timeout: 5000, polling: 250 },
    ).catch(() => assert(false, message));
  }

  await loadFreshPage();

  await expectRotationStat('84', 'Tracks in Rotation ignored live rotation size');
  tracksPlayed = 9;
  await expectRotationStat('84', 'Tracks in Rotation changed with played history', { settle: true });
  rotationTrackCount = 27;
  await expectRotationStat('27', 'Tracks in Rotation did not update with playlist mutation');
  rotationTrackCount = 0;
  await expectRotationStat('0', 'Known empty rotation did not render zero');
  rotationTrackCount = null;
  await expectRotationStat('—', 'Missing rotation count fell back to source or played history');

  const identityState = await page.evaluate(() => ({
    title: document.title.trim(),
    navWordmark: document.querySelector('.mmr-brand')?.textContent.replace(/\s+/g, ' ').trim(),
    footerWordmark: document.querySelector('.wordmark')?.textContent.replace(/\s+/g, ' ').trim(),
    cached: localStorage.getItem('stationName'),
  }));
  assert(identityState.title === authoritativeName, 'visible document title disagrees with authoritative identity');
  assert(identityState.navWordmark === authoritativeName, 'nav wordmark disagrees with authoritative identity');
  assert(identityState.footerWordmark === authoritativeName, 'footer wordmark disagrees with authoritative identity');
  assert(identityState.cached === authoritativeName, 'server identity did not repair stale localStorage');

  await page.setViewportSize({ width: 320, height: 640 });
  const mobileNavGeometry = await page.evaluate(() => {
    const nav = document.querySelector('.mmr-nav-inner');
    const brand = document.querySelector('.mmr-brand');
    const status = document.getElementById('nav-cta');
    const viewportWidth = document.documentElement.clientWidth;
    const rect = (element) => {
      const box = element?.getBoundingClientRect();
      return box ? { left: box.left, right: box.right, width: box.width } : null;
    };
    return {
      viewportWidth,
      documentWidth: document.documentElement.scrollWidth,
      navWidth: nav?.clientWidth || 0,
      navScrollWidth: nav?.scrollWidth || 0,
      brand: rect(brand),
      status: rect(status),
    };
  });
  assert(
    mobileNavGeometry.status && mobileNavGeometry.status.right <= mobileNavGeometry.viewportWidth + 1,
    `320px nav status pill escaped viewport: ${JSON.stringify(mobileNavGeometry)}`,
  );
  assert(
    mobileNavGeometry.brand && mobileNavGeometry.brand.left >= -1,
    `320px nav brand escaped viewport: ${JSON.stringify(mobileNavGeometry)}`,
  );
  assert(
    mobileNavGeometry.navScrollWidth <= mobileNavGeometry.navWidth + 1,
    `320px nav content overflowed its inner row: ${JSON.stringify(mobileNavGeometry)}`,
  );
  await page.setViewportSize({ width: 1280, height: 720 });

  const copy = await page.evaluate(() => {
    const el = document.getElementById('mmr-copy-bootstrap');
    return el ? JSON.parse(el.textContent) : {};
  });

  rotationTrackCount = 55;
  const clockAnchorPoll = statusResponses.length;
  await page.evaluate(() => {
    window.__playerSmokeAccelerateStatusPolls = false;
    window.__playerSmokeWallClockOffsetMs = 5 * 60 * 1000;
    window.__playerSmokeMonotonicOffsetMs = 0;
    window.__playerSmokeDocumentHidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await waitForRouteCount(
    () => statusResponses.length,
    clockAnchorPoll + 1,
    5000,
    'clock-skew anchor poll did not reach /public-status',
  );
  await page.waitForFunction(
    () => document.getElementById('stat-tracks')?.textContent === '55',
    null,
    { timeout: 5000, polling: 20 },
  );
  await page.waitForFunction(
    () => document.getElementById('np-time-cur')?.textContent !== '—' &&
      document.getElementById('stat-airtime')?.textContent === '0h 59m' &&
      document.getElementById('casa-event')?.textContent.includes('12 min fa'),
    null,
    { timeout: 5000, polling: 20 },
  ).catch(() => assert(false, 'server/browser wall-clock skew corrupted the initial status clocks'));
  const initialClockState = await page.evaluate(() => ({
    progress: document.getElementById('np-time-cur')?.textContent || '',
    airtime: document.getElementById('stat-airtime')?.textContent || '',
    event: document.getElementById('casa-event')?.textContent || '',
  }));
  const initialProgressSec = parseTimecode(initialClockState.progress);
  assert(
    initialProgressSec !== null && initialProgressSec >= 10 && initialProgressSec <= 13,
    `server/browser wall-clock skew corrupted progress: ${JSON.stringify(initialClockState)}`,
  );

  conditionalStatusResponses = true;
  const firstNotModifiedPoll = statusResponses.length;
  await page.evaluate(() => {
    window.__playerSmokeWallClockOffsetMs = -5 * 60 * 1000;
    window.__playerSmokeMonotonicOffsetMs = 61 * 1000;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await waitForRouteCount(
    () => statusResponses.length,
    firstNotModifiedPoll + 1,
    5000,
    'conditional clock poll did not reach /public-status',
  );
  const firstNotModified = statusResponses[firstNotModifiedPoll];
  assert(firstNotModified.status === 304, `unchanged status did not return 304: ${JSON.stringify({ firstNotModified, pageErrors })}`);
  assert(firstNotModified.requestEtag, 'conditional status poll omitted If-None-Match');
  await page.waitForFunction(
    (minutesAgo) => {
      const rows = Array.from(document.querySelectorAll('#casa-moments-rows .row'));
      return document.getElementById('stat-airtime')?.textContent === '1h 0m' &&
        document.getElementById('casa-event')?.textContent.includes('12 min fa') &&
        rows.some((row) => row.textContent.includes(`Fifty-nine minute ritual · ${minutesAgo}`));
    },
    copy.casa_moment_minutes_ago.replace('{m}', '59'),
    { timeout: 5000, polling: 20 },
  ).catch(() => assert(false, 'bodyless 304 must advance uptime and preserve rounded Casa ages'));
  const advancedProgress = parseTimecode(await page.locator('#np-time-cur').textContent());
  assert(
    advancedProgress !== null && advancedProgress >= 71 && advancedProgress <= 74,
    `bodyless 304 did not advance progress monotonically: ${advancedProgress}`,
  );

  await page.evaluate(() => {
    window.__playerSmokeCasaMutationCount = 0;
    window.__playerSmokeCasaObserver = new MutationObserver((records) => {
      window.__playerSmokeCasaMutationCount += records.length;
    });
    window.__playerSmokeCasaObserver.observe(document.getElementById('casa-card'), {
      attributes: true,
      characterData: true,
      childList: true,
      subtree: true,
    });
  });
  const sameMinutePoll = statusResponses.length;
  await setDocumentVisibility(false);
  await waitForRouteCount(
    () => statusResponses.length,
    sameMinutePoll + 1,
    5000,
    'same-minute conditional poll did not reach /public-status',
  );
  assert(statusResponses[sameMinutePoll].status === 304, 'same-minute status poll did not return 304');
  await page.waitForTimeout(100);
  assert(
    await page.evaluate(() => window.__playerSmokeCasaMutationCount) === 0,
    'same-minute 304 rewrote the Casa live region',
  );

  const ageResetPoll = statusResponses.length;
  homeEventAge = 1;
  await setDocumentVisibility(false);
  await waitForRouteCount(
    () => statusResponses.length,
    ageResetPoll + 1,
    5000,
    'visible event age reset did not reach /public-status',
  );
  assert(statusResponses[ageResetPoll].status === 200, 'visible event age reset returned a stale validator');
  await page.waitForFunction(
    () => document.getElementById('casa-event')?.textContent.endsWith(' 1 min fa'),
    null,
    { timeout: 5000, polling: 20 },
  );

  homeEventAge = 12;
  conditionalStatusResponses = false;
  const clockResetPoll = statusResponses.length;
  await page.evaluate(() => {
    window.__playerSmokeCasaObserver.disconnect();
    window.__playerSmokeWallClockOffsetMs = 0;
    window.__playerSmokeMonotonicOffsetMs = 0;
    window.__playerSmokeAccelerateStatusPolls = true;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await waitForRouteCount(
    () => statusResponses.length,
    clockResetPoll + 1,
    5000,
    'status polling did not resume after the clock-skew scenario',
  );

  async function waitForReceiptText(expected, timeout = 3000) {
    await page.waitForFunction(
      (text) => {
        const receipt = document.getElementById('request-sent');
        return receipt && receipt.offsetParent !== null && receipt.textContent.trim() === text;
      },
      expected,
      { timeout, polling: 20 },
    );
  }

  async function receiptUiState() {
    return page.evaluate((storageKey) => {
      const form = document.getElementById('request-form');
      const name = document.getElementById('req-name');
      const message = document.getElementById('req-msg');
      const receipt = document.getElementById('request-sent');
      const submit = form && form.querySelector('button[type="submit"]');
      return {
        name: name ? name.value : '',
        message: message ? message.value : '',
        messageVisible: Boolean(message && message.offsetParent !== null),
        receipt: receipt ? receipt.textContent.trim() : '',
        receiptVisible: Boolean(receipt && receipt.offsetParent !== null),
        submitDisabled: Boolean(submit && submit.disabled),
        submitting: form ? form.dataset.submitting || '' : '',
        stored: sessionStorage.getItem(storageKey),
      };
    }, songReceiptStorageKey);
  }

  async function startTrackedSong(scenario, message, name = 'Anna', expectedReceipt = copy.form_song_searching) {
    requestScenario = scenario;
    await page.evaluate((storageKey) => sessionStorage.removeItem(storageKey), songReceiptStorageKey);
    await loadFreshPage();
    const pollsBefore = receiptPolls.length;
    await page.locator('#req-name').fill(name);
    await page.locator('#req-msg').fill(message);
    await page.locator('#request-form button[type="submit"]').click();
    await waitForReceiptText(expectedReceipt);
    return { pollsBefore, message, name };
  }

  async function exerciseSongReceiptScenarios() {
    let stage = 'reload terminal outcomes';

    async function exerciseReloadedReceipt({ scenario, token, terminalBody, expectedText, label }) {
      stage = `${label} receipt reload`;
      let reloaded = false;
      const terminalStep = { hold: true, body: terminalBody };
      setReceiptPlan(token, {
        next: () => (reloaded ? terminalStep : { body: searchingReceipt() }),
      });
      const started = await startTrackedSong(scenario, `Smoke ${label} request`);
      await waitForRouteCount(
        () => receiptPolls.length,
        started.pollsBefore + 1,
        2000,
        `${label} searching receipt was never polled before reload`,
      );
      await reloadPage();
      await waitForReceiptText(copy.form_song_searching);
      const restored = await receiptUiState();
      assert(restored.message === started.message, `${label} searching receipt lost its message across reload`);
      assert(restored.submitDisabled, `${label} searching receipt enabled duplicate submission after reload`);
      assert(
        restored.stored && JSON.parse(restored.stored).public_token === token,
        `${label} receipt token did not survive reload`,
      );

      reloaded = true;
      const pollsAfterReload = receiptPolls.length;
      await waitForRouteCount(
        () => receiptPolls.length,
        pollsAfterReload + 1,
        2000,
        `${label} receipt did not resume polling after reload`,
      );
      assert(typeof terminalStep.release === 'function', `${label} terminal poll was not held`);
      terminalStep.release();
      await waitForReceiptText(expectedText);
      const terminal = await receiptUiState();
      assert(terminal.stored === null, `${label} terminal receipt remained in session storage`);
    }

    async function exerciseRetryableTerminalReceipt({ scenario, token, terminalBody, expectedText, label }) {
      stage = `${label} retryable terminal receipt`;
      await page.emulateMedia({ reducedMotion: 'reduce' });
      const terminalStep = { hold: true, body: terminalBody };
      setReceiptPlan(token, { steps: [{ body: searchingReceipt() }, terminalStep] });
      const started = await startTrackedSong(scenario, `Smoke ${label} retry`, 'Lucia');
      await waitForRouteCount(
        () => receiptPolls.filter((poll) => poll.token === token).length,
        2,
        2000,
        `${label} terminal receipt was never polled`,
      );
      assert(typeof terminalStep.release === 'function', `${label} terminal receipt was not held`);
      terminalStep.release();
      await waitForReceiptText(expectedText);

      const terminal = await receiptUiState();
      assert(terminal.receipt === expectedText, `${label} did not use localized terminal copy`);
      assert(terminal.name === started.name, `${label} did not restore the original name`);
      assert(terminal.message === started.message, `${label} did not restore the original message`);
      assert(terminal.messageVisible, `${label} left the retry input hidden`);
      assert(!terminal.submitDisabled && !terminal.submitting, `${label} did not enable retry submit`);
      assert(terminal.stored === null, `${label} retained a terminal tracking token`);

      const pollsAtTerminal = receiptPolls.filter((poll) => poll.token === token).length;
      await page.waitForTimeout(120);
      assert(
        receiptPolls.filter((poll) => poll.token === token).length === pollsAtTerminal,
        `${label} continued polling after its terminal receipt`,
      );
    }

    async function exerciseTerminalAnimationRace({ scenario, token, deferFrame }) {
      stage = `${scenario} animation race`;
      const terminalStep = { hold: true, body: matchedReceipt('Franco Battiato – Centro di gravità permanente') };
      setReceiptPlan(token, { steps: [terminalStep] });
      requestScenario = scenario;
      await page.evaluate((storageKey) => sessionStorage.removeItem(storageKey), songReceiptStorageKey);
      await page.emulateMedia({ reducedMotion: 'no-preference' });
      await loadFreshPage();
      assert(
        !(await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches)),
        `${scenario} could not enable the animated receipt path`,
      );
      await page.addStyleTag({
        content: '.mmr-dedica-form.is-sending { animation-play-state: paused !important; }',
      });
      const pollsBefore = receiptPolls.length;
      const postsBefore = requestPosts.length;
      await page.locator('#req-msg').fill(`Smoke ${scenario}`);
      await page.locator('#request-form button[type="submit"]').click();
      await waitForRouteCount(
        () => requestPosts.length,
        postsBefore + 1,
        2000,
        `${scenario} POST was never requested`,
      );

      stage = `${scenario} animation start`;
      try {
        await page.waitForFunction(
          () => document.getElementById('request-form').classList.contains('is-sending'),
          null,
          { timeout: 2000 },
        );
      } catch (error) {
        const formState = await page.evaluate(() => {
          const form = document.getElementById('request-form');
          const receipt = document.getElementById('request-sent');
          return {
            className: form ? form.className : '',
            submitting: form ? form.dataset.submitting || '' : '',
            receipt: receipt ? receipt.textContent.trim() : '',
          };
        });
        throw new Error(`${error.message}; form=${JSON.stringify(formState)}`);
      }
      await page.evaluate(() => { window.__playerSmokeHoldRequestFrames = true; });
      await waitForRouteCount(
        () => receiptPolls.length,
        pollsBefore + 1,
        2000,
        `${scenario} terminal poll was never requested`,
      );

      if (deferFrame) {
        await page.locator('#request-form').evaluate((form) => {
          form.dispatchEvent(new AnimationEvent('animationend', { animationName: 'tt-card-lift', bubbles: true }));
        });
        stage = `${scenario} deferred searching frame`;
        await page.waitForFunction(
          () => window.__playerSmokeHeldRequestFrameCount() === 1,
          null,
          { timeout: 2000, polling: 20 },
        );
      }

      terminalStep.release();
      stage = `${scenario} terminal completion`;
      await page.waitForFunction(
        (storageKey) => sessionStorage.getItem(storageKey) === null,
        songReceiptStorageKey,
        { timeout: 2000, polling: 20 },
      );

      if (!deferFrame) {
        stage = `${scenario} terminal frame`;
        await page.waitForFunction(
          () => window.__playerSmokeHeldRequestFrameCount() === 1,
          null,
          { timeout: 2000, polling: 20 },
        );
        await page.locator('#request-form').evaluate((form) => {
          form.dispatchEvent(new AnimationEvent('animationend', { animationName: 'tt-card-lift', bubbles: true }));
        });
        assert(
          await page.evaluate(() => window.__playerSmokeHeldRequestFrameCount()) === 1,
          'late lift callback queued a stale searching frame',
        );
      } else {
        stage = `${scenario} terminal frame after stale frame`;
        await page.waitForFunction(
          () => window.__playerSmokeHeldRequestFrameCount() === 2,
          null,
          { timeout: 2000, polling: 20 },
        );
      }

      await page.evaluate(() => window.__playerSmokeFlushRequestFrames());
      const expected = copy.form_song_matched.replace(
        '{track}',
        'Franco Battiato – Centro di gravità permanente',
      );
      await waitForReceiptText(expected);
      await page.waitForTimeout(80);
      assert((await receiptUiState()).receipt === expected, `${scenario} stale animation overwrote terminal outcome`);
      await page.evaluate(() => { window.__playerSmokeHoldRequestFrames = false; });
    }

    try {
      const matchedTrack = 'Mina – Città vuota';
      await exerciseReloadedReceipt({
        scenario: 'song_reload_matched',
        token: receiptTokens.reloadMatched,
        terminalBody: matchedReceipt(matchedTrack),
        expectedText: copy.form_song_matched.replace('{track}', matchedTrack),
        label: 'matched',
      });
      await exerciseReloadedReceipt({
        scenario: 'song_reload_not_matched',
        token: receiptTokens.reloadNotMatched,
        terminalBody: notMatchedReceipt(),
        expectedText: copy.form_song_no_verified_match,
        label: 'not-matched',
      });

      for (const expiryStatus of [404, 410]) {
        stage = `${expiryStatus} expired receipt`;
        const token = expiryStatus === 404 ? receiptTokens.expired404 : receiptTokens.expired410;
        const scenario = expiryStatus === 404 ? 'song_expired_404' : 'song_expired_410';
        const expiryStep = { hold: true, status: expiryStatus };
        setReceiptPlan(token, { steps: [expiryStep] });
        const started = await startTrackedSong(scenario, `Smoke expiry ${expiryStatus}`, 'Lucia');
        await waitForRouteCount(
          () => receiptPolls.length,
          started.pollsBefore + 1,
          2000,
          `${expiryStatus} expiry was never polled`,
        );
        expiryStep.release();
        // A pruned record is gone; only the client deadline can claim the hosts
        // still hold the message. The two branches carry different copy.
        await waitForReceiptText(copy.form_song_tracking_lost);
        const expired = await receiptUiState();
        assert(expired.name === started.name, `${expiryStatus} expiry did not restore the original name`);
        assert(expired.message === started.message, `${expiryStatus} expiry did not restore the original input`);
        assert(expired.messageVisible, `${expiryStatus} expiry left the retry input hidden`);
        assert(!expired.submitDisabled && !expired.submitting, `${expiryStatus} expiry did not enable retry submit`);
        assert(expired.stored === null, `${expiryStatus} expiry retained a dead tracking token`);
      }

      stage = 'transient receipt retry';
      const transientRetry = { hold: true, body: matchedReceipt('Lucio Dalla – Anna e Marco') };
      setReceiptPlan(receiptTokens.transient, {
        steps: [{ abort: true }, transientRetry],
      });
      const transientStart = await startTrackedSong('song_transient', 'Smoke transient retry');
      // The retry after a transport failure backs off to 6s, and the init
      // script only compresses the 3s cadence, so this wait is real time.
      await waitForRouteCount(
        () => receiptPolls.length,
        transientStart.pollsBefore + 2,
        9000,
        'transient receipt failure did not retry',
      );
      const retrying = await receiptUiState();
      assert(retrying.receipt === copy.form_song_searching, 'transient poll failure replaced the searching receipt');
      assert(retrying.stored !== null, 'transient poll failure erased the resumable receipt');
      transientRetry.release();
      await waitForReceiptText(copy.form_song_matched.replace('{track}', 'Lucio Dalla – Anna e Marco'));

      stage = 'immediate terminal POST';
      const immediatePollCount = receiptPolls.length;
      await startTrackedSong(
        'song_immediate_terminal',
        'Smoke immediate terminal',
        'Anna',
        copy.form_song_no_verified_match,
      );
      await page.waitForTimeout(120);
      assert(receiptPolls.length === immediatePollCount, 'immediate terminal POST scheduled a receipt poll');
      const immediate = await receiptUiState();
      assert(immediate.stored === null, 'immediate terminal POST stored a tracking token');
      assert(!immediate.submitDisabled, 'immediate terminal POST left retry submit disabled');

      await exerciseRetryableTerminalReceipt({
        scenario: 'song_not_playable',
        token: receiptTokens.notPlayable,
        terminalBody: failedReceipt('not_matched', 'not_playable'),
        expectedText: copy.form_song_not_playable,
        label: 'not-playable',
      });
      await exerciseRetryableTerminalReceipt({
        scenario: 'song_temporarily_unavailable',
        token: receiptTokens.temporarilyUnavailable,
        terminalBody: failedReceipt('failed', 'temporarily_unavailable'),
        expectedText: copy.form_song_temporarily_unavailable,
        label: 'temporarily-unavailable',
      });

      await exerciseTerminalAnimationRace({
        scenario: 'song_stale_frame',
        token: receiptTokens.staleFrame,
        deferFrame: true,
      });
      await exerciseTerminalAnimationRace({
        scenario: 'song_late_lift',
        token: receiptTokens.lateLift,
        deferFrame: false,
      });
      // A stored receipt older than the tracking deadline must stop the loop on
      // sight — before any request goes out — and hand the form back. The
      // source-level guard in tests/web/ can only see that the constants exist;
      // this is what proves the deadline is enforced and that an expired
      // receipt costs the station zero further polls.
      stage = 'tracking deadline on resume';
      setReceiptPlan(receiptTokens.trackingDeadline, { steps: [{ body: searchingReceipt() }] });
      await page.evaluate(
        ([storageKey, token]) => sessionStorage.setItem(storageKey, JSON.stringify({
          public_token: token,
          name: 'Anna',
          message: 'Smoke tracking deadline',
          started_at: Date.now() - 700000,
        })),
        [songReceiptStorageKey, receiptTokens.trackingDeadline],
      );
      const deadlinePollsBefore = receiptPolls.length;
      await loadFreshPage();
      await waitForReceiptText(copy.form_song_tracking_expired);
      const deadline = await receiptUiState();
      assert(deadline.message === 'Smoke tracking deadline', 'tracking deadline lost the listener input');
      assert(deadline.messageVisible, 'tracking deadline left the retry input hidden');
      assert(
        !deadline.submitDisabled && !deadline.submitting,
        'tracking deadline left the request form locked',
      );
      assert(deadline.stored === null, 'tracking deadline retained a dead tracking token');
      await page.waitForTimeout(200);
      assert(
        receiptPolls.length === deadlinePollsBefore,
        'an already-expired receipt still polled the station',
      );

      stage = 'receipt scenario reset';
      await page.evaluate((storageKey) => sessionStorage.removeItem(storageKey), songReceiptStorageKey);
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await loadFreshPage();
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      throw new Error(`player-smoke: ${stage}: ${detail}`);
    }
  }

  async function waitForStatusRender(predicate, argument, message) {
    const before = statusPolls.length;
    await waitForRouteCount(
      () => statusPolls.length,
      before + 1,
      10000,
      `${message} (the page never refetched)`,
    );
    await page.waitForFunction(predicate, argument, { timeout: 5000, polling: 50 })
      .catch(() => assert(false, message));
  }

  musicAttribution = { provider: 'incompetech', title: 'Fixture song', artist: 'Fixture artist',
    license_id: 'CC BY 4.0', license_url: 'https://creativecommons.org/licenses/by/4.0/',
    source_url: 'https://incompetech.com/music/royalty-free/index.html' };
  await waitForStatusRender(() => !document.getElementById('music-credits-inline').hidden, null,
    'attributed music lost its inline credits');
  await page.locator('#music-credits-inline').click();
  await page.waitForFunction(() => document.getElementById('music-credits-dialog').open, null, { timeout: 5000 });
  musicAttribution = null;
  await waitForStatusRender(() => document.getElementById('music-credits-inline').hidden, null,
    'unattributed music kept an inline credits link');
  assert(!await page.locator('#music-credits-current').textContent().then((text) => text.includes('CC BY 4.0')),
    'current credits retained the previous track attribution');
  await page.locator('#music-credits-close').click();
  await page.waitForFunction(() => document.activeElement === document.getElementById('music-credits-footer'), null, { timeout: 5000 });
  musicAttribution = {};
  await waitForStatusRender(() => document.getElementById('music-credits-inline').hidden, null,
    'empty attribution displayed inline credits');
  musicAttribution = null;

  const emptyAdReceipt = await page.evaluate(() => {
    const details = document.getElementById('ad-session-receipt');
    return {
      hidden: details?.hidden,
      summary: document.getElementById('ad-session-summary')?.textContent || '',
      announcement: document.getElementById('ad-session-announcement')?.textContent || '',
      rows: document.querySelectorAll('#ad-session-brands li').length,
    };
  });
  assert(emptyAdReceipt.hidden, 'empty runtime ad receipt was visible');
  assert(emptyAdReceipt.summary === '' && emptyAdReceipt.rows === 0, 'empty runtime ad receipt kept stale content');
  assert(emptyAdReceipt.announcement === '', 'empty runtime ad announcement kept stale content');

  adExperimentScenario = 'one';
  await waitForStatusRender(
    (expected) => {
      const details = document.getElementById('ad-session-receipt');
      return details && !details.hidden &&
        document.getElementById('ad-session-summary')?.textContent === expected &&
        document.getElementById('ad-session-announcement')?.textContent === expected;
    },
    copy.ad_session_summary_one,
    'first completed ad receipt did not reveal with singular copy',
  );
  const singularAdReceipt = await page.evaluate(() => ({
    open: document.getElementById('ad-session-receipt')?.open,
    announcement: document.getElementById('ad-session-announcement')?.textContent || '',
    rows: Array.from(document.querySelectorAll('#ad-session-brands li')).map((row) => ({
      brand: row.querySelector('.mmr-ad-session-brand')?.textContent,
      airings: row.querySelector('.mmr-ad-session-count')?.textContent,
    })),
  }));
  assert(!singularAdReceipt.open, 'first completed ad receipt expanded itself');
  assert(singularAdReceipt.announcement === copy.ad_session_summary_one, 'first completed ad receipt was not announced');
  assert(
    singularAdReceipt.rows.length === 1 &&
      singularAdReceipt.rows[0].brand === 'Prezzoforte' &&
      singularAdReceipt.rows[0].airings === copy.ad_session_airings_one,
    `singular ad receipt rendered the wrong row: ${JSON.stringify(singularAdReceipt.rows)}`,
  );

  await page.locator('#ad-session-summary').click();
  assert(await page.locator('#ad-session-receipt').getAttribute('open') !== null, 'ad receipt did not expand');

  // Change the rotation count to prove this poll reached listener.js without rewriting the receipt.
  rotationTrackCount = 26;
  await waitForStatusRender(
    (expected) => {
      const details = document.getElementById('ad-session-receipt');
      const rows = Array.from(document.querySelectorAll('#ad-session-brands li')).map((row) => ({
        brand: row.querySelector('.mmr-ad-session-brand')?.textContent,
        airings: row.querySelector('.mmr-ad-session-count')?.textContent,
      }));
      return document.getElementById('stat-tracks')?.textContent === expected.rotation &&
        details?.open &&
        document.getElementById('ad-session-summary')?.textContent === expected.summary &&
        document.getElementById('ad-session-announcement')?.textContent === expected.announcement &&
        rows.length === 1 &&
        rows[0].brand === 'Prezzoforte' &&
        rows[0].airings === expected.airings;
    },
    {
      rotation: '26',
      summary: copy.ad_session_summary_one,
      announcement: copy.ad_session_summary_one,
      airings: copy.ad_session_airings_one,
    },
    'unchanged status refresh collapsed or rewrote the expanded ad receipt',
  );

  adExperimentScenario = 'many';
  const manySummary = copy.ad_session_summary.replace('{n}', '3');
  await waitForStatusRender(
    (expected) => document.getElementById('ad-session-summary')?.textContent === expected &&
      document.getElementById('ad-session-announcement')?.textContent === expected,
    manySummary,
    'updated ad receipt did not use plural copy',
  );
  const manyAdReceipt = await page.evaluate(() => ({
    open: document.getElementById('ad-session-receipt')?.open,
    announcement: document.getElementById('ad-session-announcement')?.textContent || '',
    rows: Array.from(document.querySelectorAll('#ad-session-brands li')).map((row) => ({
      brand: row.querySelector('.mmr-ad-session-brand')?.textContent,
      airings: row.querySelector('.mmr-ad-session-count')?.textContent,
    })),
    injectedImageCount: document.querySelectorAll('#ad-session-brands img').length,
    xssMarker: window.__adRosterXss || 0,
  }));
  assert(manyAdReceipt.open, 'status refresh collapsed the expanded ad receipt');
  assert(manyAdReceipt.announcement === manySummary, 'updated ad receipt was not announced with plural copy');
  assert(manyAdReceipt.rows.length === 2, `plural ad receipt rendered the wrong rows: ${JSON.stringify(manyAdReceipt.rows)}`);
  assert(manyAdReceipt.rows[0].brand === hostileBrand, 'wire brand text was changed or dropped');
  assert(
    manyAdReceipt.rows[0].airings === copy.ad_session_airings.replace('{n}', '2'),
    'plural completed-airing copy was wrong',
  );
  assert(manyAdReceipt.rows[1].airings === copy.ad_session_airings_one, 'singular row copy regressed inside plural receipt');
  assert(manyAdReceipt.injectedImageCount === 0 && manyAdReceipt.xssMarker === 0, 'wire brand text executed as markup');

  nowStreamingScenario = 'ad-roster';
  await waitForStatusRender(
    (expected) => document.getElementById('np-track')?.textContent === expected,
    'Prezzoforte · TeleCuore',
    'live ad roster did not replace generic sponsored copy',
  );
  const rosterSurfaces = await page.evaluate(() => ({
    title: document.getElementById('np-track')?.textContent,
    secondary: document.getElementById('np-artist')?.textContent,
    mediaTitle: navigator.mediaSession?.metadata?.title || '',
    mediaArtist: navigator.mediaSession?.metadata?.artist || '',
  }));
  assert(rosterSurfaces.title === 'Prezzoforte · TeleCuore', 'visible live ad roster lost source order');
  assert(rosterSurfaces.secondary === copy.np_ad_break, 'visible live ad roster used the wrong secondary copy');
  assert(rosterSurfaces.mediaTitle === rosterSurfaces.title, 'Media Session ad roster did not match the visible roster');
  assert(rosterSurfaces.mediaArtist === rosterSurfaces.secondary, 'Media Session ad label did not match the visible roster');

  nowStreamingScenario = 'ad-generic';
  await waitForStatusRender(
    (expected) => document.getElementById('np-track')?.textContent === expected,
    copy.np_ad_message,
    'brandless ad did not retain generic sponsored copy',
  );
  const genericAdSurfaces = await page.evaluate(() => ({
    title: document.getElementById('np-track')?.textContent,
    secondary: document.getElementById('np-artist')?.textContent,
    mediaTitle: navigator.mediaSession?.metadata?.title || '',
    mediaArtist: navigator.mediaSession?.metadata?.artist || '',
  }));
  assert(genericAdSurfaces.secondary === copy.seg_ad, 'brandless ad used the wrong generic label');
  assert(genericAdSurfaces.mediaTitle === genericAdSurfaces.title, 'generic Media Session title did not match the visible title');
  assert(genericAdSurfaces.mediaArtist === genericAdSurfaces.secondary, 'generic Media Session label did not match the visible label');

  await page.evaluate(() => {
    window.__playerSmokeAccelerateStatusPolls = false;
    window.__playerSmokeDocumentHidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForTimeout(100);
  conditionalStatusResponses = true;
  adExperimentScenario = 'empty';
  rotationTrackCount = 28;
  const staleRaceStart = statusResponses.length;
  await page.evaluate(() => {
    let release;
    const gate = { claimed: false, seen: false };
    gate.promise = new Promise((resolve) => { release = resolve; });
    gate.release = release;
    window.__playerSmokeStatusJsonGate = gate;
    window.__playerSmokeDocumentHidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.waitForFunction(
    () => window.__playerSmokeStatusJsonGate?.seen,
    null,
    { timeout: 5000, polling: 20 },
  ).catch(() => assert(false, 'stale status race never held poll N after JSON parsing'));

  await setDocumentVisibility(false);
  await page.waitForFunction(
    () => {
      const details = document.getElementById('ad-session-receipt');
      return document.getElementById('stat-tracks')?.textContent === '28' &&
        details && details.hidden && !details.open &&
        document.getElementById('ad-session-summary')?.textContent === '' &&
        document.getElementById('ad-session-announcement')?.textContent === '' &&
        document.querySelectorAll('#ad-session-brands li').length === 0;
    },
    null,
    { timeout: 5000, polling: 50 },
  ).catch(() => assert(false, 'runtime reset did not hide, collapse, and clear the stale ad receipt'));
  await waitForRouteCount(
    () => statusResponses.length,
    staleRaceStart + 2,
    5000,
    'superseding status poll did not reach /public-status',
  );
  const [heldResponse, winningResponse] = statusResponses.slice(staleRaceStart, staleRaceStart + 2);
  assert(heldResponse.status === 200, `held changed status was not a 200: ${JSON.stringify(heldResponse)}`);
  assert(winningResponse.status === 200, `winning changed status was not a 200: ${JSON.stringify(winningResponse)}`);
  assert(
    winningResponse.requestEtag === heldResponse.requestEtag &&
      winningResponse.requestEtag !== heldResponse.responseEtag,
    `held response poisoned the conditional validator: ${JSON.stringify({ heldResponse, winningResponse })}`,
  );

  await page.evaluate(() => {
    window.__playerSmokeStatusJsonGate.release();
  });
  await page.waitForTimeout(100);
  const postRaceReceipt = await page.evaluate(() => {
    const details = document.getElementById('ad-session-receipt');
    return {
      rotation: document.getElementById('stat-tracks')?.textContent || '',
      hidden: details?.hidden,
      open: details?.open,
      summary: document.getElementById('ad-session-summary')?.textContent || '',
      announcement: document.getElementById('ad-session-announcement')?.textContent || '',
      rows: document.querySelectorAll('#ad-session-brands li').length,
    };
  });
  assert(
    postRaceReceipt.rotation === '28' && postRaceReceipt.hidden && !postRaceReceipt.open &&
      postRaceReceipt.summary === '' && postRaceReceipt.announcement === '' && postRaceReceipt.rows === 0,
    `stale status poll restored a cleared ad receipt: ${JSON.stringify(postRaceReceipt)}`,
  );
  assert(
    await page.locator('#ad-session-announcement').textContent() === '',
    'runtime reset did not clear the ad receipt announcement',
  );
  const postRaceConditionalPoll = statusResponses.length;
  await setDocumentVisibility(false);
  await waitForRouteCount(
    () => statusResponses.length,
    postRaceConditionalPoll + 1,
    5000,
    'post-race conditional poll did not reach /public-status',
  );
  assert(
    statusResponses[postRaceConditionalPoll].status === 304,
    `winning payload ETag was not committed after render: ${JSON.stringify(statusResponses[postRaceConditionalPoll])}`,
  );
  conditionalStatusResponses = false;
  await page.evaluate(() => {
    window.__playerSmokeStatusJsonGate = null;
    window.__playerSmokeAccelerateStatusPolls = true;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  nowStreamingScenario = 'music';

  async function casaState() {
    await page.waitForFunction(
      () => {
        const card = document.getElementById('casa-moments');
        return card && !card.hasAttribute('hidden') && document.querySelectorAll('#casa-moments-rows .row').length > 0;
      },
      null,
      { timeout: 5000 },
    );
    return page.evaluate(() => ({
      title: document.querySelector('.casa-moments-eyebrow')?.textContent.trim(),
      helper: document.querySelector('.casa-moments-helper')?.textContent.trim(),
      rows: Array.from(document.querySelectorAll('#casa-moments-rows .row')).map((row) => row.textContent.trim()),
      staleHidden: document.getElementById('casa-moments-stale')?.hasAttribute('hidden'),
    }));
  }

  const recentCasa = await casaState();
  assert(recentCasa.title === copy.casa_moments_title, 'Casa receipt title did not use active-language copy');
  assert(recentCasa.helper === copy.casa_moments_helper, 'Casa receipt helper did not explain the on-air-only record');
  assert(recentCasa.rows.length === 7, `Casa receipt exposed a non-on-air row: ${JSON.stringify(recentCasa.rows)}`);
  assert(!recentCasa.rows.some((row) => row.includes('Private dropped ritual')), 'Casa receipt exposed a dropped private row');
  assert(recentCasa.rows.some((row) => row.includes(copy.casa_moment_minutes_ago.replace('{m}', '1'))), 'Casa one-minute boundary was not humanized');
  assert(recentCasa.rows.some((row) => row.includes(copy.casa_moment_minutes_ago.replace('{m}', '59'))), 'Casa 59-minute boundary was not humanized');
  assert(recentCasa.rows.some((row) => row.includes(copy.casa_moment_hours_ago.replace('{h}', '1'))), 'Casa one-hour boundary was not humanized');
  assert(recentCasa.rows.some((row) => row.includes(copy.casa_moment_hours_ago.replace('{h}', '23'))), 'Casa 23-hour boundary was not humanized');
  assert(recentCasa.rows.filter((row) => row.includes(copy.casa_moment_yesterday)).length === 2, 'Casa yesterday boundaries were not humanized');
  assert(recentCasa.rows.some((row) => row.includes(copy.casa_moment_days_ago.replace('{d}', '2'))), 'Casa whole-day boundary was not humanized');
  assert(recentCasa.staleHidden, 'Casa stale note appeared despite a newer receipt');

  casaScenario = 'stale';
  await loadFreshPage();
  const staleCasa = await casaState();
  assert(!staleCasa.staleHidden, 'Casa stale note did not appear after a day without an on-air receipt');
  assert(staleCasa.rows.some((row) => row.includes(copy.casa_moment_age_unknown)), 'Casa missing age made a false recent claim');
  assert(
    await page.locator('#casa-moments-stale').textContent() === copy.casa_moment_stale,
    'Casa stale note did not use active-language copy',
  );

  casaScenario = 'airing';
  await loadFreshPage();
  const airingCasa = await casaState();
  assert(airingCasa.rows.length === 1 && airingCasa.rows[0].includes(copy.casa_moment_airing), 'Casa on-air receipt did not render');
  assert(airingCasa.staleHidden, 'Casa stale note remained while a receipt was on air');

  casaScenario = 'recent';
  await loadFreshPage();
  const playCount = () => streamRequests.length;
  const initialPlayCount = playCount();
  await page.locator('#req-name').click();
  await page.waitForTimeout(100);
  assert(playCount() === initialPlayCount, 'focusing the dedication form started audio');

  const initialPostCount = requestPosts.length;
  await page.locator('#request-form button[type="submit"]').click();
  await page.waitForFunction(
    (expected) => {
      const el = document.getElementById('request-sent');
      return el && el.dataset.validation === 'empty' && el.offsetParent !== null && el.textContent.trim() === expected;
    },
    copy.form_message_required,
    { timeout: 2000 },
  );
  assert(await page.locator('#request-form').isVisible(), 'empty validation hid the form instead of offering a way out');
  assert(requestPosts.length === initialPostCount, 'empty dedication reached the request API');
  assert(playCount() === initialPlayCount, 'empty dedication submit started audio');

  async function submitScenario(scenario, expectedText, { verifyReset = false } = {}) {
    requestScenario = scenario;
    await loadFreshPage();
    const postsBefore = requestPosts.length;
    const streamsBefore = playCount();
    const message = `Smoke request ${scenario}`;
    await page.locator('#req-msg').fill(message);
    await page.locator('#request-form button[type="submit"]').click();
    await page.waitForFunction(
      (expected) => {
        const el = document.getElementById('request-sent');
        return el && el.offsetParent !== null && el.textContent.trim() === expected;
      },
      expectedText,
      { timeout: 3000 },
    );
    assert(await page.locator('#request-form').isVisible(), `${scenario} receipt hid its form ancestor`);
    assert(requestPosts.length === postsBefore + 1, `${scenario} was not submitted exactly once`);
    assert(requestPosts.at(-1).body.message === message, `${scenario} payload changed`);
    assert(playCount() === streamsBefore, `${scenario} submission started audio`);
    if (!scenario.startsWith('success_')) {
      assert(await page.locator('#req-msg').inputValue() === message, `${scenario} erased the retry message`);
    }
    if (verifyReset) {
      await page.waitForFunction(
        () => {
          const receipt = document.getElementById('request-sent');
          const messageInput = document.getElementById('req-msg');
          return receipt && receipt.offsetParent === null && messageInput && messageInput.offsetParent !== null;
        },
        null,
        { timeout: 7000 },
      );
      assert(await page.locator('#req-msg').inputValue() === message, `${scenario} reset erased the retry message`);
    }
  }

  // Exercise the default animated receipt path first. The reduced-motion path
  // is a separate branch and cannot stand in for the behavior most listeners run.
  await submitScenario('success_shoutout', copy.form_success_shoutout);
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await submitScenario('success_song', copy.form_success_song);
  await submitScenario('rate_limited', copy.form_rate_limited.replace('{s}', '12'));
  await submitScenario('queue_full', copy.form_queue_full);
  await submitScenario('declined', copy.form_declined);
  await submitScenario('network', copy.form_network_error, { verifyReset: true });

  await exerciseSongReceiptScenarios();

  // A second click while play() is pending cancels the one in-flight request;
  // it must not create a duplicate request or leave an active playback intent.
  streamScenario = 'delayed';
  const pendingStartCount = playCount();
  await page.locator('#nav-cta').click();
  await waitForRouteCount(
    playCount,
    pendingStartCount + 1,
    2000,
    'pending play did not create its first stream request',
  );
  assert(await page.locator('#nav-cta').getAttribute('aria-pressed') === 'true', 'pending play was not exposed');
  await page.locator('#nav-cta').click();
  await page.waitForTimeout(450);
  assert(playCount() === pendingStartCount + 1, 'rapid play toggle created duplicate stream requests');
  assert(await page.locator('#nav-cta').getAttribute('aria-pressed') === 'false', 'pending play was not cancellable');

  streamScenario = 'artwork';
  const startedAt = Date.now();
  const requestCountBeforePlay = playCount();
  await page.locator('#nav-cta').click();
  await page.waitForFunction(
    () => document.getElementById('nav-cta').getAttribute('aria-pressed') === 'true',
    null,
    { timeout: 2000 },
  );
  await waitForRouteCount(
    playCount,
    requestCountBeforePlay + 1,
    2000,
    'play affordance did not request the public MP3 stream',
  );
  assert(playCount() === requestCountBeforePlay + 1, 'play affordance did not request the public MP3 stream');
  const streamIntentMs = streamRequests.at(-1).at - startedAt;
  assert(streamIntentMs < 2000, `stream request intent took ${streamIntentMs}ms (limit: <2000ms)`);
  assert(streamRequests.at(-1).url.endsWith('/stream'), 'play affordance used the wrong stream URL');
  await page.waitForFunction(
    () => document.getElementById('radio-audio').paused === false,
    null,
    { timeout: 6000 },
  );
  assert(
    await page.locator('#radio-audio').evaluate((el) => el.paused === false),
    'play click left the audio element paused',
  );

  const firstCover = baseUrl + '/static/favicon.svg?record=1';
  const nextCover = baseUrl + '/static/icon-512.svg?record=2';
  const stationCover = baseUrl + '/static/icon-192.svg';
  const missingCover = baseUrl + '/missing-artwork.jpg';
  await page.route(missingCover, route => route.fulfill({ status: 404, body: '' }));
  let previousTime = await page.locator('#radio-audio').evaluate(el => el.currentTime);
  for (const [type, label, albumArt, expected] of [
    ['music', 'First record', firstCover, firstCover],
    ['banter', 'Host break', firstCover, stationCover],
    ['music', 'Next record', nextCover, nextCover],
    ['music', 'Unknown sleeve', missingCover, stationCover],
    ['music', 'No sleeve', '', stationCover],
  ]) {
    artworkSegment = { type, label, metadata: { album_art: albumArt } };
    await setDocumentVisibility(false);
    await page.waitForFunction(({ label, expected, stationCover, previousTime }) => {
      const artworkImage = document.getElementById('np-cover');
      const audio = document.getElementById('radio-audio');
      const fallback = getComputedStyle(artworkImage.parentElement).backgroundImage;
      const visible = artworkImage.hidden ? null : artworkImage.currentSrc;
      const usesStationBackground = artworkImage.hidden && fallback.includes(stationCover);
      const lockScreen = navigator.mediaSession?.metadata?.artwork[0]?.src;
      return document.getElementById('np-track').textContent.includes(label)
        && artworkImage.complete
        && (expected === stationCover
          ? visible === stationCover || usesStationBackground
          : visible === expected && fallback === 'none')
        && lockScreen === (expected === stationCover ? new URL('icon-512.svg', stationCover).href : expected)
        && !audio.paused && audio.currentTime > previousTime;
    }, { label, expected, stationCover, previousTime }, { timeout: 5000 });
    previousTime = await page.locator('#radio-audio').evaluate(el => el.currentTime);
    assert(playCount() === requestCountBeforePlay + 1, 'artwork change reconnected the stream');
  }
  artworkSegment = null;
  streamScenario = 'audio';

  const activeControls = await page.evaluate(() => ({
    nav: {
      pressed: document.getElementById('nav-cta').getAttribute('aria-pressed'),
      label: document.getElementById('nav-cta').getAttribute('aria-label'),
      text: document.getElementById('nav-cta').textContent.trim(),
    },
    compact: {
      pressed: document.getElementById('np-play').getAttribute('aria-pressed'),
      label: document.getElementById('np-play').getAttribute('aria-label'),
    },
    hero: {
      pressed: document.getElementById('hero-play').getAttribute('aria-pressed'),
      label: document.getElementById('hero-play').getAttribute('aria-label'),
      text: document.getElementById('hero-play').textContent.trim(),
    },
  }));
  for (const [name, control] of Object.entries(activeControls)) {
    assert(control.pressed === 'true', `${name} control did not expose pressed=true for active intent`);
    assert(control.label === copy.listen_pause_aria, `${name} control did not announce the pause action`);
  }
  assert(activeControls.nav.text.includes(copy.listen_pause), 'nav control did not show a visible pause action');
  assert(activeControls.hero.text === copy.listen_pause, 'hero control did not show a visible pause action');

  // A device/browser pause must clear listener intent, so one tap means play
  // again rather than an invisible second pause. The finite fixture is removed
  // after the synthetic pause so the resumed live-stream request is observable.
  const externalPauseStartCount = playCount();
  await page.locator('#radio-audio').evaluate((el) => {
    if (el.ended || el.error) throw new Error('external-pause fixture was not actively playable');
    el.dispatchEvent(new Event('pause'));
    el.pause();
    el.removeAttribute('src');
    el.load();
  });
  await page.waitForFunction(
    () => ['nav-cta', 'np-play', 'hero-play'].every(
      (id) => document.getElementById(id).getAttribute('aria-pressed') === 'false',
    ),
    null,
    { timeout: 2000 },
  );
  const externallyPausedControls = await page.evaluate(() => ['nav-cta', 'np-play', 'hero-play'].map((id) => ({
    id,
    pressed: document.getElementById(id).getAttribute('aria-pressed'),
    label: document.getElementById(id).getAttribute('aria-label'),
    text: document.getElementById(id).textContent.trim(),
  })));
  externallyPausedControls.forEach((control) => {
    assert(control.pressed === 'false', `${control.id} stayed active after an external pause`);
    assert(control.label === copy.listen_now_aria, `${control.id} did not offer Listen Now after an external pause`);
  });
  assert(externallyPausedControls[0].text.includes(copy.listen_now), 'nav external pause did not restore listen copy');
  assert(externallyPausedControls[2].text === copy.listen_now, 'hero external pause did not restore listen copy');
  await page.locator('#nav-cta').click();
  await waitForRouteCount(
    playCount,
    externalPauseStartCount + 1,
    2000,
    'one click after an external pause did not request the stream again',
  );
  assert(playCount() === externalPauseStartCount + 1, 'external pause recovery created duplicate stream requests');

  await page.locator('#hero-play').click();
  await page.waitForFunction(
    () => ['nav-cta', 'np-play', 'hero-play'].every(
      (id) => document.getElementById(id).getAttribute('aria-pressed') === 'false',
    ),
    null,
    { timeout: 2000 },
  );
  assert(await page.locator('#hero-play').textContent() === copy.listen_now, 'hero pause did not restore listen copy');
  await page.waitForFunction(
    () => document.getElementById('radio-audio').paused === true,
    null,
    { timeout: 2000 },
  );
  assert(
    await page.locator('#radio-audio').evaluate((el) => el.paused === true),
    'pause cancel left the audio element playing',
  );

  // Error retries collapse to one timer, and an explicit pause cancels the
  // scheduled retry so sound cannot restart behind the listener's back.
  // Discard the finite MP3 from the previous scenario so Chrome cannot resume
  // its buffered audio instead of making the failing request this probe needs.
  await page.locator('#radio-audio').evaluate((el) => {
    el.removeAttribute('src');
    el.load();
  });
  streamScenario = 'abort';
  const errorStartCount = playCount();
  await page.locator('#nav-cta').click();
  await waitForRouteCount(playCount, errorStartCount + 1, 2000, 'error probe did not request the stream');
  await page.locator('#radio-audio').evaluate((el) => {
    el.dispatchEvent(new Event('error'));
    el.dispatchEvent(new Event('error'));
  });
  assert(
    await page.locator('#nav-cta').getAttribute('aria-pressed') === 'true',
    'failed stream did not retain a cancellable playback intent',
  );
  await waitForRouteCount(playCount, errorStartCount + 2, 6000, 'bounded stream retry never fired');
  assert(playCount() === errorStartCount + 2, 'repeated errors scheduled duplicate retries');
  await page.locator('#nav-cta').click();
  const countAtPause = playCount();
  await page.waitForTimeout(3000);
  assert(playCount() === countAtPause, 'scheduled retry restarted audio after explicit pause');

  await setDocumentVisibility(true);
  await expectStatusDelay(30000, 'hidden live status polling did not back off to 30 seconds');
  await setDocumentVisibility(false);
  await expectStatusDelay(3000, 'visible live status polling did not restore the 3-second cadence');

  idleStation = true;
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await expectStatusDelay(3500, 'visible idle status polling did not use the slower probe');
  idleStation = false;
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await expectStatusDelay(3000, 'idle-to-live status polling did not restore the live cadence');

  sessionStopped = true;
  await page.waitForFunction(
    () => ['nav-cta', 'np-play', 'hero-play'].every((id) => document.getElementById(id).disabled),
    null,
    { timeout: 10000 },
  );
  const stoppedControls = await page.evaluate(() => ['nav-cta', 'np-play', 'hero-play'].map((id) => ({
    id,
    pressed: document.getElementById(id).getAttribute('aria-pressed'),
    label: document.getElementById(id).getAttribute('aria-label'),
  })));
  stoppedControls.forEach((control) => {
    assert(control.pressed === 'false', `${control.id} stayed pressed while station was stopped`);
    assert(control.label === copy.listen_paused_aria, `${control.id} advertised an action while station was stopped`);
  });
  const stoppedRequestCount = playCount();
  await page.locator('#nav-cta').evaluate((el) => el.click());
  await page.waitForTimeout(100);
  assert(playCount() === stoppedRequestCount, 'disabled stopped control requested audio');
  await expectStatusDelay(3500, 'visible stopped status polling did not use the 3.5-second probe');

  await setDocumentVisibility(true);
  await expectStatusDelay(60000, 'hidden stopped status polling did not back off to 60 seconds');
  await setDocumentVisibility(false);
  await expectStatusDelay(3500, 'visible stopped status polling did not restore the 3.5-second probe');

  const stoppedAnchorPoll = statusResponses.length;
  await page.evaluate(() => {
    window.__playerSmokeAccelerateStatusPolls = false;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await waitForRouteCount(
    () => statusResponses.length,
    stoppedAnchorPoll + 1,
    5000,
    'real-cadence stopped anchor poll did not reach /public-status',
  );
  await expectStatusDelay(3500, 'stopped anchor did not use the 3.5-second probe');
  const resumeStartedAtMs = Date.now();
  sessionStopped = false;
  await page.waitForFunction(
    () => ['nav-cta', 'np-play', 'hero-play'].every((id) => !document.getElementById(id).disabled),
    null,
    { timeout: 6000, polling: 20 },
  ).catch(() => assert(false, 'visible stopped listener did not discover an external resume within 6 seconds'));
  const stoppedResumeMs = Date.now() - resumeStartedAtMs;
  assert(stoppedResumeMs <= 6000, `external stopped resume took ${stoppedResumeMs}ms`);
  assert(playCount() === stoppedRequestCount, 'status-only external resume requested audio');
  const observedStatusCadences = await page.evaluate(() => window.__playerSmokeStatusPollDelays);
  for (const expectedDelay of [3000, 3500, 30000, 60000]) {
    assert(
      observedStatusCadences.includes(expectedDelay),
      `recursive status scheduler never requested ${expectedDelay}ms: ${JSON.stringify(observedStatusCadences)}`,
    );
  }
  assert(pageErrors.length === 0, `uncaught page errors: ${pageErrors.join(' | ')}`);

  return {
    ok: true,
    stream_intent_ms: streamIntentMs,
    stopped_resume_ms: stoppedResumeMs,
    identity: authoritativeName,
    request_scenarios: requestPosts.map((entry) => entry.scenario),
    receipt_polls: receiptPolls.length,
    blocked_off_origin_requests: [...new Set(blockedOffOriginRequests)],
  };
}
