/* Phase 11 Part C — independent website Guides & Product Information behavior only. */
/* No imports, no application state, no network requests, no storage, no download action. */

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
    var input = document.querySelector('[data-doc-search]');
    var results = document.querySelector('[data-doc-results]');
    var clear = document.querySelector('[data-doc-clear]');
    var status = document.getElementById('site-doc-search-status');
    var articles = Array.prototype.slice.call(document.querySelectorAll('[data-doc-entry]'));
    var navLinks = Array.prototype.slice.call(document.querySelectorAll('[data-doc-nav-link]'));

    if (input && results && clear && status && articles.length) {
      var docs = articles.map(function (article, index) {
        return {
          article: article,
          navLink: navLinks[index] || null,
          id: article.id,
          title: article.getAttribute('data-doc-title') || article.querySelector('h3').textContent.trim(),
          summary: article.getAttribute('data-doc-summary') || '',
          haystack: (
            article.getAttribute('data-doc-title') + ' ' +
            article.getAttribute('data-doc-summary') + ' ' +
            article.getAttribute('data-doc-keywords') + ' ' +
            article.textContent
          ).toLowerCase()
        };
      });

      function setActive(hash) {
        navLinks.forEach(function (link) {
          if (link.getAttribute('href') === hash) {
            link.classList.add('is-active');
          } else {
            link.classList.remove('is-active');
          }
        });
      }

      function focusArticle(article) {
        try {
          article.focus({ preventScroll: true });
        } catch (error) {
          article.focus();
        }
      }

      function renderResult(doc) {
        var link = document.createElement('a');
        link.href = '#' + doc.id;
        link.textContent = doc.title;
        var detail = document.createElement('small');
        detail.textContent = doc.summary;
        link.appendChild(detail);
        link.addEventListener('click', function () {
          focusArticle(doc.article);
          setActive(link.getAttribute('href'));
        });
        return link;
      }

      function showAll() {
        docs.forEach(function (doc) {
          doc.article.hidden = false;
          if (doc.navLink) doc.navLink.hidden = false;
        });
        results.textContent = '';
        results.hidden = true;
        clear.hidden = true;
        status.textContent = docs.length + ' topics available.';
      }

      function updateSearch() {
        var query = input.value.trim();
        var terms = query.toLowerCase().split(/\s+/).filter(Boolean);

        if (!terms.length) {
          showAll();
          return;
        }

        var matches = docs.filter(function (doc) {
          return terms.every(function (term) {
            return doc.haystack.indexOf(term) !== -1;
          });
        });

        docs.forEach(function (doc) {
          var visible = matches.indexOf(doc) !== -1;
          doc.article.hidden = !visible;
          if (doc.navLink) doc.navLink.hidden = !visible;
        });

        results.textContent = '';
        results.hidden = false;
        if (matches.length) {
          matches.forEach(function (doc) {
            results.appendChild(renderResult(doc));
          });
          status.textContent = matches.length + (matches.length === 1 ? ' topic matches ' : ' topics match ') + query + '.';
        } else {
          var empty = document.createElement('p');
          empty.className = 'site-doc-empty';
          empty.textContent = 'No topics match that search. Clear it to see all documentation.';
          results.appendChild(empty);
          status.textContent = 'No topics match ' + query + '.';
        }
        clear.hidden = false;
      }

      input.addEventListener('input', updateSearch);
      input.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && input.value) {
          input.value = '';
          updateSearch();
        }
      });
      clear.addEventListener('click', function () {
        input.value = '';
        updateSearch();
        input.focus();
      });
      navLinks.forEach(function (link) {
        link.addEventListener('click', function () {
          setActive(link.getAttribute('href'));
        });
      });
      window.addEventListener('hashchange', function () {
        setActive(window.location.hash);
      });
      setActive(window.location.hash);
    }
  });
}());
