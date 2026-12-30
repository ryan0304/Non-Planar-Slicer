(function(){
  'use strict';

  // ---- How-to-use guide -----------------------------------------------------
  // Six short pages of text (#guide-modal in index.html), opened by the Help
  // button in the top bar (ux_start.js adds it) or the "?" key. It never opens
  // by itself: a first visit gets the welcome panel in ux_start.js instead.
  //
  // The pages used to play recorded screenshots, which went out of date with
  // every change to the interface. Each page now has a "Show me where" button
  // that starts the tour (ux_start.js) on the real control.

  var SEEN_KEY = 'trident-guide-seen';
  var DESIGN_KEY = 'design-state';
  var PENDING_KEY = 'trident-guide-pending';   // first visit begun, not finished

  function markSeen(){
    try {
      localStorage.setItem(SEEN_KEY, '1');
      localStorage.removeItem(PENDING_KEY);
    } catch(e){}
  }

  // ---- is this a true first visit? ------------------------------------------
  // ALL three must hold:
  //   1. trident-guide-seen has never been set,
  //   2. no design is stored under design-state -- otherwise this would race
  //      designer.js's own session-restore dialog. The app autosaves within a
  //      second of loading, so the pending mark remembers a first visit that
  //      was reloaded before it was finished.
  //   3. window.top === window.self. NOT optional: viewer/dev_smoke.html loads
  //      this page inside an IFRAME and clicks real controls; anything that
  //      opened by itself there would swallow those clicks. Do not special-case
  //      dev_smoke.html's URL -- the rule is never to open by itself while framed.
  var seen = true, hasDesign = true, pending = false;
  try { seen = !!localStorage.getItem(SEEN_KEY); } catch(e){ seen = true; }             // fail closed
  try { hasDesign = !!localStorage.getItem(DESIGN_KEY); } catch(e){ hasDesign = true; } // fail closed
  try { pending = !!localStorage.getItem(PENDING_KEY); } catch(e){}
  function shouldAutoOpen(seen, hasDesign, pending, isTopLevel){
    return !seen && (!hasDesign || pending) && isTopLevel;
  }
  window.__guideShouldAutoOpen = shouldAutoOpen;
  // Read by ux_start.js, which shows the welcome and calls markSeen() when it closes.
  window.__firstVisit = {
    yes: shouldAutoOpen(seen, hasDesign, pending, window.top === window.self),
    markSeen: markSeen
  };
  if(window.__firstVisit.yes){
    try { localStorage.setItem(PENDING_KEY, '1'); } catch(e){}
  }

  // ---- the dialog -------------------------------------------------------------
  var modal = document.getElementById('guide-modal');
  if(!modal) return;

  var card = modal.querySelector('.guide-modal-card');
  var body = modal.querySelector('.guide-modal-body');
  var backdrop = modal.querySelector('.guide-modal-backdrop');
  var closeBtn = document.getElementById('guide-modal-close');
  var backBtn = document.getElementById('guide-back');
  var nextBtn = document.getElementById('guide-next');
  var tourBtn = document.getElementById('guide-tour');
  var dotsWrap = document.getElementById('guide-dots');
  var triggerBtn = document.getElementById('guide-btn');
  var slides = Array.prototype.slice.call(modal.querySelectorAll('.guide-slide'));

  var current = 0;
  var opener = null;

  slides.forEach(function(){
    var d = document.createElement('span');
    d.className = 'guide-dot';
    dotsWrap.appendChild(d);
  });
  var dots = Array.prototype.slice.call(dotsWrap.querySelectorAll('.guide-dot'));

  function renderSlide(){
    slides.forEach(function(s, i){ s.style.display = (i === current) ? '' : 'none'; });
    dots.forEach(function(d, i){ d.classList.toggle('active', i === current); });
    backBtn.textContent = (current === 0) ? 'Skip' : 'Back';
    nextBtn.textContent = (current === slides.length - 1) ? 'Done' : 'Next';
    if(body) body.scrollTop = 0;
  }

  function isOpen(){ return modal.style.display !== 'none'; }

  function openGuide(fromEl){
    opener = fromEl || document.activeElement;
    current = 0;
    renderSlide();
    if(tourBtn) tourBtn.textContent = (window.UX && window.UX.tourLabel) ? window.UX.tourLabel() : 'Show me around';
    modal.style.display = 'flex';
    if(closeBtn) closeBtn.focus();
  }

  // Closing always marks the guide seen, whichever way it happens.
  function closeGuide(){
    if(!isOpen()) return;
    modal.style.display = 'none';
    markSeen();
    // #guide-btn itself is never on screen, so focus falls back to Help.
    var spots = [opener, document.getElementById('ux-help-btn'), triggerBtn];
    for(var i = 0; i < spots.length; i++){
      if(spots[i] && spots[i].offsetParent !== null && typeof spots[i].focus === 'function'){ spots[i].focus(); break; }
    }
    opener = null;
  }
  window.__openGuide = openGuide;

  function trapFocus(e){
    var all = card.querySelectorAll('button, input, select, textarea, [tabindex]');
    var focusables = Array.prototype.filter.call(all, function(el){
      return !el.disabled && el.tabIndex !== -1 && el.offsetParent !== null;
    });
    if(!focusables.length) return;
    var first = focusables[0], last = focusables[focusables.length - 1];
    if(e.shiftKey && document.activeElement === first){ e.preventDefault(); last.focus(); }
    else if(!e.shiftKey && document.activeElement === last){ e.preventDefault(); first.focus(); }
  }

  if(backBtn) backBtn.addEventListener('click', function(){
    if(current === 0){ closeGuide(); return; }   // page 1: this button reads "Skip"
    current -= 1;
    renderSlide();
  });
  if(nextBtn) nextBtn.addEventListener('click', function(){
    if(current === slides.length - 1){ closeGuide(); return; }   // last page: reads "Done"
    current += 1;
    renderSlide();
  });
  if(closeBtn) closeBtn.addEventListener('click', closeGuide);
  // Orientation content, not a decision: a click beside it may close it.
  if(backdrop) backdrop.addEventListener('click', closeGuide);
  if(triggerBtn) triggerBtn.addEventListener('click', function(){ openGuide(triggerBtn); });

  // Both kinds of tour button leave the guide for the real interface.
  function toTour(stepId){
    if(!(window.UX && window.UX.startTour)) return;
    closeGuide();
    window.UX.startTour(stepId);
  }
  if(tourBtn) tourBtn.addEventListener('click', function(){ toTour(null); });
  slides.forEach(function(s){
    var b = s.querySelector('.guide-show');
    if(b) b.addEventListener('click', function(){ toTour(b.getAttribute('data-tour')); });
  });

  document.addEventListener('keydown', function(e){
    if(isOpen()){
      if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); closeGuide(); return; }
      if(e.key === 'Tab'){ trapFocus(e); }
      return;
    }
    if(e.key !== '?') return;
    // Leave native "?" behavior (e.g. typed into a search box) alone.
    var tag = e.target && e.target.tagName;
    if(tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
    // Not on top of a dialog that is waiting for an answer, or of the tour.
    var asks = document.getElementById('session-modal');
    if((asks && asks.style.display !== 'none') || (window.UX && window.UX.overlayOpen && window.UX.overlayOpen())) return;
    e.preventDefault();
    openGuide(null);
  }, true);
})();
