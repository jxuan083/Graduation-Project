export const PRIVACY_POLICY_VERSION = '2026-10-21-aws-v1';
let pendingConsent = null;

// Every OAuth attempt requires an explicit choice; no preselected or device-wide consent.
export function requestPrivacyConsent() {
    if (pendingConsent) return pendingConsent;
    if (!document.querySelector('[data-privacy-style]')) {
        const style = document.createElement('link');
        style.rel = 'stylesheet';
        style.href = './styles/privacy.css';
        style.dataset.privacyStyle = '';
        document.head.appendChild(style);
    }
    pendingConsent = new Promise((resolve) => {
        const previousFocus = document.activeElement;
        const dialog = document.createElement('dialog');
        dialog.className = 'privacy-dialog';
        dialog.setAttribute('aria-labelledby', 'privacy-consent-title');
        dialog.innerHTML = `
            <form>
                <header>
                    <h2 id="privacy-consent-title">隱私權政策與同意</h2>
                    <p>使用 Google 登入或註冊前，請先閱讀並同意隱私權政策。</p>
                    <a href="./privacy.html" target="_blank" rel="noopener">另開完整政策頁面</a>
                </header>
                <iframe src="./privacy.html" title="聚吧！系統隱私權政策" sandbox="allow-popups allow-popups-to-escape-sandbox"></iframe>
                <footer>
                    <label class="privacy-check"><input type="checkbox" required name="consent"><span>我已閱讀並同意「聚吧！」系統隱私權政策。</span></label>
                    <div class="privacy-actions"><button type="button" data-cancel>暫不同意</button><button type="submit" disabled>同意並繼續 Google 登入</button></div>
                </footer>
            </form>`;
        const checkbox = dialog.querySelector('input');
        const submit = dialog.querySelector('[type="submit"]');
        checkbox.addEventListener('change', () => { submit.disabled = !checkbox.checked; });
        dialog.querySelector('form').addEventListener('submit', (event) => {
            event.preventDefault();
            if (checkbox.checked) dialog.close('accepted');
        });
        dialog.querySelector('[data-cancel]').addEventListener('click', () => dialog.close('cancelled'));
        dialog.addEventListener('close', () => {
            const accepted = dialog.returnValue === 'accepted' && checkbox.checked;
            dialog.remove();
            pendingConsent = null;
            previousFocus?.focus?.();
            resolve(accepted);
        }, { once: true });
        document.body.appendChild(dialog);
        dialog.showModal();
    });
    return pendingConsent;
}
