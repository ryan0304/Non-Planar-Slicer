/* ==========================================================================
   site.js -- scroll reveals, count-ups, nav state, smooth scroll, the logo
   self-trace, and the CTA_URL constant.
   ========================================================================== */
(function () {
  'use strict';

  /* ------------------------------------------------------------------
     CTA_URL -- the one place this is defined. Repoint here if the app
     moves.
     ------------------------------------------------------------------ */
  var CTA_URL = '/viewer/index.html';

  var ctaIds = ['nav-cta', 'hero-cta-primary', 'close-cta', 'footer-cta'];
  for (var i = 0; i < ctaIds.length; i++) {
    var elCta = document.getElementById(ctaIds[i]);
    if (elCta) elCta.setAttribute('href', CTA_URL);
  }

  var reduceMQ = window.matchMedia('(prefers-reduced-motion: reduce)');

  /* ------------------------------------------------------------------
     Stagger delays -- set once at load so whichever order elements
     become visible in, siblings within a .stagger group keep their
     fixed offset from each other.
     ------------------------------------------------------------------ */
  var staggerGroups = document.querySelectorAll('.stagger');
  for (var g = 0; g < staggerGroups.length; g++) {
    var group = staggerGroups[g];
    var step = parseInt(group.getAttribute('data-stagger'), 10) || 60;
    var children = group.querySelectorAll('.reveal');
    for (var c = 0; c < children.length; c++) {
      children[c].style.transitionDelay = (c * step) + 'ms';
    }
  }

  /* ------------------------------------------------------------------
     Scroll reveals: IntersectionObserver, threshold 0.15, unobserve
     after firing. Reduced motion already shows everything via CSS, so
     this observer is skipped entirely in that case (nothing to fire).
     ------------------------------------------------------------------ */
  var revealEls = document.querySelectorAll('.reveal');
  if (!reduceMQ.matches && 'IntersectionObserver' in window) {
    var revealIO = new IntersectionObserver(function (entries, obs) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) {
          entry.target.classList.add('is-visible');
          obs.unobserve(entry.target);
        }
      });
    }, { threshold: 0.15 });
    revealEls.forEach(function (elr) { revealIO.observe(elr); });
  } else {
    revealEls.forEach(function (elr) { elr.classList.add('is-visible'); });
  }

  /* ------------------------------------------------------------------
     Count-ups: mono numerals count from 0 on reveal, 800ms ease-out.
     ------------------------------------------------------------------ */
  var countEls = document.querySelectorAll('.count-up');
  function easeOutCubic(x) { return 1 - Math.pow(1 - x, 3); }

  function runCount(elc) {
    var target = parseInt(elc.getAttribute('data-count'), 10);
    if (!isFinite(target)) return;
    if (reduceMQ.matches) {
      elc.textContent = String(target);
      return;
    }
    var duration = 800;
    var startTime = null;
    function step(now) {
      if (startTime === null) startTime = now;
      var t = Math.min(1, (now - startTime) / duration);
      var val = Math.round(target * easeOutCubic(t));
      elc.textContent = String(val);
      if (t < 1) requestAnimationFrame(step);
    }
    requestAnimationFrame(step);
  }

  if (countEls.length) {
    if (!reduceMQ.matches && 'IntersectionObserver' in window) {
      var countIO = new IntersectionObserver(function (entries, obs) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            runCount(entry.target);
            obs.unobserve(entry.target);
          }
        });
      }, { threshold: 0.4 });
      countEls.forEach(function (elc) { countIO.observe(elc); });
    } else {
      countEls.forEach(runCount);
    }
  }

  /* ------------------------------------------------------------------
     Nav state: hairline border + backdrop blur as soon as the page moves.

     The nav must gain its background the moment ANYTHING can pass beneath
     it -- which is immediately, since the header is sticky over a full-bleed
     hero. The previous version waited until 80% of the hero had scrolled by
     (rootMargin '-80% 0px 0px 0px'), so through most of the first screen the
     nav links sat transparent on top of a moving 100px headline and were
     genuinely unreadable. A small scroll threshold is simpler and correct.
     ------------------------------------------------------------------ */
  var header = document.getElementById('site-header');
  if (header) {
    var NAV_SOLID_AFTER = 8; /* px */
    /* Toggled straight from the scroll handler, NOT coalesced through
       requestAnimationFrame. One classList.toggle is far cheaper than the RAF
       plumbing around it, and rAF does not fire in a throttled/background tab
       -- which left the nav stuck transparent. Cheap and unconditional beats
       clever and conditional here. */
    var syncNav = function () {
      header.classList.toggle('is-scrolled', window.scrollY > NAV_SOLID_AFTER);
    };
    window.addEventListener('scroll', syncNav, { passive: true });
    syncNav(); /* correct on load, when the browser restores a scroll position */
  }

  /* ------------------------------------------------------------------
     Scroll hint: fades out on first scroll.
     ------------------------------------------------------------------ */
  var scrollHint = document.getElementById('scroll-hint');
  if (scrollHint) {
    var hinted = false;
    window.addEventListener('scroll', function () {
      if (hinted) return;
      if (window.scrollY > 20) {
        hinted = true;
        scrollHint.classList.add('is-hidden');
      }
    }, { passive: true });
  }

  /* ------------------------------------------------------------------
     Smooth scroll for in-page anchor links (respects reduced motion).
     ------------------------------------------------------------------ */
  var anchorLinks = document.querySelectorAll('a[href^="#"]');
  anchorLinks.forEach(function (link) {
    link.addEventListener('click', function (e) {
      var hash = link.getAttribute('href');
      if (!hash || hash === '#') return;
      var target = document.querySelector(hash);
      if (!target) return;
      e.preventDefault();
      target.scrollIntoView({
        behavior: reduceMQ.matches ? 'auto' : 'smooth',
        block: 'start'
      });
      if (!target.hasAttribute('tabindex')) {
        target.setAttribute('tabindex', '-1');
      }
      target.focus({ preventScroll: true });
    });
  });

  /* ------------------------------------------------------------------
     Logo self-trace: stroke-dashoffset from measured length to 0.
     Full glyph = 158, simple (header) glyph = 242 user units.
     Trace once on load, re-trace on hover.
     ------------------------------------------------------------------ */
  function wireTrace(mark) {
    if (!mark) return;
    if (reduceMQ.matches) {
      mark.classList.add('mark-traced');
      return;
    }
    /* Trigger the transition on the next frame so the initial
       dashoffset (set in CSS) has painted first. */
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        mark.classList.add('mark-traced');
      });
    });

    mark.addEventListener('mouseenter', function () {
      mark.classList.remove('mark-traced');
      /* Force reflow so removing/re-adding the class actually restarts
         the transition instead of being coalesced. */
      void mark.getBoundingClientRect();
      requestAnimationFrame(function () {
        mark.classList.add('mark-traced');
      });
    });
  }

  wireTrace(document.getElementById('brand-mark-header'));
  var footerMark = document.querySelector('.site-footer .brand-mark.full');
  wireTrace(footerMark);
}());
