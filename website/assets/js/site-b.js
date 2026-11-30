/* Phase 11 Part B — independent website Features & Showcase behavior only. */
/* No imports, no application state, no network requests, no download action. */

(function () {
  'use strict';

  function ready(callback) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', callback, { once: true });
    } else {
      callback();
    }
  }

  ready(function () {
    var compare = document.querySelector('[data-compare]');
    if (compare) {
      var frame = compare.querySelector('.site-compare__frame');
      var input = compare.querySelector('.site-compare__range');
      if (frame && input) {
        function updateCompare() {
          var value = Math.max(0, Math.min(100, Number(input.value) || 0));
          frame.style.setProperty('--compare', value + '%');
          input.setAttribute(
            'aria-valuetext',
            value + ' percent illustrated before, ' + (100 - value) + ' percent illustrated after'
          );
        }
        input.addEventListener('input', updateCompare);
        input.addEventListener('change', updateCompare);
        updateCompare();
      }
    }

    var video = document.querySelector('[data-site-video]');
    var fallback = document.querySelector('[data-video-fallback]');
    if (video && fallback) {
      function showFallback() {
        fallback.hidden = false;
        video.classList.add('is-unavailable');
      }
      video.addEventListener('error', showFallback);
      var source = video.querySelector('source');
      if (source) source.addEventListener('error', showFallback);
    }
  });
}());
