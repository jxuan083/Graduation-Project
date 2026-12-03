// core/chrome.js — App 殼層 UI: auth bar、user dropdown、邀請橫幅、返回聚會浮動鈕
// 這些元件不屬於任何單一 view,而是常駐在 index.html 上層

import { state } from './state.js';
import { events } from './events.js';
import { switchView, getActiveViewElement, isMeetingViewId, isChromeHiddenViewId } from './router.js';
import { doSignOut } from './auth.js?v=93';
import { cleanupSession } from './session.js';
import { sendAction } from './ws.js';
import { apiFetch } from './api.js';
import { requestLeaveSession } from './leave.js';
import { openLoginMethodSheet } from './login-sheet.js?v=94';
import { loadFriendUidCache, loadFriendRequestsCache } from '../features/friends/controller.js';
import { openProfileView } from '../views/profile/profile.js?v=93';
import { openFriendsView } from '../views/friends/friends.js?v=93';
import { handleCreateRoom } from '../views/home/home.js?v=93';
import { openLeaderboardView } from '../features/leaderboard/controller.js';
import { openMeetingsList } from '../features/meetings/controller.js';
import { enablePush, isPushAvailable, reEnablePushIfPreviouslyGranted } from './push.js';
import { t } from './i18n.js';

export function initChrome() {
    // ===== Auth bar =====
    document.getElementById('btn-google-login').onclick = openLoginMethodSheet;

    const userMenuToggle = document.getElementById('btn-user-menu-toggle');
    const userMenuDropdown = document.getElementById('user-menu-dropdown');
    userMenuToggle.onclick = (e) => {
        e.stopPropagation();
        const open = userMenuDropdown.style.display === 'block';
        userMenuDropdown.style.display = open ? 'none' : 'block';
        userMenuToggle.setAttribute('aria-expanded', open ? 'false' : 'true');
    };
    document.addEventListener('click', (e) => {
        if (!userMenuDropdown.contains(e.target) && !userMenuToggle.contains(e.target)) {
            userMenuDropdown.style.display = 'none';
            userMenuToggle.setAttribute('aria-expanded', 'false');
        }
    });
    const closeMenu = () => {
        userMenuDropdown.style.display = 'none';
        userMenuToggle.setAttribute('aria-expanded', 'false');
    };

    document.getElementById('btn-menu-more').onclick = () => { closeMenu(); switchView('view-more'); };
    document.getElementById('btn-open-profile').onclick = () => { closeMenu(); openProfileView(); };
    document.getElementById('btn-open-friends').onclick = () => { closeMenu(); openFriendsView(); };
    document.getElementById('btn-open-group-pets').onclick = () => { closeMenu(); state.tamagotchiGroupId = null; switchView('view-pet-tamagotchi'); };
    document.getElementById('btn-open-leaderboard').onclick = () => { closeMenu(); openLeaderboardView(); };
    document.getElementById('btn-menu-meetings').onclick = () => { closeMenu(); openMeetingsList(); };
    const pushButton = document.getElementById('btn-enable-push');
    if (pushButton) {
        pushButton.style.display = isPushAvailable() ? '' : 'none';
        pushButton.onclick = () => { closeMenu(); enablePush(); };
    }
    document.getElementById('btn-logout').onclick = () => { closeMenu(); handleLogout(); };

    initBottomNavigation();

    // ===== 「返回聚會」浮動按鈕 =====
    const btnResume = document.getElementById('btn-resume-meeting');
    if (btnResume) btnResume.onclick = resumeMeeting;

    // 監聽 view 變化 → 刷新返回聚會按鈕顯示
    events.on('view:changed', refreshResumeMeetingBtn);
    events.on('session:cleanup', refreshResumeMeetingBtn);

    // ===== Auth 狀態變動 → renderAuthBar + 刷新邀請橫幅 =====
    events.on('auth:logged-in', async () => {
        try { await Promise.all([loadFriendUidCache(), loadFriendRequestsCache()]); }
        catch (err) { console.warn('load friend caches on login failed:', err); }
        renderAuthBar();
        refreshIncomingBanner();
        reEnablePushIfPreviouslyGranted();
        startNotificationPolling();
    });
    events.on('auth:logged-out', () => {
        hideIncomingBanner();
        updateMenuBadge(0);
        stopNotificationPolling();
        renderAuthBar();
    });
    events.on('guest:continued', () => renderAuthBar());
    events.on('home:show', () => refreshIncomingBanner());
    events.on('friends:changed', () => refreshIncomingBanner());

    // 聚會中隱藏個人資料列
    events.on('view:changed', ({ viewId }) => refreshAuthBarVisibility(viewId));

    renderAuthBar();
}

const BOTTOM_NAV_CURRENT_BY_VIEW = new Map([
    ['view-home', 'btn-open-groups'],
    ['view-groups', 'btn-open-groups'],
    ['view-group', 'btn-open-groups'],
    ['view-group-setup', 'btn-open-groups'],
    ['view-group-invite', 'btn-open-groups'],
    ['view-group-chat', 'btn-open-groups'],
    ['view-friends', 'btn-open-friends'],
    ['view-friend-profile', 'btn-open-friends'],
    ['view-join-method', 'btn-scan-qr'],
    ['view-scanner', 'btn-scan-qr'],
    ['view-join', 'btn-scan-qr'],
    ['view-meeting-setup', 'btn-create-room'],
    ['view-pet-tamagotchi', 'btn-bottom-pets'],
    ['view-leaderboard', 'btn-bottom-leaderboard'],
]);

function initBottomNavigation() {
    const bar = document.querySelector('.bottom-bar');
    if (!bar) return;

    const groups = bar.querySelector('#btn-open-groups');
    const leaderboard = bar.querySelector('#btn-bottom-leaderboard');
    const create = bar.querySelector('#btn-create-room');
    const join = bar.querySelector('#btn-scan-qr');
    const pets = bar.querySelector('#btn-bottom-pets');

    if (groups) groups.onclick = () => switchView('view-home');
    if (leaderboard) leaderboard.onclick = () => openLeaderboardView();
    if (create) create.onclick = handleCreateRoom;
    if (join) join.onclick = () => switchView('view-join-method');
    if (pets) pets.onclick = () => {
        state.tamagotchiGroupId = null;
        state.tamagotchiChooseCharacter = false;
        switchView('view-pet-tamagotchi');
    };

    events.on('view:changed', ({ viewId }) => refreshBottomNavigation(viewId));
    refreshBottomNavigation(getActiveViewElement()?.id || 'view-home');
}

function refreshBottomNavigation(viewId) {
    const bar = document.querySelector('.bottom-bar');
    if (!bar) return;

    const hidden = isChromeHiddenViewId(viewId);
    bar.classList.toggle('is-hidden', hidden);
    bar.setAttribute('aria-hidden', hidden ? 'true' : 'false');
    document.body.classList.toggle('bottom-nav-hidden', hidden);

    const currentButtonId = BOTTOM_NAV_CURRENT_BY_VIEW.get(viewId) || null;
    bar.querySelectorAll('.btn-bottom').forEach((button) => {
        button.classList.toggle('is-current', button.id === currentButtonId);
        if (button.id === currentButtonId) button.setAttribute('aria-current','page');
        else button.removeAttribute('aria-current');
    });
}

function refreshAuthBarVisibility(viewId) {
    const loggedIn = document.getElementById('auth-logged-in');
    const loggedOut = document.getElementById('auth-logged-out');
    if (!loggedIn && !loggedOut) return;
    // 聚會總結頁也不顯示帳號 chip（這頁只收帳號 chip，底部導覽列照原本規則）。
    // 必須在這裡處理：view:changed 比各 view 的 onShow 晚觸發，在 onShow 藏起來會被下面的 renderAuthBar 蓋回去。
    if (isChromeHiddenViewId(viewId) || viewId === 'view-summary') {
        // 聚會流程中,右上角不出現任何帳號 chip（正式登入的頭貼、訪客鈕都收起）
        if (loggedIn) loggedIn.style.display = 'none';
        if (loggedOut) loggedOut.style.display = 'none';
        const dd = document.getElementById('user-menu-dropdown');
        if (dd) dd.style.display = 'none';
    } else {
        // 離開聚會流程 → 依登入/訪客狀態還原正確的 chip
        renderAuthBar();
    }
}

function renderAuthBar() {
    const loggedOut = document.getElementById('auth-logged-out');
    const loggedIn = document.getElementById('auth-logged-in');
    const authButton = document.getElementById('btn-google-login');
    // 只要 Cognito 已登入就視為登入狀態（暱稱/頭貼可 fallback 用 Google 帳號），
    // 避免後端/profile 尚未載入時登入鈕還留著。
    if (state.currentUser) {
        loggedOut.style.display = 'none';
        loggedIn.style.display = 'flex';
        const name = state.currentProfile?.nickname || state.currentUser.displayName || t('使用者');
        const photo = state.currentProfile?.photoURL || state.currentUser.photoURL || '';
        const avatar = document.getElementById('auth-avatar');
        const fallback = document.getElementById('auth-avatar-fallback');
        fallback.textContent = name.slice(0,1);
        avatar.hidden = !photo; fallback.hidden = Boolean(photo);
        avatar.onerror = () => { avatar.hidden = true; fallback.hidden = false; };
        if (photo && avatar.getAttribute('src') !== photo) avatar.src = photo;
        document.getElementById('auth-nickname').innerText = name;
    } else {
        loggedOut.style.display = 'flex';
        loggedIn.style.display = 'none';
        if (authButton) {
            const isLocalGuest = Boolean(state.localGuestActive);
            authButton.classList.toggle('is-local-guest', isLocalGuest);
            authButton.setAttribute('aria-label', isLocalGuest ? t('訪客模式，點擊可登入正式帳號') : t('登入'));
            authButton.innerHTML = isLocalGuest
                ? `<i data-lucide="user-round" aria-hidden="true"></i><span>${t('訪客')}</span>`
                : `<i data-lucide="log-in" aria-hidden="true"></i><span>${t('登入')}</span>`;
            window.lucide?.createIcons?.();
        }
        const dd = document.getElementById('user-menu-dropdown');
        if (dd) dd.style.display = 'none';
    }
}

async function handleLogout() {
    const inSession = ['view-host-room','view-waiting-room','view-sync-ritual',
                       'view-focus','view-qa-game','view-buffer'].some(id => {
        const el = document.getElementById(id);
        return el && el.classList.contains('active');
    });

    if (inSession || state.roomId) {
        const msg = state.amIHost
            ? '登出將會取消這次聚會並通知所有成員,確定要登出嗎?'
            : '登出將會離開目前的聚會並返回首頁,確定要登出嗎?';
        if (!confirm(msg)) return;

        if (state.amIHost && state.ws && state.ws.readyState === WebSocket.OPEN) {
            try {
                const mins = state.sessionStartTime ? Math.round((Date.now() - state.sessionStartTime) / 60000) : 0;
                sendAction('END_SESSION', { reason: 'host_left', duration_minutes: mins });
                await new Promise(r => setTimeout(r, 300));
            } catch (err) {
                console.warn('END_SESSION broadcast failed:', err);
            }
        } else if (!state.amIHost && ['ACTIVE', 'QA_GAME', 'TABOO_GAME'].includes(state.currentPhase)) {
            // 成員登出＝離開聚會：分數結算到現在，其他人繼續
            try { await requestLeaveSession(); }
            catch (err) { console.warn('leave session failed:', err); }
        }
        cleanupSession();
        switchView('view-home', { replace: true });
    }
    await doSignOut();
}

// ===== 邀請橫幅 + 紅點 =====
async function refreshIncomingBanner() {
    if (!state.currentUser) {
        hideIncomingBanner();
        updateMenuBadge(0);
        return;
    }
    try { await loadFriendRequestsCache(); }
    catch (err) { console.warn('refreshIncomingBanner cache failed:', err); }

    const count = state.incomingPendingSet.size;
    updateMenuBadge(count);
    const banner = document.getElementById('incoming-banner');
    const countEl = document.getElementById('incoming-banner-count');
    const subEl = document.getElementById('incoming-banner-sub');
    if (!banner) return;
    if (count === 0) { banner.style.display = 'none'; return; }
    banner.style.display = 'flex';
    if (countEl) countEl.innerText = count;
    if (subEl) {
        try {
            const { data } = await apiFetch('/api/friend_requests');
            const incoming = (data && data.incoming) || [];
            if (incoming.length > 0) {
                const firstName = incoming[0].other_nickname || '匿名';
                subEl.innerText = incoming.length === 1
                    ? t('來自 {name}', { name: firstName })
                    : t('來自 {name} 等 {count} 人', { name: firstName, count: incoming.length });
            } else {
                subEl.innerText = '';
            }
        } catch (_) { subEl.innerText = ''; }
    }
}

function hideIncomingBanner() {
    const banner = document.getElementById('incoming-banner');
    if (banner) banner.style.display = 'none';
}

function updateMenuBadge(count) {
    const dot = document.getElementById('menu-red-dot');
    const badge = document.getElementById('menu-friends-badge');
    if (dot) dot.style.display = count > 0 ? 'inline-block' : 'none';
    if (badge) {
        badge.style.display = count > 0 ? 'inline-block' : 'none';
        badge.innerText = count;
    }
}

// ===== 返回聚會浮動按鈕 =====
function refreshResumeMeetingBtn() {
    const btn = document.getElementById('btn-resume-meeting');
    if (!btn) return;
    const currentView = getActiveViewElement();
    const inMeetingNow = state.roomId && state.ws && state.ws.readyState === WebSocket.OPEN;
    const notOnMeetingPage = !currentView || !isMeetingViewId(currentView.id);
    const isOverlay = currentView && currentView.classList.contains('overlay');
    const hasLastView = state.lastMeetingView && document.body.contains(state.lastMeetingView);

    btn.style.display = (inMeetingNow && notOnMeetingPage && !isOverlay && hasLastView) ? 'block' : 'none';
}

function resumeMeeting() {
    if (state.lastMeetingView) {
        switchView(state.lastMeetingView.id, { replace: true });
    }
    refreshResumeMeetingBtn();
}

// ===== 個人通知系統 =====
let _notifPollTimer = null;
let _cachedNotifications = [];
const NOTIF_POLL_MS = 60_000;

function initNotifBell() {
    const bell = document.getElementById('btn-notif-bell');
    const panel = document.getElementById('notif-panel');
    const closeBtn = document.getElementById('btn-notif-close');
    if (!bell || !panel) return;

    // Move panel to body so position:fixed escapes overflow:hidden ancestors (iOS Safari fix)
    document.body.appendChild(panel);

    bell.onclick = (e) => {
        e.stopPropagation();
        const open = panel.style.display !== 'none';
        panel.style.display = open ? 'none' : 'flex';
        if (!open) renderNotifPanel();
    };
    closeBtn?.addEventListener('click', () => { panel.style.display = 'none'; });
    document.addEventListener('click', (e) => {
        if (!panel.contains(e.target) && e.target !== bell && !bell.contains(e.target)) {
            panel.style.display = 'none';
        }
    });
}

function renderNotifPanel() {
    const list = document.getElementById('notif-list');
    if (!list) return;
    list.innerHTML = '';
    if (!_cachedNotifications.length) {
        list.innerHTML = '<li class="notif-empty">目前沒有通知</li>';
        return;
    }
    for (const n of _cachedNotifications) {
        const li = document.createElement('li');
        li.className = `notif-item${n.read ? '' : ' is-unread'}`;
        const timeStr = n.created_at ? _relativeTime(new Date(n.created_at)) : '';
        li.innerHTML = `<div>${escHtml(n.text)}</div>${timeStr ? `<div class="notif-item-time">${timeStr}</div>` : ''}`;
        if (n.group_id) {
            li.onclick = () => {
                document.getElementById('notif-panel').style.display = 'none';
                import('./router.js').then(({ switchView }) => {
                    state.currentGroupDetail = { group_id: n.group_id };
                    switchView('view-group');
                });
            };
        }
        list.appendChild(li);
    }
}

function escHtml(s) {
    return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function _relativeTime(date) {
    const diff = Math.floor((Date.now() - date) / 1000);
    if (diff < 60) return '剛剛';
    if (diff < 3600) return `${Math.floor(diff / 60)} 分鐘前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小時前`;
    return `${Math.floor(diff / 86400)} 天前`;
}

function updateNotifBadge(unreadCount) {
    const bell = document.getElementById('btn-notif-bell');
    const badge = document.getElementById('notif-unread-badge');
    if (!bell) return;
    bell.style.display = '';
    if (badge) {
        badge.style.display = unreadCount > 0 ? 'inline-block' : 'none';
        badge.textContent = unreadCount > 9 ? '9+' : String(unreadCount);
    }
}

async function pollNotifications() {
    if (!state.currentUser) return;
    try {
        const { res, data } = await apiFetch('/api/users/notifications');
        if (!res.ok || !data?.notifications) return;
        _cachedNotifications = data.notifications;
        const unread = data.notifications.filter(n => !n.read);
        updateNotifBadge(unread.length);
        // 顯示 toast（N2 修正：stagger，N1 修正：先顯示後標已讀，API 已一次標完，
        // 所以這裡用本地快取的 unread list 顯示，不依賴 API 再次標記）
        unread.slice(0, 5).forEach((n, i) => {
            setTimeout(() => showNotificationToast(n.text, n.group_id), i * 1200);
        });
        // 若 panel 開著，同步更新
        if (document.getElementById('notif-panel')?.style.display !== 'none') renderNotifPanel();
    } catch { /* noop */ }
}

function showNotificationToast(text, groupId) {
    const toast = document.createElement('div');
    toast.className = 'notif-toast';
    toast.textContent = text;
    if (groupId) toast.style.cursor = 'pointer';
    document.body.appendChild(toast);
    if (groupId) {
        toast.style.pointerEvents = 'auto';
        toast.onclick = () => {
            toast.remove();
            import('./router.js').then(({ switchView }) => {
                state.currentGroupDetail = { group_id: groupId };
                switchView('view-group');
            });
        };
    }
    requestAnimationFrame(() => toast.classList.add('notif-toast--in'));
    setTimeout(() => {
        toast.classList.remove('notif-toast--in');
        toast.addEventListener('transitionend', () => toast.remove(), { once: true });
    }, 4500);
}

export function startNotificationPolling() {
    stopNotificationPolling();
    initNotifBell();
    pollNotifications();
    _notifPollTimer = setInterval(pollNotifications, NOTIF_POLL_MS);
    // 回到前景時立即補拉（N3 修正）
    document.addEventListener('visibilitychange', _onVisibilityChange);
}

function _onVisibilityChange() {
    if (document.visibilityState === 'visible') pollNotifications();
}

export function stopNotificationPolling() {
    if (_notifPollTimer) { clearInterval(_notifPollTimer); _notifPollTimer = null; }
    document.removeEventListener('visibilitychange', _onVisibilityChange);
    _cachedNotifications = [];
    updateNotifBadge(0);
    const bell = document.getElementById('btn-notif-bell');
    if (bell) bell.style.display = 'none';
}

export function hideNotifBell() {
    const bell = document.getElementById('btn-notif-bell');
    const panel = document.getElementById('notif-panel');
    if (bell) bell.style.visibility = 'hidden';
    if (panel) panel.style.display = 'none';
}

export function showNotifBell() {
    const bell = document.getElementById('btn-notif-bell');
    if (bell) bell.style.visibility = '';
}
