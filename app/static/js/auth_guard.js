/* auth_guard.js — Sesión máxima de 2 horas, inyección automática de X-CSRF-Token
   y protección contra caché/botón Atrás tras logout.
   Si la sesión vence (o el servidor responde 401), lleva al login y, tras iniciar sesión,
   regresa a la misma pantalla (ruta + parámetros + #hash). Avisa 5 minutos antes. */
(function () {
  if (window.__authGuard) return;
  window.__authGuard = true;

  var _csrfToken = '';
  var _csrfReadyResolve = null;
  var _csrfReady = new Promise(function (resolve) { _csrfReadyResolve = resolve; });

  function getMetaCsrf() {
    try {
      var el = document.querySelector('meta[name="csrf-token"]');
      return el ? (el.getAttribute('content') || '') : '';
    } catch (e) {
      return '';
    }
  }

  _csrfToken = getMetaCsrf();
  if (_csrfToken && _csrfReadyResolve) {
    _csrfReadyResolve(_csrfToken);
    _csrfReadyResolve = null;
  }

  window.getCsrfToken = function () { return _csrfToken; };

  function irALogin() {
    if (location.pathname === '/login') return;
    try { document.documentElement.style.visibility = 'hidden'; } catch (e) {}
    var next = location.pathname + location.search + location.hash;
    location.replace((next === '/' || next === '/gerencia') ? '/login' : '/login?next=' + encodeURIComponent(next));
  }

  var _fetch = window.fetch.bind(window);
  var _inFlightMutations = new Map();
  var _lastClickedBtn = null;
  var _lastClickedTs = 0;

  document.addEventListener('click', function (ev) {
    try {
      var btn = ev.target && ev.target.closest ? ev.target.closest('button, input[type="submit"]') : null;
      if (btn && !btn.disabled) {
        _lastClickedBtn = btn;
        _lastClickedTs = Date.now();
      }
    } catch (e) {}
  }, true);

  document.addEventListener('submit', function (ev) {
    try {
      var form = ev.target;
      if (!form || !form.querySelector) return;
      var btn = ev.submitter || form.querySelector('button[type="submit"], input[type="submit"]');
      if (btn && !btn.disabled) {
        _lastClickedBtn = btn;
        _lastClickedTs = Date.now();
      }
    } catch (e) {}
  }, true);

  function _lockBtn(btn) {
    // Si el botón ya fue deshabilitado por el propio handler del formulario (p. ej. guardarCorteProduccion),
    // no lo tocamos para evitar la condición de carrera donde _unlockBtn lo dejaba disabled=true para siempre.
    if (!btn || btn.disabled || btn.dataset.agyLocked === '1') return null;
    btn.dataset.agyLocked = '1';
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    btn.style.opacity = '0.6';
    btn.style.pointerEvents = 'none';
    return btn;
  }

  function _unlockBtn(btn) {
    if (!btn || btn.dataset.agyLocked !== '1') return;
    setTimeout(function () {
      try {
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        btn.style.opacity = '';
        btn.style.pointerEvents = '';
        delete btn.dataset.agyLocked;
      } catch (e) {}
    }, 350);
  }

  function _mutationKey(input, method) {
    var rawUrl = (typeof input === 'string') ? input : (input && input.url ? input.url : '');
    var cleanUrl = rawUrl.split('?')[0];
    return method + ' ' + cleanUrl;
  }

  function _injectCsrfAndFetch(input, init, token) {
    var nextInit = init ? Object.assign({}, init) : {};
    var method = (nextInit.method || (input && typeof input === 'object' && input.method) || 'GET').toUpperCase();
    var isMutation = method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS';
    if (token && isMutation) {
      var headers = new Headers(nextInit.headers || (input && typeof input === 'object' ? input.headers : undefined) || {});
      if (!headers.has('X-CSRF-Token')) {
        headers.set('X-CSRF-Token', token);
      }
      nextInit.headers = headers;
    }

    if (!isMutation) {
      return _fetch(input, nextInit).then(function (r) {
        if (r && r.status === 401) irALogin();
        return r;
      });
    }

    var key = _mutationKey(input, method);
    if (_inFlightMutations.has(key)) {
      return Promise.resolve(new Response(
        JSON.stringify({ success: false, ok: false, duplicado: true, error: 'Solicitud ya en proceso. Espera un momento.' }),
        { status: 429, headers: { 'Content-Type': 'application/json' } }
      ));
    }

    var lockedBtn = null;
    if (_lastClickedBtn && (Date.now() - _lastClickedTs) < 1500) {
      lockedBtn = _lockBtn(_lastClickedBtn);
      _lastClickedBtn = null;
    }

    _inFlightMutations.set(key, true);
    return _fetch(input, nextInit).then(function (r) {
      if (r && r.status === 401) irALogin();
      return r;
    }).finally(function () {
      _inFlightMutations.delete(key);
      _unlockBtn(lockedBtn);
    });
  }

  window.fetch = function (input, init) {
    var method = ((init && init.method) || (input && typeof input === 'object' && input.method) || 'GET').toUpperCase();
    var isMutation = method !== 'GET' && method !== 'HEAD' && method !== 'OPTIONS';
    if (isMutation && !_csrfToken) {
      return _csrfReady.then(function (tok) {
        return _injectCsrfAndFetch(input, init, tok);
      });
    }
    return _injectCsrfAndFetch(input, init, _csrfToken);
  };

  function avisar(min) {
    var d = document.createElement('div');
    d.setAttribute('role', 'alert');
    d.style.cssText = 'position:fixed;bottom:16px;right:16px;z-index:2147483647;background:#B45309;color:#fff;' +
      'padding:10px 14px;border-radius:8px;font:600 13px system-ui,sans-serif;box-shadow:0 4px 14px rgba(0,0,0,.3)';
    d.textContent = 'Su sesión vence en ' + min + ' min. Al vencer deberá iniciar sesión y volverá a esta misma pantalla.';
    document.body.appendChild(d);
    setTimeout(function () { d.remove(); }, 20000);
  }

  function verificarSesion(desdeCache) {
    _fetch('/api/auth/me', { cache: 'no-store', credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.authenticated) {
          if (_csrfReadyResolve) { _csrfReadyResolve(''); _csrfReadyResolve = null; }
          irALogin();
          return;
        }
        if (d.csrf_token) {
          _csrfToken = d.csrf_token;
          if (_csrfReadyResolve) { _csrfReadyResolve(_csrfToken); _csrfReadyResolve = null; }
        }
        if (desdeCache) return;
        var ms = d.expira_en_s * 1000;
        setTimeout(irALogin, ms + 500);
        if (ms > 300000) setTimeout(function () { avisar(5); }, ms - 300000);
      })
      .catch(function () {
        if (_csrfReadyResolve) { _csrfReadyResolve(''); _csrfReadyResolve = null; }
      });
  }

  verificarSesion(false);

  // Evita ver datos anteriores al usar el botón "Atrás" tras cerrar sesión (bfcache)
  window.addEventListener('pageshow', function (e) {
    if (e.persisted) verificarSesion(true);
  });
})();
