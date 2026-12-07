import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const read = (p) => readFileSync(new URL(`../${p}`, import.meta.url), 'utf8');

test('iOS Google sign-in: site redirect, App scheme and native sign-in sheet stay in sync', () => {
  const auth = read('frontend/core/auth.js');
  const html = read('frontend/index.html');
  const swift = read('ios/App/App/LockStatePlugin.swift');
  const scheme = auth.match(/APP_OAUTH_SCHEME = '([^']+)'/)[1];
  const prefix = auth.match(/APP_OAUTH_STATE_PREFIX = '([^']+)'/)[1];
  // 正式網站收到 App 發起的回跳（state 以 prefix 開頭）要轉到 App 的網址
  assert.match(html, new RegExp(`indexOf\\('${prefix.replace('.', '\\.')}'\\) === 0`));
  assert.ok(html.includes(`'${scheme}://oauth?'`), 'index.html must forward to the App scheme');
  // 轉址要在其他 script 之前跑，才不會先把整個網站載入
  assert.ok(html.indexOf(`${scheme}://oauth`) < html.indexOf('<script src='), 'redirect must run before other scripts');
  // App 用系統登入視窗（Google 不允許內嵌網頁登入），回呼網址用正式網站（已在 Cognito 白名單）
  assert.match(swift, /CAPPluginMethod\(name: "authenticate"/);
  assert.match(swift, /ASWebAuthenticationSession\(url: url, callbackURLScheme: scheme\)/);
  assert.match(auth, /const redirectUri = `\$\{PRODUCTION_FRONTEND_ORIGIN\}\/`;/);
});

test('the iOS App never sends the local development token (its page is also served from localhost)', () => {
  const pet = read('frontend/views/pet-tamagotchi/pet-tamagotchi.js');
  assert.match(pet, /const _isDevHost = !IS_NATIVE_APP && \(location\.hostname === 'localhost'/);
  // 開發帳號與測試按鈕只能經由 _isDevHost 判斷，不能再各自看網址
  assert.equal((pet.match(/location\.hostname ===/g) || []).length, 2, 'only the _isDevHost definition may check the hostname');
});
