async (page) => {
  const markerUrl = page.url();
  const markerIndex = markerUrl.indexOf('#');
  const baseUrl = markerIndex >= 0 ? markerUrl.slice(markerIndex + 1).replace(/\/+$/, '') : '';

  function assert(condition, message) {
    if (!condition) throw new Error(`admin-browser-smoke: ${message}`);
  }

  async function exerciseBoundaryImaging() {
    return page.evaluate(async () => {
      const saved = { api, fetchAdminJson, st: _st, hostsOk: _hostsOk, toast };
      const checkbox = document.getElementById('boundaryImagingToggle');
      const reset = document.getElementById('boundaryImagingReset');
      const count = document.getElementById('boundaryImagingCount');
      const prior = { checked: checkbox.checked, hidden: reset.hidden, count: count.textContent };
      const checks = [];
      const messages = [];
      let releaseStatus;
      let heldPoll;
      const check = (condition, message) => {
        if (!condition) throw new Error(`Transitions: ${message}`);
        checks.push(message);
      };
      try {
        toast = (message) => messages.push(message);
        reset.hidden = false;
        api = async () => { throw new Error('initial load unavailable'); };
        await loadBoundaryImagingToggle();
        check(!reset.hidden && !checkbox.disabled, 'failed initial load preserves conditional restart notice');

        updateEngineRoom({ ...saved.st, runtime_health: { boundary_imaging: { carts_aired: 3 } } }, _caps);
        updateEngineRoom({ ...saved.st, runtime_health: {} }, _caps);
        check(count.textContent === 'Aired 3 times this session', 'missing status preserves a known count');
        updateEngineRoom({ ...saved.st, runtime_health: { boundary_imaging: { carts_aired: 0 } } }, _caps);
        check(count.textContent === 'Aired 0 times this session', 'explicit zero replaces the previous count');

        for (const resetsOnRestart of [true, false]) {
          api = async () => ({ ok: true, resets_on_restart: resetsOnRestart });
          checkbox.checked = resetsOnRestart;
          await toggleBoundaryImaging(checkbox);
          check(reset.hidden === !resetsOnRestart, `successful save refreshes restart notice: ${resetsOnRestart}`);
        }

        let finishSave;
        api = () => new Promise((resolve) => { finishSave = resolve; });
        checkbox.checked = true;
        const saving = toggleBoundaryImaging(checkbox);
        updateEngineRoom({ ...saved.st, runtime_health: { boundary_imaging: { enabled: false } } }, _caps);
        check(checkbox.disabled && checkbox.checked, 'poll cannot overwrite a pending choice');
        finishSave({ ok: true, resets_on_restart: false });
        await saving;

        _hostsOk = true;
        fetchAdminJson = async (path) => path.startsWith('/status')
          ? new Promise((resolve) => { releaseStatus = resolve; }) : [];
        heldPoll = refreshFast();
        check(typeof releaseStatus === 'function', 'old status request is held before saving');
        checkbox.blur();
        checkbox.checked = true;
        api = async () => ({ ok: true, resets_on_restart: false });
        await toggleBoundaryImaging(checkbox);
        releaseStatus({ ...saved.st, runtime_health: { boundary_imaging: { enabled: false, carts_aired: 0 } } });
        await heldPoll;
        check(checkbox.checked, 'late status cannot contradict a completed save without focus');

        api = async () => ({ ok: false });
        checkbox.checked = false;
        await toggleBoundaryImaging(checkbox);
        check(checkbox.checked && !checkbox.disabled, 'declined save restores the prior choice');
        check(messages.at(-1) === wayOut('change the transitions'), 'declined save uses shared recovery copy');
        api = async () => { throw new Error('offline'); };
        checkbox.checked = false;
        await toggleBoundaryImaging(checkbox);
        check(checkbox.checked && !checkbox.disabled, 'offline save restores the prior choice');
        check(messages.at(-1) === offlineMsg(), 'offline save uses shared recovery copy');
        return { checks: checks.length };
      } finally {
        ++_fastPollGeneration;
        if (releaseStatus) releaseStatus(saved.st);
        if (heldPoll) await heldPoll;
        api = saved.api;
        fetchAdminJson = saved.fetchAdminJson;
        _st = saved.st;
        _hostsOk = saved.hostsOk;
        toast = saved.toast;
        checkbox.checked = prior.checked;
        checkbox.disabled = false;
        reset.hidden = prior.hidden;
        count.textContent = prior.count;
      }
    });
  }

  async function exerciseMacFlow() {
    const result = await page.evaluate(async () => {
      const saved = { st: _st, ui: { ..._firstListenUi }, entry: document.body.dataset.firstListenEntry,
        api, refreshFast, filter: _programmeFilter, purge: _pendingPurge,
        timeout: window.setTimeout, clear: window.clearTimeout, undo: window.undoableToast };
      const calls = [], timers = [];
      let refreshes = 0;
      const check = (condition, message) => { if (!condition) throw new Error(message); };
      try {
        check(document.getElementById('runtimeVersion')?.textContent.startsWith('Version '),
          'Admin lost its runtime version and build identity');
        const setup = { ...saved.ui.projection, guided_setup: { ...saved.ui.projection?.guided_setup,
          first_listen: { bootstrap_ready: true, install_origin: 'fresh', fresh_install: true,
            audio_complete: true, privacy_complete: true, continuity_available: true },
          privacy: { reviewed: true, enabled: false } } };
        _lastSetupJson = ''; renderSetup(setup); showAdminTab('motore');
        restartFirstListen();
        check(_firstListenUi.restarting && !document.getElementById('tab-setup').hidden, 'replay did not open First Listen');
        openFirstListenStation();
        check(!_firstListenUi.restarting && document.getElementById('tab-setup').hidden
          && document.body.dataset.firstListenEntry === 'complete', 'leaving replay did not restore saved completion');
        check(_firstListenUi.projection.guided_setup.first_listen.audio_complete, 'leaving replay discarded the saved audio receipt');
        check([...document.querySelectorAll('#adminTabs button')].filter((tab) => !tab.hidden)
          .map((tab) => tab.dataset.tab).join(',') === 'scaletta,diretta,rotazione,conduttori,archivio,motore',
        'completed setup left the wrong tab order');
        setup.guided_setup.first_listen.audio_complete = false;
        _lastSetupJson = ''; renderSetup(setup); showAdminTab('setup');
        openSetupPanel('music-sources');
        check(_activeTab === 'rotazione' && document.getElementById('musicSourceSettings').open
          && document.querySelector('#rotation-pool #jamendoSettings')
          && document.querySelectorAll('#jamendoSettings').length === 1, 'Jamendo setup escaped Rotazione');
        renderJamendoStatus({ state: 'ready', enabled: true, noncommercial_acknowledged: true });
        check([...document.querySelectorAll('#jamendoSourceActions button')].some((button) => button.textContent === 'Settings'),
          'working Jamendo lost its settings action');
        check(firstListenSourceStatus('recovery', 'configured_unchecked').state === 'idle'
          && firstListenSourceStatus('recovery', 'configured_unchecked').label === 'Backup audio not checked',
          'unknown backup evidence claimed active checking');
        updateListenerRequests([{ type: 'shoutout', name: 'Listener', message: 'Hello', age_s: 0 }],
          [{ type: 'shoutout', name: 'Listener', message: 'Prepared', status: 'sent_to_hosts', age_s: 1 }]);
        check(document.getElementById('lrBody').textContent.includes('Waiting for hosts')
          && document.getElementById('lrBody').textContent.includes('airtime unconfirmed'), 'dedication acknowledgment promised airtime');
        showAdminTab('scaletta');
        _programmeFilter = 'all'; _pendingPurge = false;
        _st = { ...saved.st, upcoming: [{ id: 'mac-undo', type: 'music', label: 'Artist — Song',
          source: 'rendered_queue', duration_ms: 180000 }] };
        api = async (...args) => { calls.push(args); return { ok: true }; };
        refreshFast = async () => { refreshes++; };
        window.setTimeout = (callback, delay, ...args) => {
          if (delay !== 5000) return saved.timeout.call(window, callback, delay, ...args);
          timers.push(callback); return -timers.length;
        };
        window.clearTimeout = (id) => { if (id >= 0) saved.clear.call(window, id); };
        const row = () => document.querySelector('[data-queue-remove-id="mac-undo"]');
        _lastProgrammeHash = ''; renderProgramme(_st);
        for (let cycle = 0; cycle < 10; cycle++) {
          const button = row();
          check(button, 'Undo fixture did not expose a removable queue item');
          await removeQueueItem('mac-undo', button);
          await removeQueueItem('mac-undo', button);
          _lastProgrammeHash = ''; renderProgramme({ ..._st });
          check(!row(), 'poll restored a pending removal before Undo');
          const undoButton = document.querySelector('#undoStack .undo-toast:last-child .undo-toast-btn');
          undoButton.click();
          timers[timers.length - 1](); // Also simulate an already-dispatched timer after cancellation.
          check(row() && _pendingRemovals.size === 0, 'Undo did not restore the same stable queue item');
        }
        check(calls.length === 0 && refreshes === 0, 'repeated Undo sent deletion requests');
        await removeQueueItem('mac-undo', row());
        const expiredUndo = document.querySelector('#undoStack .undo-toast:last-child .undo-toast-btn');
        timers[timers.length - 1]();
        await Promise.resolve(); await Promise.resolve();
        expiredUndo.click(); timers[timers.length - 1]();
        check(calls.length === 1 && calls[0][0] === 'POST' && calls[0][1] === '/api/queue/remove'
          && calls[0][2].id === 'mac-undo' && refreshes === 1, 'expired removal did not commit exactly one stable ID');
        window.undoableToast = undefined;
        _lastProgrammeHash = ''; renderProgramme(_st);
        await removeQueueItem('mac-undo', row());
        check(calls.length === 1 && _pendingRemovals.size === 0, 'missing Undo helper deleted a segment');
        window.undoableToast = saved.undo;
        _st.upcoming = Array.from({ length: 6 }, (_, index) => ({ id: `overflow-${index}`,
          type: 'music', label: `Song ${index}`, source: 'rendered_queue', duration_ms: 180000 }));
        _lastProgrammeHash = ''; renderProgramme(_st);
        const overflowStart = timers.length;
        for (const item of _st.upcoming) {
          await removeQueueItem(item.id, document.querySelector(`[data-queue-remove-id="${item.id}"]`));
        }
        await Promise.resolve(); await Promise.resolve();
        document.querySelectorAll('#undoStack .undo-toast-btn').forEach(button => button.click());
        timers.slice(overflowStart).forEach(callback => callback());
        check(calls.length === 2 && calls[1][2].id === 'overflow-0' && _pendingRemovals.size === 0,
          'toast overflow committed a cancelled removal');
        return { cancelledCycles: 10, overflowCancellations: 5, committedRemovals: calls.length };
      } finally {
        api = saved.api; refreshFast = saved.refreshFast;
        window.setTimeout = saved.timeout; window.clearTimeout = saved.clear; window.undoableToast = saved.undo;
        _st = saved.st; Object.assign(_firstListenUi, saved.ui);
        _programmeFilter = saved.filter; _pendingPurge = saved.purge;
        document.body.dataset.firstListenEntry = saved.entry;
        syncFirstListenSetupMount(); _lastSetupJson = ''; _lastProgrammeHash = '';
        showAdminTab('scaletta');
      }
    });
    for (const width of [375, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate(() => { showAdminTab('rotazione'); document.getElementById('libraryTools').open = true; });
      const geometry = await page.evaluate(() => {
        const status = document.querySelector('.record-hunt-status').getBoundingClientRect();
        const form = document.getElementById('directionControls').getBoundingClientRect();
        return { statusBeforeForm: status.bottom <= form.top,
          fits: document.documentElement.scrollWidth <= window.innerWidth,
          toolsColumns: getComputedStyle(document.querySelector('.library-tools-body')).gridTemplateColumns };
      });
      assert(geometry.statusBeforeForm && geometry.fits && !geometry.toolsColumns.includes(' '),
        `Mac admin flow lost its responsive hierarchy at ${width}: ${JSON.stringify(geometry)}`);
    }
    await page.setViewportSize({ width: 1024, height: 900 });
    await page.evaluate(() => showAdminTab('scaletta'));
    return result;
  }

  async function exerciseMotoreSettingsTypography() {
    const originalViewport = page.viewportSize();
    for (const width of [320, 600, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      const metrics = await page.evaluate(() => {
        const panel = document.getElementById('drawer-diagnostics');
        const button = document.getElementById('firstListenRestartBtn');
        const note = document.getElementById(button.getAttribute('aria-describedby'));
        const group = button.parentElement;
        const title = panel.querySelector('header h2');
        const style = (element) => {
          const css = getComputedStyle(element);
          return {
            font: css.fontFamily, size: parseFloat(css.fontSize), italic: css.fontStyle,
            letterSpacing: parseFloat(css.letterSpacing),
          };
        };
        const fits = (element) => {
          const rect = element.getBoundingClientRect();
          const bounds = panel.getBoundingClientRect();
          return rect.width > 0 && rect.left >= bounds.left && rect.right <= bounds.right
            && element.scrollWidth <= element.clientWidth + 1;
        };
        return {
          button: style(button), note: note && style(note), title: style(title),
          labels: [...panel.querySelectorAll('.card-label,.ttl-eyebrow')].map(style),
          grouped: Boolean(note && group.contains(note)),
          uniqueNote: Boolean(note && document.querySelectorAll(`[id="${note.id}"]`).length === 1),
          noteText: note?.textContent,
          fits: Boolean(note && [group, button, note].every(fits)),
          touchHeight: button.getBoundingClientRect().height,
          healthGap: panel.querySelector('.card-label').getBoundingClientRect().top
            - group.getBoundingClientRect().bottom,
        };
      });
      assert(metrics.grouped && metrics.uniqueNote && metrics.noteText.includes('Your settings stay saved.'),
        'Motore restart lost its grouped, accessible settings reassurance');
      assert(metrics.button.font.includes('Outfit') && metrics.note.font.includes('Outfit')
        && metrics.button.size === 13 && metrics.note.size === 13,
      `Motore restart copy escaped the utility type scale at ${width}: ${JSON.stringify(metrics)}`);
      assert(metrics.labels.every(({ font }) => font.includes('Outfit')),
        `Motore section labels reverted to diagnostic typography at ${width}`);
      assert(metrics.labels.every(({ size, letterSpacing }) => Math.abs(letterSpacing - size * 0.18) < 0.01),
        `Motore section labels lost 0.18em tracking at ${width}: ${JSON.stringify(metrics.labels)}`);
      assert(metrics.title.font.includes('Playfair') && metrics.title.italic === 'italic',
        'Motore lost its established display heading');
      assert(metrics.fits && metrics.touchHeight >= 44 && metrics.healthGap >= 24,
        `Motore restart lost responsive spacing or touch size at ${width}: ${JSON.stringify(metrics)}`);
    }
    if (originalViewport) await page.setViewportSize(originalViewport);
  }

  async function exerciseListenerSongFailureRows() {
    const failureCases = [
      ['low_confidence', 'needs exact title + artist', 'Try exact title + artist'],
      ['not_found', 'no match — try title + artist', 'No match — try title + artist'],
      ['longform_audio', 'too long — choose one song', 'Too long — choose one song'],
      ['non_music_audio', 'not playable — choose another', 'Not playable — choose another'],
      ['banned', 'blocked — unban or choose another', 'Blocked — unban or choose another'],
      ['downloads_disabled', 'song requests are off — enable them', 'Song requests off — enable them'],
      ['lookup_failed', 'catalogue unavailable — retry later', 'Catalogue unavailable — retry later'],
      ['lookup_timed_out', 'no catalogue answer — retry', 'No catalogue answer — retry'],
      ['source_changed', 'music changed — submit again', 'Music changed — submit again'],
      ['download_failed', 'could not prepare track — retry or add it', 'Could not prepare track — retry or add it'],
      ['download_cancelled', 'preparation stopped — retry', 'Preparation stopped — retry'],
    ].map(([reason, statusText, badgeText]) => ({ reason, statusText, badgeText }));

    const rendered = await page.evaluate((cases) => {
      const pending = cases.map(({ reason }, index) => ({
        id: `admin-smoke-pending-${index}`,
        name: `Pending ${reason}`,
        message: `Request ${reason}`,
        type: 'song_request',
        song_found: false,
        song_error: true,
        song_error_reason: reason,
        age_s: index,
      }));
      const consumed = cases.map(({ reason }, index) => ({
        name: `Archived ${reason}`,
        message: `Archived request ${reason}`,
        type: 'song_request',
        status: reason === 'source_changed' ? 'source_changed' : 'song_not_found',
        song_error_reason: reason,
        age_s: index,
      }));
      consumed.push({
        name: 'Dismissed request',
        message: 'Dismissed request recovery',
        type: 'song_request',
        status: 'dismissed',
        song_error_reason: 'dismissed',
        age_s: 0,
      });

      const mappings = cases.map(({ reason }) => ({
        reason,
        statusText: listenerSongErrorLabel(reason),
        badgeText: listenerSongErrorBadge(reason),
      }));
      updateListenerRequests(pending, consumed);
      const pendingRows = cases.map(({ reason }, index) => {
        const row = document.getElementById(`lr-item-admin-smoke-pending-${index}`);
        const status = row && row.querySelector('.status-inline');
        return {
          reason,
          statusText: status ? status.textContent.trim() : '',
          ariaLabel: status ? status.getAttribute('aria-label') : '',
          blocked: Boolean(status && status.classList.contains('blocked')),
          actions: row ? Array.from(row.querySelectorAll('button'), (button) => button.textContent.trim()) : [],
        };
      });
      const archivedRows = Array.from(document.querySelectorAll('#lrBody .lr-item-consumed'), (row) => {
        const badge = row.querySelector('.lr-badge');
        return {
          name: row.querySelector('.lr-name')?.textContent.trim() || '',
          badgeText: badge ? badge.textContent.trim() : '',
          warning: Boolean(badge && badge.classList.contains('lr-badge-warn')),
          actions: Array.from(row.querySelectorAll('button'), (button) => button.textContent.trim()),
        };
      });
      const pendingCount = document.getElementById('lrMeta')?.textContent.trim() || '';
      updateListenerRequests([], []);
      return { mappings, pendingRows, archivedRows, pendingCount };
    }, failureCases);

    for (const expected of failureCases) {
      const mapping = rendered.mappings.find(({ reason }) => reason === expected.reason);
      assert(
        mapping && mapping.statusText === expected.statusText && mapping.badgeText === expected.badgeText,
        `listener song error helper mapping drifted for ${expected.reason}: ${JSON.stringify(mapping)}`,
      );
      const pendingRow = rendered.pendingRows.find(({ reason }) => reason === expected.reason);
      assert(
        pendingRow && pendingRow.statusText === expected.statusText && pendingRow.blocked
          && pendingRow.ariaLabel === `${expected.statusText}: status blocked`,
        `pending listener row lost recovery status for ${expected.reason}: ${JSON.stringify(pendingRow)}`,
      );
      assert(
        pendingRow.actions.length === 1 && pendingRow.actions[0].endsWith('Dismiss'),
        `blocked listener row exposed the wrong actions for ${expected.reason}: ${JSON.stringify(pendingRow.actions)}`,
      );
      const archivedRow = rendered.archivedRows.find(({ name }) => name === `Archived ${expected.reason}`);
      assert(
        archivedRow && archivedRow.badgeText.includes(expected.badgeText) && archivedRow.warning
          && archivedRow.actions.length === 0,
        `archived listener row lost recovery badge for ${expected.reason}: ${JSON.stringify(archivedRow)}`,
      );
    }
    const dismissedRow = rendered.archivedRows.find(({ name }) => name === 'Dismissed request');
    assert(
      dismissedRow && dismissedRow.badgeText.includes('Dismissed — resubmit if still wanted')
        && dismissedRow.warning && dismissedRow.actions.length === 0,
      `dismissed listener row lost its resubmit recovery: ${JSON.stringify(dismissedRow)}`,
    );
    assert(
      rendered.pendingCount === `${failureCases.length} pending`,
      `listener request summary did not count rendered failures: ${rendered.pendingCount}`,
    );
  }

  assert(/^https?:\/\//.test(baseUrl), `invalid ADMIN_BROWSER_SMOKE_URL marker: ${markerUrl}`);
  const httpOrigin = (value) => (value.match(/^https?:\/\/[^/]+/i) || [''])[0].toLowerCase();
  const baseOrigin = httpOrigin(baseUrl);
  const blockedOffOriginRequests = [];
  const pageErrors = [];
  page.on('pageerror', (error) => pageErrors.push(error.message || String(error)));
  await page.addInitScript(() => {
    const nativeSetInterval = window.setInterval.bind(window);
    window.__adminSmokeIntervals = [];
    window.setInterval = (handler, delay, ...args) => {
      const id = nativeSetInterval(handler, delay, ...args);
      window.__adminSmokeIntervals.push({ id, delay });
      return id;
    };
  });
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

  await page.goto(`${baseUrl}/admin`, { waitUntil: 'domcontentloaded', timeout: 10000 });
  await page.waitForFunction(
    () => typeof renderProduction === 'function' && typeof updateStopState === 'function'
      && typeof updateRecent === 'function' && typeof updateListenerRequests === 'function'
      && typeof listenerSongErrorLabel === 'function' && typeof listenerSongErrorBadge === 'function',
    null,
    { timeout: 5000 },
  );
  await page.evaluate(() => {
    (window.__adminSmokeIntervals || [])
      .filter(({ delay }) => delay === 3000 || delay === 30000)
      .forEach(({ id }) => clearInterval(id));
  });
  // A fresh install lands on the First Listen setup tab and keeps the producer
  // console hidden until the operator picks a surface. This smoke exercises the
  // producer desk, so open it the way the operator does — through the page's
  // own tab navigation (render-free, exactly like initTabs' landing call).
  await page.evaluate(() => showAdminTab('motore', { render: false, persist: false }));
  await exerciseMotoreSettingsTypography();
  await page.evaluate(() => showAdminTab('scaletta', { render: false, persist: false }));
  const stationCategoryRow = await page.evaluate(() => {
    document.body.removeAttribute('data-stopped');
    renderProgramme({
      upcoming: [{
        id: 'admin-smoke-station-id',
        type: 'station_id',
        label: 'Station ID',
        metadata: {},
        source: 'rendered_queue',
        duration_ms: 7000,
      }],
      current_source: { kind: 'demo', label: 'Demo Radio' },
      playlist_source: { kind: 'demo', label: 'Demo Radio' },
      listeners: { active: 1 },
    });
    const row = document.querySelector('#programmeList tbody tr');
    return {
      badge: row?.cells[1]?.textContent.trim() || '',
      title: row?.cells[2]?.textContent.trim() || '',
      rowText: row?.textContent.trim() || '',
    };
  });
  const stationCategoryCount = (stationCategoryRow.rowText.match(/station id/gi) || []).length;
  assert(
    stationCategoryRow.badge.toLowerCase().includes('station id')
      && stationCategoryRow.title === ''
      && stationCategoryCount === 1,
    `station category labels are not duplicated: ${JSON.stringify(stationCategoryRow)}`,
  );
  const localQueueRow = await page.evaluate(() => {
    renderProgramme({
      upcoming: [{
        id: 'admin-smoke-local-track',
        type: 'music',
        label: ' – Salvatore On Everything',
        source_kind: 'local',
        source: 'rendered_queue',
        duration_ms: 240000,
      }],
      current_source: { kind: 'local', label: 'Local music' },
      playlist_source: { kind: 'local', label: 'Local music' },
      listeners: { active: 1 },
    });
    const row = document.querySelector('#programmeList tbody tr');
    return {
      title: row?.cells[2]?.firstChild?.textContent.trim() || '',
      source: row?.cells[3]?.textContent.trim() || '',
    };
  });
  assert(
    localQueueRow.title === 'Salvatore On Everything' && localQueueRow.source === 'Local music',
    `local queue metadata was not rendered title-only: ${JSON.stringify(localQueueRow)}`,
  );

  // Scaletta source mapping matrix: display labels are deliberately independent
  // from the rendered_queue action contract.
  async function exerciseScalettaPresentation() {
    const scalettaState = {
      current_source: { kind: 'local', label: 'Local music' },
      playlist_source: { kind: 'local', label: 'Local music' },
      listeners: { active: 1 },
    };
    const renderRows = async (upcoming) => page.evaluate((state) => {
      renderProgramme(state);
      return [...document.querySelectorAll('#programmeList tbody tr')].map((row) => {
        const titleCell = row.cells[2];
        return {
          title: titleCell?.childNodes[0]?.textContent.trim() || '',
          subtitle: titleCell?.querySelector('.prog-subtitle')?.textContent.trim() || '',
          source: row.cells[3]?.textContent.trim() || '',
          actionId: row.querySelector('[data-queue-remove-id]')?.getAttribute('data-queue-remove-id') || null,
          playlistLink: row.getAttribute('data-playlist-link'),
          playlistIndex: row.getAttribute('data-playlist-index'),
          spotifyId: row.getAttribute('data-spotify-id'),
          className: row.className,
          text: row.textContent.trim(),
        };
      });
    }, { ...scalettaState, upcoming });

    const sourceRows = await renderRows([
      { id: 'source-local', type: 'music', label: 'Local Artist – Local Title', source_kind: ' LOCAL ', source: 'rendered_queue', playlist_index: 4, duration_ms: 240000 },
      { id: 'source-jamendo', type: 'music', label: 'Jamendo Artist – Jamendo Title', source_kind: 'local', metadata: { source_kind: '  JAmEnDo  ' }, source: 'rendered_queue', spotify_id: 'spotify-jamendo', duration_ms: 240000 },
      { id: 'source-starter', type: 'music', label: 'Starter Artist – Starter Title', source_kind: ' starter ', source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-youtube', type: 'music', label: 'Download Artist – Download Title', source_kind: ' YOUTUBE ', source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-external', type: 'music', label: 'External Artist – External Title', metadata: { source_kind: 'external' }, source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-empty-metadata', type: 'music', label: 'Fallback Artist – Fallback Title', source_kind: 'local', metadata: { source_kind: '' }, source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-fallback-music', type: 'music', label: 'Fallback Music Artist – Fallback Music Title', source_kind: 'mystery', source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-planned', type: 'music', label: 'Planned Artist – Planned Title', source_kind: 'mystery', source: 'forecast', predicted: true, duration_ms: 240000 },
    ]);
    assert(
      sourceRows.length === 8
        && sourceRows.map(({ source }) => source).join('|') === 'Local music|Jamendo|Starter crate|Download|Download|Local music|Music|Planned',
      `Scaletta source mapping matrix drifted: ${JSON.stringify(sourceRows)}`,
    );
    assert(
      sourceRows.slice(0, 7).every(({ actionId }) => actionId)
        && !sourceRows[7].actionId && sourceRows[7].className.includes('predicted')
        && sourceRows[0].actionId === 'source-local'
        && sourceRows[0].playlistLink === 'true' && sourceRows[0].playlistIndex === '4'
        && sourceRows[1].playlistLink === 'true' && sourceRows[1].spotifyId === 'spotify-jamendo',
      `Scaletta actionability or stable playlist links drifted: ${JSON.stringify(sourceRows)}`,
    );

    const sourceCompatibilityRows = await renderRows([
      { id: 'source-download', type: 'music', label: 'Download Artist – Download Title', source_kind: ' DOWNLOAD ', source: 'rendered_queue', duration_ms: 240000 },
      { id: 'source-empty-kind', type: 'music', label: 'Empty Artist – Empty Title', source_kind: '', source: 'rendered_queue', duration_ms: 240000 },
    ]);
    assert(
      sourceCompatibilityRows.length === 2
        && sourceCompatibilityRows.map(({ source }) => source).join('|') === 'Download|Music',
      `Scaletta compatibility source mapping drifted: ${JSON.stringify(sourceCompatibilityRows)}`,
    );

    const sourceFallbackRows = await renderRows([
      { id: 'source-studio', type: 'banter', label: 'Host break', source_kind: 'mystery', source: 'rendered_queue' },
      { id: 'source-planned-studio', type: 'banter', label: 'Forecast break', source_kind: 'mystery', source: 'forecast', predicted: true },
      { id: 'source-unsafe-kind', type: 'music', label: 'Unsafe Artist – Unsafe Title', source_kind: '<img src=x>', source: 'rendered_queue' },
      { id: 'source-constructor-kind', type: 'music', label: 'Constructor Artist – Constructor Title', source_kind: 'constructor', source: 'rendered_queue' },
      { id: 'source-known-nonmusic', type: 'ad', label: 'Sponsor break', metadata: { source_kind: ' JAMENDO ' }, source: 'forecast', predicted: true },
      { id: 'source-unsafe-action', type: 'music', label: 'No action Artist – No action Title', source_kind: 'mystery', source: '<img src=x>', predicted: true },
      { id: 'source-demo-fallback', type: 'music', label: 'Demo Artist – Demo Title', source_kind: 'demo', source: 'rendered_queue' },
      { id: 'source-classic-fallback', type: 'music', label: 'Classic Artist – Classic Title', source_kind: 'classic', source: 'forecast', predicted: true },
    ]);
    const sourceMarkup = await page.evaluate(() => document.querySelector('#programmeList')?.innerHTML || '');
    const sourceImageCount = await page.evaluate(() => document.querySelectorAll('#programmeList img').length);
    assert(
      sourceFallbackRows.map(({ source }) => source).join('|') === 'Studio|Planned|Music|Music|Planned|Planned|Music|Planned'
        && !sourceMarkup.includes('<img') && sourceImageCount === 0,
      `unknown or unsafe source values escaped their safe fallback: ${JSON.stringify({ sourceFallbackRows, sourceMarkup })}`,
    );

    const artistRows = await renderRows([
      { id: 'artist-em-dash', type: 'music', label: 'Em Artist — Em Title', source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-en-dash', type: 'music', label: 'En Artist – En Title', source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-hyphen', type: 'music', label: 'Hyphen Artist - Hyphen Title', source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-metadata', type: 'music', label: 'Ignored label', metadata: { title_only: 'Metadata Title', artist: 'Metadata Artist' }, source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-unknown', type: 'music', label: 'Unknown – Local Title', source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-html', type: 'music', label: '<img src=x> – <b>Unsafe Title</b>', source_kind: 'local', source: 'rendered_queue' },
      { id: 'artist-later', type: 'music', label: 'Later Artist – Later Title', source_kind: 'local', source: 'rendered_queue' },
    ]);
    assert(
      artistRows.length === 7
        && artistRows[0].title === 'Em Title' && artistRows[0].subtitle === 'Em Artist'
        && artistRows[1].title === 'En Title' && artistRows[1].subtitle === 'En Artist'
        && artistRows[2].title === 'Hyphen Title' && artistRows[2].subtitle === 'Hyphen Artist'
        && artistRows[3].title === 'Metadata Title' && artistRows[3].subtitle === 'Metadata Artist'
        && artistRows[4].title === 'Local Title' && artistRows[4].subtitle === ''
        && artistRows[5].title === '<b>Unsafe Title</b>' && artistRows[5].subtitle === '<img src=x>'
        && artistRows[6].subtitle === 'Later Artist'
        && artistRows.every(({ source }) => source === 'Local music'),
      `artist subtitles stayed visible on later music rows or parsing changed: ${JSON.stringify(artistRows)}`,
    );
    const artistMarkup = await page.evaluate(() => document.querySelector('#programmeList')?.innerHTML || '');
    assert(
      artistMarkup.includes('&lt;img src=x&gt;') && artistMarkup.includes('&lt;b&gt;Unsafe Title&lt;/b&gt;')
        && !artistMarkup.includes('<img') && !artistMarkup.includes('<b>'),
      `music title or artist content was not safely escaped: ${artistMarkup}`,
    );

    const nonMusicRows = await renderRows([
      { id: 'nonmusic-banter-next', type: 'banter', label: 'Banter: behind the scenes', metadata: { title: 'Host context' }, source_kind: 'mystery', source: 'rendered_queue' },
      { id: 'nonmusic-ad-later', type: 'ad', label: 'Ad: Partner +30s', metadata: {}, source_kind: 'mystery', source: 'forecast', predicted: true },
      { id: 'nonmusic-news-later', type: 'news_flash', label: 'News brief', metadata: { category: 'world' }, source_kind: 'mystery', source: 'forecast', predicted: true },
      { id: 'nonmusic-station-id', type: 'station_id', label: 'Station ID', metadata: {}, source_kind: 'mystery', source: 'forecast', predicted: true },
    ]);
    const stationCount = (nonMusicRows[3].text.match(/station id/gi) || []).length;
    assert(
      nonMusicRows[0].subtitle === 'Host context'
        && nonMusicRows[1].subtitle === '' && nonMusicRows[2].subtitle === ''
        && nonMusicRows[3].title === '' && nonMusicRows[3].subtitle === '' && stationCount === 1,
      `non-music subtitles or Station ID suppression changed: ${JSON.stringify(nonMusicRows)}`,
    );
    const nextNewsRows = await renderRows([
      { id: 'nonmusic-news-next', type: 'news_flash', label: 'News brief', metadata: { category: 'weather' }, source_kind: 'mystery', source: 'rendered_queue' },
    ]);
    assert(nextNewsRows[0].subtitle === 'weather', `NEXT news category subtitle changed: ${JSON.stringify(nextNewsRows)}`);

    const cacheResults = await page.evaluate((state) => {
      const read = () => {
        const row = document.querySelector('#programmeList tbody tr');
        return {
          title: row?.cells[2]?.childNodes[0]?.textContent.trim() || '',
          subtitle: row?.cells[2]?.querySelector('.prog-subtitle')?.textContent.trim() || '',
          source: row?.cells[3]?.textContent.trim() || '',
          duration: row?.cells[4]?.textContent.trim() || '',
          playlistLink: row?.getAttribute('data-playlist-link') || null,
          spotifyId: row?.getAttribute('data-spotify-id') || null,
        };
      };
      const pair = (item, update) => {
        const next = { ...state, upcoming: [item] };
        renderProgramme(next);
        update(item);
        renderProgramme(next);
        return read();
      };
      const titleItem = { id: 'cache-title', type: 'music', label: 'Old Artist – Old Title', metadata: { title_only: 'Old Title', artist: 'Old Artist', source_kind: 'local' }, source_kind: 'local', source: 'rendered_queue' };
      const artistItem = { id: 'cache-artist', type: 'music', label: 'Old Artist – Old Title', metadata: { title_only: 'Old Title', artist: 'Old Artist', source_kind: 'local' }, source_kind: 'local', source: 'rendered_queue' };
      const sourceItem = { id: 'cache-source', type: 'music', label: 'Source Artist – Source Title', metadata: { source_kind: 'local', artist: 'Source Artist' }, source_kind: 'local', source: 'rendered_queue' };
      const linkItem = { id: 'cache-link', type: 'music', label: 'Link Artist – Link Title', source_kind: 'local', source: 'rendered_queue', spotify_id: 'old-spotify' };
      const durationItem = { id: 'cache-duration', type: 'music', label: 'Duration Artist – Duration Title', source_kind: 'local', source: 'rendered_queue', duration_sec: 60 };
      const titleNonMusicItem = { id: 'cache-nonmusic-title', type: 'banter', label: 'Banter: context', metadata: { title: 'Old context' }, source: 'rendered_queue' };
      const categoryItem = { id: 'cache-category', type: 'news_flash', label: 'News brief', metadata: { category: 'old category' }, source: 'rendered_queue' };
      return {
        title: pair(titleItem, (item) => { item.metadata.title_only = 'Updated title'; }),
        artist: pair(artistItem, (item) => { item.metadata.artist = 'Updated artist'; }),
        source: pair(sourceItem, (item) => { item.metadata.source_kind = 'jamendo'; }),
        link: pair(linkItem, (item) => { item.spotify_id = 'new-spotify'; }),
        duration: pair(durationItem, (item) => { item.duration_sec = 120; }),
        nonMusicTitle: pair(titleNonMusicItem, (item) => { item.metadata.title = 'Updated context'; }),
        category: pair(categoryItem, (item) => { item.metadata.category = 'updated category'; }),
      };
    }, scalettaState);
    assert(
      cacheResults.title.title === 'Updated title'
        && cacheResults.artist.subtitle === 'Updated artist'
        && cacheResults.source.source === 'Jamendo'
        && cacheResults.link.playlistLink === 'true' && cacheResults.link.spotifyId === 'new-spotify'
        && cacheResults.duration.duration === '2:00'
        && cacheResults.nonMusicTitle.subtitle === 'Updated context'
        && cacheResults.category.subtitle === 'updated category',
      `same-ID metadata update did not invalidate the render cache: ${JSON.stringify(cacheResults)}`,
    );

    const truncationAndFilter = await page.evaluate((state) => {
      const rowIds = () => [...document.querySelectorAll('#programmeList tbody tr:not(.prog-more)')]
        .map((row) => row.querySelector('[data-queue-remove-id]')?.getAttribute('data-queue-remove-id') || row.cells[2]?.textContent.trim() || '');
      _programmeFilter = 'all';
      const ten = Array.from({ length: 10 }, (_, index) => ({
        id: `truncation-${index}`,
        type: 'music',
        label: `Artist ${index} – Title ${index}`,
        source_kind: 'local',
        source: 'rendered_queue',
      }));
      renderProgramme({ ...state, upcoming: ten });
      const truncation = {
        count: document.querySelectorAll('#programmeList tbody tr:not(.prog-more)').length,
        ids: rowIds(),
        more: document.querySelector('#programmeList .prog-more')?.textContent.trim() || '',
      };
      const mixed = [
        { id: 'filter-banter', type: 'banter', label: 'Banter: opener', source: 'rendered_queue' },
        { id: 'filter-music-1', type: 'music', label: 'Artist one – Title one', source_kind: 'local', source: 'rendered_queue' },
        { id: 'filter-ad', type: 'ad', label: 'Ad: partner +30s', source: 'forecast', predicted: true },
        { id: 'filter-music-2', type: 'music', label: 'Artist two – Title two', source_kind: 'local', source: 'rendered_queue' },
        { id: 'filter-music-3', type: 'music', label: 'Artist three – Title three', source_kind: 'local', source: 'rendered_queue' },
      ];
      _programmeFilter = 'music';
      renderProgramme({ ...state, upcoming: mixed });
      const filteredRows = [...document.querySelectorAll('#programmeList tbody tr:not(.prog-more)')];
      const filtered = {
        count: filteredRows.length,
        ids: rowIds(),
        firstRelativeLabel: filteredRows[0]?.cells[0]?.textContent.trim() || '',
        more: document.querySelector('#programmeList .prog-more')?.textContent.trim() || '',
      };
      _programmeFilter = 'all';
      renderProgramme({ ...state, upcoming: [] });
      return { truncation, filtered };
    }, scalettaState);
    assert(
      truncationAndFilter.truncation.count === 8
        && truncationAndFilter.truncation.ids.join('|') === 'truncation-0|truncation-1|truncation-2|truncation-3|truncation-4|truncation-5|truncation-6|truncation-7'
        && truncationAndFilter.truncation.more === '+ 2 more segments'
        && truncationAndFilter.filtered.count === 3
        && truncationAndFilter.filtered.ids.join('|') === 'filter-music-1|filter-music-2|filter-music-3'
        && truncationAndFilter.filtered.firstRelativeLabel === 'after'
        && truncationAndFilter.filtered.more === '',
      `Scaletta filtering or <=8 truncation changed: ${JSON.stringify(truncationAndFilter)}`,
    );

    const geometryFixture = [
      { id: 'geometry-long', type: 'music', label: 'An exceptionally long artist name for responsive proof – A deliberately long title that must remain readable without pushing the table wider', source_kind: 'local', source: 'rendered_queue', duration_ms: 240000 },
      { id: 'geometry-second', type: 'music', label: 'Second Artist – Second Title', source_kind: 'jamendo', source: 'rendered_queue', duration_ms: 180000 },
      { id: 'geometry-planned', type: 'music', label: 'Planned Artist – Planned Title', source_kind: 'mystery', source: 'forecast', predicted: true, duration_ms: 120000 },
    ];
    const geometry = [];
    for (const width of [1280, 1024, 1023, 900, 880, 769, 768, 390]) {
      await page.setViewportSize({ width, height: 900 });
      const metrics = await page.evaluate((state) => {
        _programmeFilter = 'all';
        renderProgramme(state);
        const visible = (element) => {
          if (!element) return false;
          const style = getComputedStyle(element);
          const rect = element.getBoundingClientRect();
          return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
        };
        const table = document.querySelector('#programmeList table');
        const firstRow = document.querySelector('#programmeList tbody tr:not(.prog-more)');
        const heads = [...document.querySelectorAll('#programmeList thead th')].map((element) => {
          const rect = element.getBoundingClientRect();
          const range = document.createRange();
          range.selectNodeContents(element);
          const textRect = range.getBoundingClientRect();
          return { text: element.textContent.trim(), visible: visible(element), left: rect.left, right: rect.right, textLeft: textRect.left, textRight: textRect.right };
        });
        const visibleHeads = heads.filter(({ visible: isVisible }) => isVisible);
        const headingTextFits = visibleHeads.length === 0 || (visibleHeads.length >= 2
          && visibleHeads[0].textLeft >= visibleHeads[0].left - 1
          && visibleHeads[0].textRight <= visibleHeads[0].right + 1
          && visibleHeads[0].textRight <= visibleHeads[1].textLeft + 1);
        const source = firstRow?.querySelector('td.ho');
        const duration = firstRow?.querySelector('td.du');
        const subtitle = firstRow?.querySelector('.prog-subtitle');
        const actions = [...document.querySelectorAll('#programmeList [data-queue-remove-id]')].map((element) => {
          const rect = element.getBoundingClientRect();
          return { visible: visible(element), width: rect.width, height: rect.height };
        });
        const firstRowRect = firstRow?.getBoundingClientRect();
        return {
          tableDisplay: table ? getComputedStyle(table).display : '',
          tableWidth: table?.clientWidth || 0,
          tableScrollWidth: table?.scrollWidth || 0,
          rowScrollWidth: firstRow?.scrollWidth || 0,
          rowWidth: firstRow?.clientWidth || 0,
          headersVisible: visibleHeads,
          headingTextFits,
          sourceVisible: visible(source),
          durationVisible: visible(duration),
          subtitleVisible: visible(subtitle),
          subtitleText: subtitle?.textContent.trim() || '',
          actionGeometry: actions,
          firstRowInsideViewport: !firstRowRect || (firstRowRect.left >= -0.5 && firstRowRect.right <= innerWidth + 0.5),
          documentClientWidth: document.documentElement.clientWidth,
          documentScrollWidth: document.documentElement.scrollWidth,
        };
      }, { ...scalettaState, upcoming: geometryFixture });
      geometry.push({ width, ...metrics });
      assert(
        metrics.documentScrollWidth <= metrics.documentClientWidth
          && metrics.tableScrollWidth <= metrics.tableWidth + 1
          && metrics.rowScrollWidth <= metrics.rowWidth + 1
          && metrics.firstRowInsideViewport
          && metrics.headingTextFits
          && metrics.subtitleVisible
          && metrics.subtitleText === 'An exceptionally long artist name for responsive proof'
          && metrics.actionGeometry.every(({ visible: isVisible, width: controlWidth, height }) => !isVisible || (controlWidth >= 44 && height >= 44)),
        `${width}px Scaletta geometry or artist visibility regressed: ${JSON.stringify(metrics)}`,
      );
      if (width >= 1024) {
        assert(
          metrics.headersVisible.length === 6
            && metrics.sourceVisible && metrics.durationVisible
            && metrics.headersVisible[0].right <= metrics.headersVisible[1].left + 1,
          `${width}px Quando overlapped Tipo or a desktop column disappeared: ${JSON.stringify(metrics)}`,
        );
      } else if (width >= 881) {
        assert(
          metrics.headersVisible.length === 5 && !metrics.sourceVisible && metrics.durationVisible,
          `${width}px tablet source/duration visibility changed: ${JSON.stringify(metrics)}`,
        );
      } else if (width >= 769) {
        assert(
          metrics.headersVisible.length === 4 && !metrics.sourceVisible && !metrics.durationVisible,
          `${width}px narrow-tablet source/duration visibility changed: ${JSON.stringify(metrics)}`,
        );
      } else {
        assert(
          metrics.tableDisplay === 'block' && metrics.headersVisible.length === 0
            && metrics.sourceVisible && metrics.durationVisible,
          `${width}px phone Scaletta card layout changed: ${JSON.stringify(metrics)}`,
        );
      }
    }
    const screenshotDir = 'tmp/listening-slice-d-qa';
    // run-code executes in Playwright's VM context, so use its file-writing
    // API to create the parent directory without relying on Node globals.
    await page.context().storageState({ path: `${screenshotDir}/.browser-state.json` });
    for (const width of [1280, 900, 390]) {
      await page.setViewportSize({ width, height: 900 });
      await page.evaluate((state) => renderProgramme(state), { ...scalettaState, upcoming: geometryFixture });
      await page.screenshot({ path: `${screenshotDir}/slice-d-after-${width}.png`, fullPage: true });
    }
    await page.setViewportSize({ width: 1024, height: 900 });
    return { sourceRows, sourceCompatibilityRows, sourceFallbackRows, artistRows, nonMusicRows, cacheResults, truncationAndFilter, geometry };
  }
  const scalettaPresentation = await exerciseScalettaPresentation();
  await exerciseListenerSongFailureRows();
  const setupStatusFixture={guided_setup:{strip:{attention_required:true,items:[['Music','ready','Ready'],['Sources','checking','Checking'],['Hosts','waiting_ai','Waiting for AI'],['Setup','blocked','Blocked'],['AI','not_configured','Optional']].map(([label,status,display_status])=>({label,status,display_status,shape:'BAD'}))}}};
  const setupChips=await page.evaluate((setup)=>{renderGuidedSetupStrip(setup);return[...setupStripChips.children].map((el)=>({state:el.dataset.s,children:el.childElementCount,text:el.textContent,name:el.getAttribute('aria-label')}))},setupStatusFixture);
  assert(setupChips.map(({state})=>state).join('|')==='ready|working|degraded|blocked|idle'&&setupChips.every(({children,text,name})=>children===0&&!text.includes('BAD')&&name===null)&&setupChips[2].text==='Hosts: Waiting for AI'&&setupChips[4].text==='AI: Optional',`setup status chips lost semantic mapping or accessible names: ${JSON.stringify(setupChips)}`);
  await page.emulateMedia({forcedColors:'active'});const forcedGlyphs=await page.evaluate(()=>[...setupStripChips.children].map((el)=>getComputedStyle(el,'::before').content));assert(forcedGlyphs.every((glyph)=>!['none','normal','""'].includes(glyph)),`forced colors hid setup status glyphs: ${JSON.stringify(forcedGlyphs)}`);
  await page.emulateMedia({forcedColors:'none'});await page.evaluate(()=>renderGuidedSetupStrip({}));

  const adminTypeMetrics = await page.evaluate(() => {
    const probe = document.createElement('p');
    probe.className = 'host-style';
    probe.textContent = 'A long host description should read like body copy.';
    document.body.appendChild(probe);
    const style = getComputedStyle(probe);
    const metrics = {
      colorScheme: getComputedStyle(document.documentElement).colorScheme,
      fontSize: parseFloat(style.fontSize),
      lineHeight: parseFloat(style.lineHeight),
    };
    probe.remove();
    return metrics;
  });
  assert(adminTypeMetrics.colorScheme === 'dark', `admin native controls did not declare dark color scheme: ${JSON.stringify(adminTypeMetrics)}`);
  assert(
    adminTypeMetrics.fontSize >= 14 && adminTypeMetrics.lineHeight >= 21,
    `host descriptions stayed below readable body size: ${JSON.stringify(adminTypeMetrics)}`,
  );

  const privacyReceiptStates = await page.evaluate(() => ({
    untouched: firstListenPendingPrivacyChoice({
      heard: false,
      privacyReviewed: false,
      privacy: { choice_explicit: true },
      privacyEnabled: true,
    }, null),
    recovered: firstListenPendingPrivacyChoice({
      heard: true,
      privacyReviewed: false,
      privacy: { choice_explicit: true },
      privacyEnabled: true,
    }, null),
    failedPrivateSave: firstListenPendingPrivacyChoice({
      heard: false,
      privacyReviewed: false,
      privacy: { choice_explicit: false },
      privacyEnabled: true,
    }, false),
  }));
  assert(privacyReceiptStates.untouched === null, `untouched privacy default looked unsaved: ${JSON.stringify(privacyReceiptStates)}`);
  assert(privacyReceiptStates.recovered === true, `heard-session privacy recovery disappeared: ${JSON.stringify(privacyReceiptStates)}`);
  assert(privacyReceiptStates.failedPrivateSave === false, `same-page privacy save failure disappeared: ${JSON.stringify(privacyReceiptStates)}`);

  const hostPipelineStates = await page.evaluate(() => {
    const status = {
      runtime_status: { station_on_air: false, health_state: 'ready' },
      golden_path: { blocking: false },
    };
    const cases = {
      demo: { script_llm: false, anthropic_key: false, openai: false },
      valid: { script_llm: true, anthropic_key: true, anthropic_key_status: 'valid', openai: false },
      checking: { script_llm: true, anthropic_key: false, openai: true, openai_key_status: 'unverified', provider_probe_in_flight: true },
      inconclusive: { script_llm: true, anthropic_key: false, openai: true, openai_key_status: 'unverified', provider_probe_in_flight: false },
      openaiDegraded: { script_llm: true, anthropic_key: false, openai: true, openai_key_status: 'valid', openai_degraded: true },
      backup: { script_llm: true, anthropic_key: true, anthropic_key_status: 'valid', anthropic_degraded: true, openai: false },
      rejected: { script_llm: true, anthropic_key: true, anthropic_key_status: 'rejected', openai: false },
      rejectedDegraded: {
        script_llm: true,
        anthropic_key: true,
        anthropic_key_status: 'rejected',
        anthropic_degraded: true,
        openai: false,
      },
      rejectedChecking: {
        script_llm: true,
        anthropic_key: true,
        anthropic_key_status: 'rejected',
        anthropic_degraded: true,
        openai: true,
        openai_key_status: 'unverified',
        provider_probe_in_flight: true,
      },
      rejectedInconclusive: { script_llm: true, anthropic_key: true, anthropic_key_status: 'rejected', openai: true, openai_key_status: 'unverified', provider_probe_in_flight: false },
      backupWithRejected: { script_llm: true, anthropic_key: true, anthropic_key_status: 'valid', anthropic_degraded: true, openai: true, openai_key_status: 'rejected' },
      degradedUnverified: {
        script_llm: true,
        anthropic_key: true,
        anthropic_key_status: 'unverified',
        anthropic_degraded: true,
        openai: false,
      },
      degradedMaskedByUnrelatedProbe: {
        script_llm: true,
        anthropic_key: true,
        anthropic_key_status: 'valid',
        anthropic_degraded: true,
        openai: true,
        openai_key_status: 'unverified',
      },
      fallback: {
        script_llm: true,
        anthropic_key: true,
        anthropic_key_status: 'rejected',
        openai: true,
        openai_key_status: 'valid',
      },
    };
    return Object.fromEntries(Object.entries(cases).map(([name, capabilities]) => {
      updateSystems({ capabilities, golden_path: status.golden_path }, {...status, consumption:{api_calls:2}});
      const chip = document.querySelector('#pipelineStatus .srow:first-child .status-chip');
      const writing = document.querySelector('#systemsBody .status-chip');
      if (writing.classList[1] !== chip.classList[1]) throw new Error(`Writing and pipeline disagree for ${name}`);
      if (name==='demo' && writing.textContent!=='Recorded hosts') throw new Error('Missing optional writing key shown as a fault');
      if (name==='demo' && getComputedStyle(document.getElementById('pipelineAiCheck')).display!=='none') throw new Error('Demo prompted a connection check with no key');
      return [name, { state: chip?.classList[1] || '', text: chip?.textContent.trim() || '', checkVisible: !document.getElementById('pipelineAiCheck').hidden }];
    }));
  });
  assert(
    hostPipelineStates.demo.state === 'ready' && hostPipelineStates.demo.text.includes('Demo Radio'),
    `Demo Radio provider state was not ready: ${JSON.stringify(hostPipelineStates.demo)}`,
  );
  assert(hostPipelineStates.valid.state === 'ready', `valid AI provider was not ready: ${JSON.stringify(hostPipelineStates.valid)}`);
  const keyless = await page.evaluate(() => {
    const runtime_status = {health_state:'degraded', station_on_air:true, presentation_reason:'keyless_edge', providers:{tts_provider:{current_label:'Edge',fallback_active:true}}};
    updateRuntimeStatus({runtime_status});
    const card = document.getElementById('runtimeStatusCard').textContent;
    const history = presentation_reason => {
      const reason = presentation_reason ? 'Demo Radio uses free online voices.' : 'The configured voice was unavailable; the station is trying its house voice.';
      const event = {presentation_reason, reason, from_provider_label:'Mixed TTS', to_provider_label:'Edge TTS', timestamp:12345};
      const voice = {...runtime_status.providers.tts_provider, last_switch_timestamp:event.timestamp, switch_reason:reason,
        latest_observation:{current_label:'Edge TTS', fallback_active:true, current_reason:'Online voices. A voice key is optional.'}};
      updateRuntimeStatus({runtime_status:{...runtime_status, providers:{tts_provider:voice}, failover_events:[event]}});
      const runtime = document.getElementById('runtimeStatusCard');
      return {text:runtime.textContent, badge:runtime.lastElementChild.querySelector('.status-chip').classList[1]};
    };
    const expected = history('keyless_edge'), failure = history(null);
    const label = changes => stationRuntimeVerdict({runtime_status:{...runtime_status,...changes}}).label;
    renderGuidedSetupStrip({guided_setup:{ai_hosts:{status:'missing'},privacy:{enabled:true},home_context:{homeassistant_access:false},
      strip:{attention_required:true,items:[{id:'ai_hosts',status:'missing'},{id:'home_context',status:'waiting_ai'}]}}});
    return {card,expected,failure,strip:setupStripChips.textContent,on:label({}),idle:label({station_on_air:false}),
      error:label({presentation_reason:null}),blocked:label({health_state:'blocked'}),recovery:label({recovering:true})};
  });
  assert(keyless.on==='On air' && keyless.idle==='Ready' && keyless.card.includes('Free voices · Edge'), 'Free online voices should not warn');
  assert(keyless.expected.badge==='idle' && keyless.expected.text.includes('Mixed TTS → Edge TTS') &&
    keyless.expected.text.includes('Last switch:') && keyless.expected.text.includes('Latest studio observation:') &&
    !keyless.expected.text.includes('Add the key'), 'Expected Edge history was hidden or marked as a fault');
  assert(keyless.failure.badge==='degraded' && keyless.failure.text.includes('house voice'), 'A recovered voice hid a real earlier failure');
  assert(keyless.error==='On air with backup' && keyless.blocked==='Needs attention' && keyless.recovery==='Starting','Real faults must stay visible');
  assert(keyless.strip.includes('Optional')&&keyless.strip.includes('Sharing on · Not connected'),'Missing writer obscured Home access or choice');
  assert(hostPipelineStates.checking.state === 'working', `unverified AI provider was not checking: ${JSON.stringify(hostPipelineStates.checking)}`);
  assert(hostPipelineStates.inconclusive.state === 'degraded' && hostPipelineStates.inconclusive.checkVisible, `completed inconclusive probe stayed checking or hid the retry action: ${JSON.stringify(hostPipelineStates.inconclusive)}`);
  assert(hostPipelineStates.openaiDegraded.state === 'degraded', `OpenAI runtime failure kept claiming AI hosts ready: ${JSON.stringify(hostPipelineStates.openaiDegraded)}`);
  assert(hostPipelineStates.backup.state === 'degraded', `backed-up AI provider lost degraded truth: ${JSON.stringify(hostPipelineStates.backup)}`);
  assert(hostPipelineStates.rejected.state === 'blocked', `rejected AI provider was not blocked: ${JSON.stringify(hostPipelineStates.rejected)}`);
  assert(hostPipelineStates.rejectedDegraded.state === 'blocked', `rejected AI provider was masked by cooldown: ${JSON.stringify(hostPipelineStates.rejectedDegraded)}`);
  assert(hostPipelineStates.rejectedChecking.state === 'working', `unverified fallback provider was masked by rejection: ${JSON.stringify(hostPipelineStates.rejectedChecking)}`);
  assert(hostPipelineStates.rejectedInconclusive.state === 'degraded', `inconclusive second provider was treated as another rejected key: ${JSON.stringify(hostPipelineStates.rejectedInconclusive)}`);
  assert(hostPipelineStates.backupWithRejected.state === 'degraded', `valid provider cooldown was masked by rejected fallback: ${JSON.stringify(hostPipelineStates.backupWithRejected)}`);
  assert(
    hostPipelineStates.degradedUnverified.state === 'degraded',
    `circuit-breaker cooldown was masked by an inconclusive probe stuck at unverified: ${JSON.stringify(hostPipelineStates.degradedUnverified)}`,
  );
  assert(
    hostPipelineStates.degradedMaskedByUnrelatedProbe.state === 'degraded',
    `known-degraded provider was masked by an unrelated provider's own still-checking probe: ${JSON.stringify(hostPipelineStates.degradedMaskedByUnrelatedProbe)}`,
  );
  assert(hostPipelineStates.fallback.state === 'ready', `valid fallback provider did not keep AI hosts ready: ${JSON.stringify(hostPipelineStates.fallback)}`);

  const aiCheckAction = await page.evaluate(async () => {
    const oldApi = apiResponse, oldRefresh = refreshSlow, oldCaps = _caps, button = document.getElementById('pipelineAiCheck'); let calls = 0, busy = false;
    try {
      _caps = { capabilities: { openai: true, openai_key_status: 'unverified' } }; apiResponse = async (method, path, body) => { calls += 1; busy = button.disabled && button.getAttribute('aria-busy') === 'true'; if (method !== 'POST' || path !== '/api/setup/provider-check' || Object.keys(body).length) throw new Error('wrong check route'); return { response: { ok: true }, payload: { providers: { openai_chat: { ok: true } } } }; };
      refreshSlow = async () => { _caps.capabilities.openai_key_status = 'valid'; };
      await checkAiConnection(button); return { calls, busy, restored: !button.disabled && !button.hasAttribute('aria-busy') };
    } finally { apiResponse = oldApi; refreshSlow = oldRefresh; _caps = oldCaps; }
  });
  assert(aiCheckAction.calls === 1 && aiCheckAction.busy && aiCheckAction.restored,
    `AI connection action did not use the shared probe or recover its button: ${JSON.stringify(aiCheckAction)}`);

  const jamendoControls=await page.evaluate(async()=>{const status=(source,shared,enabled=true,acknowledged=true)=>({enabled,noncommercial_acknowledged:acknowledged,client_id_configured:Boolean(source),client_id_source:source,shared_access_available:shared}),view=()=>({label:jamendoSecretLabel.textContent,action:jamendoOwnClientIdAction.textContent,fieldHidden:jamendoClientField.hidden,clearHidden:jamendoClearClientId.hidden,help:jamendoAccessHelp.textContent});
    let confirmations=0,requests=[],responseStatus=status('bundled',true);const originalConfirm=window.confirm,originalRequest=window.mediaSourceRequest;window.confirm=()=>{confirmations+=1;return true};window.mediaSourceRequest=async(method,path,payload)=>{requests.push({method,path,payload});return{ok:true,status:200,data:{ok:true,status:responseStatus}}};
    try{_jamendoFormDirty=false;_jamendoReplaceMode=false;_st={..._st,jamendo:status('bundled',true)};renderJamendoSettings(_st.jamendo,true);const bundled=view();await clearJamendoClientId(jamendoClearClientId);const guarded={confirmations,requests:requests.length,message:jamendoFormMessage.textContent};
      _st.jamendo=status('',false);renderJamendoSettings(_st.jamendo,true);const required=view();_st.jamendo=status('operator',true);renderJamendoSettings(_st.jamendo,true);const operator=view();await clearJamendoClientId(jamendoClearClientId);
      const includedMessage=jamendoFormMessage.textContent;responseStatus=status('bundled',true,false,false);_st.jamendo=status('operator',true);renderJamendoSettings(_st.jamendo,true);await clearJamendoClientId(jamendoClearClientId);return{bundled,guarded,required,operator,confirmations,request:requests[0],includedMessage,offMessage:jamendoFormMessage.textContent};
    }finally{window.confirm=originalConfirm;window.mediaSourceRequest=originalRequest}
  });
  assert(jamendoControls.bundled.label.includes('included')&&jamendoControls.bundled.action==='Use my Jamendo ID'&&jamendoControls.bundled.fieldHidden&&jamendoControls.bundled.clearHidden,`bundled Jamendo controls exposed credential work: ${JSON.stringify(jamendoControls.bundled)}`);
  assert(jamendoControls.guarded.confirmations===0&&jamendoControls.guarded.requests===0&&jamendoControls.guarded.message.includes('turn Jamendo off'),`bundled Jamendo Clear reached confirmation or network: ${JSON.stringify(jamendoControls.guarded)}`);
  assert(!jamendoControls.required.fieldHidden&&jamendoControls.required.help.startsWith('Add your own'),`missing Jamendo access did not request an operator ID: ${JSON.stringify(jamendoControls.required)}`);
  assert(jamendoControls.operator.label.includes('your own')&&jamendoControls.operator.action==='Replace my Jamendo ID'&&!jamendoControls.operator.clearHidden&&jamendoControls.confirmations===2&&JSON.stringify(jamendoControls.request)===JSON.stringify({method:'PUT',path:'/api/media-sources/jamendo',payload:{enabled:true,noncommercial_acknowledged:true,clear_client_id:true}})&&jamendoControls.includedMessage==='Using Mamma Mi Radio’s included Jamendo access. Settings are up to date.'&&jamendoControls.offMessage==='Jamendo is off. Settings are up to date.',`operator Jamendo Clear lost its credential-removal contract: ${JSON.stringify(jamendoControls)}`);

  const seededStoppedFirstPaint = await page.evaluate(() => {
    document.body.setAttribute('data-stopped', 'true');
    stoppedBanner.classList.remove('show');
    stopBtn.style.removeProperty('display');
    resumeBtn.style.removeProperty('display');
    return {
      banner: getComputedStyle(stoppedBanner).display,
      stop: getComputedStyle(stopBtn).display,
      resume: getComputedStyle(resumeBtn).display,
    };
  });
  assert(seededStoppedFirstPaint.banner === 'block', 'server-seeded stopped state hid the paused banner');
  assert(seededStoppedFirstPaint.stop === 'none', 'server-seeded stopped state exposed Stop on first paint');
  assert(
    seededStoppedFirstPaint.resume === 'flex',
    `server-seeded stopped state hid Start on first paint: ${JSON.stringify(seededStoppedFirstPaint)}`,
  );
  await page.evaluate(() => updateStopState(false));

  const productionStates = await page.evaluate(() => {
    const states = [
      ['active', { session_stopped: false, listeners: { active: 1 }, now_streaming: { type: 'music' } }],
      ['paused', { session_stopped: true, listeners: { active: 0 }, now_streaming: { type: 'music' } }],
      ['listenerless', { session_stopped: false, listeners: { active: 0 }, now_streaming: { type: 'music' } }],
    ];
    return states.map(([name, state]) => {
      renderProduction({
        ...state,
        production: { current: { label: 'Writing the next host break', kind: 'banter', elapsed_sec: 8 } },
      });
      return { name, label: productionStateLabel.textContent, feed: productionFeed.innerText };
    });
  });
  assert(productionStates[0].label.endsWith('building ahead'), 'active production did not say building ahead');
  assert(
    productionStates[1].label.endsWith('building ahead · station paused'),
    'paused production did not preserve both active work and station context',
  );
  assert(
    productionStates[2].label.endsWith('building ahead · waiting for listeners'),
    'listenerless production did not preserve both active work and listener context',
  );

  const liveStatusResponse = await page.request.get(`${baseUrl}/status`);
  assert(liveStatusResponse.ok(), 'local /status was unavailable');
  const liveStatus = await liveStatusResponse.json();
  // /api/setup/status is an active-setup surface: it rejects bare fetches, so
  // send the per-process CSRF token exactly like the dashboard's api() helper
  // reads it from the admin page's meta tag.
  const csrfToken = await page.evaluate(
    () => document.querySelector('meta[name="mammamiradio-csrf-token"]')?.content || '',
  );
  assert(csrfToken.length > 0, 'admin page did not embed the CSRF token meta tag');
  const liveSetupResponse = await page.request.get(`${baseUrl}/api/setup/status`, {
    headers: { 'X-Radio-CSRF-Token': csrfToken },
  });
  assert(liveSetupResponse.ok(), 'local /api/setup/status was unavailable');
  const liveSetup = await liveSetupResponse.json();
  let statusScenario = 'network';
  const statusResponseQueue = [];
  const makeQueuedStatus = (body, { status = 200, held = false } = {}) => {
    let markSeen;
    let release;
    let markDone;
    return {
      body,
      status,
      seen: new Promise((resolve) => { markSeen = resolve; }),
      releaseGate: held ? new Promise((resolve) => { release = resolve; }) : Promise.resolve(),
      done: new Promise((resolve) => { markDone = resolve; }),
      markSeen: () => markSeen(),
      release: () => { if (release) release(); },
      markDone: () => markDone(),
    };
  };
  let failListenerRequests = false;
  let failHosts = false;
  let skipScenario = 'declined';
  let resumeScenario = 'healthy';
  let normalResumeRequests = 0;
  let forceResumeRequests = 0;
  const restoredStatus = {
    ...liveStatus,
    session_stopped: false,
    listeners: { ...(liveStatus.listeners || {}), active: 1 },
    listeners_active: 1,
    now_streaming: {
      type: 'music',
      label: 'Mina — Città vuota',
      started: Date.now() / 1000,
      duration_sec: 180,
      metadata: { artist: 'Mina' },
    },
    production: {
      current: { label: 'Writing restored copy', kind: 'banter', elapsed_sec: 4 },
      recent: [],
    },
  };
  let statusPayload = restoredStatus;
  await page.route('**/status*', async (route) => {
    if (statusScenario === 'network') {
      await route.abort();
      return;
    }
    if (statusScenario === 'http_error') {
      await route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"warming"}' });
      return;
    }
    if (statusScenario === 'queued') {
      const response = statusResponseQueue.shift();
      assert(response, 'status response queue was empty');
      response.markSeen();
      await response.releaseGate;
      try {
        await route.fulfill({
          status: response.status,
          contentType: 'application/json',
          body: JSON.stringify(response.body),
        });
      } finally {
        response.markDone();
      }
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(statusPayload) });
  });
  await page.route('**/api/listener-requests', async (route) => {
    if (failListenerRequests) {
      await route.abort();
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: '{"requests":[]}' });
  });
  await page.route('**/api/hosts', async (route) => {
    if (failHosts) {
      await route.abort();
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: '{"hosts":[]}' });
  });
  await page.route('**/api/skip', async (route) => {
    if (skipScenario === 'network') {
      await route.abort();
      return;
    }
    if (skipScenario === 'declined') {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: '{"ok":false,"error":"Station paused by browser smoke"}',
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ok: true, bridged: skipScenario === 'bridged' }),
    });
  });
  await page.route('**/api/resume*', async (route) => {
    const request = route.request();
    const [requestPath, requestQuery = ''] = request.url().split('?', 2);
    if (request.method() !== 'POST' || !requestPath.endsWith('/api/resume')) {
      await route.fallback();
      return;
    }
    const forced = requestQuery.split('&').includes('force=true');
    if (forced) forceResumeRequests += 1;
    else normalResumeRequests += 1;
    if (resumeScenario === 'assetless' && !forced) {
      await route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({
          ok: false,
          force_available: true,
          error: 'No recovery audio is ready. Add a source or explicitly force-start a host break.',
        }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(
        forced
          ? { ok: true, recovering: true, runway_source: 'none' }
          : { ok: true, recovering: false },
      ),
    });
  });
  await page.evaluate(() => {
    const nativeFetch = window.fetch.bind(window);
    window.__adminSmokeHangPath = '';
    window.__adminSmokeHangingFetches = 0;
    window.fetch = (input, init = {}) => {
      const url = typeof input === 'string' ? input : input.url;
      if (window.__adminSmokeHangPath && url.includes(window.__adminSmokeHangPath)) {
        window.__adminSmokeHangingFetches += 1;
        return new Promise((_resolve, reject) => {
          const abort = () => {
            window.__adminSmokeHangingFetches -= 1;
            reject(new DOMException('The operation was aborted.', 'AbortError'));
          };
          if (init.signal && init.signal.aborted) abort();
          else if (init.signal) init.signal.addEventListener('abort', abort, { once: true });
        });
      }
      return nativeFetch(input, init);
    };
  });

  // Exercise the real Resume controller against intercepted same-origin
  // requests. A healthy resume must never pre-emptively force; the assetless
  // escape is available only after the operator sees and accepts the browser
  // confirmation.
  statusScenario = 'success';
  resumeScenario = 'healthy';
  normalResumeRequests = 0;
  forceResumeRequests = 0;
  const healthyResumeToast = await page.evaluate(async () => {
    updateStopState(true);
    await doResume(document.getElementById('resumeBtn'));
    return document.getElementById('toast').textContent;
  });
  assert(
    normalResumeRequests === 1 && forceResumeRequests === 0,
    'healthy Resume sent anything other than one normal /api/resume request',
  );
  assert(healthyResumeToast === 'Station resumed', 'healthy Resume did not report success');

  resumeScenario = 'assetless';
  normalResumeRequests = 0;
  forceResumeRequests = 0;
  const cancelledResume = await page.evaluate(async () => {
    const nativeConfirm = window.confirm;
    const confirmationCopy = [];
    window.confirm = (message) => {
      confirmationCopy.push(message);
      return false;
    };
    try {
      updateStopState(true);
      await doResume(document.getElementById('resumeBtn'));
      return { confirmationCopy, toast: document.getElementById('toast').textContent };
    } finally {
      window.confirm = nativeConfirm;
    }
  });
  assert(
    cancelledResume.confirmationCopy.length === 1
      && cancelledResume.confirmationCopy[0].includes('Force-start with a host break anyway?'),
    'assetless Resume lost its force confirmation',
  );
  assert(
    normalResumeRequests === 1 && forceResumeRequests === 0,
    'cancelling assetless Resume sent a force request',
  );
  assert(cancelledResume.toast === 'Station remains paused.', 'cancelled assetless Resume did not stay paused');

  normalResumeRequests = 0;
  forceResumeRequests = 0;
  const confirmedResume = await page.evaluate(async () => {
    const nativeConfirm = window.confirm;
    const confirmationCopy = [];
    window.confirm = (message) => {
      confirmationCopy.push(message);
      return true;
    };
    try {
      updateStopState(true);
      await doResume(document.getElementById('resumeBtn'));
      return { confirmationCopy, toast: document.getElementById('toast').textContent };
    } finally {
      window.confirm = nativeConfirm;
    }
  });
  assert(
    confirmedResume.confirmationCopy.length === 1
      && normalResumeRequests === 1 && forceResumeRequests === 1,
    'confirmed assetless Resume did not send exactly one /api/resume?force=true request',
  );
  assert(
    confirmedResume.toast === 'Station is recovering. A host break is being prepared.',
    'confirmed force Resume did not report recovery',
  );
  statusScenario = 'network';

  await page.evaluate(() => renderProduction({
    session_stopped: false,
    listeners: { active: 1 },
    now_streaming: { type: 'music' },
    production: { current: { label: 'Writing stale copy', kind: 'banter', elapsed_sec: 99 } },
  }));
  await page.evaluate(() => refreshFast());
  const failedPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
    announcement: document.getElementById('productionStatusAnnouncement').textContent,
  }));
  assert(failedPoll.label.endsWith('update delayed'), 'failed poll kept a stale production-state label');
  assert(!failedPoll.feed.includes('Writing stale copy'), 'failed poll kept stale production copy');
  assert(failedPoll.feed.includes('keep trying automatically'), 'failed poll did not give the operator a way out');
  assert(failedPoll.feed.includes('Try again now'), 'failed poll did not offer a manual retry control');
  assert(
    failedPoll.announcement === "Status update delayed. Can't update this panel right now. We'll keep trying automatically.",
    'failed poll did not announce the delayed status through the persistent live region',
  );

  // The recovery action stays usable while the station is paused: it is not a
  // producer trigger and must not be inerted along with those controls.
  const pausedRetry = await page.evaluate(() => {
    updateStopState(true);
    const btn = document.getElementById('productionRetryBtn');
    if (!btn) return { existed: false };
    btn.focus();
    return {
      existed: true,
      disabled: btn.disabled,
      inert: btn.inert,
      ariaDisabled: btn.getAttribute('aria-disabled'),
      focused: document.activeElement === btn,
      pointerEvents: getComputedStyle(btn).pointerEvents,
    };
  });
  assert(pausedRetry.existed, 'paused fallback lost its Try again now control');
  assert(
    !pausedRetry.disabled && !pausedRetry.inert && pausedRetry.ariaDisabled !== 'true'
      && pausedRetry.focused && pausedRetry.pointerEvents !== 'none',
    'paused fallback made Try again now unavailable',
  );

  // A failed manual retry releases its own busy state and keeps the honest
  // fallback available, even while the station remains paused.
  statusScenario = 'http_error';
  const failedRetryStart = await page.evaluate(() => {
    const btn = document.getElementById('productionRetryBtn');
    if (!btn) return { existed: false, busy: false };
    btn.click();
    return { existed: true, busy: btn.disabled && btn.getAttribute('aria-busy') === 'true' };
  });
  assert(failedRetryStart.existed && failedRetryStart.busy, 'failed manual retry did not enter a busy state');
  await page.waitForFunction(() => !_productionRetryInFlight, null, { timeout: 2000 });
  const afterFailedRetry = await page.evaluate(() => {
    const btn = document.getElementById('productionRetryBtn');
    return {
      label: productionStateLabel.textContent,
      feed: productionFeed.innerText,
      announcement: document.getElementById('productionStatusAnnouncement').textContent,
      exists: Boolean(btn),
      disabled: Boolean(btn && btn.disabled),
      busy: btn && btn.getAttribute('aria-busy'),
      text: btn && btn.textContent,
    };
  });
  assert(afterFailedRetry.label.endsWith('update delayed'), 'failed manual retry falsely restored current production');
  assert(afterFailedRetry.feed.includes('keep trying automatically'), 'failed manual retry lost recovery guidance');
  assert(afterFailedRetry.announcement.includes('Status update delayed'), 'failed manual retry cleared the outage announcement');
  assert(
    afterFailedRetry.exists && !afterFailedRetry.disabled && afterFailedRetry.busy === 'false'
      && afterFailedRetry.text === 'Try again now',
    'failed manual retry left Try again now busy or unavailable',
  );

  // Recover, then click the real "Try again now" control and prove it restores
  // normal production content through the existing refreshFast() poll.
  statusScenario = 'ok';
  const retryStart = await page.evaluate(() => {
    const btn = document.getElementById('productionRetryBtn');
    if (!btn) return { existed: false, busy: false };
    btn.click();
    return { existed: true, busy: btn.disabled && btn.getAttribute('aria-busy') === 'true' };
  });
  assert(retryStart.existed, 'failed poll did not mount a Try again now control to click');
  assert(retryStart.busy, 'manual retry did not report a busy state while polling');
  await page.waitForFunction(
    () => productionFeed.innerText.includes('Writing restored copy'),
    null,
    { timeout: 2000 },
  );
  await page.waitForFunction(() => !_productionRetryInFlight, null, { timeout: 2000 });
  const afterRetry = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
    announcement: document.getElementById('productionStatusAnnouncement').textContent,
  }));
  assert(afterRetry.label.endsWith('building ahead'), 'manual retry left the update-delayed label after recovery');
  assert(!afterRetry.feed.includes('Try again now'), 'manual retry left the fallback control after recovery');
  assert(!afterRetry.announcement, 'manual retry left the delayed-status announcement behind after recovery');

  // A persistent live region announces one outage entry, not every failed poll;
  // a successful render resets the latch for a later, distinct outage.
  await page.evaluate(() => {
    const announcement = document.getElementById('productionStatusAnnouncement');
    window.__adminSmokeAnnouncementChanges = [];
    window.__adminSmokeAnnouncementObserver = new MutationObserver(() => {
      window.__adminSmokeAnnouncementChanges.push(announcement.textContent);
    });
    window.__adminSmokeAnnouncementObserver.observe(announcement, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  });
  statusScenario = 'network';
  await page.evaluate(() => refreshFast());
  await page.evaluate(() => refreshFast());
  const firstOutageAnnouncements = await page.evaluate(
    () => window.__adminSmokeAnnouncementChanges.filter((text) => text.includes('Status update delayed')).length,
  );
  statusScenario = 'ok';
  await page.evaluate(() => refreshFast());
  await page.evaluate(() => { window.__adminSmokeAnnouncementChanges.length = 0; });
  statusScenario = 'network';
  await page.evaluate(() => refreshFast());
  const laterOutageAnnouncements = await page.evaluate(
    () => window.__adminSmokeAnnouncementChanges.filter((text) => text.includes('Status update delayed')).length,
  );
  statusScenario = 'ok';
  await page.evaluate(() => {
    window.__adminSmokeAnnouncementObserver.disconnect();
    delete window.__adminSmokeAnnouncementObserver;
    delete window.__adminSmokeAnnouncementChanges;
    return refreshFast();
  });
  assert(
    firstOutageAnnouncements === 1,
    'repeated failed polls re-announced the same status outage',
  );
  assert(
    laterOutageAnnouncements === 1,
    'a recovered later outage was not announced once',
  );

  // A 200 response is not enough to call the production feed current: if its
  // production block cannot render, yesterday's backstage row must be replaced
  // with the same honest update-delayed state as a failed status request.
  statusPayload = {
    ...restoredStatus,
    production: {
      current: { label: 'Malformed production payload', kind: 'banter' },
      recent: { not: 'an array' },
    },
  };
  await page.evaluate(() => refreshFast());
  const malformedProductionPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
    announcement: document.getElementById('productionStatusAnnouncement').textContent,
  }));
  assert(
    malformedProductionPoll.label.endsWith('update delayed'),
    'malformed production payload did not switch to update-delayed state',
  );
  assert(
    !malformedProductionPoll.feed.includes('Writing restored copy'),
    'malformed production payload kept stale production copy',
  );
  assert(
    malformedProductionPoll.announcement.includes('Status update delayed'),
    'malformed production payload did not announce that the panel was behind',
  );
  statusPayload = restoredStatus;
  await page.evaluate(() => refreshFast());
  const recoveredMalformedProduction = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
    announcement: document.getElementById('productionStatusAnnouncement').textContent,
  }));
  assert(
    recoveredMalformedProduction.label.endsWith('building ahead')
      && recoveredMalformedProduction.feed.includes('Writing restored copy')
      && !recoveredMalformedProduction.announcement,
    'valid status did not recover from a malformed production payload',
  );

  statusScenario = 'http_error';
  await page.evaluate(() => renderProduction({
    session_stopped: false,
    listeners: { active: 1 },
    now_streaming: { type: 'music' },
    production: { current: { label: 'Writing stale HTTP copy', kind: 'banter', elapsed_sec: 101 } },
  }));
  await page.evaluate(() => refreshFast());
  const failedHttpPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
  }));
  assert(failedHttpPoll.label.endsWith('update delayed'), 'HTTP error was treated as a valid production status');
  assert(!failedHttpPoll.feed.includes('Writing stale HTTP copy'), 'HTTP error kept stale production copy');

  // A newer automatic failure must not clear the busy state owned by a manual
  // retry that is still waiting for its status response.
  const heldManualRetry = makeQueuedStatus(restoredStatus, { held: true });
  const concurrentFailure = makeQueuedStatus({ detail: 'retry still warming' }, { status: 503 });
  statusScenario = 'queued';
  statusResponseQueue.push(heldManualRetry, concurrentFailure);
  await page.evaluate(() => {
    window.__adminSmokeManualRetry = retryProductionNow(document.getElementById('productionRetryBtn'));
  });
  await heldManualRetry.seen;
  await page.evaluate(() => { window.__adminSmokeConcurrentPoll = refreshFast(); });
  await concurrentFailure.seen;
  await concurrentFailure.done;
  await page.evaluate(() => window.__adminSmokeConcurrentPoll);
  const retryDuringConcurrentFailure = await page.evaluate(() => {
    const btn = document.getElementById('productionRetryBtn');
    return { busy: Boolean(btn && btn.disabled && btn.getAttribute('aria-busy') === 'true') };
  });
  assert(
    retryDuringConcurrentFailure.busy,
    'concurrent automatic failure cleared the busy state of an in-flight manual retry',
  );
  heldManualRetry.release();
  await heldManualRetry.done;
  await page.evaluate(() => window.__adminSmokeManualRetry);

  statusScenario = 'ok';
  failListenerRequests = true;
  await page.evaluate(() => refreshFast());
  const restoredPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
  }));
  assert(restoredPoll.label.endsWith('building ahead'), 'listener-request failure replaced healthy production state');
  assert(restoredPoll.feed.includes('Writing restored copy'), 'listener-request failure discarded healthy production copy');
  assert(!restoredPoll.feed.includes('Try again now'), 'listener-request failure falsely marked the producer desk offline');
  failListenerRequests = false;

  failHosts = true;
  await page.evaluate(() => { _hostsOk = false; });
  await page.evaluate(() => refreshFast());
  const hostsFailedPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
  }));
  assert(hostsFailedPoll.label.endsWith('building ahead'), 'hosts failure replaced healthy production state');
  assert(hostsFailedPoll.feed.includes('Writing restored copy'), 'hosts failure discarded healthy production copy');
  assert(!hostsFailedPoll.feed.includes('Try again now'), 'hosts failure falsely marked the producer desk offline');
  failHosts = false;

  statusPayload = {
    ...restoredStatus,
    production: { current: { label: 'Writing while requests hang', kind: 'banter' }, recent: [] },
  };
  await page.evaluate(() => {
    window.__adminSmokeHangPath = '/api/listener-requests';
    window.__adminSmokeRefreshPromise = refreshFast();
  });
  await page.waitForFunction(
    () => productionFeed.innerText.includes('Writing while requests hang') && window.__adminSmokeHangingFetches === 1,
    null,
    { timeout: 2000 },
  );
  await page.waitForFunction(() => window.__adminSmokeHangingFetches === 0, null, { timeout: 2000 });
  await page.evaluate(() => window.__adminSmokeRefreshPromise);
  const hangingListenerPoll = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
  }));
  assert(
    hangingListenerPoll.feed.includes('Writing while requests hang'),
    'never-settling listener request blocked authoritative status',
  );
  assert(!hangingListenerPoll.label.endsWith('update delayed'), 'listener timeout falsely marked status unavailable');

  statusPayload = {
    ...restoredStatus,
    production: { current: { label: 'Writing while hosts hang', kind: 'banter' }, recent: [] },
  };
  await page.evaluate(() => {
    window.__adminSmokeHangPath = '/api/hosts';
    _hostsOk = false;
    window.__adminSmokeRefreshPromise = refreshFast();
  });
  await page.waitForFunction(
    () => productionFeed.innerText.includes('Writing while hosts hang') && window.__adminSmokeHangingFetches === 1,
    null,
    { timeout: 2000 },
  );
  await page.waitForFunction(() => window.__adminSmokeHangingFetches === 0, null, { timeout: 2000 });
  await page.evaluate(() => window.__adminSmokeRefreshPromise);
  assert(
    await page.locator('#productionFeed').innerText().then((text) => text.includes('Writing while hosts hang')),
    'never-settling hosts request blocked authoritative status',
  );
  await page.evaluate(() => { window.__adminSmokeHangPath = ''; });

  statusScenario = 'queued';
  const staleSuccess = makeQueuedStatus({
    ...restoredStatus,
    production: { current: { label: 'Stale slow status', kind: 'banter' }, recent: [] },
  }, { held: true });
  const freshSuccess = makeQueuedStatus({
    ...restoredStatus,
    production: { current: { label: 'Newest fast status', kind: 'banter' }, recent: [] },
  });
  statusResponseQueue.push(staleSuccess, freshSuccess);
  await page.evaluate(() => { window.__adminSmokeOldRefresh = refreshFast(); });
  await staleSuccess.seen;
  await page.evaluate(() => { window.__adminSmokeNewRefresh = refreshFast(); });
  await freshSuccess.seen;
  await freshSuccess.done;
  await page.evaluate(() => window.__adminSmokeNewRefresh);
  staleSuccess.release();
  await staleSuccess.done;
  await page.evaluate(() => window.__adminSmokeOldRefresh);
  const afterStaleSuccess = await page.locator('#productionFeed').innerText();
  assert(afterStaleSuccess.includes('Newest fast status'), 'stale status success overwrote the newest response');
  assert(!afterStaleSuccess.includes('Stale slow status'), 'stale status success remained visible');

  const staleFailure = makeQueuedStatus({ detail: 'late outage' }, { status: 503, held: true });
  const successAfterFailure = makeQueuedStatus({
    ...restoredStatus,
    production: { current: { label: 'Healthy after stale failure', kind: 'banter' }, recent: [] },
  });
  statusResponseQueue.push(staleFailure, successAfterFailure);
  await page.evaluate(() => { window.__adminSmokeOldRefresh = refreshFast(); });
  await staleFailure.seen;
  await page.evaluate(() => { window.__adminSmokeNewRefresh = refreshFast(); });
  await successAfterFailure.seen;
  await successAfterFailure.done;
  await page.evaluate(() => window.__adminSmokeNewRefresh);
  staleFailure.release();
  await staleFailure.done;
  await page.evaluate(() => window.__adminSmokeOldRefresh);
  const afterStaleFailure = await page.evaluate(() => ({
    label: productionStateLabel.textContent,
    feed: productionFeed.innerText,
  }));
  assert(afterStaleFailure.feed.includes('Healthy after stale failure'), 'stale status failure displaced healthy state');
  assert(!afterStaleFailure.label.endsWith('update delayed'), 'stale status failure showed a false update-delayed state');

  await page.evaluate(() => {
    window.__adminSmokeToasts = [];
    window.toast = (message) => window.__adminSmokeToasts.push(message);
    updateStopState(false);
  });
  skipScenario = 'declined';
  await page.evaluate(() => doSkip(skipBtn));
  assert(
    await page.evaluate(() => window.__adminSmokeToasts.at(-1)) === 'Station paused by browser smoke',
    'declined skip showed success instead of the backend error',
  );
  const offlineCopy = await page.evaluate(() => offlineMsg());
  skipScenario = 'network';
  await page.evaluate(() => doSkip(skipBtn));
  assert(
    await page.evaluate(() => window.__adminSmokeToasts.at(-1)) === offlineCopy,
    'network-failed skip did not show the offline recovery message',
  );
  skipScenario = 'success';
  await page.evaluate(() => doSkip(skipBtn));
  assert(
    await page.evaluate(() => window.__adminSmokeToasts.at(-1)) === 'DJ handoff in progress — next segment queued.',
    'successful skip lost its confirmation',
  );
  skipScenario = 'bridged';
  await page.evaluate(() => doSkip(skipBtn));
  const bridgedSkipToast = await page.evaluate(() => window.__adminSmokeToasts.at(-1));
  assert(
    bridgedSkipToast === 'DJ handoff in progress — cueing the next segment.',
    `bridged skip falsely claimed playable runway: ${bridgedSkipToast}`,
  );
  assert(
    !bridgedSkipToast.toLowerCase().includes('queued')
      && !bridgedSkipToast.toLowerCase().includes('audible'),
    `bridged skip claimed queued or audible delivery: ${bridgedSkipToast}`,
  );
  skipScenario = 'success';
  await page.evaluate(() => doSkip(skipBtn));

  // Truthful handoff theater: success means the next segment is queued, not that
  // it is already audible. The skipping chip and queue row must stay honest.
  const handoffUi = await page.evaluate(() => {
    updateStopState(false);
    updateNow({ type: 'skipping', label: 'Skipping...', started: Date.now() / 1000, metadata: {} });
    renderProgramme({
      upcoming: [{
        id: 'admin-smoke-skip-next',
        type: 'music',
        label: 'Queued Next Segment Song',
        source_kind: 'local',
        source: 'rendered_queue',
        duration_ms: 180000,
      }],
      current_source: { kind: 'local', label: 'Local music' },
      playlist_source: { kind: 'local', label: 'Local music' },
      listeners: { active: 1 },
    });
    const skip = document.getElementById('skipBtn');
    const queueRow = document.querySelector('#programmeList tbody tr');
    return {
      toast: window.__adminSmokeToasts.at(-1),
      skipTitle: skip ? skip.getAttribute('title') : '',
      skipAria: skip ? skip.getAttribute('aria-label') : '',
      typeText: document.getElementById('nowType')?.textContent || '',
      typeAria: document.getElementById('nowType')?.getAttribute('aria-label') || '',
      nowTitle: document.getElementById('nowTitle')?.textContent || '',
      queueWhen: queueRow?.cells[0]?.textContent.trim() || '',
      queueTitle: queueRow?.cells[2]?.firstChild?.textContent.trim() || '',
    };
  });
  assert(handoffUi.skipTitle === 'Next segment', `skip control still says track: ${handoffUi.skipTitle}`);
  assert(
    handoffUi.skipAria === 'Skip to next segment',
    `skip control lost its segment aria-label: ${handoffUi.skipAria}`,
  );
  assert(handoffUi.typeText === 'Switching…', `skipping chip drifted: ${handoffUi.typeText}`);
  assert(handoffUi.typeAria === 'status: working', `skipping chip lost working status: ${handoffUi.typeAria}`);
  assert(
    handoffUi.nowTitle === 'Skipping...' && !handoffUi.nowTitle.includes('Queued Next Segment Song'),
    `skipping now-playing falsely presented the queued item as audible: ${handoffUi.nowTitle}`,
  );
  assert(
    handoffUi.queueWhen === 'next' && handoffUi.queueTitle === 'Queued Next Segment Song',
    `queued next segment was not shown as upcoming during handoff: ${JSON.stringify(handoffUi)}`,
  );
  assert(
    handoffUi.toast.includes('queued') && !handoffUi.toast.toLowerCase().includes('audible'),
    `skip toast claimed audibility instead of a queued handoff: ${handoffUi.toast}`,
  );

  const searchResponseQueue = [];
  const makeQueuedSearch = (body, { held = false } = {}) => {
    let markSeen;
    let release;
    let markDone;
    return {
      body,
      seen: new Promise((resolve) => { markSeen = resolve; }),
      releaseGate: held ? new Promise((resolve) => { release = resolve; }) : Promise.resolve(),
      done: new Promise((resolve) => { markDone = resolve; }),
      markSeen: () => markSeen(),
      release: () => { if (release) release(); },
      markDone: () => markDone(),
    };
  };
  await page.route('**/api/search?*', async (route) => {
    const response = searchResponseQueue.shift();
    assert(response, 'search response queue was empty');
    response.markSeen();
    await response.releaseGate;
    try {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(response.body) });
    } finally {
      response.markDone();
    }
  });
  const playlistSearchPage = (revision, title, hasMore = false) => ({
    revision,
    results: [{ id: `id-${title}`, index: 0, artist: 'Search Artist', title, display: title }],
    external: [],
    total: 1,
    offset: 0,
    limit: 5,
    has_more: hasMore,
    external_known_count: 0,
    external_offset: 0,
    external_limit: 5,
    external_has_more: false,
  });

  const lateSearch = makeQueuedSearch(playlistSearchPage(70, 'Late stale result'), { held: true });
  searchResponseQueue.push(lateSearch);
  await page.evaluate(() => {
    _playlistRevision = 70;
    _plPage = { ..._plPage, revision: 70 };
    si.value = 'vecchia';
    si.dispatchEvent(new Event('input', { bubbles: true }));
    clearTimeout(_searchTo);
    window.__adminSmokeLateSearch = doSearch();
  });
  await lateSearch.seen;
  await page.evaluate(() => adoptPlaylistRevision(71));
  lateSearch.release();
  await lateSearch.done;
  await page.evaluate(() => window.__adminSmokeLateSearch);
  const lateSearchState = await page.evaluate(() => ({
    query: si.value,
    text: searchResults.innerText,
    cached: _sR.map((row) => row.title),
  }));
  assert(lateSearchState.query === 'vecchia', 'playlist revision invalidation erased the typed search query');
  assert(lateSearchState.text.includes('Rotation changed') && lateSearchState.cached.length === 0,
    'late search response repopulated results after playlist revision invalidation');
  assert(!lateSearchState.text.includes('Late stale result'), 'late stale search result became actionable');

  const olderQuery = makeQueuedSearch(playlistSearchPage(71, 'Older query result'), { held: true });
  const newerQuery = makeQueuedSearch(playlistSearchPage(71, 'Newest query result'));
  searchResponseQueue.push(olderQuery, newerQuery);
  await page.evaluate(() => {
    si.value = 'prima';
    si.dispatchEvent(new Event('input', { bubbles: true }));
    clearTimeout(_searchTo);
    window.__adminSmokeOlderQuery = doSearch();
  });
  await olderQuery.seen;
  await page.evaluate(() => {
    si.value = 'nuova';
    si.dispatchEvent(new Event('input', { bubbles: true }));
    clearTimeout(_searchTo);
    window.__adminSmokeNewerQuery = doSearch();
  });
  await newerQuery.done;
  await page.evaluate(() => window.__adminSmokeNewerQuery);
  olderQuery.release();
  await olderQuery.done;
  await page.evaluate(() => window.__adminSmokeOlderQuery);
  const overlappingSearchState = await page.evaluate(() => ({
    query: si.value,
    text: searchResults.innerText,
    cached: _sR.map((row) => row.title),
  }));
  assert(overlappingSearchState.query === 'nuova' && overlappingSearchState.cached.join('|') === 'Newest query result',
    'older overlapping query overwrote the newest search ownership');
  assert(!overlappingSearchState.text.includes('Older query result'), 'older query remained visible after newer results');

  const firstPage = makeQueuedSearch(playlistSearchPage(71, 'First page result', true));
  const crossedPage = makeQueuedSearch(playlistSearchPage(72, 'Wrong revision page'));
  searchResponseQueue.push(firstPage, crossedPage);
  await page.evaluate(() => {
    si.value = 'pagina';
    si.dispatchEvent(new Event('input', { bubbles: true }));
    clearTimeout(_searchTo);
    return doSearch();
  });
  await firstPage.done;
  await page.evaluate(() => searchMore());
  await crossedPage.done;
  const crossedPageState = await page.evaluate(() => ({
    query: si.value,
    text: searchResults.innerText,
    cached: _sR.map((row) => row.title),
  }));
  assert(crossedPageState.query === 'pagina' && crossedPageState.cached.length === 0,
    'cross-revision pagination retained mixed search rows');
  assert(crossedPageState.text.includes('Rotation changed'), 'cross-revision pagination gave no search-again recovery');
  assert(!crossedPageState.text.includes('Wrong revision page'), 'cross-revision page became actionable');
  await page.unroute('**/api/search?*');

  let nextTargetScenario = 'success';
  const nextTargetRequests = [];
  await page.route('**/api/playlist/move_to_next', async (route) => {
    const submittedTarget = route.request().postDataJSON();
    nextTargetRequests.push(submittedTarget);
    if (nextTargetScenario === 'stale') {
      await route.fulfill({
        status: 409,
        contentType: 'application/json',
        body: JSON.stringify({ ok: false, reason: 'stale_playlist', error: 'Rotation changed — search again.' }),
      });
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ ok: true, moved: 'Fresh target', playlist_revision: submittedTarget.revision + 1 }),
    });
  });
  const freshTargetState = await page.evaluate(() => {
    window.__adminSmokeOriginalRefreshFast = refreshFast;
    refreshFast = async () => {};
    window.__adminSmokeToasts = [];
    _playlistRevision = 80;
    _plFilter = '';
    updatePl([
      { id: 'fresh-target-id', artist: 'Fresh Artist', title: 'Fresh target', display: 'Fresh target', source: 'local' },
    ], { total: 1, offset: 0, limit: 1, has_more: false, revision: 80 }, true);
    const button = document.querySelector('[data-playlist-action="next"]');
    const target = playlistTargetFromElement(button);
    window.__adminSmokeFreshNext = moveNext(button);
    return {
      hasButton: Boolean(button),
      row: button?.closest('.pl-row')?.dataset || null,
      target: target ? { revision: target.revision, index: target.index, id: target.id } : null,
    };
  });
  assert(freshTargetState.target?.id === 'fresh-target-id',
    `fresh playlist row did not expose a complete guarded target: ${JSON.stringify(freshTargetState)}`);
  await page.evaluate(() => window.__adminSmokeFreshNext);
  assert(
    JSON.stringify(nextTargetRequests[0]) === JSON.stringify({ revision: 80, index: 0, id: 'fresh-target-id' }),
    `fresh playlist Next posted the wrong target contract: ${JSON.stringify(nextTargetRequests[0])}`,
  );
  assert(
    await page.evaluate(() => window.__adminSmokeToasts.at(-1)) === 'Queued next: Fresh target',
    'fresh playlist Next lost its success confirmation',
  );
  assert(
    await page.locator('.pl-row').getAttribute('data-revision') === '81',
    'successful playlist Next left actionable rows on the submitted revision',
  );
  await page.evaluate(() => moveNext(document.querySelector('[data-playlist-action="next"]')));
  assert(
    JSON.stringify(nextTargetRequests[1]) === JSON.stringify({ revision: 81, index: 0, id: 'fresh-target-id' }),
    `immediate second playlist Next did not adopt the success revision: ${JSON.stringify(nextTargetRequests[1])}`,
  );
  assert(await page.locator('.pl-row').getAttribute('data-revision') === '82',
    'second playlist Next did not advance the rendered row revision');

  nextTargetScenario = 'stale';
  await page.evaluate(() => {
    window.__adminSmokeToasts = [];
    si.value = 'keep this query';
    _plFilter = '';
    _searchQuery = si.value;
    _sR = [{ id: 'cached-result-id', index: 0, artist: 'Cached Artist', title: 'Cached target', display: 'Cached target' }];
    _sPage = { revision: 82, total: 1, offset: 0, limit: 5, has_more: false };
    renderSearchResults(si.value);
    updatePl([
      { id: 'stale-row-id', artist: 'Stale Artist', title: 'Stale row', display: 'Stale row', source: 'local' },
    ], { total: 1, offset: 0, limit: 1, has_more: false, revision: 82 }, true);
    return moveNext(document.querySelector('[data-playlist-action="next"]'));
  });
  const staleRowAction = await page.evaluate(() => ({
    query: si.value,
    searchText: searchResults.innerText,
    cachedResults: _sR.length,
    toasts: [...window.__adminSmokeToasts],
  }));
  assert(
    JSON.stringify(nextTargetRequests[2]) === JSON.stringify({ revision: 82, index: 0, id: 'stale-row-id' }),
    `stale playlist Next posted the wrong target contract: ${JSON.stringify(nextTargetRequests[2])}`,
  );
  assert(staleRowAction.toasts.at(-1) === 'Rotation changed — search again.',
    'stale playlist Next hid the backend recovery message');
  assert(!staleRowAction.toasts.some((message) => message.startsWith('Queued next:')),
    'stale playlist Next showed a false success toast');
  assert(staleRowAction.query === 'keep this query' && staleRowAction.cachedResults === 0
      && staleRowAction.searchText.includes('Rotation changed'),
    'stale playlist Next left a cached action or erased the typed query');

  await page.evaluate(() => {
    window.__adminSmokeToasts = [];
    _sR = [{ id: 'stale-search-id', index: 4, artist: 'Search Artist', title: 'Stale search', display: 'Stale search' }];
    _sPage = { revision: 82, total: 5, offset: 0, limit: 5, has_more: false };
    renderSearchResults(si.value);
    return addTr(0);
  });
  const staleSearchAction = await page.evaluate(() => ({
    query: si.value,
    searchText: searchResults.innerText,
    cachedResults: _sR.length,
    toasts: [...window.__adminSmokeToasts],
  }));
  assert(
    JSON.stringify(nextTargetRequests[3]) === JSON.stringify({ revision: 82, index: 4, id: 'stale-search-id' }),
    `stale search Next posted the wrong target contract: ${JSON.stringify(nextTargetRequests[3])}`,
  );
  assert(staleSearchAction.toasts.at(-1) === 'Rotation changed — search again.',
    'stale search Next hid the backend recovery message');
  assert(!staleSearchAction.toasts.some((message) => message.startsWith('Queued next:')),
    'stale search Next showed a false success toast');
  assert(staleSearchAction.query === 'keep this query' && staleSearchAction.cachedResults === 0
      && staleSearchAction.searchText.includes('Rotation changed'),
    'stale search Next left a cached action or erased the typed query');
  await page.evaluate(() => {
    refreshFast = window.__adminSmokeOriginalRefreshFast;
    delete window.__adminSmokeOriginalRefreshFast;
  });
  await page.unroute('**/api/playlist/move_to_next');

  const playlistPageQueue = [];
  const makeQueuedPlaylistPage = (body, { held = false } = {}) => {
    let markSeen;
    let release;
    let markDone;
    return {
      body,
      seen: new Promise((resolve) => { markSeen = resolve; }),
      releaseGate: held ? new Promise((resolve) => { release = resolve; }) : Promise.resolve(),
      done: new Promise((resolve) => { markDone = resolve; }),
      markSeen: () => markSeen(),
      release: () => { if (release) release(); },
      markDone: () => markDone(),
    };
  };
  await page.route('**/api/playlist?*', async (route) => {
    const response = playlistPageQueue.shift();
    assert(response, 'playlist-page response queue was empty');
    response.markSeen();
    await response.releaseGate;
    try {
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(response.body) });
    } finally {
      response.markDone();
    }
  });
  const staleTailPage = makeQueuedPlaylistPage({
    revision: 90,
    tracks: [{ id: 'stale-tail', artist: 'Old', title: 'Stale tail', display: 'Stale tail', source: 'local' }],
    total: 3,
    offset: 2,
    limit: 80,
    has_more: false,
  }, { held: true });
  const freshFirstPage = makeQueuedPlaylistPage({
    revision: 91,
    tracks: [{ id: 'fresh-page', artist: 'New', title: 'Fresh page', display: 'Fresh page', source: 'local' }],
    total: 1,
    offset: 0,
    limit: 80,
    has_more: false,
  });
  playlistPageQueue.push(staleTailPage, freshFirstPage);
  await page.evaluate(() => {
    adoptAuthoritativePlaylistRevision(90);
    updatePl([
      { id: 'old-0', artist: 'Old', title: 'Old zero', display: 'Old zero', source: 'local' },
      { id: 'old-1', artist: 'Old', title: 'Old one', display: 'Old one', source: 'local' },
    ], { total: 3, offset: 0, limit: 2, has_more: true, revision: 90 }, true);
    window.__adminSmokeLoadMore = loadMorePlaylist();
  });
  await staleTailPage.seen;
  await page.evaluate(() => {
    adoptAuthoritativePlaylistRevision(91);
    updatePl([
      { id: 'fresh-page', artist: 'New', title: 'Fresh page', display: 'Fresh page', source: 'local' },
    ], { total: 1, offset: 0, limit: 1, has_more: false, revision: 91 }, true);
  });
  staleTailPage.release();
  await staleTailPage.done;
  await freshFirstPage.done;
  await page.evaluate(() => window.__adminSmokeLoadMore);
  const loadMoreRaceState = await page.evaluate(() => ({
    revision: _plPage.revision,
    titles: _plRows.map((row) => row.title),
  }));
  assert(loadMoreRaceState.revision === 91 && loadMoreRaceState.titles.join('|') === 'Fresh page',
    `stale playlist page contaminated the authoritative cache: ${JSON.stringify(loadMoreRaceState)}`);
  await page.unroute('**/api/playlist?*');

  const priorActiveTab = await page.evaluate(() => _activeTab);
  statusScenario = 'success';
  statusPayload = {
    ...restoredStatus,
    playlist: [{ id: 'restart-row', artist: 'Restart', title: 'Fresh process', display: 'Fresh process', source: 'local' }],
    playlist_page: { total: 1, offset: 0, limit: 1, has_more: false, revision: 1 },
  };
  await page.evaluate(() => {
    _activeTab = 'rotazione';
    _playlistRevision = 300;
    _plPage = { total: 1, offset: 0, limit: 1, has_more: false, revision: 300 };
    si.value = 'keep restart query';
    _searchQuery = si.value;
    _sR = [{ id: 'pre-restart', index: 0, artist: 'Old', title: 'Before restart', display: 'Before restart' }];
    _sPage = { revision: 300, total: 1, offset: 0, limit: 5, has_more: false };
    renderSearchResults(si.value);
    return refreshFast();
  });
  const restartRevisionState = await page.evaluate(() => ({
    revision: currentPlaylistRevision(),
    pageRevision: _plPage.revision,
    titles: _plRows.map((row) => row.title),
    query: si.value,
    cachedResults: _sR.length,
    searchText: searchResults.innerText,
  }));
  assert(restartRevisionState.revision === 1 && restartRevisionState.pageRevision === 1
      && restartRevisionState.titles.join('|') === 'Fresh process',
    `authoritative post-restart status was rejected as a lower revision: ${JSON.stringify(restartRevisionState)}`);
  assert(restartRevisionState.query === 'keep restart query' && restartRevisionState.cachedResults === 0
      && restartRevisionState.searchText.includes('Rotation changed'),
    'post-restart revision reset did not invalidate stale search actions while preserving the query');
  await page.evaluate((activeTab) => { _activeTab = activeTab; }, priorActiveTab);

  const sessionEstimateStates = await page.evaluate(() => {
    const render = (consumption) => {
      updateEngineRoom({ listeners: { active: 0, peak: 0 }, consumption, produced_log: [] }, {});
      return {
        text: engineRuntime.innerText,
        estimates: document.querySelectorAll('#apiCostEl').length,
      };
    };
    return {
      ttsOnly: render({ api_calls: 0, tts_characters: 42, api_cost_estimate_usd: 0.25 }),
      idle: render({ api_calls: 0, tts_characters: 0, api_cost_estimate_usd: 0 }),
      unknownTts: render({ api_calls: 0, tts_characters: 42, api_cost_estimate_usd: null }),
    };
  });
  assert(sessionEstimateStates.ttsOnly.text.includes('AI calls: 0'), 'TTS-only session lost the zero AI-call fact');
  assert(sessionEstimateStates.ttsOnly.text.includes('TTS characters: 42'), 'TTS-only session hid paid characters');
  assert(sessionEstimateStates.ttsOnly.text.includes('Session estimate: <$1 est'), 'TTS-only session hid the session estimate');
  assert(sessionEstimateStates.ttsOnly.estimates === 1, 'TTS-only session rendered more than one session estimate');
  assert(!sessionEstimateStates.idle.text.includes('TTS characters:'), 'idle refresh kept stale TTS characters');
  assert(!sessionEstimateStates.idle.text.includes('Session estimate:'), 'idle refresh kept a stale session estimate');
  assert(sessionEstimateStates.idle.estimates === 0, 'idle refresh kept a stale estimate element');
  assert(sessionEstimateStates.unknownTts.text.includes('Session estimate: —'), 'unknown TTS cost did not use the existing dash');
  assert(sessionEstimateStates.unknownTts.estimates === 1, 'unknown TTS cost lost its session estimate element');

  await page.unroute('**/status*');
  await page.unroute('**/api/listener-requests');
  await page.unroute('**/api/hosts');
  await page.unroute('**/api/skip');

  let recoveryCapabilities = 'available';
  let recoverySetup = 'available';
  await page.route('**/api/capabilities', async (route) => {
    if (recoveryCapabilities === 'failure') {
      await route.abort();
      return;
    }
    const capabilities = recoveryCapabilities === 'available'
      ? { charts_reload: true, jamendo: false }
      : { charts_reload: false, jamendo: false };
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ capabilities }) });
  });
  await page.route('**/api/setup/status', async (route) => {
    if (recoverySetup === 'failure') {
      await route.abort();
      return;
    }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(liveSetup) });
  });

  await page.evaluate((status) => {
    _plRows = [];
    _caps = null;
    _capsState = 'checking';
    _st = {
      ...status,
      golden_path: { stage: 'needs_music_source', detail: 'Set a music source from setup.' },
    };
    updateEmptyPoolRecovery();
  }, restoredStatus);
  const checkingRecovery = await page.evaluate(() => ({
    text: emptyPoolRecoveryText.textContent,
    libraryHidden: emptyPoolLibraryBtn.hidden,
    setupHidden: emptyPoolSetupBtn.hidden,
  }));
  assert(checkingRecovery.text.includes('Checking available music sources'), 'empty pool claimed no source before capabilities arrived');
  assert(checkingRecovery.libraryHidden && !checkingRecovery.setupHidden, 'checking recovery did not offer setup without a false import action');

  recoveryCapabilities = 'available';
  recoverySetup = 'failure';
  await page.evaluate(() => refreshSlow());
  const availableRecovery = await page.evaluate(() => ({
    text: emptyPoolRecoveryText.textContent,
    libraryHidden: emptyPoolLibraryBtn.hidden,
    setupHidden: emptyPoolSetupBtn.hidden,
    sourceGroupHidden: sourceImportGroup.hidden,
  }));
  assert(!availableRecovery.libraryHidden && availableRecovery.setupHidden && !availableRecovery.sourceGroupHidden,
    'capability success waited for setup status before exposing recovery');
  assert(availableRecovery.text.includes('Library tools'), 'available source recovery lost its Library tools guidance');

  recoveryCapabilities = 'none';
  recoverySetup = 'available';
  await page.evaluate((status) => {
    _caps = null;
    _capsState = 'checking';
    _st = {
      ...status,
      golden_path: { stage: 'needs_music_source', detail: 'Set a music source from setup.' },
    };
    return refreshSlow();
  }, restoredStatus);
  const noSourceRecovery = await page.evaluate(() => ({
    text: emptyPoolRecoveryText.textContent,
    libraryHidden: emptyPoolLibraryBtn.hidden,
    setupHidden: emptyPoolSetupBtn.hidden,
    sourceGroupDisplay: getComputedStyle(sourceImportGroup).display,
  }));
  assert(noSourceRecovery.text.includes('Set a music source from setup.'), 'no-source recovery lost actionable golden-path guidance');
  assert(noSourceRecovery.libraryHidden && !noSourceRecovery.setupHidden, 'no-source recovery exposed the wrong action');
  assert(noSourceRecovery.sourceGroupDisplay === 'none', 'unavailable source tools left an empty labelled row');

  recoveryCapabilities = 'failure';
  await page.evaluate((status) => {
    _caps = null;
    _capsState = 'checking';
    _st = status;
    return refreshSlow();
  }, restoredStatus);
  const firstCapabilityFailure = await page.evaluate(() => ({
    text: emptyPoolRecoveryText.textContent,
    libraryHidden: emptyPoolLibraryBtn.hidden,
    setupHidden: emptyPoolSetupBtn.hidden,
  }));
  assert(firstCapabilityFailure.text.includes('Could not check available music sources'), 'first capability failure claimed no source');
  assert(firstCapabilityFailure.libraryHidden && !firstCapabilityFailure.setupHidden, 'capability failure hid every recovery route');

  recoveryCapabilities = 'available';
  await page.evaluate((status) => {
    _caps = null;
    _capsState = 'checking';
    _st = status;
    return refreshSlow();
  }, restoredStatus);
  recoveryCapabilities = 'failure';
  await page.evaluate(() => refreshSlow());
  const retainedCapabilityRecovery = await page.evaluate(() => ({
    libraryHidden: emptyPoolLibraryBtn.hidden,
    setupHidden: emptyPoolSetupBtn.hidden,
    sourceGroupHidden: sourceImportGroup.hidden,
  }));
  assert(!retainedCapabilityRecovery.libraryHidden && retainedCapabilityRecovery.setupHidden && !retainedCapabilityRecovery.sourceGroupHidden,
    'later capability failure discarded the last known recovery action');

  const stoppedRecovery = await page.evaluate((status) => {
    _plRows = [];
    _caps = { capabilities: { charts_reload: true, jamendo: false } };
    _capsState = 'ready';
    _st = status;
    updateEmptyPoolRecovery();
    updateStopState(true);
    const libraryButton = document.getElementById('emptyPoolLibraryBtn');
    libraryButton.click();
    const library = {
      inert: libraryButton.inert,
      aria: libraryButton.getAttribute('aria-disabled'),
      opened: document.getElementById('libraryTools').open,
    };
    _caps = { capabilities: { charts_reload: false, jamendo: false } };
    _st = {
      ...status,
      golden_path: { stage: 'needs_music_source', detail: 'Set a music source from setup.' },
    };
    updateEmptyPoolRecovery();
    const setupButton = document.getElementById('emptyPoolSetupBtn');
    setupButton.click();
    const setup = {
      inert: setupButton.inert,
      aria: setupButton.getAttribute('aria-disabled'),
      opened: document.getElementById('setupGroup').open,
    };
    updateStopState(false);
    return { library, setup };
  }, restoredStatus);
  assert(!stoppedRecovery.library.inert && stoppedRecovery.library.aria === null && stoppedRecovery.library.opened,
    'empty-pool Library tools recovery was inert while stopped');
  assert(!stoppedRecovery.setup.inert && stoppedRecovery.setup.aria === null && stoppedRecovery.setup.opened,
    'empty-pool setup recovery was inert while stopped');

  await page.unroute('**/api/capabilities');
  await page.unroute('**/api/setup/status');

  // The empty-pool "Open setup" recovery above navigated to the setup tab.
  // While First Listen entry is still required (this smoke runs against a
  // fresh install), that tab is one opaque journey surface: the producer
  // deck — console and tab bar — steps aside, and the dedicated Station
  // controls escape in the header is the operator's way back to the desk.
  // Assert that contract, then leave the journey the way the operator does,
  // so the desk assertions below run against a visible console again.
  const firstListenShell = await page.evaluate(() => {
    const deck = document.querySelector('.mmr-deck');
    const escape = document.querySelector('.first-listen-station-controls');
    return {
      entry: document.body.dataset.firstListenEntry || null,
      activeTab: document.body.dataset.activeAdminTab || null,
      deckHidden: Boolean(deck) && getComputedStyle(deck).display === 'none',
      escapeVisible: Boolean(escape) && getComputedStyle(escape).display !== 'none',
    };
  });
  assert(firstListenShell.entry === 'required' && firstListenShell.activeTab === 'setup',
    `empty-pool setup recovery did not open the required First Listen journey: ${JSON.stringify(firstListenShell)}`);
  assert(firstListenShell.deckHidden, 'required First Listen journey left the producer deck competing with the setup surface');
  assert(firstListenShell.escapeVisible, 'required First Listen journey lost its Station controls escape');
  await page.locator('.first-listen-station-controls').click();
  await page.waitForFunction(() => document.body.dataset.activeAdminTab === 'scaletta', null, { timeout: 5000 });
  const escapedShell = await page.evaluate(() => {
    const deck = document.querySelector('.mmr-deck');
    const rotationTab = document.getElementById('tab-rotazione');
    return {
      deckVisible: Boolean(deck) && getComputedStyle(deck).display !== 'none',
      rotationTabVisible: Boolean(rotationTab) && getComputedStyle(rotationTab).display !== 'none',
    };
  });
  assert(escapedShell.deckVisible && escapedShell.rotationTabVisible,
    'the Station controls escape did not restore the producer desk tab bar');

  const boundaryImaging = await exerciseBoundaryImaging();
  const macFlow = await exerciseMacFlow();

  const stoppedControls = await page.evaluate(() => {
    updateStopState(true);
    const airNext = document.querySelector('.mmr-console-triggers .a-trigger');
    const skip = document.getElementById('skipBtn');
    const quickAction = [...document.querySelectorAll('.quick-actions .btn-chip')]
      .find((button) => button.textContent.includes('Fewer banter'));
    airNext.focus();
    const airNextFocused = document.activeElement === airNext;
    skip.focus();
    const skipFocused = document.activeElement === skip;
    updateNow({ type: 'stopped', label: 'Session stopped', started: Date.now() / 1000, metadata: {} });
    return {
      airNextInert: airNext.inert,
      airNextAria: airNext.getAttribute('aria-disabled'),
      airNextFocused,
      skipInert: skip.inert,
      skipAria: skip.getAttribute('aria-disabled'),
      skipFocused,
      quickInert: quickAction.inert,
      quickAria: quickAction.getAttribute('aria-disabled'),
      resumeDisabled: document.getElementById('resumeBtn').disabled,
      resumeInert: document.getElementById('resumeBtn').inert,
      stoppedElapsed: document.getElementById('nowElapsed').textContent,
    };
  });
  assert(
    stoppedControls.airNextInert && stoppedControls.skipInert && stoppedControls.quickInert,
    'stopped producer controls stayed interactive',
  );
  assert(
    stoppedControls.airNextAria === 'true' && stoppedControls.skipAria === 'true' && stoppedControls.quickAria === 'true',
    'stopped controls lost aria-disabled',
  );
  assert(!stoppedControls.airNextFocused, 'a disabled Air Next control remained keyboard-focusable');
  assert(!stoppedControls.skipFocused, 'a stopped Next-track control remained keyboard-focusable');
  assert(!stoppedControls.resumeDisabled && !stoppedControls.resumeInert, 'Start was disabled with the producer actions');
  assert(stoppedControls.stoppedElapsed === '—', 'the synthetic stopped segment restarted the elapsed timer');

  const dynamicControl = await page.evaluate(async () => {
    const host = document.createElement('div');
    const button = document.createElement('button');
    button.className = 'btn-util';
    button.textContent = 'Dynamic setup action';
    host.appendChild(button);
    document.body.appendChild(host);
    await new Promise((resolve) => queueMicrotask(resolve));
    const stopped = { inert: button.inert, aria: button.getAttribute('aria-disabled') };
    button.disabled = true;
    updateStopState(false);
    const resumed = { inert: button.inert, disabled: button.disabled, aria: button.getAttribute('aria-disabled') };
    host.remove();
    return { stopped, resumed };
  });
  assert(dynamicControl.stopped.inert && dynamicControl.stopped.aria === 'true', 'dynamic stopped control escaped synchronization');
  assert(!dynamicControl.resumed.inert, 'dynamic control stayed inert after resume');
  assert(dynamicControl.resumed.disabled, 'resume overwrote an independent capability-disabled state');
  assert(dynamicControl.resumed.aria === 'true', 'independently disabled control lost aria-disabled on resume');

  const resumedControls = await page.evaluate(() => {
    const airNext = document.querySelector('.mmr-console-triggers .a-trigger');
    const skip = document.getElementById('skipBtn');
    const quickAction = [...document.querySelectorAll('.quick-actions .btn-chip')]
      .find((button) => button.textContent.includes('Fewer banter'));
    return {
      airNextInert: airNext.inert,
      airNextAria: airNext.getAttribute('aria-disabled'),
      skipInert: skip.inert,
      skipAria: skip.getAttribute('aria-disabled'),
      quickInert: quickAction.inert,
      quickAria: quickAction.getAttribute('aria-disabled'),
    };
  });
  assert(
    !resumedControls.airNextInert && !resumedControls.skipInert && !resumedControls.quickInert,
    'resume did not restore producer controls',
  );
  assert(
    resumedControls.airNextAria === null && resumedControls.skipAria === null && resumedControls.quickAria === null,
    'resume left stale aria-disabled',
  );

  await page.locator('#tab-rotazione').click();
  await page.waitForFunction(
    () => getComputedStyle(document.getElementById('rotation-pool')).display !== 'none',
    null,
    { timeout: 2000 },
  );

  const localLibrary = await page.evaluate(() => {
    renderLocalLibraryStatus({
      complete: true, active: 3, files_found: 4, added: 1, removed: 1,
      ignored: {unsupported_format: 1},
      finished_at: Date.now() / 1000,
      roots: ['/data/music'],
    });
    const issues = {complete: false, active: 2, roots: ['/data/music']};
    const missing = {
      complete: false, active: 0, files_found: 0,
      folder_missing: true, roots: ['/media/mammamiradio'],
    };
    const unreadable = {complete: false, active: 0, files_found: 0, roots: ['/media/crate']};
    return {
      label: document.getElementById('localSourceLabel').textContent,
      detail: document.getElementById('localSourceDetail').textContent,
      whiteSpace: getComputedStyle(document.getElementById('localSourceDetail')).whiteSpace,
      scan: document.getElementById('localSourceScanBtn').textContent,
      uploadControls: document.querySelectorAll('#localSourceRow input[type="file"], #localSourceRow [data-action="delete"]').length,
      scanning: localLibraryPresentation({in_progress: true, roots: ['/data/music']}),
      issues: localLibraryPresentation(issues),
      issueToast: localLibraryScanToast(issues),
      missing: localLibraryPresentation(missing),
      missingToast: localLibraryScanToast(missing),
      unreadable: localLibraryPresentation(unreadable),
      unreadableToast: localLibraryScanToast(unreadable),
    };
  });
  assert(localLibrary.label.includes('3 tracks'), 'local library row did not report active tracks');
  assert(localLibrary.detail.startsWith('Add files in /data/music.'),
    `local library row did not lead with the music place: ${localLibrary.detail}`);
  assert(localLibrary.detail.split('\n').length === 2
      && localLibrary.detail.split('\n')[0] === 'Add files in /data/music.',
    'local library place and state did not render on separate lines');
  assert(localLibrary.whiteSpace === 'pre-line', 'local library detail did not preserve the place line break');
  assert(localLibrary.detail.includes('4 files found') && localLibrary.detail.includes('3 active')
      && localLibrary.detail.includes('Joins the current rotation'),
    `local library row hid scan counts: ${localLibrary.detail}`);
  assert(localLibrary.scanning.label === 'Scanning local music'
      && localLibrary.scanning.detail === 'Add files in /data/music.',
    'a running scan buried the music place');
  assert(localLibrary.scan === 'Scan now' && localLibrary.uploadControls === 0,
    'local library row lost its explicit scan action; local library row rebuilt upload/delete controls');
  assert(localLibrary.issues.state === 'degraded' && localLibrary.issues.detail.includes('Existing tracks kept')
      && localLibrary.issues.detail.includes('Scan now'), 'incomplete scan lost its recovery');
  assert(localLibrary.issueToast.includes('Existing tracks kept') && localLibrary.issueToast.includes('Scan now'),
    'incomplete scan toast lost its recovery');
  assert(localLibrary.missing.state === 'blocked'
      && localLibrary.missing.label === 'Local music · folder missing'
      && localLibrary.missing.detail.startsWith('Add files in Media → mammamiradio.')
      && localLibrary.missing.detail.includes('That folder is not there yet. Add a song, then Scan now.'),
    'a missing music folder was described as an incomplete scan');
  assert(localLibrary.missingToast === 'That folder is not there yet. Add a song, then Scan now.',
    'Scan now toast did not match the missing-folder card');
  assert(localLibrary.unreadable.state === 'degraded'
      && !localLibrary.unreadable.detail.includes('folder is not there')
      && !localLibrary.unreadable.detail.includes('Existing tracks kept'),
    'an unreadable music folder was mislabeled missing');
  assert(!localLibrary.unreadableToast.includes('folder is not there')
      && !localLibrary.unreadableToast.includes('Existing tracks kept'),
    'an unreadable scan toast was mislabeled missing');

  for (const width of [320, 375, 414, 600, 768]) {
    await page.setViewportSize({ width, height: 900 });
    const geometry = await page.evaluate(() => {
      _st.heading = { active: true, id: 'browser-smoke-hunt' };
      updatePl([
        {
          id: 'browser-smoke-normal',
          artist: 'Artista del test',
          title: 'Titolo lungo della traccia normale per provare la larghezza disponibile',
          display: 'Titolo lungo della traccia normale per provare la larghezza disponibile',
          source: 'classic',
          year: 1984,
          preference: 1,
        },
        {
          id: 'browser-smoke-hunt',
          artist: 'Artista Record Hunt',
          title: 'Una traccia Record Hunt con molti metadati e una preferenza attiva',
          display: 'Una traccia Record Hunt con molti metadati e una preferenza attiva',
          source: 'jamendo',
          year: 1994,
          heading_id: 'browser-smoke-hunt',
          preference: -1,
        },
      ], { total: 2, offset: 0, limit: 2, has_more: false }, true);
      _sR=[{artist:'Artista molto lungo',title:'Titolo di ricerca abbastanza lungo da occupare due righe senza separarsi dalla sua azione'}];
      _sExt=[];
      renderSearchResults('titolo');
      updateNow({
        type: 'music',
        label: 'Un titolo molto lungo per verificare che il nome della canzone non venga tagliato sul telefono',
        started: Date.now() / 1000,
        duration_sec: 300,
        metadata: { artist: 'Artista con un nome particolarmente lungo' },
      });
      renderProduction({
        session_stopped: false,
        listeners: { active: 1 },
        now_streaming: { type: 'music' },
        production: {
          current: { label: 'Writing a particularly detailed host break for the next transition', kind: 'banter' },
          recent: [{ label: 'Previous production update remains readable', kind: 'news_flash', ok: true }],
        },
      });
      // Exercise the fallback's entry render independently of whichever poll
      // scenario preceded this responsive-layout check.
      _productionUnavailable = false;
      renderProductionUnavailable();
      const recoveryLabel = document.querySelector('.prod-unavailable .prod-label');
      const visible = (element) => {
        const style = getComputedStyle(element);
        const rect = element.getBoundingClientRect();
        return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 0 && rect.height > 0;
      };
      const controlGeometry = (element, labelElement = element) => {
        const rect = element.getBoundingClientRect();
        return {
          id: element.id,
          text: element.textContent.trim(),
          label: (element.getAttribute('aria-label') || element.getAttribute('title') || element.textContent).trim(),
          visible: visible(element),
          width: rect.width,
          height: rect.height,
          textFits: labelElement.scrollWidth <= labelElement.clientWidth + 1
            && labelElement.scrollHeight <= labelElement.clientHeight + 1,
        };
      };
      const catalogue = [...document.querySelectorAll('#plBody .pl-row')].map((row) => {
        const rowRect = row.getBoundingClientRect();
        const title = row.querySelector('.pl-t');
        const metadata = row.querySelector('.pl-meta');
        const controls = [...row.querySelectorAll('.pl-check-hit, .pl-pref, .pl-a .pl-btn, .pl-ban')];
        return {
          rowWidth: row.clientWidth,
          rowScrollWidth: row.scrollWidth,
          titleWidth: title?.getBoundingClientRect().width || 0,
          titleVisible: title ? visible(title) : false,
          metadataText: metadata?.innerText || '',
          metadataVisible: metadata ? visible(metadata) : false,
          gripVisible: visible(row.querySelector('.pl-grip')),
          controls: controls.map((element) => controlGeometry(element)),
          clippedControls: controls
            .filter((element) => {
              const rect = element.getBoundingClientRect();
              return rect.left < rowRect.left - 0.5
                || rect.right > rowRect.right + 0.5
                || rect.top < rowRect.top - 0.5
                || rect.bottom > rowRect.bottom + 0.5;
            })
            .map((element) => element.className),
        };
      });
      const overflow = [...document.querySelectorAll('body *')].filter((element) => {
        if (!visible(element)) return false;
        const rect = element.getBoundingClientRect();
        return rect.left < -0.5 || rect.right > innerWidth + 0.5;
      }).map((element) => ({ tag: element.tagName, id: element.id, className: String(element.className) }));
      const searchRows=[...document.querySelectorAll('.sr-row')].map((row)=>{const r=row.getBoundingClientRect(),a=row.querySelector('.sr-add').getBoundingClientRect();return{overflow:row.scrollWidth>row.clientWidth+1,actionInside:a.left>=r.left-.5&&a.right<=r.right+.5,actionSize:[a.width,a.height]}});
      const poolStyle=getComputedStyle(document.getElementById('plBody'));
      const airNext = [...document.querySelectorAll('.mmr-console-triggers .a-trigger')]
        .map((element) => controlGeometry(element, element.querySelector('.lb')));
      updateStopState(false);
      const coreTransport = [skipBtn, stopBtn].map((element) => controlGeometry(element));
      updateStopState(true);
      coreTransport.push(controlGeometry(resumeBtn));
      updateStopState(false);
      return {
        documentClientWidth: document.documentElement.clientWidth,
        documentScrollWidth: document.documentElement.scrollWidth,
        overflow,
        airNext,
        coreTransport,
        catalogue,
        searchRows,
        pool:{maxHeight:poolStyle.maxHeight,overflowY:poolStyle.overflowY},
        titleFits: nowTitle.scrollWidth <= nowTitle.clientWidth,
        productionFits: productionFeed.scrollWidth <= productionFeed.clientWidth,
        recoveryFits: recoveryLabel.scrollHeight <= recoveryLabel.clientHeight + 1,
      };
    });
    assert(geometry.documentScrollWidth <= geometry.documentClientWidth, `${width}px page acquired horizontal scroll`);
    assert(geometry.overflow.length === 0, `${width}px viewport clipped ${JSON.stringify(geometry.overflow)}`);
    assert(
      geometry.titleFits && geometry.productionFits && geometry.recoveryFits,
      `${width}px console text clipped internally`,
    );
    assert(geometry.catalogue.length === 2, `${width}px catalogue fixture did not render two rows`);
    assert(
      geometry.catalogue.every((row) => row.rowScrollWidth <= row.rowWidth + 1),
      `${width}px catalogue row acquired internal horizontal overflow: ${JSON.stringify(geometry.catalogue)}`,
    );
    assert(
      geometry.catalogue.every((row) => row.titleVisible && row.titleWidth >= 48),
      `${width}px catalogue title collapsed: ${JSON.stringify(geometry.catalogue)}`,
    );
    assert(
      geometry.catalogue.every((row) => row.metadataVisible && row.metadataText),
      `${width}px catalogue metadata disappeared: ${JSON.stringify(geometry.catalogue)}`,
    );
    assert(
      geometry.catalogue.every((row) => row.clippedControls.length === 0),
      `${width}px catalogue control escaped its row: ${JSON.stringify(geometry.catalogue)}`,
    );
    assert(
      geometry.catalogue.every((row) => !row.gripVisible && row.controls.length === 5
        && row.controls.every((control) => control.visible && control.width >= 44 && control.height >= 44)),
      `${width}px catalogue controls lost visibility or touch size: ${JSON.stringify(geometry.catalogue)}`,
    );
    assert(geometry.searchRows.length===1&&geometry.searchRows.every((row)=>!row.overflow&&row.actionInside&&row.actionSize[0]>=44&&row.actionSize[1]>=44),`${width}px search result lost its row/action association: ${JSON.stringify(geometry.searchRows)}`);
    assert(geometry.pool.maxHeight==='none'&&geometry.pool.overflowY==='visible',`${width}px catalogue kept an internal vertical scroller: ${JSON.stringify(geometry.pool)}`);
    assert(geometry.airNext.length === 4, `${width}px lost an Air Next control: ${JSON.stringify(geometry.airNext)}`);
    assert(
      geometry.airNext.map((control) => control.text).join('|') === 'Banter|Ad break|News flash|More chaos',
      `${width}px Air Next labels changed or disappeared: ${JSON.stringify(geometry.airNext)}`,
    );
    assert(
      geometry.coreTransport.length === 3
        && geometry.coreTransport.map((control) => control.id).join('|') === 'skipBtn|stopBtn|resumeBtn',
      `${width}px core transport controls are incomplete: ${JSON.stringify(geometry.coreTransport)}`,
    );
    const measuredControls = [...geometry.airNext, ...geometry.coreTransport];
    assert(
      measuredControls.every((control) => control.visible && control.width >= 44 && control.height >= 44),
      `${width}px touch target fell below 44px: ${JSON.stringify(measuredControls)}`,
    );
    assert(
      measuredControls.every((control) => control.label && control.textFits),
      `${width}px control label clipped internally: ${JSON.stringify(measuredControls)}`,
    );
  }

  await page.setViewportSize({width:1024,height:900});
  const desktopCatalogue=await page.evaluate(()=>{const grip=document.querySelector('.pl-grip'),style=getComputedStyle(document.getElementById('plBody'));return{gripVisible:Boolean(grip?.getClientRects().length),maxHeight:style.maxHeight,overflowY:style.overflowY}});
  assert(desktopCatalogue.gripVisible&&desktopCatalogue.maxHeight==='400px'&&desktopCatalogue.overflowY==='auto',`desktop catalogue lost drag or bounded scrolling: ${JSON.stringify(desktopCatalogue)}`);

  // The live deck's backdrop is state-driven: transparent while the page sits
  // at rest so the html atmosphere runs through it, opaque once real content
  // passes underneath. CSS-source assertions cannot tell those two states
  // apart, so this drives the real observer and reads the rendered colour.
  // The reservation is written by a resize listener and a ResizeObserver, both
  // of which are delivered a frame or more after setViewportSize resolves.
  // Sample it without waiting and the read races the write.
  await page.evaluate(() => window.scrollTo(0, 0));
  // Returning to the top also queues the IntersectionObserver that disarms
  // the backdrop; existing scroll padding does not prove that callback ran.
  try {
    await page.waitForFunction(() => {
      const deck = document.querySelector('.mmr-deck');
      return window.scrollY === 0 && deck && !deck.classList.contains('is-pinned');
    }, null, { timeout: 5000 });
  } catch (error) {
    throw new Error('admin-browser-smoke: the deck armed its backdrop at scrollTop 0, where nothing is behind it');
  }
  try {
    await page.waitForFunction(
      () => getComputedStyle(document.querySelector('.mmr-deck')).position !== 'sticky'
        || getComputedStyle(document.documentElement).scrollPaddingTop.endsWith('px'),
      null,
      { timeout: 5000 },
    );
  } catch (error) {
    throw new Error('admin-browser-smoke: the sticky deck never reserved scroll padding, so keyboard focus lands underneath it');
  }
  const deckAtRest = await page.evaluate(() => {
    const deck = document.querySelector('.mmr-deck');
    const style = getComputedStyle(deck);
    return {
      sticky: style.position === 'sticky',
      pinned: deck.classList.contains('is-pinned'),
      background: style.backgroundColor,
      scrollPadding: getComputedStyle(document.documentElement).scrollPaddingTop,
      deckHeight: Math.round(deck.getBoundingClientRect().height),
      scrollable: document.documentElement.scrollHeight - window.innerHeight,
    };
  });
  assert(deckAtRest.sticky, 'the desktop deck is not sticky, so the pinned-state check below proves nothing');
  assert(deckAtRest.scrollable > 200, `admin page is not scrollable enough to pin the deck: ${JSON.stringify(deckAtRest)}`);
  assert(!deckAtRest.pinned, 'the deck armed its backdrop at scrollTop 0, where nothing is behind it');
  assert(
    /rgba\(\d+,\s*\d+,\s*\d+,\s*0\)|transparent/.test(deckAtRest.background),
    `the resting deck painted an opaque backdrop over the page atmosphere: ${deckAtRest.background}`,
  );
  // scroll-padding-top must track the live deck, not a hardcoded number, or
  // tabbing into a scrolled panel parks the focused control under the deck.
  const restPadding = parseFloat(deckAtRest.scrollPadding);
  assert(
    Number.isFinite(restPadding) && restPadding >= deckAtRest.deckHeight,
    `scroll padding did not reserve the deck height: ${JSON.stringify(deckAtRest)}`,
  );

  await page.evaluate(() => window.scrollTo(0, 400));
  try {
    await page.waitForFunction(() => document.querySelector('.mmr-deck')?.classList.contains('is-pinned'), null, { timeout: 5000 });
  } catch (error) {
    throw new Error('admin-browser-smoke: scrolling past the sentinel never armed the deck backdrop');
  }
  const deckPinned = await page.evaluate(() => {
    const style = getComputedStyle(document.querySelector('.mmr-deck'));
    return { background: style.backgroundColor, shadow: style.boxShadow, transition: style.transition };
  });
  const pinnedAlpha = deckPinned.background.match(/rgba?\(([^)]*)\)/);
  const pinnedParts = pinnedAlpha ? pinnedAlpha[1].split(',').map((part) => part.trim()) : [];
  assert(
    pinnedParts.length === 3 || pinnedParts[3] === '1',
    `the pinned deck did not paint a fully opaque mask: ${deckPinned.background}`,
  );
  assert(deckPinned.shadow && deckPinned.shadow !== 'none', 'the pinned deck lost its elevation cue');
  // The mask must snap. .mmr-tabbar has no background of its own, so a fading
  // fill lets the page scroll through the tab row for the length of the fade.
  assert(
    !/background/.test(deckPinned.transition),
    `the deck cross-fades its mask, so content bleeds through the tab bar: ${deckPinned.transition}`,
  );

  await page.evaluate(() => window.scrollTo(0, 0));
  try {
    await page.waitForFunction(() => {
      const deck = document.querySelector('.mmr-deck');
      return window.scrollY === 0 && deck && !deck.classList.contains('is-pinned');
    }, null, { timeout: 5000 });
  } catch (error) {
    throw new Error('admin-browser-smoke: returning to the top left the deck backdrop armed over the page atmosphere');
  }

  // The reservation must stay derived from the live deck rather than frozen at
  // the height the page loaded with: the console collapses and expands with
  // is-idle, so one hardcoded number is right in one state and wrong in the
  // other. Which product transition actually moves the deck depends on which
  // console column is taller at the time, so this exercises the wiring itself.
  // Grow the deck by a known amount; the reservation has to grow with it.
  const deckBefore = await page.evaluate(() => ({
    height: Math.round(document.querySelector('.mmr-deck').getBoundingClientRect().height),
    padding: getComputedStyle(document.documentElement).scrollPaddingTop,
  }));
  await page.evaluate(() => {
    const probe = document.createElement('div');
    probe.id = 'deck-height-probe';
    probe.style.height = '60px';
    document.querySelector('.mmr-deck').appendChild(probe);
  });
  try {
    await page.waitForFunction(
      (before) => getComputedStyle(document.documentElement).scrollPaddingTop !== before.padding,
      deckBefore,
      { timeout: 5000 },
    );
  } catch (error) {
    throw new Error(`admin-browser-smoke: scroll padding did not follow the deck growing, so it goes stale whenever the console changes height: ${JSON.stringify(deckBefore)}`);
  }
  const deckGrown = await page.evaluate(() => ({
    height: Math.round(document.querySelector('.mmr-deck').getBoundingClientRect().height),
    padding: getComputedStyle(document.documentElement).scrollPaddingTop,
  }));
  assert(
    deckGrown.height > deckBefore.height && parseFloat(deckGrown.padding) >= deckGrown.height,
    `scroll padding stopped covering the grown deck: ${JSON.stringify({ deckBefore, deckGrown })}`,
  );
  await page.evaluate(() => document.getElementById('deck-height-probe').remove());
  await page.waitForFunction(
    (before) => getComputedStyle(document.documentElement).scrollPaddingTop === before.padding,
    deckBefore,
    { timeout: 5000 },
  );

  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const normalMotionRows = await page.evaluate(() => {
    updateRecent({
      last_banter_script: [
        { host: 'Marco', text: 'A.' },
        { host: 'Giulia', text: 'B.' },
      ],
      last_ad_script: {},
    });
    return [...document.querySelectorAll('#recentBody > div')]
      .filter((element) => !element.classList.contains('card-label'))
      .map((element) => ({ hidden: element.hidden, typing: element.classList.contains('tt-typing'), text: element.textContent }));
  });
  assert(!normalMotionRows[0].hidden && normalMotionRows[0].typing, 'normal motion did not start the first speaker');
  assert(normalMotionRows[1].hidden && !normalMotionRows[1].typing, 'normal motion exposed a future empty speaker row');
  await page.waitForFunction(
    () => [...document.querySelectorAll('#recentBody > div')]
      .filter((element) => !element.classList.contains('card-label'))
      .every((element) => !element.hidden && !element.classList.contains('tt-typing') && element.textContent.endsWith('.')),
    null,
    { timeout: 3000 },
  );

  await page.emulateMedia({ reducedMotion: 'reduce' });
  const reducedRows = await page.evaluate(() => {
    updateRecent({
      last_banter_script: [
        { host: 'Marco', text: 'Reduced motion renders this complete immediately.' },
        { host: 'Giulia', text: 'The second speaker is visible too.' },
      ],
      last_ad_script: {},
    });
    return [...document.querySelectorAll('#recentBody > div')]
      .filter((element) => !element.classList.contains('card-label'))
      .map((element) => ({ hidden: element.hidden, typing: element.classList.contains('tt-typing'), text: element.textContent }));
  });
  assert(reducedRows.every((row) => !row.hidden && !row.typing), 'reduced motion left typewriter rows hidden or animated');
  assert(reducedRows[1].text.includes('second speaker is visible'), 'reduced motion truncated the second speaker row');

  const recentContrast = await page.evaluate(() => {
    renderProduction({
      session_stopped: false,
      listeners: { active: 1 },
      now_streaming: { type: 'music' },
      production: { recent: [{ label: 'Finished host break', kind: 'banter', ok: true }] },
    });
    const row = document.querySelector('.prod-entry.recent');
    return { opacity: getComputedStyle(row).opacity, fontSize: getComputedStyle(row).fontSize };
  });
  assert(recentContrast.opacity === '1', 'recent production text is still faded by ancestor opacity');
  assert(pageErrors.length === 0, `uncaught page errors: ${pageErrors.join(' | ')}`);

  return {
    boundary_imaging: boundaryImaging,
    mac_flow: macFlow,
    ok: true,
    checks: 87,
    viewports: [320, 375, 414, 600, 768],
    scaletta: {
      checks: 26,
      source_rows: scalettaPresentation.sourceRows.length,
      compatibility_rows: scalettaPresentation.sourceCompatibilityRows.length,
      fallback_rows: scalettaPresentation.sourceFallbackRows.length,
      artist_rows: scalettaPresentation.artistRows.length,
      geometry_viewports: scalettaPresentation.geometry.map(({ width }) => width),
      screenshots: [1280, 900, 390].map((width) => `tmp/listening-slice-d-qa/slice-d-after-${width}.png`),
    },
    normalMotionRows: normalMotionRows.length,
    reducedMotionRows: reducedRows.length,
    blocked_off_origin_requests: [...new Set(blockedOffOriginRequests)],
  };
}
