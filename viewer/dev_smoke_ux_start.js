/* dev_smoke_ux_start.js - tests of ux_start.js: welcome, preset gallery, tour,
   picture in the session dialog. */
(function () {
  'use strict';
  const J = JSON.stringify;
  // Hash of the request each preset gave BEFORE the gallery existed (commit 8af88d5,
  // default printer and filament, picked in the <select>).
  const REQUEST = ['dafd258b', '43d17db5', 'b201ae13', 'fa1fe6b3', '270687ce', '8ab69b96', '66a10be5', '4e3f452a'];
  const sorted = o => o && typeof o === 'object' ? Array.isArray(o) ? o.map(sorted)
    : Object.keys(o).sort().reduce((a, k) => { a[k] = sorted(o[k]); return a; }, {}) : o;
  const hash = o => { let h = 0x811c9dc5; for (const c of J(sorted(o))) h = Math.imul(h ^ c.charCodeAt(0), 0x01000193) >>> 0; return h.toString(16); };
  const LIVE = ['__previewFloored', '__previewBelowBed', '__previewWallMeta', '__sitePreviewSites', '__zonePreviewBands', '__zoneInertBands', '__loopFabricPreview'];
  const inked = cv => { if (!cv.width) return 0; const d = cv.getContext('2d').getImageData(0, 0, cv.width, cv.height).data; let n = 0; for (let i = 3; i < d.length; i += 4) if (d[i]) n++; return n / (d.length / 4); };
  // In the order of the preset menu, whatever order the page shows them in.
  const cardsIn = (t, id) => {
    const names = [...t.$('preset-select').options].slice(1).map(o => o.textContent);
    const at = c => names.indexOf(c.querySelector('.uxs-name').textContent);
    return [...t.d.querySelectorAll('#' + id + ' .uxs-card')].sort((a, b) => at(a) - at(b));
  };
  const calm = (t, on) => { const real = t.w.matchMedia.bind(t.w); t.w.matchMedia = q => /reduced-motion/.test(q) ? { matches: on, addEventListener() {} } : real(q); };

  Smoke.group('ux_gallery', 'Preset gallery', 21, async t => {
    const w = t.w, open = () => !!t.d.getElementById('ux-gallery') && t.shown('ux-gallery');
    calm(t, true);
    await t.drawn(() => t.set('d-radius', 41));
    const live = LIVE.map(k => w[k]), mine = t.body();
    t.$('ux-browse').focus();
    t.click('ux-browse');
    t.ok('Browse designs opens the gallery', open(), 'closed');
    const cards = cardsIn(t, 'ux-gallery');
    t.eq('it shows the presets of the <select>, in order', cards.map(c => c.querySelector('.uxs-name').textContent), [...t.$('preset-select').options].slice(1).map(o => o.textContent));
    cards.forEach(c => c.scrollIntoView({ block: 'nearest' }));
    await t.until(() => cards.every(c => c.querySelector('.uxs-size').textContent), 8000);
    t.ok('every card has a picture drawn on it', cards.every(c => inked(c.querySelector('canvas')) > 0.1), cards.map(c => inked(c.querySelector('canvas')).toFixed(2)).join());
    t.ok('drawing the cards leaves the facts about the live draft alone', LIVE.every((k, i) => w[k] === live[i]), LIVE.filter((k, i) => w[k] !== live[i]).join());
    t.eq('...and the design too', t.body(), mine);
    t.eq('the designs known to warn come last', [...t.d.querySelectorAll('#ux-gallery .uxs-card')].slice(-2).map(c => c.querySelector('.uxs-name').textContent), ['Twisted Star', 'Aggressive Twist Star']);
    t.ok('sizes are the design\'s own (Gentle Wave: radius 32, height 45)', /^64 mm wide, 45 mm tall$/.test(cards[0].querySelector('.uxs-size').textContent), cards[0].querySelector('.uxs-size').textContent);
    t.eq('exactly the two designs known to warn say so', cards.filter(c => c.querySelector('.uxs-warn')).map(c => c.querySelector('.uxs-name').textContent), ['Twisted Star', 'Aggressive Twist Star']);
    t.ok('the keyboard starts on a card', t.d.activeElement === cards[0], t.d.activeElement.className);
    t.key('Tab', cards[0], { shiftKey: true });
    t.key('Tab', t.d.activeElement, { shiftKey: true });
    t.ok('Tab stays inside the gallery', t.$('ux-gallery').contains(t.d.activeElement), t.d.activeElement.id);
    t.key('Escape', t.d.activeElement);
    t.eq('Esc closes it and gives focus back', [open(), t.d.activeElement.id], [false, 'ux-browse']);
    t.eq('...without touching the design', t.body(), mine);

    // One card, one click: applied, announced, undoable.
    const seen = [];
    w.addEventListener('ux:design-applied', e => seen.push(e.detail.source));
    t.click('ux-browse');
    await t.drawn(() => cards[1].click());
    t.eq('one click loads the design, closes the gallery and says so once', [t.body().shape, t.body().height, open(), seen.length, seen[0]], ['star', 50, false, 1, 'gallery']);
    const note = t.q('.uxs-note'), hasToast = typeof w.UX.toast === 'function';
    t.ok('the note names the design and repeats its warning', hasToast || /Twisted Star.*mid-air/.test(note.textContent), note.textContent);
    if (hasToast) t.click('undo-btn'); else note.querySelector('button').click();
    t.eq('Undo in the note brings the old design back', t.body(), mine);

    // The request is what it always was, by either road.
    await t.fresh();
    const viaSelect = [], viaCard = [];
    for (let i = 0; i < 8; i++) { t.set('preset-select', i); viaSelect.push(hash(t.body())); }
    t.eq('every preset asks the server for exactly what it did before', viaSelect, REQUEST);
    for (let i = 0; i < 8; i++) { t.w.UX.openGallery(); cardsIn(t, 'ux-gallery')[i].click(); viaCard.push(hash(t.body())); }
    t.eq('...and a card gives the same request as the <select>', viaCard, REQUEST);

    // Motion: a picture turns only while it is pointed at, and never when motion is reduced.
    const w2 = t.w;
    w2.UX.openGallery();
    const c = cardsIn(t, 'ux-gallery')[2], cv = c.querySelector('canvas');
    await t.need('the card picture', () => cv.__drawn);
    const point = type => c.dispatchEvent(new w2.PointerEvent(type, { pointerType: 'mouse' }));
    calm(t, true);
    point('pointerenter');
    t.ok('reduced motion: pointing at a card moves nothing', !w2.UX.startDebug().spinning, 'spinning');
    calm(t, false);
    let n = cv.__drawn;
    point('pointerenter');
    t.ok('pointing at a card turns its picture', !!await t.until(() => cv.__drawn > n + 1, 3000), cv.__drawn - n);
    point('pointerleave');
    c.blur();
    n = cv.__drawn;
    await t.sleep(200);
    t.eq('it stops when the pointer leaves', [w2.UX.startDebug().spinning, cv.__drawn - n], [false, 0]);
    point('pointerenter');
    w2.document.dispatchEvent(new w2.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    t.eq('closing the gallery stops it as well', w2.UX.startDebug().spinning, false);
  });

  Smoke.group('ux_welcome', 'Welcome, tour and session picture', 26, async t => {
    let w = t.w;
    const up = () => !!t.d.getElementById('ux-welcome');
    t.ok('the welcome never opens by itself in a framed page', !up(), 'open');
    const before = t.body();
    w.UX.openWelcome();
    t.ok('it says that this drives a real printer and to do a dry run', /real printer.*dry run/i.test(t.$('ux-safety').textContent) && t.$('ux-safety').getClientRects().length > 0, 'missing');
    t.ok('the covered panel cannot be reached', t.$('panel').inert, 'not inert');
    const sel = t.$('ux-printer');
    t.eq('it lists every printer of the panel', [...sel.options].map(o => o.value), [...t.d.querySelectorAll('#printer-combo-list .mb-combo-option')].map(o => o.dataset.key));
    t.ok('the limits are the selected printer\'s, and not called measured', /235 x 235.*160 mm.*0\.95 mm.*built-in/.test(t.$('ux-printer-limits').textContent), t.$('ux-printer-limits').textContent);
    // Not under a cover: what the panel says about a switch is repeated here.
    w.__testInjectPrinter(Object.assign({}, (await (await w.fetch('/api/printers')).json()).printers[0], { key: 'tight', name: 'Tight One', z_amp_max: 0.4 }));
    w.__uxStartHooks.selectPrinter('tight');       // the panel's own switch, notice included
    await t.until(() => t.d.querySelector('.uxs-msg'), 2000);
    const msg = t.q('#ux-welcome .uxs-msgs').textContent;
    t.ok('a clamp notice behind the welcome is shown in it', /0\.40/.test(msg) && /clamped/.test(msg), msg);
    t.ok('...and the limits line follows', /0\.4 mm/.test(t.$('ux-printer-limits').textContent), t.$('ux-printer-limits').textContent);
    sel.value = 'bambu_a1'; t.fire(sel, 'change');
    t.eq('choosing a printer there is choosing it in the panel', [t.body().printer, t.$('printer-combo-label').textContent], ['bambu_a1', 'Bambu Lab A1']);
    t.click('ux-printer-add');
    t.key('Escape', t.d.activeElement);
    t.eq('Esc in the import form closes the form, not the welcome', [t.shown('printer-modal'), up()], [false, true]);
    t.key('Escape', t.d.body);
    t.eq('Esc closes it, frees the panel and focuses a control there', [up(), t.$('panel').inert, t.d.activeElement.id], [false, false, 'ux-browse']);

    await t.fresh(); w = t.w;
    w.UX.openWelcome();
    t.click('ux-scratch');
    t.eq('Start from scratch keeps the default design', [up(), J(t.body()) === J(before)], [false, true]);
    w.UX.openWelcome();
    await t.drawn(() => cardsIn(t, 'ux-welcome')[4].click());
    t.eq('one click on a picture is enough', [up(), t.body().radius, t.body().height], [false, 28, 65]);
    w.UX.openWelcome();
    await t.load({ radius: 25 });
    t.ok('opening a file closes it, so the file\'s messages are in view', !up(), 'open');
    t.eq('...and it does not come back', w.localStorage.getItem('trident-guide-seen'), '1');

    // Tour
    if (t.shown('history-modal')) t.click('eh-modal-done');
    const now = t.body();
    w.UX.startTour(null);
    const n = w.UX.tourSteps().length;
    t.ok('every step points at a control that is on screen', w.UX.tourSteps().every(s => s.el), J(w.UX.tourSteps().filter(s => !s.el).map(s => s.id)));
    const walk = [t.$('ux-tour-title').textContent];
    for (let i = 1; i < n; i++) { t.key('ArrowRight', t.d.activeElement); walk.push(t.$('ux-tour-title').textContent); }
    t.eq('the arrow keys walk through all of it', new Set(walk).size, n);
    t.key('ArrowLeft', t.d.activeElement);
    t.key('Escape', t.d.activeElement);
    t.eq('Esc leaves at any step and focuses Help', [!!t.d.getElementById('ux-tour'), t.d.activeElement.id], [false, 'ux-help-btn']);
    t.click('ux-help-btn');
    t.ok('the guide offers to go on from that step', new RegExp((n - 1) + ' of ' + n).test(t.$('guide-tour').textContent), t.$('guide-tour').textContent);
    t.click('guide-tour');
    t.eq('...and does', t.$('ux-tour-title').textContent, walk[n - 2]);
    t.click('ux-tour-next'); t.click('ux-tour-next');
    t.ok('Done ends it', !t.d.getElementById('ux-tour') && w.UX.tourLabel() === 'Show me around', w.UX.tourLabel());
    t.eq('the tour changes nothing in the design', t.body(), now);

    // Session dialog
    await t.fresh({ 'design-state': J({ shape: 'star', radius: 30, height: 50, xy_twist: 1.5 }) });
    const cv = t.$('sr-picture');
    t.ok('the question shows a picture of the saved design', !cv.hidden && inked(cv) > 0.05, cv.hidden + ' ' + inked(cv));
    t.ok('...and calls the twist turns, not degrees', /1\.5 turns/.test(t.$('sr-summary').textContent), t.$('sr-summary').textContent);
    t.d.activeElement.blur();
    t.key('Enter', t.d.body);
    t.eq('Enter continues with it, wherever the focus is', [t.shown('session-modal'), t.body().shape], [false, 'star']);
    await t.fresh();
    const untouched = t.w.localStorage.getItem('design-state');
    await t.fresh({ 'design-state': untouched });
    t.ok('(must not fire) a design nobody touched is not offered back', !t.shown('session-modal'), t.$('sr-summary').textContent);
    await t.fresh({ 'design-state': J({ shape: 'star' }) });
    t.key('Tab', t.d.activeElement);
    t.key('Enter', t.d.activeElement);
    t.eq('(must not fire) Enter on "Start new" is not taken for "Continue"', [t.d.activeElement.id, t.shown('session-modal')], ['sr-new', true]);
  });
})();
