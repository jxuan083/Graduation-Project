import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

test('a member who missed SYNC_STARTED (reconnected, or joined after the host pressed start) goes to the sync ritual', () => {
  const src = readFileSync(new URL('../frontend/core/wsHandlers.js', import.meta.url), 'utf8');
  const body = src.slice(src.indexOf('function handleRoomUpdate'), src.indexOf('function handleSyncStarted'));
  // 同步要全部成員長按完成；有人卡在等待室，整場都進不去
  assert.match(body, /rs\.status === 'SYNCING' && \['HOME', 'WAITING'\]\.includes\(state\.currentPhase\)/);
  assert.match(body, /handleSyncStarted\(/);
});
