import { test, expect } from '@playwright/test';

test.beforeEach(async ({ page }) => {
    await page.goto('/privacy.html');
});

async function openConsent(page) {
    await page.evaluate(async () => {
        const { requestPrivacyConsent } = await import('/core/privacy-consent.js');
        window.consentResult = null;
        requestPrivacyConsent().then(value => { window.consentResult = value; });
    });
}

test('complete policy is readable on mobile and uses AWS', async ({ page }) => {
    await expect(page.locator('h2')).toHaveCount(12);
    await expect(page.getByText('Amazon Cognito：', { exact: false })).toBeVisible();
    await expect(page.getByRole('link', { name: '112306005@g.nccu.edu.tw' })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('checkbox is required, cancel declines and reopening clears consent', async ({ page }) => {
    await openConsent(page);
    const checkbox = page.getByRole('checkbox');
    const submit = page.getByRole('button', { name: '同意並繼續 Google 登入' });
    await expect(checkbox).not.toBeChecked();
    await expect(submit).toBeDisabled();
    await checkbox.check();
    await expect(submit).toBeEnabled();
    await checkbox.uncheck();
    await expect(submit).toBeDisabled();
    await page.getByRole('button', { name: '暫不同意' }).click();
    await expect.poll(() => page.evaluate(() => window.consentResult)).toBe(false);
    await openConsent(page);
    await expect(checkbox).not.toBeChecked();
    await checkbox.check();
    await submit.click();
    await expect.poll(() => page.evaluate(() => window.consentResult)).toBe(true);
    await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('Escape cancels and policy text loads inside the dialog', async ({ page }) => {
    await openConsent(page);
    await expect(page.frameLocator('iframe').getByRole('heading', { name: '系統隱私權政策', exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect.poll(() => page.evaluate(() => window.consentResult)).toBe(false);
});

test('cancelling Google consent never starts OAuth', async ({ page }) => {
    let oauthRequests = 0;
    await page.route('**/oauth2/authorize?**', route => { oauthRequests++; return route.abort(); });
    await page.evaluate(async () => {
        const { doGoogleLogin } = await import('/core/auth.js');
        window.loginFinished = false;
        doGoogleLogin().then(() => { window.loginFinished = true; });
    });
    await page.getByRole('button', { name: '暫不同意' }).click();
    await expect.poll(() => page.evaluate(() => window.loginFinished)).toBe(true);
    expect(oauthRequests).toBe(0);
    expect(await page.evaluate(() => sessionStorage.getItem('phubbing_cognito_pkce'))).toBeNull();
});

for (const saveSucceeds of [true, false]) {
    test(`OAuth callback ${saveSucceeds ? 'saves consent before session' : 'does not log in when consent save fails'}`, async ({ page }) => {
        const token = `e30.${Buffer.from(JSON.stringify({ sub: 'privacy-e2e', email: 'test@example.test' })).toString('base64url')}.test`;
        let consentPayload = null;
        await page.route('**/oauth2/token', route => route.fulfill({ json: { id_token: token, expires_in: 3600, refresh_token: 'fake' } }));
        await page.route('**/api/privacy/consent', async route => {
            consentPayload = route.request().postDataJSON();
            expect(route.request().headers().authorization).toBe(`Bearer ${token}`);
            expect(await page.evaluate(() => localStorage.getItem('phubbing_cognito_session'))).toBeNull();
            return route.fulfill({ status: saveSucceeds ? 200 : 503, json: { status: saveSucceeds ? 'success' : 'error' } });
        });
        await page.route('**/api/me', route => route.fulfill({ json: { status: 'success', profile: { uid: 'privacy-e2e' } } }));
        await page.evaluate(async () => {
            sessionStorage.setItem('phubbing_cognito_pkce', JSON.stringify({ verifier: 'test-verifier', state: 'test-state', privacyVersion: '2026-10-21-aws-v1' }));
            history.replaceState(null, '', '/privacy.html?code=test-code&state=test-state');
            const { listenAuthChanges } = await import('/core/auth.js');
            await listenAuthChanges();
        });
        expect(consentPayload).toEqual({ accepted: true, version: '2026-10-21-aws-v1' });
        const session = await page.evaluate(() => localStorage.getItem('phubbing_cognito_session'));
        if (saveSucceeds) expect(JSON.parse(session).idToken).toBe(token);
        else expect(session).toBeNull();
    });
}
