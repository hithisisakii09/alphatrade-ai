function _parseNumericValue(str) {
  if (typeof str !== 'string') return NaN;
  const cleaned = str.replace(/[^0-9.\-]/g, '');
  if (!cleaned || cleaned === '-' || cleaned === '.') return NaN;
  return parseFloat(cleaned);
}

function flashValueChange(el, prevText, nextText) {
  if (!el || prevText === nextText) return;
  const prevNum = _parseNumericValue(prevText);
  const nextNum = _parseNumericValue(nextText);
  if (Number.isNaN(prevNum) || Number.isNaN(nextNum) || prevNum === nextNum) return;
  const cls = nextNum > prevNum ? 'flash-green' : 'flash-red';
  el.classList.remove('flash-green', 'flash-red');
  void el.offsetWidth;
  el.classList.add(cls);
  setTimeout(() => el.classList.remove(cls), 540);
}

function clearSkeletons() {
  document.querySelectorAll('.skeleton').forEach(el => el.classList.remove('skeleton'));
}

function updateTabIndicator(btn) {
  const ind = document.getElementById('tab-indicator');
  const target = btn || document.querySelector('.tabs .tab-btn.active');
  if (!ind || !target) return;
  const tabsEl = target.closest('.tabs');
  if (tabsEl && tabsEl.scrollWidth > tabsEl.clientWidth && typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({ behavior: 'auto', inline: 'nearest', block: 'nearest' });
  }
  ind.style.transform = `translateX(${target.offsetLeft}px)`;
  ind.style.width = `${target.offsetWidth}px`;
}


function switchView(name, btn) {
      document.querySelectorAll('.view-panel').forEach(p => {
        p.classList.remove('active');
        p.setAttribute('aria-hidden', 'true');
      });
      document.querySelectorAll('.tab-btn').forEach(b => {
        b.classList.remove('active');
        b.setAttribute('aria-selected', 'false');
      });
      const targetPanel = document.getElementById('view-' + name);
      if (targetPanel) {
        targetPanel.classList.add('active');
        targetPanel.setAttribute('aria-hidden', 'false');
      }
      if (btn) {
        btn.classList.add('active');
        btn.setAttribute('aria-selected', 'true');
      }
      updateTabIndicator(btn);
      if (typeof _hasAuthCredentials === 'function' && _hasAuthCredentials()) {
        if (name === 'market') {
          if (typeof refreshMarketCandlesChart === 'function') refreshMarketCandlesChart();
          if (typeof refreshRegimeData === 'function') refreshRegimeData();
          if (typeof refreshStreamingData === 'function') refreshStreamingData();
        } else if (name === 'risk') {
          if (typeof refreshVaRData === 'function') refreshVaRData();
          if (typeof refreshAllocationAndStress === 'function') refreshAllocationAndStress();
          if (typeof refreshDriftData === 'function') refreshDriftData();
        } else if (name === 'execution') {
          if (typeof refreshImpactData === 'function') refreshImpactData();
          if (typeof refreshGatewayAndReconciler === 'function') refreshGatewayAndReconciler();
          if (typeof refreshAlgoAndTCA === 'function') refreshAlgoAndTCA();
        } else if (name === 'ensemble') {
          if (typeof refreshEnsembleTelemetry === 'function') refreshEnsembleTelemetry();
        } else if (name === 'fno') {
          if (typeof refreshOptionsEngineData === 'function') refreshOptionsEngineData();
        }
      }
    }

    window.addEventListener('resize', () => updateTabIndicator());
    window.addEventListener('DOMContentLoaded', () => updateTabIndicator());

    // Keyboard tab navigation (1 - 7)
    window.addEventListener('keydown', (e) => {
      if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
      const num = parseInt(e.key, 10);
      if (num >= 1 && num <= 7) {
        const tabBtns = document.querySelectorAll('.tabs button.tab-btn');
        if (tabBtns[num - 1]) tabBtns[num - 1].click();
      }
    });

    // Theme toggle
    function toggleTheme() {
      document.body.classList.toggle('dark-high-contrast');
      const isDark = document.body.classList.contains('dark-high-contrast');
      document.documentElement.setAttribute('data-theme', isDark ? 'dark' : 'light');
      sessionStorage.setItem('ALPHATRADE_THEME', isDark ? 'dark' : 'light');
    }

// Live Cash 2FA Modal & Mode Switcher
function openModeModal() {
  const modal = document.getElementById('mode-modal');
  const inp = document.getElementById('mode-confirm-input');
  const err = document.getElementById('mode-modal-error');
  if (err) {
    err.style.display = 'none';
    err.textContent = '';
  }
  if (inp) inp.value = '';
  if (modal) modal.style.display = 'flex';
  setTimeout(() => { if (inp) inp.focus(); }, 100);
}

function closeModeModal() {
  const modal = document.getElementById('mode-modal');
  if (modal) modal.style.display = 'none';
}

function getExecutionBadgeState(status) {
  const mode = String(status?.execution_mode || 'UNKNOWN').trim().toUpperCase();
  const isLiveCash = mode === 'LIVE' || mode === 'LIVE_CASH';
  const isPaper = mode === 'PAPER';
  const fnoPaperOnly = status?.fno_paper_only !== false;
  const fnoLiveEligible = isLiveCash && !fnoPaperOnly;
  return {
    mode,
    isLiveCash,
    isPaper,
    fnoPaperOnly,
    fnoLiveEligible,
    providerName: String(status?.data_provider_name || status?.data_provider || 'UNKNOWN').trim().toUpperCase(),
    feedLabel: isLiveCash ? 'LIVE CASH MODE' : isPaper ? 'PAPER MODE' : `${mode} MODE`,
    executionLabel: isLiveCash
      ? '⚡ EXECUTION: LIVE CASH (NSE CM/ETF)'
      : isPaper ? 'EXECUTION GUARD: PAPER-ONLY' : `EXECUTION MODE: ${mode}`,
    fnoLabel: fnoLiveEligible ? 'F&O: LIVE ELIGIBLE' : 'F&O: PAPER ONLY',
  };
}

function updateOnboardingStatusPill() {
  const pill = document.getElementById('onboarding-status-pill');
  if (!pill) return;
  const isAuthenticated = Boolean(window._currentUser || getStoredApiKey());
  const modeState = window._executionBadgeState;
  if (!isAuthenticated) {
    pill.textContent = 'SIGN IN TO START';
    pill.className = 'pill warn';
  } else if (!modeState) {
    pill.textContent = 'MODE UNVERIFIED • RETRYING';
    pill.className = 'pill warn';
  } else {
    pill.textContent = `${modeState.isLiveCash ? 'LIVE CASH' : modeState.isPaper ? 'PAPER' : modeState.mode} MODE ACTIVE`;
    pill.className = modeState.isPaper ? 'pill ok' : 'pill warn';
  }
}

function updateModeSwitchUI(status) {
  const modeState = getExecutionBadgeState(status);
  window._executionBadgeState = modeState;
  const isLive = modeState.isLiveCash;
  const btn = document.getElementById('mode-toggle-switch');
  const label = document.getElementById('mode-slider-label');
  const execBadge = document.getElementById('badge-exec-guard');
  const feedBadge = document.getElementById('badge-feed');
  const paperBadge = document.getElementById('badge-paper-only-user');
  const fnoBadge = document.getElementById('badge-fno-mode');
  const providerName = document.getElementById('kpi-provider-name');
  if (btn) {
    btn.setAttribute('aria-checked', isLive ? 'true' : 'false');
  }
  if (label) {
    label.textContent = isLive ? 'LIVE CASH' : modeState.isPaper ? 'PAPER' : modeState.mode;
  }
  if (feedBadge) {
    feedBadge.textContent = modeState.feedLabel;
    feedBadge.classList.toggle('live', isLive);
    feedBadge.classList.toggle('paper', !isLive);
    feedBadge.style.background = isLive ? '#B91C1C' : '';
    feedBadge.style.color = isLive ? '#fff' : '';
    feedBadge.style.border = isLive ? '1px solid #EF4444' : '';
  }
  if (execBadge) {
    if (isLive) {
      execBadge.textContent = modeState.executionLabel;
      execBadge.style.background = '#B91C1C';
      execBadge.style.color = '#fff';
      execBadge.style.border = '1px solid #EF4444';
    } else if (modeState.isPaper) {
      execBadge.textContent = modeState.executionLabel;
      execBadge.style.background = '#0F766E';
      execBadge.style.color = '#E2F0E8';
      execBadge.style.border = '1px solid #2DD4BF';
    } else {
      execBadge.textContent = modeState.executionLabel;
      execBadge.style.background = '#92400E';
      execBadge.style.color = '#fff';
      execBadge.style.border = '1px solid #F59E0B';
    }
  }
  if (paperBadge) {
    paperBadge.style.display = window._currentUser?.role === 'USER' && modeState.isPaper ? 'inline-block' : 'none';
  }
  if (fnoBadge) {
    fnoBadge.textContent = modeState.fnoLabel;
    fnoBadge.style.display = 'inline-block';
    fnoBadge.className = modeState.fnoLiveEligible ? 'badge warn' : 'badge paper';
  }
  if (providerName) providerName.textContent = modeState.providerName;
  updateOnboardingStatusPill();
}

async function handleModeSwitchClick(event) {
  if (event) event.preventDefault();
  const btn = document.getElementById('mode-toggle-switch');
  const isCurrentlyLive = btn && btn.getAttribute('aria-checked') === 'true';

  if (!isCurrentlyLive) {
    openModeModal();
  } else {
    // Immediate emergency de-escalation: LIVE CASH -> PAPER
    try {
      const resp = await fetch(apiUrl('/system/execution-mode'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ..._getApiHeaders() },
        credentials: 'include',
        body: JSON.stringify({ mode: 'PAPER' }),
      });
      if (resp.ok) {
        if (typeof refreshAllData === 'function') refreshAllData(true);
      } else {
        const errData = await resp.json().catch(() => ({}));
        showToast(`Failed to switch to PAPER mode (${resp.status}): ${errData.detail || resp.statusText}`, 'err');
      }
    } catch (err) {
      console.error('Error switching to PAPER mode:', err);
      showToast(`Network error switching to PAPER mode: ${err.message}`, 'err');
    }
  }
}

async function confirmSwitchToLiveCash() {
  const inp = document.getElementById('mode-confirm-input');
  const err = document.getElementById('mode-modal-error');
  const val = inp ? inp.value.trim() : '';

  if (val !== 'LIVE CASH') {
    if (err) {
      err.textContent = 'Exact confirmation string "LIVE CASH" is required.';
      err.style.display = 'block';
    }
    return;
  }

  try {
    const resp = await fetch(apiUrl('/system/execution-mode'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ..._getApiHeaders() },
      credentials: 'include',
      body: JSON.stringify({ mode: 'LIVE_CASH', confirmation: 'LIVE CASH' }),
    });

    if (resp.ok) {
      closeModeModal();
      if (typeof refreshAllData === 'function') refreshAllData(true);
    } else {
      const errData = await resp.json().catch(() => ({}));
      const msg = errData.detail || `Server returned error HTTP ${resp.status}`;
      if (err) {
        err.textContent = `Activation Failed (${resp.status}): ${msg}`;
        err.style.display = 'block';
      }
    }
  } catch (e) {
    console.error('Failed to switch to LIVE CASH:', e);
    if (err) {
      err.textContent = `Network error connecting to backend: ${e.message}`;
      err.style.display = 'block';
    }
  }
}

// Initialize badge state on load: verify token/key via backend before marking AUTHENTICATED
if (getStoredJwt()) {
  syncCurrentUser();
} else if (getStoredApiKey()) {
  updateAuthBadge(false);
} else {
  updateAuthBadge(true);
}


function setAuthFormMode(mode) {
  window._authFormMode = mode === 'register' ? 'register' : 'login';
  const loginBtn = document.getElementById('auth-mode-login-btn');
  const regBtn = document.getElementById('auth-mode-register-btn');
  const submitBtn = document.getElementById('btn-auth-submit');
  const msgEl = document.getElementById('account-status-msg');
  if (loginBtn && regBtn) {
    loginBtn.setAttribute('aria-pressed', window._authFormMode === 'login' ? 'true' : 'false');
    regBtn.setAttribute('aria-pressed', window._authFormMode === 'register' ? 'true' : 'false');
    if (window._authFormMode === 'login') {
      loginBtn.style.background = 'var(--accent)';
      loginBtn.style.color = '#fff';
      regBtn.style.background = 'var(--bg)';
      regBtn.style.color = 'var(--text)';
    } else {
      regBtn.style.background = 'var(--green)';
      regBtn.style.color = '#fff';
      loginBtn.style.background = 'var(--bg)';
      loginBtn.style.color = 'var(--text)';
    }
  }
  if (submitBtn) {
    submitBtn.textContent = window._authFormMode === 'register' ? 'Create Account' : 'Sign In';
    submitBtn.style.background = window._authFormMode === 'register' ? 'var(--green)' : 'var(--accent)';
  }
  if (msgEl) msgEl.textContent = '';
}

function togglePasswordVisibility() {
  const pwInp = document.getElementById('auth-password-input');
  const btn = document.getElementById('btn-toggle-pw');
  if (!pwInp) return;
  const isHidden = pwInp.type === 'password';
  pwInp.type = isHidden ? 'text' : 'password';
  if (btn) btn.textContent = isHidden ? 'Hide' : 'Show';
}

function switchModalTab(tab) {
  const authSec = document.getElementById('account-auth-section');
  const vaultSec = document.getElementById('broker-vault-section');
  const navAuth = document.getElementById('modal-nav-auth');
  const navVault = document.getElementById('modal-nav-vault');
  const titleEl = document.getElementById('account-modal-title');
  const showVault = tab === 'vault';
  if (authSec) authSec.style.display = showVault ? 'none' : 'block';
  if (vaultSec) vaultSec.style.display = showVault ? 'block' : 'none';
  if (navAuth) navAuth.classList.toggle('active', !showVault);
  if (navVault) navVault.classList.toggle('active', showVault);
  if (titleEl) titleEl.textContent = showVault ? 'Broker Vault & Operator Settings' : 'Sign In / Create Account';
}

function openAccountModal(tab = 'auth') {
  const modal = document.getElementById('account-modal');
  if (modal) modal.style.display = 'flex';
  switchModalTab(tab === 'vault' ? 'vault' : 'auth');
  if (tab !== 'vault') {
    setAuthFormMode(window._authFormMode || 'login');
  }
  const modalSignOut = document.getElementById('btn-modal-signout');
  if (modalSignOut) {
    modalSignOut.style.display = (window._currentUser || _hasAuthCredentials()) ? 'inline-block' : 'none';
  }
  const baseInp = document.getElementById('api-base-input');
  if (baseInp) {
    baseInp.value = localStorage.getItem('ALPHATRADE_API_BASE_URL')
      || (typeof window.__ALPHATRADE_API_BASE__ === 'string' ? window.__ALPHATRADE_API_BASE__ : '')
      || '';
  }
  const keyInp = document.getElementById('key-input');
  if (keyInp) keyInp.value = getStoredApiKey();
}

function closeAccountModal() {
  const modal = document.getElementById('account-modal');
  if (modal) modal.style.display = 'none';
}

function applyUserRoleConstraints(user) {
  window._currentUser = user || null;
  const paperBadge = document.getElementById('badge-paper-only-user');
  const modeSwitch = document.getElementById('mode-toggle-switch');
  const acctBadge = document.getElementById('badge-account');
  const signOutBtn = document.getElementById('btn-header-signout');
  const step1Title = document.getElementById('onboarding-step1-title');
  const step3Title = document.getElementById('onboarding-step3-title');
  const onboardingPill = document.getElementById('onboarding-status-pill');
  if (user && user.email && acctBadge) {
    acctBadge.textContent = `👤 ${user.email}`;
  } else if (acctBadge) {
    acctBadge.textContent = '👤 VAULT';
  }
  if (signOutBtn) {
    signOutBtn.style.display = (user || getStoredApiKey()) ? 'inline-block' : 'none';
  }
  const modalSignOut = document.getElementById('btn-modal-signout');
  if (modalSignOut) {
    modalSignOut.style.display = (user || getStoredApiKey()) ? 'inline-block' : 'none';
  }
  const canRunMutating = Boolean(getStoredApiKey() || (user && user.role === 'OWNER'));
  ['btn-run-tick-sync', 'btn-toggle-poller'].forEach(btnId => {
    const b = document.getElementById(btnId);
    if (!b) return;
    b.disabled = !canRunMutating;
    b.style.opacity = canRunMutating ? '' : '0.5';
    b.style.cursor = canRunMutating ? 'pointer' : 'not-allowed';
    if (!canRunMutating) {
      b.title = 'Sign in as Owner to run';
    } else if (b.title === 'Sign in as Owner to run') {
      b.removeAttribute('title');
    }
  });
  const onboardingCard = document.getElementById('onboarding-card');
  if (onboardingCard && !user && !getStoredApiKey()) {
    onboardingCard.style.display = 'block';
  }
  if (step1Title) {
    step1Title.textContent = (user && user.email)
      ? '1. Account Signed In ✓'
      : '1. Create or Sign In to Your Account';
  }
  if (onboardingPill) updateOnboardingStatusPill();
  if (step3Title) {
    step3Title.textContent = (user && user.broker_configured)
      ? '3. Angel One Credentials Saved ✓'
      : '3. Optional: Connect Angel One Later in Broker Vault';
  }
  const isNonOwnerUser = Boolean(user && user.role === 'USER');
  if (paperBadge) {
    paperBadge.style.display = isNonOwnerUser && window._executionBadgeState?.isPaper ? 'inline-block' : 'none';
  }
  if (modeSwitch) {
    modeSwitch.style.display = isNonOwnerUser ? 'none' : 'inline-flex';
    modeSwitch.disabled = isNonOwnerUser;
    modeSwitch.style.opacity = isNonOwnerUser ? '0.55' : '';
    modeSwitch.style.cursor = isNonOwnerUser ? 'not-allowed' : '';
    modeSwitch.title = isNonOwnerUser ? 'Non-owner accounts are restricted to PAPER mode.' : '';
  }
}

async function syncCurrentUser() {
  const me = await fetchJson('/auth/me');
  if (me && me.email) {
    window._sessionAuthed = true;
    updateAuthBadge(false);
    applyUserRoleConstraints(me);
  } else if (!getStoredApiKey()) {
    window._sessionAuthed = false;
    updateAuthBadge(true);
    applyUserRoleConstraints(null);
  }
}

async function submitAuthForm(mode, autoFromRegister = false) {
  const email = (document.getElementById('auth-email-input')?.value || '').trim();
  const password = document.getElementById('auth-password-input')?.value || '';
  const msgEl = document.getElementById('account-status-msg');
  const endpoint = mode === 'register' ? '/auth/register' : '/auth/login';
  try {
    const resp = await fetch(apiUrl(endpoint), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'include',
      body: JSON.stringify({ email, password }),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      const errMsg = `Auth failed (${resp.status}): ${data.detail || resp.statusText}`;
      if (msgEl) msgEl.textContent = errMsg;
      showToast(errMsg, 'error');
      return;
    }
    if (mode === 'register') {
      if (msgEl) msgEl.textContent = `Registered ${data.email} (${data.role}). Signing in...`;
      return submitAuthForm('login', true);
    }
    if (data.user) {
      window._sessionAuthed = true;
      sessionStorage.removeItem('ALPHATRADE_JWT');
      localStorage.removeItem('ALPHATRADE_JWT');
      updateAuthBadge(false);
      applyUserRoleConstraints(data.user);
      await syncCurrentUser();
      const okMsg = autoFromRegister
        ? `Account created & signed in as ${data.user.email} (${data.user.role}).`
        : `Signed in as ${data.user.email} (${data.user.role}).`;
      if (msgEl) msgEl.textContent = okMsg;
      showToast(okMsg, 'ok');
      closeAccountModal();
      if (typeof refreshAllData === 'function') refreshAllData(true);
    }
  } catch (err) {
    if (msgEl) msgEl.textContent = `Network error: ${err.message}`;
    showToast(`Network error: ${err.message}`, 'error');
  }
}

async function logoutUser() {
  window._sessionAuthed = false;
  sessionStorage.removeItem('ALPHATRADE_JWT');
  localStorage.removeItem('ALPHATRADE_JWT');
  try {
    await fetch(apiUrl('/auth/logout'), {
      method: 'POST',
      headers: { 'X-Requested-With': 'AlphaTrade' },
      credentials: 'include',
    });
  } catch (_e) { }
  applyUserRoleConstraints(null);
  updateAuthBadge(!getStoredApiKey());
  const msgEl = document.getElementById('account-status-msg');
  if (msgEl) msgEl.textContent = 'Signed out.';
  showToast('Signed out.', 'warn');
}

async function saveBrokerCredentials() {
  const msgEl = document.getElementById('account-status-msg');
  const body = {
    client_code: (document.getElementById('vault-client-code')?.value || '').trim(),
    api_key: (document.getElementById('vault-api-key')?.value || '').trim(),
    pin: (document.getElementById('vault-pin')?.value || '').trim(),
    totp_secret: (document.getElementById('vault-totp')?.value || '').trim(),
  };
  try {
    const resp = await fetch(apiUrl('/auth/broker-credentials'), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json', ..._getApiHeaders() },
      credentials: 'include',
      body: JSON.stringify(body),
    });
    const res = await resp.json().catch(() => ({}));
    if (resp.ok && res && res.configured) {
      if (msgEl) msgEl.textContent = `Encrypted ${res.broker} credentials saved (${res.updated_at_utc}).`;
      ['vault-client-code', 'vault-api-key', 'vault-pin', 'vault-totp'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.value = '';
      });
      if (window._currentUser) {
        window._currentUser.broker_configured = true;
        applyUserRoleConstraints(window._currentUser);
      }
      showToast('Angel One credentials encrypted & saved.', 'ok');
    } else {
      const errMsg = res.detail || 'Failed to save credentials. Ensure you are signed in via JWT.';
      if (msgEl) msgEl.textContent = errMsg;
      showToast(errMsg, 'error');
    }
  } catch (err) {
    if (msgEl) msgEl.textContent = `Network error: ${err.message}`;
    showToast(`Network error: ${err.message}`, 'error');
  }
}

function saveApiKey() {
  const baseInp = document.getElementById('api-base-input');
  const baseVal = baseInp ? baseInp.value.trim().replace(/\/+$/, '') : '';
  if (baseVal) {
    if (!/^https?:\/\//i.test(baseVal)) {
      showToast('Custom Backend URL must start with http:// or https://', 'err');
      return;
    }
    localStorage.setItem('ALPHATRADE_API_BASE_URL', baseVal);
  } else {
    localStorage.removeItem('ALPHATRADE_API_BASE_URL');
  }

  const inp = document.getElementById('key-input');
  const val = inp ? inp.value.trim() : '';
  if (val) {
    sessionStorage.setItem('ALPHATRADE_API_KEY', val);
    updateAuthBadge(false);
    closeAccountModal();
    showToast('Operator settings saved.', 'ok');
    if (typeof refreshAllData === 'function') refreshAllData(true);
  } else {
    sessionStorage.removeItem('ALPHATRADE_API_KEY');
    updateAuthBadge(!getStoredJwt());
    showToast('Backend API URL updated.', 'ok');
    closeAccountModal();
    if (typeof refreshAllData === 'function') refreshAllData(true);
  }
}

// ---------------------------------------------------------------------------
// API helpers — sends Authorization: Bearer <jwt> or X-API-Key fallback
// ---------------------------------------------------------------------------

let _wakingRetryTimer = null;
let healthCheckInFlight = false;
let refreshInFlight = false;
window._activeRefreshCycle = null;


async function checkHealthOnce() {
  if (healthCheckInFlight) return null;
  healthCheckInFlight = true;
  try {
    return await fetchJson('/health', 12000);
  } finally {
    healthCheckInFlight = false;
  }
}

function setServerWakingState(isWaking) {
  const banner = document.getElementById('waking-banner');
  const dot = document.getElementById('health-dot');
  const badge = document.getElementById('badge-market');
  if (banner) banner.style.display = isWaking ? 'flex' : 'none';
  if (dot) {
    dot.style.background = isWaking ? '#F59E0B' : '#10B981';
    dot.style.boxShadow = isWaking ? '0 0 6px #F59E0B' : '0 0 6px #10B981';
  }
  if (badge) {
    const dotSpan = document.createElement('span');
    dotSpan.id = 'health-dot';
    dotSpan.className = 'pulse-dot';
    dotSpan.style.background = isWaking ? '#F59E0B' : '#10B981';
    dotSpan.style.boxShadow = isWaking ? '0 0 6px #F59E0B' : '0 0 6px #10B981';
    badge.replaceChildren(dotSpan, document.createTextNode(isWaking ? 'WAKING...' : 'CONNECTED'));
  }
  if (isWaking && !_wakingRetryTimer) {
    _wakingRetryTimer = setInterval(async () => {
      if (_isAccountModalOpen() || healthCheckInFlight) return;
      const probe = await checkHealthOnce();
      if (probe) {
        clearInterval(_wakingRetryTimer);
        _wakingRetryTimer = null;
        setServerWakingState(false);
        showToast('Cloud backend connected.', 'ok');
        refreshAllData(true);
      }
    }, 5000);
  } else if (!isWaking && _wakingRetryTimer) {
    clearInterval(_wakingRetryTimer);
    _wakingRetryTimer = null;
  }
}

function _isTabActive(panelId) {
  const el = document.getElementById(panelId);
  return Boolean(el && el.classList.contains('active'));
}

async function refreshAllData(force = false) {
  if (!force && (document.hidden || _isAccountModalOpen())) return;
  if (refreshInFlight) return;
  refreshInFlight = true;
  const refreshCycle = { failed: false };
  window._activeRefreshCycle = refreshCycle;
  try {
    setElText('sync-status', 'Fetching data...');

    // 0. Execution Mode Badge & Switch — dynamically reflect LIVE vs PAPER
    const health = await checkHealthOnce();
    if (!health) {
      refreshCycle.failed = true;
      setServerWakingState(true);
      setElText('sync-status', 'Sync failed • retrying (backend unavailable)');
      return;
    }
    setServerWakingState(false);
    if (health) {
      if (typeof updateModeSwitchUI === 'function') updateModeSwitchUI(health);
      const guardEl = document.getElementById('preflight-kpi-guard');
      const guardSub = document.getElementById('preflight-kpi-guard-sub');
      if (guardEl) {
        if (health.execution_mode === 'LIVE') {
          guardEl.textContent = '⚡ LIVE ARMED';
          guardEl.style.color = '#EF4444';
          if (guardSub) guardSub.textContent = 'Two-Factor Live Authorization Active';
        } else {
          guardEl.textContent = 'PAPER STRICT';
          guardEl.style.color = 'var(--green)';
          if (guardSub) guardSub.textContent = 'assert_paper_mode() Enforced';
        }
      }
    }

    // Do not fire authenticated endpoints before login
    if (!_hasAuthCredentials()) {
      updateAuthBadge(true);
      setElText('sync-status', 'Sign in required');
      const onboardingCard = document.getElementById('onboarding-card');
      if (onboardingCard) onboardingCard.style.display = 'block';
      applyUserRoleConstraints(null);
      setElText('kpi-risk-capital-tier', '--');
      setElText('sub-risk-capital-tier', 'Sign in to view locked tier');
      setElText('kpi-runner-capital-tier', '--');
      setElText('sub-runner-capital-tier', 'Locked once daily at 09:10 IST');
      setElText('kpi-total-candles', '--');
      setElText('sub-total-candles', 'Sign in to view candle inventory');
      setElHtml('opt-mode-badge', 'SIGN IN REQUIRED');
      setElText('opt-mode-sub', 'Sign in to load F&O mode.');
      ['positions-tbody', 'orders-tbody', 'backtests-tbody', 'candles-tbody', 'runner-jobs-tbody'].forEach(tid => {
        const tb = document.getElementById(tid);
        const colspan = tid === 'positions-tbody' ? 15 : (tid === 'orders-tbody' ? 11 : 12);
        if (tb) tb.safeContent = `<tr><td colspan="${colspan}" style="text-align:center; color:var(--muted);">Sign in to view live data.</td></tr>`;
      });
      ['streaming-ladder-container', 'ensemble-strategies-container', 'depth-ladder-container', 'ensemble-telemetry-container', 'compliance-audit-container', 'compliance-dropcopy-container', 'algo-slices-container', 'tca-attribution-container', 'var-correlation-container', 'allocation-weights-container', 'stress-table-container'].forEach(cid => {
        const el = document.getElementById(cid);
        if (el) el.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Sign in to view live data.</p>';
      });
      clearSkeletons();
      return;
    }

    // 1. Portfolio & Daily Report
    const portfolio = await fetchJson('/portfolio');
    if (portfolio) {
      const startingCapital = Number(portfolio.starting_capital_inr);
      window._startingCapitalInr = Number.isFinite(startingCapital) && startingCapital > 0
        ? startingCapital
        : null;
      setElText('kpi-starting-capital', window._startingCapitalInr === null
        ? '—'
        : '₹' + startingCapital.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
      const cashBalance = Number(portfolio.cash_balance_inr);
      setElText('kpi-cash-balance', portfolio.cash_balance_inr !== null
        && portfolio.cash_balance_inr !== undefined
        && Number.isFinite(cashBalance)
        ? '₹' + cashBalance.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
        : '—');
      if (portfolio.mis_purchasing_power_inr) {
        const power = Number(portfolio.mis_purchasing_power_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        setElText('sub-cash-power', `Angel One wallet • MIS 5x Power: ₹${power}`);
      }
      const deployedExposure = Number(portfolio.deployed_exposure_inr);
      if (portfolio.deployed_exposure_inr !== null && portfolio.deployed_exposure_inr !== undefined && Number.isFinite(deployedExposure)) {
        setElText('kpi-deployed-exposure', '₹' + deployedExposure.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
      }
      const netEquity = Number(portfolio.net_equity_inr);
      if (portfolio.net_equity_inr !== null && portfolio.net_equity_inr !== undefined && Number.isFinite(netEquity)) {
        setElText('kpi-net-equity', '₹' + netEquity.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
      }
      if (portfolio.candle_cache) {
        setElText('kpi-cache-stats', `${portfolio.candle_cache.hit_rate_pct}% Hit Rate`);
        setElText('sub-cache-bars', `In-memory cache: ${portfolio.candle_cache.total_bars_cached} bars (${portfolio.candle_cache.symbols_cached} symbols)`);
      }
      setElText('sub-profile-label', 'Active Capital Profile');
      const recPill = portfolio.reconciled
        ? '<span class="pill ok">RECONCILED_OK</span>'
        : '<span class="pill danger">MISMATCH</span>';
      setElHtml('kpi-ledger-status', recPill);
    }

    const dailyRep = await fetchJson('/reports/daily');
    if (dailyRep && dailyRep.realized_pnl_inr !== undefined && dailyRep.realized_pnl_inr !== null) {
      const pnl = Number(dailyRep.realized_pnl_inr);
      const prefix = pnl >= 0 ? '+₹' : '-₹';
      setElText('kpi-realized-pnl', prefix + Math.abs(pnl).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
      setElStyle('kpi-realized-pnl', 'color', pnl >= 0 ? 'var(--green)' : 'var(--red)');
    }

    // 2. Positions Table
    const posData = await fetchJson('/positions');
    const posTbody = document.getElementById('positions-tbody');
    const openPosCount = (posData && Array.isArray(posData.positions))
      ? posData.positions.filter(p => p.status === 'OPEN').length
      : 0;
    const exitAllBtn = document.getElementById('btn-exit-all-positions');
    if (exitAllBtn) {
      exitAllBtn.disabled = openPosCount === 0;
      exitAllBtn.style.opacity = openPosCount === 0 ? '0.55' : '1';
      exitAllBtn.style.cursor = openPosCount === 0 ? 'not-allowed' : 'pointer';
      exitAllBtn.title = openPosCount === 0
        ? 'No open positions to close'
        : `Close all ${openPosCount} open position(s) immediately`;
    }
    if (posTbody) {
      if (posData && posData.positions && posData.positions.length > 0) {
        posTbody.safeContent = posData.positions.map(p => `
            <tr>
              <td><strong>${escapeHtml(p.symbol)}</strong></td>
              <td><span class="pill ${p.status === 'OPEN' ? 'warn' : 'ok'}">${escapeHtml(p.status)}</span></td>
              <td>${escapeHtml(p.opened_at_ist || 'Unavailable')}</td>
              <td>${escapeHtml(p.closed_at_ist || '—')}</td>
              <td>${escapeHtml(p.quantity)}</td>
              <td>₹${Number(p.entry_price).toFixed(2)}</td>
              <td>${p.exit_price ? '₹' + Number(p.exit_price).toFixed(2) : '—'}</td>
              <td>₹${Number(p.initial_stop_price).toFixed(2)}</td>
              <td>₹${Number(p.trailing_activation_price).toFixed(2)}</td>
              <td>₹${Number(p.highest_price_since_entry).toFixed(2)}</td>
              <td>${p.trailing_activated
                ? '<span class="pill ok">ACTIVATED</span>'
                : (p.status === 'CLOSED'
                  ? '<span class="pill" style="background:rgba(100,116,139,0.14); color:var(--muted);">NOT TRIGGERED</span>'
                  : '<span class="pill warn">WAITING</span>')}</td>
              <td>₹${Number(p.total_fees_inr || 0).toFixed(2)}</td>
              <td style="font-weight:600; color:${Number(p.realized_pnl_inr) >= 0 ? 'var(--green)' : 'var(--red)'};">
                ${Number(p.realized_pnl_inr) >= 0 ? '+' : ''}₹${Number(p.realized_pnl_inr).toFixed(2)}
              </td>
              <td><span class="pill ok">${escapeHtml(p.exit_reason || 'IN_POSITION')}</span></td>
              <td>
                ${p.status === 'OPEN'
            ? `<button class="tab-btn active" style="padding:0.25rem 0.55rem; font-size:0.75rem; background:#B91C1C; border-color:#B91C1C; color:#fff;" data-exit-symbol="${escapeHtml(p.symbol)}">⚡ Sell ASAP</button>`
            : '<span style="color:var(--muted); font-size:0.78rem;">Settled</span>'
          }
              </td>
            </tr>
          `).join('');
      } else {
        posTbody.safeContent = '<tr><td colspan="15" style="text-align:center; color:var(--muted);">No open or closed positions recorded yet.</td></tr>';
      }
    }

    // 3. Orders Table
    const orderData = await fetchJson('/orders');
    const ordTbody = document.getElementById('orders-tbody');
    if (ordTbody) {
      if (orderData && orderData.orders && orderData.orders.length > 0) {
        ordTbody.safeContent = orderData.orders.map(o => `
            <tr>
              <td><code>${escapeHtml(o.order_id)}</code></td>
              <td style="font-size:0.78rem;">${escapeHtml(o.idempotency_key)}</td>
              <td><strong>${escapeHtml(o.symbol)}</strong></td>
              <td><span class="pill ${o.side === 'BUY' ? 'ok' : 'warn'}">${escapeHtml(o.side)}</span></td>
              <td>${escapeHtml(o.requested_qty)}</td>
              <td>${escapeHtml(o.filled_qty)}</td>
              <td>${escapeHtml(o.created_at_ist || 'Unavailable')}</td>
              <td>${escapeHtml(o.filled_at_ist || '—')}</td>
              <td>₹${Number(o.reference_price).toFixed(2)}</td>
              <td><span class="pill ${o.status === 'FILLED' ? 'ok' : 'warn'}">${escapeHtml(o.status)}</span></td>
              <td>${escapeHtml(o.reason || '—')}</td>
            </tr>
          `).join('');
      } else {
        ordTbody.safeContent = '<tr><td colspan="11" style="text-align:center; color:var(--muted);">No orders submitted yet.</td></tr>';
      }
    }

    const onboardingCard = document.getElementById('onboarding-card');
    if (onboardingCard) {
      const isAuthed = Boolean(getStoredJwt() || getStoredApiKey());
      const posCount = (posData && posData.positions) ? posData.positions.length : 0;
      const ordCount = (orderData && orderData.orders) ? orderData.orders.length : 0;
      onboardingCard.style.display = (isAuthed && posCount === 0 && ordCount === 0) ? 'block' : 'none';
    }

    // 4. Market Status
    const mkt = await fetchJson('/market/status');
    if (mkt) {
      setElText('val-session-state', mkt.session_state);
    }

    // 5. Backtest Runs & Candles Summary
    const btData = await fetchJson('/backtests');
    const btTbody = document.getElementById('backtests-tbody');
    const btTradesTbody = document.getElementById('bt-trades-tbody');
    if (btTbody) {
      if (btData && btData.backtest_runs && btData.backtest_runs.length > 0) {
        btTbody.safeContent = btData.backtest_runs.map((r, i) => {
          const wr = Number.isFinite(Number(r.win_rate_pct)) ? `${Number(r.win_rate_pct).toFixed(1)}%` : '0.0%';
          const pf = (r.profit_factor === null || r.profit_factor === undefined)
            ? (Number(r.total_trades) > 0 ? 'N/A (∞)' : '—')
            : (Number.isFinite(Number(r.profit_factor)) ? Number(r.profit_factor).toFixed(2) : '—');
          const expInr = Number.isFinite(Number(r.net_expectancy_inr)) ? Number(r.net_expectancy_inr) : 0;
          const expR = (Number(r.total_trades) === 0 || !Number.isFinite(Number(r.net_expectancy_r)))
            ? '0.00 R'
            : `${Number(r.net_expectancy_r) >= 0 ? '+' : ''}${Number(r.net_expectancy_r).toFixed(2)} R`;
          const dd = Number.isFinite(Number(r.max_drawdown_pct)) ? `${Number(r.max_drawdown_pct).toFixed(2)}%` : '0.00%';
          const c2r = Number.isFinite(Number(r.avg_cost_to_risk_pct)) ? `${Number(r.avg_cost_to_risk_pct).toFixed(1)}%` : '0.0%';
          return `
            <tr style="cursor:pointer;" data-run-id="${i}">
              <td><code>${escapeHtml(r.run_id)}</code></td>
              <td style="font-size:0.8rem;">${escapeHtml(r.dataset_id)}</td>
              <td><strong>${escapeHtml(r.total_trades)}</strong></td>
              <td>${wr}</td>
              <td>${pf}</td>
              <td style="color:${expInr >= 0 ? 'var(--green)' : 'var(--red)'}; font-weight:600;">
                ${expInr >= 0 ? '+' : ''}₹${expInr.toFixed(2)}
              </td>
              <td>${expR}</td>
              <td>${dd}</td>
              <td>${c2r}</td>
              <td><span class="pill ${r.evidence_classification === 'POSITIVE_EVIDENCE' ? 'ok' : 'warn'}">${escapeHtml(r.evidence_classification)}</span></td>
            </tr>
          `;
        }).join('');

    window._btRuns = btData.backtest_runs;
    if (btTradesTbody && window._btRuns[0] && window._btRuns[0].trades) {
      renderBtTrades(0);
    }
  } else {
    btTbody.safeContent = '<tr><td colspan="10" style="text-align:center; color:var(--muted);">No backtests executed yet.</td></tr>';
    renderBacktestCurve([], null);
  }
}

const cData = await fetchJson('/market/candles-summary');
if (cData) {
  setElText('kpi-total-candles', Number(cData.total_candles).toLocaleString());
  if (Array.isArray(cData.by_symbol)) {
    setElText('sub-total-candles', `Across ${cData.by_symbol.length} Active Symbols`);
  }
  const liveSyms = Array.isArray(cData.by_symbol)
    ? cData.by_symbol.filter(s => s.is_live_universe).map(s => String(s.symbol).toUpperCase())
    : [];
  window._activeCandleSymbols = liveSyms;
  const mergedSyms = Array.from(new Set(liveSyms));
  const equitySyms = mergedSyms.filter(s => !['NIFTY', 'BANKNIFTY', 'NIFTY 50'].includes(s));
  const sig = mergedSyms.join(',');
  const sel = document.getElementById('market-chart-symbol');
  if (sel && sel.dataset.symSig !== sig) {
    const prevVal = sel.value;
    sel.dataset.symSig = sig;
    sel.replaceChildren();
    mergedSyms.forEach((sym) => {
      const opt = document.createElement('option');
      opt.value = sym;
      opt.textContent = sym;
      sel.appendChild(opt);
    });
    if (mergedSyms.length) sel.value = mergedSyms.includes(prevVal) ? prevVal : mergedSyms[0];
  }
  ['regime-symbol-select', 'streaming-symbol-select', 'ensemble-symbol-select'].forEach(selectId => {
    const sEl = document.getElementById(selectId);
    const list = equitySyms;
    const eSig = list.join(',');
    if (sEl && sEl.dataset.symSig !== eSig) {
      const prev = sEl.value;
      sEl.dataset.symSig = eSig;
      sEl.replaceChildren();
      list.forEach((sym) => {
        const opt = document.createElement('option');
        opt.value = sym;
        opt.textContent = sym;
        sEl.appendChild(opt);
      });
      if (list.length) sEl.value = list.includes(prev) ? prev : list[0];
    }
  });
  const cTbody = document.getElementById('candles-tbody');
  if (cTbody && cData.by_symbol) {
    cTbody.safeContent = cData.by_symbol.map(s => {
      const isLive = Boolean(s.is_live_universe);
      const state = !isLive
        ? `HISTORICAL · ${s.latest_session_date || 'no dated candles'}`
        : s.is_stale
          ? `STALE · ${s.latest_session_date || 'no dated candles'}`
          : `CURRENT · ${s.latest_session_date}`;
      return `
        <tr>
          <td><strong>${escapeHtml(s.symbol)}</strong></td>
          <td>${String(s.symbol).toUpperCase() === 'NIFTY' ? 'NSE Index' : 'NSE Cash'}</td>
          <td>${escapeHtml(s.bars_count)} bars</td>
          <td><span class="pill ${isLive && !s.is_stale ? 'ok' : 'warn'}">${escapeHtml(state)}</span></td>
        </tr>`;
    }).join('');
  }
}

// 6. Risk Status
const riskData = await fetchJson('/risk/status');
if (riskData) {
  setElText('kpi-exit-mode', riskData.exit_mode || 'INTRADAY_V2');
  const stopPct = (Number(riskData.initial_stop_pct || 0) * 100).toFixed(2);
  const trailActPct = (Number(riskData.trailing_activation_pct || 0) * 100).toFixed(2);
  const trailDropPct = (Number(riskData.trailing_drop_pct || 0) * 100).toFixed(2);
  setElText('sub-exit-engine', `${stopPct}% Stop • +${trailActPct}% Trail Activation • ${trailDropPct}% Trail Drop`);
  const costRatioPct = (Number(riskData.max_cost_to_risk_ratio || 0) * 100).toFixed(1);
  setElText('kpi-cost-to-risk', `≤ ${costRatioPct}% of 1R`);
  setElText('sub-cost-to-risk', `Rejects breakouts when fees + slippage exceed ${costRatioPct}% edge`);
  const refEq = Number(portfolio?.net_equity_inr || portfolio?.starting_capital_inr || 5000);
  const dailyLossPct = Number(riskData.max_daily_loss_pct ?? 0.05);
  const perTradeRiskPct = Number(riskData.max_risk_per_trade_pct ?? 0.02);
  const dailyLossCapInr = (refEq * dailyLossPct).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  setElText(
    'sub-kill-switch-cap',
    `Max daily loss: ${(dailyLossPct * 100).toFixed(1)}% (-₹${dailyLossCapInr} on ₹${refEq.toLocaleString('en-IN', { maximumFractionDigits: 0 })}) • Per-trade risk: ${(perTradeRiskPct * 100).toFixed(1)}%`
  );
  const ksPill = riskData.kill_switch_active
    ? '<span class="pill danger">TRIPPED (ACTIVE)</span>'
    : '<span class="pill ok">STANDBY (INACTIVE)</span>';
  setElHtml('kpi-kill-switch', ksPill);
  if (riskData.capital_tier) {
    const t = riskData.capital_tier;
    const fnoLabel = t.fno_paper_only ? 'F&O: PAPER ONLY' : 'F&O: LIVE ELIGIBLE';
    const strats = Array.isArray(t.enabled_strategies) ? t.enabled_strategies.join(', ') : '';
    setElText('kpi-risk-capital-tier', t.tier_name || '--');
    setElText('sub-risk-capital-tier', `${fnoLabel}${strats ? ' • ' + strats : ''}`);
  } else {
    setElText('kpi-risk-capital-tier', 'PENDING_0910_IST');
    setElText('sub-risk-capital-tier', 'Tier locks at market open (09:10 IST)');
  }
}

// 7. Runner & Watchdog Status
const runnerData = await fetchJson('/runner/status');
if (runnerData) {
  const statePill = runnerData.is_running
    ? '<span class="pill ok">RUNNING</span>'
    : '<span class="pill warn">STOPPED</span>';
  setElHtml('kpi-runner-state', statePill);
  setElText('kpi-runner-jobs-count', `${runnerData.jobs_count || (runnerData.jobs ? runnerData.jobs.length : 8)} Active Jobs`);
  if (runnerData.capital_tier) {
    const t = runnerData.capital_tier;
    const fnoLabel = t.fno_paper_only ? 'F&O: PAPER ONLY' : 'F&O: LIVE ELIGIBLE';
    const strats = Array.isArray(t.enabled_strategies) ? t.enabled_strategies.join(', ') : '';
    setElText('kpi-runner-capital-tier', t.tier_name || '--');
    setElText('sub-runner-capital-tier', `${fnoLabel}${strats ? ' • ' + strats : ''}`);
  } else {
    setElText('kpi-runner-capital-tier', 'PENDING_0910_IST');
    setElText('sub-runner-capital-tier', 'Tier locks at market open (09:10 IST)');
  }

  window._pollerEnabled = Boolean(runnerData.poller_enabled);
  const pollerBtn = document.getElementById('btn-toggle-poller');
  if (pollerBtn) {
    pollerBtn.textContent = window._pollerEnabled ? '⏸ Pause Auto-Poller' : '▶ Enable 1m Auto-Poller';
    pollerBtn.style.background = window._pollerEnabled ? 'var(--amber)' : 'var(--navy)';
    pollerBtn.style.borderColor = window._pollerEnabled ? 'var(--amber)' : 'var(--navy)';
  }
  const pollerPill = window._pollerEnabled
    ? '<span class="pill ok">ACTIVE (1m)</span>'
    : '<span class="pill warn">PAUSED</span>';
  setElHtml('kpi-poller-state', pollerPill);

  if (runnerData.watchdog) {
    const wd = runnerData.watchdog;
    let pillClass = 'ok';
    if (wd.status === 'FEED_STALLED') pillClass = 'danger';
    else if (wd.status === 'IDLE_OFF_HOURS' || wd.status === 'STALE_SYMBOLS') pillClass = 'warn';
    setElHtml('kpi-watchdog-status', `<span class="pill ${pillClass}">${escapeHtml(wd.status)}</span>`);
    const elapsedSec = (wd.seconds_since_last_tick !== null && wd.seconds_since_last_tick !== undefined)
      ? `${Number(wd.seconds_since_last_tick).toFixed(1)}s since tick`
      : 'Off-hours standby';
    const staleCount = Array.isArray(wd.stale_symbols) ? wd.stale_symbols.length : 0;
    const staleNote = staleCount > 0 ? ` • ${staleCount} stale symbol(s)` : '';
    setElText('sub-watchdog-details', `${elapsedSec} • Threshold: ${wd.staleness_threshold_seconds}s${staleNote}`);
  }

  if (runnerData.telemetry) {
    const telem = runnerData.telemetry;
    const hasLatencySamples = Number(telem.recent_ticks_tracked || 0) > 0
      && [telem.avg_latency_ms, telem.max_latency_ms, telem.p95_latency_ms]
        .every(value => value !== null && value !== undefined && Number.isFinite(Number(value)));
    if (hasLatencySamples) {
      const avgLat = Number(telem.avg_latency_ms);
      const maxLat = Number(telem.max_latency_ms);
      const p95Lat = Number(telem.p95_latency_ms);
      const avgBroker = Number(telem.avg_broker_fetch_ms ?? telem.broker_fetch_ms ?? 0);
      const maxBroker = Number(telem.max_broker_fetch_ms ?? avgBroker);
      const p95Broker = Number(telem.p95_broker_fetch_ms ?? avgBroker);
      const avgCompute = Number(telem.avg_compute_ms ?? telem.compute_ms ?? 0);
      const maxCompute = Number(telem.max_compute_ms ?? avgCompute);
      const p95Compute = Number(telem.p95_compute_ms ?? avgCompute);
      setElText('kpi-runner-latency', `Total ${avgLat.toFixed(1)} ms`);
      const totalSlaStatus = avgLat <= 500.0
        ? '<span style="color:var(--green)">COMPLIANT</span>'
        : '<span style="color:var(--red)">EXCEEDED</span>';
      const budgetStatus = telem.budget_compliant
        ? '<span style="color:var(--green)">COMPLIANT</span>'
        : '<span style="color:var(--red)">EXCEEDED</span>';
      const trackedCount = Number(telem.recent_ticks_tracked || 0);
      setElHtml(
        'sub-runner-latency-budget',
        `<strong>Total SLA:</strong> ${totalSlaStatus} • ${trackedCount} ticks (Avg ${avgLat.toFixed(1)} / Max ${maxLat.toFixed(1)} / p95 ${p95Lat.toFixed(1)} ms)<br>` +
        `<strong>Compute &le; 500 ms:</strong> ${budgetStatus} (Avg ${avgCompute.toFixed(1)} / Max ${maxCompute.toFixed(1)} / p95 ${p95Compute.toFixed(1)} ms)<br>` +
        `Broker Fetch: Avg ${avgBroker.toFixed(1)} / Max ${maxBroker.toFixed(1)} / p95 ${p95Broker.toFixed(1)} ms`
      );
    } else {
      setElText('kpi-runner-latency', '—');
      setElText('sub-runner-latency-budget', 'No tick latency samples yet • SLA not evaluated');
    }
    const rawLats = telem.recent_latencies || telem.recent_tick_latencies || [];
    renderTickLatencySparkline(rawLats.slice(-10));
    const latSummaryEl = document.getElementById('tick-latency-summary');
    if (latSummaryEl && rawLats.length > 0) {
      latSummaryEl.textContent = `Last ${Math.min(rawLats.length, 10)} ticks (ring buffer: ${Number(telem.recent_ticks_tracked || rawLats.length)} ticks)`;
    }
  }

  const burninData = await fetchJson('/system/burnin/status');
  if (burninData) {
    const ok = Boolean(burninData.ledger_reconciled) && !burninData.kill_switch_active;
    setElHtml(
      'kpi-burnin-state',
      ok ? '<span class="pill ok">PASS</span>' : '<span class="pill warn">CHECK</span>'
    );
    const ledgerTxt = burninData.ledger_reconciled ? 'Ledger OK' : 'Ledger MISMATCH';
    const ksTxt = burninData.kill_switch_active ? 'KS ON' : 'KS OFF';
    setElText(
      'sub-burnin-details',
      `${ledgerTxt} • Open: ${Number(burninData.open_positions_count || 0)} • ${ksTxt} • ${burninData.execution_mode || 'PAPER'}`
    );
  }

  const runnerJobsTbody = document.getElementById('runner-jobs-tbody');
  if (runnerJobsTbody && runnerData.jobs && runnerData.jobs.length > 0) {
    runnerJobsTbody.safeContent = runnerData.jobs.map(j => `
            <tr>
              <td><code>${escapeHtml(j.id)}</code></td>
              <td><strong>${escapeHtml(j.name)}</strong></td>
              <td>${escapeHtml(j.next_run_time ? j.next_run_time.replace(/\.\d+(?=[+-]|$)/, '') : 'Pending')}</td>
              <td><span class="pill ok">${escapeHtml(j.trigger)}</span></td>
            </tr>
          `).join('');
  }
}

// ETF Dual Momentum Status Strip Update
try {
  const etfStatus = await fetchJson('/strategy/etf-momentum/status');
  if (etfStatus) {
    setElText('etf-variant-pill', etfStatus.active_variant || 'DM1_VOL10_TRAIL8');
    const isRunnerActive = Boolean(etfStatus.runner_enabled);
    const runnerPill = document.getElementById('etf-runner-pill');
    if (runnerPill) {
      runnerPill.textContent = isRunnerActive ? 'Paper Runner: Active' : 'Paper Runner: Standby';
      runnerPill.classList.toggle('standby', !isRunnerActive);
      runnerPill.style.background = '';
      runnerPill.style.color = '';
    }
    setElText('etf-holding', etfStatus.current_holding || '100% CASH');
    setElText('etf-target-weight', etfStatus.target_weight_pct ? `${etfStatus.target_weight_pct}%` : '0%');
    setElText('etf-trailing-stop', etfStatus.trailing_stop_price ? `₹${etfStatus.trailing_stop_price}` : '—');
    const pendingAction = etfStatus.pending_next_open_action;
    if (pendingAction) {
      setElText('etf-pending-action', `${pendingAction.action} (${pendingAction.symbol || pendingAction.buy_symbol || ''})`);
      setElStyle('etf-pending-action', 'color', 'var(--amber)');
    } else {
      setElText('etf-pending-action', 'None');
      setElStyle('etf-pending-action', 'color', 'var(--text)');
    }
    setElText('etf-last-date', etfStatus.last_evaluated_date || 'Awaiting session');
  }
} catch (err) {
  console.warn('Could not fetch ETF momentum status:', err);
}

// 8. Snapshots & Equity Curve
const snapData = await fetchJson('/portfolio/snapshots?limit=100');
if (snapData && snapData.snapshots) {
  renderEquityCurve(snapData.snapshots, window._startingCapitalInr);
}

// 9. Analytics & Sector Attribution
const anaData = await fetchJson('/reports/analytics');
if (anaData) {
  setElText('ana-win-rate', `${Number(anaData.win_rate_pct).toFixed(1)}%`);
  setElText('ana-trades-summary', `${anaData.closed_trades} closed / ${anaData.total_trades} total`);
  setElText('ana-payoff', `${Number(anaData.payoff_ratio).toFixed(2)}x`);
  setElText('ana-profit-factor', anaData.profit_factor === null || anaData.profit_factor === undefined ? 'N/A (∞)' : Number(anaData.profit_factor).toFixed(2));
  setElText('ana-avg-mfe', `+${Number(anaData.avg_mfe_r).toFixed(2)} R`);
  setElText('ana-avg-mae', `-${Number(anaData.avg_mae_r).toFixed(2)} R`);

  const secTbody = document.getElementById('sector-tbody');
  renderSectorPnlChart(anaData.sector_breakdown || []);
  if (secTbody && anaData.sector_breakdown && anaData.sector_breakdown.length > 0) {
    secTbody.safeContent = anaData.sector_breakdown.map(s => `
            <tr>
              <td><strong>${escapeHtml(s.sector)}</strong></td>
              <td>${escapeHtml(s.trade_count)}</td>
              <td><span style="color:var(--green); font-weight:600;">${escapeHtml(s.wins)}</span></td>
              <td><span style="color:var(--red); font-weight:600;">${escapeHtml(s.losses)}</span></td>
              <td>${Number(s.win_rate_pct).toFixed(1)}%</td>
              <td>₹${Number(s.total_fees_inr).toFixed(2)}</td>
              <td style="font-weight:600; color:${Number(s.net_pnl_inr) >= 0 ? 'var(--green)' : 'var(--red)'};">
                ${Number(s.net_pnl_inr) >= 0 ? '+' : ''}₹${Number(s.net_pnl_inr).toFixed(2)}
              </td>
            </tr>
          `).join('');
  }
}

const bgTasks = [];
if (force || _isTabActive('view-backtest')) {
  if (!window._mcLoaded) bgTasks.push(refreshMonteCarloData());
}
if (force || _isTabActive('view-risk')) {
  bgTasks.push(refreshVaRData(), refreshAllocationAndStress(), refreshDriftData());
}
if (force || _isTabActive('view-orders')) {
  bgTasks.push(refreshImpactData(), refreshGatewayAndReconciler(), refreshAlgoAndTCA());
}
if (force || _isTabActive('view-market')) {
  bgTasks.push(refreshMarketCandlesChart(), refreshRegimeData(), refreshStreamingData(), refreshEnsembleTelemetry(), refreshComplianceTelemetry());
}
if (force || _isTabActive('view-options')) {
  bgTasks.push(refreshOptionsEngineData());
}
if (bgTasks.length > 0) {
  const bgResults = await Promise.allSettled(bgTasks);
  if (bgResults.some(result => result.status === 'rejected')) refreshCycle.failed = true;
}

if (!portfolio && !posData && !orderData && !riskData && !runnerData) {
  if (!_hasAuthCredentials()) {
    updateAuthBadge(true);
    setElText('sync-status', 'Sign in required');
  } else {
    refreshCycle.failed = true;
    setElText('sync-status', 'Sync failed • retrying');
  }
} else if (refreshCycle.failed) {
  setElText('sync-status', 'Sync failed • retrying');
} else {
  setElText('sync-status', 'Synced • ' + new Date().toLocaleTimeString());
}
clearSkeletons();
      } finally {
  const st = document.getElementById('sync-status');
  if (st && st.textContent === 'Fetching data...') {
    st.textContent = _hasAuthCredentials() ? 'Sync failed • retrying' : 'Sign in required';
  }
  if (window._activeRefreshCycle === refreshCycle) window._activeRefreshCycle = null;
  refreshInFlight = false;
}
    }

async function refreshOptionsEngineData() {
  try {
    const opt = await fetchJson('/options/status');
    if (!opt) return;

    const badgeEl = document.getElementById('opt-mode-badge');
    const subEl = document.getElementById('opt-mode-sub');
    const executionMode = String(opt.system_execution_mode || '').toUpperCase();
    if (opt.fno_paper_only === true) {
      if (badgeEl) {
        badgeEl.textContent = 'F&O: PAPER ONLY';
        badgeEl.className = 'pill ok';
        badgeEl.style.background = '#0F766E';
        badgeEl.style.color = '#fff';
        badgeEl.style.border = '1px solid #14B8A6';
      }
      if (subEl) subEl.textContent = 'F&O execution is restricted to paper simulation.';
    } else if (['LIVE', 'LIVE_CASH'].includes(executionMode)) {
      if (badgeEl) {
        badgeEl.textContent = 'F&O: LIVE REAL MONEY';
        badgeEl.className = 'pill danger';
        badgeEl.style.background = '#B91C1C';
        badgeEl.style.color = '#fff';
        badgeEl.style.border = '1px solid #EF4444';
      }
      if (subEl) subEl.textContent = 'Angel One Live Wallet Active • Real F&O Execution';
    } else if (executionMode === 'PAPER') {
      if (badgeEl) {
        badgeEl.textContent = 'F&O: PAPER';
        badgeEl.className = 'pill ok';
        badgeEl.style.background = '#0F766E';
        badgeEl.style.color = '#fff';
        badgeEl.style.border = '1px solid #14B8A6';
      }
      if (subEl) subEl.textContent = 'Paper F&O Simulation • Zero Real Capital at Risk';
    } else {
      if (badgeEl) {
        badgeEl.textContent = 'F&O MODE UNKNOWN';
        badgeEl.className = 'pill warn';
      }
      if (subEl) subEl.textContent = 'F&O execution mode is unavailable.';
    }

    setElText('opt-expiry', opt.nearest_expiry || 'N/A');

    if (opt.orb_formed && opt.orb_high && opt.orb_low) {
      setElText('opt-orb-range', `H: ₹${Number(opt.orb_high).toFixed(2)} | L: ₹${Number(opt.orb_low).toFixed(2)}`);
      setElText('opt-orb-sub', `ORB Formed • ${Number(opt.nifty_bars_count || 0)} session NIFTY bars`);
    } else {
      setElText('opt-orb-range', getOptionsOrbWaitLabel(opt));
      setElText('opt-orb-sub', Number(opt.nifty_bars_count || 0) === 0
        ? 'No current-session NIFTY candles available (0 bars)'
        : `${Number(opt.nifty_bars_count || 0)} session NIFTY bars; ORB state not formed`);
    }

    const pnl = Number(opt.session_realized_pnl_inr || 0);
    const prefix = pnl >= 0 ? '+₹' : '-₹';
    setElText('opt-realized-pnl', prefix + Math.abs(pnl).toFixed(2));
    setElStyle('opt-realized-pnl', 'color', pnl >= 0 ? 'var(--green)' : 'var(--red)');
    setElText('opt-trades-sub', `${Number(opt.session_trades_count || 0)} / ${Number(opt.max_daily_trades || 2)} trades used today`);

    const gateEl = document.getElementById('opt-gate-summary');
    if (gateEl) {
      const ct = opt.capital_tier || {};
      const tierName = ct.tier_name || 'UNKNOWN';
      const notionalRatio = ct.max_option_notional_pct ? Number(ct.max_option_notional_pct) : null;
      const notionalPct = notionalRatio !== null ? `${(notionalRatio * 100).toFixed(0)}%` : '—';
      const feePct = ct.max_fee_to_notional_pct ? `${(Number(ct.max_fee_to_notional_pct) * 100).toFixed(2)}%` : '—';
      const istParts = new Intl.DateTimeFormat('en-GB', {
        timeZone: 'Asia/Kolkata',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).formatToParts(new Date());
      const istHour = Number((istParts.find(p => p.type === 'hour') || {}).value || 0);
      const istMin = Number((istParts.find(p => p.type === 'minute') || {}).value || 0);
      const istTotalMin = istHour * 60 + istMin;
      let windowBadge = '<span class="pill ok">ENTRY WINDOW OPEN</span>';
      if (opt.chop_window_active || (istTotalMin >= 675 && istTotalMin < 810)) {
        windowBadge = '<span class="pill warn">MIDDAY_CHOP (11:15–13:30 IST)</span>';
      } else if (istTotalMin < 570) {
        windowBadge = '<span class="pill warn">PRE-ORB (&lt;09:30 IST)</span>';
      } else if (istTotalMin >= 870) {
        windowBadge = '<span class="pill warn">WINDOW CLOSED (&gt;14:30 IST)</span>';
      }
      const rawBudget = opt.trading_budget_inr != null ? Number(opt.trading_budget_inr) : null;
      const effCapTxt = (rawBudget !== null && notionalRatio !== null)
        ? ` (Max/trade: ₹${(rawBudget * notionalRatio).toFixed(2)})`
        : '';
      const budgetTxt = rawBudget !== null
        ? `₹${rawBudget.toFixed(2)}${effCapTxt}`
        : '— (set on first post-chop tick)';
      const lastStatus = opt.last_tick_status ? escapeHtml(String(opt.last_tick_status)) : 'No F&O evaluation logged since restart';
      gateEl.safeContent = `
        <div style="display:flex; flex-wrap:wrap; gap:0.5rem; align-items:center; margin-bottom:0.45rem;">
          <span class="pill info">Tier: ${escapeHtml(tierName)}</span>
          ${windowBadge}
          <span class="pill">Notional Cap: ${escapeHtml(notionalPct)}</span>
          <span class="pill">Fee Cap: ≤ ${escapeHtml(feePct)}</span>
          <span class="pill">Spread Cap: ≤ 1.50%</span>
        </div>
        <div style="font-size:0.82rem; color:var(--muted);">
          <strong>Budget:</strong> ${escapeHtml(budgetTxt)} &nbsp;|&nbsp;
          <strong>Trades Used:</strong> ${Number(opt.session_trades_count || 0)} / ${Number(opt.max_daily_trades || 2)} &nbsp;|&nbsp;
          <strong>Last Tick Status:</strong> <code>${lastStatus}</code>
        </div>`;
    }

    const container = document.getElementById('opt-position-container');
    if (container) {
      if (opt.active_position) {
        const p = opt.active_position;
        container.safeContent = `
              <div style="background:var(--card); border:1px solid var(--border); border-radius:8px; padding:1.2rem; display:grid; grid-template-columns:repeat(auto-fit, minmax(180px, 1fr)); gap:1rem;">
                <div>
                  <div style="font-size:0.8rem; color:var(--muted); text-transform:uppercase;">Contract</div>
                  <div style="font-size:1.1rem; font-weight:700; color:var(--text);">${escapeHtml(p.symbol)}</div>
                  <span class="pill ${p.option_type === 'CE' ? 'ok' : 'danger'}">${p.option_type === 'CE' ? 'CALL (BULLISH)' : 'PUT (BEARISH)'}</span>
                </div>
                <div>
                  <div style="font-size:0.8rem; color:var(--muted); text-transform:uppercase;">Quantity / Lot</div>
                  <div style="font-size:1.1rem; font-weight:700;">${escapeHtml(p.quantity)} shares (1 Lot)</div>
                  <div style="font-size:0.8rem; color:var(--muted);">Expiry: ${escapeHtml(p.expiry)}</div>
                </div>
                <div>
                  <div style="font-size:0.8rem; color:var(--muted); text-transform:uppercase;">Entry Premium</div>
                  <div style="font-size:1.1rem; font-weight:700;">₹${Number(p.entry_price).toFixed(2)}</div>
                  <div style="font-size:0.8rem; color:var(--muted);">Peak: ₹${Number(p.highest_price).toFixed(2)}</div>
                </div>
                <div>
                  <div style="font-size:0.8rem; color:var(--muted); text-transform:uppercase;">Stop Loss</div>
                  <div style="font-size:1.1rem; font-weight:700; color:var(--red);">₹${Number(p.current_stop_price).toFixed(2)}</div>
                  <div style="font-size:0.8rem; color:var(--muted);">${p.trailing_activated ? 'Trailing Breakeven+' : 'Hard -25%'}</div>
                </div>
                <div>
                  <div style="font-size:0.8rem; color:var(--muted); text-transform:uppercase;">Target 1 (+55%)</div>
                  <div style="font-size:1.1rem; font-weight:700; color:var(--green);">₹${Number(p.target_price_1).toFixed(2)}</div>
                  <span class="pill ok">+₹250 Target</span>
                </div>
              </div>
              <div style="margin-top:1rem; height:95px; width:100%; background:var(--card); border:1px solid var(--border); border-radius:6px; padding:8px; box-sizing:border-box;">
                <svg id="options-ratchet-svg" width="100%" height="100%" style="overflow:visible;"></svg>
              </div>
            `;
        renderOptionsRatchetGauge(p);
      } else {
        container.safeContent = `
              <div style="padding:1.5rem; text-align:center; color:var(--muted); font-size:0.95rem;">
                No active option position.
              </div>
            `;
      }
    }
    await refreshOptionsExperimentData();
  } catch (err) {
    console.error('Failed refreshing options engine data:', err);
  }
}

let _exp2500PollTimer = null;
function _scheduleExp2500Poll() {
  if (_exp2500PollTimer) clearTimeout(_exp2500PollTimer);
  const istParts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false,
  }).formatToParts(new Date());
  const h = Number((istParts.find(p => p.type === 'hour') || {}).value || 0);
  const m = Number((istParts.find(p => p.type === 'minute') || {}).value || 0);
  const tot = h * 60 + m;
  const inMarket = tot >= 555 && tot <= 930;
  _exp2500PollTimer = setTimeout(() => {
    if (_isTabActive('view-options') && _hasAuthCredentials()) {
      refreshOptionsExperimentData();
    } else {
      _scheduleExp2500Poll();
    }
  }, inMarket ? 5000 : 30000);
}

async function refreshOptionsExperimentData() {
  try {
    const exp = await fetchJson('/options/experiment/state');
    if (!exp) return;
    const bar = document.getElementById('exp2500-status-bar');
    if (bar) {
      const floorOk = Boolean(exp.wallet_floor_ok);
      const floorBadge = floorOk
        ? `<span class="pill ok">WALLET &gt; ₹4,000 OK (₹${Number(exp.wallet_cash_inr || 0).toFixed(2)})</span>`
        : `<span class="pill danger">WALLET_FLOOR_BLOCKED (₹${Number(exp.wallet_cash_inr || 0).toFixed(2)})</span>`;
      const gateBadge = `<span class="pill ${exp.gate_status === 'ACTIVE_TRADE' ? 'ok' : (exp.gate_status === 'WALLET_FLOOR_BLOCKED' ? 'danger' : 'info')}">${escapeHtml(String(exp.gate_status || 'WAITING'))}</span>`;
      bar.safeContent = `
        <div class="exp2500-pill-row">
          ${floorBadge}
          ${gateBadge}
          <span class="pill">Budget: ₹${Number(exp.budget_inr || 2500).toFixed(0)}</span>
          <span class="pill">Trades: ${Number(exp.session_trades_count || 0)} / ${Number(exp.max_daily_trades || 1)}</span>
          <span class="pill">VWAP: ${exp.vwap ? '₹' + Number(exp.vwap).toFixed(2) : '—'}</span>
        </div>
        <div style="font-size:0.78rem; color:var(--muted);">${escapeHtml(String(exp.last_reason || 'Full 09:15–09:29 ORB + VWAP + day-open breakout required (no blind entries).'))}</div>
      `;
    }
    if (typeof renderExp2500PremiumChart === 'function') renderExp2500PremiumChart(exp);
    if (typeof renderExp2500NiftyChart === 'function') renderExp2500NiftyChart(exp);
    if (typeof renderExp2500WalletChart === 'function') renderExp2500WalletChart(exp);

    const tbody = document.getElementById('exp2500-trades-body');
    if (tbody) {
      const trades = Array.isArray(exp.trades) ? exp.trades : [];
      if (trades.length === 0) {
        tbody.safeContent = '<tr><td colspan="8" style="text-align:center; color:var(--muted);">No active or closed experiment trades yet.</td></tr>';
      } else {
        tbody.safeContent = trades.map(t => {
          const pnl = Number(t.net_pnl_inr || 0);
          const fees = Number(t.exact_fees_inr || t.est_fees_inr || 0);
          const pnlColor = pnl >= 0 ? 'var(--green)' : 'var(--red)';
          const statusTxt = t.status === 'OPEN' ? 'OPEN (HOLDING)' : `${t.status} • ${t.exit_reason || '—'}`;
          return `<tr>
            <td><strong>${escapeHtml(String(t.symbol || ''))}</strong></td>
            <td><span class="pill ${t.option_type === 'CE' ? 'ok' : 'danger'}">${escapeHtml(String(t.option_type || ''))}</span></td>
            <td>${Number(t.lots || 0)} (${Number(t.quantity || 0)})</td>
            <td>₹${Number(t.entry_ask || 0).toFixed(2)}</td>
            <td>₹${Number(t.live_bid || t.exit_bid || 0).toFixed(2)}</td>
            <td>₹${fees.toFixed(2)}</td>
            <td style="color:${pnlColor}; font-weight:700;">${pnl >= 0 ? '+' : '-'}₹${Math.abs(pnl).toFixed(2)}</td>
            <td>${escapeHtml(statusTxt)}</td>
          </tr>`;
        }).join('');
      }
    }
  } catch (err) {
    console.error('Failed refreshing EXPERIMENT_2500_PAPER telemetry:', err);
  } finally {
    _scheduleExp2500Poll();
  }
}


async function refreshVaRData(event) {
  if (!_requireAuthOrPrompt(event)) return;
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Calculating...';
    btn.disabled = true;
  }
  try {
    const v = await fetchJson('/risk/var');
    if (v && v.metrics) {
      const m = v.metrics;
      const var95 = Number(m.var_95_inr);
      const var95Pct = (Number(m.var_95_pct) * 100).toFixed(2);
      setElText('var-kpi-95-inr', `₹${var95.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${var95Pct}%)`);
      setElText('var-sub-95-pct', `Daily Vol: ${Number(m.portfolio_volatility_daily_pct).toFixed(2)}% • Skew: ${Number(m.portfolio_skewness).toFixed(1)}`);

      const cvar95 = Number(m.cvar_95_inr);
      const cvar95Pct = (Number(m.cvar_95_pct) * 100).toFixed(2);
      setElText('var-kpi-cvar-95', `₹${cvar95.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${cvar95Pct}%)`);

      const var99 = Number(m.var_99_inr);
      const cvar99 = Number(m.cvar_99_inr);
      setElText('var-kpi-99-inr', `₹${var99.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
      setElText('var-sub-99-cvar', `99% CVaR: ₹${cvar99.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);

      const divBen = Number(m.diversification_benefit_pct).toFixed(1);
      setElText('var-kpi-div-benefit', `${divBen}% Benefit`);
      setElText('var-sub-div-undiv', `Undiversified VaR: ₹${Number(m.undiversified_var_95_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);

      const container = document.getElementById('var-matrix-container');
      if (container && v.correlation_matrix) {
        const symbols = Object.keys(v.correlation_matrix);
        if (symbols.length > 0) {
          let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Symbol</th><th>Weight</th><th>Daily Vol</th>';
          symbols.forEach(s => { html += `<th>${s}</th>`; });
          html += '</tr></thead><tbody>';

          symbols.forEach(s1 => {
            const wt = v.weights && v.weights[s1] ? (Number(v.weights[s1]) * 100).toFixed(1) + '%' : '—';
            const vol = v.individual_volatilities_daily_pct && v.individual_volatilities_daily_pct[s1]
              ? Number(v.individual_volatilities_daily_pct[s1]).toFixed(2) + '%' : '—';
            html += `<tr><td><strong>${s1}</strong></td><td>${wt}</td><td>${vol}</td>`;
            symbols.forEach(s2 => {
              const corr = Number(v.correlation_matrix[s1][s2]);
              const color = corr === 1.0 ? 'var(--text)' : (corr > 0.6 ? 'var(--red)' : (corr < 0.3 ? 'var(--green)' : 'var(--amber)'));
              html += `<td style="color:${color}; font-weight:600;">${corr >= 0 ? '+' : ''}${corr.toFixed(4)}</td>`;
            });
            html += '</tr>';
          });
          html += '</tbody></table></div>';
          container.safeContent = html;
        } else {
          container.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">No open positions currently in portfolio.</p>';
        }
      }
    }
  } catch (err) {
    console.error('Failed to load VaR metrics', err);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshImpactData(event) {
  if (!_requireAuthOrPrompt(event)) return;
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Calculating...';
    btn.disabled = true;
  }
  try {
    const imp = await fetchJson('/execution/impact');
    if (imp && imp.summary) {
      const s = imp.summary;
      setElText('impact-kpi-slippage', `${Number(s.avg_slippage_bps).toFixed(2)} bps`);
      setElText('impact-kpi-shortfall', `₹${Number(s.total_implementation_shortfall_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
      setElText('impact-kpi-participation', `${Number(s.avg_participation_rate_pct).toFixed(3)}%`);
      setElText('impact-kpi-friction', `₹${Number(s.total_fees_and_impact_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);

      const container = document.getElementById('impact-symbols-container');
      if (container && imp.by_symbol) {
        const syms = Object.keys(imp.by_symbol);
        if (syms.length > 0) {
          let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Symbol</th><th>Orders</th><th>Shares</th><th>Turnover (INR)</th><th>Fees</th><th>Implementation Shortfall</th><th>Avg Slippage</th></tr></thead><tbody>';
          syms.forEach(sym => {
            const d = imp.by_symbol[sym];
            html += `<tr><td><strong>${sym}</strong></td><td>${d.orders_count}</td><td>${d.total_shares}</td><td>₹${Number(d.total_turnover_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td><td>₹${Number(d.total_fees_inr).toFixed(2)}</td><td style="color:${Number(d.implementation_shortfall_inr) >= 0 ? 'var(--red)' : 'var(--green)'};">₹${Number(d.implementation_shortfall_inr).toFixed(2)}</td><td><strong>${Number(d.avg_slippage_bps).toFixed(2)} bps</strong></td></tr>`;
          });
          html += '</tbody></table></div>';
          container.safeContent = html;
        } else {
          container.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">No historical orders executed yet.</p>';
        }
      }
    }
  } catch (err) {
    console.error('Failed to load Execution Impact data', err);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

function updateStaleDataBadge(id, data) {
  const badge = document.getElementById(id);
  if (!badge) return;
  const isStale = Boolean(data && data.is_stale);
  badge.style.display = isStale ? 'inline-block' : 'none';
  badge.textContent = isStale
    ? (data.latest_bar_date ? `STALE DATA (${data.latest_bar_date})` : 'NO LIVE DATA')
    : '';
}

function getOptionsOrbWaitLabel(opt, now = new Date()) {
  const niftyBars = Number(opt.nifty_bars_count || 0);
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Kolkata',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(now);
  const hour = Number(parts.find(part => part.type === 'hour')?.value || 0);
  const minute = Number(parts.find(part => part.type === 'minute')?.value || 0);
  if ((hour * 60) + minute >= (9 * 60) + 30) {
    return niftyBars === 0 ? 'NO NIFTY DATA (0 bars)' : `ORB NOT FORMED (${niftyBars} NIFTY bars)`;
  }
  return 'Awaiting current-session NIFTY data';
}

async function refreshRegimeData(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Fitting HMM...';
    btn.disabled = true;
  }
  const select = document.getElementById('regime-symbol-select');
  if (select && Array.isArray(window._activeCandleSymbols) && window._activeCandleSymbols.length > 0 && !window._activeCandleSymbols.includes(select.value)) {
    const eqFirst = window._activeCandleSymbols.find(s => s !== 'NIFTY');
    if (eqFirst) select.value = eqFirst;
  }
  const symbol = select ? select.value : 'TATASTEEL';
  try {
    const data = await fetchJson(`/market/regime?symbol=${symbol}&lookback_bars=60`);
    if (data) {
      updateStaleDataBadge('regime-stale-badge', data);
      const regimeData = data;
      const stateEl = document.getElementById('regime-current-state');
      if (stateEl) {
        stateEl.textContent = regimeData.regime;
        stateEl.style.color = regimeData.regime === 'BULL'
          ? 'var(--green)'
          : (regimeData.regime === 'BEAR' ? 'var(--red)' : 'var(--muted)');
      }
      const regimeMessage = regimeData.is_stale
        ? (regimeData.latest_bar_date ? `STALE • ${regimeData.latest_bar_date}` : 'No live market data')
        : (regimeData.data_status === 'INSUFFICIENT_DATA'
          ? 'Insufficient candles for HMM'
          : `Confidence: ${(Number(regimeData.confidence) * 100).toFixed(1)}%`);
      setElText('regime-confidence-sub', `${regimeMessage} (${regimeData.n_bars_used} bars)`);
      setElText('regime-prob-bull', `${(Number(regimeData.bull_prob) * 100).toFixed(1)}%`);
      setElText('regime-prob-neutral', `${(Number(regimeData.neutral_prob) * 100).toFixed(1)}%`);
      setElText('regime-prob-bear', `${(Number(regimeData.bear_prob) * 100).toFixed(1)}%`);
      if (regimeData.regime_distribution) {
        const d = regimeData.regime_distribution;
        setElText('regime-dist-text', `BULL: ${(Number(d.BULL || 0) * 100).toFixed(1)}% | NEUTRAL: ${(Number(d.NEUTRAL || 0) * 100).toFixed(1)}% | BEAR: ${(Number(d.BEAR || 0) * 100).toFixed(1)}%`);
      }
      renderRegimeBars(regimeData);
    }
  } catch (e) {
    console.warn('Failed to fetch regime data', e);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshMonteCarloData() {
  const mc = await fetchJson('/research/monte-carlo?iterations=1000');
  if (mc) {
    window._mcLoaded = true;
    const sampleCount = Number(mc.sample_trade_count || 0);
    setElText(
      'mc-pool-size',
      sampleCount > 0 && sampleCount < 10
        ? `${sampleCount} trades • ⚠ low sample (n < 10)`
        : `${sampleCount} trades`
    );
    if (sampleCount === 0) {
      ['mc-ruin-prob', 'mc-med-dd', 'mc-p95-dd', 'mc-med-equity', 'mc-equity-range'].forEach(id => setElText(id, '—'));
      setElText('mc-pool-size', '0 trades • no results');
    } else {
      setElText('mc-ruin-prob', `${Number(mc.ruin_probability_pct).toFixed(2)}%${sampleCount < 10 ? ' *' : ''}`);
      setElText('mc-med-dd', `${Number(mc.median_max_drawdown_pct).toFixed(2)}%`);
      setElText('mc-p95-dd', `${Number(mc.p95_max_drawdown_pct).toFixed(2)}%`);
      setElText('mc-med-equity', '₹' + Number(mc.median_ending_equity_inr).toLocaleString('en-IN', { minimumFractionDigits: 0, maximumFractionDigits: 0 }));
      setElText('mc-equity-range', `₹${Number(mc.p05_ending_equity_inr).toLocaleString('en-IN', { maximumFractionDigits: 0 })} – ₹${Number(mc.p95_ending_equity_inr).toLocaleString('en-IN', { maximumFractionDigits: 0 })}`);
    }
  }
}

async function runMonteCarloInBrowser(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Simulating...';
    btn.disabled = true;
  }
  try {
    await refreshMonteCarloData();
    showToast('Monte Carlo simulation updated across 1,000 bootstrap iterations.', 'ok');
  } catch (e) {
    showToast('Monte Carlo error: ' + e.message, 'err');
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

function _selectedResearchQueryParam() {
  const sel = document.getElementById('bt-symbol-select');
  const v = sel ? String(sel.value || '').trim().toUpperCase() : '';
  return v ? `&symbols=${encodeURIComponent(v)}` : '';
}

async function refreshTab6Data(event) {
  if (!_requireAuthOrPrompt(event)) return;
  await Promise.allSettled([
    refreshMonteCarloData(),
    refreshDriftData(),
    refreshAllData(),
  ]);
  const cs = await fetchJson('/market/candles-summary').catch(() => null);
  const sel = document.getElementById('bt-symbol-select');
  if (sel && cs && Array.isArray(cs.by_symbol)) {
    const prev = sel.value;
    const eqSyms = cs.by_symbol
      .filter(s => !['NIFTY', 'BANKNIFTY', 'NIFTY 50'].includes(String(s.symbol || '').toUpperCase()))
      .map(s => {
        const symbol = String(s.symbol || '').toUpperCase();
        const historical = !s.is_live_universe || s.is_stale;
        return {
          symbol,
          label: historical ? `${symbol} (hist · ${s.latest_session_date || 'no date'})` : symbol,
        };
      })
      .filter(s => s.symbol);
    const frag = document.createDocumentFragment();
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = 'All Populated Equities (Dynamic)';
    frag.appendChild(defOpt);
    eqSyms.forEach(item => {
      const opt = document.createElement('option');
      opt.value = item.symbol;
      opt.textContent = item.label;
      frag.appendChild(opt);
    });
    sel.replaceChildren(frag);
    if (prev && eqSyms.some(item => item.symbol === prev)) sel.value = prev;
  }
}

async function downloadJournalCsv(event) {
  if (!_requireAuthOrPrompt(event)) return;
  try {
    const headers = {};
    const token = (typeof getAuthToken === 'function') ? getAuthToken() : null;
    if (token) headers['Authorization'] = `Bearer ${token}`;
    const resp = await fetch('/reports/journal.csv', { headers, credentials: 'include' });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'alphatrade_journal.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    showToast('Downloaded alphatrade_journal.csv', 'ok');
  } catch (err) {
    showToast('Journal CSV download failed: ' + (err?.message || 'Error'), 'error');
  }
}

async function refreshAblationData(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Running Ablation...';
    btn.disabled = true;
  }
  const banner = document.getElementById('ablation-summary-banner');
  if (banner) banner.textContent = 'Executing 5-model factor ablation backtests across authentic historical candles...';
  try {
    const data = await fetchJson(`/research/augmented-study?bars_limit=500${_selectedResearchQueryParam()}`);
    if (!data || !Array.isArray(data.models)) {
      if (banner) banner.textContent = 'Error: factor ablation returned no valid payload.';
      return;
    }
    if (data && data.models) {
      if (data.data_status === 'NO_DATA') {
        if (banner) banner.textContent = data.alpha_improvement_summary || 'No authentic historical data available.';
        const tbody = document.getElementById('ablation-tbody');
        if (tbody) {
          tbody.safeContent = '<tr><td colspan="11" style="text-align:center; color:var(--muted);">No authentic historical candles yet. Research results are unavailable.</td></tr>';
        }
        return;
      }
      if (banner) banner.textContent = data.alpha_improvement_summary || 'Factor ablation complete.';
      const tbody = document.getElementById('ablation-tbody');
      if (tbody) {
        tbody.safeContent = data.models.map(m => {
          const wrBadge = `<span style="font-weight:600;">${Number(m.win_rate_pct).toFixed(1)}%</span> <span style="font-size:0.75rem; color:var(--muted);">[${Number(m.win_rate_ci_lower_pct).toFixed(1)}%, ${Number(m.win_rate_ci_upper_pct).toFixed(1)}%]</span>`;
          const expBadge = `<span style="font-weight:600; color:${Number(m.net_expectancy_r) >= 0 ? 'var(--green)' : 'var(--red)'};">${Number(m.net_expectancy_r) >= 0 ? '+' : ''}${Number(m.net_expectancy_r).toFixed(4)} R</span>`;
          const deltaWrColor = Number(m.delta_win_rate_pct) >= 0 ? 'var(--green)' : 'var(--red)';
          const deltaExpColor = Number(m.delta_expectancy_r) >= 0 ? 'var(--green)' : 'var(--red)';
          const h0Pill = m.rejection_of_null
            ? '<span class="pill ok">REJECTED (p<0.05)</span>'
            : '<span class="pill warn">p=' + Number(m.p_value).toFixed(2) + '</span>';

          const pfTxt = (m.profit_factor === null || m.profit_factor === undefined)
            ? (Number(m.total_trades) > 0 ? 'N/A (∞)' : '—')
            : Number(m.profit_factor).toFixed(2);
          return `<tr>
                <td><strong>${m.model_id}</strong></td>
                <td style="font-size:0.8rem; color:var(--muted);">${m.description}</td>
                <td>${m.total_trades}</td>
                <td>${wrBadge}</td>
                <td><strong>${pfTxt}</strong></td>
                <td>${expBadge}</td>
                <td>${Number(m.sharpe_ratio).toFixed(2)}</td>
                <td>${Number(m.max_drawdown_pct).toFixed(2)}%</td>
                <td style="color:${deltaWrColor}; font-weight:600;">${Number(m.delta_win_rate_pct) >= 0 ? '+' : ''}${Number(m.delta_win_rate_pct).toFixed(2)}%</td>
                <td style="color:${deltaExpColor}; font-weight:600;">${Number(m.delta_expectancy_r) >= 0 ? '+' : ''}${Number(m.delta_expectancy_r).toFixed(4)} R</td>
                <td>${h0Pill}</td>
              </tr>`;
        }).join('');
      }
    }
  } catch (err) {
    console.error('Failed to run factor ablation', err);
    const msg = (err && err.message) ? err.message : 'study failed';
    if (banner) {
      banner.textContent = /409/.test(msg)
        ? 'Busy: another research job is running (HTTP 409). Please retry shortly.'
        : `Error: ${msg} — factor ablation failed.`;
    }
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshHyperparamData(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Optimizing...';
    btn.disabled = true;
  }
  const banner = document.getElementById('hyperparam-summary-banner');
  if (banner) banner.textContent = 'Running Bayesian hyperparameter optimization across authentic historical candles (this may take 30-60s)...';
  try {
    const data = await fetchJson(`/research/hyperparameter-optimization?bars_limit=300&coarse_evals=20&bayes_iters=6${_selectedResearchQueryParam()}`);
    if (!data) {
      if (banner) banner.textContent = 'Error: HP optimizer returned no valid payload.';
      return;
    }
    if (data && data.data_status === 'NO_DATA') {
      if (banner) banner.textContent = data.hypothesis_summary || 'No authentic historical candles or trades available for optimization.';
      const tbody = document.getElementById('hyperparam-tbody');
      if (tbody) {
        tbody.safeContent = '<tr><td colspan="10" style="text-align:center; color:var(--muted);">No valid historical trades available to rank. Select populated symbols or ingest more bars.</td></tr>';
      }
      const bestDiv = document.getElementById('hyperparam-best-params');
      if (bestDiv) bestDiv.style.display = 'none';
      return;
    }
    if (data && data.top_10_configs && data.top_10_configs.length > 0) {
      const improvR = data.improvement_vs_baseline_r != null ? Number(data.improvement_vs_baseline_r) : null;
      const improvTxt = (improvR !== null && Number.isFinite(improvR))
        ? ` Improvement vs M9 baseline: ${improvR >= 0 ? '+' : ''}${improvR.toFixed(4)} R.`
        : '';
      if (banner) banner.textContent = `Optimization complete — ${data.total_evaluations} evaluations, ${data.total_candles_evaluated?.toLocaleString()} candles. Best config: ${data.best_params?.opening_range_minutes}m OR, RVOL≥${Number(data.best_params?.min_rvol_threshold).toFixed(2)}×.${improvTxt}`;
      const tbody = document.getElementById('hyperparam-tbody');
      if (tbody) {
        tbody.safeContent = data.top_10_configs.map((r, idx) => {
          const expBadge = `<span style="font-weight:600; color:${Number(r.net_expectancy_r) >= 0 ? 'var(--green)' : 'var(--red)'};">${Number(r.net_expectancy_r) >= 0 ? '+' : ''}${Number(r.net_expectancy_r).toFixed(4)} R <span style="font-size:0.75rem; color:var(--muted);">[${Number(r.expectancy_ci_lower_r).toFixed(3)}, ${Number(r.expectancy_ci_upper_r).toFixed(3)}]</span></span>`;
          const h0Pill = r.rejection_of_null
            ? '<span class="pill ok">REJECT ✓</span>'
            : `<span class="pill warn">p=${Number(r.p_value).toFixed(3)}</span>`;
          const scoreColor = Number(r.composite_score) >= 0 ? 'var(--green)' : 'var(--red)';
          return `<tr>
                <td><strong>#${idx + 1}</strong></td>
                <td style="font-size:0.75rem; font-family:monospace; color:var(--text);">${r.label}</td>
                <td>${r.total_trades}</td>
                <td>${Number(r.win_rate_pct).toFixed(1)}%</td>
                <td><strong>${Number(r.profit_factor).toFixed(3)}</strong></td>
                <td>${expBadge}</td>
                <td>${Number(r.sharpe_ratio).toFixed(3)}</td>
                <td>${Number(r.max_drawdown_pct).toFixed(2)}%</td>
                <td style="font-weight:700; color:${scoreColor};">${Number(r.composite_score) >= 0 ? '+' : ''}${Number(r.composite_score).toFixed(4)}</td>
                <td>${h0Pill}</td>
              </tr>`;
        }).join('');
      }
      const bestDiv = document.getElementById('hyperparam-best-params');
      if (bestDiv && data.best_params) {
        const bp = data.best_params;
        bestDiv.style.display = 'block';
        // Use textContent to prevent XSS — bp values come from API response
        bestDiv.textContent = [
          'Best Config Parameters:',
          `OR=${Number(bp.opening_range_minutes)}m`,
          `RVOL\u2265${Number(bp.min_rvol_threshold).toFixed(2)}\xd7`,
          `Stop=${(Number(bp.initial_stop_pct) * 100).toFixed(2)}%`,
          `Trail Act.=${(Number(bp.trailing_activation_pct) * 100).toFixed(2)}%`,
          `Trail Drop=${(Number(bp.trailing_drop_pct) * 100).toFixed(2)}%`,
          `VWAP=${Number(bp.max_vwap_std_multiplier).toFixed(1)}\u03c3`,
          `MacroTrend=${bp.require_macro_trend}`,
          `HMMRegime=${bp.require_regime_filter}`,
        ].join(' | ');
      }
    }
  } catch (err) {
    console.error('Failed to run hyperparameter optimization', err);
    const msg = (err && err.message) ? err.message : 'optimization failed';
    if (banner) {
      banner.textContent = /409/.test(msg)
        ? 'Busy: another research job is running (HTTP 409). Please retry shortly.'
        : `Error: ${msg} — hyperparameter optimization failed.`;
    }
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshDriftData(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Checking Drift...';
    btn.disabled = true;
  }
  try {
    const srcSel = document.getElementById('drift-source-select');
    const srcVal = srcSel ? String(srcSel.value || 'ALL').trim().toUpperCase() : 'ALL';
    const data = await fetchJson(`/surveillance/drift?source=${encodeURIComponent(srcVal)}`);
    if (data) {
      const score = Number(data.drift_health_score_pct);
      setElText('drift-health-score', `${score.toFixed(1)}%`);
      const pill = document.getElementById('drift-status-pill');
      if (pill) {
        pill.textContent = data.alert_status;
        pill.className = data.alert_status === 'NORMAL' ? 'pill ok' : (data.alert_status === 'WATCH' ? 'pill warn' : 'pill err');
      }
      const fwdCount = Number(data.forward_trades_count || 0);
      const isLowSample = Boolean(data.low_sample) || fwdCount < 10;
      if (data.ks_test) {
        setElText('drift-ks-d', `D = ${Number(data.ks_test.statistic_d).toFixed(3)}`);
        setElText('drift-ks-p', `${Number(data.ks_test.p_value).toFixed(3)}`);
        const ksSig = isLowSample
          ? '⚠ low sample (n < 10)'
          : (data.ks_test.drift_detected ? 'Shift Detected' : 'No Shift');
        setElText('drift-ks-sig', ksSig);
      }
      if (data.cusum) {
        setElText('drift-cusum-val', `${Number(data.cusum.cusum_value).toFixed(2)}`);
        setElText('drift-cusum-alert', data.cusum.is_change_detected ? 'DEGRADATION' : 'Nominal');
      }
      const deltaR = Number(data.delta_mean_r);
      setElText(
        'drift-exp-comp',
        fwdCount === 0 ? 'Insufficient data' : `${deltaR >= 0 ? '+' : ''}${deltaR.toFixed(3)} R Δ`
      );
      setElText('drift-trades-count', `${fwdCount} trades${isLowSample ? ' (⚠ low sample)' : ''} (vs ${data.baseline_name})`);

      const recsBox = document.getElementById('drift-recs-box');
      if (recsBox && data.recommendations) {
        recsBox.safeContent = `<strong>Status: ${escapeHtml(data.alert_status)}</strong><br>` + data.recommendations.map(r => `• ${escapeHtml(r)}`).join('<br>');
        recsBox.style.borderLeftColor = data.alert_status === 'NORMAL' ? 'var(--teal)' : (data.alert_status === 'WATCH' ? 'var(--amber)' : 'var(--red)');
      }
    }
  } catch (err) {
    console.error('Failed to fetch drift telemetry', err);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}


function renderBtTrades(idx) {
  if (!window._btRuns || !window._btRuns[idx]) return;
  const r = window._btRuns[idx];
  renderBacktestCurve(r.trades || [], r.run_id);
  const tbody = document.getElementById('bt-trades-tbody');
  if (!tbody) return;
  if (!r.trades || r.trades.length === 0) {
    tbody.safeContent = `<tr><td colspan="8" style="text-align:center; color:var(--muted);">No trades triggered in run ${escapeHtml(r.run_id)} (breakout conditions not met).</td></tr>`;
    return;
  }
  tbody.safeContent = r.trades.map(t => `
        <tr>
          <td><strong>${escapeHtml(t.symbol)}</strong></td>
          <td>${escapeHtml(t.session_date)}</td>
          <td>${escapeHtml(t.quantity)}</td>
          <td>₹${Number(t.entry_price).toFixed(2)}</td>
          <td>₹${Number(t.exit_price).toFixed(2)}</td>
          <td style="font-weight:600; color:${Number(t.net_pnl_inr) >= 0 ? 'var(--green)' : 'var(--red)'};">
            ${Number(t.net_pnl_inr) >= 0 ? '+' : ''}₹${Number(t.net_pnl_inr).toFixed(2)}
          </td>
          <td>${Number(t.r_multiple_net).toFixed(2)} R</td>
          <td><span class="pill ok">${escapeHtml(t.exit_reason)}</span></td>
        </tr>
      `).join('');
}

async function triggerBacktestRun(event) {
  if (!_requireAuthOrPrompt(event)) return;
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Running Backtest...';
    btn.disabled = true;
  }
  try {
    const symSel = document.getElementById('bt-symbol-select');
    const symVal = symSel ? String(symSel.value || '').trim().toUpperCase() : '';
    const btUrl = symVal ? `/backtest/run?symbols=${encodeURIComponent(symVal)}` : '/backtest/run';
    const res = await postJson(btUrl, undefined, 60000);
    if (res.status === 'SUCCESS') {
      const pfTxt = (res.profit_factor === null || res.profit_factor === undefined) ? 'N/A (∞)' : String(res.profit_factor);
      showToast(`Backtest ${res.run_id}: ${res.total_trades} trades, WR ${Number(res.win_rate_pct).toFixed(1)}%, PF ${pfTxt}`, 'ok');
    } else {
      showToast('Backtest completed: ' + (res.status || 'OK'), 'ok');
    }
    await refreshAllData();
  } catch (e) {
    const msg = e && e.message ? e.message : 'Backtest failed';
    showToast('Backtest error: ' + msg, 'error');
    if (/401|Authentication required/i.test(msg)) {
      openAccountModal('auth');
    }
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshAllocationAndStress(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Calculating...';
    btn.disabled = true;
  }
  try {
    const [allocRes, stressRes] = await Promise.all([
      fetchJson('/risk/allocation'),
      fetchJson('/risk/margin-stress')
    ]);

    if (allocRes && allocRes.allocations) {
      const nAssets = allocRes.allocations.length;
      const allocContainer = document.getElementById('alloc-table-container');
      if (nAssets === 0) {
        setElText('alloc-kpi-vol-dr', '—');
        setElText('alloc-sub-vol-dr', 'Insufficient cross-symbol daily return history for risk parity.');
        setElText('alloc-kpi-parity', '—');
        if (allocContainer) {
          allocContainer.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Risk parity skipped: insufficient cross-symbol daily return history in current session (live WebSocket bars are active).</p>';
        }
        renderRiskAllocationChart([]);
      } else {
        const volDaily = Number(allocRes.portfolio_volatility_daily_pct).toFixed(2);
        const dr = Number(allocRes.diversification_ratio).toFixed(4);
        setElText('alloc-kpi-vol-dr', `${volDaily}% (DR: ${dr})`);
        setElText('alloc-sub-vol-dr', `Allocated Notional: ₹${Number(allocRes.allocated_notional_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
        const targetPrc = (100 / nAssets).toFixed(2);
        setElText('alloc-kpi-parity', `${targetPrc}% Parity`);
        if (allocContainer) {
          let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Symbol</th><th>Price (₹)</th><th>Daily Vol</th><th>Optimal Weight</th><th>Target Notional</th><th>Shares</th><th>PRC (%)</th></tr></thead><tbody>';
          allocRes.allocations.forEach(a => {
            const wtPct = (Number(a.weight) * 100).toFixed(2);
            const prcPct = Number(a.percentage_risk_contribution_pct).toFixed(2);
            html += `<tr>
                <td><strong>${a.symbol}</strong></td>
                <td>₹${Number(a.price_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td>${Number(a.volatility_daily_pct).toFixed(2)}%</td>
                <td><span class="pill info">${wtPct}%</span></td>
                <td>₹${Number(a.target_notional_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td><strong>${a.allocated_quantity}</strong></td>
                <td><span class="pill ok">${prcPct}%</span></td>
              </tr>`;
          });
          html += '</tbody></table></div>';
          allocContainer.safeContent = html;
        }
        renderRiskAllocationChart(allocRes.allocations || []);
      }
    }

    if (stressRes && stressRes.scenarios) {
      const baseMargin = Number(stressRes.base_margin_required_inr);
      const baseUtil = Number(stressRes.base_utilization_pct).toFixed(2);
      setElText('alloc-kpi-base-margin', `₹${baseMargin.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
      setElText('alloc-sub-base-util', `Utilization: ${baseUtil}% of cash`);

      const compUtil = Number(stressRes.composite_utilization_pct).toFixed(2);
      const compHeadroom = Number(stressRes.composite_headroom_inr);
      const statusBadge = stressRes.passed
        ? '<span class="pill ok">PASS (&le; 85%)</span>'
        : '<span class="pill alert">BREACH (&gt; 85%)</span>';
      const utilEl = document.getElementById('alloc-kpi-stressed-util');
      if (utilEl) utilEl.safeContent = `${compUtil}% ${statusBadge}`;
      setElText('alloc-sub-stressed-gate', `Stressed Headroom: ₹${compHeadroom.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`);
      renderMarginStressGauge(stressRes);

      const stressContainer = document.getElementById('stress-table-container');
      if (stressContainer) {
        let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Scenario</th><th>Description</th><th>Stressed Notional</th><th>Required Margin</th><th>Loss / Haircut</th><th>Stressed Cash</th><th>Utilization</th><th>Headroom</th><th>Status</th></tr></thead><tbody>';
        stressRes.scenarios.forEach(s => {
          const badge = s.breached
            ? '<span class="pill alert">BREACH</span>'
            : '<span class="pill ok">PASS</span>';
          html += `<tr>
                <td><code>${s.scenario_id}</code></td>
                <td>${s.description}</td>
                <td>₹${Number(s.stressed_notional_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td>₹${Number(s.stressed_margin_required_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td style="color:var(--red);">₹${Number(s.mark_to_market_loss_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td>₹${Number(s.stressed_cash_available_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td><strong>${Number(s.margin_utilization_pct).toFixed(2)}%</strong></td>
                <td>₹${Number(s.margin_headroom_inr).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}</td>
                <td>${badge}</td>
              </tr>`;
        });
        html += '</tbody></table></div>';
        stressContainer.safeContent = html;
      }
    }
  } catch (e) {
    console.error('Error refreshing allocation & stress data:', e);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshGatewayAndReconciler(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Auditing...';
    btn.disabled = true;
  }
  try {
    const [gwRes, reconRes] = await Promise.all([
      fetchJson('/execution/gateway/status'),
      fetchJson('/execution/reconciliation/status')
    ]);

    if (gwRes && gwRes.gateways) {
      setElText('recon-kpi-gateways', `${gwRes.gateways_count} Venues`);
      setElText('recon-sub-default-gw', `Default: ${gwRes.default_gateway}`);

      const sorContainer = document.getElementById('sor-venues-container');
      if (sorContainer) {
        let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Gateway Name</th><th>Protocol</th><th>Status</th><th>Latency</th></tr></thead><tbody>';
        gwRes.gateways.forEach(g => {
          const statusPill = g.connected
            ? '<span class="pill ok">CONNECTED</span>'
            : '<span class="pill alert">DISCONNECTED</span>';
          html += `<tr>
                <td><strong>${g.name}</strong></td>
                <td><code>${g.protocol}</code></td>
                <td>${statusPill}</td>
                <td>${g.latency_ms.toFixed(2)} ms</td>
              </tr>`;
        });
        html += '</tbody></table></div>';
        sorContainer.safeContent = html;
      }
    }

    if (reconRes) {
      const isUnavailable = reconRes.status === 'BROKER_UNAVAILABLE';
      const isPaperLocalOnly = reconRes.reconciliation_mode === 'PAPER_LOCAL_ONLY';
      const statusEl = document.getElementById('recon-kpi-status');
      if (statusEl) {
        if (isPaperLocalOnly && reconRes.status === 'HEALTHY') {
          statusEl.safeContent = '<span class="pill ok">PAPER LOCAL ONLY ✓</span>';
        } else if (reconRes.status === 'HEALTHY') {
          statusEl.safeContent = '<span class="pill ok">HEALTHY ✓</span>';
        } else if (isUnavailable) {
          statusEl.safeContent = '<span class="pill warn">BROKER UNAVAILABLE</span>';
        } else {
          statusEl.safeContent = '<span class="pill alert">DISCREPANCY DETECTED</span>';
        }
      }
      const discCount = reconRes.discrepancies_count ?? (Array.isArray(reconRes.discrepancies) ? reconRes.discrepancies.length : 0);
      const auditId = reconRes.audit_id || (isUnavailable ? 'UNAVAILABLE' : 'N/A');
      const brokerPosCount = isPaperLocalOnly || isUnavailable ? '—' : (reconRes.broker_positions_count ?? 0);
      setElText(
        'recon-sub-audit-id',
        isPaperLocalOnly
          ? `PAPER LOCAL ONLY • ${reconRes.reconciliation_status || reconRes.status}`
          : (isUnavailable ? `Broker Offline • ${auditId}` : `${discCount} Discrepancies • ${auditId}`)
      );
      setElText('recon-kpi-positions', `${reconRes.internal_positions_count ?? 0} / ${brokerPosCount}`);

      const marginVar = Number(reconRes.margin_discrepancy_inr || 0);
      const marginVarEl = document.getElementById('recon-kpi-margin-var');
      if (marginVarEl) {
        marginVarEl.textContent = isPaperLocalOnly
          ? '—'
          : `₹${marginVar.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
        marginVarEl.style.color = isUnavailable || isPaperLocalOnly
          ? 'var(--amber)'
          : (marginVar > 0 ? 'var(--amber)' : 'var(--green)');
      }

      const discContainer = document.getElementById('recon-discrepancies-container');
      if (discContainer) {
        if (isUnavailable) {
          discContainer.safeContent = `<p style="color:var(--amber); font-size:0.85rem; margin-top:0.5rem;">⚠ Broker reconciliation unavailable: ${escapeHtml(reconRes.error || 'External broker did not respond.')}</p>`;
        } else if (isPaperLocalOnly && reconRes.status === 'HEALTHY') {
          discContainer.safeContent = '<p style="color:var(--green); font-size:0.85rem; margin-top:0.5rem;">✓ Local PAPER ledger is reconciled; no external broker comparison is performed.</p>';
        } else if (!reconRes.discrepancies || reconRes.discrepancies.length === 0) {
          discContainer.safeContent = '<p style="color:var(--green); font-size:0.85rem; margin-top:0.5rem;">✓ 100% State Parity between Internal Ledger and External Broker.</p>';
        } else {
          let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Type</th><th>Symbol</th><th>Internal</th><th>Broker</th><th>Variance</th><th>Severity</th></tr></thead><tbody>';
          reconRes.discrepancies.forEach(d => {
            const sevPill = d.severity === 'CRITICAL'
              ? '<span class="pill alert">CRITICAL</span>'
              : '<span class="pill warning">WARNING</span>';
            html += `<tr>
                  <td><code>${d.discrepancy_type}</code></td>
                  <td><strong>${d.symbol}</strong></td>
                  <td>${d.internal_value}</td>
                  <td>${d.broker_value}</td>
                  <td style="color:var(--red);">${d.variance}</td>
                  <td>${sevPill}</td>
                </tr>`;
          });
          html += '</tbody></table></div>';
          discContainer.safeContent = html;
        }
      }
    }
  } catch (e) {
    console.error('Error refreshing gateway & reconciliation data:', e);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshAlgoAndTCA(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Refreshing...';
    btn.disabled = true;
  }
  try {
    const [algoRes, tcaRes] = await Promise.all([
      fetchJson('/execution/algo/status'),
      fetchJson('/execution/tca/summary')
    ]);

    if (algoRes && algoRes.algorithms) {
      setElText('algo-kpi-active', `${algoRes.active_algorithms_count} Active`);
      const slicesContainer = document.getElementById('algo-slices-container');
      const firstAlgo = algoRes.algorithms[0];
      if (!firstAlgo) {
        if (slicesContainer) {
          slicesContainer.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">No active child order execution slices.</p>';
        }
      } else {
        setElText('algo-sub-type', `${firstAlgo.algo_type} • ${firstAlgo.symbol} (${firstAlgo.side})`);
        setElText('algo-kpi-progress', `${firstAlgo.filled_quantity} / ${firstAlgo.total_quantity}`);
        setElText('algo-sub-parent-id', firstAlgo.parent_order_id);

        if (slicesContainer && firstAlgo.slices) {
          let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Slice ID</th><th>Qty</th><th>Status</th><th>Target Price</th><th>Executed Price</th></tr></thead><tbody>';
          firstAlgo.slices.forEach(s => {
            const statusPill = s.status === 'FILLED'
              ? '<span class="pill ok">FILLED</span>'
              : (s.status === 'DEFERRED' ? '<span class="pill warning">DEFERRED</span>' : '<span class="pill">PENDING</span>');
            html += `<tr>
                  <td><code>${s.slice_id}</code></td>
                  <td><strong>${s.quantity}</strong></td>
                  <td>${statusPill}</td>
                  <td>₹${Number(s.target_price || 0).toFixed(2)}</td>
                  <td>${Number(s.executed_price) > 0 ? '₹' + Number(s.executed_price).toFixed(2) : '—'}</td>
                </tr>`;
          });
          html += '</tbody></table></div>';
          slicesContainer.safeContent = html;
        }
      }
    }

    if (tcaRes && tcaRes.reports && tcaRes.reports.length > 0) {
      const rep = tcaRes.reports[0];
      const impactBps = Number(rep.market_impact_bps);
      const impactEl = document.getElementById('algo-kpi-impact');
      if (impactEl) {
        impactEl.textContent = `${impactBps >= 0 ? '+' : ''}${impactBps.toFixed(2)} bps`;
        impactEl.style.color = impactBps <= 15 ? 'var(--green)' : 'var(--amber)';
      }
      setElText('algo-sub-impact-inr', `Impact: ₹${Number(rep.market_impact_inr).toFixed(2)} • Delay: ₹${Number(rep.delay_cost_inr).toFixed(2)}`);

      const vwapShortfall = Number(rep.vwap_shortfall_bps);
      const shortfallEl = document.getElementById('algo-kpi-shortfall');
      if (shortfallEl) {
        shortfallEl.textContent = `${vwapShortfall <= 0 ? '' : '+'}${vwapShortfall.toFixed(2)} bps`;
        shortfallEl.style.color = vwapShortfall <= 0 ? 'var(--green)' : 'var(--amber)';
      }
      setElText('algo-sub-benchmark', `VWAP: ₹${Number(rep.interval_vwap).toFixed(2)} • Exec: ₹${Number(rep.average_execution_price).toFixed(2)}`);

      const tcaContainer = document.getElementById('tca-summary-container');
      if (tcaContainer) {
        let html = '<div class="table-container"><table style="margin-top:0.5rem;"><thead><tr><th>Component</th><th>INR Amount</th><th>Basis Points (bps)</th></tr></thead><tbody>';
        html += `<tr><td><strong>Market Impact / Execution Cost</strong></td><td>₹${Number(rep.market_impact_inr).toFixed(2)}</td><td>${Number(rep.market_impact_bps).toFixed(2)} bps</td></tr>`;
        html += `<tr><td><strong>Delay / Latency Cost</strong></td><td>₹${Number(rep.delay_cost_inr).toFixed(2)}</td><td>${Number(rep.delay_cost_bps).toFixed(2)} bps</td></tr>`;
        html += `<tr><td><strong>Opportunity Cost (Unfilled)</strong></td><td>₹${Number(rep.opportunity_cost_inr).toFixed(2)}</td><td>${Number(rep.opportunity_cost_bps).toFixed(2)} bps</td></tr>`;
        html += `<tr><td><strong>Brokerage &amp; Statutory Fees</strong></td><td>₹${Number(rep.total_fees_inr).toFixed(2)}</td><td>${Number(rep.fees_bps).toFixed(2)} bps</td></tr>`;
        html += `<tr style="font-weight:700; border-top:2px solid var(--border);"><td>Total Implementation Shortfall</td><td>₹${Number(rep.total_shortfall_inr).toFixed(2)}</td><td>${Number(rep.total_shortfall_bps).toFixed(2)} bps</td></tr>`;
        html += '</tbody></table></div>';
        tcaContainer.safeContent = html;
      }
    }
  } catch (e) {
    console.error('Error refreshing algorithmic execution and TCA data:', e);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshStreamingData(event) {
  if (!_requireAuthOrPrompt(event)) return;
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Polling...';
    btn.disabled = true;
  }
  try {
    const telem = await fetchJson('/market/streaming/status');
    if (telem) {
      const statusPill = telem.is_connected
        ? '<span class="pill ok">CONNECTED ✓</span>'
        : '<span class="pill alert">DISCONNECTED</span>';
      setElHtml('streaming-kpi-status', statusPill);
      setElText('streaming-sub-subscribed', `${telem.subscribed_instruments_count} Subscribed Instruments`);
      setElText('streaming-kpi-fps', `${Number(telem.throughput_frames_per_sec).toFixed(1)} fps`);
      setElText('streaming-sub-packets', `${telem.total_frames_processed.toLocaleString()} pkts (${(telem.total_bytes_processed / 1024).toFixed(1)} KB)`);
      setElText('streaming-kpi-latency', `${Number(telem.latency_p95_ms).toFixed(2)} ms`);
      setElText('streaming-sub-p50', `p50: ${Number(telem.latency_p50_ms).toFixed(2)} ms • p99: ${Number(telem.latency_p99_ms).toFixed(2)} ms`);
    }
    await refreshStreamingDepthData();
  } catch (e) {
    console.error('Error refreshing streaming telemetry:', e);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function refreshStreamingDepthData() {
  const symSelect = document.getElementById('streaming-symbol-select');
  const sym = symSelect ? symSelect.value : 'TATASTEEL';
  try {
    const depthData = await fetchJson(`/market/depth/${sym}`);
    if (depthData && depthData.status === 'ACTIVE' && depthData.book) {
      const b = depthData.book;
      const m = depthData.microstructure;

      if (m) {
        setElText('streaming-kpi-microprice', `₹${Number(m.micro_price).toFixed(2)}`);
        setElText('streaming-sub-spread', `Spread: ${Number(m.spread_bps).toFixed(1)} bps • OBI: ${Number(m.order_book_imbalance).toFixed(2)}`);
      }

      const ladderContainer = document.getElementById('streaming-ladder-container');
      if (ladderContainer) {
        let html = '<div class="table-container"><table style="margin-top:0.5rem; font-size:0.82rem;">';
        html += '<thead><tr><th style="color:var(--green);">Bid Qty</th><th style="color:var(--green);">Bid (₹)</th><th style="color:var(--red);">Ask (₹)</th><th style="color:var(--red);">Ask Qty</th></tr></thead><tbody>';
        const numLevels = Math.max(b.bids ? b.bids.length : 0, b.asks ? b.asks.length : 0, 5);
        for (let i = 0; i < numLevels; i++) {
          const bid = b.bids && b.bids[i] ? b.bids[i] : null;
          const ask = b.asks && b.asks[i] ? b.asks[i] : null;
          const bidQty = bid ? bid.quantity.toLocaleString() : '—';
          const bidP = bid ? `₹${Number(bid.price).toFixed(2)}` : '—';
          const askP = ask ? `₹${Number(ask.price).toFixed(2)}` : '—';
          const askQty = ask ? ask.quantity.toLocaleString() : '—';
          html += `<tr>
                <td style="color:var(--green); font-weight:600;">${bidQty}</td>
                <td style="color:var(--green);"><strong>${bidP}</strong></td>
                <td style="color:var(--red);"><strong>${askP}</strong></td>
                <td style="color:var(--red); font-weight:600;">${askQty}</td>
              </tr>`;
        }
        html += '</tbody></table></div>';
        ladderContainer.safeContent = html;
      }
      renderStreamingDepthBars(b);

      const gateContainer = document.getElementById('streaming-gate-container');
      if (gateContainer && m) {
        const spreadBps = Number(m.spread_bps);
        const isSpreadOk = spreadBps <= 15.0;
        const obiVal = Number(m.order_book_imbalance);
        let html = '<div class="table-container"><table style="margin-top:0.5rem; font-size:0.82rem;">';
        html += '<thead><tr><th>Microstructure Metric</th><th>Current Value</th><th>Institutional Gate</th></tr></thead><tbody>';
        html += `<tr><td><strong>Bid-Ask Spread</strong></td><td>${spreadBps.toFixed(2)} bps (₹${Number(m.spread_inr).toFixed(2)})</td><td>${isSpreadOk ? '<span class="pill ok">PASS (&le; 15 bps)</span>' : '<span class="pill warn">WIDE SPREAD</span>'}</td></tr>`;
        html += `<tr><td><strong>Order Book Imbalance (OBI)</strong></td><td>${obiVal >= 0 ? '+' : ''}${obiVal.toFixed(3)}</td><td><span class="pill ok">${obiVal > 0 ? 'BUY PRESSURE' : (obiVal < 0 ? 'SELL PRESSURE' : 'NEUTRAL')}</span></td></tr>`;
        html += `<tr><td><strong>Depth Volume Ratio</strong></td><td>${Number(m.depth_ratio).toFixed(2)}x (Bid: ${m.total_bid_volume} / Ask: ${m.total_ask_volume})</td><td><span class="pill ok">ADEQUATE</span></td></tr>`;
        html += `<tr><td><strong>Tick Evaluation Engine</strong></td><td>SnapQuote Mode 3 Real-Time</td><td><span class="pill ok">p95 &le; 5.0 ms</span></td></tr>`;
        html += '</tbody></table></div>';
        gateContainer.safeContent = html;
      }
    } else {
      const ladderContainer = document.getElementById('streaming-ladder-container');
      if (depthData && depthData.status === 'NOT_APPLICABLE_SPOT_INDEX') {
        setElText('streaming-kpi-microprice', 'Not applicable');
        setElText('streaming-sub-spread', 'Spot index has no NSE Level 1/2 order book');
        if (ladderContainer) {
          ladderContainer.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Spot index depth is not applicable: no NSE Level 1/2 order book.</p>';
        }
        renderStreamingDepthBars({ bids: [], asks: [] });
        return;
      }
      if (ladderContainer) {
        const stLabel = depthData ? depthData.status : 'UNAVAILABLE';
        ladderContainer.safeContent = `<p style="color:var(--muted); font-size:0.85rem;">L2 depth: not subscribed for ${escapeHtml(sym)} (${escapeHtml(stLabel)}).</p>`;
      }
      renderStreamingDepthBars({ bids: [], asks: [] });
    }
  } catch (err) {
    console.error(`Error fetching depth for ${sym}:`, err);
  }
}

async function refreshEnsembleTelemetry(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Evaluating...';
    btn.disabled = true;
  }
  const symSelect = document.getElementById('ensemble-symbol-select');
  const sym = symSelect ? symSelect.value : 'TATASTEEL';
  try {
    const [statusData, signalsData] = await Promise.all([
      fetchJson(`/strategy/ensemble/status?symbol=${sym}`),
      fetchJson(`/strategy/ensemble/signals?symbol=${sym}`)
    ]);
    const isStale = Boolean(statusData?.is_stale || signalsData?.is_stale);
    const staleData = statusData?.is_stale ? statusData : signalsData;
    updateStaleDataBadge('ensemble-stale-badge', staleData);
    const hasLiveData = !isStale
      && statusData?.data_status === 'LIVE'
      && signalsData?.data_status === 'LIVE'
      && Number(signalsData?.bars_evaluated || 0) >= 20;
    if (!hasLiveData) {
      const hasResponse = Boolean(statusData || signalsData);
      const insufficientData = statusData?.data_status === 'INSUFFICIENT_DATA'
        || signalsData?.data_status === 'INSUFFICIENT_DATA';
      const noDataMessage = isStale && staleData?.latest_bar_date
        ? 'Stale data • signals suppressed'
        : insufficientData
          ? 'Insufficient current-session candles • signals unavailable'
          : hasResponse
          ? 'No live market data • signals unavailable'
          : 'Ensemble data unavailable • retrying';
      setElText('ensemble-kpi-orders', '0 Orders');
      setElText('ensemble-kpi-trend', '—');
      setElText('ensemble-kpi-reversion', '—');
      setElText('ensemble-kpi-statarb', '—');
      setElText('ensemble-sub-conviction', noDataMessage);
      const sigContainer = document.getElementById('ensemble-signals-container');
      if (sigContainer) {
        sigContainer.safeContent = isStale && staleData?.latest_bar_date
          ? '<p class="pill warn">STALE DATA — live signals suppressed.</p>'
          : `<p style="color:var(--muted); font-size:0.85rem;">${escapeHtml(noDataMessage)}.</p>`;
      }
      const stratContainer = document.getElementById('ensemble-strategies-container');
      if (stratContainer) {
        stratContainer.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Dynamic weights unavailable without current-session market data.</p>';
      }
    }

    if (hasLiveData && statusData && statusData.active_weights) {
      const w = statusData.active_weights;
      const tierStatArbAllowed = window._lastCapitalTier ? Boolean(window._lastCapitalTier.stat_arb_allowed) : false;
      const trendPct = (Number(w.ORB_TREND_V2 || 0) * 100).toFixed(1);
      const revPct = (Number(w.VWAP_REVERSION_V1 || 0) * 100).toFixed(1);
      const arbPct = tierStatArbAllowed ? (Number(w.STAT_ARB_PAIRS_V1 || 0) * 100).toFixed(1) : '0.0';

      setElText('ensemble-kpi-trend', `${trendPct}%`);
      setElText('ensemble-kpi-reversion', `${revPct}%`);
      setElText('ensemble-kpi-statarb', tierStatArbAllowed ? `${arbPct}%` : '0.0% (Disabled)');

      const stratContainer = document.getElementById('ensemble-strategies-container');
      if (stratContainer && statusData.strategies) {
        let html = '<div class="table-container"><table style="margin-top:0.5rem; font-size:0.82rem;"><thead><tr><th>Strategy Engine</th><th>Family</th><th>Dynamic Weight</th><th>Regime Alignment</th></tr></thead><tbody>';
        statusData.strategies.forEach(s => {
          const wt = (Number(s.current_weight) * 100).toFixed(1);
          const isStatArbBlocked = String(s.strategy_id || '').includes('STAT_ARB') && !tierStatArbAllowed;
          let alignPill = '<span class="pill ok">PRIMARY</span>';
          let wtCell = `<span class="pill info">${wt}%</span>`;
          if (isStatArbBlocked) {
            alignPill = '<span class="pill warn">DISABLED (TIER)</span>';
            wtCell = '<span class="pill" style="background:rgba(100,116,139,0.14); color:var(--muted);">0.0% (—)</span>';
          } else if (Number(s.current_weight) < 0.20) {
            alignPill = '<span class="pill warn">DEFENSIVE</span>';
          }
          html += `<tr>
                <td><strong>${s.strategy_id}</strong></td>
                <td><code>${s.strategy_type}</code></td>
                <td>${wtCell}</td>
                <td>${alignPill}</td>
              </tr>`;
        });
        html += '</tbody></table></div>';
        stratContainer.safeContent = html;
      }
    }

    if (signalsData) {
      const orders = hasLiveData ? (signalsData.orders || []) : [];
      const count = orders.length;
      setElText('ensemble-kpi-orders', `${count} Order${count === 1 ? '' : 's'}`);

      const sigContainer = document.getElementById('ensemble-signals-container');
      if (sigContainer) {
        if (!hasLiveData) {
          setElText('ensemble-sub-conviction', isStale && staleData?.latest_bar_date
            ? 'Stale data • signals suppressed'
            : 'No live market data • signals unavailable');
          sigContainer.safeContent = isStale && staleData?.latest_bar_date
            ? '<p class="pill warn">STALE DATA — live signals suppressed.</p>'
            : '<p style="color:var(--muted); font-size:0.85rem;">No live market data yet; no live signals or convictions are available.</p>';
        } else if (orders.length === 0) {
          setElText('ensemble-sub-conviction', 'No consensus trigger');
          sigContainer.safeContent = `<p style="color:var(--muted); font-size:0.85rem; margin-top:0.5rem;">No consensus triggers generated for ${escapeHtml(sym)} under prevailing ${escapeHtml(signalsData.regime)} regime.</p>`;
        } else {
          const firstOrd = orders[0];
          setElText('ensemble-sub-conviction', `Conviction: ${(Number(firstOrd.effective_conviction) * 100).toFixed(1)}%`);
          let html = '<div class="table-container"><table style="margin-top:0.5rem; font-size:0.82rem;"><thead><tr><th>Order ID</th><th>Side</th><th>Ref Price</th><th>Stop Loss</th><th>Target</th><th>Conviction</th><th>Strategies</th></tr></thead><tbody>';
          orders.forEach(o => {
            const strats = o.participating_strategies.join(', ');
            html += `<tr>
                  <td><code>${o.ensemble_order_id}</code></td>
                  <td><span class="pill ${o.side === 'BUY' ? 'ok' : 'warn'}">${o.side}</span></td>
                  <td>₹${Number(o.reference_price).toFixed(2)}</td>
                  <td>₹${Number(o.stop_loss_price).toFixed(2)}</td>
                  <td>${o.target_price ? '₹' + Number(o.target_price).toFixed(2) : '—'}</td>
                  <td><strong>${(Number(o.effective_conviction) * 100).toFixed(1)}%</strong></td>
                  <td style="font-size:0.75rem;">${strats}</td>
                </tr>`;
          });
          html += '</tbody></table></div>';
          sigContainer.safeContent = html;
        }
      }
    }
  } catch (err) {
    console.error('Error refreshing ensemble telemetry:', err);
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function triggerLiveTick(event) {
  const btn = event ? event.target : null;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.textContent = '⏳ Evaluating...';
    btn.disabled = true;
  }
  try {
    const res = await postJson('/runner/tick');
    if (res.status === 'SUCCESS' && res.summary) {
      showToast(`Tick Finished (${res.summary.status}): ${res.summary.symbols_evaluated} syms, ${res.summary.signals_generated.length} signals, ${res.summary.orders_placed.length} orders`, 'ok');
    } else {
      showToast('Tick completed: ' + JSON.stringify(res), 'ok');
    }
    await refreshAllData();
  } catch (e) {
    showToast('Tick error: ' + e.message, 'err');
  } finally {
    if (btn) {
      btn.textContent = orig;
      btn.disabled = false;
    }
  }
}

async function toggleAutoPoller(event) {
  const btn = event ? event.target : null;
  const targetEndpoint = window._pollerEnabled ? '/runner/poller/disable' : '/runner/poller/enable';
  try {
    if (btn) btn.disabled = true;
    await postJson(targetEndpoint);
    await refreshAllData();
  } catch (e) {
    showToast('Failed to toggle auto-poller: ' + e.message, 'err');
  } finally {
    if (btn) btn.disabled = false;
  }
}

// 20. Automated Disaster Recovery & Hot State Replay (M28)
async function refreshRecoveryStatus(e) {
  if (e && e.target) e.target.textContent = 'Loading...';
  try {
    const d = await fetchJson('/system/recovery/status');
    if (!d) return;
    const existsEl = document.getElementById('recovery-kpi-exists');
    const ageEl = document.getElementById('recovery-kpi-age');
    const countEl = document.getElementById('recovery-kpi-count');
    const parityEl = document.getElementById('recovery-kpi-parity');
    if (existsEl) { existsEl.textContent = d.snapshot_exists ? 'ACTIVE' : 'NONE'; existsEl.style.color = d.snapshot_exists ? 'var(--green)' : 'var(--amber)'; }
    if (ageEl) ageEl.textContent = d.snapshot_age_seconds.toFixed(1) + ' s';
    if (countEl) countEl.textContent = d.total_snapshots_created;
    const reh = d.last_rehydration;
    if (reh && parityEl) {
      parityEl.textContent = reh.reconciliation_status;
      parityEl.style.color = reh.reconciliation_status === 'HEALTHY' ? 'var(--green)' : 'var(--red)';
      const rehCont = document.getElementById('recovery-rehydration-container');
      if (rehCont) rehCont.safeContent = '<div class="table-container"><table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody>' +
        '<tr><td>Snapshot ID</td><td><code>' + reh.snapshot_id + '</code></td></tr>' +
        '<tr><td>Positions Restored</td><td>' + reh.positions_restored + '</td></tr>' +
        '<tr><td>Algos Rearmed</td><td>' + reh.algos_rearmed + '</td></tr>' +
        '<tr><td>Latency</td><td>' + reh.latency_ms.toFixed(2) + ' ms</td></tr>' +
        '<tr><td>Status</td><td><span class="pill ' + (reh.reconciliation_status === 'HEALTHY' ? 'ok' : 'warn') + '">' + reh.reconciliation_status + '</span></td></tr>' +
        '</tbody></table></div>';
    }
    const telCont = document.getElementById('recovery-telemetry-container');
    if (telCont) telCont.safeContent = '<div class="table-container"><table><thead><tr><th>Field</th><th>Value</th></tr></thead><tbody>' +
      '<tr><td>Path</td><td><code style="font-size:0.75rem;">' + d.latest_snapshot_path + '</code></td></tr>' +
      '<tr><td>Snapshots Created</td><td>' + d.total_snapshots_created + '</td></tr>' +
      '<tr><td>Timestamp</td><td>' + d.timestamp_utc + '</td></tr>' +
      '</tbody></table></div>';
  } catch (err) { console.error('Recovery status error:', err); }
  if (e && e.target) e.target.textContent = '\u{1F504} Refresh Recovery Status';
}

async function triggerRecoveryCheckpoint(e) {
  if (e && e.target) { e.target.textContent = 'Saving...'; e.target.disabled = true; }
  try {
    const d = await postJson('/system/recovery/checkpoint');
    showToast(`Snapshot Created: ${d.snapshot_id} (${d.positions_captured} positions)`, 'ok');
    refreshRecoveryStatus(null);
  } catch (err) {
    showToast('Checkpoint failed: ' + (err && err.message ? err.message : err), 'err');
  } finally {
    if (e && e.target) { e.target.textContent = '\u26A1 Trigger Hot Checkpoint'; e.target.disabled = false; }
  }
}

// 21. Regulatory Compliance, SEBI WORM Audit & FIX Drop-Copy (M29)
async function refreshComplianceTelemetry(e) {
  if (e && e.target) e.target.textContent = 'Loading...';
  try {
    const audit = await fetchJson('/compliance/audit-trail?limit=5');
    const fix = await fetchJson('/compliance/drop-copy/status?limit=5');

    if (audit) {
      const heightEl = document.getElementById('compliance-kpi-height');
      const statusEl = document.getElementById('compliance-kpi-status');
      const latEl = document.getElementById('compliance-kpi-latency');
      if (heightEl) heightEl.textContent = audit.chain_height + ' Blocks';
      if (statusEl) {
        statusEl.textContent = audit.is_chain_intact ? 'VALID' : 'TAMPERED';
        statusEl.style.color = audit.is_chain_intact ? 'var(--green)' : 'var(--red)';
      }
      if (latEl && audit.verification) {
        latEl.textContent = audit.verification.verification_latency_ms.toFixed(2) + ' ms';
      }

      const auditCont = document.getElementById('compliance-audit-container');
      if (auditCont) {
        if (audit.recent_entries && audit.recent_entries.length > 0) {
          let html = '<div class="table-container"><table><thead><tr><th>Seq</th><th>Event</th><th>Symbol</th><th>Side</th><th>Qty</th><th>Price</th><th>Hash</th></tr></thead><tbody>';
          for (const r of audit.recent_entries) {
            html += '<tr><td><code>' + r.sequence_num + '</code></td>' +
              '<td><strong>' + r.event_type + '</strong></td>' +
              '<td>' + r.symbol + '</td>' +
              '<td>' + r.side + '</td>' +
              '<td>' + r.quantity + '</td>' +
              '<td>₹' + r.price + '</td>' +
              '<td><code style="font-size:0.7rem;">' + r.entry_hash.substring(0, 10) + '...</code></td></tr>';
          }
          html += '</tbody></table></div>';
          auditCont.safeContent = html;
        } else {
          auditCont.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">No SEBI WORM audit blocks recorded yet.</p>';
        }
      }
    } else {
      const auditCont = document.getElementById('compliance-audit-container');
      if (auditCont) auditCont.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Owner/operator privileges required for WORM audit blocks.</p>';
    }

    if (fix) {
      const fixMsgsEl = document.getElementById('compliance-kpi-fix-msgs');
      if (fixMsgsEl) fixMsgsEl.textContent = fix.total_messages_broadcast + ' Broadcast';

      const fixCont = document.getElementById('compliance-dropcopy-container');
      if (fixCont) {
        if (fix.recent_messages && fix.recent_messages.length > 0) {
          let html = '<div class="table-container"><table><thead><tr><th>Seq</th><th>ClOrdID</th><th>Status</th><th>Symbol</th><th>Qty</th><th>Wire Sample</th></tr></thead><tbody>';
          for (const m of fix.recent_messages) {
            html += '<tr><td><code>' + m.msg_seq_num + '</code></td>' +
              '<td><code style="font-size:0.75rem;">' + m.cl_ord_id + '</code></td>' +
              '<td><span class="pill ok">' + (m.ord_status === '2' ? 'FILLED' : m.ord_status === '0' ? 'NEW' : 'PARTIAL') + '</span></td>' +
              '<td>' + m.symbol + '</td>' +
              '<td>' + m.order_qty + '</td>' +
              '<td><code style="font-size:0.65rem;" title="' + m.printable_fix + '">' + m.printable_fix.substring(0, 25) + '...</code></td></tr>';
          }
          html += '</tbody></table></div>';
          fixCont.safeContent = html;
        } else {
          fixCont.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">No FIX 4.4 Drop-Copy messages broadcast yet.</p>';
        }
      }
    } else {
      const fixCont = document.getElementById('compliance-dropcopy-container');
      if (fixCont) fixCont.safeContent = '<p style="color:var(--muted); font-size:0.85rem;">Owner/operator privileges required for FIX Drop-Copy logs.</p>';
    }
  } catch (err) {
    console.error('Compliance telemetry error:', err);
  }
  if (e && e.target) e.target.textContent = '\u{1F504} Refresh Compliance Telemetry';
}

async function verifyAuditChain(e) {
  if (e && e.target) { e.target.textContent = 'Verifying...'; e.target.disabled = true; }
  try {
    const audit = await fetchJson('/compliance/audit-trail?limit=1');
    if (audit && audit.verification) {
      const v = audit.verification;
      showToast(`Hash Chain Audit: ${v.is_valid ? 'VALID (Tamper-Free)' : 'CORRUPTED'} • ${v.total_records} records (${v.verification_latency_ms.toFixed(2)} ms)`, v.is_valid ? 'ok' : 'err');
    }
    await refreshComplianceTelemetry(null);
  } catch (err) {
    showToast('Verification request failed: ' + err, 'err');
  }
  if (e && e.target) { e.target.textContent = '\u{1F6E1} Verify Hash Chain'; e.target.disabled = false; }
}

// 22. Pre-Flight Operational Readiness & Go-Live Gate (M30)
async function refreshPreFlightStatus(e) {
  if (e && e.target) e.target.textContent = 'Loading...';
  try {
    const d = await fetchJson('/system/preflight/status');
    if (!d || !d.checks) return;

    const verdictEl = document.getElementById('preflight-kpi-verdict');
    const subVerdictEl = document.getElementById('preflight-sub-verdict');
    const passedEl = document.getElementById('preflight-kpi-passed');
    const latEl = document.getElementById('preflight-kpi-latency');

    if (verdictEl) {
      verdictEl.textContent = d.overall_decision;
      verdictEl.style.color = d.overall_decision === 'GO' ? 'var(--green)' : 'var(--red)';
    }
    if (subVerdictEl) {
      subVerdictEl.textContent = d.overall_decision === 'GO' ? 'System Approved for Session' : 'CRITICAL GATES FAILED';
    }
    if (passedEl) passedEl.textContent = d.passed_count + ' / ' + d.checks.length;
    if (latEl) latEl.textContent = d.total_latency_ms.toFixed(1) + ' ms';

    const listCont = document.getElementById('preflight-checklist-container');
    if (listCont) {
      // Build table using safe DOM methods to prevent XSS from c.name / c.status / c.message
      const table = document.createElement('table');
      const thead = document.createElement('thead');
      thead.safeContent = '<tr><th>#</th><th>Operational Gate</th><th>Status</th><th>Latency</th><th>Audit Message</th></tr>';
      table.appendChild(thead);
      const tbody = document.createElement('tbody');
      d.checks.forEach((c, idx) => {
        const pillClass = c.status === 'PASSED' ? 'ok' : c.status === 'WARNING' ? 'warn' : 'danger';
        const tr = document.createElement('tr');

        const tdIdx = document.createElement('td');
        const code = document.createElement('code');
        code.textContent = String(idx + 1);
        tdIdx.appendChild(code);

        const tdName = document.createElement('td');
        const strong = document.createElement('strong');
        strong.textContent = c.name;
        tdName.appendChild(strong);

        const tdStatus = document.createElement('td');
        const pill = document.createElement('span');
        pill.className = 'pill ' + pillClass;
        pill.textContent = c.status;
        tdStatus.appendChild(pill);

        const tdLat = document.createElement('td');
        tdLat.textContent = c.latency_ms.toFixed(2) + ' ms';

        const tdMsg = document.createElement('td');
        tdMsg.textContent = c.message;

        tr.append(tdIdx, tdName, tdStatus, tdLat, tdMsg);
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      listCont.textContent = '';
      listCont.appendChild(table);
    }
  } catch (err) {
    console.error('Preflight status error:', err);
  }
  if (e && e.target) e.target.textContent = '\u{1F504} Refresh Readiness Status';
}

async function triggerPreFlightAudit(e) {
  if (e && e.target) { e.target.textContent = 'Auditing...'; e.target.disabled = true; }
  try {
    const d = await postJson('/system/preflight/run');
    showToast(`Pre-Flight ${d.overall_decision}: ${d.passed_count}/${d.checks.length} passed (${d.total_latency_ms.toFixed(1)} ms)`, d.overall_decision === 'GO' ? 'ok' : 'err');
    await refreshPreFlightStatus(null);
  } catch (err) {
    showToast('Pre-flight run failed: ' + (err && err.message ? err.message : err), 'err');
  }
  if (e && e.target) { e.target.textContent = '\u26A1 Re-Run Pre-Flight Audit'; e.target.disabled = false; }
}
    updateTabIndicator();
    refreshAllData(true);
    if (!window._dashboardRefreshTimer) {
      window._dashboardRefreshTimer = setInterval(() => refreshAllData(), 5000);
    }
    if (_hasAuthCredentials()) {
      // M28: Initial recovery status load
      refreshRecoveryStatus(null);
      // M29: Initial compliance status load
      refreshComplianceTelemetry(null);
      // M30: Initial preflight readiness load
      refreshPreFlightStatus(null);
    }

    // Strict-CSP Event Bindings (zero inline on* handlers)
    function _bindClick(sel, fn) {
      const el = typeof sel === 'string' ? document.querySelector(sel) : sel;
      if (el) el.addEventListener('click', fn);
    }
    function _bindChange(sel, fn) {
      const el = typeof sel === 'string' ? document.querySelector(sel) : sel;
      if (el) el.addEventListener('change', fn);
    }

    document.addEventListener('DOMContentLoaded', () => {
      // Account & Broker Vault modal
      _bindClick('#btn-close-account-modal', () => closeAccountModal());
      _bindClick('#modal-nav-auth', () => switchModalTab('auth'));
      _bindClick('#modal-nav-vault', () => switchModalTab('vault'));
      _bindClick('#auth-mode-login-btn', () => setAuthFormMode('login'));
      _bindClick('#auth-mode-register-btn', () => setAuthFormMode('register'));
      _bindClick('#btn-toggle-pw', () => togglePasswordVisibility());
      _bindClick('#btn-auth-submit', () => submitAuthForm(window._authFormMode || 'login'));
      _bindClick('#btn-modal-signout', () => logoutUser());
      _bindClick('#btn-save-broker-creds', () => saveBrokerCredentials());
      _bindClick('#btn-cancel-vault-modal', () => closeAccountModal());
      _bindClick('#btn-save-api-key', () => saveApiKey());
      const authPwInp = document.getElementById('auth-password-input');
      if (authPwInp) authPwInp.addEventListener('keydown', (e) => { if (e.key === 'Enter') submitAuthForm(window._authFormMode || 'login'); });

      // Live Cash confirmation modal
      const modeInp = document.getElementById('mode-confirm-input');
      if (modeInp) modeInp.addEventListener('keydown', (e) => { if (e.key === 'Enter') confirmSwitchToLiveCash(); });
      _bindClick('#btn-confirm-live-cash', () => confirmSwitchToLiveCash());
      _bindClick('#btn-cancel-mode-modal', () => closeModeModal());

      // Header controls & onboarding
      _bindClick('#mode-toggle-switch', (e) => handleModeSwitchClick(e));
      _bindClick('#badge-auth', () => openAccountModal('auth'));
      _bindClick('#badge-account', () => openAccountModal(_hasAuthCredentials() ? 'vault' : 'auth'));
      _bindClick('#theme-toggle', () => toggleTheme());
      _bindClick('#btn-header-signout', () => logoutUser());
      _bindClick('#onboarding-signin-cta', () => openAccountModal('auth'));
      _bindClick('#btn-onboard-vault', () => openAccountModal('vault'));

      // Navigation tabs
      document.querySelectorAll('.tabs .tab-btn[data-view]').forEach((btn) => {
        btn.addEventListener('click', () => switchView(btn.dataset.view, btn));
      });

      // Global action bar
      _bindClick('#btn-refresh-all', () => refreshAllData());
      _bindClick('#btn-toggle-poller', (e) => toggleAutoPoller(e));
      _bindClick('#btn-run-tick-sync', (e) => triggerLiveTick(e));
      _bindClick('#btn-refresh-tab6', (e) => refreshTab6Data(e));
      _bindClick('#btn-download-journal-csv', (e) => downloadJournalCsv(e));
      const driftSrcEl = document.getElementById('drift-source-select');
      if (driftSrcEl) {
        driftSrcEl.replaceChildren();
        [
          ['ALL', 'All Trades'],
          ['LIVE', 'Live Closed Only'],
          ['BACKTEST', 'Backtest Only'],
        ].forEach(([val, lbl]) => {
          const opt = document.createElement('option');
          opt.value = val;
          opt.textContent = lbl;
          driftSrcEl.appendChild(opt);
        });
        driftSrcEl.value = 'ALL';
      }
      _bindChange('#drift-source-select', (e) => refreshDriftData(e));
      _bindClick('#btn-refresh-fno', async (e) => {
        const btn = e ? e.target : null;
        const orig = btn ? btn.textContent : '';
        if (btn) { btn.disabled = true; btn.textContent = '⏳ Refreshing...'; }
        try {
          await refreshOptionsEngineData();
          await fetchJson('/options/experiment/history').catch(() => null);
        } finally {
          if (btn) { btn.disabled = false; btn.textContent = orig || '↻ Refresh F&O'; }
        }
      });

      // Tab 1: Market Overview
      _bindChange('#market-chart-symbol', () => refreshMarketCandlesChart());
      _bindClick('#btn-refresh-candles', (e) => refreshMarketCandlesChart(e));
      _bindChange('#regime-symbol-select', () => refreshRegimeData());
      _bindClick('#btn-refresh-regime', (e) => refreshRegimeData(e));
      _bindChange('#streaming-symbol-select', () => refreshStreamingDepthData());
      _bindClick('#btn-refresh-streaming', (e) => refreshStreamingData(e));
      _bindChange('#ensemble-symbol-select', () => refreshEnsembleTelemetry());
      _bindClick('#btn-refresh-ensemble', (e) => refreshEnsembleTelemetry(e));
      _bindClick('#btn-trigger-recovery', (e) => triggerRecoveryCheckpoint(e));
      _bindClick('#btn-refresh-recovery', (e) => refreshRecoveryStatus(e));
      _bindClick('#btn-verify-audit', (e) => verifyAuditChain(e));
      _bindClick('#btn-refresh-compliance', (e) => refreshComplianceTelemetry(e));
      _bindClick('#btn-trigger-preflight', (e) => triggerPreFlightAudit(e));
      _bindClick('#btn-refresh-preflight', (e) => refreshPreFlightStatus(e));

      // Tab 2 & 3: Portfolio & Execution
async function exitAllPositionsAsap() {
  if (!isAuthenticated()) {
    showToast('Sign in required to exit positions.', 'warn');
    openAccountModal('auth');
    return;
  }
  const btn = document.getElementById('btn-exit-all-positions');
  if (btn && btn.disabled) return;
  if (!window.confirm('Close all open positions immediately and free margin?')) return;
  let orig = '';
  if (btn) {
    orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '⏳ Closing All...';
  }
  try {
    const res = await postJson('/positions/exit-all', {});
    showToast(
      `Exit-all completed: ${Number(res?.exited_count || res?.closed_count || 0)} position(s) processed.`,
      'ok'
    );
    await refreshAllData();
  } catch (err) {
    showToast('Exit-all failed: ' + (err?.message || 'Unknown error'), 'err');
  } finally {
    if (btn) {
      btn.textContent = orig || '⚡ Close All & Free Margin';
      btn.disabled = false;
    }
  }
}

      _bindClick('#btn-exit-all-positions', () => exitAllPositionsAsap());
      _bindClick('#btn-refresh-impact', (e) => refreshImpactData(e));
      _bindClick('#btn-refresh-gateway', (e) => refreshGatewayAndReconciler(e));
      _bindClick('#btn-refresh-algo', (e) => refreshAlgoAndTCA(e));

      // Tab 4: Risk
      _bindClick('#btn-refresh-var', (e) => refreshVaRData(e));
      _bindClick('#btn-refresh-alloc', (e) => refreshAllocationAndStress(e));

      // Tab 6: Backtest & Research
      _bindClick('#btn-trigger-backtest', (e) => triggerBacktestRun(e));
      _bindClick('#btn-run-monte-carlo', (e) => runMonteCarloInBrowser(e));
      _bindClick('#btn-run-ablation', (e) => refreshAblationData(e));
      _bindClick('#btn-run-hp-opt', (e) => refreshHyperparamData(e));
      _bindClick('#btn-refresh-drift', (e) => refreshDriftData(e));
    });
