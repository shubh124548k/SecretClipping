/* Phase 11 Part A — independent public website behavior only. */
/* No imports, no application state, no network requests, no download action. */

(function () {
  'use strict';

  var root = document.documentElement;
  root.classList.add('site-js');

  function ready(callback) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', callback, { once: true });
    } else {
      callback();
    }
  }

  ready(function () {
    var header = document.querySelector('[data-site-header]');
    var toggle = document.querySelector('[data-nav-toggle]');
    var nav = document.querySelector('[data-site-nav]');
    var navLinks = nav ? Array.prototype.slice.call(nav.querySelectorAll('a[href^="#"]')) : [];
    var reveals = Array.prototype.slice.call(document.querySelectorAll('[data-reveal]'));
    var ticking = false;

    function setOpen(open) {
      if (!header || !toggle || !nav) return;
      nav.dataset.open = open ? 'true' : 'false';
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      toggle.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation');
      header.classList.toggle('is-open', open);
    }

    function setCurrent(hash) {
      var target = hash || '#top';
      navLinks.forEach(function (link) {
        var linkHash = link.getAttribute('href');
        if (linkHash === target) {
          link.setAttribute('aria-current', 'page');
        } else {
          link.removeAttribute('aria-current');
        }
      });
    }

    function updateScrollState() {
      ticking = false;
      if (header) header.classList.toggle('is-scrolled', window.scrollY > 18);
    }

    if (toggle) {
      toggle.addEventListener('click', function () {
        var open = toggle.getAttribute('aria-expanded') !== 'true';
        setOpen(open);
      });
    }

    navLinks.forEach(function (link) {
      link.addEventListener('click', function () {
        setOpen(false);
        setCurrent(link.getAttribute('href'));
      });
    });

    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape') return;
      if (toggle && toggle.getAttribute('aria-expanded') === 'true') {
        setOpen(false);
        toggle.focus();
      }
    });

    document.addEventListener('click', function (event) {
      if (!header || !nav || !toggle) return;
      if (toggle.getAttribute('aria-expanded') !== 'true') return;
      if (header.contains(event.target)) return;
      setOpen(false);
    });

    window.addEventListener('hashchange', function () {
      setOpen(false);
      setCurrent(window.location.hash);
    });

    window.addEventListener('resize', function () {
      if (window.innerWidth > 860) setOpen(false);
    });

    window.addEventListener('scroll', function () {
      if (ticking) return;
      ticking = true;
      window.requestAnimationFrame(updateScrollState);
    }, { passive: true });

    updateScrollState();
    setCurrent(window.location.hash);

    if ('IntersectionObserver' in window) {
      var observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (!entry.isIntersecting) return;
          entry.target.classList.add('is-visible');
          observer.unobserve(entry.target);
        });
      }, { threshold: 0.12, rootMargin: '0px 0px -8% 0px' });

      reveals.forEach(function (element) {
        observer.observe(element);
      });
    } else {
      reveals.forEach(function (element) {
        element.classList.add('is-visible');
      });
    }
  });
}());
