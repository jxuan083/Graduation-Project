// views/group/group.js — 群組詳情頁（front-preview screen-group）
// 中樞頁：成員、群組寵物（空/有）、最近聚會；再導向設定/聊天/邀請/寵物養成。
import { miniCompanionMarkup, bindMiniCompanion } from '../../features/pets/mini-companion.js';
import { back, register, switchView } from '../../core/router.js';
import { state } from '../../core/state.js';
import { apiFetch } from '../../core/api.js';
import { t } from '../../core/i18n.js';
import { formatModeLabel } from '../../utils/format.js';
import { showToast } from '../../utils/toast.js';
import { hideNotifBell, showNotifBell } from '../../core/chrome.js?v=95';

const AVATAR_COLORS = ['#a8c8e8', '#f5c6b8', '#b8e4c6', '#f5e4a8', '#d8b8e8', '#e8c8a8', '#c8d8e8'];

export function init() {
    register('view-group', {
        element: document.getElementById('view-group'),
        onShow: onShow,
        onHide: () => { document.getElementById('mini-person-dialog').close(); showNotifBell(); },
    });

    // Move panel to body so position:fixed escapes overflow:hidden ancestors (iOS Safari fix)
    document.body.appendChild(document.getElementById('grp-notif-panel'));

    document.getElementById('btn-group-back').onclick = back;
    document.getElementById('btn-mini-pet-person').onclick = openMiniPerson;
    document.getElementById('mini-person-cancel').onclick = () => document.getElementById('mini-person-dialog').close();
    document.getElementById('mini-person-form').onsubmit = saveMiniPerson;

    document.getElementById('btn-group-settings').onclick = () => {
        if (state.currentGroupDetail) switchView('view-group-setup');
    };

    // 群組聊天室
    document.getElementById('btn-group-chat').onclick = () => {
        if (state.currentGroupDetail) switchView('view-group-chat');
    };

    // 群組通知
    document.getElementById('btn-group-notif').onclick = async (e) => {
        e.stopPropagation();
        const panel = document.getElementById('grp-notif-panel');
        const isOpen = panel.style.display !== 'none';
        if (!isOpen) {
            const rect = e.currentTarget.getBoundingClientRect();
            panel.style.top = (rect.bottom + 4) + 'px';
        }
        panel.style.display = isOpen ? 'none' : 'flex';
        if (!isOpen) await loadGroupNotifications();
    };
    document.getElementById('btn-grp-notif-close').onclick = () => {
        document.getElementById('grp-notif-panel').style.display = 'none';
    };
    document.addEventListener('click', (e) => {
        const panel = document.getElementById('grp-notif-panel');
        const bell = document.getElementById('btn-group-notif');
        if (panel && panel.style.display !== 'none' &&
            !panel.contains(e.target) && e.target !== bell && !bell?.contains(e.target)) {
            panel.style.display = 'none';
        }
    });

    // Adoption and care share one group-owned pet flow; no photo is required.
    const openPet = () => {
        if (!state.currentGroupDetail) return;
        state.tamagotchiGroupId = state.currentGroupDetail.group_id;
        switchView('view-pet-tamagotchi');
    };
    document.getElementById('btn-group-pet-create').onclick = openPet;
    document.getElementById('btn-group-pet-regen').onclick = () => { state.tamagotchiChooseCharacter = true; openPet(); };

    document.getElementById('btn-group-pet-tama').onclick = () => {
        state.tamagotchiGroupId = state.currentGroupDetail?.group_id || null;
        switchView('view-pet-tamagotchi');
    };

    document.getElementById('btn-group-all-meetings').onclick = async () => {
        const { openMeetingsList } = await import('../../features/meetings/controller.js');
        openMeetingsList();
    };
}

async function onShow() {
    hideNotifBell();
    const g = state.currentGroupDetail;
    if (!g) { switchView('view-home', { replace: true }); return; }

    // 先用手上的基本資料畫，再抓完整詳情
    document.getElementById('group-title').textContent = g.name || t('群組');
    renderMembers(g);
    renderPet(g);
    renderMeetings(g.group_id);
    checkGroupNotifBadge(g.group_id);

    try {
        const { fetchGroupDetail } = await import('../../features/groups/controller.js?v=89');
        const full = await fetchGroupDetail(g.group_id);
        if (full) {
            state.currentGroupDetail = { ...g, ...full };
            document.getElementById('group-title').textContent = full.name || g.name || t('群組');
            renderMembers(full);
            renderPet(full);
        }
    } catch (err) {
        console.warn('[group] fetchGroupDetail failed:', err);
    }
    if (window.lucide) window.lucide.createIcons();
}

function renderMembers(g) {
    const row = document.getElementById('group-members-row');
    const countEl = document.getElementById('grp-detail-member-count');
    const members = g.members || [];
    // /api/groups 列表項沒有 members[]/member_count，但有 member_uids；群組詳情才有 members[]
    countEl.textContent = members.length || g.member_count || (g.member_uids?.length ?? 0);
    if (!row) return;

    const cells = members.map((m, i) => {
        const name = m.nickname || m.uid || '';
        const initial = escHtml((name[0] || '?').toUpperCase());
        const color = AVATAR_COLORS[i % AVATAR_COLORS.length];
        const isCreator = m.uid === g.creator_uid;
        const photo = m.photoURL || '';
        const av = photo
            ? `<div class="grp-member-av" style="overflow:hidden;"><img src="${escHtml(photo)}" style="width:100%;height:100%;object-fit:cover;border-radius:50%;"></div>`
            : `<div class="grp-member-av" style="background:${color};">${initial}</div>`;
        return `<div class="grp-member-item">
            ${av}
            <span class="grp-member-name">${escHtml(name)}</span>
            ${isCreator ? '<span class="grp-host-badge">房主</span>' : ''}
        </div>`;
    }).join('');

    row.innerHTML = cells +
        `<button class="grp-invite-member-btn" id="btn-group-invite">＋ 邀請</button>`;

    const inviteBtn = document.getElementById('btn-group-invite');
    if (inviteBtn) inviteBtn.onclick = () => { if (state.currentGroupDetail) switchView('view-group-invite'); };
}

async function renderMeetings(groupId) {
    const listEl = document.getElementById('group-meetings-list');
    const emptyEl = document.getElementById('group-meetings-empty');
    if (!listEl || !groupId) return;
    listEl.innerHTML = '';
    try {
        const { res, data } = await apiFetch(`/api/groups/${encodeURIComponent(groupId)}/meetings?limit=5`);
        const meetings = (res.ok && data?.meetings) || [];
        if (!meetings.length) {
            emptyEl.style.display = '';
            return;
        }
        emptyEl.style.display = 'none';
        listEl.innerHTML = meetings.map(m => {
            const date = fmtMeetingDate(m.ended_at);
            const mode = escHtml(t(formatModeLabel(m.mode)));
            return `<button class="grp-meeting-item" data-id="${escHtml(m.id)}">
                <div class="grp-meeting-info">
                    <p class="grp-meeting-mode">${mode}</p>
                    <p class="grp-meeting-meta">${escHtml(t('{members} 人 · {minutes} 分鐘 · {date}', { members: m.member_count || 0, minutes: m.duration_minutes || 0, date }))}</p>
                </div>
                <svg width="14" height="14" viewBox="0 0 26 14.73" fill="none" style="transform:rotate(180deg);flex-shrink:0;"><path d="M25 7.36H1M1 7.36L8 1M1 7.36L8 13.73" stroke="var(--brown)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </button>`;
        }).join('');
        listEl.querySelectorAll('.grp-meeting-item').forEach(btn => {
            btn.onclick = async () => {
                const { openMeetingDetail } = await import('../../features/meetings/controller.js');
                openMeetingDetail(btn.dataset.id);
            };
        });
    } catch (err) {
        console.warn('[group] renderMeetings failed:', err);
        emptyEl.style.display = '';
    }
}

function fmtMeetingDate(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleDateString('zh-TW', { month: 'numeric', day: 'numeric' });
}

function renderPet(g) {
    const empty = document.getElementById('group-pet-empty');
    const has = document.getElementById('group-pet-has');
    const hasPet = Boolean(g.pet_face_url);

    empty.style.display = hasPet ? 'none' : '';
    has.style.display = hasPet ? '' : 'none';
    document.getElementById('btn-group-pet-create').textContent = g.creator_uid === state.currentUser?.uid ? '領養群組寵物' : '看看領養方式';
    document.getElementById('btn-group-pet-regen').style.display = g.creator_uid !== state.currentUser?.uid || g.pet_character_id === 'puppy-v1' ? 'none' : '';
    document.getElementById('group-pet-img').classList.toggle('is-illustrated-pet', Boolean(g.pet_character_id));
    if (!hasPet) return;

    document.getElementById('btn-mini-pet-person').hidden = g.creator_uid !== state.currentUser?.uid;
    const mini = document.getElementById('group-mini-companion');
    mini.innerHTML = miniCompanionMarkup(g,{interactive:true});
    bindMiniCompanion(mini,{onEnter:()=>{
        state.tamagotchiGroupId = g.group_id;
        switchView('view-pet-tamagotchi');
    }});
    document.getElementById('group-pet-name').textContent = g.pet_name || t('群組寵物');
    const img = document.getElementById('group-pet-img');
    if (g.pet_face_url) { img.src = g.pet_face_url; img.style.display = 'none'; }
    else { img.style.display = 'none'; }

    // HP 愛心（滿 5 顆）
    const hp = Math.max(0, Math.min(5, g.pet_hp ?? 0));
    const hpEl = document.getElementById('group-pet-hp');
    hpEl.innerHTML = Array.from({ length: 5 }, (_, i) =>
        `<span class="grp-pet-heart${i < hp ? '' : ' grp-pet-heart-empty'}">${i < hp ? '❤️' : '🤍'}</span>`
    ).join('');

    // 能量
    const energy = g.pet_energy ?? 0;
    const maxE = g.pet_max_energy ?? 100;
    const pct = maxE > 0 ? Math.round((energy / maxE) * 100) : 0;
    document.getElementById('group-pet-energy-fill').style.width = `${pct}%`;
    document.getElementById('group-pet-energy-val').textContent = energy;
}

function escHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function _relativeTime(date) {
    const diff = Math.floor((Date.now() - date.getTime()) / 1000);
    if (diff < 60) return t('剛剛');
    if (diff < 3600) return t('{n} 分鐘前', { n: Math.floor(diff / 60) });
    if (diff < 86400) return t('{n} 小時前', { n: Math.floor(diff / 3600) });
    return t('{n} 天前', { n: Math.floor(diff / 86400) });
}

async function checkGroupNotifBadge(groupId) {
    const badge = document.getElementById('grp-notif-badge');
    if (!badge) return;
    try {
        const { res, data } = await apiFetch(`/api/groups/${encodeURIComponent(groupId)}/messages?type=system&limit=1`);
        if (!res.ok || !data?.messages?.length) { badge.style.display = 'none'; return; }
        const latestTs = new Date(data.messages[0].created_at).getTime();
        const seenTs = parseInt(localStorage.getItem(`grp-notif-seen:${groupId}`) || '0', 10);
        badge.style.display = latestTs > seenTs ? '' : 'none';
    } catch {
        badge.style.display = 'none';
    }
}

async function loadGroupNotifications() {
    const groupId = state.currentGroupDetail?.group_id;
    const list = document.getElementById('grp-notif-list');
    if (!groupId || !list) return;
    list.innerHTML = `<li class="notif-empty">${t('載入中…')}</li>`;
    try {
        const { res, data } = await apiFetch(`/api/groups/${encodeURIComponent(groupId)}/messages?type=system&limit=30`);
        if (!res.ok || !data?.messages) {
            list.innerHTML = `<li class="notif-empty">${t('載入失敗')}</li>`;
            return;
        }
        const msgs = [...data.messages].reverse();
        list.innerHTML = '';
        for (const m of msgs) {
            const li = document.createElement('li');
            li.className = 'notif-item';
            const timeStr = m.created_at ? _relativeTime(new Date(m.created_at)) : '';
            li.innerHTML = `<div>${escHtml(m.text || '')}</div>${timeStr ? `<div class="notif-item-time">${escHtml(timeStr)}</div>` : ''}`;
            list.appendChild(li);
        }
        // mark as seen — store latest message timestamp (server time) so comparison stays consistent
        if (msgs.length > 0) {
            const latestMsgTs = new Date(msgs[0].created_at).getTime();
            localStorage.setItem(`grp-notif-seen:${groupId}`, latestMsgTs.toString());
        }
        const badge = document.getElementById('grp-notif-badge');
        if (badge) badge.style.display = 'none';
    } catch {
        list.innerHTML = `<li class="notif-empty">${t('載入失敗')}</li>`;
    }
}


function openMiniPerson() {
    const group=state.currentGroupDetail;
    if(!group || group.creator_uid!==state.currentUser?.uid)return;
    const select=document.getElementById('mini-person-select');select.replaceChildren();
    const base=new Option(t('使用原本角色'), '');select.add(base);
    for(const member of group.members || [])select.add(new Option(member.nickname || member.uid,member.uid));
    select.value=group.pet_target_uid || '';
    document.getElementById('mini-person-error').textContent='';
    document.getElementById('mini-person-dialog').showModal();
}
async function saveMiniPerson(event) {
    event.preventDefault();const group=state.currentGroupDetail;
    const button=document.getElementById('mini-person-save');if(button.disabled || !group)return;
    const target=document.getElementById('mini-person-select').value;
    button.disabled=true;
    try {
        const {res,data}=await apiFetch(`/api/groups/${encodeURIComponent(group.group_id)}/pet`,{method:'PATCH',body:JSON.stringify({pet_target_uid:target})});
        if(!res.ok)throw new Error(typeof data?.detail==='string'?data.detail:t('儲存失敗，請再試一次'));
        if(state.currentGroupDetail?.group_id!==group.group_id)return;
        const member=group.members?.find(m=>m.uid===target);
        const updated={...group,pet_target_uid:target || null,pet_mini_profile:member || null};
        state.currentGroupDetail=updated;
        state.myGroups=state.myGroups.map(g=>g.group_id===group.group_id?{...g,...updated}:g);
        renderPet(updated);document.getElementById('mini-person-dialog').close();
    }catch(error){document.getElementById('mini-person-error').textContent=error.message;}
    finally{button.disabled=false;}
}
