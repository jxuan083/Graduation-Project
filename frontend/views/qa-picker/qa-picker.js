// views/qa-picker/qa-picker.js — 房主從題庫挑一題
import { back, register, switchView } from '../../core/router.js';
import { state } from '../../core/state.js';
import { sendAction } from '../../core/ws.js';
import { apiFetch } from '../../core/api.js';
import { t } from '../../core/i18n.js';

function selectTab(tab) {
    state.qpickerCurrentTab = tab;
    document.getElementById('qpick-tab-mine').classList.toggle('active', tab === 'mine');
    document.getElementById('qpick-tab-public').classList.toggle('active', tab === 'public');
}

export function init() {
    register('view-qa-picker', { element: document.getElementById('view-qa-picker') });
    document.getElementById('btn-qpick-back').onclick = back;
    document.getElementById('qpick-tab-mine').onclick = () => { selectTab('mine'); refreshQaPickerList(); };
    document.getElementById('qpick-tab-public').onclick = () => { selectTab('public'); refreshQaPickerList(); };
}

export async function openQaManualPicker() {
    selectTab('mine');
    switchView('view-qa-picker');
    // 個人題庫還沒有題目（新帳號通常如此）就直接切到公共題庫，不要讓人以為整個題庫是空的
    if ((await refreshQaPickerList()) === 0 && state.qpickerCurrentTab === 'mine') {
        selectTab('public');
        await refreshQaPickerList();
    }
}

async function refreshQaPickerList() {
    const listEl = document.getElementById('qpick-list');
    const emptyEl = document.getElementById('qpick-empty');
    listEl.innerHTML = '<p class="hint">載入中...</p>';
    emptyEl.style.display = 'none';

    try {
        const path = state.qpickerCurrentTab === 'mine' ? '/api/questions' : '/api/public_questions';
        const { data } = await apiFetch(path);
        const questions = (data && data.questions) || [];
        listEl.innerHTML = '';
        if (!questions.length) {
            emptyEl.innerText = state.qpickerCurrentTab === 'mine'
                ? '你的個人題庫還沒有題目'
                : '公共題庫目前是空的';
            emptyEl.style.display = 'block';
            return 0;
        }
        questions.forEach(q => {
            const item = document.createElement('div');
            item.className = 'qbank-item';
            item.style.cursor = 'pointer';

            const qText = document.createElement('div');
            qText.className = 'qbank-item-q';
            qText.innerText = q.question;
            item.appendChild(qText);

            const opts = document.createElement('div');
            opts.className = 'qbank-item-opts';
            (q.options || []).forEach((opt, idx) => {
                const span = document.createElement('span');
                span.className = 'qbank-item-opt';
                if (q.has_answer && q.correct_index === idx) span.classList.add('correct');
                span.innerText = opt;
                opts.appendChild(span);
            });
            item.appendChild(opts);

            item.onclick = () => {
                if (!sendAction('START_QA', { source: 'specific', question_id: q.id })) {
                    alert(t('連線中斷'));
                }
            };
            listEl.appendChild(item);
        });
        return questions.length;
    } catch (err) {
        listEl.innerHTML = '';
        emptyEl.innerText = t('讀取失敗:') + (err.message || err);
        emptyEl.style.display = 'block';
        return null;   // 讀取失敗：不自動切分頁，讓錯誤訊息留在畫面上
    }
}
