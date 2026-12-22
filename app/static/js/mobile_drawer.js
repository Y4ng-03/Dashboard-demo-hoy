/* ═══════════════════════════════════════════════════════════════════════
   SHARED MOBILE NAVIGATION DRAWER CONTROLLER
   Implements modern-web-guidance: navigation-drawer (<dialog> + scroll-snap
   + IntersectionObserver + animation-timeline & scroll-initial-target fallbacks)
   ═══════════════════════════════════════════════════════════════════════ */
(function () {
  function initMobileDrawer() {
    const drawer = document.getElementById('drawer');
    const openBtn = document.getElementById('drawer-open');
    if (!drawer || !openBtn) return;

    const scroller = drawer.querySelector('.Drawer-scroller');
    const sheet = drawer.querySelector('.Drawer-sheet');
    const closeBtn = drawer.querySelector('#drawer-close');
    if (!scroller || !sheet) return;

    async function openDrawer() {
      if (drawer.open) return;
      drawer.showModal();

      if (!CSS.supports('scroll-initial-target', 'nearest')) {
        scroller.scrollTo({ left: scroller.offsetWidth, behavior: 'instant' });
        await new Promise((r) =>
          requestAnimationFrame(() => requestAnimationFrame(r))
        );
      }

      scroller.scrollTo({ left: 0, behavior: 'auto' });
    }

    function closeDrawer() {
      if (!drawer.open) return;
      scroller.scrollTo({ left: scroller.offsetWidth, behavior: 'auto' });
    }

    function onDrawerOpened() {
      openBtn.setAttribute('aria-expanded', 'true');
    }

    function onDrawerClosed() {
      if (drawer.open) {
        drawer.close();
      }
      openBtn.setAttribute('aria-expanded', 'false');
    }

    const visibleThreshold = Math.max(0.001, 1 / Math.max(window.innerWidth || 360, 320));
    const observer = new IntersectionObserver(
      (entries) => {
        const entry = entries.at(-1);
        if (!entry) return;
        if (entry.intersectionRatio < visibleThreshold) onDrawerClosed();
        if (entry.intersectionRatio >= 0.98) onDrawerOpened();
      },
      { root: drawer, threshold: [visibleThreshold, 0.98, 1] }
    );
    observer.observe(sheet);

    if (!CSS.supports('animation-timeline: scroll()')) {
      scroller.addEventListener('scroll', () => {
        const w = sheet.offsetWidth || 1;
        const ratio = Math.max(0, Math.min(1, 1 - scroller.scrollLeft / w));
        drawer.style.setProperty('--drawer-backdrop', String(ratio));
      }, { passive: true });
    }

    openBtn.addEventListener('click', openDrawer);
    if (closeBtn) closeBtn.addEventListener('click', closeDrawer);

    drawer.addEventListener('click', (event) => {
      if (!sheet.contains(event.target)) closeDrawer();
    });

    drawer.addEventListener('cancel', (event) => {
      if (event.cancelable) {
        event.preventDefault();
        closeDrawer();
      }
    });

    // Expose globally so drawer action buttons can close cleanly before opening modals
    window.openMobileDrawer = openDrawer;
    window.closeMobileDrawer = closeDrawer;
  }

  function initResponsiveTables() {
    const wrappers = document.querySelectorAll('.table-responsive');
    wrappers.forEach((wrap) => {
      const table = wrap.querySelector('table.operational-table');
      if (!table) return;
      wrap.classList.add('mwg-table-wrapper', 'mwg-stack-cards');
      if (!wrap.hasAttribute('tabindex')) wrap.setAttribute('tabindex', '0');
      if (!wrap.hasAttribute('role')) wrap.setAttribute('role', 'region');

      const syncLabels = () => {
        const headers = Array.from(table.querySelectorAll('thead th')).map((th) =>
          (th.textContent || '').replace(/\s+/g, ' ').trim()
        );
        table.querySelectorAll('tbody tr').forEach((tr) => {
          const cells = tr.querySelectorAll('td');
          cells.forEach((td, idx) => {
            if (td.hasAttribute('colspan')) return;
            if (!td.getAttribute('data-label') && headers[idx]) {
              td.setAttribute('data-label', headers[idx]);
            }
          });
        });
      };

      syncLabels();
      const tbody = table.querySelector('tbody');
      if (tbody) {
        const mo = new MutationObserver(syncLabels);
        mo.observe(tbody, { childList: true, subtree: false });
      }
    });
  }

  function boot() {
    initMobileDrawer();
    initResponsiveTables();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
