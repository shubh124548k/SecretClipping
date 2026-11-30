/* SecretClipping — World interaction layer.
   Additive, dependency-free, no network, no storage. Builds original spatial
   decorations and keeps animation alive only while its section is visible. */

(function () {
  'use strict';

  var root = document.documentElement;
  if (root.classList.contains('site-world')) return;
  root.classList.add('site-world');

  function ready(callback) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', callback, { once: true });
    } else {
      callback();
    }
  }

  function add(host, className, count) {
    if (!host || host.querySelector('.' + className)) return [];
    var made = [];
    var total = count || 1;
    for (var i = 0; i < total; i += 1) {
      var node = document.createElement('i');
      node.className = className;
      node.setAttribute('aria-hidden', 'true');
      host.appendChild(node);
      made.push(node);
    }
    return made;
  }

  function addBox(host, className) {
    if (!host || host.querySelector('.' + className)) return null;
    var node = document.createElement('span');
    node.className = className;
    node.setAttribute('aria-hidden', 'true');
    host.appendChild(node);
    return node;
  }

  ready(function () {
    var motionQuery = window.matchMedia ? window.matchMedia('(prefers-reduced-motion: reduce)') : null;
    var fineQuery = window.matchMedia ? window.matchMedia('(pointer: fine)') : null;
    var reduce = !!(motionQuery && motionQuery.matches);
    var fine = !!(fineQuery && fineQuery.matches);

    function applyPreference() {
      reduce = !!(motionQuery && motionQuery.matches);
      root.classList.toggle('site-world-reduced', reduce);
      if (reduce) {
        document.querySelectorAll('[data-world-paused]').forEach(function (node) {
          node.removeAttribute('data-world-paused');
        });
        document.querySelectorAll('[style*="--world-rx"]').forEach(function (node) {
          node.style.removeProperty('--world-rx');
          node.style.removeProperty('--world-ry');
        });
      }
    }
    applyPreference();

    if (motionQuery) {
      if (motionQuery.addEventListener) motionQuery.addEventListener('change', applyPreference);
      else if (motionQuery.addListener) motionQuery.addListener(applyPreference);
    }

    /* Hero: editorial signature line makes the contrast type visible. */
    var heroCopy = document.querySelector('.site-hero__copy');
    if (heroCopy && !heroCopy.querySelector('.site-world-editorial')) {
      var signature = document.createElement('p');
      signature.className = 'site-world-editorial';
      signature.textContent = 'Every long story has a frame worth keeping.';
      var lede = heroCopy.querySelector('.site-hero__lede');
      if (lede && lede.parentNode) lede.parentNode.insertBefore(signature, lede.nextSibling);
      else heroCopy.appendChild(signature);
    }

    /* Hero: original refractive field inside the existing workflow stage. */
    var stage = document.querySelector('.site-stage');
    if (stage) {
      var field = addBox(stage, 'site-world-field');
      if (field) add(field, 'site-world-field__facet', 5);
    }

    /* Features: one luminous optical accent per capability. */
    var features = Array.prototype.slice.call(document.querySelectorAll('.site-feature, .site-category'));
    features.forEach(function (card) {
      addBox(card, 'site-world-feature-glow');
    });

    /* Showcase: a travelling evidence rail below the simulation. */
    var sim = document.querySelector('.site-sim');
    if (sim) addBox(sim, 'site-world-sim-rail');

    /* Documentation: a slow reflective sweep over the guide panel. */
    var docs = document.querySelector('.site-docs');
    if (docs) addBox(docs, 'site-world-doc-light');

    /* About / download / footer: section-specific ambient geometry. */
    var about = document.querySelector('.site-about');
    if (about) addBox(about, 'site-world-about-orbit');
    var download = document.querySelector('.site-download');
    if (download) addBox(download, 'site-world-download-crystal');
    var footer = document.querySelector('.site-footer');
    if (footer) addBox(footer, 'site-world-footer-light');

    /* Pause decorative motion off-screen without touching existing behavior. */
    var sections = Array.prototype.slice.call(document.querySelectorAll('section, .site-footer'));
    if (!reduce && 'IntersectionObserver' in window) {
      var observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            entry.target.removeAttribute('data-world-paused');
          } else {
            entry.target.setAttribute('data-world-paused', 'true');
          }
        });
      }, { rootMargin: '140px 0px 140px 0px', threshold: 0 });
      sections.forEach(function (section) { observer.observe(section); });
    }

    /* Subtle spatial tilt. Small amplitude, rAF-throttled, pointer only. */
    if (!reduce && fine && stage) {
      var ticking = false;
      var targetX = 0;
      var targetY = 0;
      function paintTilt() {
        stage.style.setProperty('--world-rx', targetY.toFixed(2) + 'deg');
        stage.style.setProperty('--world-ry', targetX.toFixed(2) + 'deg');
        ticking = false;
      }
      function queueTilt() {
        if (ticking) return;
        ticking = true;
        window.requestAnimationFrame(paintTilt);
      }
      stage.addEventListener('pointermove', function (event) {
        if (reduce) return;
        var box = stage.getBoundingClientRect();
        targetX = ((event.clientX - box.left) / box.width - .5) * 7;
        targetY = -((event.clientY - box.top) / box.height - .5) * 5;
        queueTilt();
      }, { passive: true });
      stage.addEventListener('pointerleave', function () {
        targetX = 0;
        targetY = 0;
        queueTilt();
      }, { passive: true });

      /* Card tilt uses the same pointer data but stays inside hover only. */
      features.forEach(function (card) {
        var cardTicking = false;
        var cx = 0;
        var cy = 0;
        function paintCard() {
          card.style.setProperty('--world-tilt-x', cy.toFixed(2) + 'deg');
          card.style.setProperty('--world-tilt-y', cx.toFixed(2) + 'deg');
          cardTicking = false;
        }
        function queueCard() {
          if (cardTicking) return;
          cardTicking = true;
          window.requestAnimationFrame(paintCard);
        }
        card.addEventListener('pointermove', function (event) {
          if (reduce) return;
          var box = card.getBoundingClientRect();
          cx = ((event.clientX - box.left) / box.width - .5) * 5;
          cy = -((event.clientY - box.top) / box.height - .5) * 4;
          queueCard();
        }, { passive: true });
        card.addEventListener('pointerleave', function () {
          cx = 0;
          cy = 0;
          queueCard();
        }, { passive: true });
      });
    }
  });
})();
