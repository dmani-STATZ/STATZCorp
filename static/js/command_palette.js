(function () {
  'use strict';

  var RECENT_KEY = 'statz_recent_pages_v1';
  var MAX_RECENT = 6;
  var DEBOUNCE_MS = 180;

  var CATEGORY_ICONS = {
    recent: 'bi-clock-history',
    pages: 'bi-compass',
    contracts: 'bi-file-earmark-text',
    idiqs: 'bi-files',
    suppliers: 'bi-building',
    nsns: 'bi-upc-scan',
    solicitations: 'bi-megaphone',
    action: 'bi-search',
  };

  function getRecentPages() {
    try {
      var raw = localStorage.getItem(RECENT_KEY);
      var parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function recordCurrentPage() {
    var path = window.location.pathname;
    if (!path || path === '/' || path.indexOf('/login') !== -1 || path.indexOf('/logout') !== -1 || path.indexOf('/core/search') === 0) {
      return;
    }
    var title = (document.title || '')
      .replace(/^STATZ Corporation\s*-\s*/i, '')
      .replace(/\s*-\s*[^-]+$/, '')
      .trim();
    if (!title || title === 'STATZ Corporation') {
      var h1 = document.querySelector('h1, h2');
      title = h1 ? h1.textContent.trim().slice(0, 60) : path;
    }
    var url = path + window.location.search;
    var items = getRecentPages().filter(function (item) {
      return item && item.url !== url;
    });
    items.unshift({ title: title, subtitle: path, url: url });
    try {
      localStorage.setItem(RECENT_KEY, JSON.stringify(items.slice(0, MAX_RECENT)));
    } catch (e) {
      // Ignore storage quota errors
    }
  }

  function getSidebarPages() {
    var links = document.querySelectorAll('#sidebar a.sidebar-link[href]');
    var pages = [];
    var seen = {};
    links.forEach(function (a) {
      var href = a.getAttribute('href');
      var label = (a.textContent || '').trim();
      if (!href || !label || seen[href]) return;
      seen[href] = true;
      var iconEl = a.querySelector('i.bi');
      var icon = 'bi-compass';
      if (iconEl) {
        iconEl.classList.forEach(function (cls) {
          if (cls.indexOf('bi-') === 0) icon = cls;
        });
      }
      pages.push({ title: label, subtitle: 'Go to page', url: href, icon: icon });
    });
    return pages;
  }

  var overlay, dialog, input, resultsEl, statusEl;
  var flatItems = [];
  var activeIndex = -1;
  var debounceTimer = null;
  var activeController = null;
  var isOpen = false;
  var lastFocused = null;

  function buildModal() {
    if (overlay) return;

    overlay = document.createElement('div');
    overlay.id = 'statz-cmdk-overlay';
    overlay.className = 'cmdk-overlay';
    overlay.setAttribute('aria-hidden', 'true');

    dialog = document.createElement('div');
    dialog.className = 'cmdk-dialog';
    dialog.setAttribute('role', 'dialog');
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-label', 'Quick search and navigation');

    var header = document.createElement('div');
    header.className = 'cmdk-header';

    var searchIcon = document.createElement('i');
    searchIcon.className = 'bi bi-search cmdk-search-icon';
    searchIcon.setAttribute('aria-hidden', 'true');

    input = document.createElement('input');
    input.type = 'text';
    input.className = 'cmdk-input';
    input.placeholder = 'Jump to a page, contract, IDIQ, supplier, NSN, or solicitation…';
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('spellcheck', 'false');
    input.setAttribute('aria-label', 'Search pages and records');

    var escBadge = document.createElement('kbd');
    escBadge.className = 'cmdk-kbd';
    escBadge.textContent = 'ESC';

    header.appendChild(searchIcon);
    header.appendChild(input);
    header.appendChild(escBadge);

    statusEl = document.createElement('div');
    statusEl.className = 'cmdk-status';
    statusEl.setAttribute('aria-live', 'polite');

    resultsEl = document.createElement('div');
    resultsEl.className = 'cmdk-results';
    resultsEl.setAttribute('role', 'listbox');

    var footer = document.createElement('div');
    footer.className = 'cmdk-footer';
    footer.innerHTML =
      '<span><kbd class="cmdk-kbd">↑</kbd><kbd class="cmdk-kbd">↓</kbd> navigate</span>' +
      '<span><kbd class="cmdk-kbd">↵</kbd> open</span>' +
      '<span><kbd class="cmdk-kbd">Esc</kbd> close</span>';

    dialog.appendChild(header);
    dialog.appendChild(statusEl);
    dialog.appendChild(resultsEl);
    dialog.appendChild(footer);
    overlay.appendChild(dialog);
    document.body.appendChild(overlay);

    overlay.addEventListener('click', function (e) {
      if (e.target === overlay) closePalette();
    });

    input.addEventListener('input', handleInput);
    input.addEventListener('keydown', handleKeydown);
  }

  function renderGroups(groups, emptyMessage) {
    resultsEl.textContent = '';
    flatItems = [];
    activeIndex = -1;

    if (!groups.length) {
      var empty = document.createElement('div');
      empty.className = 'cmdk-empty';
      empty.textContent = emptyMessage || 'No matches found.';
      resultsEl.appendChild(empty);
      return;
    }

    groups.forEach(function (group) {
      if (!group.items || !group.items.length) return;

      var labelEl = document.createElement('div');
      labelEl.className = 'cmdk-group-label';
      labelEl.textContent = group.label;
      resultsEl.appendChild(labelEl);

      group.items.forEach(function (item) {
        var idx = flatItems.length;
        var a = document.createElement('a');
        a.className = 'cmdk-item';
        a.href = item.url;
        a.setAttribute('role', 'option');
        a.setAttribute('data-index', String(idx));

        var icon = document.createElement('i');
        icon.className = 'bi ' + (item.icon || CATEGORY_ICONS[group.category] || 'bi-arrow-right') + ' cmdk-item-icon';
        icon.setAttribute('aria-hidden', 'true');

        var body = document.createElement('span');
        body.className = 'cmdk-item-body';

        var title = document.createElement('span');
        title.className = 'cmdk-item-title';
        title.textContent = item.title;
        body.appendChild(title);

        if (item.subtitle) {
          var sub = document.createElement('span');
          sub.className = 'cmdk-item-sub';
          sub.textContent = item.subtitle;
          body.appendChild(sub);
        }

        var arrow = document.createElement('i');
        arrow.className = 'bi bi-arrow-return-left cmdk-item-enter';
        arrow.setAttribute('aria-hidden', 'true');

        a.appendChild(icon);
        a.appendChild(body);
        a.appendChild(arrow);

        a.addEventListener('mouseenter', function () {
          setActiveIndex(idx);
        });

        resultsEl.appendChild(a);
        flatItems.push({ el: a, url: item.url });
      });
    });

    if (flatItems.length > 0) {
      setActiveIndex(0);
    }
  }

  function setActiveIndex(idx) {
    if (activeIndex >= 0 && flatItems[activeIndex]) {
      flatItems[activeIndex].el.classList.remove('is-active');
      flatItems[activeIndex].el.setAttribute('aria-selected', 'false');
    }
    activeIndex = idx;
    if (activeIndex >= 0 && flatItems[activeIndex]) {
      var el = flatItems[activeIndex].el;
      el.classList.add('is-active');
      el.setAttribute('aria-selected', 'true');
      el.scrollIntoView({ block: 'nearest' });
    }
  }

  function renderDefaultView() {
    statusEl.textContent = '';
    var groups = [];
    var recent = getRecentPages().filter(function (r) {
      return r.url !== window.location.pathname + window.location.search;
    });
    if (recent.length) {
      groups.push({ category: 'recent', label: 'Recent Pages', items: recent.slice(0, 5) });
    }
    var pages = getSidebarPages();
    if (pages.length) {
      groups.push({ category: 'pages', label: 'Jump to Page', items: pages.slice(0, 8) });
    }
    renderGroups(groups, 'Type to search contracts, suppliers, NSNs, or pages.');
  }

  function filterLocalPages(query) {
    var q = query.toLowerCase();
    return getSidebarPages().filter(function (p) {
      return p.title.toLowerCase().indexOf(q) !== -1;
    }).slice(0, 5);
  }

  function handleInput() {
    var query = (input.value || '').trim();
    if (debounceTimer) clearTimeout(debounceTimer);
    if (activeController) {
      activeController.abort();
      activeController = null;
    }

    if (!query) {
      renderDefaultView();
      return;
    }

    var localPages = filterLocalPages(query);
    if (query.length < 2 || !window.STATZ_QUICK_SEARCH_URL) {
      statusEl.textContent = '';
      var groups = [];
      if (localPages.length) {
        groups.push({ category: 'pages', label: 'Pages', items: localPages });
      }
      renderGroups(groups, 'Keep typing to search contracts, suppliers, NSNs…');
      return;
    }

    statusEl.textContent = 'Searching…';
    debounceTimer = setTimeout(function () {
      activeController = new AbortController();
      var url = window.STATZ_QUICK_SEARCH_URL + '?q=' + encodeURIComponent(query);
      fetch(url, {
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: activeController.signal,
      })
        .then(function (res) {
          if (!res.ok) throw new Error('Search failed');
          return res.json();
        })
        .then(function (data) {
          statusEl.textContent = '';
          var groups = [];
          if (localPages.length) {
            groups.push({ category: 'pages', label: 'Pages', items: localPages });
          }
          if (data && Array.isArray(data.groups)) {
            data.groups.forEach(function (g) {
              groups.push(g);
            });
          }
          var fullUrl = (data && data.full_search_url) ||
            (window.STATZ_GLOBAL_SEARCH_URL ? window.STATZ_GLOBAL_SEARCH_URL + '?q=' + encodeURIComponent(query) : '');
          if (fullUrl) {
            groups.push({
              category: 'action',
              label: 'Full Search',
              items: [
                {
                  title: 'See all results for "' + query + '"',
                  subtitle: 'Includes related contracts, CLINs, and nomenclature',
                  url: fullUrl,
                },
              ],
            });
          }
          renderGroups(groups, 'No matches for "' + query + '".');
        })
        .catch(function (err) {
          if (err && err.name === 'AbortError') return;
          statusEl.textContent = '';
          var fallback = [];
          if (localPages.length) {
            fallback.push({ category: 'pages', label: 'Pages', items: localPages });
          }
          renderGroups(fallback, 'Search unavailable right now.');
        });
    }, DEBOUNCE_MS);
  }

  function handleKeydown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      closePalette();
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (flatItems.length) {
        setActiveIndex((activeIndex + 1) % flatItems.length);
      }
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (flatItems.length) {
        setActiveIndex((activeIndex - 1 + flatItems.length) % flatItems.length);
      }
      return;
    }
    if (e.key === 'Enter') {
      if (activeIndex >= 0 && flatItems[activeIndex]) {
        e.preventDefault();
        window.location.href = flatItems[activeIndex].url;
      } else if (input.value.trim() && window.STATZ_GLOBAL_SEARCH_URL) {
        e.preventDefault();
        window.location.href = window.STATZ_GLOBAL_SEARCH_URL + '?q=' + encodeURIComponent(input.value.trim());
      }
    }
  }

  function openPalette() {
    buildModal();
    if (isOpen) {
      input.focus();
      input.select();
      return;
    }
    lastFocused = document.activeElement;
    isOpen = true;
    overlay.classList.add('is-open');
    overlay.setAttribute('aria-hidden', 'false');
    input.value = '';
    renderDefaultView();
    requestAnimationFrame(function () {
      input.focus();
    });
  }

  function closePalette() {
    if (!isOpen || !overlay) return;
    isOpen = false;
    overlay.classList.remove('is-open');
    overlay.setAttribute('aria-hidden', 'true');
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
    if (lastFocused && typeof lastFocused.focus === 'function') {
      lastFocused.focus();
    }
  }

  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      if (isOpen) {
        closePalette();
      } else {
        openPalette();
      }
    }
  });

  window.openCommandPalette = openPalette;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', recordCurrentPage);
  } else {
    recordCurrentPage();
  }
})();
