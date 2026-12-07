// core/config.js — 全域常數

// 本機開發判定。除了 localhost，也認私有網段 IP，這樣同一個 WiFi 下的手機
// 連 http://<mac-ip>:5002 時仍然走本地 emulator + 本地 backend，
// 而不是誤連正式後端（AWS EC2）。
const HOSTNAME = window.location.hostname;
const PRIVATE_IP_RE = /^(10\.|127\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/;
const NATIVE_DEV_HOST_KEY = 'phubbing_native_dev_host';
const PRODUCTION_BACKEND_HOST = '35-73-255-236.sslip.io';
const nativeRuntimeConfig = window.PHUBBING_NATIVE_CONFIG || {};
const isNativeApp = Boolean(
    window.Capacitor?.isNativePlatform?.()
    || ['ios', 'android'].includes(window.Capacitor?.getPlatform?.())
);

function normalizeHost(value) {
    return String(value || '')
        .trim()
        .replace(/^https?:\/\//, '')
        .replace(/\/.*$/, '')
        .replace(/:\d+$/, '');
}

function readNativeDevHost() {
    if (!isNativeApp) return '';
    const params = new URLSearchParams(window.location.search || '');
    const queryHost = normalizeHost(params.get('devHost'));
    if (queryHost) {
        try { localStorage.setItem(NATIVE_DEV_HOST_KEY, queryHost); } catch (_) {}
        return queryHost;
    }
    try {
        const storedHost = normalizeHost(localStorage.getItem(NATIVE_DEV_HOST_KEY));
        if (storedHost) return storedHost;
    } catch (_) {}
    return normalizeHost(nativeRuntimeConfig.devHost);
}

const nativeDevHost = readNativeDevHost();
const nativeBackendHost = normalizeHost(nativeRuntimeConfig.backendHost) || PRODUCTION_BACKEND_HOST;
const isLocalFrontend = isNativeApp
    ? Boolean(nativeDevHost)
    : ['localhost', '127.0.0.1'].includes(HOSTNAME)
    || PRIVATE_IP_RE.test(HOSTNAME);

export const IS_LOCAL_FRONTEND = isLocalFrontend;
export const IS_NATIVE_APP = isNativeApp;
export const NATIVE_DEV_HOST_STORAGE_KEY = NATIVE_DEV_HOST_KEY;

// 瀏覽器本地一律沿用「這個頁面是從哪個 host 載入的」；原生殼則必須顯式指定開發機 LAN IP。
const runtimeHost = isNativeApp ? nativeDevHost : HOSTNAME;

export const BACKEND_HOST = isLocalFrontend && runtimeHost
    ? `${runtimeHost}:8080`
    : nativeBackendHost;

const backendUsesHttps = !isLocalFrontend;
export const isSecure = isNativeApp
    ? backendUsesHttps
    : window.location.protocol === 'https:';
export const HTTP_PROTOCOL = isSecure ? 'https://' : 'http://';
export const WS_PROTOCOL = isSecure ? 'wss://' : 'ws://';

// 邀請連結／QR Code 要指向「別人的裝置打得開」的前端網址。
// 瀏覽器：就是目前這個網站。原生 App：頁面是從 App 內部的 http://localhost 載入的，
// 那個網址只有自己看得到，所以改指向網頁版（本機開發 → 開發機的 Hosting；正式 → 正式站）。
export const PRODUCTION_FRONTEND_ORIGIN = 'https://main.dm3mlaqpivp0d.amplifyapp.com';
const LOCAL_HOSTING_PORT = 5002;
export const INVITE_BASE_URL = !isNativeApp
    ? window.location.origin
    : (isLocalFrontend ? `http://${nativeDevHost}:${LOCAL_HOSTING_PORT}` : PRODUCTION_FRONTEND_ORIGIN);

// Amazon Cognito（公開的 client 設定，非機密）。對應 config/aws.env。
export const COGNITO = {
    region: 'ap-northeast-1',
    userPoolId: 'ap-northeast-1_ZZeqcm0E2',
    clientId: '1sdrgh39bdgcoquopsn58lbv81',
    domain: 'phubbing-anchor.auth.ap-northeast-1.amazoncognito.com',
};

// Web Push 的 VAPID public key（私鑰只在後端 VAPID_PRIVATE_KEY）。
export const VAPID_PUBLIC_KEY = "BGcdHVLrHCO1uVuYo3Y6SKVcOfjzjPCqel3NLO0K_A8t7L2wSrwWagw-EvSAyDhrXBPJpvKP8FaXB7-81N7FaCI";

// 9 種聚會情境設定 (與後端 CONTEXT_DEFAULTS 對應)
export const CONTEXT_CONFIGS = {
    general:     { label: '一般聚會', icon: 'party-popper',   difficulty: 'L', duration: 90,  mode: 'GATHERING' },
    meeting:     { label: '開會',     icon: 'briefcase',      difficulty: 'H', duration: 60,  mode: 'MEETING'   },
    family:      { label: '家庭聚會', icon: 'house',          difficulty: 'M', duration: 120, mode: 'FAMILY'    },
    study:       { label: '讀書會',   icon: 'book-open',      difficulty: 'M', duration: 90,  mode: 'CLASS'     },
    class:       { label: '專心上課', icon: 'graduation-cap', difficulty: 'H', duration: 50,  mode: 'CLASS'     },
    meal:        { label: '吃飯聚餐', icon: 'utensils',       difficulty: 'L', duration: 90,  mode: 'GATHERING' },
    date:        { label: '約會',     icon: 'heart',          difficulty: 'M', duration: 120, mode: 'GATHERING' },
    social:      { label: '認識新朋友', icon: 'handshake',    difficulty: 'M', duration: 120, mode: 'GATHERING' },
    outdoor:     { label: '旅行',     icon: 'plane',          difficulty: 'L', duration: 180, mode: 'GATHERING' },
};

export const DIFFICULTY_LABELS = { L: '輕鬆', M: '標準', H: '嚴格' };

// 目前有對應透明素材的四種身體；避免顯示能選、實際卻不生效的假選項。
export const PET_BODY_OPTIONS = ['🐶', '🐱', '🐰', '🦊'];

// ── 聚會設定頁「顯示用」資料 ──
// 意圖暫離的次數/時長是顯示給使用者看的；真正的 enforcement 在後端 backend/intent.py。
// 這裡是鏡像，且由 tests/project-invariants 讀後端比對，確保兩邊永遠一致（不會顯示錯）。
export const EXEMPT_BUDGET_BY_CONTEXT = {
    general: 3, meeting: 2, family: 2, study: 2, class: 0,
    meal: 2, date: 1, social: 1, outdoor: 1,
};
export const EXEMPT_WINDOW_SEC = { L: 180, M: 120, H: 60 };
// 不跟難度走、固定長度的情境（開會要接客戶電話，嚴格難度的 1 分鐘太短）
export const EXEMPT_WINDOW_SEC_BY_CONTEXT = { meeting: 300 };
export function exemptWindowSec(context, difficulty) {
    return EXEMPT_WINDOW_SEC_BY_CONTEXT[context] ?? EXEMPT_WINDOW_SEC[difficulty] ?? 120;
}

// 主持人「開放使用手機」：哪些情境有、可以用哪些方式（顯示用鏡像；真正把關在 backend/phone_open.py）
//   timed = 老師輸入分鐘數，時間到自動結束、不能提前結束；until_end = 直到主持人按「結束開放」
export const PHONE_OPEN_MODES = { meeting: ['until_end'], class: ['timed', 'until_end'] };
export const PHONE_OPEN_MAX_MINUTES = 180;
// 大家投票「休息一下」（顯示用鏡像；真正把關在 backend/phone_open.py 的 REST_RULES）
//   旅行：在場一半以上按下就開始，最長 30 分鐘，一半以上按「結束休息」可提前結束
//   約會：兩個人都按才開始，固定 5 分鐘，不能提前結束
export const REST_RULES = {
    outdoor: { minutes: 30, needed: 'half', endVote: true },
    date: { minutes: 5, needed: 'all', endVote: false },
};
export const REST_CONTEXTS = Object.keys(REST_RULES);
export const REST_MAX_MINUTES = REST_RULES.outdoor.minutes;


// 掃碼點餐：哪些情境有「點餐」按鈕、每場可以帶出 App 幾次（顯示用鏡像；真正把關在 backend/ordering.py）
export const ORDER_CONTEXTS = ['general', 'family', 'meal'];
export const ORDER_TRIP_LIMIT = 2;

// 每個情境選定後顯示的一句注意事項（口語、非評分細節）。
export const CONTEXT_NOTES = {
    general:     '輕鬆聊天為主，手機偶爾看一下沒關係。',
    meeting:     '開會以專注為主，臨時要接電話可以暫離一下。',
    family:      '家人難得聚在一起，手機先收著，多聊幾句。',
    study:       '讀書會重視專注，查資料可以短暫暫離。',
    class:       '最嚴格模式，學生不能自己暫離；要查資料時由老師開放。',
    meal:        '用餐可以拍照、看菜單，手機使用比較寬容。',
    date:        '重視兩人相處，盡量別一直看手機。',
    social:      '把注意力放在眼前的人，聊開了氣氛自然就好。',
    outdoor:     '出門旅行一起走走看看，手機用來拍照、導航都方便。',
};
