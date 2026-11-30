/* SecretClipping — Atelier interaction layer.
   Independent presentation behavior only: no imports, no network, no app state. */

(function () {
  'use strict';

  var root = document.documentElement;
  root.classList.add('site-atelier');

  function ready(callback) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', callback, { once: true });
    } else {
      callback();
    }
  }

  ready(function () {
    var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var finePointer = window.matchMedia && window.matchMedia('(pointer: fine)').matches;

    var progress = document.createElement('div');
    progress.className = 'site-atelier-progress';
    progress.setAttribute('aria-hidden', 'true');
    document.body.appendChild(progress);

    var scrollTicking = false;
    function paintProgress() {
      var max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
      var ratio = Math.max(0, Math.min(1, window.scrollY / max));
      progress.style.transform = 'scaleX(' + ratio.toFixed(4) + ')';
      scrollTicking = false;
    }
    function queueProgress() {
      if (scrollTicking) return;
      scrollTicking = true;
      window.requestAnimationFrame(paintProgress);
    }
    window.addEventListener('scroll', queueProgress, { passive: true });
    window.addEventListener('resize', queueProgress, { passive: true });
    paintProgress();

    var hero = document.querySelector('.site-hero');
    var visual = document.querySelector('.site-hero__visual');
    if (!reduceMotion && finePointer && hero && visual) {
      var pointerTicking = false;
      var pointerX = 0;
      var pointerY = 0;
      function paintPointer() {
        visual.style.transform = 'translate3d(' + pointerX.toFixed(2) + 'px,' + pointerY.toFixed(2) + 'px,0)';
        pointerTicking = false;
      }
      hero.addEventListener('pointermove', function (event) {
        var box = hero.getBoundingClientRect();
        pointerX = ((event.clientX - box.left) / box.width - 0.5) * 9;
        pointerY = ((event.clientY - box.top) / box.height - 0.5) * 6;
        if (pointerTicking) return;
        pointerTicking = true;
        window.requestAnimationFrame(paintPointer);
      }, { passive: true });
      hero.addEventListener('pointerleave', function () {
        pointerX = 0;
        pointerY = 0;
        if (pointerTicking) return;
        pointerTicking = true;
        window.requestAnimationFrame(paintPointer);
      }, { passive: true });
    }

    var navLinks = Array.prototype.slice.call(document.querySelectorAll('[data-site-nav] a[href^="#"]'));
    var targets = navLinks.map(function (link) {
      return document.getElementById(link.getAttribute('href').slice(1));
    }).filter(Boolean);
    if (targets.length && 'IntersectionObserver' in window) {
      var observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          navLinks.forEach(function (link) {
            var active = link.getAttribute('href') === '#' + entry.target.id;
            if (active) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
          });
        });
      }, { rootMargin: '-38% 0px -56% 0px', threshold: 0 });
      targets.forEach(function (target) { observer.observe(target); });
    }

    var animatedSections = Array.prototype.slice.call(document.querySelectorAll('.site-story, .site-features, .site-showcase, .site-workflow, .site-getting-started, .site-docs, .site-about, .site-faq, .site-download'));
    if (!reduceMotion && 'IntersectionObserver' in window && animatedSections.length) {
      var motionObserver = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          entry.target.dataset.atelierInView = entry.isIntersecting ? 'true' : 'false';
          var state = entry.isIntersecting ? 'running' : 'paused';
          Array.prototype.forEach.call(entry.target.querySelectorAll('*'), function (node) {
            if (node.style && node.style.animationName) node.style.animationPlayState = state;
          });
        });
      }, { rootMargin: '120px 0px 120px 0px', threshold: 0 });
      animatedSections.forEach(function (section) { motionObserver.observe(section); });
    }

    document.body.setAttribute('data-atelier-ready', 'true');
  });
})();
