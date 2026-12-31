/* Shared by the Watch tab and the channel pages: video card markup, watched
   state, and the in-page player.

   A video here is the JSON shape built by services/watch.py: {key, videoId,
   title, channel, published, duration, url, thumb, nebula, archived,
   jellyfin, short, watched, progress}. */
window.Watch = (function () {
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function hue(s) { var h = 7; for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 360; return h; }
  function hoursAgo(v) { return Math.max(0, Math.round((Date.now() - Date.parse(v.published)) / 3600000)); }
  function ago(v) {
    var h = hoursAgo(v);
    if (h < 24) return h + 'h ago';
    var d = Math.round(h / 24);
    return d < 60 ? d + 'd ago' : Math.round(d / 30) + 'mo ago';
  }
  function agoShort(v) { return ago(v).replace(' ago', ''); }
  function dur(sec) {
    if (sec == null) return '';
    var h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = String(sec % 60).padStart(2, '0');
    return h ? h + ':' + String(m).padStart(2, '0') + ':' + s : m + ':' + s;
  }

  var CHECK = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"></path></svg>';

  function badges(v) {
    return (v.nebula ? '<span class="w-tag">NEB</span>' : '') +
      (v.archived ? '<span class="w-tag w-tag-arch" title="' +
        (v.jellyfin ? 'Archived — opens in Jellyfin' : 'Archived — not in your Jellyfin library yet') + '">Archived</span>' : '');
  }
  // ``title`` overrides the tooltip, for where the button means something else.
  function watchBtn(v, title) {
    return '<button type="button" class="w-check" data-act="watch" title="' +
      (title || (v.watched ? 'Mark unwatched (W)' : 'Mark watched (W)')) + '">' + CHECK + '</button>';
  }
  function thumb(v) {
    if (v.thumb) return '<img src="' + esc(v.thumb) + '" alt="" loading="lazy" decoding="async">';
    var H = hue(v.channel);
    return '<div class="w-thumb-ph" style="background:linear-gradient(160deg, oklch(0.58 0.12 ' + H + ') 0%, oklch(0.36 0.08 ' +
      (H + 35) % 360 + ') 60%, oklch(0.24 0.04 ' + (H + 60) % 360 + ') 100%)"></div>';
  }
  // A grid/shelf card. ``k`` is the data-k the page uses to find it again;
  // ``opts.hideChannel`` drops the channel name (on that channel's own page).
  function card(v, k, opts) {
    var showChannel = !(opts && opts.hideChannel);
    var d = dur(v.duration);
    return '<a class="w-card' + (v.watched ? ' watched' : '') + '" data-k="' + esc(k) +
      '" href="' + esc(v.url) + '" target="_blank" rel="noopener">' +
      '<div class="w-thumb">' + thumb(v) +
        '<div class="w-thumb-tl">' + badges(v) + '</div>' +
        '<div class="w-thumb-bl">' + (d ? '<span class="w-dur">' + d + '</span>' : '') +
          (v.watched ? '<span class="w-watched-tag">Watched</span>' : '') + '</div>' +
        progressBar(v) +
      '</div>' +
      '<div class="w-card-foot">' + body(watchBtn(v)) +
        // An invisible copy, clamped, that holds the foot at its usual height
        // while the real body grows up over the thumbnail to show the whole
        // title (on hover or J/K selection). No button in it, so lookups and
        // clicks only ever find the real one.
        body('<span class="w-check-ph"></span>', true) + '</div></a>';
    function body(btn, ghost) {
      return '<div class="w-card-body' + (ghost ? ' w-card-ghost" aria-hidden="true' : '') + '"><div class="w-card-text">' +
        '<div class="w-title">' + esc(v.title) + '</div>' +
        '<div class="w-meta">' + (v.watched ? '' : '<span class="dot"></span>') +
          (showChannel ? '<span class="w-meta-ch">' + esc(v.channel) + '</span><span>·</span>' : '') +
          '<span class="nowrap">' + ago(v) + '</span>' +
          (!v.watched && v.progress ? '<span>·</span><span class="nowrap w-meta-prog">In progress</span>' : '') + '</div>' +
      '</div>' + btn + '</div>';
    }
  }

  // Save watched state; resolves on success, rejects on failure.
  function saveWatched(keys, watched) {
    return fetch('/watch/watched', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({keys: keys, watched: watched})
    }).then(function (r) { if (!r.ok) throw new Error(r.status); });
  }

  // ---- in-page player ---------------------------------------------------
  // Archived videos play from this app's copy of the file; everything else on
  // YouTube plays in YouTube's embed. Nebula has no embeddable player, so the
  // caller opens those in a new tab instead (see canPlayHere).
  //
  // The player is a modal overlay, or — when the page puts it in theater mode
  // (see refresh) — a pane in the page's own layout. Both are the same element
  // restyled, never moved, since moving an iframe reloads it.
  var overlay = null, stage = null, info = null, cur = null, curSource = null, opts = {};
  var resumedAt = 0;   // where the video playing picked up from, if it resumed
  var fellBack = false;   // the archived copy wouldn't play, so this is YouTube's
  var sbBar = null, chBar = null;

  function ensureOverlay() {
    if (overlay) return;
    overlay = document.createElement('div');
    overlay.className = 'w-player-overlay';
    overlay.hidden = true;
    overlay.innerHTML =
      '<div class="w-player" role="dialog" aria-modal="true" aria-labelledby="w-player-title">' +
        '<div class="w-player-stage"></div>' +
        '<div class="w-player-ch"></div>' +
        '<div class="w-player-sb"></div>' +
        '<div class="w-player-info"></div>' +
      '</div>';
    // A page can give the player a place in its layout for theater mode.
    (document.getElementById('w-player-host') || document.body).appendChild(overlay);
    stage = overlay.querySelector('.w-player-stage');
    sbBar = overlay.querySelector('.w-player-sb');
    chBar = overlay.querySelector('.w-player-ch');
    chBar.addEventListener('click', function (e) {
      var b = e.target.closest('[data-start]');
      if (b) seekChapter(+b.dataset.start);
    });
    // Our own tooltip rather than the browser's, which takes a second or so
    // to appear: it shows the moment the pointer is over a chapter.
    chBar.addEventListener('mouseover', function (e) {
      var b = e.target.closest('.w-ch-seg');
      if (b) chTip(b);
    });
    chBar.addEventListener('mouseleave', function () { chTip(null); });
    info = overlay.querySelector('.w-player-info');
    // <details> toggles don't bubble, hence the capture phase.
    info.addEventListener('toggle', function (e) {
      if (e.target.classList && e.target.classList.contains('w-chapters')) chOpen = e.target.open;
    }, true);
    overlay.addEventListener('mousedown', function (e) { if (e.target === overlay && !isTheater()) close(); });
    info.addEventListener('click', function (e) {
      var b = e.target.closest('[data-act]');
      if (!b) return;
      var act = b.dataset.act;
      if (act === 'close') close();
      else if (act === 'prev' && opts.onPrev) opts.onPrev();
      else if (act === 'next' && opts.onNext) opts.onNext();
      else if (act === 'watch' && opts.onWatch) opts.onWatch();
      else if (act === 'theater' && opts.onTheater) opts.onTheater();
      else if (act === 'restart') play(cur, withOpts({fromStart: true}));
      else if (act === 'chapter') seekChapter(+b.dataset.start);
    });
    // Capture phase, so Esc and the arrows reach the player before the
    // page's own shortcuts see them. Everything else is left to the video
    // element (space, f, m…).
    document.addEventListener('keydown', function (e) {
      if (!isOpen()) return;
      if (e.key === 'Escape') { e.preventDefault(); e.stopImmediatePropagation(); close(); return; }
      if ((e.key === 'ArrowLeft' || e.key === 'ArrowRight') && !(e.metaKey || e.ctrlKey || e.altKey || e.shiftKey)) {
        var t = e.target, qs = document.getElementById('qs-overlay');
        if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
        if (qs && !qs.hidden) return;
        // Also when the <video> has focus, so its own controls don't seek
        // by a different step on top.
        e.preventDefault(); e.stopImmediatePropagation();
        seekBy(e.key === 'ArrowLeft' ? -SEEK_STEP : SEEK_STEP);
      }
    }, true);
    swipeToClose();
    fitToScreen();
  }

  // ---- fit to the screen -----------------------------------------------
  // How much of the player sits under the video (the chapter and SponsorBlock
  // strips, the details and buttons), as --under-video, so the full-screen
  // sheet on a wide touch screen can size the video to leave room for it
  // (see style.css). An open chapter list isn't counted: opening it scrolls
  // rather than shrinking the video.
  function fitToScreen() {
    if (!window.ResizeObserver) return;
    var player = overlay.querySelector('.w-player');
    var measure = function () {
      if (overlay.hidden) return;
      var list = info.querySelector('.w-chapters[open] ol');
      var h = player.offsetHeight - stage.offsetHeight - (list ? list.offsetHeight : 0);
      overlay.style.setProperty('--under-video', Math.max(0, Math.round(h)) + 'px');
    };
    var ro = new ResizeObserver(measure);
    [info, chBar, sbBar].forEach(function (el) { ro.observe(el); });
  }

  // ---- swipe down to close ----------------------------------------------
  // On a touch screen, dragging the player down closes it, as in the YouTube
  // app: by the video or the details under it. Touches on YouTube's embed
  // stay inside its iframe, so over the top of that video lies a see-through
  // strip (.w-yt-grab, see play) for the drag to start on. Only from the top
  // of the sheet: scrolled down, a drag scrolls.
  var SWIPE_CLOSE_PX = 120, SWIPE_CLOSE_SPEED = 0.6;   // dragged this far, or flicked this fast (px/ms)
  function swipeToClose() {
    var start = null, dragging = false, dy = 0;
    overlay.addEventListener('touchstart', function (e) {
      start = null;
      if (e.touches.length !== 1 || isTheater() || overlay.scrollTop > 0) return;
      start = {x: e.touches[0].clientX, y: e.touches[0].clientY, t: Date.now()};
      dragging = false;
      dy = 0;
    }, {passive: true});
    // Not passive: once it's a drag, the page mustn't scroll or bounce under it.
    overlay.addEventListener('touchmove', function (e) {
      if (!start) return;
      var dx = e.touches[0].clientX - start.x;
      dy = e.touches[0].clientY - start.y;
      if (!dragging) {
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        if (dy <= 0 || Math.abs(dx) > dy) { start = null; return; }   // a scroll, or scrubbing the video
        dragging = true;
        overlay.style.transition = 'none';
      }
      e.preventDefault();
      dy = Math.max(0, dy);
      overlay.style.transform = 'translateY(' + dy + 'px)';
      overlay.style.opacity = String(Math.max(0.4, 1 - dy / 600));
    }, {passive: false});
    function end(e) {
      var was = start;
      start = null;
      if (!was || !dragging) return;
      dragging = false;
      var speed = dy / Math.max(1, Date.now() - was.t);
      overlay.style.transition = 'transform 0.2s ease-out, opacity 0.2s ease-out';
      if (e.type === 'touchend' && (dy > SWIPE_CLOSE_PX || speed > SWIPE_CLOSE_SPEED)) {
        overlay.style.transform = 'translateY(100%)';
        overlay.style.opacity = '0';
        var v = cur;
        setTimeout(function () { if (cur === v) close(); }, 200);
      } else {
        overlay.style.transform = '';
        overlay.style.opacity = '';
      }
    }
    overlay.addEventListener('touchend', end);
    overlay.addEventListener('touchcancel', end);
  }
  // Put the sheet back where a swipe left it.
  function resetSwipe() {
    overlay.style.transition = overlay.style.transform = overlay.style.opacity = '';
  }

  // Phones and touch tablets hand videos to their own apps (YouTube,
  // Jellyfin) via the plain link instead of the overlay. Decided by the
  // device rather than the window's width, so a desktop browser in a narrow
  // window still plays here. Installed to the home screen, though, this is
  // the app, so it plays them itself.
  var handOff = window.matchMedia('(hover: none) and (pointer: coarse)');
  var installed = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  function canPlayHere(v) { return (installed || !handOff.matches) && !v.nebula && !!v.videoId; }
  function youtubeUrl(v) { return 'https://www.youtube.com/watch?v=' + encodeURIComponent(v.videoId); }
  function isOpen() { return !!overlay && !overlay.hidden; }
  function isTheater() { return !!overlay && overlay.classList.contains('theater'); }

  // The channel's name, linking to its page here (its settings and videos).
  function channelLink(v) {
    if (!v.channelId) return esc(v.channel);
    return '<a class="w-player-ch" href="/channels?selected=' + encodeURIComponent(v.channelId) +
      '" title="Channel settings">' + esc(v.channel) + '</a>';
  }
  function pbtn(act, label, key, extra) {
    return '<button type="button" class="w-pbtn' + (extra || '') + '" data-act="' + act + '">' + label +
      (key ? '<kbd>' + key + '</kbd>' : '') + '</button>';
  }
  // The panel under the video. What the page passes in ``opts`` decides
  // which controls show: ``info()`` returns {cat, pos, watched, hasPrev,
  // hasNext, theater}; onPrev/onNext/onWatch/onTheater wire up the buttons.
  function renderInfo() {
    var v = cur, i = opts.info ? opts.info() : {};
    overlay.classList.toggle('theater', !!i.theater);
    overlay.querySelector('.w-player').setAttribute('aria-modal', i.theater ? 'false' : 'true');
    var source = curSource === 'file' ? (v.jellyfin ? 'Jellyfin' : 'Archived copy') : 'YouTube';
    var notice = fellBack ? '<div class="w-player-notice">The archived copy wouldn\'t play here, so this is ' +
      'YouTube\'s instead.</div>' : '';
    var eyebrow = (i.cat ? '<span class="w-player-cat">' + esc(i.cat) + '</span>' : '') +
      (i.pos ? '<span>' + esc(i.pos) + '</span>' : '') +
      '<span class="w-tag">' + esc(source) + '</span>';
    var d = dur(v.duration);
    var actions = '';
    if (opts.onPrev || opts.onNext) {
      actions += '<div class="w-pbtn-pair">' +
        pbtn('prev', '← Prev', 'K', i.hasPrev ? '' : ' dim') +
        pbtn('next', 'Next →', 'J', i.hasNext ? '' : ' dim') + '</div>';
    }
    if (opts.onWatch) {
      // "Finished", not "Mark watched": playing a video only starts it, and
      // this is the button that says you're done with it.
      actions += pbtn('watch', CHECK + (i.watched ? 'Watched' : 'Finished'), 'W', i.watched ? ' on' : '');
    }
    if (opts.onTheater) actions += pbtn('theater', i.theater ? 'Exit theater' : 'Theater', 'T');
    if (resumedAt) actions += pbtn('restart', 'Resumed at ' + dur(resumedAt) + ' · Start over');
    actions +=
      (v.jellyfin ? '<a class="w-plink" href="' + esc(v.url) + '" target="_blank" rel="noopener">Open in Jellyfin ↗</a>' : '') +
      '<a class="w-plink" href="' + esc(youtubeUrl(v)) + '" target="_blank" rel="noopener">Open on YouTube ↗</a>' +
      '<span class="w-pspacer"></span>' + pbtn('close', 'Close', 'Esc');
    info.innerHTML =
      '<div class="w-player-eyebrow">' + eyebrow + '</div>' +
      '<h2 class="w-player-title" id="w-player-title">' + esc(v.title) + '</h2>' +
      '<div class="w-player-sub">' + channelLink(v) + ' · ' + ago(v) + (d ? ' · ' + d : '') + '</div>' +
      notice +
      '<div class="w-player-actions">' + actions + '</div>' +
      chapterList();
    if (ch) { ch.at = -1; chTick(); }
  }
  // Re-draw the panel and mode after the page's state changes underneath it.
  function refresh() { if (isOpen()) renderInfo(); }

  // ---- resume points ----------------------------------------------------
  // Where each video was left, saved while it plays so the next play picks
  // up there. ``v.progress`` is {pos, dur, at} or null, and follows the same
  // rules as the server (services/watch.py): too near the start or the end
  // and there's nothing to resume.
  var RESUME_MIN = 10, RESUME_DONE = 0.9, SAVE_EVERY_MS = 10000;
  var track = null;   // the video playing: {v, pos(), dur(), started, saved, off}
  // The user's choice (Settings) of when a video played here counts as
  // watched: 'open', where the page marks it as it starts, or 'finish',
  // where it's marked once it has played past RESUME_DONE of its length.
  var markAtFinish = document.body.dataset.markWatched === 'finish';

  function resumable(pos, d) { return pos >= RESUME_MIN && !(d && pos >= d * RESUME_DONE); }
  function resumeAt(v) { return v.progress && resumable(v.progress.pos, v.progress.dur) ? v.progress.pos : 0; }
  // ``pos``/``d`` read the player's position and duration; ``seek`` moves it.
  function startTracking(v, pos, d, seek) {
    var t = {v: v, pos: pos, dur: d, seek: seek, started: false, saved: null, off: false};
    t.timer = setInterval(function () { saveProgress(t); }, SAVE_EVERY_MS);
    t.last = 0;
    if (markAtFinish) t.finishTimer = setInterval(function () { checkFinished(t); }, 1000);
    track = t;
    return t;
  }
  // Tell the page (``opts.onFinished``) the moment playback crosses into the
  // last stretch, so it can mark the video watched. Only on the crossing:
  // someone who then un-marks it isn't overruled a second later.
  function checkFinished(t) {
    if (track !== t || !t.started) return;
    var pos, d;
    try { pos = t.pos() || 0; d = t.dur() || t.v.duration; } catch (e) { return; }
    if (!d) return;
    var was = t.last;
    t.last = pos;
    if (was < d * RESUME_DONE && pos >= d * RESUME_DONE && !t.v.watched && opts.onFinished) opts.onFinished(t.v);
  }
  // Nothing is saved until playback has actually started: before that the
  // position reads 0, which would wipe out the point being resumed from.
  function saveProgress(t, keepalive) {
    if (!t || !t.started || t.off) return;
    var pos, d;
    try { pos = Math.floor(t.pos() || 0); d = Math.round(t.dur() || t.v.duration || 0) || null; } catch (e) { return; }
    if (pos === t.saved) return;
    t.saved = pos;
    // Keep the first ``at`` this session, so "Continue watching" doesn't
    // reshuffle under the video as it plays.
    var at = (t.v.progress && t.v.progress.at) || new Date().toISOString();
    t.v.progress = resumable(pos, d) ? {pos: pos, dur: d, at: at} : null;
    fetch('/watch/progress', {
      method: 'POST', keepalive: !!keepalive,
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: t.v.key, position: pos, duration: d})
    }).catch(function () {});
  }
  // Save where the video playing got to, then stop following it — nothing
  // fired later (a removed <video>'s pause event, say) can save over that.
  function stopTracking() {
    stopSponsorBlock();
    stopChapters();
    if (!track) return;
    clearInterval(track.timer);
    clearInterval(track.finishTimer);
    clearInterval(track.volTimer);
    saveProgress(track, true);
    track.started = false;
    track = null;
  }
  // Leaving an app installed to the iPhone home screen often skips pagehide,
  // and it may be killed in the background without another word, so hiding
  // saves too.
  window.addEventListener('pagehide', function () { if (track) saveProgress(track, true); });
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'hidden' && track) saveProgress(track, true);
  });

  // Whether ``v`` is playing and saving its resume point as it goes.
  function tracking(v) { return !!track && track.v === v && !track.off; }
  // Stop (or restart) saving ``v``'s resume point while it plays: once it's
  // been marked done, the next save would only put it back in Continue
  // watching. Does nothing unless ``v`` is the video playing.
  function setTracking(v, on) {
    if (!track || track.v !== v) return;
    track.off = !on;
    track.saved = null;
  }

  // Set or (with null) forget ``v``'s resume point by hand, outside of
  // playback. Resolves on success, rejects on failure.
  function setProgress(v, p) {
    v.progress = p;
    return fetch('/watch/progress', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      // Position 0 is too near the start to resume from, so the server drops it.
      body: JSON.stringify({key: v.key, position: p ? p.pos : 0, duration: p ? p.dur : null})
    }).then(function (r) { if (!r.ok) throw new Error(r.status); });
  }

  // ---- SponsorBlock -------------------------------------------------------
  // Segments for the video playing, per the channel's preference (see
  // services/sponsorblock.py): 'show' marks them under the video and offers
  // a skip button while one plays; 'skip' jumps past each one once, so
  // seeking back into it plays it, and offers to undo.
  var SB_LABEL = {
    sponsor: 'sponsor', selfpromo: 'self-promotion', interaction: 'interaction reminder', intro: 'intro',
    outro: 'outro', preview: 'preview', hook: 'hook', filler: 'filler', music_offtopic: 'non-music section'
  };
  var sb = null;   // {t, mode, segs, drawn, btn, until, onClick}

  function startSponsorBlock(t) {
    // The channel (or playlist) it's shown under picks the mode.
    var url = '/watch/segments/' + encodeURIComponent(t.v.videoId) + '?channel=' + encodeURIComponent(t.v.channelId || '');
    fetch(url, {headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || d.mode === 'off' || !d.segments.length || track !== t) return;
        sb = {t: t, mode: d.mode, segs: d.segments, drawn: false, btn: null, until: 0, onClick: null};
        sb.timer = setInterval(sbTick, 400);
      })
      .catch(function () {});
  }
  function stopSponsorBlock() {
    if (!sb) return;
    clearInterval(sb.timer);
    if (sb.btn) sb.btn.remove();
    sbBar.innerHTML = '';
    sb = null;
  }
  function sbTick() {
    var s = sb, t = s.t, pos, d;
    try { pos = t.pos(); d = t.dur() || t.v.duration; } catch (e) { return; }
    if (!s.drawn && d) {
      s.drawn = true;
      sbBar.innerHTML = s.segs.map(function (g) {
        return '<span class="w-sb-seg w-sb-' + esc(g.category) + '" title="' + esc(SB_LABEL[g.category] || g.category) +
          '" style="left:' + (g.start / d * 100) + '%;width:' + Math.max(0.4, (g.end - g.start) / d * 100) + '%"></span>';
      }).join('');
    }
    if (!t.started || pos == null) return;
    var seg = null;
    for (var i = 0; i < s.segs.length; i++) {
      var g = s.segs[i];
      if (pos >= g.start && pos < g.end - 0.5) { seg = g; break; }
    }
    var label = seg && (SB_LABEL[seg.category] || seg.category);
    if (s.mode === 'skip') {
      if (seg && !seg.skipped) {
        seg.skipped = true;
        t.seek(seg.end);
        var from = seg.start;
        sbShow(s, 'Skipped ' + label + ' · Undo', function () { t.seek(from); });
        s.until = Date.now() + 5000;
      } else if (s.until && Date.now() > s.until) {
        s.until = 0;
        sbShow(s, null);
      }
    } else if (seg) {
      var to = seg.end;
      sbShow(s, 'Skip ' + label + ' ⏭', function () { t.seek(to); });
    } else {
      sbShow(s, null);
    }
  }
  // The button over the video: shown with ``text``, or hidden with null.
  function sbShow(s, text, onClick) {
    if (!s.btn) {
      s.btn = document.createElement('button');
      s.btn.type = 'button';
      s.btn.className = 'w-sb-btn';
      s.btn.addEventListener('click', function () {
        if (s.onClick) s.onClick();
        s.until = 0;
        sbShow(s, null);
      });
      stage.appendChild(s.btn);
    }
    s.btn.hidden = !text;
    if (text) { s.btn.textContent = text; s.onClick = onClick; }
  }

  // ---- chapters -------------------------------------------------------------
  // The video's own chapters (services/chapters.py): a strip under the video
  // to click through them, and a list in the panel that follows along.
  var ch = null;   // {t, list: [{start, end, title}], drawn, at}
  var chOpen = false;   // the list stays open (or shut) from video to video

  function startChapters(t) {
    fetch('/watch/chapters/' + encodeURIComponent(t.v.videoId), {headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d || !d.chapters || !d.chapters.length || track !== t) return;
        ch = {t: t, list: d.chapters, drawn: false, at: -1};
        ch.timer = setInterval(chTick, 500);
        renderInfo();
      })
      .catch(function () {});
  }
  function stopChapters() {
    if (!ch) return;
    clearInterval(ch.timer);
    chBar.innerHTML = '';
    ch = null;
  }
  function seekChapter(sec) {
    if (!track || isNaN(sec)) return;
    track.seek(sec);
    if (ch) chTick();
  }
  // Where chapter ``i`` ends: its own end if known, else the next one's start.
  function chapterEnd(i, d) {
    var c = ch.list[i], next = ch.list[i + 1];
    return c.end != null ? c.end : next ? next.start : d;
  }
  function chTime(sec) { return dur(Math.floor(sec)); }
  function chapterList() {
    if (!ch || ch.t !== track) return '';
    return '<details class="w-chapters"' + (chOpen ? ' open' : '') + '>' +
      '<summary>Chapters <span class="w-ch-count">' + ch.list.length + '</span>' +
        '<span class="w-ch-now"></span></summary>' +
      '<ol>' + ch.list.map(function (c, i) {
        return '<li><button type="button" class="w-ch-item" data-act="chapter" data-i="' + i + '" data-start="' + c.start + '">' +
          '<span class="w-ch-time">' + chTime(c.start) + '</span>' +
          '<span class="w-ch-title">' + esc(c.title || 'Chapter ' + (i + 1)) + '</span></button></li>';
      }).join('') + '</ol></details>';
  }
  // Show the tooltip over chapter segment ``seg``, or hide it with null.
  // Centred on the segment, but kept inside the strip at either end.
  function chTip(seg) {
    var tip = chBar.querySelector('.w-ch-tip');
    if (!tip) return;
    if (!seg) { tip.hidden = true; return; }
    tip.textContent = seg.dataset.tip;
    tip.hidden = false;
    var bar = chBar.clientWidth, w = tip.offsetWidth;
    var mid = seg.offsetLeft + seg.offsetWidth / 2;
    tip.style.left = Math.max(0, Math.min(bar - w, mid - w / 2)) + 'px';
  }
  function chTick() {
    var c = ch, t = c.t, pos, d;
    try { pos = t.pos(); d = t.dur() || t.v.duration; } catch (e) { return; }
    if (!c.drawn && d) {
      c.drawn = true;
      chBar.innerHTML = c.list.map(function (x, i) {
        var end = Math.min(chapterEnd(i, d), d), title = x.title || 'Chapter ' + (i + 1);
        // Labelled, so the chapters can be scanned without hovering; the
        // tooltip still has the whole title when CSS has had to cut it short.
        return '<button type="button" class="w-ch-seg" data-i="' + i + '" data-start="' + x.start + '" data-tip="' +
          esc(chTime(x.start) + ' · ' + title) + '" style="left:' + (x.start / d * 100) +
          '%;width:' + Math.max(0.4, (end - x.start) / d * 100) + '%">' + esc(title) + '</button>';
      }).join('') + '<div class="w-ch-tip" role="tooltip" hidden></div>';
    }
    if (pos == null) return;
    var at = -1;
    for (var i = 0; i < c.list.length; i++) if (pos >= c.list[i].start) at = i;
    if (at === c.at) return;
    c.at = at;
    overlay.querySelectorAll('.w-ch-seg, .w-ch-item').forEach(function (el) {
      el.classList.toggle('on', +el.dataset.i === at);
    });
    var now = info.querySelector('.w-ch-now');
    if (now) now.textContent = at >= 0 ? (c.list[at].title || 'Chapter ' + (at + 1)) : '';
  }

  // ← / →: back or forward SEEK_STEP seconds, as on YouTube. While the
  // YouTube embed has focus its own player takes the keys instead, which
  // does the same.
  var SEEK_STEP = 5;
  var seekFlash = null, seekFlashT = null;
  function seekBy(d) {
    var t = track, pos, len;
    if (!t) return;
    try { pos = t.pos(); len = t.dur() || t.v.duration; } catch (e) { return; }
    if (pos == null) return;   // the YouTube API hasn't attached yet
    var to = Math.max(0, pos + d);
    if (len) to = Math.min(to, Math.max(0, len - 0.5));
    t.seek(to);
    if (!seekFlash) {
      seekFlash = document.createElement('div');
      seekFlash.className = 'w-seek-flash';
    }
    if (seekFlash.parentNode !== stage) stage.appendChild(seekFlash);
    seekFlash.textContent = d < 0 ? '« ' + SEEK_STEP + 's' : SEEK_STEP + 's »';
    seekFlash.classList.toggle('back', d < 0);
    seekFlash.hidden = false;
    clearTimeout(seekFlashT);
    seekFlashT = setTimeout(function () { seekFlash.hidden = true; }, 700);
  }

  // A thin bar along the foot of a thumbnail showing how far in the resume
  // point is.
  function progressBar(v) {
    var p = v.progress, d = p && (p.dur || v.duration);
    if (!d) return '';
    return '<div class="w-prog"><span style="width:' + Math.min(100, Math.round(p.pos / d * 100)) + '%"></span></div>';
  }

  // YouTube's iframe API, loaded the first time a YouTube video plays: the
  // embed can't otherwise be asked where it's up to.
  var ytApi = null;
  function youTubeApi() {
    if (!ytApi) ytApi = new Promise(function (resolve, reject) {
      var prev = window.onYouTubeIframeAPIReady;
      window.onYouTubeIframeAPIReady = function () { if (prev) prev(); resolve(window.YT); };
      var s = document.createElement('script');
      s.src = 'https://www.youtube.com/iframe_api';
      s.onerror = function () { ytApi = null; reject(new Error('iframe API failed to load')); };
      document.head.appendChild(s);
    });
    return ytApi;
  }

  // ---- volume ------------------------------------------------------------
  // The last volume and mute setting, kept in this browser and shared by both
  // players, so a video doesn't start at full volume after the last one was
  // turned down. iOS doesn't let a page set volume (the phone's buttons rule
  // there), so only the mute setting has any effect on an iPhone.
  var VOL_KEY = 'watch-volume-v1';
  function loadVolume() {
    try {
      var o = JSON.parse(localStorage.getItem(VOL_KEY));
      if (o && typeof o.volume === 'number' && o.volume >= 0 && o.volume <= 1) return {volume: o.volume, muted: !!o.muted};
    } catch (e) {}
    return null;
  }
  function saveVolume(volume, muted) {
    try { localStorage.setItem(VOL_KEY, JSON.stringify({volume: volume, muted: !!muted})); } catch (e) {}
  }
  function rememberVolume(video) {
    var o = loadVolume();
    if (o) { video.volume = o.volume; video.muted = o.muted; }
    video.addEventListener('volumechange', function () { saveVolume(video.volume, video.muted); });
  }
  // YouTube's player sends no event when its volume changes, so it's read
  // once a second. The first reading only sets the baseline, so the embed's
  // own starting volume never overwrites the saved one.
  function rememberYouTubeVolume(t, yt) {
    var o = loadVolume();
    if (o) {
      yt.setVolume(Math.round(o.volume * 100));
      // Only ever mute: unmuting an embed that autoplayed muted (as browsers
      // can insist) would stop it.
      if (o.muted) yt.mute();
    }
    var last = null;
    t.volTimer = setInterval(function () {
      if (!yt.getVolume) return;
      var now = {volume: yt.getVolume() / 100, muted: yt.isMuted()};
      if (last && (now.volume !== last.volume || now.muted !== last.muted)) saveVolume(now.volume, now.muted);
      last = now;
    }, 1000);
  }

  // How long an archived file gets to become playable before it's taken as
  // one this browser won't play (see play).
  var LOAD_TIMEOUT_MS = 15000;

  // Vertical videos get a stage of their own shape rather than a 16:9 box
  // (style.css, .w-player.portrait). YouTube's embed can't say what shape its
  // video is, so a Short is taken as 9:16; an archived file says once it loads.
  function setShape(w, h) {
    var p = overlay.querySelector('.w-player');
    var portrait = !!(w && h && h > w);
    p.classList.toggle('portrait', portrait);
    p.style.setProperty('--arw', portrait ? w : 16);
    p.style.setProperty('--arh', portrait ? h : 9);
  }

  // Play ``v``, from its resume point unless ``o.fromStart``. ``o.source``
  // forces 'file' or 'youtube' (``o.fellBack`` saying why it's YouTube's);
  // ``o.onClose`` runs when the player is
  // dismissed; the rest is described at renderInfo. Playing another video
  // while open replaces the one playing.
  function play(v, o) {
    o = o || {};
    var opening = !isOpen();
    ensureOverlay();
    // Each video starts at the top of the sheet, not wherever the last one
    // was scrolled to.
    if (!isTheater()) overlay.scrollTop = 0;
    stopTracking();   // the video being replaced
    var onClose = o.onClose || opts.onClose;
    opts = o;
    opts.onClose = onClose;
    var source = o.source || (v.archived ? 'file' : 'youtube');
    cur = v;
    curSource = source;
    fellBack = source === 'youtube' && !!o.fellBack;
    resumedAt = o.fromStart ? 0 : resumeAt(v);
    if (v.short) setShape(9, 16); else setShape(0, 0);
    var t;

    if (source === 'file') {
      // playsinline: an iPhone otherwise jumps straight to its own fullscreen player.
      // The #t= fragment has the browser itself start loading and playing at
      // the resume point. Setting currentTime once metadata arrives isn't
      // enough on its own: Safari plays from the start and only honours it
      // seconds later, if at all.
      stage.innerHTML = '<video controls autoplay playsinline preload="metadata" src="/watch/media/' +
        encodeURIComponent(v.videoId) + (resumedAt ? '#t=' + resumedAt : '') + '"></video>';
      var video = stage.querySelector('video');
      rememberVolume(video);
      // Until playback reaches the resume point its position is the start,
      // which mustn't be saved over the point being resumed from.
      var reached = !resumedAt;
      var checkReached = function () {
        if (!reached && video.currentTime >= resumedAt - 1) reached = true;
        if (reached && track === t && !video.paused) t.started = true;
      };
      // A browser that ignored the fragment: seek by hand, though not at
      // loadedmetadata, which Safari mishandles.
      video.addEventListener('canplay', function () {
        if (!reached && video.currentTime < resumedAt - 1) video.currentTime = resumedAt;
      }, {once: true});
      // Someone who scrubs before the jump lands has picked their own place.
      video.addEventListener('seeked', function () { reached = true; checkReached(); });
      video.addEventListener('timeupdate', checkReached);
      // iOS ignores autoplay until the page has been tapped; asking while
      // the tap that opened the player is still being handled counts.
      var started = video.play();
      if (started) started.catch(function () {});
      video.addEventListener('error', function () { if (track === t) fallBack(v); });
      // iOS Safari can meet a file it won't play with silence — no error, no
      // metadata — so give up on one that hasn't got anywhere in a while.
      var stalled = setTimeout(function () { if (track === t) fallBack(v); }, LOAD_TIMEOUT_MS);
      video.addEventListener('canplay', function () { clearTimeout(stalled); }, {once: true});
      video.addEventListener('loadedmetadata', function () {
        // A container the browser opens but a video codec it can't decode
        // plays as sound over black, which is no better than an error.
        if (!video.videoWidth) { if (track === t) fallBack(v); return; }
        if (track === t) setShape(video.videoWidth, video.videoHeight);
      }, {once: true});
      t = startTracking(v, function () { return video.currentTime; }, function () { return video.duration; },
        function (sec) { video.currentTime = sec; });
      video.addEventListener('playing', checkReached);
      video.addEventListener('pause', function () { saveProgress(t); });
      if (v.jellyfin) {
        // Tell Jellyfin once it's essentially been watched, so it stops
        // offering the episode as unplayed.
        var reported = false;
        video.addEventListener('timeupdate', function () {
          if (reported || !video.duration || video.currentTime < video.duration * 0.9) return;
          reported = true;
          fetch('/watch/played/' + encodeURIComponent(v.videoId), {method: 'POST'});
        });
      }
    } else {
      stage.innerHTML = '<iframe src="https://www.youtube-nocookie.com/embed/' + encodeURIComponent(v.videoId) +
        '?autoplay=1&playsinline=1&rel=0&enablejsapi=1&origin=' + encodeURIComponent(location.origin) +
        // The embed only takes whole seconds.
        (resumedAt ? '&start=' + Math.floor(resumedAt) : '') + '" title="' + esc(v.title) +
        '" allow="autoplay; encrypted-media; picture-in-picture; fullscreen"' +
        ' allowfullscreen referrerpolicy="strict-origin-when-cross-origin"></iframe>' +
        // Touch screens only (see the CSS): catches a swipe down on the top left
        // of the video, which the iframe would otherwise keep to itself. A
        // tap on it plays or pauses, as a tap there would have.
        '<div class="w-yt-grab" aria-hidden="true"></div>';
      var iframe = stage.querySelector('iframe');
      stage.querySelector('.w-yt-grab').addEventListener('click', function () {
        if (!t.yt || !t.yt.getPlayerState || !window.YT) return;
        if (t.yt.getPlayerState() === YT.PlayerState.PLAYING) t.yt.pauseVideo(); else t.yt.playVideo();
      });
      t = startTracking(v, function () { return t.yt && t.yt.getCurrentTime(); }, function () { return t.yt && t.yt.getDuration(); },
        function (sec) { if (t.yt && t.yt.seekTo) t.yt.seekTo(sec, true); });
      // Without the API the video still plays; it just isn't tracked.
      youTubeApi().then(function (YT) {
        if (track !== t) return;   // closed or replaced while the API loaded
        var playing = function (state) { return state === YT.PlayerState.PLAYING; };
        t.yt = new YT.Player(iframe, {events: {
          // The embed autoplays, so it may be playing before the API attaches.
          onReady: function (e) {
            if (track !== t) return;
            rememberYouTubeVolume(t, e.target);
            if (playing(e.target.getPlayerState())) t.started = true;
          },
          onStateChange: function (e) {
            if (track !== t) return;
            if (playing(e.data)) t.started = true;
            else if (e.data === YT.PlayerState.PAUSED || e.data === YT.PlayerState.ENDED) saveProgress(t);
          }
        }});
      }).catch(function () {});
    }
    startSponsorBlock(t);
    startChapters(t);
    resetSwipe();
    overlay.hidden = false;
    renderInfo();
    playerEntry(opening, o.historyKey);
  }
  // ``opts`` with ``extra`` on top, to play the same video again differently.
  function withOpts(extra) {
    var o = {};
    Object.keys(opts).forEach(function (k) { o[k] = opts[k]; });
    Object.keys(extra).forEach(function (k) { o[k] = extra[k]; });
    return o;
  }
  // The archived copy won't play here (a format the browser can't handle,
  // or the file's gone): switch to YouTube's, picking up where it got to.
  function fallBack(v) { play(v, withOpts({source: 'youtube', fellBack: true})); }
  function close() {
    if (!overlay || overlay.hidden) return;
    popPlayerEntry();
    stopTracking();
    stage.innerHTML = '';   // removing the element is what stops playback
    overlay.hidden = true;
    overlay.classList.remove('theater');
    resetSwipe();
    var cb = opts.onClose;
    opts = {};
    cur = null;
    if (cb) cb();
  }

  // ---- history ---------------------------------------------------------
  // Opening the player adds a history entry (same URL), so Back closes it
  // and goes no further, as it would leaving a video page; Forward then
  // opens it again. Prev / Next swap the video in place rather than
  // stacking entries. Closing it any other way (Esc, Close, the backdrop)
  // steps back off the entry too, so the next Back leaves the page and
  // Forward reopens it the same way.
  //
  // Reopening needs the page: the entry holds the page's key for the video
  // (``o.historyKey``), and ``Watch.onHistoryPlay(key)`` plays it again —
  // through the page's own play, so its state follows. A page that doesn't
  // set it can't reopen, and Forward steps over the entry instead.
  var skipPop = false, restoring = false;
  function ours(st) { return !!(st && st.wPlayer); }
  function playerEntry(opening, key) {
    try {
      if (restoring) history.replaceState({wPlayer: true, key: key || null}, '');
      else if (opening) history.pushState({wPlayer: true, key: key || null}, '');
      else if (ours(history.state)) history.replaceState({wPlayer: true, key: key || null}, '');
    } catch (e) {}
  }
  function popPlayerEntry() {
    if (!ours(history.state)) return;
    skipPop = true;
    history.back();
  }
  // Play the entry's video again, without adding another entry for it.
  // False if there's nothing to play.
  function reopen(st) {
    if (!api.onHistoryPlay || !st.key) return false;
    restoring = true;
    try { api.onHistoryPlay(st.key); } finally { restoring = false; }
    return isOpen();
  }
  window.addEventListener('popstate', function (e) {
    if (skipPop) { skipPop = false; return; }
    if (ours(e.state)) {
      // Forward onto the player's entry: open it again, or step over it.
      if (!isOpen() && !reopen(e.state)) { skipPop = true; history.back(); }
      return;
    }
    if (isOpen()) close();   // Back: the entry's already gone
  });
  // A reload (or a return that wasn't kept in memory) lands on the player's
  // entry with the player shut: the page calls this once it's set up, to
  // open it again — or, failing that, treat the entry as the page's own.
  function restore() {
    if (ours(history.state) && !isOpen() && !reopen(history.state)) {
      try { history.replaceState(null, ''); } catch (e) {}
    }
  }

  var api = {
    esc: esc, hue: hue, ago: ago, agoShort: agoShort, dur: dur,
    badges: badges, watchBtn: watchBtn, thumb: thumb, card: card, progressBar: progressBar, setProgress: setProgress, saveWatched: saveWatched,
    canPlayHere: canPlayHere, play: play, close: close, isOpen: isOpen, refresh: refresh,
    tracking: tracking, setTracking: setTracking, markAtFinish: markAtFinish,
    restore: restore, onHistoryPlay: null
  };
  return api;
})();
