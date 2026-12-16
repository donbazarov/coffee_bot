/* Crew Desk — самостоятельная регистрация, пошаговый вход по PIN и биометрия (WebAuthn). */
(function () {
  'use strict';

  const LAST_LOGIN_KEY = 'neft-last-login';
  const PENDING_POLL_MS = 10000;

  let runtimeCsrf = document.body.dataset.csrf || '';

  function escapeText(value) {
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[ch]);
  }

  function b64urlToBuf(raw) {
    const clean = String(raw || '').replace(/-/g, '+').replace(/_/g, '/');
    const pad = clean.length % 4 ? '='.repeat(4 - (clean.length % 4)) : '';
    const bin = atob(clean + pad);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
    return bytes;
  }

  function bufToB64url(buffer) {
    const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
    let bin = '';
    for (let i = 0; i < bytes.length; i += 1) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }

  function publicKeySupported() {
    return Boolean(window.isSecureContext && typeof window.PublicKeyCredential === 'function' && navigator.credentials);
  }

  async function platformAuthenticatorSupported() {
    if (!publicKeySupported()) return false;
    try {
      if (typeof window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable === 'function') {
        return await window.PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable();
      }
      return true;
    } catch (error) {
      return false;
    }
  }

  function formatPhone(raw) {
    const str = String(raw || '').trim();
    if (!str) return '';
    const digits = str.replace(/\D/g, '');
    if (digits.length === 11 && digits.startsWith('7')) {
      return `+7 ${digits.slice(1, 4)} ${digits.slice(4, 7)}-${digits.slice(7, 9)}-${digits.slice(9, 11)}`;
    }
    return str;
  }

  async function requestJson(url, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const headers = { ...(options.headers || {}) };
    if (options.body && !headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
    if (method !== 'GET' && method !== 'HEAD' && runtimeCsrf && !headers['X-CSRF-Token']) {
      headers['X-CSRF-Token'] = runtimeCsrf;
    }
    const response = await fetch(url, {
      credentials: 'same-origin',
      ...options,
      method,
      headers,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const err = new Error(data.detail || `Ошибка запроса (${response.status})`);
      err.status = response.status;
      err.payload = data;
      throw err;
    }
    return data;
  }

  function prepareCreationOptions(options) {
    return {
      ...options,
      challenge: b64urlToBuf(options.challenge),
      user: {
        ...options.user,
        id: b64urlToBuf(options.user.id),
      },
      excludeCredentials: Array.isArray(options.excludeCredentials)
        ? options.excludeCredentials.map((item) => ({ ...item, id: b64urlToBuf(item.id) }))
        : [],
    };
  }

  function serializeAttestation(credential) {
    const response = credential.response;
    const transports = typeof response.getTransports === 'function' ? response.getTransports() : [];
    return {
      id: credential.id,
      rawId: bufToB64url(credential.rawId),
      type: credential.type,
      response: {
        clientDataJSON: bufToB64url(response.clientDataJSON),
        attestationObject: bufToB64url(response.attestationObject),
        transports,
      },
    };
  }

  function prepareAssertionOptions(options) {
    const next = {
      ...options,
      challenge: b64urlToBuf(options.challenge),
    };
    if (Array.isArray(options.allowCredentials)) {
      next.allowCredentials = options.allowCredentials.map((item) => ({
        ...item,
        id: b64urlToBuf(item.id),
      }));
    }
    return next;
  }

  function serializeAssertion(credential) {
    const response = credential.response;
    return {
      id: credential.id,
      rawId: bufToB64url(credential.rawId),
      type: credential.type,
      response: {
        clientDataJSON: bufToB64url(response.clientDataJSON),
        authenticatorData: bufToB64url(response.authenticatorData),
        signature: bufToB64url(response.signature),
        userHandle: response.userHandle ? bufToB64url(response.userHandle) : null,
      },
    };
  }

  function humanWebAuthnError(error, fallback) {
    if (!error) return fallback;
    if (error.name === 'NotAllowedError' || error.name === 'AbortError') {
      return 'Подтверждение отменено. Повторите попытку или используйте PIN-код.';
    }
    if (error.name === 'InvalidStateError') {
      return 'Это устройство уже подключено к вашему аккаунту.';
    }
    if (error.name === 'NotSupportedError' || error.name === 'SecurityError') {
      return 'Биометрия недоступна в этом браузере или на текущем адресе (нужен HTTPS).';
    }
    return error.message || fallback;
  }

  /* --- Экран входа и саморегистрации ------------------------------------- */

  function setupLogin() {
    const root = document.querySelector('#auth-flow');
    if (!root) return;

    const modeSwitch = document.querySelector('#auth-mode-switch');
    const stepIdentify = document.querySelector('#auth-step-identify');
    const stepCode = document.querySelector('#auth-step-code');
    const stepSetupCode = document.querySelector('#auth-step-setup-code');
    const stepBiometrics = document.querySelector('#auth-step-biometrics');
    const stepRegister = document.querySelector('#auth-step-register');
    const stepPending = document.querySelector('#auth-step-pending');
    const errorBox = document.querySelector('#auth-error');

    const loginInput = document.querySelector('#auth-login-input');
    const identifyForm = document.querySelector('#auth-identify-form');
    const codeForm = document.querySelector('#auth-code-form');
    const codeInput = document.querySelector('#auth-code-input');
    const setupForm = document.querySelector('#auth-setup-code-form');
    const registerForm = document.querySelector('#auth-register-form');

    const biometricQuickWrap = document.querySelector('#auth-biometric-quick-wrap');
    const biometricQuickBtn = document.querySelector('#auth-biometric-quick');
    const biometricUserBtn = document.querySelector('#auth-biometric-user');

    const state = {
      login: '',
      displayName: '',
      setupToken: '',
      hasBiometrics: false,
      platformSupported: false,
      pendingTimer: null,
    };

    const setError = (message = '') => {
      if (!errorBox) return;
      errorBox.textContent = message;
      errorBox.hidden = !message;
    };

    const setModeTabs = (mode, visible = true) => {
      if (!modeSwitch) return;
      modeSwitch.hidden = !visible;
      modeSwitch.querySelectorAll('[data-auth-mode]').forEach((btn) => {
        const selected = btn.dataset.authMode === mode;
        btn.classList.toggle('is-selected', selected);
        btn.setAttribute('aria-selected', selected ? 'true' : 'false');
      });
    };

    const stopPendingPoll = () => {
      if (state.pendingTimer) {
        clearInterval(state.pendingTimer);
        state.pendingTimer = null;
      }
    };

    const showStep = (stepName) => {
      setError('');
      [stepIdentify, stepCode, stepSetupCode, stepBiometrics, stepRegister, stepPending].forEach((node) => {
        if (node) node.hidden = true;
      });
      if (stepName === 'identify') {
        setModeTabs('login', true);
        if (stepIdentify) stepIdentify.hidden = false;
        stopPendingPoll();
        requestAnimationFrame(() => loginInput?.focus());
      } else if (stepName === 'code') {
        setModeTabs('login', false);
        if (stepCode) stepCode.hidden = false;
        if (biometricUserBtn) biometricUserBtn.hidden = !(state.platformSupported && state.hasBiometrics);
        stopPendingPoll();
        requestAnimationFrame(() => codeInput?.focus());
      } else if (stepName === 'setup_code') {
        setModeTabs('login', false);
        if (stepSetupCode) stepSetupCode.hidden = false;
        stopPendingPoll();
        requestAnimationFrame(() => document.querySelector('#auth-setup-pin-1')?.focus());
      } else if (stepName === 'biometrics') {
        setModeTabs('login', false);
        if (stepBiometrics) stepBiometrics.hidden = false;
        stopPendingPoll();
      } else if (stepName === 'register') {
        setModeTabs('register', true);
        if (stepRegister) stepRegister.hidden = false;
        stopPendingPoll();
        requestAnimationFrame(() => registerForm?.elements?.name?.focus());
      } else if (stepName === 'pending') {
        setModeTabs('register', false);
        if (stepPending) stepPending.hidden = false;
      }
    };

    const showPending = (name = '') => {
      const title = document.querySelector('#auth-pending-title');
      const text = document.querySelector('#auth-pending-text');
      if (title) title.textContent = name ? `${name}, заявка отправлена` : 'Ожидайте подтверждения';
      if (text) {
        text.textContent = 'Руководитель или наставник получил уведомление и скоро активирует вашу учётную запись. Когда доступ откроют, здесь сразу появится настройка кода входа.';
      }
      showStep('pending');
      stopPendingPoll();
      state.pendingTimer = setInterval(() => {
        if (!document.hidden) checkPendingStatus(true);
      }, PENDING_POLL_MS);
    };

    const checkPendingStatus = async (silent = false) => {
      try {
        const data = await requestJson('/api/auth/pending-status');
        if (data.status === 'pending') {
          if (!silent || stepPending?.hidden) showPending(data.name || '');
          return;
        }
        if (data.status === 'setup_code') {
          stopPendingPoll();
          state.setupToken = data.setup_token || '';
          state.displayName = data.display_name || '';
          const greeting = document.querySelector('#auth-setup-greeting');
          if (greeting) {
            greeting.textContent = state.displayName
              ? `${state.displayName}, придумайте код доступа`
              : 'Заявка одобрена! Придумайте код';
          }
          showStep('setup_code');
          return;
        }
        if (data.status === 'rejected') {
          stopPendingPoll();
          showStep('identify');
          setError('Заявка на регистрацию была отклонена. Вы можете уточнить детали у руководителя или подать новую.');
          return;
        }
        if (data.status === 'disabled') {
          stopPendingPoll();
          showStep('identify');
          setError('Доступ к аккаунту отключён. Обратитесь к руководителю.');
          return;
        }
        if (data.status === 'ready') {
          stopPendingPoll();
          showStep('identify');
        }
      } catch (error) {
        if (!silent) setError(error.message);
      }
    };

    const enterSetupCode = (displayName, setupToken) => {
      state.displayName = displayName || '';
      state.setupToken = setupToken || '';
      const greeting = document.querySelector('#auth-setup-greeting');
      if (greeting) {
        greeting.textContent = state.displayName
          ? `${state.displayName}, придумайте код доступа`
          : 'Придумайте код доступа';
      }
      if (setupForm) setupForm.reset();
      showStep('setup_code');
    };

    const runWebAuthnLogin = async (login = '') => {
      setError('');
      try {
        const start = await requestJson('/api/auth/webauthn/login/options', {
          method: 'POST',
          body: JSON.stringify(login ? { login } : {}),
        });
        const credential = await navigator.credentials.get({
          publicKey: prepareAssertionOptions(start.options),
        });
        if (!credential) throw new Error('Не получен ответ биометрии');
        await requestJson('/api/auth/webauthn/login/verify', {
          method: 'POST',
          body: JSON.stringify(serializeAssertion(credential)),
        });
        if (login) {
          try { localStorage.setItem(LAST_LOGIN_KEY, login); } catch (e) { /* ignore */ }
        }
        window.location.replace('/');
      } catch (error) {
        setError(humanWebAuthnError(error, 'Не удалось войти по биометрии'));
      }
    };

    // Восстанавливаем последний логин (только идентификатор, никогда не PIN).
    try {
      const remembered = localStorage.getItem(LAST_LOGIN_KEY);
      if (remembered && loginInput && !loginInput.value) loginInput.value = remembered;
    } catch (e) { /* ignore */ }

    platformAuthenticatorSupported().then((supported) => {
      state.platformSupported = supported;
      if (biometricQuickWrap) biometricQuickWrap.hidden = !supported;
    });

    modeSwitch?.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-auth-mode]');
      if (!btn) return;
      showStep(btn.dataset.authMode === 'register' ? 'register' : 'identify');
    });

    identifyForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      setError('');
      const login = (loginInput?.value || '').trim();
      if (!login) { setError('Введите Iiko ID, телефон или @telegram'); return; }
      const submit = document.querySelector('#auth-identify-submit');
      if (submit) submit.disabled = true;
      try {
        const data = await requestJson('/api/auth/identify', {
          method: 'POST',
          body: JSON.stringify({ login }),
        });
        state.login = login;
        try { localStorage.setItem(LAST_LOGIN_KEY, login); } catch (e) { /* ignore */ }
        if (data.status === 'not_found') {
          setError('Аккаунт не найден. Проверьте данные или перейдите на вкладку «Регистрация».');
          return;
        }
        if (data.status === 'pending') {
          showPending(data.display_name || '');
          return;
        }
        if (data.status === 'disabled') {
          setError('Доступ к аккаунту отключён. Обратитесь к руководителю.');
          return;
        }
        if (data.status === 'locked') {
          setError('Слишком много попыток входа. Попробуйте позже или попросите сбросить код.');
          return;
        }
        if (data.status === 'setup_code') {
          enterSetupCode(data.display_name || '', data.setup_token || '');
          return;
        }
        if (data.status === 'enter_code') {
          state.displayName = data.display_name || '';
          state.hasBiometrics = Boolean(data.has_biometrics);
          const greeting = document.querySelector('#auth-code-greeting');
          if (greeting) greeting.textContent = state.displayName || login;
          if (codeInput) codeInput.value = '';
          showStep('code');
        }
      } catch (error) {
        setError(error.message);
      } finally {
        if (submit) submit.disabled = false;
      }
    });

    document.querySelector('#auth-back-identify')?.addEventListener('click', () => showStep('identify'));
    document.querySelector('#auth-setup-back')?.addEventListener('click', () => showStep('identify'));

    codeForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      setError('');
      const code = (codeInput?.value || '').trim();
      if (!/^\d{4,6}$/.test(code)) {
        setError('Код доступа должен состоять из 4–6 цифр');
        return;
      }
      const submit = document.querySelector('#auth-code-submit');
      if (submit) submit.disabled = true;
      try {
        const data = await requestJson('/api/auth/login', {
          method: 'POST',
          body: JSON.stringify({ login: state.login, code }),
        });
        if (data.csrf_token) runtimeCsrf = data.csrf_token;
        window.location.replace('/');
      } catch (error) {
        if (error.payload?.status === 'setup_code' && error.payload?.setup_token) {
          enterSetupCode(error.payload.display_name || '', error.payload.setup_token);
          return;
        }
        setError(error.message);
      } finally {
        if (submit) submit.disabled = false;
      }
    });

    setupForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      setError('');
      const code = (setupForm.elements.code?.value || '').trim();
      const confirm = (setupForm.elements.code_confirm?.value || '').trim();
      if (!/^\d{4,6}$/.test(code)) {
        setError('Код доступа должен состоять из 4–6 цифр');
        return;
      }
      if (code !== confirm) {
        setError('Введённые коды не совпадают');
        return;
      }
      const submit = document.querySelector('#auth-setup-submit');
      if (submit) submit.disabled = true;
      try {
        const data = await requestJson('/api/auth/setup-code', {
          method: 'POST',
          body: JSON.stringify({
            setup_token: state.setupToken,
            code,
            code_confirm: confirm,
          }),
        });
        if (data.csrf_token) runtimeCsrf = data.csrf_token;
        if (state.platformSupported) {
          showStep('biometrics');
        } else {
          window.location.replace('/');
        }
      } catch (error) {
        setError(error.message);
      } finally {
        if (submit) submit.disabled = false;
      }
    });

    document.querySelector('#auth-biometrics-enable')?.addEventListener('click', async () => {
      setError('');
      const btn = document.querySelector('#auth-biometrics-enable');
      if (btn) btn.disabled = true;
      try {
        const start = await requestJson('/api/auth/webauthn/register/options', { method: 'POST', body: '{}' });
        const credential = await navigator.credentials.create({
          publicKey: prepareCreationOptions(start.options),
        });
        if (!credential) throw new Error('Не удалось создать ключ биометрии');
        await requestJson('/api/auth/webauthn/register/verify', {
          method: 'POST',
          body: JSON.stringify(serializeAttestation(credential)),
        });
        window.location.replace('/');
      } catch (error) {
        setError(humanWebAuthnError(error, 'Не удалось подключить биометрию'));
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    document.querySelector('#auth-biometrics-skip')?.addEventListener('click', () => {
      window.location.replace('/');
    });

    biometricQuickBtn?.addEventListener('click', () => runWebAuthnLogin(''));
    biometricUserBtn?.addEventListener('click', () => runWebAuthnLogin(state.login));

    registerForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      setError('');
      const payload = {
        name: (registerForm.elements.name?.value || '').trim(),
        phone: (registerForm.elements.phone?.value || '').trim(),
        iiko_id: (registerForm.elements.iiko_id?.value || '').trim() || null,
        telegram_username: (registerForm.elements.telegram_username?.value || '').trim() || null,
      };
      if (!payload.name || !payload.phone) {
        setError('Укажите имя и контактный телефон');
        return;
      }
      const submit = document.querySelector('#auth-register-submit');
      if (submit) submit.disabled = true;
      try {
        const data = await requestJson('/api/auth/register', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        try { localStorage.setItem(LAST_LOGIN_KEY, payload.phone); } catch (e) { /* ignore */ }
        showPending(data.name || payload.name);
      } catch (error) {
        setError(error.message);
      } finally {
        if (submit) submit.disabled = false;
      }
    });

    document.querySelector('#auth-pending-check')?.addEventListener('click', () => checkPendingStatus(false));
    document.querySelector('#auth-pending-reset')?.addEventListener('click', async () => {
      stopPendingPoll();
      try { await requestJson('/api/auth/pending-clear', { method: 'POST', body: '{}' }); } catch (e) { /* ignore */ }
      showStep('identify');
    });

    checkPendingStatus(true);
  }

  /* --- Настройки безопасности в личном кабинете -------------------------- */

  function setupProfileSecurity() {
    const panel = document.querySelector('#access-code-panel');
    if (!panel || panel.dataset.bound) return;
    panel.dataset.bound = '1';

    const toggleBtn = document.querySelector('#profile-pin-toggle');
    const pinForm = document.querySelector('#profile-pin-form');
    const pinCancel = document.querySelector('#profile-pin-cancel');
    const codeNote = document.querySelector('#access-code-note');
    const bioList = document.querySelector('#biometrics-list');
    const bioAdd = document.querySelector('#biometrics-add');
    const bioNote = document.querySelector('#biometrics-note');

    const setCodeNote = (msg) => { if (codeNote) codeNote.textContent = msg; };
    const setBioNote = (msg) => { if (bioNote) bioNote.textContent = msg; };

    toggleBtn?.addEventListener('click', () => {
      if (!pinForm) return;
      pinForm.hidden = !pinForm.hidden;
      setCodeNote('');
      if (!pinForm.hidden) {
        pinForm.reset();
        const first = pinForm.querySelector('input');
        first?.focus();
      }
    });

    pinCancel?.addEventListener('click', () => {
      if (pinForm) {
        pinForm.hidden = true;
        pinForm.reset();
      }
      setCodeNote('');
    });

    pinForm?.addEventListener('submit', async (event) => {
      event.preventDefault();
      setCodeNote('');
      const currentInput = pinForm.elements.current_code;
      const newCode = (pinForm.elements.new_code?.value || '').trim();
      const confirm = (pinForm.elements.new_code_confirm?.value || '').trim();
      if (!/^\d{4,6}$/.test(newCode)) {
        setCodeNote('Новый код должен состоять из 4–6 цифр.');
        return;
      }
      if (newCode !== confirm) {
        setCodeNote('Новые коды доступа не совпадают.');
        return;
      }
      const payload = {
        new_code: newCode,
        new_code_confirm: confirm,
      };
      if (currentInput) {
        payload.current_code = (currentInput.value || '').trim();
      }
      const submit = document.querySelector('#profile-pin-submit');
      if (submit) submit.disabled = true;
      try {
        await requestJson('/api/profile/code', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        pinForm.reset();
        pinForm.hidden = true;
        if (!currentInput) {
          const label = document.createElement('label');
          label.innerHTML = 'Текущий код<input class="pin-input" name="current_code" type="password" inputmode="numeric" minlength="4" maxlength="6" pattern="[0-9]{4,6}" required placeholder="••••" autocomplete="current-password">';
          pinForm.prepend(label);
        }
        if (toggleBtn) toggleBtn.textContent = 'Изменить код доступа';
        setCodeNote('Личный код доступа обновлён.');
      } catch (error) {
        setCodeNote(error.message);
      } finally {
        if (submit) submit.disabled = false;
      }
    });

    const renderCredentials = (items) => {
      if (!bioList) return;
      if (!items || !items.length) {
        bioList.innerHTML = '<p class="empty-state">Устройства с биометрией не подключены.</p>';
        return;
      }
      bioList.innerHTML = items.map((item) => `
        <div class="biometrics-row" data-cred-id="${Number(item.id)}">
          <span class="biometrics-icon"><svg class="icon" aria-hidden="true"><use href="#i-fingerprint"></use></svg></span>
          <div class="biometrics-copy">
            <strong>${escapeText(item.device_name || 'Устройство')}</strong>
            <small>${item.last_used_at ? 'Использовался недавно' : 'Привязан'}</small>
          </div>
          <button class="button button-quiet" type="button" data-bio-remove="${Number(item.id)}">Удалить</button>
        </div>
      `).join('');
    };

    const loadCredentials = async () => {
      if (!bioList) return;
      try {
        const data = await requestJson('/api/auth/webauthn/credentials');
        renderCredentials(data.credentials || []);
      } catch (error) {
        bioList.innerHTML = '';
      }
    };

    bioList?.addEventListener('click', async (event) => {
      const btn = event.target.closest('[data-bio-remove]');
      if (!btn) return;
      const id = Number(btn.dataset.bioRemove);
      if (!id) return;
      setBioNote('');
      btn.disabled = true;
      try {
        await requestJson(`/api/auth/webauthn/credentials/${id}`, { method: 'DELETE' });
        await loadCredentials();
        setBioNote('Биометрия для этого устройства удалена.');
      } catch (error) {
        setBioNote(error.message);
        btn.disabled = false;
      }
    });

    platformAuthenticatorSupported().then((supported) => {
      if (!bioAdd) return;
      if (!supported) {
        bioAdd.disabled = true;
        setBioNote(
          window.isSecureContext
            ? 'Платформенная биометрия на этом устройстве не найдена.'
            : 'Биометрия работает только по защищённому соединению (HTTPS).'
        );
      }
    });

    bioAdd?.addEventListener('click', async () => {
      setBioNote('');
      bioAdd.disabled = true;
      try {
        const start = await requestJson('/api/auth/webauthn/register/options', { method: 'POST', body: '{}' });
        const credential = await navigator.credentials.create({
          publicKey: prepareCreationOptions(start.options),
        });
        if (!credential) throw new Error('Не удалось создать ключ биометрии');
        await requestJson('/api/auth/webauthn/register/verify', {
          method: 'POST',
          body: JSON.stringify(serializeAttestation(credential)),
        });
        await loadCredentials();
        setBioNote('Биометрия подключена на этом устройстве.');
      } catch (error) {
        setBioNote(humanWebAuthnError(error, 'Не удалось подключить биометрию'));
      } finally {
        bioAdd.disabled = false;
      }
    });

    loadCredentials();
  }

  window.NeftAuth = {
    setupLogin,
    setupProfileSecurity,
    formatPhone,
  };
})();
