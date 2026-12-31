    // Rebuild display markup using a strict tag/attribute allowlist. API strings
    // never become executable DOM, event handlers, URLs, or arbitrary attributes.
    const displayTags = new Set('TABLE THEAD TBODY TR TH TD DIV SPAN P STRONG B EM SMALL BR BUTTON CODE SELECT OPTION SVG DEFS LINEARGRADIENT STOP G PATH LINE TEXT POLYLINE POLYGON RECT CIRCLE'.split(' '));
    const displayAttrs = new Set('id class value selected colspan rowspan title disabled data-exit-symbol data-run-id viewBox viewbox preserveAspectRatio preserveaspectratio x y x1 y1 x2 y2 cx cy r rx offset stop-color stop-opacity width height d points fill stroke stroke-width stroke-dasharray stroke-dashoffset stroke-linecap stroke-linejoin text-anchor dominant-baseline font-size opacity'.split(' '));
    Object.defineProperty(Element.prototype, 'safeContent', {
      set(markup) {
        const context = this.tagName.toLowerCase();
        const wrappers = {
          tbody: ['<table><tbody id="display-root">', '</tbody></table>'],
          thead: ['<table><thead id="display-root">', '</thead></table>'],
          tr: ['<table><tbody><tr id="display-root">', '</tr></tbody></table>'],
          table: ['<table id="display-root">', '</table>'],
          svg: ['<svg id="display-root">', '</svg>'],
        };
        const wrap = wrappers[context] || ['', ''];
        const parsed = new DOMParser().parseFromString(wrap[0] + String(markup) + wrap[1], 'text/html');
        const sourceRoot = wrappers[context] ? parsed.getElementById('display-root') : parsed.body;
        const copy = (source, parent, insideSvg = false) => {
          for (const child of source.childNodes) {
            if (child.nodeType === Node.TEXT_NODE) {
              parent.appendChild(document.createTextNode(child.textContent));
            } else if (child.nodeType === Node.ELEMENT_NODE && displayTags.has(child.tagName.toUpperCase())) {
              const svg = insideSvg || child.tagName.toUpperCase() === 'SVG';
              const node = svg ? document.createElementNS('http://www.w3.org/2000/svg', child.tagName.toLowerCase()) : document.createElement(child.tagName.toLowerCase());
              for (const attr of child.attributes) {
                const isSafeInternalUrl = attr.name === 'fill' && /^url\(#[\w-]+\)$/i.test(attr.value.trim());
                if (displayAttrs.has(attr.name) && (isSafeInternalUrl || !/url\s*\(|javascript:/i.test(attr.value))) node.setAttribute(attr.name, attr.value);
              }
              for (const property of child.style) {
                const value = child.style.getPropertyValue(property);
                if (/^(color|background|background-color|font-size|font-weight|font-family|text-align|margin|margin-top|margin-bottom|padding|padding-top|padding-bottom|border|border-color|border-radius|border-bottom|width|height|min-width|display|grid-template-columns|gap|cursor|opacity|line-height)$/.test(property) && !/url\s*\(|expression|javascript:|@/i.test(value)) node.style.setProperty(property, value);
              }
              copy(child, node, svg);
              parent.appendChild(node);
            }
          }
        };
        const fragment = document.createDocumentFragment();
        copy(sourceRoot, fragment, this.namespaceURI === 'http://www.w3.org/2000/svg');
        this.replaceChildren(fragment);
      }
    });
    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }
    document.addEventListener('click', event => {
      const exit = event.target.closest('[data-exit-symbol]');
      if (exit) exitPositionAsap(exit.dataset.exitSymbol);
      const run = event.target.closest('[data-run-id]');
      if (run) renderBtTrades(Number(run.dataset.runId));
    });


    function setElText(id, text) {
      const el = document.getElementById(id);
      if (el) {
        el.classList.remove('skeleton');
        const prev = el.textContent;
        el.textContent = text;
        if (id && (id.startsWith('kpi-') || id.startsWith('etf-') || id.startsWith('ana-'))) {
          flashValueChange(el, prev, String(text));
        }
      }
    }

    function setElHtml(id, html) {
      const el = document.getElementById(id);
      if (el) {
        el.classList.remove('skeleton');
        el.safeContent = html;
      }
    }

    function setElStyle(id, prop, val) {
      const el = document.getElementById(id);
      if (el && el.style) el.style[prop] = val;
    }


    function getApiBaseUrl() {
      const winBase = (typeof window.__ALPHATRADE_API_BASE__ === 'string' && /^https?:\/\//i.test(window.__ALPHATRADE_API_BASE__.trim()))
        ? window.__ALPHATRADE_API_BASE__.trim()
        : '';
      const storedRaw = (localStorage.getItem('ALPHATRADE_API_BASE_URL') || '').trim();
      let storedBase = '';
      if (storedRaw) {
        if (/^https?:\/\//i.test(storedRaw)) {
          storedBase = storedRaw;
        } else {
          // Self-heal corrupted/non-URL values (e.g. API key pasted into URL field)
          localStorage.removeItem('ALPHATRADE_API_BASE_URL');
        }
      }
      const isLocalHost = typeof window !== 'undefined' && /^(127\.0\.0\.1|localhost)$/i.test(window.location.hostname || '');
      const fallback = isLocalHost ? '' : 'https://alphatrade-ai-0zyl.onrender.com';
      const raw = winBase || storedBase || fallback;
      return raw.replace(/\/+$/, '');
    }

    function showToast(message, type = 'ok') {
      const container = document.getElementById('toast-container');
      if (!container) return;
      const el = document.createElement('div');
      el.className = `toast-item ${type}`;
      el.textContent = message;
      container.appendChild(el);
      setTimeout(() => {
        if (el.parentNode) el.parentNode.removeChild(el);
      }, 4200);
    }

    function apiUrl(endpoint) {
      if (!endpoint) return getApiBaseUrl();
      if (/^https?:\/\//i.test(endpoint)) return endpoint;
      const base = getApiBaseUrl();
      return base ? `${base}${endpoint.startsWith('/') ? '' : '/'}${endpoint}` : endpoint;
    }

    // Client-side API Key Management
    function getStoredApiKey() {
      return sessionStorage.getItem('ALPHATRADE_API_KEY') || localStorage.getItem('ALPHATRADE_API_KEY') || '';
    }

    function updateAuthBadge(locked) {
      const badge = document.getElementById('badge-auth');
      if (!badge) return;
      if (locked) {
        badge.className = 'badge paper';
        badge.textContent = '🔒 SIGN IN / REGISTER';
      } else {
        badge.className = 'badge live';
        badge.textContent = '🔓 AUTHENTICATED';
      }
    }


    function getStoredJwt() {
      return '';
    }

    window._authFormMode = 'login';
    window._sessionAuthed = false;


    function _getApiHeaders() {
      const headers = { 'X-Requested-With': 'AlphaTrade' };
      const key = getStoredApiKey();
      if (key) {
        headers['X-API-Key'] = key;
      }
      return headers;
    }

    function markRefreshCycleFailed() {
      if (window._activeRefreshCycle) window._activeRefreshCycle.failed = true;
    }

    async function fetchJson(endpoint, timeoutMs = 15000) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const resp = await fetch(apiUrl(endpoint), {
          headers: _getApiHeaders(),
          credentials: 'include',
          signal: controller.signal,
        });
        if (resp.status === 401) {
          markRefreshCycleFailed();
          window._sessionAuthed = false;
          sessionStorage.removeItem('ALPHATRADE_JWT');
          applyUserRoleConstraints(null);
          updateAuthBadge(true);
          setElText('sync-status', 'Sign in to load portfolio & orders');
          clearSkeletons();
          return null;
        }
        if (!resp.ok) {
          markRefreshCycleFailed();
          return null;
        }
        if (getStoredApiKey() || window._sessionAuthed) updateAuthBadge(false);
        return await resp.json();
      } catch (e) {
        markRefreshCycleFailed();
        console.warn('Fetch failed for', endpoint, e);
        return null;
      } finally {
        clearTimeout(timer);
      }
    }

    async function postJson(endpoint, body, timeoutMs = 15000) {
      const controller = new AbortController();
      const timerId = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const resp = await fetch(apiUrl(endpoint), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ..._getApiHeaders() },
          credentials: 'include',
          body: body !== undefined ? JSON.stringify(body) : undefined,
          signal: controller.signal,
        });
        if (resp.status === 401) {
          window._sessionAuthed = false;
          sessionStorage.removeItem('ALPHATRADE_JWT');
          applyUserRoleConstraints(null);
          updateAuthBadge(true);
          setElText('sync-status', 'Sign in to load portfolio & orders');
          clearSkeletons();
          throw new Error('Authentication required (401)');
        }
        if (getStoredApiKey() || window._sessionAuthed) updateAuthBadge(false);
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
        }
        return data;
      } finally {
        clearTimeout(timerId);
      }
    }


    function _isAccountModalOpen() {
      const modal = document.getElementById('account-modal');
      return Boolean(modal && modal.style.display === 'flex');
    }

    function _hasAuthCredentials() {
      return Boolean(window._sessionAuthed || window._currentUser || getStoredApiKey());
    }


    function _requireAuthOrPrompt(event) {
      if (_hasAuthCredentials()) return true;
      if (event) {
        showToast('Sign in required to run this action.', 'warn');
        openAccountModal('auth');
      }
      return false;
    }

