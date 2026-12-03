"""聚會房間流程的行程內測試：真的走 FastAPI 的 HTTP + WebSocket，Firestore 換成假的。

驗證 main.py 把訊號接到 attendance.py 的接線：重連保留狀態、個人離開／加回、
主持人交棒、暫離延長與超時、單一結算路徑。需要 fastapi（CI 只跑純函式測試時自動略過）。
"""
import asyncio
import os
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

try:
    os.environ.setdefault("DOCSTORE", "memory")   # 不連 DynamoDB；測試裡再換成假的 db
    from fastapi.testclient import TestClient
    import main
except Exception as _import_err:  # noqa: BLE001
    TestClient = None
    main = None
    _SKIP_REASON = f"fastapi / main 無法載入：{_import_err}"
else:
    _SKIP_REASON = ""

MIN = 60_000
T0 = 1_700_000_000_000


class _Snap:
    def __init__(self, data=None):
        self.exists = data is not None
        self._data = dict(data or {})

    def to_dict(self):
        return dict(self._data)


class _Doc:
    def __init__(self, db, path):
        self._db, self._path = db, path

    def set(self, data, merge=False):
        self._db.writes.setdefault(self._path, {}).update(data)

    def update(self, data):
        self._db.writes.setdefault(self._path, {}).update(data)

    def get(self, *args, **kwargs):
        return _Snap(self._db.writes.get(self._path))

    def collection(self, name):
        return _Col(self._db, f"{self._path}/{name}")


class _Col:
    def __init__(self, db, path):
        self._db, self._path = db, path

    def document(self, doc_id):
        return _Doc(self._db, f"{self._path}/{doc_id}")

    def where(self, *args, **kwargs):
        return self

    def limit(self, *args):
        return self

    def stream(self):
        return []


class _FakeDb:
    def __init__(self):
        self.writes = {}

    def collection(self, name):
        return _Col(self, name)


class _Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@unittest.skipIf(main is None, _SKIP_REASON)
class RoomFlowTest(unittest.TestCase):
    def setUp(self):
        self._saved = (main.db, main._now_ms, main._verify_id_token)
        self.db = _FakeDb()
        self.clock = _Clock()
        main.db = self.db
        main._now_ms = self.clock
        main._verify_id_token = lambda token: {"uid": token, "name": token}   # 測試用：token 就是 uid
        main.rooms.clear()
        main.manager.active_connections.clear()
        self._client_cm = TestClient(main.app)
        self.client = self._client_cm.__enter__()
        self._sockets = []

    def tearDown(self):
        for cm in self._sockets:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
        self._client_cm.__exit__(None, None, None)
        main.db, main._now_ms, main._verify_id_token = self._saved
        main.rooms.clear()
        main.manager.active_connections.clear()

    # ── helpers ──
    def auth(self, uid):
        return {"Authorization": f"Bearer {uid}"}

    def connect(self, room_id, uid):
        cm = self.client.websocket_connect(f"/ws/{room_id}/{uid}?nickname={uid}")
        ws = cm.__enter__()
        self._sockets.append(cm)
        ws.send_json({"action": "AUTH", "token": uid, "nickname": uid})
        self.assertEqual(ws.receive_json()["type"], "AUTH_OK")
        return ws

    def until(self, ws, msg_type):
        """讀到指定類型的訊息為止（中間的略過）。"""
        for _ in range(50):
            msg = ws.receive_json()
            if msg["type"] == msg_type:
                return msg
        self.fail(f"never received {msg_type}")

    def start(self, *member_uids, context="general", difficulty="M"):
        """host 建房 → 所有人進房 → 同步定錨 → ACTIVE（時間點 T0）。"""
        for uid in ("host",) + member_uids:
            consent = self.client.post("/api/privacy/consent", headers=self.auth(uid),
                                       json={"accepted": True, "version": main.PRIVACY_POLICY_VERSION})
            self.assertEqual(consent.status_code, 200, consent.text)
        res = self.client.post("/api/create_room", headers=self.auth("host"),
                               json={"context": context, "difficulty": difficulty})
        self.assertEqual(res.status_code, 200, res.text)
        room_id = res.json()["room_id"]
        socks = {}
        for uid in ("host",) + member_uids:
            socks[uid] = self.connect(room_id, uid)
        socks["host"].send_json({"action": "START_SYNC"})
        for uid, ws in socks.items():
            ws.send_json({"action": "SYNC_PROGRESS", "progress": 100})
        for ws in socks.values():
            self.until(ws, "ANCHOR_ESTABLISHED")
        self.assertEqual(main.rooms[room_id]["status"], "ACTIVE")
        return room_id, socks

    def leave(self, room_id, uid, **body):
        return self.client.post(f"/api/rooms/{room_id}/leave", headers=self.auth(uid), json=body)

    def mirror(self, room_id, uid):
        return self.db.writes.get(f"users/{uid}/meetings/{room_id}")

    def final_mirror(self, room_id, uid, timeout=2.0):
        """結算時先廣播 SESSION_ENDED 再寫個人紀錄：等最終的那份寫好（有 total_room_deviations）再讀。"""
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            m = self.mirror(room_id, uid)
            if m and "total_room_deviations" in m:
                return m
            time.sleep(0.02)
        return self.mirror(room_id, uid)

    # ── tests ──
    def test_reconnect_keeps_deviations_and_exemption_budget(self):
        room_id, socks = self.start("a")
        self.clock.now = T0 + 2 * MIN
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.assertEqual(self.until(socks["a"], "INTENT_GRANTED")["remaining"], 2)   # 一般聚會 3 次
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "visible"})
        self.clock.now = T0 + 6 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 2})
        self.until(socks["a"], "DEVIATION_RECORDED")

        socks["a"].close()
        self.until(socks["host"], "DEVIATION_RECORDED")
        self.until(socks["host"], "ROOM_UPDATE")                    # a 斷線
        self.assertEqual(main.rooms[room_id]["members"]["a"]["state"], "DISCONNECTED")
        self.connect(room_id, "a")

        m = main.rooms[room_id]["members"]["a"]
        self.assertEqual(m["state"], "CONNECTED")
        self.assertEqual(m["exempt_count_used"], 1)                 # 重連不會把暫離次數補回來
        self.assertEqual(m["deviations"], 2)
        self.assertEqual(main.rooms[room_id]["all_participants"]["a"]["deviations"], 2)
        self.assertEqual(main.rooms[room_id]["all_participants"]["a"].get("rejoin_count", 0), 0)

    def test_leave_rejoin_handover_and_single_settlement(self):
        room_id, socks = self.start("a", "b")
        room = main.rooms[room_id]

        self.clock.now = T0 + 5 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 2})
        self.until(socks["a"], "DEVIATION_RECORDED")

        # a 在第 20 分鐘離開：當下結算並存檔，其他人繼續
        self.clock.now = T0 + 20 * MIN
        res = self.leave(room_id, "a")
        self.assertEqual(res.status_code, 200, res.text)
        left = res.json()
        self.assertEqual((left["duration_minutes"], left["deviations"], left["rejoins_left"]), (20, 2, 2))
        self.assertEqual(self.mirror(room_id, "a")["score"], left["score"])
        self.assertTrue(self.mirror(room_id, "a")["left_early"])
        self.assertEqual(self.until(socks["b"], "MEMBER_LEFT")["user_id"], "a")
        self.assertEqual(room["status"], "ACTIVE")
        self.assertEqual(self.leave(room_id, "a").status_code, 409)   # 已離開不能再離開一次

        # 非主持人不能結束整場
        socks["b"].send_json({"action": "END_SESSION", "duration_minutes": 20})
        self.assertEqual(self.until(socks["b"], "ACTION_REJECTED")["action"], "END_SESSION")
        self.assertEqual(self.client.post(f"/api/rooms/{room_id}/end", headers=self.auth("b"),
                                          json={"duration_minutes": 20}).status_code, 403)
        self.assertEqual(room["status"], "ACTIVE")

        # a 在第 35 分鐘加回：畫面分心歸零、累計保留
        self.clock.now = T0 + 35 * MIN
        socks["a"] = self.connect(room_id, "a")
        self.assertEqual(self.until(socks["b"], "MEMBER_REJOINED")["user_id"], "a")
        self.assertEqual(room["members"]["a"]["deviations"], 0)
        self.assertEqual(room["all_participants"]["a"]["deviations"], 2)
        self.assertEqual(room["all_participants"]["a"]["rejoin_count"], 1)

        # 房主在第 40 分鐘離開 → 自動交棒給目前專注最久的 b（a 第 35 分鐘才加回），聚會繼續
        self.clock.now = T0 + 40 * MIN
        res = self.leave(room_id, "host")
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.until(socks["a"], "HOST_CHANGED")["host_uid"], "b")
        self.assertEqual(room["host_uid"], "host")                    # 建立者不變
        self.assertEqual(room["acting_host_uid"], "b")
        self.assertEqual(room["status"], "ACTIVE")

        # 新主持人在第 60 分鐘結束 → 全員結算
        self.clock.now = T0 + 60 * MIN
        socks["b"].send_json({"action": "END_SESSION", "duration_minutes": 999})
        ended = self.until(socks["a"], "SESSION_ENDED")
        self.assertEqual(ended["duration_minutes"], 60)               # 以伺服器時間為準，不信前端傳的 999
        rows = {r["uid"]: r for r in ended["score_ranking"]}
        self.assertEqual({u: r["attended_minutes"] for u, r in rows.items()}, {"host": 40, "a": 45, "b": 60})
        self.assertEqual(rows["a"]["deviations"], 2)
        self.assertTrue(rows["host"]["left_early"])
        self.assertFalse(rows["a"]["left_early"])

        # 存檔與畫面同一份結果；重複結束（前端的 HTTP 保底）不會重算
        self.assertEqual(self.mirror(room_id, "a")["score"], rows["a"]["score"])
        self.assertEqual(self.mirror(room_id, "a")["attended_minutes"], 45)
        self.assertFalse(self.mirror(room_id, "a")["left_early"])
        self.assertEqual(self.db.writes[f"meetings/{room_id}"]["score_ranking"], ended["score_ranking"])
        self.clock.now = T0 + 90 * MIN
        again = self.client.post(f"/api/rooms/{room_id}/end", headers=self.auth("b"), json={"duration_minutes": 90})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(self.db.writes[f"meetings/{room_id}"]["duration_minutes"], 60)

    def test_rejoin_limit(self):
        room_id, socks = self.start("a")
        for i in range(2):
            self.clock.now += 2 * MIN
            self.assertEqual(self.leave(room_id, "a").status_code, 200)
            self.clock.now += MIN
            socks["a"] = self.connect(room_id, "a")
        self.clock.now += 2 * MIN
        self.assertEqual(self.leave(room_id, "a").json()["rejoins_left"], 0)

        cm = self.client.websocket_connect(f"/ws/{room_id}/a?nickname=a")
        ws = cm.__enter__()
        self._sockets.append(cm)
        ws.send_json({"action": "AUTH", "token": "a", "nickname": "a"})
        self.assertEqual(ws.receive_json()["type"], "AUTH_OK")
        self.assertEqual(ws.receive_json()["type"], "JOIN_REJECTED")
        self.assertEqual(main.rooms[room_id]["members"]["a"]["state"], "LEFT")

    def test_silent_reconnect_after_leaving_is_not_a_rejoin(self):
        room_id, socks = self.start("a")
        self.clock.now = T0 + 10 * MIN
        self.assertEqual(self.leave(room_id, "a").status_code, 200)

        cm = self.client.websocket_connect(f"/ws/{room_id}/a?nickname=a")
        ws = cm.__enter__()
        self._sockets.append(cm)
        ws.send_json({"action": "AUTH", "token": "a", "nickname": "a", "silent": True})
        self.assertEqual(ws.receive_json()["type"], "AUTH_OK")
        rejected = ws.receive_json()
        self.assertEqual(rejected["type"], "JOIN_REJECTED")
        self.assertTrue(rejected["silent"])
        self.assertEqual(rejected["result"]["duration_minutes"], 10)
        self.assertEqual(rejected["result"]["rejoins_left"], 2)           # 沒有被偷扣加回次數
        self.assertEqual(main.rooms[room_id]["members"]["a"]["state"], "LEFT")

        self.connect(room_id, "a")                                         # 使用者自己按加回才算
        self.assertEqual(main.rooms[room_id]["all_participants"]["a"]["rejoin_count"], 1)

    def test_last_person_leaving_ends_the_session(self):
        room_id, socks = self.start("a")
        self.clock.now = T0 + 10 * MIN
        self.assertEqual(self.leave(room_id, "a").status_code, 200)
        self.clock.now = T0 + 30 * MIN
        res = self.leave(room_id, "host")
        self.assertTrue(res.json()["session_ended"])
        self.assertEqual(main.rooms[room_id]["status"], "ENDED")
        record = self.db.writes[f"meetings/{room_id}"]
        self.assertEqual(record["end_reason"], "all_left")
        self.assertEqual(record["duration_minutes"], 30)
        self.assertEqual(sorted(record["participants"]), ["a", "host"])

    def test_host_role_only_moves_when_the_host_leaves(self):
        room_id, socks = self.start("a", "b")
        room = main.rooms[room_id]

        # 沒有手動交棒，也不能因為主持人斷線就接手：這兩個動作後端都不認
        socks["host"].send_json({"action": "TRANSFER_HOST", "to": "b"})
        socks["host"].close()                                      # 主持人鎖螢幕 → 連線斷了
        self.until(socks["a"], "ROOM_UPDATE")
        self.clock.now += 30 * MIN
        socks["a"].send_json({"action": "CLAIM_HOST"})
        socks["a"].send_json({"action": "START_TABOO_GAME"})       # 不是主持人 → 開不了遊戲
        socks["a"].send_json({"action": "LOG_DEVIATION"})          # a 分心一次（收到回應＝前面的訊息都處理完了）
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.assertEqual(main._att.acting_host(room), "host")
        self.assertNotEqual(room["mode"], "TABOO_GAME")
        self.assertEqual(room["members"]["host"]["state"], "DISCONNECTED")

        # 主持人按「離開聚會」→ 自動交給目前連續專注最久的 b（a 剛分心過）
        self.clock.now += 5 * MIN
        self.assertEqual(self.leave(room_id, "host").status_code, 200)
        self.assertEqual(self.until(socks["b"], "HOST_CHANGED")["host_uid"], "b")
        self.assertEqual(room["acting_host_uid"], "b")
        socks["b"].send_json({"action": "START_TABOO_GAME"})
        self.until(socks["a"], "TABOO_STARTED")

    def test_question_round_does_not_wait_for_someone_who_left(self):
        room_id, socks = self.start("a", "b")
        socks["host"].send_json({"action": "START_QA", "question": "Q", "options": ["x", "y"]})
        self.until(socks["a"], "QA_STARTED")
        socks["host"].send_json({"action": "SUBMIT_ANSWER", "answer": "x"})
        socks["a"].send_json({"action": "SUBMIT_ANSWER", "answer": "y"})
        self.assertEqual(self.until(socks["a"], "QA_PROGRESS")["total_count"], 3)
        self.assertEqual(main.rooms[room_id]["mode"], "QA_GAME")
        self.assertEqual(self.leave(room_id, "b").status_code, 200)    # b 沒作答就離開
        self.until(socks["a"], "QA_FINISHED")
        self.assertEqual(main.rooms[room_id]["mode"], "ACTIVE")

    def test_exemption_extend_then_timeout_auto_leave(self):
        room_id, socks = self.start("a")
        room = main.rooms[room_id]
        window_ms = 120_000

        self.clock.now = T0 + 10 * MIN
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.until(socks["a"], "INTENT_GRANTED")
        self.clock.now += 1_000
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "hidden"})
        self.until(socks["host"], "USER_HID_SCREEN")
        until = room["members"]["a"]["exempt_window_until_ms"]
        self.assertEqual(until, T0 + 10 * MIN + window_ms)

        # 到期後按「延長一次」：從原到期時間再加一個窗口、用掉一次暫離（一般聚會額度 3 次），且只能延長一次
        self.clock.now = until + 10_000
        res = self.client.post(f"/api/rooms/{room_id}/intent/extend", headers=self.auth("a"))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["remaining_sec"], 110)
        self.assertEqual(res.json()["remaining"], 1)
        self.assertEqual(room["members"]["a"]["exempt_count_used"], 2)
        self.assertEqual(room["members"]["a"]["exempt_window_until_ms"], until + window_ms)
        self.assertEqual(self.client.post(f"/api/rooms/{room_id}/intent/extend",
                                          headers=self.auth("a")).status_code, 409)
        self.assertEqual(self.client.post(f"/api/rooms/{room_id}/intent/extend",
                                          headers=self.auth("host")).status_code, 409)

        # 延長後仍沒回來：未滿 5 分鐘不動，滿了就視為「延長到期那一刻」離開
        for cm in self._sockets:
            cm.__exit__(None, None, None)
        self._sockets.clear()
        new_until = until + window_ms
        self.clock.now = new_until + 4 * MIN
        asyncio.run(main._sweep_rooms())
        self.assertEqual(room["members"]["a"]["state"], "DISCONNECTED")
        self.clock.now = new_until + 5 * MIN
        asyncio.run(main._sweep_rooms())
        self.assertEqual(room["members"]["a"]["state"], "LEFT")
        ap = room["all_participants"]["a"]
        self.assertEqual(ap["left_at_ms"], new_until)
        self.assertEqual(ap["leave_reason"], "exempt_timeout")
        self.assertEqual(ap["deviations"], 0)
        self.assertEqual(ap["quality_metrics"]["exempt_charged_seconds"], 120.0)   # 延長的那一截算在場不專注
        self.assertEqual(self.mirror(room_id, "a")["duration_minutes"], 14)
        self.assertEqual(room["status"], "ACTIVE")                                 # 房主還在，聚會繼續

    def test_ordering_trip_exempts_leaving_the_app_for_fifteen_minutes(self):
        room_id, socks = self.start("a", context="meal")
        room = main.rooms[room_id]

        # 被點餐網站帶出 App（付款／LINE 點餐）前先登記一次帶出
        self.clock.now = T0 + 10 * MIN
        res = self.client.post(f"/api/rooms/{room_id}/order-trip", headers=self.auth("a"))
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual((res.json()["window_sec"], res.json()["remind_sec"], res.json()["trips_left"]), (900, 600, 1))

        # 帶出期間離開 App 回報的分心不算
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "hidden"})
        self.until(socks["host"], "USER_HID_SCREEN")
        self.clock.now = T0 + 20 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 3})
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "visible"})   # 回到 App → 帶出結束
        self.until(socks["host"], "USER_WOKE_SCREEN")
        self.assertEqual(room["all_participants"]["a"]["deviations"], 0)
        self.assertEqual(room["members"]["a"]["order_window_until_ms"], 0)

        # 回來之後再離開就照一般規則算
        self.clock.now = T0 + 30 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 1})
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.assertEqual(room["all_participants"]["a"]["deviations"], 1)

        # 每場最多 2 次；不支援點餐的情境不能用
        self.assertEqual(self.client.post(f"/api/rooms/{room_id}/order-trip", headers=self.auth("a")).status_code, 200)
        room["members"]["a"]["order_window_until_ms"] = 0
        third = self.client.post(f"/api/rooms/{room_id}/order-trip", headers=self.auth("a"))
        self.assertEqual(third.status_code, 409)

    def test_quick_repeated_trips_out_are_all_counted(self):
        """回來後馬上又跳出去：第二次的分心也要記到（以前距離上次回報太近會整筆被丟掉）。"""
        room_id, socks = self.start("a", context="family", difficulty="M")   # 寬限 20 秒
        room = main.rooms[room_id]
        self.clock.now = T0 + 25_000                                    # 第一次：離開 25 秒回來 → 1 次
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 1})
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.clock.now = T0 + 48_000                                    # 2 秒後又出去 21 秒 → 1 次（距上次 23 秒）
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 1})
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.clock.now = T0 + 49_000                                    # 不合理：1 秒後說又分心 5 次 → 只記 1 次
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 5})
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.assertEqual(room["all_participants"]["a"]["deviations"], 3)

    def test_meeting_host_opens_phones_until_ending_and_late_returners_are_charged(self):
        room_id, socks = self.start("a", context="meeting", difficulty="M")   # 寬限 20 秒
        room = main.rooms[room_id]

        # 只有主持人能開放；開會不能限時
        socks["a"].send_json({"action": "OPEN_PHONES"})
        self.assertIn("主持人", self.until(socks["a"], "ACTION_REJECTED")["reason"])
        socks["host"].send_json({"action": "OPEN_PHONES", "minutes": 10})
        self.until(socks["host"], "ACTION_REJECTED")

        self.clock.now = T0 + 5 * MIN
        socks["host"].send_json({"action": "OPEN_PHONES"})
        self.assertEqual(self.until(socks["a"], "ROOM_UPDATE")["room_state"]["phone_open"]["until_ms"], 0)

        # 開放中離開 App 不算分心，也不需要暫離
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "hidden"})
        self.until(socks["host"], "USER_HID_SCREEN")
        self.clock.now = T0 + 15 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 5})
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.assertIn("不用暫離", self.until(socks["a"], "INTENT_REJECTED")["reason"])
        self.assertEqual(room["all_participants"]["a"]["deviations"], 0)

        # 主持人結束；a 在外面沒收到，70 秒後才回來 → 從「結束＋20 秒」起算補 3 次
        self.clock.now = T0 + 20 * MIN
        socks["host"].send_json({"action": "CLOSE_PHONES"})
        self.until(socks["host"], "ROOM_UPDATE")
        self.clock.now = T0 + 20 * MIN + 70_000
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "visible"})
        over = self.until(socks["a"], "PHONE_OPEN_OVERAGE")
        self.assertEqual(over["count"], 3)
        self.assertEqual(over["ended_ms"], T0 + 20 * MIN)
        self.assertEqual(room["all_participants"]["a"]["deviations"], 3)

        # 開會可以自己暫離 2 次，每次 5 分鐘
        self.clock.now = T0 + 30 * MIN
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        granted = self.until(socks["a"], "INTENT_GRANTED")
        self.assertEqual((granted["window_sec"], granted["remaining"]), (300, 1))

    def test_class_timed_open_cannot_be_ended_early(self):
        room_id, socks = self.start("a", context="class", difficulty="H")
        socks["host"].send_json({"action": "OPEN_PHONES", "minutes": 15})
        po = self.until(socks["a"], "ROOM_UPDATE")["room_state"]["phone_open"]
        self.assertEqual(po["until_ms"] - po["since_ms"], 15 * MIN)
        socks["host"].send_json({"action": "CLOSE_PHONES"})
        self.assertIn("不能提前", self.until(socks["host"], "ACTION_REJECTED")["reason"])
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.until(socks["a"], "INTENT_REJECTED")   # 上課學生不能自己暫離

    def test_host_leaving_ends_an_until_end_open(self):
        room_id, socks = self.start("a", "b", context="meeting")
        socks["host"].send_json({"action": "OPEN_PHONES"})
        self.until(socks["host"], "ROOM_UPDATE")
        self.clock.now = T0 + 8 * MIN
        self.assertEqual(self.leave(room_id, "host", successor_uid="a").status_code, 200)
        self.assertEqual(main.rooms[room_id]["phone_open"]["ended_ms"], T0 + 8 * MIN)

    def test_class_teacher_cannot_leave_early_meeting_host_picks_a_successor(self):
        room_id, socks = self.start("a", "b", context="class")
        res = self.leave(room_id, "host")
        self.assertEqual(res.status_code, 409)
        self.assertIn("結束整場", res.json()["detail"])
        self.assertEqual(self.leave(room_id, "a").status_code, 200)   # 學生可以先走

        room_id, socks = self.start("a", "b", context="meeting")
        self.assertEqual(self.leave(room_id, "host").status_code, 409)   # 沒指定接手人
        self.assertEqual(self.leave(room_id, "host", successor_uid="nobody").status_code, 409)
        self.assertEqual(self.leave(room_id, "host", successor_uid="b").status_code, 200)
        self.assertEqual(main.rooms[room_id]["acting_host_uid"], "b")

        room_id, socks = self.start("a", context="general")   # 其他情境照舊自動交棒
        self.assertEqual(self.leave(room_id, "host").status_code, 200)
        self.assertEqual(main.rooms[room_id]["acting_host_uid"], "a")

    def test_leaving_the_app_until_the_end_scores_zero_but_screen_lock_does_not(self):
        room_id, socks = self.start("a", "b", "c", context="general", difficulty="M")   # 寬限 20 秒
        # a：跑去別的 App（iOS 在背景確認不是關螢幕後回報），到結束都沒回來
        self.clock.now = T0 + 10 * MIN
        res = self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("a"), json={"left_at_ms": T0 + 10 * MIN})
        self.assertTrue(res.json()["recorded"])
        # b：跑出去但中途回來 → 紀錄清掉
        self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("b"), json={"left_at_ms": T0 + 10 * MIN})
        self.clock.now = T0 + 12 * MIN
        socks["b"].send_json({"action": "VISIBILITY_CHANGE", "state": "visible"})
        self.until(socks["host"], "USER_WOKE_SCREEN")
        # c：在 App 內關螢幕 → 手機不會回報，什麼都不記
        self.clock.now = T0 + 30 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        rows = {r["uid"]: r for r in self.until(socks["host"], "SESSION_ENDED")["score_ranking"]}
        self.assertEqual(rows["a"]["score"], 0)
        self.assertTrue(rows["a"]["abandoned"])
        self.assertGreater(rows["b"]["score"], 0)
        self.assertGreater(rows["c"]["score"], 0)
        self.assertEqual(self.final_mirror(room_id, "a")["score"], 0)

    def test_left_app_report_ignored_during_break_and_within_grace_at_the_end(self):
        room_id, socks = self.start("a", "b", context="general", difficulty="M")
        self.clock.now = T0 + 5 * MIN
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.until(socks["a"], "INTENT_GRANTED")
        res = self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("a"), json={"left_at_ms": T0 + 5 * MIN})
        self.assertFalse(res.json()["recorded"])   # 暫離中跑出去有自己的超時規則
        # b 在結束前 10 秒才跑出去（還在 20 秒寬限內）→ 不算
        self.clock.now = T0 + 30 * MIN
        self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("b"), json={"left_at_ms": T0 + 30 * MIN - 10_000})
        socks["host"].send_json({"action": "END_SESSION"})
        rows = {r["uid"]: r for r in self.until(socks["host"], "SESSION_ENDED")["score_ranking"]}
        self.assertFalse(rows["b"]["abandoned"])
        self.assertGreater(rows["b"]["score"], 0)

    def test_class_scores_scale_with_attendance(self):
        room_id, socks = self.start("a", "b", context="class", difficulty="H")
        self.clock.now = T0 + 5 * MIN
        res = self.leave(room_id, "a")                      # 第 5 分鐘先走
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json()["score"])            # 分數等老師結束才算
        self.assertTrue(res.json()["score_pending"])
        self.clock.now = T0 + 50 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        rows = {r["uid"]: r for r in self.until(socks["host"], "SESSION_ENDED")["score_ranking"]}
        self.assertLessEqual(rows["a"]["score"], 10)       # 只上了 1/10 的課
        self.assertGreaterEqual(rows["b"]["score"], 90)    # 整堂都在、沒分心
        self.assertEqual(self.final_mirror(room_id, "a")["score"], rows["a"]["score"])   # 先離開時存的暫時分數被蓋掉

    def test_travel_rest_vote_and_no_zero_score_while_travelling(self):
        room_id, socks = self.start("a", "b", context="outdoor", difficulty="L")   # 3 人 → 2 票
        room = main.rooms[room_id]
        socks["a"].send_json({"action": "REST_VOTE"})
        self.assertEqual(self.until(socks["b"], "ROOM_UPDATE")["room_state"]["rest_votes"], ["a"])
        socks["b"].send_json({"action": "REST_VOTE"})
        po = None
        for _ in range(5):
            po = self.until(socks["host"], "ROOM_UPDATE")["room_state"].get("phone_open")
            if po:
                break
        self.assertEqual(po["mode"], "rest")
        self.assertEqual(po["until_ms"] - po["since_ms"], 30 * MIN)
        # 休息中離開不算分心
        self.clock.now = T0 + 10 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 4})
        socks["host"].send_json({"action": "REST_END_VOTE"})
        socks["a"].send_json({"action": "REST_END_VOTE"})
        ended = 0
        for _ in range(5):
            ended = self.until(socks["host"], "ROOM_UPDATE")["room_state"]["phone_open"]["ended_ms"]
            if ended:
                break
        self.assertGreater(ended, 0)
        self.assertEqual(room["all_participants"]["a"]["deviations"], 0)
        # 旅行不套用「跑出去沒回來 0 分」（可能是邊走邊導航）
        self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("b"), json={"left_at_ms": T0 + 12 * MIN})
        self.clock.now = T0 + 60 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        rows = {r["uid"]: r for r in self.until(socks["host"], "SESSION_ENDED")["score_ranking"]}
        self.assertFalse(rows["b"]["abandoned"])
        self.assertGreater(rows["b"]["score"], 0)

    def test_class_teacher_can_use_phone_freely_and_is_not_scored(self):
        room_id, socks = self.start("a", context="class", difficulty="H")
        room = main.rooms[room_id]
        self.clock.now = T0 + 5 * MIN
        socks["host"].send_json({"action": "LOG_DEVIATION", "count": 3})      # 老師滑手機：不算
        res = self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("host"), json={"away_ms": 60_000})
        self.assertFalse(res.json()["recorded"])                              # 老師跑出 App 也不套用 0 分規則
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 1})         # 學生照算
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.assertEqual(room["all_participants"]["host"]["deviations"], 0)
        self.assertEqual(room["all_participants"]["a"]["deviations"], 1)
        self.clock.now = T0 + 50 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        ranking = self.until(socks["host"], "SESSION_ENDED")["score_ranking"]
        self.assertEqual([r["uid"] for r in ranking], ["a"])                  # 老師不進排行
        teacher = self.final_mirror(room_id, "host")
        self.assertIsNone(teacher["score"])
        self.assertEqual(teacher["perf_points"], 0)
        self.assertTrue(teacher["unscored"])

    def test_meeting_host_is_still_scored(self):
        room_id, socks = self.start("a", context="meeting")
        self.clock.now = T0 + 30 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        ranking = self.until(socks["host"], "SESSION_ENDED")["score_ranking"]
        self.assertEqual(sorted(r["uid"] for r in ranking), ["a", "host"])

    def test_left_app_report_uses_elapsed_time_not_the_phone_clock(self):
        room_id, socks = self.start("a", context="general", difficulty="M")
        self.clock.now = T0 + 20 * MIN
        self.client.post(f"/api/rooms/{room_id}/left-app", headers=self.auth("a"),
                         json={"away_ms": 3 * MIN, "left_at_ms": 123})            # 手機時鐘亂掉的 left_at_ms 不採用
        self.assertEqual(main.rooms[room_id]["members"]["a"]["away_left_ms"], T0 + 17 * MIN)

    def test_date_shows_who_picked_up_the_phone_first(self):
        room_id, socks = self.start("a", context="date")
        self.clock.now = T0 + 20 * MIN
        socks["host"].send_json({"action": "LOG_DEVIATION", "count": 1, "at_ms": T0 + 15 * MIN})
        self.until(socks["host"], "DEVIATION_RECORDED")
        self.clock.now = T0 + 22 * MIN
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 2, "at_ms": T0 + 12 * MIN})   # 回來得晚，但其實更早分心
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.clock.now = T0 + 40 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        ended = self.until(socks["host"], "SESSION_ENDED")
        self.assertEqual(ended["first_distracted"]["uid"], "a")

    def test_date_with_nobody_distracted(self):
        room_id, socks = self.start("a", context="date")
        self.clock.now = T0 + 40 * MIN
        socks["host"].send_json({"action": "END_SESSION"})
        self.assertIsNone(self.until(socks["host"], "SESSION_ENDED")["first_distracted"])

    def test_study_break_is_free_and_question_board_is_counted(self):
        room_id, socks = self.start("a", context="study")
        room = main.rooms[room_id]
        self.clock.now = T0 + 27 * MIN                                   # 番茄鐘休息時段
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 3})
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.assertIn("不用暫離", self.until(socks["a"], "INTENT_REJECTED")["reason"])
        self.assertEqual(room["all_participants"]["a"]["deviations"], 0)
        socks["a"].send_json({"action": "ADD_QUESTION", "text": "積分第二題"})
        qid = self.until(socks["host"], "ROOM_UPDATE")["room_state"]["questions"][0]["id"]
        socks["host"].send_json({"action": "TOGGLE_QUESTION", "id": qid})
        self.until(socks["a"], "ROOM_UPDATE")
        socks["a"].send_json({"action": "ADD_QUESTION", "text": "第三章重點"})
        self.until(socks["a"], "ROOM_UPDATE")
        self.clock.now = T0 + 35 * MIN                                   # 回到專心時段：照算
        socks["a"].send_json({"action": "LOG_DEVIATION", "count": 1})
        self.until(socks["a"], "DEVIATION_RECORDED")
        self.assertEqual(room["all_participants"]["a"]["deviations"], 1)
        socks["host"].send_json({"action": "END_SESSION"})
        self.assertEqual(self.until(socks["host"], "SESSION_ENDED")["study_questions"], {"total": 2, "solved": 1})

    def test_ordering_is_not_available_in_formal_settings(self):
        room_id, socks = self.start("a", context="meeting")
        res = self.client.post(f"/api/rooms/{room_id}/order-trip", headers=self.auth("a"))
        self.assertEqual(res.status_code, 409)

    def test_leave_from_timeout_notification_is_dated_at_expiry(self):
        room_id, socks = self.start("a")
        self.clock.now = T0 + 10 * MIN
        socks["a"].send_json({"action": "DECLARE_INTENT"})
        self.until(socks["a"], "INTENT_GRANTED")
        socks["a"].send_json({"action": "VISIBILITY_CHANGE", "state": "hidden"})
        self.until(socks["host"], "USER_HID_SCREEN")
        self.clock.now = T0 + 15 * MIN                                 # 窗口第 12 分鐘到期，第 15 分鐘才按離開
        res = self.leave(room_id, "a", from_timeout=True)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["duration_minutes"], 12)
        self.assertEqual(res.json()["deviations"], 0)
        self.assertEqual(main.rooms[room_id]["all_participants"]["a"]["leave_reason"], "exempt_timeout")


if __name__ == "__main__":
    unittest.main()
