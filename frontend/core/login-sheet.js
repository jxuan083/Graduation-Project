// core/login-sheet.js — Google sign-in and local guest bottom sheet.
import { doGoogleLogin, canUseGoogleLogin } from './auth.js?v=89';
import { continueAsLocalGuest } from './guest.js?v=89';
import { impact } from './haptics.js?v=89';
import { applyTo, t } from './i18n.js';
import { showToast } from '../utils/toast.js';

const SHEET_ID = 'login-method-sheet';
let sheetRoot = null;
let lastFocusedElement = null;
const LOGIN_METHOD_OPTIONS = [
    {
        id: 'google',
        label: '使用 Google 繼續',
        icon: 'chrome',
        // App 用系統登入視窗（LockState.authenticate）；舊版 App 沒有這個原生功能才停用
        disabled: () => !canUseGoogleLogin(),
        disabledLabel: () => canUseGoogleLogin() ? '' : '請更新 App',
        reason: () => canUseGoogleLogin() ? '' : '這個版本的 App 還不支援 Google 登入，請更新 App。',
        action: doGoogleLogin,
    },
    {
        id: 'anonymous',
        label: '以本機訪客繼續',
        icon: 'user-round',
        note: () => '不需帳號，可直接加入聚會',
        action: continueAsLocalGuest,
    },
];

export function openLoginMethodSheet() {
    ensureSheet();
    lastFocusedElement = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    renderOptions();
    sheetRoot.hidden = false;
    sheetRoot.setAttribute('aria-hidden', 'false');
    document.body.classList.add('login-method-sheet-open');
    requestAnimationFrame(() => {
        sheetRoot.classList.add('is-open');
        sheetRoot.querySelector('.login-sheet-close')?.focus();
    });
}

function ensureSheet() {
    if (sheetRoot) return;

    sheetRoot = document.createElement('div');
    sheetRoot.id = SHEET_ID;
    sheetRoot.className = 'login-method-sheet';
    sheetRoot.hidden = true;
    sheetRoot.setAttribute('aria-hidden', 'true');
    sheetRoot.innerHTML = `
        <div class="login-sheet-backdrop" data-login-sheet-close></div>
        <section class="login-sheet-panel" role="dialog" aria-modal="true" aria-labelledby="login-sheet-title">
            <div class="login-sheet-grabber" aria-hidden="true"></div>
            <div class="login-sheet-header">
                <div>
                    <h2 id="login-sheet-title" class="login-sheet-title">選擇登入方式</h2>
                    <p class="login-sheet-subtitle">登入後可保存群組與聚會回顧。</p>
                </div>
                <button class="login-sheet-close" type="button" aria-label="關閉登入選單" data-login-sheet-close>
                    <i data-lucide="x"></i>
                </button>
            </div>
            <div class="login-sheet-options" role="list"></div>
            <p style="text-align:center"><a href="./privacy.html" target="_blank" rel="noopener">隱私權政策</a></p>
            <p class="login-sheet-message" role="status" aria-live="polite"></p>
        </section>
    `;

    sheetRoot.addEventListener('click', handleSheetClick);
    document.addEventListener('keydown', handleKeydown);
    document.getElementById('app-container')?.appendChild(sheetRoot);
    applyTo(sheetRoot);
    if (window.lucide) window.lucide.createIcons();
}

function renderOptions() {
    const list = sheetRoot.querySelector('.login-sheet-options');
    const message = sheetRoot.querySelector('.login-sheet-message');
    if (!list || !message) return;
    setSheetHeader('選擇登入方式', '登入後可保存群組與聚會回顧。');
    message.textContent = '';
    list.innerHTML = '';
    list.setAttribute('role', 'list');

    LOGIN_METHOD_OPTIONS
        .filter((option) => option.renderWhen ? option.renderWhen() : true)
        .forEach((option) => {
            const disabled = Boolean(option.disabled?.());
            const button = document.createElement('button');
            button.className = 'login-sheet-option';
            button.type = 'button';
            button.dataset.loginOptionId = option.id;
            button.setAttribute('role', 'listitem');
            if (disabled) {
                button.classList.add('is-disabled');
                button.setAttribute('aria-disabled', 'true');
            } else {
                button.setAttribute('aria-disabled', 'false');
            }

            const metaText = disabled ? option.disabledLabel?.() : option.note?.();
            button.innerHTML = `
                <span class="login-sheet-option-icon" aria-hidden="true"><i data-lucide="${option.icon}"></i></span>
                <span class="login-sheet-option-copy">
                    <span class="login-sheet-option-label"></span>
                    ${metaText ? '<span class="login-sheet-option-meta"></span>' : ''}
                </span>
            `;
            button.querySelector('.login-sheet-option-label').textContent = option.label;
            const meta = button.querySelector('.login-sheet-option-meta');
            if (meta) meta.textContent = metaText;
            list.appendChild(button);
        });

    applyTo(list);
    if (window.lucide) window.lucide.createIcons();
}

function setSheetHeader(title, subtitle) {
    const titleEl = sheetRoot.querySelector('.login-sheet-title');
    const subtitleEl = sheetRoot.querySelector('.login-sheet-subtitle');
    if (titleEl) titleEl.textContent = title;
    if (subtitleEl) subtitleEl.textContent = subtitle;
    applyTo(sheetRoot.querySelector('.login-sheet-header'));
}

function handleSheetClick(event) {
    const closeTarget = event.target.closest('[data-login-sheet-close]');
    if (closeTarget) {
        closeLoginMethodSheet();
        return;
    }

    const button = event.target.closest('[data-login-option-id]');
    if (!button) return;
    const option = LOGIN_METHOD_OPTIONS.find((item) => item.id === button.dataset.loginOptionId);
    if (!option) return;

    impact('light');
    const disabled = button.getAttribute('aria-disabled') === 'true';
    if (disabled) {
        showDisabledReason(option);
        return;
    }

    closeLoginMethodSheet();
    option.action?.();
}

function showDisabledReason(option) {
    const reason = option.reason?.() || option.disabledLabel?.();
    if (!reason) return;
    const message = sheetRoot.querySelector('.login-sheet-message');
    if (message) {
        message.textContent = reason;
        applyTo(message);
    }
    showToast(t(reason), 'error');
}

function handleKeydown(event) {
    if (!sheetRoot || sheetRoot.hidden || event.key !== 'Escape') return;
    closeLoginMethodSheet();
}

function closeLoginMethodSheet() {
    if (!sheetRoot || sheetRoot.hidden) return;
    sheetRoot.classList.remove('is-open');
    sheetRoot.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('login-method-sheet-open');

    const finish = () => {
        sheetRoot.hidden = true;
        lastFocusedElement?.focus?.();
    };

    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
        finish();
    } else {
        sheetRoot.querySelector('.login-sheet-panel')?.addEventListener('transitionend', finish, { once: true });
        window.setTimeout(() => {
            if (!sheetRoot.hidden && sheetRoot.getAttribute('aria-hidden') === 'true') finish();
        }, 360);
    }
}
