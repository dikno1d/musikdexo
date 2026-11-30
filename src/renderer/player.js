/* Synapse Player — official YouTube IFrame players + direct-audio fallback.
 *
 * Two hidden YT.Player instances: the ACTIVE one plays, the STANDBY one
 * pre-cues the next track (cueVideoById), so Next is instant — video data
 * and thumbnail are already loaded in the background. On advance the two
 * instances swap roles. Both instances share one unified dispatcher that
 * always resolves to the CURRENT active instance (getActivePlayer), so a
 * swap can never orphan handlers on the standby's old callbacks — the bug
 * that used to freeze the progress bar at the previous track's duration.
 *
 * If the embed road fails for a track (e.g. owner-disabled embedding),
 * the module falls back to plain audio URLs resolved client-side
 * (Invidious, then Piped) through <audio id="audio-fallback">. Either way
 * the app sees one Player with one set of events, and nothing touches the
 * server for audio.
 *
 * API: play / pause / resume / stop / seek / getCurrentTime / getDuration /
 *   isPlaying / setVolume / getVideoId / getBackend / preload / isPreloaded /
 *   retry / on
 * Events: "ready" | "play" | "pause" | "ended" | "error" (code) |
 *   "timeupdate" ({t, d}). on() returns an unsubscribe function.
 *
 * Errors fall through to the audio road once, then surface via "error" so
 * the app can auto-advance (never a frozen spinner). retry() re-attempts
 * the current track with cleared cooldowns.
 *
 * Plain script (no modules): exposes window.Player. Requires the IFrame
 * API script tag, <div id="yt-player">, <div id="yt-player-preload"> and
 * an <audio id="audio-fallback"> in the layout.
 */
'use strict';
(function () {
  var player = null;          // ACTIVE instance (the one the app hears)
  var standby = null;         // pre-cued next track; swapped in on advance
  var standbyReady = false;
  var preloadedId = null;     // videoId currently cued on standby
  var ready = false;
  var apiFailed = false;
  var pendingPlay = null;   // videoId requested before the player was ready
  var currentVideoId = null;
  var playing = false;
  var volume = 100;
  var tick = null;
  var backend = 'yt';       // 'yt' | 'audio'
  var audioTriedFor = null; // videoId already attempted via audio (per-track guard)
  // Per-videoId fallback flag: once the resolver has been attempted for a
  // videoId, the YT road must never be retried for it in the same play
  // cycle — escalate or skip, never loop. Cleared on user-initiated play().
  var triedFallbackFor = {};
  var stallTimer = null;
  var playToken = 0;        // monotonic generation: stale async callbacks bail
  var stallStartPos = -1;   // currentTime sampled when the watchdog was armed

  // A YouTube iframe is suspended as soon as a phone leaves the tab, so it
  // can never provide background playback. A plain <audio> element keeps
  // playing under other apps / with the screen locked and is what the OS
  // MediaSession controls. Prefer that road on phones; fall back to the
  // iframe only when no direct stream can be resolved.
  var UA = (navigator.userAgent || '');
  var IS_MOBILE = /Android|iPhone|iPad|iPod|IEMobile|Mobile/i.test(UA);
  // The iframe is the fast, reliable road for audible playback. On phones a
  // real <audio> element is prepared in the background after playback starts
  // so the song survives app switching without delaying the first note.
  var bgPreparedFor = null;

  var listeners = {
    ready: [], play: [], pause: [], ended: [], error: [], timeupdate: [],
    status: [],
  };

  function emit(ev, data) {
    var list = listeners[ev] || [];
    for (var i = 0; i < list.length; i++) {
      try { list[i](data); } catch (e) {}
    }
  }

  function startTick() {
    stopTick();
    tick = setInterval(function () {
      if (!playing) return;
      var t = Player.getCurrentTime();
      noteProgress(t);
      emit('timeupdate', { t: t, d: Player.getDuration() });
    }, 250);
  }

  function stopTick() {
    try { if (tick) clearInterval(tick); } catch (e) {}
    tick = null;
  }

  function clearStall() {
    try { if (stallTimer) clearTimeout(stallTimer); } catch (e) {}
    stallTimer = null;
  }

  // Single source of truth: every UI read of time/duration resolves the
  // CURRENT active instance at call time — never a captured variable.
  function getActivePlayer() { return player; }

  // Step-0 play-path logging: which road each attempt takes.
  function plog(msg, info) {
    try {
      if (window.console && console.log) console.log(msg, info || '');
    } catch (e) {}
  }

  // YT IFrame error names for the Step-0 / Bug-B log line.
  function ytErrorName(code) {
    try {
      var c = Number(code);
      if (c === 2) return 'invalid-param';
      if (c === 5) return 'html5-error';
      if (c === 100) return 'not-found-or-private';
      if (c === 101) return 'embed-blocked-by-owner';
      if (c === 150) return 'embed-blocked';
    } catch (e) {}
    return 'unknown';
  }

  // Progress tracking for the watchdog fire log (elapsedSinceLastProgress).
  var lastProgressAt = 0;
  var lastProgressPos = -1;
  function noteProgress(pos) {
    try {
      if (typeof pos === 'number' && isFinite(pos) && pos >= 0) {
        if (pos !== lastProgressPos) {
          lastProgressPos = pos;
          lastProgressAt = Date.now();
        }
      }
    } catch (e) {}
  }

  // Guarded YT.Player call: null-safe, exception-safe, 0-safe.
  function api(method) {
    try {
      var active = getActivePlayer();
      if (!active || !ready || typeof active[method] !== 'function') return 0;
      var v = active[method]();
      return typeof v === 'number' && isFinite(v) && v >= 0 ? v : 0;
    } catch (e) { return 0; }
  }

  // Reset the progress UI the moment a new track loads: bar back to 0:00
  // with unknown duration so a stale duration can never linger on screen.
  function emitReset() {
    try { emit('timeupdate', { t: 0, d: 0 }); } catch (e) {}
  }

  function audioEl() {
    try { return document.getElementById('audio-fallback'); }
    catch (e) { return null; }
  }

  // iOS unlocks background audio only after a user gesture has played the
  // element once. Prime it with a tiny silent WAV inside the tap that starts
  // a track; the real (async-resolved) stream can then play with the screen
  // locked or the browser in the background. Events during unlock are ignored
  // because `backend` is still 'yt' at that point.
  var audioUnlocked = false;
  function unlockAudio() {
    if (audioUnlocked || !IS_MOBILE) return;
    audioUnlocked = true;
    try {
      var a = audioEl();
      if (!a || !window.Blob || !window.URL || !URL.createObjectURL) return;
      var rate = 8000, samples = 400;
      var buf = new ArrayBuffer(44 + samples);
      var v = new DataView(buf);
      function ascii(off, str) {
        for (var i = 0; i < str.length; i++) v.setUint8(off + i, str.charCodeAt(i));
      }
      ascii(0, 'RIFF'); v.setUint32(4, 36 + samples, true);
      ascii(8, 'WAVE'); ascii(12, 'fmt ');
      v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
      v.setUint32(24, rate, true); v.setUint32(28, rate, true);
      v.setUint16(32, 1, true); v.setUint16(34, 8, true);
      ascii(36, 'data'); v.setUint32(40, samples, true);
      var url = URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
      a.src = url;
      try { a.volume = 0; } catch (e) {}
      var p = a.play();
      if (p && p.catch) p.catch(function () {});
      setTimeout(function () {
        if (a.src === url) { try { a.pause(); } catch (e) {} a.removeAttribute('src'); }
        try { URL.revokeObjectURL(url); } catch (e) {}
      }, 200);
    } catch (e) {}
  }

  function bindAudio() {
    var a;
    try { a = audioEl(); } catch (e) { return; }
    if (!a || a._synBound) return;
    a._synBound = true;
    unlockAudio();
    a.addEventListener('play', function () {
      if (backend !== 'audio') return;
      playing = true; emit('play'); startTick();
      armStallWatchdog(currentVideoId);
    });
    // A stalled <audio> does not reliably fire `error`; watch the buffering
    // events too so a frozen track still reaches the candidate chain.
    ['waiting', 'stalled'].forEach(function (ev) {
      a.addEventListener(ev, function () {
        if (backend === 'audio' && currentVideoId) armStallWatchdog(currentVideoId);
      });
    });
    a.addEventListener('pause', function () {
      if (backend !== 'audio') return;
      playing = false; clearStall(); emit('pause'); stopTick();
    });
    a.addEventListener('ended', function () {
      if (backend !== 'audio') return;
      playing = false; emit('ended'); stopTick();
    });
    a.addEventListener('error', function () {
      if (backend !== 'audio') return;
      // A candidate chain (same-origin stream -> public resolver) owns the
      // failure and will try its next source instead of skipping the track.
      if (typeof a._synOnError === 'function') {
        var chain = a._synOnError;
        a._synOnError = null;
        chain();
        return;
      }
      playing = false; stopTick();
      var code = (a.error && a.error.code) || 0;
      plog('[player] audio element error', {
        code: code, networkState: a.networkState, readyState: a.readyState,
        currentSrc: String(a.currentSrc || '').slice(0, 80),
      });
      emit('status', 'Audio failed (code ' + code + ') — trying another source');
      emit('error', code);
    });
  }

  function stopAudio(silent) {
    try {
      var a = audioEl();
      if (a) {
        try { a._synOnError = null; a._synAppend = null; } catch (e) {}
        try { a.pause(); } catch (e) {}
        if (!silent) { try { a.removeAttribute('src'); } catch (e) {} }
      }
    } catch (e) {}
  }

  /* ---- direct-audio road (client-side Piped/Invidious, no server) ---- */
  var INVIDIOUS_HOSTS = [
    'https://inv.nadeko.net',
    'https://yewtu.be',
    'https://invidious.nerdvpn.de',
    'https://invidious.f5.si',
    'https://invidious.private.coffee',
  ];
  var PIPED_HOSTS = [
    'https://pipedapi.kavin.rocks',
    'https://pipedapi-libre.kavin.rocks',
    'https://pipedapi.reallyaweso.me',
    'https://pipedapi.leptons.xyz',
    'https://api.piped.yt',
    'https://pipedapi.adminforge.de',
    'https://pipedapi.drgns.space',
    'https://pipedapi.r4fo.com',
  ];
  var INVIDIOUS_ITAGS = [140, 141, 256, 258, 139, 251, 250, 249];
  var coolUntil = {};
  // Short-TTL "resolver failed" marker per videoId: re-clicking the same
  // broken track within 60s returns null immediately instead of re-hammering
  // every host. Host cooldowns (5 min) are separate and unchanged.
  var resolveFailedUntil = {};
  var RESOLVE_FAIL_TTL_MS = 60 * 1000;

  // Fetch with diagnostics attached to failures (Bug C): non-200, HTML
  // body instead of JSON, and unparseable payloads all throw Errors
  // carrying {httpStatus, contentLength, isJson} — never raw crashes.
  function fetchJson(url, ms) {
    var c = null;
    try {
      if (typeof AbortController !== 'undefined') c = new AbortController();
    } catch (e) { c = null; }
    var t = setTimeout(function () { try { c && c.abort(); } catch (e) {} }, ms);
    var opts = c ? { signal: c.signal } : {};
    function fail(status, length, isJson, why) {
      var err = new Error(why || ('HTTP ' + status));
      try { err.httpStatus = status; err.contentLength = length; err.isJson = !!isJson; } catch (e) {}
      return err;
    }
    return fetch(url, opts).then(function (r) {
      clearTimeout(t);
      var status = (r && r.status) || 0;
      if (!r || !r.ok) throw fail(status, 0, false, 'HTTP ' + status);
      var ct = '';
      try { ct = String((r.headers && r.headers.get('content-type')) || ''); } catch (e) {}
      return r.text().then(function (text) {
        var len = (text || '').length;
        var looksJson = /json/i.test(ct) || /^\s*[\[{]/.test(text || '');
        var d = null;
        try { d = JSON.parse(text); } catch (e) { throw fail(status, len, false, 'non-json-body'); }
        if (d === null || typeof d !== 'object') throw fail(status, len, looksJson, 'bad json');
        try { d.__contentLength = len; d.__isJson = true; } catch (e) {}
        return d;
      });
    }).catch(function (e) {
      clearTimeout(t);
      // Preserve diagnostic fields through the chain (Bug C trail).
      if (e && typeof e.httpStatus === 'undefined') {
        try { e.httpStatus = httpStatusOf(e); e.contentLength = e.contentLength || 0; e.isJson = false; } catch (e2) {}
      }
      throw e;
    });
  }

  function pickInvidiousUrl(host, videoId, formats) {
    if (!Array.isArray(formats)) return null;
    var have = {};
    var fallbackItag = null;
    for (var i = 0; i < formats.length; i++) {
      var f = formats[i];
      if (!f) continue;
      // Instances vary: some expose `type`, others `mimeType`; some only
      // advertise audio in formatStreams rather than adaptiveFormats.
      var mime = String(f.type || f.mimeType || '');
      var isAudio = mime.indexOf('audio') === 0 || /audio\//.test(mime) ||
        Number(f.itag) === 140 || Number(f.itag) === 139;
      if (!isAudio) continue;
      if (typeof f.url !== 'string' || f.url.indexOf('http') !== 0) continue;
      var itag = Number(f.itag);
      if (isFinite(itag)) {
        have[itag] = true;
        if (fallbackItag === null) fallbackItag = itag;
      }
    }
    for (var j = 0; j < INVIDIOUS_ITAGS.length; j++) {
      if (have[INVIDIOUS_ITAGS[j]]) {
        return host + '/latest_version?id=' + encodeURIComponent(videoId) +
          '&itag=' + INVIDIOUS_ITAGS[j] + '&local=true';
      }
    }
    // No preferred itag, but an audio-only format exists — use it rather
    // than declaring the track unplayable.
    if (fallbackItag !== null) {
      return host + '/latest_version?id=' + encodeURIComponent(videoId) +
        '&itag=' + fallbackItag + '&local=true';
    }
    return null;
  }

  function pickPipedUrl(streams) {
    if (!Array.isArray(streams)) return null;
    var best = null, bestScore = null;
    var hls = null;
    for (var i = 0; i < streams.length; i++) {
      var s = streams[i];
      if (!s) continue;
      var u = s.url;
      var mime = String(s.mimeType || s.type || '').toLowerCase();
      var codec = String(s.codec || '').toLowerCase();
      if (typeof u === 'string' && u.indexOf('http') === 0) {
        var mp4 = mime.indexOf('mp4') >= 0 || codec.indexOf('mp4a') >= 0 || codec.indexOf('m4a') >= 0;
        var audio = mime.indexOf('audio') >= 0 || Number(s.itag) === 140 || Number(s.itag) === 139;
        if (audio || mp4) {
          var score = (mp4 ? 1000000000 : 0) + (Number(s.bitrate) || 0);
          if (bestScore === null || score > bestScore) { bestScore = score; best = u; }
        }
      }
      if (!hls && typeof s.hlsUrl === 'string' && s.hlsUrl.indexOf('http') === 0) hls = s.hlsUrl;
    }
    // HLS is a last resort: <audio> can play it on Safari but not everywhere.
    return best || hls;
  }

  function rlog(info) {
    try {
      if (window.console && console.info) console.info('[resolveAudioUrl]', info);
    } catch (e) {}
  }

  function httpStatusOf(err) {
    try {
      var m = /HTTP (\d+)/.exec(String((err && err.message) || err || ''));
      return m ? Number(m[1]) : 0;
    } catch (e) { return 0; }
  }

  function resolveAudioUrl(videoId, overallMs) {
    // Never throws: every failure path resolves null so the caller can
    // auto-skip instead of leaving a frozen spinner.
    // NOTE: only the videoId ever goes into resolver URLs (path segment,
    // encodeURIComponent). Title/artist are never sent — Bug A territory.
    // Log format (Step 0 / Bug C contract):
    //   [resolve] start videoId=...
    //   [resolve] host=... status=... formatsFound=... pickedItag=... urlHost=...
    //   [resolve] end result=null|url
    try {
      if (!videoId) return Promise.resolve(null);
      plog('[resolve] start videoId=' + videoId);
      if ((resolveFailedUntil[videoId] || 0) > Date.now()) {
        plog('[resolve] end result=cached-null videoId=' + videoId);
        try {
          window.__lastResolveError = { videoId: videoId, at: Date.now(), result: 'null', hosts: [], cached: true };
        } catch (e) {}
        rlog({ videoId: videoId, result: 'recent-failure-skip' });
        return Promise.resolve(null);
      }
      var hostCount = INVIDIOUS_HOSTS.length + PIPED_HOSTS.length;
      var trail = [];
      function urlHost(u) {
        try { return String(u || '').split('/')[2] || ''; } catch (e) { return ''; }
      }
      function trailLine(host, status, len, isJson, formats, itag, url) {
        var line = '[resolve] host=' + host +
          ' status=' + status +
          ' contentLength=' + len +
          ' isJson=' + (isJson ? 'true' : 'false') +
          ' formatsFound=' + (formats === null ? 'n/a' : formats) +
          ' formatCount=' + (formats === null ? 'n/a' : formats) +
          ' pickedItag=' + (itag === null ? 'none' : itag) +
          ' picked_itag=' + (itag === null ? 'none' : itag) +
          ' urlHost=' + urlHost(url || host);
        plog(line);
        return { host: host, httpStatus: status, contentLength: len, isJson: !!isJson, formatCount: formats, picked_itag: itag };
      }
      function hostTry(host, path, pick, label) {
        if ((coolUntil[host] || 0) > Date.now()) return Promise.resolve(null);
        return fetchJson(host + path + encodeURIComponent(videoId), 5000)
          .then(function (d) {
            var adaptive = (d && d.adaptiveFormats) || [];
            var progressive = (d && d.formatStreams) || [];
            var audio = (d && d.audioStreams) || [];
            var formats = (Array.isArray(adaptive) ? adaptive.slice() : [])
              .concat(Array.isArray(progressive) ? progressive : [])
              .concat(Array.isArray(audio) ? audio : []);
            var n = formats.length;
            var u = null;
            try { u = pick(host, formats); } catch (e) { u = null; }
            var m = /[?&]itag=(\d+)/.exec(u || '');
            var itag = m ? Number(m[1]) : null;
            trail.push(trailLine(host, 200, (d && d.__contentLength) || 0, true, n, itag, u));
            rlog({ host: host, label: label, videoId: videoId, httpStatus: 200, formatCount: n, picked_itag: itag });
            // Empty/invalid payloads cool down briefly; a working host is
            // never benched for minutes because of one transient failure.
            if (!u) coolUntil[host] = Date.now() + 60 * 1000;
            return u;
          })
          .catch(function (err) {
            var st = (err && err.httpStatus) || httpStatusOf(err);
            // CORS / network / timeout errors carry no status: retry next
            // song rather than benching a possibly healthy instance.
            if (st && st >= 400) coolUntil[host] = Date.now() + 60 * 1000;
            trail.push(trailLine(host, st, (err && err.contentLength) || 0, (err && err.isJson) || false, null, null, null));
            rlog({ host: host, label: label, videoId: videoId, httpStatus: st, formatCount: null, picked_itag: null });
            return null;
          });
      }

      // All hosts are queried in parallel: one dead instance can no longer
      // hide the healthy ones behind a serial chain.
      var attempts = [];
      INVIDIOUS_HOSTS.forEach(function (h) {
        attempts.push(hostTry(h, '/api/v1/videos/',
          function (host, formats) { return pickInvidiousUrl(host, videoId, formats); }, 'invidious'));
      });
      PIPED_HOSTS.forEach(function (h) {
        attempts.push(hostTry(h, '/streams/',
          function (host, formats) { return pickPipedUrl(formats); }, 'piped'));
      });
      // Invidious itags are tried in INVIDIOUS_ITAGS priority order inside
      // pickInvidiousUrl (140,141,256,258,139,251,250,249);
      // Piped prefers mp4a/m4a inside pickPipedUrl.
      var chain = Promise.all(attempts).then(function (urls) {
        var first = null;
        for (var i = 0; i < urls.length && !first; i++) first = urls[i];
        return first;
      });
      var timedOut = false;
      var timeout = new Promise(function (res) {
        setTimeout(function () {
          timedOut = true;
          res(null);
        }, Number(overallMs) > 0 ? Number(overallMs) : 25000);
      });
      function publishLastError(outcome) {
        try {
          window.__lastResolveError = {
            videoId: videoId, at: Date.now(), result: outcome,
            hosts: trail.slice(),
          };
        } catch (e) {}
      }
      return Promise.race([chain, timeout]).then(function (u) {
        if (!u && timedOut) {
          // IMPORTANT: a timeout is not proof the track is broken. Late
          // successes are still ignored, but the app must not skip yet.
          plog('[resolve] end result=timeout videoId=' + videoId);
          publishLastError('timeout');
          return null;
        }
        if (!u) {
          resolveFailedUntil[videoId] = Date.now() + RESOLVE_FAIL_TTL_MS;
          plog('[resolve] end result=null videoId=' + videoId + ' exhausted=' + hostCount + ' hosts');
          rlog({ videoId: videoId, result: 'exhausted', hosts: hostCount });
          publishLastError('null');
        } else {
          try { delete resolveFailedUntil[videoId]; } catch (e) {}
          plog('[resolve] end result=url videoId=' + videoId + ' urlHost=' + urlHost(u));
          publishLastError('url');
        }
        return u || null;
      }).catch(function () {
        plog('[resolve] end result=null videoId=' + videoId + ' (exception)');
        publishLastError('timeout');
        return null;
      });
    } catch (e) {
      return Promise.resolve(null);
    }
  }

  // Same-origin audio proxy. The server resolves a direct stream with
  // yt-dlp (cached 30 min) and relays the bytes: no CORS, no third-party
  // instance, and no minutes-long transcode. This is the reliable road for
  // embed-blocked songs and for background playback on phones.
  function serverStreamUrl(videoId) {
    return '/api/audio/' + encodeURIComponent(videoId);
  }

  var audioBlobUrls = {};
  // Fetch the same-origin proxy into a Blob URL. Blob playback avoids every
  // range/CORS/streaming quirk of a live <audio src> and keeps background
  // playback working after the tab is hidden.
  function resolveServerStream(videoId) {
    try {
      if (!videoId || !window.Blob || !window.URL || !URL.createObjectURL) {
        return Promise.resolve(null);
      }
      if (audioBlobUrls[videoId]) return Promise.resolve(audioBlobUrls[videoId]);
      var controller = null, timer = null;
      try {
        if (typeof AbortController !== 'undefined') controller = new AbortController();
      } catch (e) { controller = null; }
      if (controller) {
        timer = setTimeout(function () {
          try { controller.abort(); } catch (e) {}
        }, 45000);
      }
      var opts = { credentials: 'same-origin' };
      if (controller) opts.signal = controller.signal;
      return fetch(serverStreamUrl(videoId), opts)
        .then(function (r) {
          if (!r || !r.ok) throw new Error('audio proxy HTTP ' + (r && r.status));
          return r.blob();
        })
        .then(function (blob) {
          if (!blob || !blob.size) throw new Error('empty audio');
          var blobUrl = URL.createObjectURL(blob);
          audioBlobUrls[videoId] = blobUrl;
          var keys = Object.keys(audioBlobUrls);
          while (keys.length > 6) {
            var old = keys.shift();
            try { URL.revokeObjectURL(audioBlobUrls[old]); } catch (e) {}
            delete audioBlobUrls[old];
          }
          plog('[player] audio blob ready', { videoId: videoId, bytes: blob.size });
          return blobUrl;
        })
        .then(function (url) {
          try { if (timer) clearTimeout(timer); } catch (e) {}
          return url;
        })
        .catch(function (e) {
          try { if (timer) clearTimeout(timer); } catch (e) {}
          plog('[player] audio proxy failed', { videoId: videoId, error: String(e && e.message || e) });
          return null;
        });
    } catch (e) { return Promise.resolve(null); }
  }

  function stopYtSilently() {
    // Fully silent: pause AND mute both instances so no double audio can
    // ever leak from the losing YT road after the switch to fallback.
    try { if (player) player.pauseVideo(); } catch (e) {}
    try { if (player && player.mute) player.mute(); } catch (e) {}
    try { if (standby) standby.stopVideo(); } catch (e) {}
    try { if (standby && standby.mute) standby.mute(); } catch (e) {}
  }

  // One implementation of the direct-audio road, shared by the desktop
  // iframe fallback and the mobile audio-first path. `urls` is a priority
  // list: a source that errors is replaced by the next one instead of
  // skipping the song.
  function startAudioRoad(urls, vid, token, originCode) {
    var a = audioEl();
    var list = Array.isArray(urls) ? urls.slice() : [urls];
    if (!a || !list.length) { emit('error', originCode); return; }
    var idx = 0;
    var switching = false;
    // A slow public resolver can append a fallback after playback has
    // already started on the fast same-origin stream.
    try {
      a._synAppend = function (u) { if (u && list.indexOf(u) < 0) list.push(u); };
    } catch (e) {}
    function giveUp() {
      try { a._synOnError = null; a._synAppend = null; } catch (e) {}
      playing = false; stopTick();
      emit('error', originCode);
    }
    function next() {
      if (switching) return;
      switching = true;
      // Callers switch FROM the iframe road, so `backend` is still 'yt'
      // here — it must NOT be part of the stale-request guard or the first
      // candidate is silently abandoned.
      if (token !== playToken || currentVideoId !== vid) return;
      if (idx >= list.length) { giveUp(); return; }
      var url = list[idx++];
      switching = false;
      try {
        // Guard against double-play: stop the losing YT backend before the
        // winner starts so two sources never overlap.
        stopYtSilently();
        stopTick();
        playing = false;
        backend = 'audio';
        // The shared audio element's error listener hands control to us.
        a._synOnError = next;
        try { a.pause(); } catch (e) {}
        a.src = url;
        try { a.volume = volume / 100; } catch (e) {}
        try { a.load && a.load(); } catch (e) {}
        armStallWatchdog(vid);
        try { emit('timeupdate', { t: 0, d: 0 }); } catch (e) {}
        plog('[player] backend=audio, starting playback', { videoId: vid });
        var p = a.play();
        if (p && p.catch) p.catch(function (err) {
          if (token !== playToken || currentVideoId !== vid) return;
          if (err && err.name === 'NotAllowedError') {
            // Autoplay policy: wait for the next tap instead of skipping.
            emit('status', 'Tap play to start audio');
            var resume = function () {
              try { document.removeEventListener('touchend', resume); } catch (e) {}
              try { document.removeEventListener('click', resume); } catch (e) {}
              if (token === playToken && currentVideoId === vid) {
                var retry = a.play();
                if (retry && retry.catch) retry.catch(function () {});
              }
            };
            try {
              document.addEventListener('touchend', resume, { once: true });
              document.addEventListener('click', resume, { once: true });
            } catch (e) {}
            return;
          }
          next();
        });
      } catch (e) { next(); }
    }
    next();
  }

  function tryAudioFallback(originCode, unplayable) {
    var vid = currentVideoId;
    var token = playToken;
    if (!vid) { emit('error', originCode); return; }
    try {
      if (window.console && console.warn) console.warn('[player] yt error', { videoId: vid, errorCode: originCode, unplayable: !!unplayable });
    } catch (e) {}
    if (audioTriedFor === vid || triedFallbackFor[vid] || backend !== 'yt') {
      // Duplicate/late YT error for a track whose resolver is already in
      // flight (or already failed and was surfaced): stay silent. Emitting
      // here would skip the queue while fallback audio is still resolving
      // and discard its result in the token guards below. The in-flight
      // resolve — or the winning audio element — owns the outcome.
      return;
    }
    audioTriedFor = vid;
    triedFallbackFor[vid] = true;
    emit('status', 'Preparing audio…');
    bindAudio();
    try {
      if (window.console && console.log) console.log('[onError] falling back for', vid);
    } catch (e) {}
    function stale() {
      return token !== playToken || currentVideoId !== vid || backend !== 'yt';
    }
    var publicPromise = null;
    function publicUrl() {
      if (!publicPromise) publicPromise = resolveAudioUrl(vid, 12000);
      return publicPromise;
    }
    var started = false;
    function start(list) {
      if (started || stale()) return;
      started = true;
      emit('status', 'Audio ready — starting…');
      startAudioRoad(list, vid, token, originCode);
    }
    function startPublic() {
      publicUrl().then(function (u) {
        if (stale()) return;
        if (!u) { emit('error', originCode); return; }
        start([u]);
      }).catch(function () {
        if (!stale()) emit('error', originCode);
      });
    }
    resolveServerStream(vid).then(function (blob) {
      if (stale()) return;
      if (blob) { start([blob]); return; }
      startPublic();
    }).catch(function () {
      if (!stale()) startPublic();
    });
  }

  function readPosForWatchdog() {
    try {
      if (backend === 'audio') {
        var a = audioEl();
        var t = a ? a.currentTime : 0;
        return (typeof t === 'number' && isFinite(t) && t >= 0) ? t : 0;
      }
      return api('getCurrentTime');
    } catch (e) { return 0; }
  }

  function armStallWatchdog(vid) {
    clearStall();
    try { stallStartPos = readPosForWatchdog(); } catch (e) { stallStartPos = -1; }
    try { lastProgressAt = Date.now(); lastProgressPos = stallStartPos; } catch (e) {}
    var token = playToken;
    stallTimer = setTimeout(function () {
      try {
        // Stale timer from a previous track: ignore (rapid Next guard).
        if (token !== playToken || currentVideoId !== vid) return;
        var nowPos = readPosForWatchdog();
        var dur = api('getDuration');
        var elapsed = 0;
        try { elapsed = Math.max(0, Math.round((Date.now() - (lastProgressAt || Date.now())) / 1000)); } catch (e) {}
        // `playing` is a UI flag, not proof of progress: a buffering track
        // stays flagged playing forever. Trust the position only.
        var advanced = (stallStartPos >= 0 && nowPos > stallStartPos + 0.5);
        if (advanced) return;
        // Step-0 fire log: state + decision, every time.
        var decision = (backend === 'yt' && audioTriedFor !== vid)
          ? 'switch-to-resolver'
          : 'surface-error-for-skip';
        plog('[watchdog] fired', { videoId: vid, currentTime: nowPos, duration: dur, elapsedSinceLastProgress: elapsed, backend: backend, decision: decision });
        // A stalled direct-audio source still has untried candidates.
        if (backend === 'audio') {
          var ae = audioEl();
          try {
            if (ae && typeof ae._synOnError === 'function') {
              var chain = ae._synOnError;
              ae._synOnError = null;
              chain();
              return;
            }
          } catch (e) {}
        }
        // Fires on EITHER backend. The YT road NEVER retries YT here — it
        // escalates to the resolver once per videoId (triedFallbackFor).
        // Only after the resolver also fails does the error surface so the
        // app can skip with resolver-unavailable.
        if (backend === 'yt' && audioTriedFor !== vid && !triedFallbackFor[vid]) {
          plog('[watchdog] yt stalled -> switching to resolver (not retrying yt)', { videoId: vid });
          tryAudioFallback('stalled', false);
        } else {
          playing = false;
          stopTick();
          emit('error', 'stalled');
        }
      } catch (e) {}
    }, 25000); // room for a cold server transcode, but never a stuck spinner
  }

  // Unified dispatcher, bound to BOTH YT.Player instances at creation.
  // Each callback resolves e.target against the CURRENT getActivePlayer():
  // active-instance events drive the UI, standby-instance events only ever
  // signal "ready to swap" and can never overwrite the active track's UI.
  // This survives the ACTIVE/STANDBY swap without re-binding (the IFrame
  // API fixes handlers at construction time).
  function ytHandlers() {
    return {
      onReady: function (e) {
        try {
          if (!e || !e.target) return;
          try { e.target.setVolume(volume); } catch (err) {}
          if (e.target === standby) {
            standbyReady = true;
            if (preloadedId && standby) {
              try { standby.cueVideoById(preloadedId); } catch (err) {}
            }
            return;
          }
          if (e.target === player) {
            ready = true;
            emit('ready');
            if (pendingPlay) {
              var v = pendingPlay;
              pendingPlay = null;
              // Audio road may have taken over while the API loaded.
              if (backend === 'audio' && currentVideoId === v) return;
              Player.play(v);
            }
          }
        } catch (err) {}
      },
      onStateChange: function (e) {
        try {
          if (!e || !e.target) return;
          // STANDBY must never touch UI state: only "ready to swap".
          if (e.target === standby && e.target !== player) return;
          if (e.target !== player) return;
          if (backend !== 'yt') return;
          var S = window.YT.PlayerState;
          if (e.data === S.PLAYING) {
            playing = true;
            // Re-arm: a track that starts and then buffers indefinitely is
            // the classic frozen-song case. The timer only fires when the
            // position truly stops advancing.
            armStallWatchdog(currentVideoId);
            try { noteProgress(Player.getCurrentTime()); } catch (err2) {}
            emit('play');
            startTick();
            // Duration is re-read live on every timeupdate; emit one now
            // so the bar picks up the new track's length within ~1s.
            try { emit('timeupdate', { t: Player.getCurrentTime(), d: Player.getDuration() }); } catch (err2) {}
          } else if (e.data === S.PAUSED) {
            playing = false;
            clearStall();
            emit('pause');
            stopTick();
          } else if (e.data === S.ENDED) {
            playing = false;
            emit('ended');
            stopTick();
          } else if (e.data === S.UNSTARTED || e.data === S.BUFFERING) {
            // New video loading on the active instance: drop the stale
            // duration immediately so the bar can't sit at the old 3:00.
            try { emit('timeupdate', { t: 0, d: 0 }); } catch (err2) {}
          } else if (e.data === S.CUED) {
            // loadVideoById usually auto-plays; if it only cued,
            // an explicit play honors the user's original tap.
            try { getActivePlayer().playVideo(); } catch (err) {}
          }
        } catch (err) {}
      },
      // NOTE: this ONE dispatcher is bound to BOTH players at creation
      // (see makePlayer calls below), so STANDBY cueVideoById errors for a
      // restricted next-track are observed here and invalidated silently.
      onError: function (e) {
        try {
          if (!e || !e.target) return;
          // Standby cue errors only invalidate the preload — never skip.
          if (e.target === standby && e.target !== player) {
            try {
              if (window.console && console.info) console.info('[player] standby cue error', { videoId: preloadedId, errorCode: (e && e.data) || 0 });
            } catch (err2) {}
            preloadedId = null;
            return;
          }
          if (e.target !== player) return;
          if (backend !== 'yt') return;
        } catch (err) { return; }
        var code = (e && e.data) || 0;
        // Structured log for every failure path (Step 0 / Bug B).
        try {
          if (window.console && console.warn) console.warn('[player] yt onError', { videoId: currentVideoId, errorCode: code, errorName: ytErrorName(code) });
        } catch (err2) {}
        playing = false;
        stopTick();
        clearStall();
        // Unplayable-on-embed codes go STRAIGHT to the audio road — never
        // wait for the 15s watchdog: 101/150 = owner disabled embedding,
        // 100 = not found/private, 2/5 = invalid param / HTML5 error.
        // Any other code takes the same immediate path (waiting never helps).
        // Never skip on the first onError — the resolver is always attempted.
        var unplayable = (code === 2 || code === 5 || code === 100 || code === 101 || code === 150);
        try {
          if (window.console && console.log) console.log('[onError] code=' + code + ' videoId=' + currentVideoId + ' -> escalating to resolver');
        } catch (err2) {}
        tryAudioFallback(code, unplayable);
      },
    };
  }
  // Kept names for compat with existing tests that grep for them.
  function activeHandlers() { return ytHandlers(); }
  function standbyHandlers() { return ytHandlers(); }

  function makePlayer(holderId, handlers) {
    var holder = document.getElementById(holderId);
    if (!holder || !window.YT || !window.YT.Player) return null;
    try {
      return new window.YT.Player(holder, {
        // A real-sized player is far less likely to be refused playback by
        // YouTube; the host div hides it visually (see mobile.html).
        width: '200',
        height: '200',
        playerVars: {
          autoplay: 0,
          controls: 0,
          disablekb: 1,
          fs: 0,
          rel: 0,
          playsinline: 1,
          enablejsapi: 1,
          modestbranding: 1,
          iv_load_policy: 3,
          origin: window.location.origin,
        },
        events: handlers,
      });
    } catch (e) {
      plog('[player] makePlayer failed', String(e && e.message || e));
      return null;
    }
  }

  function createPlayer() {
    if (player) return;
    player = makePlayer('yt-player', ytHandlers());
  }

  function ensureStandby() {
    if (standby || !window.YT || !window.YT.Player) return standby;
    standby = makePlayer('yt-player-preload', ytHandlers());
    // NOTE: standbyReady flips ONLY in the onReady handler. An earlier
    // getPlayerState probe lied (the wrapper exists before the player is
    // usable), causing swaps onto un-cued instances — i.e. silent Next taps.
    return standby || null;
  }

  function ensureApi() {
    if (ready || apiFailed) return;
    try {
      if (window.YT && window.YT.Player) {
        createPlayer();
        // If the API was already loaded but our player isn't ready yet
        // (e.g. layout re-ran), onYouTubeIframeAPIReady won't fire again.
        setTimeout(function () {
          if (!ready && window.YT && window.YT.Player && !player) createPlayer();
        }, 0);
        return;
      }
      var prev = window.onYouTubeIframeAPIReady;
      window.onYouTubeIframeAPIReady = function () {
        try { if (typeof prev === 'function') prev(); } catch (e) {}
        createPlayer();
      };
      var tag = document.createElement('script');
      tag.src = 'https://www.youtube.com/iframe_api';
      tag.async = true;
      tag.onerror = function () {
        apiFailed = true;
        tryAudioFallback(-1);
      };
      document.head.appendChild(tag);
      // Ad/script blockers can swallow the tag without onerror: bound it.
      setTimeout(function () {
        if (ready || player || backend !== 'yt') return;
        if (window.YT && window.YT.Player) { createPlayer(); return; }
        apiFailed = true;
        tryAudioFallback(-1);
      }, 15000);
    } catch (e) {
      apiFailed = true;
      tryAudioFallback(-1);
    }
  }

  // The classic YouTube iframe road (desktop, and phone last resort).
  function startYtRoad(vid, token) {
    if (!ready || !player) {
      pendingPlay = currentVideoId;
      ensureApi();
      armStallWatchdog(currentVideoId);
      return;
    }
    pendingPlay = null;
    // Instant path: the standby player already cued this exact video.
    if (preloadedId === currentVideoId && standby && standbyReady) {
      try { getActivePlayer().stopVideo(); } catch (e) {}
      var old = player;
      player = standby;
      standby = old;
      standbyReady = true;
      preloadedId = null;
      try { standby.stopVideo(); } catch (e) {}
      try { getActivePlayer().setVolume(volume); } catch (e) {}
      try { if (getActivePlayer().unMute) getActivePlayer().unMute(); } catch (e) {}
      try {
        if (window.console && console.info) console.info('[player] swap to preloaded', currentVideoId);
      } catch (e) {}
      try {
        getActivePlayer().playVideo();
        armStallWatchdog(currentVideoId);
        (function (v, tk) {
          setTimeout(function () {
            try {
              if (tk !== playToken) return;
              if (audioTriedFor === v) return;
              if (backend === 'yt' && currentVideoId === v && !playing && getActivePlayer()) {
                plog('[player] stale-cue refresh', { videoId: v, road: 'yt' });
                getActivePlayer().loadVideoById(v);
              }
            } catch (e) {}
          }, 5000);
        })(currentVideoId, token);
        return;
      } catch (e) {
        if (token === playToken) tryAudioFallback(-2);
        return;
      }
    }
    // New preload superseded: drop it so it can't fire later.
    if (preloadedId && preloadedId !== currentVideoId) {
      preloadedId = null;
      try { standby && standby.stopVideo(); } catch (e) {}
    }
    try {
      try { getActivePlayer().setVolume(volume); } catch (e) {}
      try { if (getActivePlayer().unMute) getActivePlayer().unMute(); } catch (e) {}
      plog('[player] loadVideoById', { videoId: currentVideoId, road: 'yt' });
      getActivePlayer().loadVideoById(currentVideoId);
      armStallWatchdog(currentVideoId);
    } catch (e) {
      if (token === playToken) tryAudioFallback(-2);
    }
  }

  // Phones: when the tab goes hidden, switch to a real <audio> source so the
  // song survives app switching / screen lock. Public resolvers are tried
  // in parallel with the same-origin proxy; whichever works wins.
  function prepareBackgroundAudio(vid, token) {
    if (!IS_MOBILE || !vid) return;
    if (bgPreparedFor === vid) return;
    bgPreparedFor = vid;
    plog('[player] preparing background audio', { videoId: vid });
    function stale() {
      return token !== playToken || currentVideoId !== vid || backend !== 'yt';
    }
    function switchTo(u) {
      if (stale() || !u) return;
      var pos = 0;
      try { pos = Player.getCurrentTime() || 0; } catch (e) {}
      plog('[player] switching to background audio', { videoId: vid, position: pos });
      startAudioRoad([u], vid, token, 'audio-unavailable');
      // Keep the listener's position when the element knows its duration.
      try {
        var a = audioEl();
        if (a && pos > 0.3) {
          var seekOnce = function () {
            try {
              if (isFinite(a.duration) && a.duration > 0) {
                a.currentTime = Math.min(pos, Math.max(0, a.duration - 0.2));
              }
            } catch (e) {}
            try { a.removeEventListener('loadedmetadata', seekOnce); } catch (e) {}
          };
          a.addEventListener('loadedmetadata', seekOnce);
        }
      } catch (e) {}
    }
    // The same-origin proxy is ready in a couple of seconds; do not wait
    // for a possibly-dead public resolver before going background-capable.
    resolveServerStream(vid).then(function (blob) {
      if (stale()) return;
      if (blob) { switchTo(blob); return; }
      return resolveAudioUrl(vid, 12000).then(switchTo);
    }).catch(function () {});
  }

  window.Player = {
    play: function (videoId) {
      if (!videoId) return;
      playToken++;
      var token = playToken;
      var vid = String(videoId);
      plog('[player] play', { videoId: vid, road: 'yt' });
      bgPreparedFor = null;
      apiFailed = false;
      try { stopAudio(false); } catch (e) {}
      // Set the road before binding so the iOS silent-unlock events can never
      // be mistaken for real playback state changes.
      backend = 'yt';
      try { bindAudio(); } catch (e) {}
      audioTriedFor = null;
      try { delete triedFallbackFor[vid]; } catch (e) {}
      playing = false;
      stopTick();
      clearStall();
      currentVideoId = vid;
      emitReset();
      try { stallStartPos = 0; } catch (e) {}
      // The iframe starts immediately on every device: no waiting on a slow
      // resolver before the user hears the first note.
      startYtRoad(vid, token);
    },
    pause: function () {
      if (backend === 'audio') { try { var a = audioEl(); a && a.pause(); } catch (e) {} return; }
      try { var ap = getActivePlayer(); if (ap && ready) ap.pauseVideo(); } catch (e) {}
    },
    resume: function () {
      if (backend === 'audio') {
        try {
          var a = audioEl();
          if (a) { var p = a.play(); if (p && p.catch) p.catch(function () {}); }
        } catch (e) {}
        return;
      }
      if (!getActivePlayer() || !ready) {
        if (pendingPlay) ensureApi();
        else if (currentVideoId) this.play(currentVideoId);
        return;
      }
      try { if (getActivePlayer().unMute) getActivePlayer().unMute(); } catch (e) {}
      try { getActivePlayer().playVideo(); } catch (e) {}
    },
    stop: function () {
      playToken++;
      pendingPlay = null;
      currentVideoId = null;
      backend = 'yt';
      playing = false;
      clearStall();
      stopTick();
      stopAudio(true);
      preloadedId = null;
      emitReset();
      try { var ap2 = getActivePlayer(); if (ap2 && ready) ap2.stopVideo(); } catch (e) {}
      try { if (standby) standby.stopVideo(); } catch (e) {}
    },
    // Road-aware retry (BUG A): clears host cooldowns, then switches roads
    // instead of repeating the broken one. Resolver untried for this track
    // -> audio road first; resolver already failed -> fresh YT re-attempt
    // (cooldowns cleared, so momentarily-dead hosts get a second chance).
    // Every retry logs its road.
    retry: function () {
      if (!currentVideoId) return;
      try {
        for (var h in coolUntil) {
          try { coolUntil[h] = 0; } catch (e) {}
        }
        for (var v in resolveFailedUntil) {
          try { resolveFailedUntil[v] = 0; } catch (e) {}
        }
      } catch (e) {}
      if (backend === 'yt' && audioTriedFor !== currentVideoId) {
        plog('[retry]', { videoId: currentVideoId, road: 'audio' });
        tryAudioFallback('retry', false);
        return;
      }
      plog('[retry]', { videoId: currentVideoId, road: 'yt' });
      audioTriedFor = null;
      this.play(currentVideoId);
    },
    getActivePlayer: function () { return getActivePlayer(); },
    // Called when a phone goes to the background: prepare a real <audio>
    // source so playback continues under other apps / with the screen off.
    prepareBackground: function () {
      if (!currentVideoId) return;
      prepareBackgroundAudio(currentVideoId, playToken);
    },
    // Cue the next track on the standby player so advancing is instant.
    // Silent: cue errors only invalidate the preload, never surface.
    preload: function (videoId) {
      try {
        var vid = String(videoId || '');
        if (!vid || vid === currentVideoId || vid === preloadedId) return;
        // On phones there is no iframe to pre-cue: audio is resolved per track.
        if (IS_MOBILE) return;
        if (!window.YT || !window.YT.Player) return;
        var sb = ensureStandby();
        if (!sb) return;
        preloadedId = vid;
        if (standbyReady) {
          try { sb.cueVideoById(vid); } catch (e) { preloadedId = null; }
        }
        // If standby isn't ready yet, its onReady handler cues preloadedId.
      } catch (e) {}
    },
    isPreloaded: function (videoId) {
      try { return !!preloadedId && preloadedId === String(videoId || ''); }
      catch (e) { return false; }
    },
    seek: function (seconds) {
      try {
        var s = Math.max(0, Number(seconds) || 0);
        if (backend === 'audio') {
          var a = audioEl();
          if (a && isFinite(a.duration) && a.duration > 0) a.currentTime = Math.min(s, a.duration);
          return;
        }
        var ap = getActivePlayer();
        if (!ap || !ready) return;
        ap.seekTo(s, true);
      } catch (e) {}
    },
    getCurrentTime: function () {
      if (backend === 'audio') {
        try {
          var a = audioEl();
          var t = a ? a.currentTime : 0;
          return typeof t === 'number' && isFinite(t) && t >= 0 ? t : 0;
        } catch (e) { return 0; }
      }
      return api('getCurrentTime');
    },
    getDuration: function () {
      if (backend === 'audio') {
        try {
          var a = audioEl();
          var d = a ? a.duration : 0;
          return typeof d === 'number' && isFinite(d) && d > 0 ? d : 0;
        } catch (e) { return 0; }
      }
      return api('getDuration');
    },
    isPlaying: function () { return playing; },
    getVideoId: function () { return currentVideoId; },
    getBackend: function () { return backend; },
    setVolume: function (v) {
      volume = Math.max(0, Math.min(100, Number(v) || 0));
      try { var ap = getActivePlayer(); if (ap && ready) ap.setVolume(volume); } catch (e) {}
      try { if (standby) standby.setVolume(volume); } catch (e) {}
      try { var a = audioEl(); if (a) a.volume = volume / 100; } catch (e) {}
    },
    on: function (ev, cb) {
      if (!listeners[ev] || typeof cb !== 'function') return function () {};
      listeners[ev].push(cb);
      var self = this;
      return function () {
        try {
          var i = listeners[ev].indexOf(cb);
          if (i >= 0) listeners[ev].splice(i, 1);
        } catch (e) {}
        return self;
      };
    },
  };

  // Debug probe for Step-1 reproducer checks (devtools:
  // `await resolveAudioUrl(videoId)`). Read-only; not part of window.Player.
  try { window.resolveAudioUrl = resolveAudioUrl; } catch (e) {}
})();
