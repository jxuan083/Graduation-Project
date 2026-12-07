import uuid
import json
import asyncio
import concurrent.futures
import qrcode
import io
import base64
import socket
import datetime
import importlib.util
import time
import os
import random
import secrets
import string
import tempfile
import boto3
import botocore.config
import jwt
import docstore as firestore
from pywebpush import webpush, WebPushException
from typing import Dict, Set, List, Literal, Optional
from urllib.parse import quote
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Depends, HTTPException, Header, UploadFile, File, Form, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field, StrictBool
from pet_care import (care_catalog, apply_item_effects, discovered_items, item_by_id,
                      economy_payload, session_coins, draw_inventory_item, apply_inventory_draw,
                      apply_inventory_only, use_inventory_item, DRAW_PRICES,
                      _normalize_toy_inventory, exchange_toy_duplicates_for_tickets as _exchange_toy_duplicates,
                      BASE_FOOD, BASE_TOY)
from pet_gacha import (gacha_catalog as _gacha_catalog,
                       draw_gacha_item as _draw_gacha_item,
                       draw_gacha_item_forced_rarity as _draw_gacha_forced,
                       apply_gacha_draw as _apply_gacha_draw,
                       public_item as _gacha_public_item,
                       wardrobe_items as _wardrobe_items,
                       equipped_items as _equipped_items,
                       _normalize_wardrobe,
                       exchange_duplicates_for_tickets as _exchange_duplicates,
                       DRAW_COST_SINGLE, DRAW_COST_TRIPLE, PITY_HARD)
from pet_logic import (
    GROUP_PET_ACTION_COOLDOWN_SECONDS,
    GROUP_PET_STAT_DEFAULTS,
    STAT_FLOOR,
    apply_group_pet_action as _apply_group_pet_action,
    cooldown_remaining_seconds as _cooldown_remaining_seconds,
    get_active_buff as _get_active_buff,
    group_pet_current_stats as _group_pet_current_stats,
    group_pet_display as _group_pet_display,
    group_pet_growth as _group_pet_growth,
    group_pet_hp as _group_pet_hp,
    group_pet_meeting_state as _group_pet_meeting_state,
    group_pet_session_hp_update as _group_pet_session_hp_update,
    group_pet_session_xp as _group_pet_session_xp,
    group_pet_status as _group_pet_status,
    _meetings_to_level,
)

# Qwen 文案生成（失敗時 _build_newspaper 會 fallback 回規則版，故 import 失敗也不致命）
try:
    import llm
except Exception as _llm_err:  # noqa: BLE001
    llm = None
    print(f"[main] llm 模組載入失敗，newspaper 將只用規則版：{_llm_err}")

# ===== AWS 設定（資源 ID 見 config/aws.env）=====
AWS_REGION = os.environ.get("AWS_REGION", "ap-northeast-1")
STORAGE_BUCKET = os.environ.get("S3_BUCKET", "phubbing-media-746364933094")
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "ap-northeast-1_ZZeqcm0E2")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "1sdrgh39bdgcoquopsn58lbv81")
COGNITO_ISSUER = f"https://cognito-idp.{AWS_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
# Web Push（取代 FCM）。私鑰只放伺服器環境變數，不進 git。
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:phubbing-anchor@example.com")

# ===== Speech-to-text 設定 =====
# STT_ENGINE=openai-whisper 適合先做本機測試；STT_ENGINE=whisperx 可搭配 pyannote 做說話者分離。
STT_ENGINE = os.environ.get("STT_ENGINE", "openai-whisper").strip().lower()
STT_MODEL = os.environ.get("STT_MODEL", "small").strip()
STT_DEVICE = os.environ.get("STT_DEVICE", "cpu").strip()
STT_COMPUTE_TYPE = os.environ.get("STT_COMPUTE_TYPE", "int8").strip()
STT_BATCH_SIZE = int(os.environ.get("STT_BATCH_SIZE", "8"))
HUGGINGFACE_TOKEN = os.environ.get("HUGGINGFACE_TOKEN") or os.environ.get("HF_TOKEN")
MAX_AUDIO_TRANSCRIPT_BYTES = int(os.environ.get("MAX_AUDIO_TRANSCRIPT_BYTES", str(50 * 1024 * 1024)))
ALLOWED_AUDIO_TYPES = {
    "audio/mpeg", "audio/mp3", "audio/mp4", "audio/x-m4a", "audio/wav",
    "audio/webm", "audio/ogg", "video/webm", "video/mp4",
}
ALLOWED_AUDIO_EXTS = {".mp3", ".m4a", ".mp4", ".wav", ".webm", ".ogg"}
_STT_MODEL_CACHE: Dict[str, object] = {}

# DynamoDB（經 docstore 相容層，寫法同 Firestore）；DOCSTORE=memory 可離線開發
db = firestore.client()
# 用東京區域端點：全球端點對新 bucket 可能回 307 轉址，瀏覽器直傳（presigned POST）會因此失敗
s3 = boto3.client(
    "s3", region_name=AWS_REGION, endpoint_url=f"https://s3.{AWS_REGION}.amazonaws.com",
    config=botocore.config.Config(s3={"addressing_style": "virtual"}),
)

app = FastAPI()

# ===== CORS FOR FRONTEND SEPARATION =====
# 正式環境只允許本專案 Hosting；本機開發 origin 明確列舉，不開 wildcard。
DEFAULT_FRONTEND_ORIGINS = [
    "https://main.dm3mlaqpivp0d.amplifyapp.com",
    "http://localhost:3000",
    "http://localhost:5000",
    "http://localhost:5002",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5000",
    "http://127.0.0.1:5002",
    "http://127.0.0.1:5173",
    # Capacitor 原生殼的 Origin。webview 不是從 LAN IP 載入的，而是從自己的
    # scheme://localhost 載入，且**不帶 port**——CORS 是整串精確比對，
    # "http://localhost:5002" 不會涵蓋 "http://localhost"。
    # 三個都列是因為 capacitor.config.json 的 iosScheme/androidScheme 一改，
    # Origin 就跟著換，漏一個的症狀是預檢 400 而畫面完全沒有錯誤訊息。
    "capacitor://localhost",
    "http://localhost",
    "https://localhost",
]
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("ALLOWED_ORIGINS", ",".join(DEFAULT_FRONTEND_ORIGINS)).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

BACKEND_VERSION = "v16.0-aws"
BACKEND_BUILD_DATE = "2026-10-22"  # 每次部署手動更新


GUEST_ID_PREFIX = "guest-"


def _is_guest_user_id(user_id: str) -> bool:
    """訪客 id 是 "guest-" + uuid4（前端 core/state.js 產生）。
    一定要有前綴：Cognito 的 uid (sub) 本身也是 uuid4，只看 uuid 格式會把登入使用者當成訪客。"""
    user_id = str(user_id or "")
    if not user_id.startswith(GUEST_ID_PREFIX):
        return False
    try:
        uuid.UUID(user_id[len(GUEST_ID_PREFIX):], version=4)
        return True
    except ValueError:
        return False


@app.get("/api/version")
async def get_version():
    """回傳後端版本 + 建置日期，前端 footer 會顯示這個"""
    return {"version": BACKEND_VERSION, "build_date": BACKEND_BUILD_DATE}


@app.get("/api/health")
async def get_health():
    """本機與部署前檢查用；不丟 500，讓 caller 能看到是哪個 capability 失效。"""
    health = {
        "status": "ok",
        "commit": os.environ.get("APP_COMMIT", "local"),
        "version": BACKEND_VERSION,
        "build_date": BACKEND_BUILD_DATE,
        "aws": {
            "region": AWS_REGION,
            "dynamodb_table": firestore.DYNAMODB_TABLE,
            "storage_bucket": STORAGE_BUCKET,
            "cognito_user_pool": COGNITO_USER_POOL_ID,
            "web_push": bool(VAPID_PRIVATE_KEY),
        },
        "capabilities": {
            "llm_newspaper": llm is not None,
            "stt_engine": STT_ENGINE,
            "openai_whisper_installed": importlib.util.find_spec("whisper") is not None,
            "whisperx_installed": importlib.util.find_spec("whisperx") is not None,
        },
        "checks": {},
    }

    try:
        await asyncio.wait_for(
            asyncio.to_thread(lambda: list(db.collection("rooms").limit(1).stream())),
            timeout=2.0,
        )
        health["checks"]["firestore"] = "ok"
    except asyncio.TimeoutError:
        health["status"] = "degraded"
        health["checks"]["firestore"] = "timeout"
    except Exception as e:
        health["status"] = "degraded"
        health["checks"]["firestore"] = f"error: {e}"

    try:
        bucket = await asyncio.wait_for(asyncio.to_thread(_storage_bucket), timeout=2.0)
        health["checks"]["storage"] = "ok" if bucket else "unavailable"
    except asyncio.TimeoutError:
        health["status"] = "degraded"
        health["checks"]["storage"] = "timeout"
    except Exception as e:
        health["status"] = "degraded"
        health["checks"]["storage"] = f"error: {e}"

    return health


def make_qr_base64(data: str) -> str:
    qr = qrcode.QRCode(box_size=10, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = io.BytesIO()
    img.save(buffered, format="PNG")
    return base64.b64encode(buffered.getvalue()).decode("utf-8")


class _S3Blob:
    """S3 物件，提供原本 GCS blob 用到的那幾個方法。"""

    def __init__(self, name: str):
        self.name = name
        self.content_type = None

    def upload_from_string(self, content: bytes, content_type: str = "application/octet-stream"):
        s3.put_object(Bucket=STORAGE_BUCKET, Key=self.name, Body=content, ContentType=content_type)

    def download_as_bytes(self) -> bytes:
        obj = s3.get_object(Bucket=STORAGE_BUCKET, Key=self.name)
        self.content_type = obj.get("ContentType")
        return obj["Body"].read()

    def exists(self) -> bool:
        try:
            s3.head_object(Bucket=STORAGE_BUCKET, Key=self.name)
            return True
        except s3.exceptions.ClientError:
            return False

    def delete(self):
        s3.delete_object(Bucket=STORAGE_BUCKET, Key=self.name)

    def make_public(self):
        pass  # 公開與否由 bucket policy 依路徑前綴決定（見 PUBLIC_MEDIA_PREFIXES）

    def make_private(self):
        pass


class _S3Bucket:
    def blob(self, name: str) -> _S3Blob:
        return _S3Blob(name)


def _storage_bucket():
    return _S3Bucket()


# 這些前綴在 bucket policy 設成公開可讀；meeting-photos/ 保持私有，走後端驗證後取圖。
PUBLIC_MEDIA_PREFIXES = ("avatars/", "group-chat/", "group-pet-faces/")


def _storage_media_url(blob_name: str) -> str:
    return f"https://{STORAGE_BUCKET}.s3.{AWS_REGION}.amazonaws.com/{quote(blob_name)}"


@app.get("/api/qrcode")
async def get_qrcode(url: str):
    """回傳指定 URL 的 QR Code base64，供邀請 modal 與建立房間頁共用同一規則。"""
    if len(url) > 2048 or not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="無效的 QR Code URL")
    return {"status": "success", "qr_base64": make_qr_base64(url)}


# ===== Cognito ID Token 驗證 =====
_cognito_jwks = jwt.PyJWKClient(f"{COGNITO_ISSUER}/.well-known/jwks.json", cache_keys=True)


def _verify_id_token(id_token: str) -> dict:
    """驗證 Cognito ID token，回傳 claims；sub 另存成 uid，沿用原本 Firebase 的欄位名。"""
    key = _cognito_jwks.get_signing_key_from_jwt(id_token).key
    claims = jwt.decode(id_token, key, algorithms=["RS256"], audience=COGNITO_CLIENT_ID, issuer=COGNITO_ISSUER)
    if claims.get("token_use") != "id":
        raise ValueError("不是 ID token")
    claims["uid"] = claims["sub"]
    return claims


_DEV_MODE = os.environ.get("DOCSTORE", "").lower() == "memory"
_DEV_TOKEN = "local-dev-bypass"
_DEV_USER  = {"uid": "dev-local-001", "sub": "dev-local-001",
               "email": "dev@localhost", "name": "本機測試用戶"}


def verify_token(authorization: Optional[str] = Header(None)) -> dict:
    """
    從 Authorization: Bearer <ID_TOKEN> 解析並驗證 Cognito ID Token。
    驗證成功回傳 decoded token (含 uid, email, name, picture 等 claims)。
    DOCSTORE=memory 模式下接受特殊開發 token，方便本機測試。
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="缺少 Authorization Bearer Token")

    id_token = authorization.split(" ", 1)[1].strip()

    if _DEV_MODE and id_token == _DEV_TOKEN:
        return _DEV_USER

    try:
        decoded = _verify_id_token(id_token)
        return decoded
    except Exception as e:
        print(f"Token verification failed: {e}")
        raise HTTPException(status_code=401, detail=f"Token 驗證失敗: {e}")


def verify_token_or_guest(
    authorization: Optional[str] = Header(None),
    x_guest_uid: Optional[str] = Header(None),
) -> dict:
    """聚會即時功能可使用 Firebase 帳號或本機 UUID 訪客；會員 API 仍只用 verify_token。"""
    if authorization and authorization.startswith("Bearer "):
        return verify_token(authorization)
    guest_uid = (x_guest_uid or "").strip()
    if not _is_guest_user_id(guest_uid):
        raise HTTPException(status_code=401, detail="缺少有效的登入或訪客身份")
    return {"uid": guest_uid, "name": "訪客", "is_guest": True}


PRIVACY_POLICY_VERSION = "2026-10-21-aws-v1"


def _ensure_user_doc(decoded: dict, privacy_consent: bool = False) -> dict:
    """
    若 users/{uid} 不存在，僅於明確同意隱私權政策後建立。
    回傳目前 Firestore 的 user profile dict (含 uid)。
    """
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    try:
        user_ref = db.collection("users").document(uid)
        snap = user_ref.get()
        if snap.exists:
            data = snap.to_dict() or {}
        else:
            if not privacy_consent:
                raise HTTPException(status_code=403, detail="請先同意隱私權政策以完成註冊")
            data = {
                "privacy_policy_version": PRIVACY_POLICY_VERSION,
                "privacy_accepted_at": firestore.SERVER_TIMESTAMP,
                "uid": uid,
                "email": decoded.get("email", ""),
                "nickname": decoded.get("name", "") or (decoded.get("email", "").split("@")[0] if decoded.get("email") else "Anonymous"),
                "photoURL": decoded.get("picture", ""),
                "bio": "",
                "created_at": firestore.SERVER_TIMESTAMP,
            }
            user_ref.set(data)
            # 回傳前把 SERVER_TIMESTAMP 拿掉避免序列化失敗
            data.pop("created_at", None)
            data.pop("privacy_accepted_at", None)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail="無法讀取或儲存帳號資料，請稍後再試") from e

    data["uid"] = uid
    return data


class PrivacyConsentRequest(BaseModel):
    accepted: StrictBool
    version: str


@app.post("/api/privacy/consent")
async def accept_privacy_policy(payload: PrivacyConsentRequest, decoded: dict = Depends(verify_token)):
    if payload.accepted is not True or payload.version != PRIVACY_POLICY_VERSION:
        raise HTTPException(status_code=400, detail="請同意目前版本的隱私權政策")
    profile = _ensure_user_doc(decoded, privacy_consent=True)
    # Preserve the first acceptance time for this version when OAuth is retried.
    if profile.get("privacy_policy_version") != PRIVACY_POLICY_VERSION:
        try:
            db.collection("users").document(profile["uid"]).set({
                "privacy_policy_version": PRIVACY_POLICY_VERSION,
                "privacy_accepted_at": firestore.SERVER_TIMESTAMP,
            }, merge=True)
        except Exception as e:
            raise HTTPException(status_code=503, detail="無法儲存隱私權政策同意紀錄") from e
    return {"status": "success", "version": PRIVACY_POLICY_VERSION}


class ProfileUpdate(BaseModel):
    nickname: Optional[str] = None
    bio: Optional[str] = None
    photoURL: Optional[str] = None
    handle: Optional[str] = None   # 自訂短 ID（唯一），用於加好友搜尋 / QR
    interests: Optional[List[str]] = None   # 個性/興趣標籤（最多 5 個）


MAX_INTERESTS = 5
MAX_INTEREST_LEN = 12


def _clean_interests(raw: List[str]) -> List[str]:
    """去除空白/重複，限制數量與單一標籤長度。"""
    cleaned: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        tag = item.strip()[:MAX_INTEREST_LEN]
        if tag and tag not in cleaned:
            cleaned.append(tag)
        if len(cleaned) >= MAX_INTERESTS:
            break
    return cleaned


@app.get("/api/me")
async def get_me(decoded: dict = Depends(verify_token)):
    """回傳目前登入者的 profile (沒有就自動建立)，並更新 last_seen（線上狀態用）"""
    profile = _ensure_user_doc(decoded)
    uid = profile.get("uid")
    if uid:
        try:
            db.collection("users").document(uid).set(
                {"last_seen": firestore.SERVER_TIMESTAMP}, merge=True
            )
        except Exception as e:
            print(f"[get_me] last_seen update failed: {e}")
    return {"status": "success", "profile": profile}


@app.post("/api/profile")
async def update_profile(payload: ProfileUpdate, decoded: dict = Depends(verify_token)):
    """更新目前登入者的暱稱 / 簡介 / 頭像 URL"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    # 先確保有 user doc
    _ensure_user_doc(decoded)

    update_data = {}
    if payload.nickname is not None:
        update_data["nickname"] = payload.nickname.strip()[:30]
    if payload.bio is not None:
        update_data["bio"] = payload.bio.strip()[:200]
    if payload.photoURL is not None:
        update_data["photoURL"] = payload.photoURL.strip()
    if payload.handle is not None:
        import re as _re
        handle = payload.handle.strip().lower()
        if handle:
            if not _re.fullmatch(r"[a-z0-9_]{3,20}", handle):
                raise HTTPException(status_code=400, detail="ID 只能用 3-20 個小寫英數字或底線")
            # 唯一性檢查：不能跟別人重複
            for d in db.collection("users").where("handle", "==", handle).limit(2).stream():
                if d.id != uid:
                    raise HTTPException(status_code=409, detail="這個 ID 已經有人使用了")
            update_data["handle"] = handle
        else:
            update_data["handle"] = ""   # 允許清空
    if payload.interests is not None:
        update_data["interests"] = _clean_interests(payload.interests)

    if not update_data:
        raise HTTPException(status_code=400, detail="沒有要更新的欄位")

    update_data["updated_at"] = firestore.SERVER_TIMESTAMP

    try:
        db.collection("users").document(uid).update(update_data)
    except Exception as e:
        print(f"Error updating profile: {e}")
        raise HTTPException(status_code=500, detail=f"更新失敗: {e}")

    # 回傳最新版本
    snap = db.collection("users").document(uid).get()
    data = snap.to_dict() or {}
    data.pop("created_at", None)
    data.pop("updated_at", None)
    data["uid"] = uid
    return {"status": "success", "profile": data}


# ===== 公開個人資料（給聚會中其他成員看） =====
@app.get("/api/users/{target_uid}/public")
async def get_public_profile(target_uid: str, decoded: dict = Depends(verify_token)):
    """
    回傳某個使用者的公開 profile（暱稱、頭像、bio）
    任何登入者都能呼叫（配合聚會中看其他成員資料用）
    """
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    snap = db.collection("users").document(target_uid).get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個使用者")
    data = snap.to_dict() or {}
    return {
        "status": "success",
        "profile": {
            "uid": target_uid,
            "handle": data.get("handle", ""),
            "nickname": data.get("nickname", ""),
            "photoURL": data.get("photoURL", ""),
            "bio": data.get("bio", ""),
            "interests": data.get("interests", []),
        }
    }


@app.get("/api/users/by_handle/{handle}")
async def get_user_by_handle(handle: str, decoded: dict = Depends(verify_token)):
    """依自訂短 ID (handle) 找使用者，回傳公開 profile（加好友 ID 搜尋 / QR 用）。"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    h = (handle or "").strip().lower()
    if not h:
        raise HTTPException(status_code=400, detail="請提供 ID")
    found = next(iter(db.collection("users").where("handle", "==", h).limit(1).stream()), None)
    if not found:
        raise HTTPException(status_code=404, detail="找不到這個 ID 的使用者")
    data = found.to_dict() or {}
    return {"status": "success", "profile": {
        "uid": found.id,
        "handle": data.get("handle", ""),
        "nickname": data.get("nickname", ""),
        "photoURL": data.get("photoURL", ""),
        "bio": data.get("bio", ""),
    }}


@app.get("/api/users/{target_uid}/card")
async def get_user_card(target_uid: str, decoded: dict = Depends(verify_token)):
    """好友資料卡：公開 profile + 統計（好友數/聚會數/本週積分）+ 共同好友數 + 關係。"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    snap = db.collection("users").document(target_uid).get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個使用者")
    data = snap.to_dict() or {}

    # 好友集合（對方 + 我）→ 共同好友
    their_friends = {d.id for d in db.collection("users").document(target_uid).collection("friends").stream()}
    my_friends = {d.id for d in db.collection("users").document(me_uid).collection("friends").stream()}
    mutual = len((their_friends & my_friends) - {me_uid, target_uid})

    # 聚會數 + 本週積分（用 users/{uid}/meetings 鏡像）
    meetings_count = 0
    weekly_score = 0
    try:
        start_utc = _week_start_utc_from_taipei()
        for d in db.collection("users").document(target_uid).collection("meetings").stream():
            md = d.to_dict() or {}
            meetings_count += 1
            ended = md.get("ended_at")
            if ended is not None and ended >= start_utc:
                weekly_score += int(md.get("perf_points", md.get("score", 0)) or 0)
    except Exception as e:
        print(f"[user_card] meetings agg failed: {e}")

    return {
        "status": "success",
        "profile": {
            "uid": target_uid,
            "handle": data.get("handle", ""),
            "nickname": data.get("nickname", ""),
            "photoURL": data.get("photoURL", ""),
            "bio": data.get("bio", ""),
            "interests": data.get("interests", []),
        },
        "stats": {
            "friends_count": len(their_friends),
            "meetings_count": meetings_count,
            "weekly_score": weekly_score,
        },
        "mutual_friends_count": mutual,
        "relationship": _relationship_status(me_uid, target_uid),
    }


# ===== 推播通知 (FCM) =====
class PushTokenPayload(BaseModel):
    token: str = Field(min_length=16, max_length=4096)


@app.post("/api/push_token")
async def register_push_token(payload: PushTokenPayload, decoded: dict = Depends(verify_token)):
    """前端拿到 Web Push subscription（JSON 字串）後上傳，存進 users/{uid}.push_subscriptions（同一人多裝置都留著）。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    token = (payload.token or "").strip()
    try:
        endpoint = json.loads(token).get("endpoint", "")
    except (ValueError, AttributeError):
        endpoint = ""
    if not endpoint.startswith("https://"):
        raise HTTPException(status_code=400, detail="無效的推播訂閱")

    _ensure_user_doc(decoded)
    try:
        user_ref = db.collection("users").document(uid)
        snap = user_ref.get()
        current = list((snap.to_dict() or {}).get("push_subscriptions") or [])
        # 防止無限累加過期訂閱撐爆文件。
        tokens = [t for t in current if t != token][-9:] + [token]
        user_ref.update({"push_subscriptions": tokens})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"儲存 token 失敗: {e}")
    return {"status": "success"}


def send_push(uid: str, title: str, body: str, url: str = "/") -> None:
    """對某使用者名下所有已註冊裝置推播；過期/失效的訂閱會被清掉。
    推播是錦上添花的通知，不應該讓主要業務流程（加好友、邀請）因為推播失敗而報錯，故一律吞例外。
    """
    if not VAPID_PRIVATE_KEY:
        return
    try:
        snap = db.collection("users").document(uid).get()
        if not snap.exists:
            return
        tokens = (snap.to_dict() or {}).get("push_subscriptions") or []
        dead_tokens = []
        for token in tokens:
            try:
                webpush(
                    subscription_info=json.loads(token),
                    data=json.dumps({"title": title, "body": body, "url": url}, ensure_ascii=False),
                    vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": VAPID_SUBJECT},
                )
            except WebPushException as e:
                if e.response is not None and e.response.status_code in (404, 410):
                    dead_tokens.append(token)
                else:
                    print(f"[push] send to {uid} failed: {e}")
        if dead_tokens:
            db.collection("users").document(uid).update({
                "push_subscriptions": firestore.ArrayRemove(dead_tokens),
            })
    except Exception as e:
        print(f"[push] send_push({uid}) failed: {e}")


# ===== 前端直傳 S3（取代 Firebase Storage client 上傳）=====
class UploadPresignPayload(BaseModel):
    kind: str  # "avatar" | "group-chat"
    content_type: str
    group_id: Optional[str] = None


_UPLOAD_EXT = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
    "audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg", "audio/mpeg": "mp3",
}


@app.post("/api/uploads/presign")
async def presign_upload(payload: UploadPresignPayload, decoded: dict = Depends(verify_token)):
    """回傳 S3 presigned POST；路徑、型別、大小限制沿用原本 storage.rules。"""
    uid = decoded.get("uid")
    content_type = payload.content_type.split(";")[0].strip().lower()
    ext = _UPLOAD_EXT.get(content_type)
    is_image = content_type.startswith("image/")
    if not ext:
        raise HTTPException(status_code=400, detail="不支援的檔案類型")

    stamp = f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"
    if payload.kind == "avatar":
        if not is_image:
            raise HTTPException(status_code=400, detail="頭像只接受圖片")
        key, max_bytes = f"avatars/{uid}/{stamp}.{ext}", 5 * 1024 * 1024
    elif payload.kind == "group-chat":
        group_id = (payload.group_id or "").strip()
        group = db.collection("groups").document(group_id).get() if group_id else None
        if not group or not group.exists or uid not in ((group.to_dict() or {}).get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")
        max_bytes = 5 * 1024 * 1024 if is_image else 2 * 1024 * 1024
        key = f"group-chat/{group_id}/{uid}/{stamp}.{ext}"
    else:
        raise HTTPException(status_code=400, detail="未知的上傳類型")

    post = s3.generate_presigned_post(
        Bucket=STORAGE_BUCKET,
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[{"Content-Type": content_type}, ["content-length-range", 1, max_bytes]],
        ExpiresIn=300,
    )
    return {"status": "success", "url": post["url"], "fields": post["fields"], "public_url": _storage_media_url(key)}


# ===== 好友系統 =====
class FriendRequestPayload(BaseModel):
    target_uid: Optional[str] = None
    target_email: Optional[str] = None


def _relationship_status(me_uid: str, other_uid: str) -> str:
    """回傳兩個 uid 之間的關係：none / friend / outgoing_pending / incoming_pending"""
    if me_uid == other_uid:
        return "self"
    # 檢查 friends 子集合
    friend_snap = db.collection("users").document(me_uid).collection("friends").document(other_uid).get()
    if friend_snap.exists:
        return "friend"
    # 檢查我發出去的 pending
    q_out = db.collection("users").document(me_uid).collection("friend_requests") \
        .where("direction", "==", "outgoing") \
        .where("other_uid", "==", other_uid) \
        .where("status", "==", "pending") \
        .limit(1).stream()
    if any(True for _ in q_out):
        return "outgoing_pending"
    # 檢查我收到的 pending
    q_in = db.collection("users").document(me_uid).collection("friend_requests") \
        .where("direction", "==", "incoming") \
        .where("other_uid", "==", other_uid) \
        .where("status", "==", "pending") \
        .limit(1).stream()
    if any(True for _ in q_in):
        return "incoming_pending"
    return "none"


@app.get("/api/users/{target_uid}/relationship")
async def get_relationship(target_uid: str, decoded: dict = Depends(verify_token)):
    """查我和這個人目前的關係（用於顯示 ➕ 加好友 / ✓ 已是好友 / 等待回覆中）"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    status = _relationship_status(me_uid, target_uid)
    return {"status": "success", "relationship": status}


@app.post("/api/friend_requests")
async def send_friend_request(
    payload: FriendRequestPayload,
    background_tasks: BackgroundTasks,
    decoded: dict = Depends(verify_token),
):
    """發送好友邀請。可以用 target_uid 或 target_email 指定對方。"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    me_profile = _ensure_user_doc(decoded)

    # 找出對方 uid
    target_uid = (payload.target_uid or "").strip()
    target_email = (payload.target_email or "").strip().lower()
    if not target_uid and not target_email:
        raise HTTPException(status_code=400, detail="請提供 target_uid 或 target_email")

    if not target_uid and target_email:
        # 用 email 找 user
        q = db.collection("users").where("email", "==", target_email).limit(1).stream()
        found = None
        for doc in q:
            found = doc
            break
        if not found:
            raise HTTPException(status_code=404, detail="找不到這個 email 的使用者（對方需要先登入過本 App）")
        target_uid = found.id

    if target_uid == me_uid:
        raise HTTPException(status_code=400, detail="不能加自己為好友")

    # 檢查對方 user doc 存在
    target_snap = db.collection("users").document(target_uid).get()
    if not target_snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個使用者")
    target_data = target_snap.to_dict() or {}

    # 檢查關係狀態
    rel = _relationship_status(me_uid, target_uid)
    if rel == "friend":
        raise HTTPException(status_code=400, detail="你們已經是好友了")
    if rel == "outgoing_pending":
        raise HTTPException(status_code=400, detail="已經送出邀請，等待對方回覆中")
    if rel == "incoming_pending":
        # === 互加情境：對方已經邀請你 → 直接 auto-accept，雙方立即成為好友 ===
        # 找出對方發給我的那份 pending request（me 這邊是 incoming 方向）
        q = db.collection("users").document(me_uid).collection("friend_requests") \
            .where("direction", "==", "incoming") \
            .where("other_uid", "==", target_uid) \
            .where("status", "==", "pending") \
            .limit(1).stream()
        my_incoming_doc = next(iter(q), None)
        if my_incoming_doc is None:
            # 理論上到不了這裡（_relationship_status 剛剛才確認過），保險 fallback
            raise HTTPException(status_code=500, detail="找不到對方的邀請資料")

        req_id = my_incoming_doc.id
        now = firestore.SERVER_TIMESTAMP
        batch = db.batch()
        # 1. 雙邊 friends
        batch.set(db.collection("users").document(me_uid).collection("friends").document(target_uid), {
            "uid": target_uid,
            "nickname_snapshot": target_data.get("nickname", ""),
            "avatar_snapshot": target_data.get("photoURL", ""),
            "created_at": now,
        })
        batch.set(db.collection("users").document(target_uid).collection("friends").document(me_uid), {
            "uid": me_uid,
            "nickname_snapshot": me_profile.get("nickname", ""),
            "avatar_snapshot": me_profile.get("photoURL", ""),
            "created_at": now,
        })
        # 2. 雙邊 request 標 accepted
        my_req_ref = db.collection("users").document(me_uid).collection("friend_requests").document(req_id)
        their_req_ref = db.collection("users").document(target_uid).collection("friend_requests").document(req_id)
        batch.update(my_req_ref, {"status": "accepted", "resolved_at": now})
        if their_req_ref.get().exists:
            batch.update(their_req_ref, {"status": "accepted", "resolved_at": now})
        try:
            batch.commit()
        except Exception as e:
            print(f"[friend_request] mutual auto-accept batch failed: {e}")
            raise HTTPException(status_code=500, detail=f"自動成為好友失敗: {e}")

        background_tasks.add_task(
            send_push, target_uid, "互相邀請成功",
            f"你和 {me_profile.get('nickname', '朋友')} 已成為好友！", "/?open=friends"
        )

        return {
            "status": "auto_accepted",
            "target_uid": target_uid,
            "message": "對方也邀請了你，你們已成為好友！",
        }

    # 建立雙邊 friend_requests
    req_id = f"{me_uid}_{target_uid}_{int(datetime.datetime.now().timestamp())}"
    my_req = {
        "direction": "outgoing",
        "other_uid": target_uid,
        "other_nickname": target_data.get("nickname", ""),
        "other_avatar": target_data.get("photoURL", ""),
        "status": "pending",
        "pair_id": req_id,
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    their_req = {
        "direction": "incoming",
        "other_uid": me_uid,
        "other_nickname": me_profile.get("nickname", ""),
        "other_avatar": me_profile.get("photoURL", ""),
        "status": "pending",
        "pair_id": req_id,
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    try:
        db.collection("users").document(me_uid).collection("friend_requests").document(req_id).set(my_req)
        db.collection("users").document(target_uid).collection("friend_requests").document(req_id).set(their_req)
    except Exception as e:
        print(f"[friend_request] write failed: {e}")
        raise HTTPException(status_code=500, detail=f"發送邀請失敗: {e}")

    background_tasks.add_task(
        send_push, target_uid, "新的好友邀請",
        f"{me_profile.get('nickname', '有人')} 想加你為好友", "/?open=friends"
    )

    return {"status": "success", "request_id": req_id, "target_uid": target_uid}


@app.get("/api/friend_requests")
async def list_friend_requests(decoded: dict = Depends(verify_token)):
    """列出我的 incoming + outgoing pending 邀請"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    incoming, outgoing = [], []
    try:
        q = db.collection("users").document(me_uid).collection("friend_requests") \
            .where("status", "==", "pending").stream()
        for doc in q:
            d = doc.to_dict() or {}
            d["id"] = doc.id
            if d.get("created_at") and hasattr(d["created_at"], "isoformat"):
                d["created_at"] = d["created_at"].isoformat()
            if d.get("direction") == "incoming":
                incoming.append(d)
            else:
                outgoing.append(d)
    except Exception as e:
        print(f"[list_requests] error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "success", "incoming": incoming, "outgoing": outgoing}


@app.post("/api/friend_requests/{req_id}/accept")
async def accept_friend_request(
    req_id: str,
    background_tasks: BackgroundTasks,
    decoded: dict = Depends(verify_token),
):
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    my_req_ref = db.collection("users").document(me_uid).collection("friend_requests").document(req_id)
    my_req_snap = my_req_ref.get()
    if not my_req_snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個邀請")
    my_req = my_req_snap.to_dict() or {}
    if my_req.get("direction") != "incoming":
        raise HTTPException(status_code=400, detail="只能接受別人發給你的邀請")
    if my_req.get("status") != "pending":
        raise HTTPException(status_code=400, detail="這個邀請已經處理過了")

    other_uid = my_req.get("other_uid")
    if not other_uid:
        raise HTTPException(status_code=500, detail="邀請資料損毀，找不到對方 uid")

    # 拿雙方 profile snapshot（存在 friend doc 裡，避免每次都查）
    me_profile = _ensure_user_doc(decoded)
    other_snap = db.collection("users").document(other_uid).get()
    other_data = other_snap.to_dict() or {} if other_snap.exists else {}

    now = firestore.SERVER_TIMESTAMP
    batch = db.batch()
    # 雙邊 friends
    batch.set(db.collection("users").document(me_uid).collection("friends").document(other_uid), {
        "uid": other_uid,
        "nickname_snapshot": other_data.get("nickname", ""),
        "avatar_snapshot": other_data.get("photoURL", ""),
        "created_at": now,
    })
    batch.set(db.collection("users").document(other_uid).collection("friends").document(me_uid), {
        "uid": me_uid,
        "nickname_snapshot": me_profile.get("nickname", ""),
        "avatar_snapshot": me_profile.get("photoURL", ""),
        "created_at": now,
    })
    # 雙邊 request 標 accepted
    batch.update(my_req_ref, {"status": "accepted", "resolved_at": now})
    their_req_ref = db.collection("users").document(other_uid).collection("friend_requests").document(req_id)
    if their_req_ref.get().exists:
        batch.update(their_req_ref, {"status": "accepted", "resolved_at": now})

    try:
        batch.commit()
    except Exception as e:
        print(f"[accept] batch commit failed: {e}")
        raise HTTPException(status_code=500, detail=f"接受失敗: {e}")

    background_tasks.add_task(
        send_push, other_uid, "好友邀請被接受",
        f"{me_profile.get('nickname', '對方')} 接受了你的好友邀請", "/?open=friends"
    )

    return {"status": "success"}


@app.post("/api/friend_requests/{req_id}/decline")
async def decline_friend_request(req_id: str, decoded: dict = Depends(verify_token)):
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    my_req_ref = db.collection("users").document(me_uid).collection("friend_requests").document(req_id)
    my_req_snap = my_req_ref.get()
    if not my_req_snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個邀請")
    my_req = my_req_snap.to_dict() or {}
    other_uid = my_req.get("other_uid")
    if my_req.get("status") != "pending":
        raise HTTPException(status_code=400, detail="這個邀請已經處理過了")

    now = firestore.SERVER_TIMESTAMP
    batch = db.batch()
    batch.update(my_req_ref, {"status": "declined", "resolved_at": now})
    if other_uid:
        their_req_ref = db.collection("users").document(other_uid).collection("friend_requests").document(req_id)
        if their_req_ref.get().exists:
            batch.update(their_req_ref, {"status": "declined", "resolved_at": now})
    try:
        batch.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"拒絕失敗: {e}")
    return {"status": "success"}


@app.post("/api/friend_requests/{req_id}/withdraw")
async def withdraw_friend_request(req_id: str, decoded: dict = Depends(verify_token)):
    """撤回自己送出的（outgoing）好友邀請。雙邊 request 直接刪除，讓兩人的列表都乾淨。"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    my_req_ref = db.collection("users").document(me_uid).collection("friend_requests").document(req_id)
    my_req_snap = my_req_ref.get()
    if not my_req_snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個邀請")
    my_req = my_req_snap.to_dict() or {}
    if my_req.get("direction") != "outgoing":
        raise HTTPException(status_code=400, detail="只能撤回自己送出的邀請")
    if my_req.get("status") != "pending":
        raise HTTPException(status_code=400, detail="這個邀請已經處理過了")

    other_uid = my_req.get("other_uid")
    batch = db.batch()
    batch.delete(my_req_ref)
    if other_uid:
        their_req_ref = db.collection("users").document(other_uid).collection("friend_requests").document(req_id)
        if their_req_ref.get().exists:
            batch.delete(their_req_ref)
    try:
        batch.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"撤回失敗: {e}")
    return {"status": "success"}


@app.get("/api/friends")
async def list_friends(decoded: dict = Depends(verify_token)):
    """列出我的所有好友（含最新 nickname/avatar snapshot）"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    friends = []
    try:
        q = db.collection("users").document(me_uid).collection("friends").stream()
        for doc in q:
            d = doc.to_dict() or {}
            d["uid"] = doc.id
            if d.get("created_at") and hasattr(d["created_at"], "isoformat"):
                d["created_at"] = d["created_at"].isoformat()
            # 補上對方最新的 last_seen（線上/上次上線時間），friend snapshot 沒存這欄
            try:
                fu = db.collection("users").document(doc.id).get()
                if fu.exists:
                    fud = fu.to_dict() or {}
                    ls = fud.get("last_seen")
                    if ls and hasattr(ls, "isoformat"):
                        d["last_seen"] = ls.isoformat()
                    elif ls:
                        d["last_seen"] = str(ls)
            except Exception:
                pass
            friends.append(d)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "success", "friends": friends}


@app.delete("/api/friends/{friend_uid}")
async def remove_friend(friend_uid: str, decoded: dict = Depends(verify_token)):
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    batch = db.batch()
    batch.delete(db.collection("users").document(me_uid).collection("friends").document(friend_uid))
    batch.delete(db.collection("users").document(friend_uid).collection("friends").document(me_uid))
    try:
        batch.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"解除好友失敗: {e}")
    return {"status": "success"}


# ===== 排行榜 / 聚會評分 =====
# 評分引擎抽到獨立純模組 backend/scoring.py（無 I/O，可單元測試）。
# 這裡以底線別名沿用，維持既有呼叫點不變。
from scoring import (  # noqa: E402
    build_score_ranking as _build_score_ranking,
    compute_meeting_score as _compute_meeting_score,
    compute_perf_points as _compute_perf_points,
    score_for_uid as _score_for_uid,
    is_unscored as _is_unscored,
    score_parts as _score_parts,
)
from intent import (  # noqa: E402
    can_declare_intent as _intent_can_declare,
    exempt_budget as _intent_budget,
    exempt_window_sec as _intent_window_sec,
    within_exemption as _intent_within_exemption,
)
# 個人離開／加回、主持人交棒、暫離超時的規則在 backend/attendance.py（純函式，可單元測試）。
import attendance as _att  # noqa: E402
import ordering as _ordering  # noqa: E402
import phone_open as _phone  # noqa: E402
import study as _study  # noqa: E402
import transcript_merge as _tm  # noqa: E402
import newspaper_photo as _newspaper_photo  # noqa: E402


def _week_start_utc_from_taipei() -> datetime.datetime:
    """取得本週一 00:00（台北時區）對應的 UTC datetime"""
    # 台北時區 UTC+8
    tz_tw = datetime.timezone(datetime.timedelta(hours=8))
    now_tw = datetime.datetime.now(tz_tw)
    # Monday = 0
    monday_tw = (now_tw - datetime.timedelta(days=now_tw.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return monday_tw.astimezone(datetime.timezone.utc)


@app.get("/api/leaderboard/global")
async def get_leaderboard_global(
    period: str = "week",
    decoded: dict = Depends(verify_token_or_guest)
):
    """全站週榜：本週台北時區週一起到現在"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    start_utc = _week_start_utc_from_taipei()

    # 用 collection_group query users/{uid}/meetings 這個鏡像
    agg: Dict[str, dict] = {}
    try:
        cg = db.collection_group("meetings").where("ended_at", ">=", start_utc)
        for doc in cg.stream():
            d = doc.to_dict() or {}
            owner_uid = d.get("owner_uid")
            if not owner_uid:
                continue
            score = int(d.get("perf_points", d.get("score", 0)) or 0)
            entry = agg.setdefault(owner_uid, {"uid": owner_uid, "score": 0, "meetings_count": 0})
            entry["score"] += score
            entry["meetings_count"] += 1
    except Exception as e:
        print(f"[leaderboard global] query failed: {e}")
        return {"status": "success", "period": period, "period_start": start_utc.isoformat(), "entries": [], "note": "排行榜暫時無法讀取"}

    # 把 uid 補上 nickname/avatar
    entries = []
    for uid, e in agg.items():
        snap = db.collection("users").document(uid).get()
        u = snap.to_dict() or {} if snap.exists else {}
        e["nickname"] = u.get("nickname", "")
        e["avatar_url"] = u.get("photoURL", "")
        entries.append(e)

    entries.sort(key=lambda x: x["score"], reverse=True)
    return {
        "status": "success",
        "period": period,
        "period_start": start_utc.isoformat(),
        "entries": entries[:50],
        "me_uid": me_uid,
    }


@app.get("/api/leaderboard/friends")
async def get_leaderboard_friends(
    period: str = "week",
    decoded: dict = Depends(verify_token_or_guest)
):
    """好友圈週榜：自己 + 好友"""
    me_uid = decoded.get("uid") or decoded.get("user_id")
    if not me_uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    # 先取得好友 uid 清單
    uids = {me_uid}
    try:
        for doc in db.collection("users").document(me_uid).collection("friends").stream():
            uids.add(doc.id)
    except Exception as e:
        print(f"[leaderboard friends] list friends failed: {e}")

    start_utc = _week_start_utc_from_taipei()

    entries = []
    for uid in uids:
        total_score = 0
        meetings_count = 0
        try:
            q = db.collection("users").document(uid).collection("meetings") \
                .where("ended_at", ">=", start_utc).stream()
            for doc in q:
                d = doc.to_dict() or {}
                total_score += int(d.get("perf_points", d.get("score", 0)) or 0)
                meetings_count += 1
        except Exception as e:
            print(f"[leaderboard friends] query {uid} failed: {e}")
            continue
        snap = db.collection("users").document(uid).get()
        u = snap.to_dict() or {} if snap.exists else {}
        entries.append({
            "uid": uid,
            "score": total_score,
            "meetings_count": meetings_count,
            "nickname": u.get("nickname", ""),
            "avatar_url": u.get("photoURL", ""),
        })
    entries.sort(key=lambda x: x["score"], reverse=True)
    return {
        "status": "success",
        "period": period,
        "period_start": start_utc.isoformat(),
        "entries": entries,
        "me_uid": me_uid,
    }


# ===== 聚會紀錄 API =====
def _serialize_meeting(data: dict, doc_id: str) -> dict:
    """把 Firestore document 轉成可序列化的 dict（轉 datetime / sentinel）"""
    out = dict(data)
    out["id"] = doc_id
    # 不再回傳永久公開的 Storage URL；封面由通過身分驗證的 content API 讀取。
    out.pop("cover_url", None)
    cover_photo_id = out.get("cover_photo_id")
    if cover_photo_id:
        out["cover_content_path"] = f"/api/meetings/{doc_id}/photos/{cover_photo_id}/content"
    if out.get("ended_at") and hasattr(out["ended_at"], "isoformat"):
        out["ended_at"] = out["ended_at"].isoformat()
    elif out.get("ended_at"):
        out["ended_at"] = str(out["ended_at"])
    return out


@app.get("/api/meetings")
async def list_meetings(decoded: dict = Depends(verify_token)):
    """回傳目前使用者參與過的聚會清單（按結束時間倒序），含收藏與隱藏狀態"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    try:
        user_doc = db.collection("users").document(uid).get()
        user_data = (user_doc.to_dict() or {}) if user_doc.exists else {}
        favorited_set = set(user_data.get("favorited_meetings", []))
        hidden_set = set(user_data.get("hidden_meetings", []))

        query = db.collection("meetings").where("participants", "array_contains", uid).limit(100)
        docs = list(query.stream())
        meetings = [_serialize_meeting(d.to_dict() or {}, d.id) for d in docs]
        seen_ids = {m["id"] for m in meetings}

        # Fallback: END_SESSION 同時會寫 users/{uid}/meetings/{room_id} 鏡像。
        # 若主 meeting 文件因舊資料或 participants 欄位異常沒被 array_contains 查到，
        # 仍用鏡像補回列表，避免使用者明明有結束聚會卻看不到紀錄。
        try:
            mirror_docs = list(db.collection("users").document(uid).collection("meetings").limit(100).stream())
            for mirror_doc in mirror_docs:
                room_id = mirror_doc.id
                if room_id in seen_ids:
                    continue
                mirror_data = mirror_doc.to_dict() or {}
                main_doc = db.collection("meetings").document(room_id).get()
                if main_doc.exists:
                    data = main_doc.to_dict() or {}
                    data.setdefault("participants", [uid])
                    data.setdefault("duration_minutes", mirror_data.get("duration_minutes", 0))
                    data.setdefault("total_deviations", mirror_data.get("total_room_deviations", 0))
                    data.setdefault("ended_at", mirror_data.get("ended_at"))
                    data.setdefault("mode", mirror_data.get("mode", ""))
                else:
                    data = {
                        "room_id": room_id,
                        "participants": [uid],
                        "ended_at": mirror_data.get("ended_at"),
                        "duration_minutes": mirror_data.get("duration_minutes", 0),
                        "total_deviations": mirror_data.get("total_room_deviations", 0),
                        "mode": mirror_data.get("mode", ""),
                        "end_reason": mirror_data.get("end_reason", "host_ended"),
                        "member_count": 0,
                    }
                meetings.append(_serialize_meeting(data, room_id))
                seen_ids.add(room_id)
        except Exception as mirror_err:
            print(f"[meetings] mirror fallback failed for {uid}: {mirror_err}")

        # 依 ended_at 倒序排列（沒有的放最後）
        meetings.sort(key=lambda m: m.get("ended_at") or "", reverse=True)

        for m in meetings:
            m["is_favorited"] = m["id"] in favorited_set
            m["is_hidden"] = m["id"] in hidden_set

        return {"status": "success", "meetings": meetings}
    except Exception as e:
        print(f"Error listing meetings: {e}")
        raise HTTPException(status_code=500, detail=f"列出聚會失敗: {e}")


@app.patch("/api/meetings/{meeting_id}/favorite")
async def toggle_meeting_favorite(meeting_id: str, decoded: dict = Depends(verify_token)):
    """切換聚會的收藏狀態"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    try:
        user_ref = db.collection("users").document(uid)
        user_doc = user_ref.get()
        favorited = list((user_doc.to_dict() or {}).get("favorited_meetings", [])) if user_doc.exists else []

        if meeting_id in favorited:
            favorited.remove(meeting_id)
            is_favorited = False
        else:
            favorited.append(meeting_id)
            is_favorited = True

        user_ref.set({"favorited_meetings": favorited}, merge=True)
        return {"status": "success", "is_favorited": is_favorited}
    except Exception as e:
        print(f"Error toggling favorite: {e}")
        raise HTTPException(status_code=500, detail=f"切換收藏失敗: {e}")


@app.delete("/api/meetings/{meeting_id}")
async def hide_meeting(meeting_id: str, decoded: dict = Depends(verify_token)):
    """將聚會從使用者的列表中移除（隱藏，不刪除 Firestore 資料）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    try:
        user_ref = db.collection("users").document(uid)
        user_ref.set({
            "hidden_meetings": firestore.ArrayUnion([meeting_id]),
            "favorited_meetings": firestore.ArrayRemove([meeting_id]),
        }, merge=True)
        return {"status": "success"}
    except Exception as e:
        print(f"Error hiding meeting: {e}")
        raise HTTPException(status_code=500, detail=f"刪除聚會失敗: {e}")


@app.get("/api/meetings/{meeting_id}")
async def get_meeting(meeting_id: str, decoded: dict = Depends(verify_token)):
    """回傳特定聚會的詳細資料（必須是參與者）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    try:
        doc = db.collection("meetings").document(meeting_id).get()
        data = (doc.to_dict() or {}) if doc.exists else {}
        if uid not in (data.get("participants") or []):
            # 提前離開的人：聚會還沒結束時主紀錄尚未寫入，先用他離開時存的個人紀錄
            mirror = db.collection("users").document(uid).collection("meetings").document(meeting_id).get()
            if not mirror.exists:
                if not doc.exists:
                    raise HTTPException(status_code=404, detail="找不到這場聚會紀錄")
                raise HTTPException(status_code=403, detail="你沒有參與這場聚會")
            md = mirror.to_dict() or {}
            own_row = {
                "uid": uid,
                "nickname": "",
                "deviations": int(md.get("deviations", 0) or 0),
                "score": None if md.get("unscored") else int(md.get("score", 0) or 0),
                "perf_points": int(md.get("perf_points", 0) or 0),
            }
            data = {
                **data,
                "room_id": meeting_id,
                "participants": [uid],
                "ended_at": md.get("ended_at"),
                "duration_minutes": md.get("duration_minutes", 0),
                "total_deviations": md.get("total_room_deviations", 0),
                "mode": md.get("mode", ""),
                "end_reason": md.get("end_reason", "left_early"),
                "member_count": data.get("member_count", 0),
                "score_ranking": [own_row],
                "deviation_ranking": [own_row],
                "in_progress": True,
            }
        return {"status": "success", "meeting": _serialize_meeting(data, meeting_id)}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error getting meeting: {e}")
        raise HTTPException(status_code=500, detail=f"讀取聚會失敗: {e}")


# ===== 題庫 API =====
class QuestionPayload(BaseModel):
    question: str
    options: List[str]
    has_answer: Optional[bool] = False
    correct_index: Optional[int] = None


def _validate_question_payload(payload: QuestionPayload) -> dict:
    """檢查題目合法性並回傳整理過的 dict"""
    q = (payload.question or "").strip()
    if not q:
        raise HTTPException(status_code=400, detail="題目不能是空的")
    if len(q) > 120:
        raise HTTPException(status_code=400, detail="題目最多 120 字")

    opts = [str(o).strip() for o in (payload.options or []) if str(o).strip()]
    if len(opts) < 2:
        raise HTTPException(status_code=400, detail="至少要 2 個選項")
    if len(opts) > 6:
        raise HTTPException(status_code=400, detail="最多只能 6 個選項")
    for o in opts:
        if len(o) > 40:
            raise HTTPException(status_code=400, detail="單一選項最多 40 字")

    has_answer = bool(payload.has_answer)
    correct_index = None
    if has_answer:
        correct_index = payload.correct_index
        if correct_index is None or not isinstance(correct_index, int):
            raise HTTPException(status_code=400, detail="勾選了有正解，請指定正解")
        if correct_index < 0 or correct_index >= len(opts):
            raise HTTPException(status_code=400, detail="正解索引超出選項範圍")

    return {
        "question": q,
        "options": opts,
        "has_answer": has_answer,
        "correct_index": correct_index,
    }


def _serialize_question(data: dict, doc_id: str) -> dict:
    """把 Firestore question document 轉成可序列化 dict"""
    out = dict(data)
    out["id"] = doc_id
    for ts_field in ("created_at", "updated_at"):
        if out.get(ts_field) and hasattr(out[ts_field], "isoformat"):
            out[ts_field] = out[ts_field].isoformat()
        elif out.get(ts_field):
            out[ts_field] = str(out[ts_field])
    return out


@app.get("/api/questions")
async def list_my_questions(decoded: dict = Depends(verify_token)):
    """列出目前登入者的個人題庫"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    try:
        docs = list(db.collection("users").document(uid).collection("questions").stream())
        questions = [_serialize_question(d.to_dict() or {}, d.id) for d in docs]
        questions.sort(key=lambda q: q.get("created_at") or "", reverse=True)
        return {"status": "success", "questions": questions}
    except Exception as e:
        print(f"Error listing questions: {e}")
        raise HTTPException(status_code=500, detail=f"讀取題庫失敗: {e}")


@app.post("/api/questions")
async def create_question(payload: QuestionPayload, decoded: dict = Depends(verify_token)):
    """新增一題到個人題庫"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    cleaned = _validate_question_payload(payload)
    cleaned["created_at"] = firestore.SERVER_TIMESTAMP
    cleaned["updated_at"] = firestore.SERVER_TIMESTAMP

    try:
        ref = db.collection("users").document(uid).collection("questions").document()
        ref.set(cleaned)
        # 回傳時去掉 sentinel
        out = dict(cleaned)
        out.pop("created_at", None)
        out.pop("updated_at", None)
        out["id"] = ref.id
        return {"status": "success", "question": out}
    except Exception as e:
        print(f"Error creating question: {e}")
        raise HTTPException(status_code=500, detail=f"新增失敗: {e}")


@app.patch("/api/questions/{qid}")
async def update_question(qid: str, payload: QuestionPayload, decoded: dict = Depends(verify_token)):
    """編輯個人題庫中的某一題"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    ref = db.collection("users").document(uid).collection("questions").document(qid)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="找不到這題")

    cleaned = _validate_question_payload(payload)
    cleaned["updated_at"] = firestore.SERVER_TIMESTAMP

    try:
        ref.update(cleaned)
        out = dict(cleaned)
        out.pop("updated_at", None)
        out["id"] = qid
        return {"status": "success", "question": out}
    except Exception as e:
        print(f"Error updating question: {e}")
        raise HTTPException(status_code=500, detail=f"更新失敗: {e}")


@app.delete("/api/questions/{qid}")
async def delete_question(qid: str, decoded: dict = Depends(verify_token)):
    """刪除個人題庫中的某一題"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    ref = db.collection("users").document(uid).collection("questions").document(qid)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="找不到這題")
    try:
        ref.delete()
        return {"status": "success", "id": qid}
    except Exception as e:
        print(f"Error deleting question: {e}")
        raise HTTPException(status_code=500, detail=f"刪除失敗: {e}")


def _public_question_docs() -> list:
    """公共題庫的所有題目。資料庫裡是空的（例如沒人跑過 seed 腳本）就先寫入內建的 30 題再讀。"""
    docs = list(db.collection("public_questions").stream())
    if docs:
        return docs
    from seed_public_questions import public_question_docs
    col = db.collection("public_questions")
    for doc_id, payload in public_question_docs():
        col.document(doc_id).set(payload)
    print("[public_questions] 題庫是空的，已自動寫入內建題目")
    return list(col.stream())


@app.get("/api/public_questions")
async def list_public_questions(decoded: dict = Depends(verify_token)):
    """列出公共題庫"""
    try:
        docs = _public_question_docs()
        questions = [_serialize_question(d.to_dict() or {}, d.id) for d in docs]
        questions.sort(key=lambda q: q.get("category") or "")
        return {"status": "success", "questions": questions}
    except Exception as e:
        print(f"Error listing public questions: {e}")
        raise HTTPException(status_code=500, detail=f"讀取公共題庫失敗: {e}")


class ImportQuestionPayload(BaseModel):
    public_id: str


@app.post("/api/questions/import")
async def import_public_question(payload: ImportQuestionPayload, decoded: dict = Depends(verify_token)):
    """從公共題庫複製一題到自己的個人題庫"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    src = db.collection("public_questions").document(payload.public_id).get()
    if not src.exists:
        raise HTTPException(status_code=404, detail="公共題庫找不到這題")

    src_data = src.to_dict() or {}
    new_q = {
        "question": src_data.get("question", ""),
        "options": src_data.get("options", []),
        "has_answer": bool(src_data.get("has_answer", False)),
        "correct_index": src_data.get("correct_index"),
        "imported_from_public": payload.public_id,
        "created_at": firestore.SERVER_TIMESTAMP,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }

    try:
        ref = db.collection("users").document(uid).collection("questions").document()
        ref.set(new_q)
        out = {
            "id": ref.id,
            "question": new_q["question"],
            "options": new_q["options"],
            "has_answer": new_q["has_answer"],
            "correct_index": new_q["correct_index"],
        }
        return {"status": "success", "question": out}
    except Exception as e:
        print(f"Error importing question: {e}")
        raise HTTPException(status_code=500, detail=f"複製失敗: {e}")


def _pick_question_for_host(host_uid: str, source: str, question_id: Optional[str]) -> Optional[dict]:
    """
    根據 source 決定用哪一題：
    - "mine":    從 host 個人題庫隨機
    - "public":  從公共題庫隨機
    - "specific":精準用 question_id（可能是 mine 或 public）
    回傳 dict: {question, options, has_answer, correct_index}；找不到回 None
    """
    import random

    if source == "mine":
        docs = list(db.collection("users").document(host_uid).collection("questions").stream())
        if not docs:
            return None
        pick = random.choice(docs)
        d = pick.to_dict() or {}
        return {
            "question": d.get("question", ""),
            "options": d.get("options", []),
            "has_answer": bool(d.get("has_answer", False)),
            "correct_index": d.get("correct_index"),
        }

    if source == "public":
        docs = _public_question_docs()
        if not docs:
            return None
        pick = random.choice(docs)
        d = pick.to_dict() or {}
        return {
            "question": d.get("question", ""),
            "options": d.get("options", []),
            "has_answer": bool(d.get("has_answer", False)),
            "correct_index": d.get("correct_index"),
        }

    if source == "specific" and question_id:
        # 先試個人題庫，再試公共題庫
        ref1 = db.collection("users").document(host_uid).collection("questions").document(question_id).get()
        if ref1.exists:
            d = ref1.to_dict() or {}
            return {
                "question": d.get("question", ""),
                "options": d.get("options", []),
                "has_answer": bool(d.get("has_answer", False)),
                "correct_index": d.get("correct_index"),
            }
        ref2 = db.collection("public_questions").document(question_id).get()
        if ref2.exists:
            d = ref2.to_dict() or {}
            return {
                "question": d.get("question", ""),
                "options": d.get("options", []),
                "has_answer": bool(d.get("has_answer", False)),
                "correct_index": d.get("correct_index"),
            }

    return None


# ===== 聚會照片 API =====
MAX_PHOTOS_PER_MEETING = 10
PHOTO_MAX_BYTES = 10 * 1024 * 1024  # 硬上限 10MB（前端壓縮後應該遠小於）


def _get_meeting_or_403(meeting_id: str, uid: str, require_host: bool = False) -> dict:
    """
    取得聚會資料：同時考慮 rooms（進行中）與 meetings（已結束/已保存）兩邊，
    只要使用者在任一邊被認定為合法身份就放行。

    背景：聚會結束後後端不會刪 rooms/{id}，但 rooms.members 只保留「目前還連線的成員」，
    中途離線的人會從 members dict 被移除。如果只看 rooms，中途離線但確實有參加過整場聚會
    的人結束後來看照片會被誤擋（bug #4）。
    meetings.participants 則是「這場聚會完整的參與者快照」，對結束的聚會最權威。
    兩邊取聯集才能同時 cover 進行中與結束後兩種情境。
    """
    meeting_doc = db.collection("meetings").document(meeting_id).get()
    room_doc = db.collection("rooms").document(meeting_id).get()

    if not meeting_doc.exists and not room_doc.exists:
        raise HTTPException(status_code=404, detail="找不到這場聚會紀錄")

    meeting_data = meeting_doc.to_dict() if meeting_doc.exists else {}
    room_data = room_doc.to_dict() if room_doc.exists else {}

    participants = meeting_data.get("participants") or []
    room_host_uid = room_data.get("host_uid")
    room_members = room_data.get("members") or {}

    # 身份聯集：meetings.participants  ∪  rooms.host_uid  ∪  rooms.members
    in_meeting = uid in participants
    in_room = (uid == room_host_uid) or (uid in room_members)

    if not (in_meeting or in_room):
        raise HTTPException(status_code=403, detail="你沒有參與這場聚會")

    # host_uid 優先看 meetings（結束後的穩定快照），沒有才看 rooms
    final_host_uid = meeting_data.get("host_uid") or room_host_uid
    if require_host and final_host_uid != uid:
        raise HTTPException(status_code=403, detail="只有房主可以執行此操作")

    # 回傳 merged 資料：以 meetings 為主，缺欄位才從 rooms 補
    merged = dict(room_data)
    for k, v in meeting_data.items():
        if v is not None:
            merged[k] = v
    return merged


def _serialize_photo(data: dict, doc_id: str) -> dict:
    out = dict(data)
    out["id"] = doc_id
    meeting_id = out.pop("meeting_id", None)
    out.pop("url", None)
    if meeting_id:
        out["content_path"] = f"/api/meetings/{meeting_id}/photos/{doc_id}/content"
    ts = out.get("uploaded_at")
    if ts and hasattr(ts, "isoformat"):
        out["uploaded_at"] = ts.isoformat()
    elif ts:
        out["uploaded_at"] = str(ts)
    return out


def _resolve_photo_upload_uid(authorization: Optional[str], guest_uid: Optional[str]) -> str:
    if authorization and authorization.startswith("Bearer "):
        id_token = authorization.split(" ", 1)[1].strip()
        try:
            decoded = _verify_id_token(id_token)
        except Exception as e:
            print(f"Photo upload token verification failed: {e}")
            raise HTTPException(status_code=401, detail=f"Token 驗證失敗: {e}")
        uid = decoded.get("uid") or decoded.get("user_id")
        if not uid:
            raise HTTPException(status_code=401, detail="Token 內無 uid")
        return uid

    guest_uid = (guest_uid or "").strip()
    if guest_uid:
        if not _is_guest_user_id(guest_uid):
            raise HTTPException(status_code=401, detail="訪客身份無效")
        return guest_uid

    raise HTTPException(status_code=401, detail="請先登入或加入聚會")


@app.post("/api/meetings/{meeting_id}/photos")
async def upload_meeting_photo(
    meeting_id: str,
    file: UploadFile = File(...),
    authorization: Optional[str] = Header(None),
    x_guest_uid: Optional[str] = Header(None),
):
    """參與者上傳照片到 Firebase Storage，並在 Firestore 存 metadata"""
    uid = _resolve_photo_upload_uid(authorization, x_guest_uid)

    _get_meeting_or_403(meeting_id, uid)

    # 檢查數量上限
    photos_col = db.collection("meetings").document(meeting_id).collection("photos")
    existing = list(photos_col.stream())
    if len(existing) >= MAX_PHOTOS_PER_MEETING:
        raise HTTPException(status_code=400, detail=f"每場聚會最多 {MAX_PHOTOS_PER_MEETING} 張照片")

    # 🔒 [Bug 4 修正 v15.3] content_type 白名單,排除 SVG (含可執行 script,
    #     若使用者直接點 storage URL 會在 S3 網域下執行 JS)
    ALLOWED_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"}
    if not file.content_type or file.content_type not in ALLOWED_PHOTO_TYPES:
        raise HTTPException(status_code=400, detail="只接受 JPEG / PNG / WebP / HEIC 圖片")

    try:
        content = await file.read()
        if len(content) > PHOTO_MAX_BYTES:
            raise HTTPException(status_code=400, detail="檔案太大 (>10MB)")

        # 副檔名(白名單,並依 content_type 為主而不是 filename)
        ext_by_ct = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic", "image/heif": "heif"}
        ext = ext_by_ct[file.content_type]
        photo_id = uuid.uuid4().hex
        blob_name = f"meeting-photos/{meeting_id}/{photo_id}.{ext}"

        bucket = _storage_bucket()
        blob = bucket.blob(blob_name)
        blob.upload_from_string(content, content_type=file.content_type)
        # Blob 保持 private；前端改經過有參與者驗證的 content API 取圖。

        # 寫 Firestore
        is_first = len(existing) == 0
        payload = {
            "meeting_id": meeting_id,
            "storage_path": blob_name,
            "content_type": file.content_type,
            "uploaded_by": uid,
            "uploaded_at": firestore.SERVER_TIMESTAMP,
            "is_cover": is_first,  # 第一張自動設為封面
        }
        photos_col.document(photo_id).set(payload)

        # 如果這是第一張，更新 meeting doc 方便清單直接顯示封面縮圖
        # 用 set + merge=True：聚會進行中 meetings/{id} 還不存在也能寫入（END_SESSION 會再 merge 其餘欄位）
        if is_first:
            db.collection("meetings").document(meeting_id).set({
                "cover_photo_id": photo_id,
                "cover_url": firestore.DELETE_FIELD,
            }, merge=True)

        saved = payload.copy()
        saved["uploaded_at"] = datetime.datetime.utcnow().isoformat()
        return {"status": "success", "photo": _serialize_photo(saved, photo_id)}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error uploading photo: {e}")
        raise HTTPException(status_code=500, detail=f"上傳失敗: {e}")


@app.get("/api/meetings/{meeting_id}/photos")
async def list_meeting_photos(meeting_id: str, decoded: dict = Depends(verify_token)):
    """列出聚會的所有照片（參與者即可查看）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _get_meeting_or_403(meeting_id, uid)

    photos_col = db.collection("meetings").document(meeting_id).collection("photos")
    docs = list(photos_col.stream())
    photos = [_serialize_photo(d.to_dict() or {}, d.id) for d in docs]
    for photo in photos:
        photo["content_path"] = f"/api/meetings/{meeting_id}/photos/{photo['id']}/content"
    # 封面優先，其餘照 uploaded_at 先後排列
    photos.sort(key=lambda p: (not p.get("is_cover"), p.get("uploaded_at") or ""))
    return {"status": "success", "photos": photos, "max": MAX_PHOTOS_PER_MEETING}


# ── 結算頁的寵物文字：聚會結束後每個人各自要一句（Qwen 生成；失敗時前端用規則版） ──
SUMMARY_CONTEXT_LABELS = {
    "general": ("一般聚會", "casual gathering"), "meeting": ("開會", "meeting"), "family": ("家庭聚會", "family gathering"),
    "study": ("讀書會", "study group"), "class": ("專心上課", "class"), "meal": ("吃飯聚餐", "meal"),
    "date": ("約會", "date"), "social": ("認識新朋友", "meeting new people"), "outdoor": ("旅行", "trip"),
}


class SummaryMessageRequest(BaseModel):
    lang: Optional[str] = None


def _summary_message_data(room: dict, uid: str) -> Optional[dict]:
    """這個人的結算數據（給 prompt 用）；不在排行裡（上課老師）或跑出去沒回來（0 分）回傳 None。"""
    result = room.get("final_result") or {}
    row = next((r for r in result.get("score_ranking") or [] if r.get("uid") == uid), None)
    if not row:
        return None
    info = (room.get("all_participants") or {}).get(uid) or {}
    if info.get("abandoned"):
        return None   # 0 分的原因很明確，規則版的文字就夠了
    context = room.get("context", "general")
    difficulty = room.get("difficulty", "M")
    minutes = int(row.get("attended_minutes") if row.get("attended_minutes") is not None else result.get("duration_minutes") or 0)
    deviations = int(row.get("deviations") or 0)
    parts = _score_parts(minutes, deviations, difficulty, context, info.get("quality_metrics"))
    zh, en = SUMMARY_CONTEXT_LABELS.get(context, ("聚會", "gathering"))
    return {
        "context": context, "context_label": zh, "context_label_en": en,
        "attended_minutes": minutes, "duration_minutes": int(result.get("duration_minutes") or 0),
        "deviations": deviations, "grace_sec": _phone.grace_sec(difficulty), "score": int(row.get("score") or 0),
        **parts, "is_host": uid == room.get("host_uid"),
    }


@app.post("/api/rooms/{room_id}/summary-message")
async def summary_message(
    room_id: str,
    body: SummaryMessageRequest,
    decoded: dict = Depends(verify_token_or_guest),
):
    uid = decoded.get("uid") or decoded.get("user_id")
    lang = "en" if (body.lang or "").lower().startswith("en") else "zh"
    room = rooms.get(room_id)
    if not room or room.get("status") != "ENDED" or not room.get("final_result"):
        raise HTTPException(status_code=404, detail="這場聚會還沒結算")
    cache = room.setdefault("summary_messages", {})
    key = f"{uid}:{lang}"
    if key not in cache:
        data = _summary_message_data(room, uid)
        message = None
        if data and llm is not None:
            message = await asyncio.to_thread(llm.generate_summary_message, data, lang)
        if message is None:
            return {"message": None}   # 不快取失敗：之後重新打開總結頁可以再試
        cache[key] = message
    return {"message": cache[key]}


# ── 讀書會問題板的照片（題目打字麻煩時直接拍）：只給這場聚會的人看，不進聚會相簿 ──
QUESTION_IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/heic": "heic", "image/heif": "heif"}


@app.post("/api/rooms/{room_id}/questions/image")
async def upload_question_image(
    room_id: str,
    file: UploadFile = File(...),
    decoded: dict = Depends(verify_token_or_guest),
):
    uid = decoded.get("uid") or decoded.get("user_id")
    room = rooms.get(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="找不到這場聚會")
    ok, reason = _study.can_upload_image(room, uid)
    if not ok:
        raise HTTPException(status_code=400, detail=reason)
    ext = QUESTION_IMAGE_TYPES.get((file.content_type or "").lower())
    if not ext:
        raise HTTPException(status_code=400, detail="只接受 JPEG / PNG / WebP / HEIC 圖片")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="照片是空的")
    if len(content) > _study.QUESTION_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="照片太大，請換一張")
    image_id = uuid.uuid4().hex
    path = f"room-questions/{room_id}/{image_id}.{ext}"
    try:
        _storage_bucket().blob(path).upload_from_string(content, content_type=file.content_type)
    except Exception as e:
        print(f"[question-image] upload failed for room={room_id}: {e}")
        raise HTTPException(status_code=500, detail="照片上傳失敗")
    _study.note_image(room, image_id, uid, path, file.content_type)
    try:
        db.collection("rooms").document(room_id).update({"question_images": room["question_images"]})
    except Exception as e:
        print(f"Error saving question image in Firestore: {e}")
    return {"status": "success", "image_id": image_id}


@app.get("/api/rooms/{room_id}/questions/image/{image_id}")
async def get_question_image(
    room_id: str,
    image_id: str,
    decoded: dict = Depends(verify_token_or_guest),
):
    uid = decoded.get("uid") or decoded.get("user_id")
    room = rooms.get(room_id)
    if room is None:   # 後端重啟過：從資料庫讀
        snap = db.collection("rooms").document(room_id).get()
        room = (snap.to_dict() or {}) if snap.exists else None
    if not room:
        raise HTTPException(status_code=404, detail="找不到這場聚會")
    if not _study.can_view_image(room, uid):
        raise HTTPException(status_code=403, detail="你沒有參與這場聚會")
    img = _study.image_for(room, image_id)
    if not img:
        raise HTTPException(status_code=404, detail="找不到這張照片")
    try:
        content = _storage_bucket().blob(img["path"]).download_as_bytes()
    except Exception as e:
        print(f"[question-image] download failed for {img.get('path')}: {e}")
        raise HTTPException(status_code=500, detail="讀取照片失敗")
    return Response(content=content, media_type=img.get("content_type") or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/meetings/{meeting_id}/photos/{photo_id}/content")
async def get_meeting_photo_content(
    meeting_id: str,
    photo_id: str,
    decoded: dict = Depends(verify_token),
):
    """經過參與者驗證後回傳 private Storage 圖片。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _get_meeting_or_403(meeting_id, uid)

    photo_ref = db.collection("meetings").document(meeting_id).collection("photos").document(photo_id)
    photo_doc = photo_ref.get()
    if not photo_doc.exists:
        raise HTTPException(status_code=404, detail="找不到這張照片")
    photo = photo_doc.to_dict() or {}
    storage_path = photo.get("storage_path")
    if not storage_path:
        raise HTTPException(status_code=404, detail="照片檔案不存在")

    try:
        blob = _storage_bucket().blob(storage_path)
        content = blob.download_as_bytes()
        # 舊版本上傳過的公開 blob 在第一次合法讀取時順便收回 public ACL。
        try:
            blob.make_private()
        except Exception as acl_err:
            print(f"[photo] make_private skipped for {storage_path}: {acl_err}")
        return Response(
            content=content,
            media_type=photo.get("content_type") or blob.content_type or "image/jpeg",
            headers={"Cache-Control": "private, max-age=300"},
        )
    except Exception as e:
        print(f"[photo] download failed for {storage_path}: {e}")
        raise HTTPException(status_code=500, detail="讀取照片失敗")


@app.delete("/api/meetings/{meeting_id}/photos/{photo_id}")
async def delete_meeting_photo(
    meeting_id: str, photo_id: str, decoded: dict = Depends(verify_token)
):
    """房主刪除指定的照片（連同 Storage 裡的 blob）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _get_meeting_or_403(meeting_id, uid, require_host=True)

    photo_ref = db.collection("meetings").document(meeting_id).collection("photos").document(photo_id)
    photo_doc = photo_ref.get()
    if not photo_doc.exists:
        raise HTTPException(status_code=404, detail="找不到這張照片")
    photo_data = photo_doc.to_dict() or {}
    was_cover = bool(photo_data.get("is_cover"))

    # 刪 Storage（失敗不阻斷 Firestore 的刪除，避免殘留指向不存在檔案的 metadata）
    try:
        blob_name = photo_data.get("storage_path")
        if blob_name:
            bucket = _storage_bucket()
            blob = bucket.blob(blob_name)
            if blob.exists():
                blob.delete()
    except Exception as e:
        print(f"Warning: failed to delete blob: {e}")

    photo_ref.delete()

    # 如果刪的是封面，把第一張剩下的照片升格成封面
    if was_cover:
        remaining = list(db.collection("meetings").document(meeting_id).collection("photos").stream())
        if remaining:
            new_cover = remaining[0]
            new_cover.reference.update({"is_cover": True})
            new_data = new_cover.to_dict() or {}
            db.collection("meetings").document(meeting_id).set({
                "cover_photo_id": new_cover.id,
                "cover_url": firestore.DELETE_FIELD,
                "cover_set_by_host": False,   # 自動補上的封面不算主持人選的
            }, merge=True)
        else:
            # 只有在 meetings doc 存在時才移除封面欄位（進行中的聚會還沒建立 doc，無須處理）
            try:
                meeting_doc = db.collection("meetings").document(meeting_id).get()
                if meeting_doc.exists:
                    db.collection("meetings").document(meeting_id).update({
                        "cover_url": firestore.DELETE_FIELD,
                        "cover_photo_id": firestore.DELETE_FIELD,
                        "cover_set_by_host": False,
                    })
            except Exception as e:
                print(f"Warning: clear cover fields failed: {e}")

    return {"status": "success"}


@app.patch("/api/meetings/{meeting_id}/photos/{photo_id}/cover")
async def set_meeting_photo_cover(
    meeting_id: str, photo_id: str, decoded: dict = Depends(verify_token)
):
    """房主指定某張為封面"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _get_meeting_or_403(meeting_id, uid, require_host=True)

    photos_col = db.collection("meetings").document(meeting_id).collection("photos")
    target_ref = photos_col.document(photo_id)
    target_doc = target_ref.get()
    if not target_doc.exists:
        raise HTTPException(status_code=404, detail="找不到這張照片")

    # 所有照片的 is_cover 一次重寫：目標 True，其餘 False
    batch = db.batch()
    for d in photos_col.stream():
        batch.update(d.reference, {"is_cover": d.id == photo_id})
    batch.commit()

    target_data = target_doc.to_dict() or {}
    db.collection("meetings").document(meeting_id).set({
        "cover_photo_id": photo_id,
        "cover_url": firestore.DELETE_FIELD,
        "cover_set_by_host": True,   # 主持人手動選的封面：報紙優先用這張（不跑人臉數量比較）
    }, merge=True)
    return {"status": "success"}


# ===== 聚會逐字稿 / Newspaper API =====
class TranscriptEntryPayload(BaseModel):
    speaker_uid: str
    speaker_name: Optional[str] = None
    text: str
    started_at_ms: Optional[int] = None
    duration_sec: Optional[float] = None
    # 這句講的時間（伺服器時鐘，前端用 serverClockOffset 換算）；多支手機的逐字稿靠它對齊、去重複
    abs_ms: Optional[int] = None


class TranscriptUploadPayload(BaseModel):
    entries: List[TranscriptEntryPayload]


def _serialize_transcript(data: dict, doc_id: str) -> dict:
    out = dict(data)
    out["id"] = doc_id
    ts = out.get("created_at")
    if ts and hasattr(ts, "isoformat"):
        out["created_at"] = ts.isoformat()
    elif ts:
        out["created_at"] = str(ts)
    return out


def _speech_units(text: str) -> int:
    """粗略估算發言量：英文以詞數為主，中文以非空白字元數折算。"""
    text = (text or "").strip()
    if not text:
        return 0
    words = [w for w in text.replace("\n", " ").split(" ") if w.strip()]
    non_space_chars = len("".join(text.split()))
    return max(len(words), int(non_space_chars / 2))


def _clean_transcript_text(text: str, limit: int = 180) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def _collect_meeting_transcripts(meeting_id: str) -> list:
    docs = list(
        db.collection("meetings")
        .document(meeting_id)
        .collection("transcripts")
        .order_by("started_at_ms")
        .stream()
    )
    # 多支手機同時錄音（以及同一支手機的 Whisper＋即時預覽）會有重複的句子，讀取時合併
    return _tm.merge([_serialize_transcript(d.to_dict() or {}, d.id) for d in docs])


def _transcript_clock(meeting_id: str, meeting: dict) -> int:
    """這場聚會正式開始的時間（伺服器毫秒）；逐字稿的 started_at_ms 以它為 0。"""
    live = rooms.get(meeting_id) or {}
    return int(live.get("active_started_ms") or meeting.get("active_started_ms") or meeting.get("started_at_ms") or 0)


def _participant_nickname(meeting_id: str, meeting: dict, uid: str) -> str:
    for source in ((rooms.get(meeting_id) or {}).get("all_participants"), meeting.get("all_participants"), meeting.get("members")):
        nick = ((source or {}).get(uid) or {}).get("nickname")
        if nick:
            return nick
    for m in meeting.get("members_snapshot") or []:
        if m.get("uid") == uid and m.get("nickname"):
            return m["nickname"]
    return ""


def _collect_meeting_photos(meeting_id: str) -> list:
    docs = list(db.collection("meetings").document(meeting_id).collection("photos").stream())
    photos = []
    for doc in docs:
        data = doc.to_dict() or {}
        data["meeting_id"] = meeting_id
        photos.append(_serialize_photo(data, doc.id))
    photos.sort(key=lambda p: (not p.get("is_cover"), p.get("uploaded_at") or ""))
    return photos


def _speaker_display_name(raw_speaker: str, speaker_map: dict) -> str:
    if raw_speaker in speaker_map:
        return speaker_map[raw_speaker]
    label = f"Speaker {len(speaker_map) + 1}"
    speaker_map[raw_speaker] = label
    return label


def _is_low_confidence_whisper_segment(segment: dict, text: str) -> bool:
    """Filter common Whisper hallucinations from short/silent meeting chunks."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    duration = float(segment.get("end") or 0) - float(segment.get("start") or 0)
    no_speech_prob = segment.get("no_speech_prob")
    avg_logprob = segment.get("avg_logprob")
    compression_ratio = segment.get("compression_ratio")
    if no_speech_prob is not None and float(no_speech_prob) >= 0.55:
        return True
    if avg_logprob is not None and float(avg_logprob) < -1.0:
        return True
    if compression_ratio is not None and float(compression_ratio) > 2.4:
        return True
    if duration < 1.0 and len(stripped) <= 4:
        return True
    return False


def _normalize_stt_segments(segments: list, engine: str, language: str = "") -> list:
    speaker_map = {}
    entries = []
    for idx, seg in enumerate(segments or []):
        text = " ".join((seg.get("text") or "").split())
        if engine == "openai-whisper" and _is_low_confidence_whisper_segment(seg, text):
            print(f"[stt] dropped low-confidence segment: {text}")
            continue
        if not text:
            continue
        raw_speaker = (
            seg.get("speaker")
            or seg.get("speaker_id")
            or seg.get("speaker_uid")
            or "SPEAKER_1"
        )
        start = float(seg.get("start") or 0)
        end = float(seg.get("end") or start)
        speaker_name = _speaker_display_name(str(raw_speaker), speaker_map)
        entries.append({
            "speaker_uid": str(raw_speaker)[:80],
            "speaker_name": speaker_name,
            "text": text,
            "started_at_ms": int(start * 1000),
            "duration_sec": max(0.0, round(end - start, 2)),
            "source": "audio",
            "transcription_engine": engine,
            "language": language,
            "segment_index": idx,
        })
    return entries


def _save_transcript_entries(meeting_id: str, uid: str, entries: list, source: str = "manual") -> int:
    col = db.collection("meetings").document(meeting_id).collection("transcripts")
    batch = db.batch()
    saved_count = 0

    for entry in entries:
        text = (entry.get("text") or "").strip()
        speaker_uid = (entry.get("speaker_uid") or "").strip()
        if not text or not speaker_uid:
            continue
        doc_ref = col.document(uuid.uuid4().hex)
        batch.set(doc_ref, {
            "speaker_uid": speaker_uid[:80],
            "speaker_name": (entry.get("speaker_name") or "").strip()[:40],
            "text": text[:2000],
            "started_at_ms": int(entry.get("started_at_ms") or 0),
            "duration_sec": float(entry.get("duration_sec") or 0),
            "source": (entry.get("source") or source)[:30],
            "transcription_engine": (entry.get("transcription_engine") or "")[:40],
            "language": (entry.get("language") or "")[:20],
            "created_by": uid,
            "created_at": firestore.SERVER_TIMESTAMP,
            **({"abs_ms": int(entry["abs_ms"])} if entry.get("abs_ms") else {}),
        })
        saved_count += 1

    if saved_count:
        batch.commit()
        db.collection("meetings").document(meeting_id).set({
            "transcript_count": firestore.Increment(saved_count),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }, merge=True)
    return saved_count


def _get_cached_whisperx_model():
    import whisperx

    key = f"whisperx:{STT_MODEL}:{STT_DEVICE}:{STT_COMPUTE_TYPE}"
    if key not in _STT_MODEL_CACHE:
        _STT_MODEL_CACHE[key] = whisperx.load_model(
            STT_MODEL,
            STT_DEVICE,
            compute_type=STT_COMPUTE_TYPE,
        )
    return _STT_MODEL_CACHE[key]


def _transcribe_with_whisperx(
    audio_path: str,
    language: Optional[str],
    min_speakers: Optional[int],
    max_speakers: Optional[int],
) -> dict:
    import whisperx

    model = _get_cached_whisperx_model()
    audio = whisperx.load_audio(audio_path)
    kwargs = {}
    if language:
        kwargs["language"] = language
    result = model.transcribe(audio, batch_size=STT_BATCH_SIZE, **kwargs)
    detected_language = result.get("language") or language or ""

    try:
        align_model, metadata = whisperx.load_align_model(
            language_code=detected_language,
            device=STT_DEVICE,
        )
        result = whisperx.align(
            result.get("segments", []),
            align_model,
            metadata,
            audio,
            STT_DEVICE,
            return_char_alignments=False,
        )
    except Exception as e:
        print(f"[stt] WhisperX alignment skipped: {e}")

    diarization_enabled = False
    if HUGGINGFACE_TOKEN:
        try:
            diarize_model = whisperx.DiarizationPipeline(
                use_auth_token=HUGGINGFACE_TOKEN,
                device=STT_DEVICE,
            )
            diarize_kwargs = {}
            if min_speakers:
                diarize_kwargs["min_speakers"] = int(min_speakers)
            if max_speakers:
                diarize_kwargs["max_speakers"] = int(max_speakers)
            diarize_segments = diarize_model(audio, **diarize_kwargs)
            result = whisperx.assign_word_speakers(diarize_segments, result)
            diarization_enabled = True
        except Exception as e:
            print(f"[stt] WhisperX diarization skipped: {e}")
    else:
        print("[stt] HUGGINGFACE_TOKEN not set; diarization skipped")

    entries = _normalize_stt_segments(
        result.get("segments", []),
        "whisperx",
        detected_language,
    )
    return {
        "engine": "whisperx",
        "language": detected_language,
        "diarization": diarization_enabled,
        "entries": entries,
    }


def _get_cached_openai_whisper_model():
    import whisper

    key = f"openai-whisper:{STT_MODEL}:{STT_DEVICE}"
    if key not in _STT_MODEL_CACHE:
        _STT_MODEL_CACHE[key] = whisper.load_model(STT_MODEL, device=STT_DEVICE)
    return _STT_MODEL_CACHE[key]


def _transcribe_with_openai_whisper(audio_path: str, language: Optional[str]) -> dict:
    model = _get_cached_openai_whisper_model()
    kwargs = {
        "fp16": STT_DEVICE != "cpu",
        "temperature": 0,
        "condition_on_previous_text": False,
        "no_speech_threshold": 0.55,
        "logprob_threshold": -1.0,
        "compression_ratio_threshold": 2.4,
        "initial_prompt": "以下是繁體中文的聚會對話逐字稿。",
    }
    if language:
        kwargs["language"] = language
    result = model.transcribe(audio_path, **kwargs)
    detected_language = result.get("language") or language or ""
    entries = _normalize_stt_segments(
        result.get("segments", []),
        "openai-whisper",
        detected_language,
    )
    return {
        "engine": "openai-whisper",
        "language": detected_language,
        "diarization": False,
        "entries": entries,
    }


def _transcribe_audio_file(
    audio_path: str,
    language: Optional[str],
    min_speakers: Optional[int],
    max_speakers: Optional[int],
) -> dict:
    if STT_ENGINE == "whisperx":
        return _transcribe_with_whisperx(audio_path, language, min_speakers, max_speakers)
    return _transcribe_with_openai_whisper(audio_path, language)


def _build_participation(transcripts: list, meeting: dict) -> list:
    stats: Dict[str, dict] = {}

    for entry in transcripts:
        uid = entry.get("speaker_uid") or "unknown"
        row = stats.setdefault(uid, {
            "uid": uid,
            "nickname": entry.get("speaker_name") or uid,
            "utterance_count": 0,
            "speech_units": 0,
            "talk_time_sec": 0.0,
        })
        row["utterance_count"] += 1
        row["speech_units"] += _speech_units(entry.get("text", ""))
        row["talk_time_sec"] += float(entry.get("duration_sec") or 0)
        if entry.get("speaker_name"):
            row["nickname"] = entry.get("speaker_name")

    # 沒有逐字稿時，至少用聚會成員快照產生 baseline，前端仍可顯示 newspaper。
    if not stats:
        for member in meeting.get("members_snapshot") or []:
            uid = member.get("uid") or member.get("nickname") or "unknown"
            stats[uid] = {
                "uid": uid,
                "nickname": member.get("nickname") or uid,
                "utterance_count": 0,
                "speech_units": 0,
                "talk_time_sec": 0.0,
            }

    max_units = max([v["speech_units"] for v in stats.values()] + [1])
    max_utterances = max([v["utterance_count"] for v in stats.values()] + [1])

    rows = []
    for row in stats.values():
        # 以發言內容量與發言次數混合估算參與度。
        score = int(round(
            (row["speech_units"] / max_units) * 70 +
            (row["utterance_count"] / max_utterances) * 30
        ))
        if row["utterance_count"] == 0:
            role = "Memory keeper"
        elif score >= 75:
            role = "Conversation starter"
        elif score >= 45:
            role = "Active participant"
        else:
            role = "Thoughtful listener"

        rows.append({
            **row,
            "talk_time_sec": round(row["talk_time_sec"], 1),
            "participation_score": score,
            "role": role,
        })

    rows.sort(key=lambda x: x["participation_score"], reverse=True)
    return rows


def _newspaper_context(meeting_id: str, meeting: dict) -> str:
    """這場選的情境；改版前的聚會紀錄沒存，就去房間資料找，再找不到用一般聚會。"""
    ctx = meeting.get("context")
    if not ctx:
        try:
            room_snap = db.collection("rooms").document(meeting.get("room_id") or meeting_id).get()
            ctx = (room_snap.to_dict() or {}).get("context") if room_snap.exists else None
        except Exception as e:  # noqa: BLE001
            print(f"[newspaper] room context lookup failed: {e}")
    return ctx if ctx in SUMMARY_CONTEXT_LABELS else "general"


def _newspaper_pet(meeting: dict) -> Optional[dict]:
    """群組聚會才有寵物；改版前的聚會紀錄沒存寵物，就用群組現在的寵物。"""
    group_id = meeting.get("group_id")
    if not group_id:
        return None
    name, face = meeting.get("group_pet_name") or "", meeting.get("group_pet_face_url") or ""
    if not face:
        try:
            g_snap = db.collection("groups").document(group_id).get()
            g_data = (g_snap.to_dict() or {}) if g_snap.exists else {}
            name, face = name or g_data.get("pet_name") or "", g_data.get("pet_face_url") or ""
        except Exception as e:  # noqa: BLE001
            print(f"[newspaper] group pet lookup failed: {e}")
    return {"name": name or "群組寵物", "face_url": face} if face else None


def _newspaper_roster(meeting: dict) -> list:
    """出席名單：參加過的每個人（不論多久），附各自的參加分鐘；不計分的人（上課的老師）分心是 None。"""
    duration = int(meeting.get("duration_minutes") or 0)
    ranking = {r.get("uid"): r for r in meeting.get("score_ranking") or meeting.get("deviation_ranking") or []}
    rows, seen = [], set()
    for member in meeting.get("members_snapshot") or []:
        uid = member.get("uid") or member.get("nickname") or f"member-{len(rows)}"
        if uid in seen:
            continue
        seen.add(uid)
        rank = ranking.get(uid) or {}
        minutes = member.get("attended_minutes")
        if minutes is None:
            minutes = rank.get("attended_minutes", duration)
        rows.append({
            "uid": member.get("uid") or "",
            "name": member.get("nickname") or rank.get("nickname") or "成員",
            "attended_minutes": int(minutes or 0),
            "deviations": int(rank["deviations"]) if "deviations" in rank else None,
            "is_guest": bool(member.get("is_guest")),
        })
    rows.sort(key=lambda r: -r["attended_minutes"])
    return rows


def _newspaper_most_focused(roster: list, duration: int) -> tuple:
    """最專注：參加超過一半時間、分心最少的人（最多列 3 位）。所有人都一樣時不特別挑人。"""
    eligible = [r for r in roster if r["deviations"] is not None and r["attended_minutes"] * 2 >= duration]
    if not eligible:
        return [], None
    best = min(r["deviations"] for r in eligible)
    names = [r["name"] for r in eligible if r["deviations"] == best]
    if (len(names) == len(eligible) and len(names) > 1) or len(names) > 3:
        return [], None
    return names, best


def _newspaper_headline_rules(facts: dict) -> list:
    n, d, dev, longest = facts["member_count"], facts["duration_minutes"], facts["total_deviations"], facts["longest_focus_minutes"]
    line1 = f"一個人的{d}分鐘" if n == 1 else f"{n}人的{facts['context_label']}"
    if dev == 0:
        line2 = "零分心的專注時光" if n == 1 else "全場零分心"
    elif longest:
        line2 = f"最長專注{longest}分鐘"
    else:
        line2 = f"一起度過{d}分鐘"
    return [line1, line2]


def _newspaper_article_rules(facts: dict) -> list:
    n, d, dev, longest = facts["member_count"], facts["duration_minutes"], facts["total_deviations"], facts["longest_focus_minutes"]
    pet = facts.get("pet_name")
    paragraphs = [f"【本報訊】一場 {n} 人參與的{facts['context_label']}，在 {d} 分鐘內順利落幕。"
                  + (f"群組寵物「{pet}」見證了整場聚會。" if pet else "")]
    # 專注情形只給評價、不寫數字（數字在下方的「本次聚會數據」）
    if dev == 0:
        focus = "整場聚會沒有人被手機打斷，大家把這段時間完整地留給了彼此。"
    elif longest and d and longest * 2 >= d:
        focus = "雖然偶爾有人看了手機，但大部分的時間，大家的注意力都在彼此身上。"
    else:
        focus = "席間手機偶爾來湊熱鬧，不過大家很快又回到了彼此的話題裡。"
    if facts["most_focused"] and not (dev == 0 and n > 1):
        names = "、".join(facts["most_focused"])
        focus += f"其中{names}全程投入，參與度最高。" if facts["most_focused_deviations"] == 0 else f"其中{names}最為投入，參與度最高。"
    paragraphs.append(focus)
    paragraphs.append("聚會尾聲，眾人意猶未盡。本報期待下一次相聚，帶來更多精彩故事。")
    return paragraphs


def _newspaper_hero(photos: list, meeting: dict, context: str, pet: Optional[dict]) -> dict:
    """主圖：有照片用照片（挑人最多的，主持人手動選的封面優先），寵物放在不擋到人的位置；沒照片用情境圖。"""
    def read_bytes(photo):
        return _storage_bucket().blob(photo["storage_path"]).download_as_bytes()
    usable = [p for p in photos if p.get("storage_path")]
    host_cover = meeting.get("cover_photo_id") if meeting.get("cover_set_by_host") else None
    hero = _newspaper_photo.build_photo_hero(usable, read_bytes, host_cover, with_pet=bool(pet))
    return hero or {"kind": "scene", "context": context}


def _build_newspaper(meeting_id: str, meeting: dict, transcripts: list, photos: list) -> dict:
    """聚會回顧報紙。數字都由這裡算；大標題（Prompt A）與內文（Prompt B）交給 Qwen，失敗就用規則版。"""
    participation = _build_participation(transcripts, meeting)
    context = _newspaper_context(meeting_id, meeting)
    context_label = SUMMARY_CONTEXT_LABELS[context][0]
    duration = int(meeting.get("duration_minutes") or 0)
    roster = _newspaper_roster(meeting)
    member_count = int(meeting.get("member_count") or len(roster))
    pet = _newspaper_pet(meeting)
    most_focused, most_focused_dev = _newspaper_most_focused(roster, duration)
    longest = meeting.get("longest_focus_minutes")
    facts = {
        "context_label": context_label,
        "duration_minutes": duration,
        "member_count": member_count,
        "total_deviations": int(meeting.get("total_deviations") or 0),
        "longest_focus_minutes": int(longest) if longest is not None else None,
        "members": [{"name": r["name"], "attended_minutes": r["attended_minutes"], "deviations": r["deviations"]} for r in roster],
        "most_focused": most_focused,
        "most_focused_deviations": most_focused_dev,
        "pet_name": (pet or {}).get("name", ""),
        "photo_count": len(photos),
        "transcript_lines": [_clean_transcript_text(e.get("text", ""), limit=200) for e in transcripts],
    }

    headline = article = None
    if llm is not None:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            head_job = pool.submit(llm.generate_newspaper_headline, facts)
            body_job = pool.submit(llm.generate_newspaper_article, facts)
            headline, article = head_job.result(), body_job.result()
    headline_by = "qwen-plus" if headline else "rules"
    article_by = "qwen-plus" if article else "rules"
    headline = headline or _newspaper_headline_rules(facts)
    article = article or _newspaper_article_rules(facts)

    cover = next((p for p in photos if p.get("is_cover")), photos[0] if photos else None)
    return {
        "id": "newspaper",
        "meeting_id": meeting_id,
        "style": "gathering_post_v2",
        "headline": headline,
        "title": "".join(headline),                 # 舊欄位相容
        "subhead": f"本次聚會歷時 {duration} 分鐘，共有 {member_count} 名成員參與",
        "article": article,
        "lead": article[0],                         # 舊欄位相容
        "headline_by": headline_by,
        "article_by": article_by,
        "generated_by": "qwen-plus" if headline_by == article_by == "qwen-plus" else "rules" if headline_by == article_by else "mixed",
        "context": context,
        "context_label": context_label,
        "pet": pet,
        "hero": _newspaper_hero(photos, meeting, context, pet),
        "cover_photo": cover,
        "photo_count": len(photos),
        "photos": photos[:10],
        "roster": roster,
        "participation": participation,
        "stats": {
            "member_count": member_count,
            "duration_minutes": duration,
            "total_deviations": facts["total_deviations"],
            "longest_focus_minutes": facts["longest_focus_minutes"],
            "transcript_entries": len(transcripts),
        },
        "generated_at": datetime.datetime.utcnow().isoformat() + "Z",
    }


@app.post("/api/meetings/{meeting_id}/transcripts")
async def upload_meeting_transcripts(
    meeting_id: str,
    payload: TranscriptUploadPayload,
    decoded: dict = Depends(verify_token),
):
    """儲存聚會逐字稿片段。前端錄音/STT 完成後可批次上傳。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    meeting = _get_meeting_or_403(meeting_id, uid)

    if not payload.entries:
        raise HTTPException(status_code=400, detail="entries 不能是空的")
    if len(payload.entries) > 200:
        raise HTTPException(status_code=400, detail="一次最多上傳 200 筆逐字稿")

    active_ms, now_ms = _transcript_clock(meeting_id, meeting), _now_ms()
    entries = []
    for entry in payload.entries:
        row = {
            "speaker_uid": entry.speaker_uid,
            "speaker_name": entry.speaker_name,
            "text": entry.text,
            "started_at_ms": entry.started_at_ms,
            "duration_sec": entry.duration_sec,
            "source": "manual",
        }
        _tm.align_entry(row, _tm.plausible_abs_ms(entry.abs_ms, active_ms, now_ms), active_ms)
        entries.append(row)
    saved_count = _save_transcript_entries(meeting_id, uid, entries, source="manual")

    if saved_count == 0:
        raise HTTPException(status_code=400, detail="沒有可儲存的逐字稿內容")
    return {"status": "success", "saved": saved_count}


@app.post("/api/meetings/{meeting_id}/transcripts/audio")
async def transcribe_meeting_audio(
    meeting_id: str,
    file: UploadFile = File(...),
    language: Optional[str] = Form(None),
    min_speakers: Optional[int] = Form(None),
    max_speakers: Optional[int] = Form(None),
    started_at_ms_offset: Optional[int] = Form(0),
    # 即時錄音：這段錄音開始的時間（伺服器時鐘）。有它才能跟其他手機的逐字稿對齊、去重複；
    # 聚會結束後才上傳的音檔沒有這個時間，照舊用 started_at_ms_offset。
    chunk_started_server_ms: Optional[int] = Form(None),
    decoded: dict = Depends(verify_token),
):
    """上傳聚會錄音，使用 WhisperX / Whisper 轉文字並寫入逐字稿集合。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    meeting = _get_meeting_or_403(meeting_id, uid)

    filename = file.filename or ""
    _, ext = os.path.splitext(filename.lower())
    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_AUDIO_TYPES and ext not in ALLOWED_AUDIO_EXTS:
        raise HTTPException(status_code=400, detail="只接受 mp3 / m4a / wav / webm / ogg / mp4 音檔")
    if min_speakers is not None and (min_speakers < 1 or min_speakers > 12):
        raise HTTPException(status_code=400, detail="min_speakers 必須介於 1 到 12")
    if max_speakers is not None and (max_speakers < 1 or max_speakers > 12):
        raise HTTPException(status_code=400, detail="max_speakers 必須介於 1 到 12")
    if min_speakers and max_speakers and min_speakers > max_speakers:
        raise HTTPException(status_code=400, detail="min_speakers 不能大於 max_speakers")

    suffix = ext if ext in ALLOWED_AUDIO_EXTS else ".audio"
    tmp_path = None
    try:
        content = await file.read()
        if not content:
            raise HTTPException(status_code=400, detail="音檔不能是空的")
        if len(content) > MAX_AUDIO_TRANSCRIPT_BYTES:
            limit_mb = MAX_AUDIO_TRANSCRIPT_BYTES // (1024 * 1024)
            raise HTTPException(status_code=400, detail=f"音檔太大，請壓縮到 {limit_mb}MB 以下")

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        result = await asyncio.to_thread(
            _transcribe_audio_file,
            tmp_path,
            (language or "").strip() or None,
            min_speakers,
            max_speakers,
        )
        entries = result.get("entries") or []
        if not entries:
            raise HTTPException(status_code=422, detail="轉錄完成，但沒有辨識到可儲存的語音內容")

        active_ms = _transcript_clock(meeting_id, meeting)
        chunk_abs = (_tm.plausible_abs_ms(chunk_started_server_ms, active_ms, _now_ms())
                     if chunk_started_server_ms is not None else None)
        offset_ms = max(0, int(started_at_ms_offset or 0))
        recorder_name = _participant_nickname(meeting_id, meeting, uid)
        diarized = bool(result.get("diarization"))
        for entry in entries:
            seg_ms = int(entry.get("started_at_ms") or 0)   # 這段錄音內的第幾毫秒
            if chunk_abs is not None:
                _tm.align_entry(entry, chunk_abs + seg_ms, active_ms)
            else:
                entry["started_at_ms"] = seg_ms + offset_ms
            # 說話者標籤只在這支手機的這段錄音裡有意義，加上錄音者才不會跟別支手機的混在一起
            entry.update(_tm.recorder_speaker(uid, recorder_name, entry.get("speaker_uid") or "SPEAKER_1",
                                              entry.get("speaker_name") or "Speaker 1", diarized))

        saved_count = _save_transcript_entries(meeting_id, uid, entries, source="audio")
        db.collection("meetings").document(meeting_id).set({
            "last_audio_transcript": {
                "filename": filename,
                "content_type": content_type,
                "engine": result.get("engine"),
                "language": result.get("language"),
                "diarization": bool(result.get("diarization")),
                "saved": saved_count,
                "created_at": firestore.SERVER_TIMESTAMP,
            }
        }, merge=True)
        return {
            "status": "success",
            "saved": saved_count,
            "engine": result.get("engine"),
            "language": result.get("language"),
            "diarization": bool(result.get("diarization")),
            "entries": entries,
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[stt] audio transcription failed: {e}")
        raise HTTPException(status_code=500, detail=f"音檔轉錄失敗: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@app.get("/api/meetings/{meeting_id}/transcripts")
async def list_meeting_transcripts(meeting_id: str, decoded: dict = Depends(verify_token)):
    """列出聚會逐字稿。只有聚會參與者可讀。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    _get_meeting_or_403(meeting_id, uid)
    transcripts = _collect_meeting_transcripts(meeting_id)
    return {"status": "success", "transcripts": transcripts}


@app.post("/api/meetings/{meeting_id}/newspaper/generate")
async def generate_meeting_newspaper(meeting_id: str, decoded: dict = Depends(verify_token)):
    """整合逐字稿、參與度與照片，產生社交貼文風格的聚會 newspaper。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    meeting = _get_meeting_or_403(meeting_id, uid)
    transcripts = _collect_meeting_transcripts(meeting_id)
    photos = _collect_meeting_photos(meeting_id)
    # 會呼叫 Qwen 與人臉偵測（各要幾秒），放到執行緒跑，不卡住其他聚會的 WebSocket
    newspaper = await asyncio.to_thread(_build_newspaper, meeting_id, meeting, transcripts, photos)

    db.collection("meetings").document(meeting_id).collection("artifacts").document("newspaper").set({
        **newspaper,
        "generated_by": uid,
        "generated_at_server": firestore.SERVER_TIMESTAMP,
    })
    db.collection("meetings").document(meeting_id).set({
        "has_newspaper": True,
        "newspaper_generated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)

    return {"status": "success", "newspaper": newspaper}


@app.get("/api/meetings/{meeting_id}/newspaper")
async def get_meeting_newspaper(meeting_id: str, decoded: dict = Depends(verify_token)):
    """讀取已產生的 newspaper；若尚未產生，回傳 404。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    _get_meeting_or_403(meeting_id, uid)
    ref = db.collection("meetings").document(meeting_id).collection("artifacts").document("newspaper")
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="這場聚會尚未產生 newspaper")

    data = snap.to_dict() or {}
    ts = data.get("generated_at_server")
    if ts and hasattr(ts, "isoformat"):
        data["generated_at_server"] = ts.isoformat()
    elif ts:
        data["generated_at_server"] = str(ts)
    return {"status": "success", "newspaper": data}


# ===== 系統工具函數 =====
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip


# ===== 難度參數系統 =====
DIFFICULTY_PARAMS: Dict[str, dict] = {
    "L": {
        "buffer_sec_per_window": 90,
        "buffer_window_sec": 900,
        "quality_decay_rate": 0.5,
        "quality_recovery_rate": 0.3,
        "pickup_tolerance_sec": 15,
        "consecutive_use_penalty_threshold": 180,
        "quality_sample_interval_sec": 30,
        "buffer_check_interval_sec": 15,
        "pin_exempt_duration_sec": 600,
        "pin_exempt_max_count": 3,
        "deviation_rate_limit_sec": 30,   # 結算時補記：沒回來的時間每幾秒算一次分心（intent／attendance）
    },
    "M": {
        "buffer_sec_per_window": 45,
        "buffer_window_sec": 900,
        "quality_decay_rate": 1.0,
        "quality_recovery_rate": 0.2,
        "pickup_tolerance_sec": 8,
        "consecutive_use_penalty_threshold": 90,
        "quality_sample_interval_sec": 20,
        "buffer_check_interval_sec": 10,
        "pin_exempt_duration_sec": 300,
        "pin_exempt_max_count": 2,
        "deviation_rate_limit_sec": 25,
    },
    "H": {
        "buffer_sec_per_window": 15,
        "buffer_window_sec": 1200,
        "quality_decay_rate": 1.5,
        "quality_recovery_rate": 0.1,
        "pickup_tolerance_sec": 3,
        "consecutive_use_penalty_threshold": 45,
        "quality_sample_interval_sec": 10,
        "buffer_check_interval_sec": 10,
        "pin_exempt_duration_sec": 180,
        "pin_exempt_max_count": 1,
        "deviation_rate_limit_sec": 20,
    },
}

CONTEXT_PARAM_OVERRIDES: Dict[str, dict] = {
    "class":       {"pickup_tolerance_sec": 0, "pin_exempt_max_count": 0},
    "meeting":     {"pickup_tolerance_sec": 0},
    "meal":        {"buffer_sec_per_window": 120, "pickup_tolerance_sec": 30},
    "family":      {"pin_exempt_duration_sec": 900, "pin_exempt_max_count": 5},
    "outdoor":     {"buffer_sec_per_window": 150, "pickup_tolerance_sec": 30},
    "date":        {"consecutive_use_penalty_threshold": 60},
    "social":      {"consecutive_use_penalty_threshold": 60},
    "study":       {"buffer_sec_per_window": 30},
}

CONTEXT_DEFAULTS: Dict[str, dict] = {
    "general":     {"difficulty": "L", "expected_duration_min": 90,  "mode": "GATHERING"},
    "meeting":     {"difficulty": "H", "expected_duration_min": 60,  "mode": "MEETING"},
    "family":      {"difficulty": "M", "expected_duration_min": 120, "mode": "FAMILY"},
    "study":       {"difficulty": "M", "expected_duration_min": 90,  "mode": "CLASS"},
    "class":       {"difficulty": "H", "expected_duration_min": 50,  "mode": "CLASS"},
    "meal":        {"difficulty": "L", "expected_duration_min": 90,  "mode": "GATHERING"},
    "date":        {"difficulty": "M", "expected_duration_min": 120, "mode": "GATHERING"},
    "social":      {"difficulty": "M", "expected_duration_min": 120, "mode": "GATHERING"},
    "outdoor":     {"difficulty": "L", "expected_duration_min": 180, "mode": "GATHERING"},
}

VALID_CONTEXTS = set(CONTEXT_DEFAULTS.keys())
VALID_DIFFICULTIES = {"L", "M", "H"}
PET_BODY_OPTIONS = ["🐶", "🐱", "🐰", "🦊"]


def get_session_params(context: str, difficulty: str) -> dict:
    """取得最終難度參數（基礎 + 情境覆寫）"""
    base = dict(DIFFICULTY_PARAMS.get(difficulty, DIFFICULTY_PARAMS["M"]))
    overrides = CONTEXT_PARAM_OVERRIDES.get(context, {})
    base.update(overrides)
    return base


# ===== 群組 API =====
class CreateGroupPayload(BaseModel):
    name: str
    member_uids: List[str] = Field(default_factory=list)


class UpdateGroupPayload(BaseModel):
    name: Optional[str] = None


class AddGroupMemberPayload(BaseModel):
    uid: Optional[str] = None
    email: Optional[str] = None


class UpdatePetPayload(BaseModel):
    pet_body_emoji: Optional[str] = None
    pet_name: Optional[str] = None
    pet_target_uid: Optional[str] = None


PET_CHARACTERS = {
    "puppy-v1": {
        "name": "奶糖",
        "avatar": "/assets/pets/illustrated/puppy-poster-v1.png",
        "body": "🐶",
    },
}


class AdoptPetPayload(BaseModel):
    character_id: str = "puppy-v1"
    name: str = Field(default="", max_length=20)


def _generate_invite_code() -> str:
    chars = string.ascii_uppercase + string.digits
    return ''.join(secrets.choice(chars) for _ in range(8))


def _mini_pet_profile(data: dict):
    target = data.get('pet_target_uid')
    if not target or target not in (data.get('member_uids') or []):
        return None
    snap = db.collection('users').document(target).get()
    if not snap.exists:
        return {'uid':target,'nickname':'','photoURL':''}
    profile = snap.to_dict() or {}
    return {'uid':target,'nickname':profile.get('nickname',''),'photoURL':profile.get('photoURL','')}


def _serialize_group(data: dict, doc_id: str) -> dict:
    out = dict(data)
    if data.get("pet_face_url"):
        out.update(_group_pet_display(data))
    out["group_id"] = doc_id
    out["pet_mini_profile"] = _mini_pet_profile(data)
    for internal_field in ("pet_action_cooldowns", "pet_action_receipts", "pet_rewarded_room_ids", "pet_face_path", "pet_portrait_path"):
        out.pop(internal_field, None)
    for f in ("created_at", "pet_last_fed_at", "pet_face_updated_at", "pet_last_session_at"):
        if out.get(f) and hasattr(out[f], "isoformat"):
            out[f] = out[f].isoformat()
        elif out.get(f):
            out[f] = str(out[f])
    return out


@app.post("/api/groups")
async def create_group(payload: CreateGroupPayload, decoded: dict = Depends(verify_token)):
    """建立新群組"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    name = (payload.name or "").strip()[:30]
    if not name:
        raise HTTPException(status_code=400, detail="群組名稱不能為空")

    # 建立時只加入建立者；其他人必須經好友檢查直接加入，或自行使用邀請碼。
    member_set = {uid}

    group_data = {
        "name": name,
        "creator_uid": uid,
        "member_uids": list(member_set),
        "created_at": firestore.SERVER_TIMESTAMP,
        # 寵物系統初始值
        "pet_target_uid": None,
        "pet_body_emoji": None,
        "pet_name": "",
        "pet_energy": 50,
        "pet_happiness": 70,
        "pet_cleanliness": 100,
        "pet_max_energy": 100,
        "pet_hp": 5,
        "pet_level": 1,
        "pet_accumulated_score": 0,
        "pet_accessories": [],
        "pet_meetings_completed": 0,
        "pet_last_session_score": None,
        "pet_last_reward_xp": 0,
        "pet_action_cooldowns": {},
        "pet_rewarded_room_ids": [],
        "pet_status": "NORMAL",
        "pet_last_fed_at": None,
        "pet_last_updated": None,   # 衰減計算 anchor：只在動作/讀書/設臉時更新
        # 寵物臉（同時當群組頭像）
        "pet_face_url": None,
        "pet_face_path": None,
        # 邀請碼
        "invite_code": _generate_invite_code(),
    }

    try:
        ref = db.collection("groups").document()
        ref.set(group_data)
        out = _serialize_group(group_data, ref.id)
        out.pop("created_at", None)
        return {"status": "success", "group": out}
    except Exception as e:
        print(f"[create_group] error: {e}")
        raise HTTPException(status_code=500, detail=f"建立群組失敗: {e}")


@app.get("/api/groups")
async def list_my_groups(decoded: dict = Depends(verify_token)):
    """列出我參與的所有群組"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    try:
        docs = list(db.collection("groups").where("member_uids", "array_contains", uid).stream())
        groups = [_serialize_group(d.to_dict() or {}, d.id) for d in docs]
        groups.sort(key=lambda g: g.get("created_at") or "", reverse=True)
        return {"status": "success", "groups": groups}
    except Exception as e:
        print(f"[list_groups] error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/groups/{group_id}")
async def get_group(group_id: str, decoded: dict = Depends(verify_token)):
    """取得群組詳情"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid not in (data.get("member_uids") or []):
        raise HTTPException(status_code=403, detail="你不是這個群組的成員")
    # 舊群組沒有 invite_code 時懶惰補上
    if not data.get("invite_code"):
        new_code = _generate_invite_code()
        doc_ref.update({"invite_code": new_code})
        data["invite_code"] = new_code

    # 展開 member_uids → members（含 nickname），前端顯示成員清單用
    member_uids = data.get("member_uids") or []
    members = []
    for m_uid in member_uids:
        try:
            u = db.collection("users").document(m_uid).get()
            ud = u.to_dict() or {} if u.exists else {}
            members.append({
                "uid": m_uid,
                "nickname": ud.get("nickname") or m_uid,
                "photoURL": ud.get("photoURL") or "",
            })
        except Exception:
            members.append({"uid": m_uid, "nickname": m_uid, "photoURL": ""})
    data["members"] = members

    return {"status": "success", "group": _serialize_group(data, group_id)}


# ===== 群組聊天室 =====
class GroupMessagePayload(BaseModel):
    text: Optional[str] = ""
    type: Optional[str] = "text"          # text | image | audio
    media_url: Optional[str] = None       # image / audio 的 Storage 下載 URL
    duration_sec: Optional[float] = None  # audio 長度（秒）




def _require_group_member(group_id: str, uid: str) -> dict:
    """確認 uid 是該群組成員，回傳群組 data；否則丟 403/404。"""
    doc = db.collection("groups").document(group_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid not in (data.get("member_uids") or []):
        raise HTTPException(status_code=403, detail="你不是這個群組的成員")
    return data


@app.get("/api/groups/{group_id}/messages")
async def list_group_messages(group_id: str, limit: int = 100, type: Optional[str] = None, decoded: dict = Depends(verify_token)):
    """列出群組聊天室訊息（舊→新）。type=system 只回傳系統通知。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _require_group_member(group_id, uid)
    msgs = []
    try:
        q = db.collection("groups").document(group_id).collection("messages")
        if type == "system":
            q = q.where("type", "==", "system")
        q = q.order_by("created_at", direction=firestore.Query.DESCENDING).limit(min(max(limit, 1), 200))
        for d in q.stream():
            m = d.to_dict() or {}
            ca = m.get("created_at")
            msgs.append({
                "id": d.id,
                "sender_uid": m.get("sender_uid", ""),
                "sender_nickname": m.get("sender_nickname", ""),
                "sender_avatar": m.get("sender_avatar", ""),
                "text": m.get("text", ""),
                "type": m.get("type", "text"),
                "system_kind": m.get("system_kind", ""),
                "media_url": m.get("media_url", ""),
                "duration_sec": m.get("duration_sec"),
                "created_at": ca.isoformat() if hasattr(ca, "isoformat") else None,
            })
        msgs.reverse()  # DESC 取最新 N 筆後翻成 舊→新
    except Exception as e:
        print(f"[group messages] list failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "success", "messages": msgs}


@app.post("/api/groups/{group_id}/messages")
async def send_group_message(group_id: str, payload: GroupMessagePayload, decoded: dict = Depends(verify_token)):
    """在群組聊天室發送一則訊息。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _require_group_member(group_id, uid)
    msg_type = (payload.type or "text").strip()
    if msg_type not in ("text", "image", "audio"):
        raise HTTPException(status_code=400, detail="不支援的訊息類型")
    text = (payload.text or "").strip()[:500]
    media_url = (payload.media_url or "").strip()

    if msg_type == "text":
        if not text:
            raise HTTPException(status_code=400, detail="訊息不能為空")
        media_url = ""
    else:
        # 只接受本專案 S3 上、這個群組資料夾裡的檔案（/api/uploads/presign 產生的），避免掛任意外部連結
        if not media_url.startswith(_storage_media_url(f"group-chat/{group_id}/")):
            raise HTTPException(status_code=400, detail="無效的媒體網址")

    me = _ensure_user_doc(decoded)
    doc = {
        "sender_uid": uid,
        "sender_nickname": me.get("nickname", ""),
        "sender_avatar": me.get("photoURL", ""),
        "text": text,
        "type": msg_type,
        "media_url": media_url,
        "created_at": firestore.SERVER_TIMESTAMP,
    }
    if msg_type == "audio":
        try:
            doc["duration_sec"] = max(0.0, min(float(payload.duration_sec or 0), 120.0))
        except (TypeError, ValueError):
            doc["duration_sec"] = 0.0
    ref = db.collection("groups").document(group_id).collection("messages").document()
    ref.set(doc)
    return {"status": "success", "id": ref.id}


@app.get("/api/groups/{group_id}/meetings")
async def list_group_meetings(group_id: str, limit: int = 20, decoded: dict = Depends(verify_token)):
    """列出屬於這個群組的聚會紀錄（新→舊），供群組頁「最近聚會」用。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    _require_group_member(group_id, uid)
    meetings = []
    try:
        docs = list(
            db.collection("meetings").where("group_id", "==", group_id).limit(100).stream()
        )
        meetings = [_serialize_meeting(d.to_dict() or {}, d.id) for d in docs]
        meetings.sort(key=lambda m: m.get("ended_at") or "", reverse=True)
        meetings = meetings[: min(max(limit, 1), 50)]
    except Exception as e:
        print(f"[group meetings] list failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "success", "meetings": meetings}


@app.patch("/api/groups/{group_id}")
async def update_group(group_id: str, payload: UpdateGroupPayload, decoded: dict = Depends(verify_token)):
    """更新群組名稱（建立者才可）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc = db.collection("groups").document(group_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if data.get("creator_uid") != uid:
        raise HTTPException(status_code=403, detail="只有建立者可以編輯群組")
    updates = {}
    if payload.name is not None:
        n = payload.name.strip()[:30]
        if n:
            updates["name"] = n
    if not updates:
        raise HTTPException(status_code=400, detail="沒有要更新的欄位")
    db.collection("groups").document(group_id).update(updates)
    return {"status": "success"}


@app.post("/api/groups/{group_id}/members")
async def add_group_member(group_id: str, payload: AddGroupMemberPayload, decoded: dict = Depends(verify_token)):
    """邀請成員加入群組"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid not in (data.get("member_uids") or []):
        raise HTTPException(status_code=403, detail="你不是這個群組的成員")

    target_uid = (payload.uid or "").strip()
    target_email = (payload.email or "").strip().lower()
    if not target_uid and not target_email:
        raise HTTPException(status_code=400, detail="請提供 uid 或 email")

    if not target_uid and target_email:
        q = db.collection("users").where("email", "==", target_email).limit(1).stream()
        found = next(iter(q), None)
        if not found:
            raise HTTPException(status_code=404, detail="找不到這個 email 的使用者")
        target_uid = found.id

    if target_uid in (data.get("member_uids") or []):
        raise HTTPException(status_code=400, detail="對方已在群組中")

    target_snap = db.collection("users").document(target_uid).get()
    if not target_snap.exists:
        raise HTTPException(status_code=404, detail="找不到這個使用者")
    friend_snap = db.collection("users").document(uid).collection("friends").document(target_uid).get()
    if not friend_snap.exists:
        raise HTTPException(status_code=403, detail="只能直接加入好友；其他人請分享群組邀請碼")

    doc_ref.update({"member_uids": firestore.ArrayUnion([target_uid])})
    return {"status": "success", "target_uid": target_uid}


@app.delete("/api/groups/{group_id}/members/{target_uid}")
async def remove_group_member(group_id: str, target_uid: str, decoded: dict = Depends(verify_token)):
    """移除群組成員（建立者可移除任人；成員可移除自己）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid != data.get("creator_uid") and uid != target_uid:
        raise HTTPException(status_code=403, detail="無權限移除此成員")
    if data.get("creator_uid") == target_uid:
        raise HTTPException(status_code=400, detail="不能移除建立者")
    updates = {
        "member_uids": firestore.ArrayRemove([target_uid]),
    }
    if data.get("pet_target_uid") == target_uid:
        updates["pet_target_uid"] = None
    doc_ref.update(updates)
    return {"status": "success"}

@app.patch("/api/groups/{group_id}/pet")
async def update_pet(group_id: str, payload: UpdatePetPayload, decoded: dict = Depends(verify_token)):
    """更新寵物設定（建立者/多數同意者才可）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid != data.get("creator_uid"):
        raise HTTPException(status_code=403, detail="只有群組建立者可以更改寵物設定")

    updates = {}
    if payload.pet_body_emoji is not None:
        if payload.pet_body_emoji not in PET_BODY_OPTIONS:
            raise HTTPException(status_code=400, detail=f"不合法的 emoji，可用：{' '.join(PET_BODY_OPTIONS)}")
        updates["pet_body_emoji"] = payload.pet_body_emoji
    if payload.pet_name is not None:
        updates["pet_name"] = payload.pet_name.strip()[:20]
    if payload.pet_target_uid is not None:
        if payload.pet_target_uid and payload.pet_target_uid not in (data.get("member_uids") or []):
            raise HTTPException(status_code=400, detail="寵物人必須是群組成員")
        updates["pet_target_uid"] = payload.pet_target_uid or None

    if not updates:
        raise HTTPException(status_code=400, detail="沒有要更新的欄位")

    doc_ref.update(updates)
    return {"status": "success"}


@app.get("/api/groups/{group_id}/pet")
async def get_pet(group_id: str, decoded: dict = Depends(verify_token)):
    """取得群組寵物當前狀態"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc = db.collection("groups").document(group_id).get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid not in (data.get("member_uids") or []):
        raise HTTPException(status_code=403, detail="你不是群組成員")

    pet_fields = _group_pet_public_payload(data, uid)

    # 取得寵物人的 profile（頭像）
    pet_uid = data.get("pet_target_uid")
    pet_person_profile = None
    if pet_uid:
        pet_snap = db.collection("users").document(pet_uid).get()
        if pet_snap.exists:
            pd = pet_snap.to_dict() or {}
            pet_person_profile = {
                "uid": pet_uid,
                "nickname": pd.get("nickname", ""),
                "photoURL": pd.get("photoURL", ""),
            }

    # 附上個人金幣餘額，前端照護抽取與扭蛋共用
    try:
        u_snap = db.collection("users").document(uid).get()
        user_coins = int((u_snap.to_dict() or {}).get("ranking_gacha_points") or 0) if u_snap.exists else 0
    except Exception:
        user_coins = 0

    return {
        "status": "success",
        "pet": pet_fields,
        "care_catalog": care_catalog(),
        "pet_person": pet_person_profile,
        "pet_body_options": PET_BODY_OPTIONS,
        "member_count": len(data.get("member_uids", [])),
        "user_coins": user_coins,
        "active_buff": _get_active_buff(data),
    }


@app.post("/api/groups/{group_id}/pet/adopt")
async def adopt_group_pet(group_id: str, payload: AdoptPetPayload, decoded: dict = Depends(verify_token)):
    """領養插畫角色或更換外觀；既有養成、冷卻與聚會紀錄保持不變。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    character = PET_CHARACTERS.get(payload.character_id)
    if not character:
        raise HTTPException(status_code=400, detail="目前沒有這個角色")
    ref = db.collection("groups").document(group_id)

    @firestore.transactional
    def adopt(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        data = snap.to_dict() or {}
        if uid not in (data.get("member_uids") or []) or uid != data.get("creator_uid"):
            raise HTTPException(status_code=403, detail="只有群組建立者可以領養或更換角色")
        updates = {
            "pet_character_id": payload.character_id,
            # Retain this avatar field for existing room/list clients.
            "pet_face_url": character["avatar"],
            "pet_portrait_url": None,
            "pet_body_emoji": character["body"],
            "pet_name": payload.name.strip() or data.get("pet_name") or character["name"],
        }
        if not data.get("pet_face_url"):
            updates.update({
                **GROUP_PET_STAT_DEFAULTS,
                "pet_last_updated": datetime.datetime.now(datetime.timezone.utc),
                "pet_face_updated_at": datetime.datetime.now(datetime.timezone.utc),
            })
        for key, value in {
            "pet_accumulated_score": 0, "pet_meetings_completed": 0,
            "pet_action_cooldowns": {}, "pet_rewarded_room_ids": [],
        }.items():
            if data.get(key) is None:
                updates[key] = value
        tx.update(ref, updates)
        return _group_pet_public_payload({**data, **updates}, uid)

    pet = adopt(db.transaction())
    return {"status": "success", "pet": pet}


@app.post("/api/groups/{group_id}/pet-face")
async def set_group_pet_face(
    group_id: str,
    file: UploadFile = File(...),
    target_uid: Optional[str] = Form(default=None),
    pet_name: Optional[str] = Form(default=None),
    pet_body_emoji: Optional[str] = Form(default=None),
    portrait: Optional[UploadFile] = File(default=None),
    decoded: dict = Depends(verify_token),
):
    """把已生成的寵物臉設為群組頭像（同時是寵物的臉）。只有群組建立者可設定。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    doc_ref = db.collection("groups").document(group_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = snap.to_dict() or {}
    if uid != data.get("creator_uid"):
        raise HTTPException(status_code=403, detail="只有群組建立者可以設定寵物臉")
    clean_name = (pet_name or data.get("pet_name") or "群組寵物").strip()[:20]
    if not clean_name:
        raise HTTPException(status_code=400, detail="請幫寵物取名字")
    clean_body = pet_body_emoji or data.get("pet_body_emoji") or "🐶"
    if clean_body not in PET_BODY_OPTIONS:
        if pet_body_emoji:
            raise HTTPException(status_code=400, detail="請選擇有效的寵物身體")
        clean_body = "🐶"  # 舊版未支援的 emoji 自動移轉為有實際素材的預設身體

    # 🔒 content_type 白名單（沿用照片那套，排除 SVG 等可執行內容）
    ALLOWED = {"image/jpeg", "image/png", "image/webp"}
    if not file.content_type or file.content_type not in ALLOWED:
        raise HTTPException(status_code=400, detail="只接受 JPEG / PNG / WebP 圖片")

    content = await file.read()
    if len(content) > PHOTO_MAX_BYTES:
        raise HTTPException(status_code=400, detail="檔案太大 (>10MB)")

    portrait_content = None
    if portrait is not None:
        if portrait.content_type != "image/png":
            raise HTTPException(status_code=400, detail="原照片臉部請使用透明 PNG")
        portrait_content = await portrait.read()
        if not portrait_content or len(portrait_content) > PHOTO_MAX_BYTES:
            raise HTTPException(status_code=400, detail="臉部圖片為空或超過 10MB")
        if not portrait_content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status_code=400, detail="臉部圖片不是有效 PNG")

    ext_by_ct = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
    ext = ext_by_ct[file.content_type]
    blob_name = f"group-pet-faces/{group_id}/{uuid.uuid4().hex}.{ext}"
    uploaded_paths = []
    metadata_saved = False

    try:
        bucket = _storage_bucket()
        blob = bucket.blob(blob_name)
        blob.upload_from_string(content, content_type=file.content_type)
        uploaded_paths.append(blob_name)
        public_url = _storage_media_url(blob_name)

        portrait_url, portrait_path = None, None
        if portrait_content is not None:
            portrait_path = f"group-pet-faces/{group_id}/{uuid.uuid4().hex}-portrait.png"
            portrait_blob = bucket.blob(portrait_path)
            portrait_blob.upload_from_string(portrait_content, content_type="image/png")
            uploaded_paths.append(portrait_path)
            portrait_url = _storage_media_url(portrait_path)

        face_updates = {
            "pet_character_id": None,
            "pet_face_url": public_url,
            "pet_face_path": blob_name,
            "pet_portrait_url": portrait_url,
            "pet_portrait_path": portrait_path,
            "pet_face_updated_at": firestore.SERVER_TIMESTAMP,
            "pet_face_target_uid": target_uid or None,
            "pet_name": clean_name,
            "pet_body_emoji": clean_body,
            # 設臉＝寵物誕生，補齊養成欄位並起算衰減 anchor（缺才補，不覆蓋既有進度）
            "pet_last_updated": firestore.SERVER_TIMESTAMP,
        }
        for _f, _default in GROUP_PET_STAT_DEFAULTS.items():
            if data.get(_f) is None:
                face_updates[_f] = _default
        for _f, _default in {
            "pet_level": 1,
            "pet_accumulated_score": 0,
            "pet_accessories": [],
            "pet_meetings_completed": 0,
            "pet_last_reward_xp": 0,
            "pet_action_cooldowns": {},
            "pet_rewarded_room_ids": [],
        }.items():
            if data.get(_f) is None:
                face_updates[_f] = _default
        doc_ref.update(face_updates)
        metadata_saved = True

        # 換圖成功後刪舊 blob（失敗不阻斷，避免殘留指向不存在檔案的 metadata）
        for old_path in (data.get("pet_face_path"), data.get("pet_portrait_path")):
            if not old_path or old_path in uploaded_paths:
                continue
            try:
                old_blob = bucket.blob(old_path)
                if old_blob.exists():
                    old_blob.delete()
            except Exception as e:
                print(f"Warning: failed to delete old pet face blob: {e}")

        return {"status": "success", "pet_face_url": public_url, "pet_portrait_url": portrait_url}
    except HTTPException:
        raise
    except Exception as e:
        if not metadata_saved:
            for uploaded_path in uploaded_paths:
                try:
                    bucket.blob(uploaded_path).delete()
                except Exception:
                    pass
        print(f"Error setting group pet face: {e}")
        raise HTTPException(status_code=500, detail=f"設定頭像失敗: {e}")


# ── 群組寵物養成模型 ──────────────────────────────────────────────────────────
# 三條數值（飽食/快樂/清潔）隨時間衰減，靠讀書時段與照顧動作補回。
# 關鍵：衰減 anchor（pet_last_updated）只在「有動作」時更新，GET 只讀出來顯示、
# GET 只計算顯示值、不回寫 timestamp，避免輪詢重設衰減 anchor。

class PetDrawPayload(BaseModel):
    kind: str = Field(pattern=r"^(food|toy)$")
    request_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


@app.post("/api/groups/{group_id}/pet/draw")
async def draw_group_pet_item(group_id: str, payload: PetDrawPayload, decoded: dict = Depends(verify_token)):
    """扣個人金幣（ranking_gacha_points）與入群組背包在同一 transaction；重送回傳原抽取結果。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    ref = db.collection('groups').document(group_id)
    user_ref = db.collection('users').document(uid)
    receipt_ref = ref.collection('pet_draw_receipts').document(f'{uid}_{payload.request_id}')

    @firestore.transactional
    def draw(tx):
        snap = ref.get(transaction=tx)
        if not snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        data = snap.to_dict() or {}
        if not _DEV_MODE and uid not in (data.get('member_uids') or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")
        receipt = receipt_ref.get(transaction=tx)
        if receipt.exists:
            saved = receipt.to_dict()
            if saved['kind'] != payload.kind:
                raise HTTPException(status_code=409, detail="這次操作編號已用於其他抽取")
            return {**saved['result'], 'pet_discovered_items': discovered_items(data), 'replayed': True}
        if not data.get('pet_face_url'):
            raise HTTPException(status_code=409, detail="先領養一位寵物，再幫牠準備物品")
        u_snap = user_ref.get(transaction=tx)
        u_data = (u_snap.to_dict() or {}) if u_snap.exists else {}
        current_points = int(u_data.get('ranking_gacha_points') or 0)
        cost = DRAW_PRICES[payload.kind]
        if current_points < cost:
            raise HTTPException(status_code=409, detail="金幣不足，一起完成聚會來累積金幣")
        item = draw_inventory_item(payload.kind)
        try:
            inventory, outcome = apply_inventory_only(data, item)
        except ValueError as error:
            raise HTTPException(status_code=409, detail="這項食物已經放滿背包，先使用一些再抽") from error
        new_points = current_points - cost + (outcome.get('refund') or 0)
        discoveries = sorted(set(discovered_items(data)) | {item['id']})
        result = {'status': 'success', 'care_item': item, **outcome, **inventory,
                  'pet_discovered_items': discoveries, 'points_remaining': new_points}
        tx.update(ref, {**inventory, 'pet_discovered_items': discoveries})
        tx.set(user_ref, {'ranking_gacha_points': new_points}, merge=True)
        tx.set(receipt_ref, {'kind': payload.kind, 'result': result, 'at': firestore.SERVER_TIMESTAMP})
        return result

    return draw(db.transaction())


# ── Gacha (扭蛋機) ──────────────────────────────────────────────────────────

class GachaDrawPayload(BaseModel):
    group_id: str = Field(min_length=1, max_length=128)
    count: int = Field(ge=1, le=3)
    request_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    # 單抽用哪種券：personal / group；不帶時先用個人券、再用群組券、都沒有才扣金幣
    ticket_source: Optional[Literal["personal", "group"]] = None


class GachaEquipPayload(BaseModel):
    slot: str = Field(min_length=1, max_length=32)
    item_id: Optional[str] = Field(default=None, max_length=64)


class GachaAddPointsPayload(BaseModel):
    amount: int = Field(ge=1, le=99999)


class UseGachaItemPayload(BaseModel):
    item_id: str = Field(min_length=1, max_length=64)


@app.get("/api/users/gacha/catalog")
async def get_gacha_catalog(
    group_id: Optional[str] = None,
    decoded: dict = Depends(verify_token),
):
    """回傳扭蛋目錄 + 使用者點數（可選帶入 group_id 附上衣櫥資訊）。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    catalog = _gacha_catalog()

    # 使用者點數
    try:
        u_snap = db.collection("users").document(uid).get()
        u_data = u_snap.to_dict() or {} if u_snap.exists else {}
        ranking_gacha_points = int(u_data.get("ranking_gacha_points") or 0)
        gacha_tickets = int(u_data.get("gacha_tickets") or 0)
    except Exception as e:
        print(f"[gacha catalog] user fetch error: {e}")
        ranking_gacha_points = 0
        gacha_tickets = 0

    result = {**catalog, "ranking_gacha_points": ranking_gacha_points, "points": ranking_gacha_points, "gacha_tickets": gacha_tickets}

    # 若有帶 group_id，附上群組衣櫥
    if group_id:
        try:
            g_snap = db.collection("groups").document(group_id).get()
            if g_snap.exists:
                g_data = g_snap.to_dict() or {}
                result["wardrobe"] = _wardrobe_items(g_data)
                result["pet_equipped"] = _equipped_items(g_data)
                result["group_gacha_tickets"] = int(g_data.get(GROUP_TICKETS_FIELD) or 0)
        except Exception as e:
            print(f"[gacha catalog] group fetch error: {e}")

    return result


@app.post("/api/users/gacha/draw")
async def gacha_draw(payload: GachaDrawPayload, decoded: dict = Depends(verify_token)):
    """單抽先用券，沒券再扣 30 金幣；三連抽扣 80 金幣；計入珍藏保底（每 40 抽必出）。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    if payload.count not in (1, 3):
        raise HTTPException(status_code=400, detail="count 只能是 1 或 3")

    group_ref   = db.collection("groups").document(payload.group_id)
    user_ref    = db.collection("users").document(uid)
    receipt_ref = user_ref.collection("draw_receipts").document(payload.request_id)

    @firestore.transactional
    def _do_draw(tx):
        receipt_snap = receipt_ref.get(transaction=tx)
        if receipt_snap.exists:
            saved = receipt_snap.to_dict() or {}
            return {**saved["result"], "replayed": True}

        g_snap = group_ref.get(transaction=tx)
        if not g_snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        g_data = g_snap.to_dict() or {}
        if not _DEV_MODE and uid not in (g_data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")

        u_snap = user_ref.get(transaction=tx)
        u_data = u_snap.to_dict() or {} if u_snap.exists else {}
        current_points = int(u_data.get("ranking_gacha_points") or 0)
        group_tickets  = int(g_data.get(GROUP_TICKETS_FIELD) or 0)
        ticket_source  = None

        if payload.count == 1:
            if group_tickets > 0:
                using_ticket        = True
                draw_cost           = 0
                group_tickets_after = group_tickets - 1
                ticket_source       = "group"
            else:
                using_ticket        = False
                draw_cost           = DRAW_COST_SINGLE
                if current_points < draw_cost:
                    raise HTTPException(
                        status_code=409,
                        detail=f"金幣不足（需要 {draw_cost} 枚，目前 {current_points} 枚）",
                    )
                group_tickets_after = group_tickets
        else:
            using_ticket        = False
            draw_cost           = DRAW_COST_TRIPLE
            if current_points < draw_cost:
                raise HTTPException(
                    status_code=409,
                    detail=f"金幣不足（需要 {draw_cost} 枚，目前 {current_points} 枚）",
                )
            group_tickets_after = group_tickets

        new_points = current_points - draw_cost
        pity        = int(g_data.get("pet_gacha_pity", 0) or 0)
        wardrobe    = _normalize_wardrobe(g_data.get("pet_wardrobe"))

        items_drawn: list[dict] = []
        outcomes: list[dict]    = []
        for _ in range(payload.count):
            pity += 1
            if pity >= PITY_HARD:
                item           = _draw_gacha_forced("treasure")
                pity           = 0
                pity_triggered = True
            else:
                item           = _draw_gacha_item()
                pity_triggered = False
                if item["rarity"] == "treasure":
                    pity = 0

            duplicate = item["id"] in wardrobe
            wardrobe[item["id"]] = wardrobe.get(item["id"], 0) + 1
            outcomes.append({"item": item, "duplicate": duplicate, "refund": 0,
                              "pity_triggered": pity_triggered})
            items_drawn.append(item)

        group_updates = {"pet_wardrobe": wardrobe, "pet_gacha_pity": pity,
                         GROUP_TICKETS_FIELD: group_tickets_after}
        tx.update(group_ref, group_updates)
        tx.set(user_ref, {"ranking_gacha_points": new_points}, merge=True)
        actor_name  = u_data.get("nickname") or uid
        group_name  = g_data.get("name", "群組")
        member_uids = g_data.get("member_uids") or []
        if using_ticket:
            draw_notice = f"【{group_name}】{actor_name} 使用了 1 張抽獎卷抽扭蛋 🎰，剩餘 {group_tickets_after} 張"
        elif payload.count == 1:
            item_name   = items_drawn[0].get("name", "道具")
            draw_notice = f"【{group_name}】{actor_name} 用金幣抽到了 {item_name} 🎰"
        else:
            names       = "、".join(i.get("name", "道具") for i in items_drawn)
            draw_notice = f"【{group_name}】{actor_name} 三連抽，獲得 {names} 🎰"
        _stage_group_system_message(tx, group_ref, draw_notice, kind="gacha_draw", actor_uid=uid)
        _stage_user_notifications(tx, member_uids, draw_notice,
                                  kind="gacha_draw", actor_uid=uid,
                                  group_id=payload.group_id, group_name=group_name)

        result = {
            "status": "success",
            "count": payload.count,
            "draws": outcomes,
            "item":  items_drawn[0] if payload.count == 1 else None,
            "items": items_drawn,
            "ranking_gacha_points_remaining": new_points,
            "points_remaining": new_points,
            "gacha_tickets": 0,
            "group_gacha_tickets": group_tickets_after,
            "ticket_source": ticket_source,
            "wardrobe_size": len(wardrobe),
            "refund_points": 0,
            "cost": draw_cost,
            "used_ticket": using_ticket,
            "pity": pity,
        }
        tx.set(receipt_ref, {
            "result": result,
            "group_id": payload.group_id,
            "count": payload.count,
            "at": firestore.SERVER_TIMESTAMP,
        })
        return result

    try:
        return _do_draw(db.transaction())
    except HTTPException:
        raise
    except Exception as e:
        print(f"[gacha draw] transaction failed: {e}")
        raise HTTPException(status_code=500, detail="扭蛋抽取失敗，請稍後再試")


@app.post("/api/groups/{group_id}/pet/equip")
async def equip_pet_item(
    group_id: str,
    payload: GachaEquipPayload,
    decoded: dict = Depends(verify_token),
):
    """替群組寵物穿戴（或脫下）扭蛋道具。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    group_ref = db.collection("groups").document(group_id)
    try:
        g_snap = group_ref.get()
        if not g_snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        g_data = g_snap.to_dict() or {}
        if uid not in (g_data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")

        item_id = payload.item_id or None
        if item_id:
            # 驗證道具存在且在衣櫥中
            from pet_gacha import GACHA_BY_ID
            if item_id not in GACHA_BY_ID:
                raise HTTPException(status_code=400, detail="找不到這個道具")
            wardrobe = _normalize_wardrobe(g_data.get("pet_wardrobe"))
            if item_id not in wardrobe:
                raise HTTPException(status_code=409, detail="這個道具不在衣櫥中，請先抽取")
            item = GACHA_BY_ID[item_id]
            # 判斷裝備欄位：服裝用 slot，裝飾用 "effect"
            equip_slot = item.get("slot") or "effect"
        else:
            equip_slot = payload.slot

        pet_equipped = dict(g_data.get("pet_equipped") or {})
        if item_id:
            pet_equipped[equip_slot] = item_id
        else:
            pet_equipped.pop(equip_slot, None)

        group_ref.update({"pet_equipped": pet_equipped})
        return {
            "status": "success",
            "pet_equipped": _equipped_items({**g_data, "pet_equipped": pet_equipped}),
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[pet equip] error: {e}")
        raise HTTPException(status_code=500, detail="裝備更新失敗")


@app.get("/api/groups/{group_id}/pet/wardrobe")
async def get_pet_wardrobe(group_id: str, decoded: dict = Depends(verify_token)):
    """取得群組寵物衣櫥清單與目前裝備。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    try:
        g_snap = db.collection("groups").document(group_id).get()
        if not g_snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        g_data = g_snap.to_dict() or {}
        if uid not in (g_data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")

        return {
            "status": "success",
            "wardrobe": _wardrobe_items(g_data),
            "pet_equipped": _equipped_items(g_data),
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[pet wardrobe] error: {e}")
        raise HTTPException(status_code=500, detail="取得衣櫥失敗")


@app.post("/api/users/gacha/add_points")
async def gacha_add_points(payload: GachaAddPointsPayload, decoded: dict = Depends(verify_token)):
    """（本機測試用）直接增加排行點數。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    try:
        user_ref = db.collection("users").document(uid)
        u_snap = user_ref.get()
        u_data = u_snap.to_dict() or {} if u_snap.exists else {}
        current = int(u_data.get("ranking_gacha_points") or 0)
        new_balance = current + payload.amount
        user_ref.set({"ranking_gacha_points": new_balance}, merge=True)
        return {"status": "success", "ranking_gacha_points": new_balance, "points": new_balance, "added": payload.amount}
    except Exception as e:
        print(f"[gacha add_points] error: {e}")
        raise HTTPException(status_code=500, detail="點數增加失敗")


class ExchangeDuplicatesPayload(BaseModel):
    group_id: str = Field(min_length=1, max_length=128)
    items: list[dict] = Field(default_factory=list)  # [{item_id: str, exchange_sets: int}] gacha wardrobe
    toy_items: list[dict] = Field(default_factory=list)  # [{item_id: str, exchange_sets: int}] toy inventory
    request_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


# 抽獎卷只有群組共用一種（兌換、聚會、升級都加在群組文件上），所有成員都能用
GROUP_TICKETS_FIELD = "group_gacha_tickets"


@app.get("/api/users/notifications")
async def get_user_notifications(decoded: dict = Depends(verify_token)):
    """回傳個人最新 30 筆通知，並把未讀通知標為已讀。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    col = db.collection("users").document(uid).collection("notifications")
    docs = list(col.order_by("created_at", direction=firestore.Query.DESCENDING).limit(30).stream())
    items = []
    batch = db.batch()
    has_unread = False
    for doc in docs:
        d = doc.to_dict() or {}
        items.append({
            "id": doc.id,
            "text": d.get("text", ""),
            "kind": d.get("kind", ""),
            "group_id": d.get("group_id", ""),
            "group_name": d.get("group_name", ""),
            "actor_uid": d.get("actor_uid", ""),
            "read": d.get("read", False),
            "created_at": d.get("created_at").isoformat() if d.get("created_at") else None,
        })
        if not d.get("read"):
            has_unread = True
            batch.update(doc.reference, {"read": True})
    if has_unread:
        batch.commit()
    return {"notifications": items}


def _stage_group_system_message(tx, group_ref, text: str, *, kind: str, actor_uid: str):
    """群組聊天室的系統通知（置中小字）。和觸發它的寫入放在同一個 transaction，成功才會出現。"""
    tx.set(group_ref.collection("messages").document(), {
        "sender_uid": "",
        "sender_nickname": "",
        "sender_avatar": "",
        "text": text[:500],
        "type": "system",
        "system_kind": kind,
        "actor_uid": actor_uid,
        "media_url": "",
        "created_at": firestore.SERVER_TIMESTAMP,
    })


def _stage_user_notifications(tx, member_uids: list, text: str, *, kind: str,
                               actor_uid: str, group_id: str, group_name: str):
    """對群組所有成員（排除操作者）寫一則個人通知到 users/{uid}/notifications/。"""
    for m_uid in member_uids:
        if m_uid == actor_uid or _is_guest_user_id(m_uid):
            continue
        tx.set(db.collection("users").document(m_uid).collection("notifications").document(), {
            "text": text[:500],
            "kind": kind,
            "group_id": group_id,
            "group_name": group_name,
            "actor_uid": actor_uid,
            "read": False,
            "created_at": firestore.SERVER_TIMESTAMP,
        })


@app.post("/api/users/gacha/exchange-duplicates")
async def gacha_exchange_duplicates(payload: ExchangeDuplicatesPayload, decoded: dict = Depends(verify_token)):
    """兌換群組背包的重複道具為群組抽獎卷（每 3 件換 1 張）。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    group_ref   = db.collection("groups").document(payload.group_id)
    user_ref    = db.collection("users").document(uid)
    receipt_ref = user_ref.collection("exchange_receipts").document(payload.request_id)

    @firestore.transactional
    def _do_exchange(tx):
        receipt_snap = receipt_ref.get(transaction=tx)
        if receipt_snap.exists:
            return {**receipt_snap.to_dict()["result"], "replayed": True}

        g_snap = group_ref.get(transaction=tx)
        if not g_snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        g_data = g_snap.to_dict() or {}
        if not _DEV_MODE and uid not in (g_data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")

        u_snap = user_ref.get(transaction=tx)
        u_data = u_snap.to_dict() or {} if u_snap.exists else {}

        wardrobe = _normalize_wardrobe(g_data.get("pet_wardrobe"))
        toys = _normalize_toy_inventory(g_data.get("pet_owned_toys"))
        try:
            new_wardrobe, gacha_tickets = _exchange_duplicates(wardrobe, payload.items) if payload.items else (wardrobe, 0)
            new_toys, toy_tickets = _exchange_toy_duplicates(toys, payload.toy_items) if payload.toy_items else (toys, 0)
        except ValueError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        total_tickets = gacha_tickets + toy_tickets

        if total_tickets == 0:
            raise HTTPException(status_code=400, detail="沒有可兌換的道具")

        new_group_tickets = int(g_data.get(GROUP_TICKETS_FIELD) or 0) + total_tickets

        group_updates: dict = {GROUP_TICKETS_FIELD: new_group_tickets}
        if payload.items:
            group_updates["pet_wardrobe"] = new_wardrobe
        if payload.toy_items:
            group_updates["pet_owned_toys"] = new_toys
        tx.update(group_ref, group_updates)

        actor_name  = u_data.get("nickname") or uid
        group_name  = g_data.get("name", "群組")
        member_uids = g_data.get("member_uids") or []
        notice = (
            f"【{group_name}】{actor_name} 兌換了 {total_tickets} 張抽獎卷 🎟，"
            f"群組現有 {new_group_tickets} 張"
        )
        _stage_group_system_message(tx, group_ref, notice, kind="exchange_duplicates", actor_uid=uid)
        _stage_user_notifications(tx, member_uids, notice,
                                  kind="exchange_duplicates", actor_uid=uid,
                                  group_id=payload.group_id, group_name=group_name)

        from pet_gacha import GACHA_BY_ID
        result = {
            "status": "success",
            "tickets_earned": total_tickets,
            "gacha_tickets": 0,
            "group_gacha_tickets": new_group_tickets,
            "wardrobe": [
                {**_gacha_public_item(GACHA_BY_ID[iid]), "count": cnt}
                for iid, cnt in new_wardrobe.items()
                if iid in GACHA_BY_ID
            ],
            "toy_inventory": {iid: cnt for iid, cnt in new_toys.items()},
        }
        tx.set(receipt_ref, {
            "result": result,
            "group_id": payload.group_id,
            "at": firestore.SERVER_TIMESTAMP,
        })
        return result

    try:
        return _do_exchange(db.transaction())
    except HTTPException:
        raise
    except Exception as e:
        print(f"[exchange_duplicates] error: {e}")
        raise HTTPException(status_code=500, detail="兌換失敗，請稍後再試")


@app.post("/api/groups/{group_id}/pet/use_gacha_item")
async def use_gacha_item(group_id: str, payload: UseGachaItemPayload, decoded: dict = Depends(verify_token)):
    """啟動扭蛋道具 buff（一次性、限時消耗）。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    from pet_gacha import GACHA_BY_ID, public_item as _gacha_public_item_local

    item_def = GACHA_BY_ID.get(payload.item_id)
    if not item_def:
        raise HTTPException(status_code=400, detail="找不到這個道具")
    buff_def = item_def.get("buff")
    if not buff_def:
        raise HTTPException(status_code=400, detail="這個道具沒有 buff 效果")

    group_ref = db.collection("groups").document(group_id)
    try:
        snap = group_ref.get()
        if not snap.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        data = snap.to_dict() or {}
        if not _DEV_MODE and uid not in (data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")

        wardrobe: dict = _normalize_wardrobe(data.get("pet_wardrobe"))
        if payload.item_id not in wardrobe:
            raise HTTPException(status_code=409, detail="衣櫥裡沒有這個道具")

        # Deduct one copy; remove key entirely if count reaches zero
        wardrobe[payload.item_id] -= 1
        if wardrobe[payload.item_id] <= 0:
            del wardrobe[payload.item_id]
        expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=buff_def["buff_duration_hours"])
        active_buff = {
            "item_id": payload.item_id,
            "item_name": item_def["name"],
            "buff_type": buff_def["buff_type"],
            "buff_value": buff_def["buff_value"],
            "buff_duration_hours": buff_def["buff_duration_hours"],
            "buff_expires_at": expires_at,
        }

        # 組通知訊息
        actor_snap = db.collection("users").document(uid).get()
        actor_name = (actor_snap.to_dict() or {}).get("nickname") or uid if actor_snap.exists else uid
        group_name = data.get("name", "群組")
        member_uids = data.get("member_uids") or []
        old_buff = data.get("pet_active_buff")
        if old_buff and old_buff.get("item_id") != payload.item_id:
            notice = (
                f"【{group_name}】{actor_name} 啟用了「{item_def['name']}」✨"
                f"，取代了原有的「{old_buff.get('item_name', '道具')}」效果"
            )
        else:
            notice = f"【{group_name}】{actor_name} 啟用了「{item_def['name']}」✨，效果持續 {buff_def['buff_duration_hours']} 小時"

        @firestore.transactional
        def _do_use(tx):
            tx.update(group_ref, {"pet_wardrobe": wardrobe, "pet_active_buff": active_buff})
            _stage_group_system_message(tx, group_ref, notice, kind="gacha_item_used", actor_uid=uid)
            _stage_user_notifications(tx, member_uids, notice,
                                      kind="gacha_item_used", actor_uid=uid,
                                      group_id=group_id, group_name=group_name)

        _do_use(db.transaction())
        wardrobe_list = _wardrobe_items({"pet_wardrobe": wardrobe})
        return {
            "status": "success",
            "active_buff": active_buff,
            "wardrobe": wardrobe_list,
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[use_gacha_item] error: {e}")
        raise HTTPException(status_code=500, detail="啟動道具失敗")


class GroupPetActionPayload(BaseModel):
    item_id: Optional[str] = Field(default=None, max_length=40)
    action: str  # "feed" | "play" | "wipe"
    request_id: Optional[str] = Field(default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


def _group_pet_cooldowns(data: dict, uid: str) -> dict:
    user_cooldowns = (data.get("pet_action_cooldowns") or {}).get(uid) or {}
    return {
        action: _cooldown_remaining_seconds(user_cooldowns.get(action))
        for action in ("feed", "play", "wipe")
    }


def _group_pet_public_payload(data: dict, uid: str) -> dict:
    """只回傳前端需要的寵物欄位，避免洩漏內部冷卻與冪等紀錄。"""
    if not data.get("pet_face_url"):
        return {}
    payload = {
        "pet_face_url": data.get("pet_face_url", ""),
        "pet_portrait_url": data.get("pet_portrait_url"),
        "pet_name": data.get("pet_name", ""),
        "pet_character_id": data.get("pet_character_id"),
        "pet_body_emoji": data.get("pet_body_emoji"),
        "pet_target_uid": data.get("pet_target_uid"),
        "pet_mini_profile": _mini_pet_profile(data),
        "pet_cooldowns": _group_pet_cooldowns(data, uid),
        "pet_discovered_items": discovered_items(data),
        "pet_last_reward_coins": max(0, int(data.get("pet_last_reward_coins", 0) or 0)),
        "pet_last_care": item_by_id(data.get("pet_last_care_id")),
        "pet_last_toy": item_by_id(data.get("pet_last_toy_id")),
    }
    payload.update(_group_pet_display(data))
    payload.update(economy_payload(data))
    return payload


@app.post("/api/groups/{group_id}/pet/action")
async def group_pet_action(group_id: str, payload: GroupPetActionPayload, decoded: dict = Depends(verify_token)):
    """群組成員對共同寵物執行互動（餵食、玩耍、清潔）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    action = payload.action
    if action not in ("feed", "play", "wipe"):
        raise HTTPException(status_code=400, detail=f"未知動作：{action}")
    doc_ref = db.collection("groups").document(group_id)
    user_ref = db.collection("users").document(uid)
    transaction = db.transaction()

    @firestore.transactional
    def apply_action(tx):
        doc = doc_ref.get(transaction=tx)
        if not doc.exists:
            raise HTTPException(status_code=404, detail="找不到群組")
        data = doc.to_dict() or {}
        if not _DEV_MODE and uid not in (data.get("member_uids") or []):
            raise HTTPException(status_code=403, detail="你不是群組成員")
        u_snap = user_ref.get(transaction=tx)
        u_data = u_snap.to_dict() or {} if u_snap.exists else {}
        if not data.get("pet_face_url"):
            raise HTTPException(status_code=400, detail="群組還沒有設定寵物臉")
        receipts = dict(data.get("pet_action_receipts") or {})
        user_receipts = list(receipts.get(uid) or [])
        if payload.request_id:
            for receipt in user_receipts:
                if receipt.get("request_id") != payload.request_id:
                    continue
                if receipt.get("action") != action or receipt.get("item_id") != payload.item_id:
                    raise HTTPException(status_code=409, detail="這次操作編號已用於其他動作")
                return {
                    **receipt["result"], **_group_pet_display(data),
                    "pet_cooldowns": _group_pet_cooldowns(data, uid), "replayed": True,
                    "pet_discovered_items": discovered_items(data),
                    "pet_last_care": item_by_id(data.get("pet_last_care_id")),
                    "pet_last_toy": item_by_id(data.get("pet_last_toy_id")),
                    **economy_payload(data),
                }
        if _group_pet_meeting_state(data).get("pet_is_caged"):
            raise HTTPException(
                status_code=423,
                detail={"message": "寵物正在等待救援，完成一場群組聚會才能解鎖互動"},
            )

        # 在 transaction 內從最新版本計算，避免多人同時操作互相覆蓋。
        cooldowns = data.get("pet_action_cooldowns") or {}
        user_cooldowns = dict(cooldowns.get(uid) or {})
        remaining = _cooldown_remaining_seconds(user_cooldowns.get(action))
        if remaining:
            raise HTTPException(
                status_code=429,
                detail={"message": "這個互動還在冷卻中", "cooldown_remaining_seconds": remaining},
            )

        # 基本款每人每天限用 1 次（台灣時間 00:00 重置）
        effective_item_id = payload.item_id or (BASE_FOOD if action == "feed" else BASE_TOY if action == "play" else None)
        if effective_item_id in (BASE_FOOD, BASE_TOY) and action in ("feed", "play"):
            tw_today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d")
            daily_use = data.get("pet_base_item_daily_use") or {}
            if (daily_use.get(effective_item_id) or {}).get(uid) == tw_today:
                raise HTTPException(status_code=429, detail="今天已經用過了，明天再來吧")

        # 在 transaction 內從最新版本計算，避免多人同時操作互相覆蓋。
        stats = _group_pet_current_stats(data)
        if action == "feed" and stats["pet_energy"] >= 95:
            raise HTTPException(status_code=409, detail="寵物現在已經很飽了")
        if action == "play" and stats["pet_energy"] < 12:
            raise HTTPException(status_code=409, detail="寵物太餓了，先餵食再玩")
        if action == "play" and stats["pet_happiness"] >= 95:
            raise HTTPException(status_code=409, detail="寵物現在已經玩得很開心了")
        if action == "wipe" and stats["pet_cleanliness"] >= 95:
            raise HTTPException(status_code=409, detail="寵物現在很乾淨，不需要再清潔")

        try:
            care_item, economy = use_inventory_item(data, action, payload.item_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail="背包裡沒有這個物品，請重新選擇") from error
        active_buff = _get_active_buff(data)
        next_stats = apply_item_effects(stats, care_item) if care_item else _apply_group_pet_action(stats, action, active_buff)
        energy = next_stats["pet_energy"]
        happiness = next_stats["pet_happiness"]
        cleanliness = next_stats["pet_cleanliness"]

        new_status = _group_pet_status(energy, happiness, cleanliness)
        updates = {
            **economy,
            "pet_energy": energy,
            "pet_happiness": happiness,
            "pet_cleanliness": cleanliness,
            "pet_status": new_status,
            "pet_last_updated": firestore.SERVER_TIMESTAMP,
        }
        if care_item:
            updates["pet_discovered_items"] = sorted(set(discovered_items(data)) | {care_item["id"]})
            updates["pet_last_care_id"] = care_item["id"]
            if action == "play":
                updates["pet_last_toy_id"] = care_item["id"]
        user_cooldowns[action] = firestore.SERVER_TIMESTAMP
        cooldowns[uid] = user_cooldowns
        updates["pet_action_cooldowns"] = cooldowns
        if action == "feed":
            updates["pet_last_fed_at"] = firestore.SERVER_TIMESTAMP
        # Record daily use for base items
        if effective_item_id in (BASE_FOOD, BASE_TOY) and action in ("feed", "play"):
            daily_use = dict(data.get("pet_base_item_daily_use") or {})
            item_daily = dict(daily_use.get(effective_item_id) or {})
            item_daily[uid] = tw_today
            # Prune stale entries (keep only today's)
            daily_use[effective_item_id] = {u: d for u, d in item_daily.items() if d == tw_today}
            updates["pet_base_item_daily_use"] = daily_use
        changes = {
            key: round(next_stats[key] - stats[key])
            for key in ("pet_energy", "pet_happiness", "pet_cleanliness")
            if round(next_stats[key] - stats[key]) != 0
        }
        response_cooldowns = {
            key: _cooldown_remaining_seconds(user_cooldowns.get(key))
            for key in ("feed", "play", "wipe")
        }
        response_cooldowns[action] = GROUP_PET_ACTION_COOLDOWN_SECONDS
        result = {
            "status": "success", "action": action,
            "pet_energy": round(energy), "pet_happiness": round(happiness),
            "pet_cleanliness": round(cleanliness), "pet_status": new_status,
            "pet_hp": _group_pet_hp(data), "changes": changes,
            "pet_cooldowns": response_cooldowns,
            "care_item": care_item,
            **economy,
            "pet_discovered_items": discovered_items({**data, **updates}),
            "pet_last_care": item_by_id(updates.get("pet_last_care_id", data.get("pet_last_care_id"))),
            "pet_last_toy": item_by_id(updates.get("pet_last_toy_id", data.get("pet_last_toy_id"))),
        }
        if payload.request_id:
            receipts[uid] = (user_receipts + [{
                "request_id": payload.request_id, "action": action, "item_id": payload.item_id, "result": result,
            }])[-8:]
            updates["pet_action_receipts"] = receipts

        if action in ("feed", "play") and care_item:
            actor_name  = u_data.get("nickname") or uid
            group_name  = data.get("name", "群組")
            pet_name    = data.get("pet_name", "寵物")
            item_name   = care_item.get("name", "")
            member_uids = data.get("member_uids") or []
            if action == "feed":
                notice = f"【{group_name}】{actor_name} 餵了 {pet_name} {item_name} 🍖"
            else:
                notice = f"【{group_name}】{actor_name} 陪 {pet_name} 玩了 {item_name} 🎾"
            _stage_group_system_message(tx, doc_ref, notice, kind="pet_care", actor_uid=uid)
            _stage_user_notifications(tx, member_uids, notice,
                                      kind="pet_care", actor_uid=uid,
                                      group_id=group_id, group_name=group_name)

        tx.update(doc_ref, updates)
        return result

    try:
        result = apply_action(transaction)
    except HTTPException:
        raise
    except Exception as e:
        print(f"[group_pet_action] transaction failed: {e}")
        raise HTTPException(status_code=500, detail="寵物狀態更新失敗")

    return result


@app.get("/api/group-pets")
async def get_group_pets(decoded: dict = Depends(verify_token)):
    """取得目前使用者所屬群組的所有寵物。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    try:
        pets = []

        docs = list(db.collection("groups").where("member_uids", "array_contains", uid).stream())
        for doc in docs:
            data = doc.to_dict() or {}
            pet_fields = _group_pet_public_payload(data, uid)
            pets.append({
                "group_id":   doc.id,
                "group_name": data.get("name", ""),
                "is_creator": uid == data.get("creator_uid"),
                "kind":       "group",
                "pet":        pet_fields,
            })

        return {"status": "success", "pets": pets}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/groups/{group_id}/pet")
async def delete_group_pet(group_id: str, decoded: dict = Depends(verify_token)):
    """重置群組寵物（只有建立者可操作）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if uid not in (data.get("member_uids") or []):
        raise HTTPException(status_code=403, detail="你不是群組成員")
    if uid != data.get("creator_uid"):
        raise HTTPException(status_code=403, detail="只有群組建立者可以刪除寵物")
    pet_fields = [k for k in data if k.startswith("pet_")]
    clear = {f: firestore.DELETE_FIELD for f in pet_fields}
    try:
        doc_ref.update(clear)
        for old_path in (data.get("pet_face_path"), data.get("pet_portrait_path")):
            if not old_path:
                continue
            try:
                _storage_bucket().blob(old_path).delete()
            except Exception:
                pass
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"status": "success"}


class JoinByInvitePayload(BaseModel):
    code: str


@app.get("/api/group_invite/{code}")
async def get_group_by_invite_code(code: str, decoded: dict = Depends(verify_token)):
    """透過邀請碼預覽群組資訊（加入前確認用，成員也可呼叫）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    clean_code = code.upper().strip()
    try:
        docs = list(db.collection("groups").where("invite_code", "==", clean_code).limit(1).stream())
        if not docs:
            raise HTTPException(status_code=404, detail="找不到對應的邀請碼")
        data = docs[0].to_dict() or {}
        group_id = docs[0].id
        already_member = uid in (data.get("member_uids") or [])
        return {
            "status": "success",
            "group_id": group_id,
            "name": data.get("name", ""),
            "member_count": len(data.get("member_uids", [])),
            "already_member": already_member,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/group_invite/join")
async def join_group_by_invite(payload: JoinByInvitePayload, decoded: dict = Depends(verify_token)):
    """透過邀請碼加入群組"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    clean_code = (payload.code or "").upper().strip()
    if not clean_code:
        raise HTTPException(status_code=400, detail="邀請碼不能為空")
    try:
        docs = list(db.collection("groups").where("invite_code", "==", clean_code).limit(1).stream())
        if not docs:
            raise HTTPException(status_code=404, detail="找不到對應的邀請碼，請確認後再試")
        doc = docs[0]
        data = doc.to_dict() or {}
        group_id = doc.id
        if uid in (data.get("member_uids") or []):
            return {"status": "success", "group_id": group_id, "already_member": True}
        doc.reference.update({"member_uids": firestore.ArrayUnion([uid])})
        _ensure_user_doc(decoded)
        return {"status": "success", "group_id": group_id, "already_member": False}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/groups/{group_id}/invite_code/refresh")
async def refresh_invite_code(group_id: str, decoded: dict = Depends(verify_token)):
    """重新產生邀請碼（只有建立者可以操作）"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    doc_ref = db.collection("groups").document(group_id)
    doc = doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="找不到群組")
    data = doc.to_dict() or {}
    if data.get("creator_uid") != uid:
        raise HTTPException(status_code=403, detail="只有建立者可以重新產生邀請碼")
    new_code = _generate_invite_code()
    doc_ref.update({"invite_code": new_code})
    return {"status": "success", "invite_code": new_code}


@app.get("/api/context_defaults")
async def get_context_defaults():
    """回傳所有情境的預設參數（前端情境選擇器用）"""
    return {
        "status": "success",
        "contexts": CONTEXT_DEFAULTS,
        "difficulty_params": DIFFICULTY_PARAMS,
    }



# ===== 房間與 WebSocket 管理 =====
rooms: Dict[str, Dict] = {}


class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}

    async def connect(self, user_id: str, websocket: WebSocket):
        await websocket.accept()
        self.active_connections[user_id] = websocket

    def disconnect(self, user_id: str):
        if user_id in self.active_connections:
            del self.active_connections[user_id]

    async def broadcast_to_room(self, room_id: str, message: dict):
        if room_id not in rooms:
            return
        # 已離開聚會的人不再收房間廣播（他的舊連線可能還沒關）
        members = _att.present_uids(rooms[room_id])
        if message.get("type") == "ROOM_UPDATE":
            # 附上伺服器現在的時間：前端用它把房間裡的時間點（休息、限時開放的結束時間）換算成手機時間，
            # 手機時鐘不準也不會判斷錯
            message = {**message, "server_now_ms": _now_ms()}
        try:
            enc_msg = json.dumps(message, default=str)  # default=str: datetime 等型別轉字串而非報錯
        except Exception as e:
            print(f"Broadcast serialization error for room {room_id}: {e}")
            return
        for user_id in members:
            ws = self.active_connections.get(user_id)
            if ws:
                try:
                    await ws.send_text(enc_msg)
                except Exception as e:
                    print(f"Failed to send to {user_id}: {e}")


manager = ConnectionManager()


class CreateRoomRequest(BaseModel):
    frontend_url: Optional[str] = None
    context: Optional[str] = "general"
    difficulty: Optional[str] = None        # None → 從 context 預設值取
    expected_duration_min: Optional[int] = None
    group_id: Optional[str] = None
    host_nickname: Optional[str] = None


class EndRoomRequest(BaseModel):
    reason: Optional[str] = "host_ended"
    duration_minutes: Optional[int] = 0


class LeftAppRequest(BaseModel):
    left_at_ms: Optional[int] = 0   # 跑出 App 的時間（iOS App 在背景確認不是關螢幕後才送；舊版用）
    away_ms: Optional[int] = None   # 跑出去多久了：用這個換算，不依賴手機時鐘


class LeaveRoomRequest(BaseModel):
    from_timeout: Optional[bool] = False   # 從「暫離超時」通知按的提前離開
    successor_uid: Optional[str] = None    # 開會：主持人先離開時指定的接手人


ROOM_SWEEP_INTERVAL_SEC = 20
_room_sweeper_task: Optional[asyncio.Task] = None


def _now_ms() -> int:
    # 房間內所有時間戳（started_at、exempt_window_until_ms、phone_open…）都用這個，才能互相比較。
    # 一定要是真正的 Unix 毫秒：以前用 utcnow().timestamp()，在非 UTC 時區的機器（例：台灣的本機開發）
    # 會少 8 小時，前端拿來跟手機時鐘比（休息、限時開放）就會判斷成早就結束了。
    return int(time.time() * 1000)


def _room_window_sec(room_data: dict) -> int:
    return _intent_window_sec(room_data.get("difficulty", "M"), room_data.get("context", "general"))


def _load_room(room_id: str) -> Optional[dict]:
    """取房間的記憶體狀態；不在記憶體（服務重啟過）就從 Firestore 還原。"""
    if room_id in rooms:
        return rooms[room_id]
    try:
        snap = db.collection("rooms").document(room_id).get()
    except Exception as e:
        print(f"Error reading room from Firestore: {e}")
        return None
    if not snap.exists:
        return None
    room_dict = snap.to_dict() or {}
    room_dict.pop("created_at", None)   # sentinel / datetime 無法 JSON 序列化
    room_dict.setdefault("members", {})
    rooms[room_id] = room_dict
    return room_dict


def _persist_participant(room_id: str, uid: str, extra: Optional[dict] = None) -> None:
    """把某成員的即時狀態與累計資料寫回 Firestore（離開／加回／交棒時用）。"""
    room_data = rooms.get(room_id) or {}
    update = dict(extra or {})
    if uid in (room_data.get("members") or {}):
        update[f"members.{uid}"] = room_data["members"][uid]
    if uid in (room_data.get("all_participants") or {}):
        update[f"all_participants.{uid}"] = room_data["all_participants"][uid]
    if not update:
        return
    try:
        db.collection("rooms").document(room_id).update(update)
    except Exception as e:
        print(f"Error persisting participant {uid} in room {room_id}: {e}")


def _personal_result(room_data: dict, uid: str) -> dict:
    """離開當下的個人結算：分數算到離開為止（在場分鐘 + 累計分心）。"""
    ap = _att.settle_participant(room_data, uid)
    context = room_data.get("context", "general")
    difficulty = room_data.get("difficulty", "M")
    minutes = int(ap.get("attended_minutes", 0) or 0)
    deviations = int(ap.get("deviations", 0) or 0)
    score = _compute_meeting_score(
        minutes, deviations, is_host=(uid == room_data.get("host_uid")),
        difficulty=difficulty, context=context, metrics=ap.get("quality_metrics"),
    )
    return {
        "duration_minutes": minutes,
        "deviations": deviations,
        "score": score,
        "perf_points": _compute_perf_points(score, difficulty, context),
        "rejoins_left": _att.rejoins_left(room_data, uid),
    }


def _write_personal_mirror(room_id: str, room_data: dict, uid: str, result: dict, reason: str) -> None:
    """離開時先存一份個人紀錄（人不一定會回來）；聚會結束結算時會被最終結果覆蓋。"""
    if _is_guest_user_id(uid):
        return
    mirror = {
        "owner_uid": uid,
        "room_id": room_id,
        "is_host": (uid == room_data.get("host_uid")),
        "mode": room_data.get("mode", ""),
        "ended_at": firestore.SERVER_TIMESTAMP,
        "duration_minutes": result["duration_minutes"],
        "attended_minutes": result["duration_minutes"],
        "deviations": result["deviations"],
        "total_room_deviations": int(room_data.get("deviations", 0) or 0),
        "score": result["score"],
        "perf_points": result["perf_points"],
        "end_reason": reason,
        "left_early": True,
    }
    try:
        db.collection("users").document(uid).collection("meetings").document(room_id).set(mirror, merge=True)
    except Exception as mm_err:
        print(f"[leave] mirror write failed for {uid}: {mm_err}")


def _present_count(room_data: dict) -> int:
    return len(_att.present_uids(room_data))


async def _finish_qa_if_complete(room_id: str) -> None:
    """在場成員都答完 → 統計票數並廣播結果，自動回到 ACTIVE 模式。"""
    room_data = rooms[room_id]
    qa_state = room_data.get("qa_state") or {}
    if room_data.get("mode") != "QA_GAME" or not qa_state.get("current_question"):
        return
    answers = qa_state.get("answers") or {}
    present = _att.present_uids(room_data)
    if not present or not all(uid in answers for uid in present):
        return

    print(f"[QA] room={room_id} ALL ANSWERED → broadcasting QA_FINISHED")
    # 統計每個選項票數
    results = {}
    for ans in answers.values():
        results[ans] = results.get(ans, 0) + 1

    # 如果這題有正解，回傳正解 + 答對人數
    has_answer = bool(qa_state.get("has_answer"))
    correct_index = qa_state.get("correct_index")
    correct_option = None
    correct_count = None
    if has_answer and correct_index is not None:
        opts_prev = qa_state.get("current_options") or []
        if 0 <= correct_index < len(opts_prev):
            correct_option = opts_prev[correct_index]
            correct_count = sum(1 for a in answers.values() if a == correct_option)

    # 模式回到 ACTIVE (定錨)，清空題目
    room_data["mode"] = "ACTIVE"
    room_data["qa_state"] = {"current_question": None, "answers": {}}

    try:
        db.collection("rooms").document(room_id).update({
            "mode": "ACTIVE",
            "qa_state.current_question": None,
            "qa_state.answers": {}
        })
    except Exception as e:
        print(f"Error resetting QA state in Firestore: {e}")

    finished_msg = {
        "type": "QA_FINISHED",
        "results": results,
        "has_answer": has_answer,
    }
    if has_answer and correct_option is not None:
        finished_msg["correct_option"] = correct_option
        finished_msg["correct_count"] = correct_count
    await manager.broadcast_to_room(room_id, finished_msg)


async def _set_acting_host(room_id: str, new_uid: str, reason: str) -> None:
    """換主持人（建立者 host_uid 不變）並通知全員。"""
    room_data = rooms[room_id]
    room_data["acting_host_uid"] = new_uid
    try:
        db.collection("rooms").document(room_id).update({"acting_host_uid": new_uid})
    except Exception as e:
        print(f"Error updating acting host in Firestore: {e}")
    print(f"[HOST] room={room_id} acting host -> {new_uid} ({reason})")
    await manager.broadcast_to_room(room_id, {
        "type": "HOST_CHANGED",
        "host_uid": new_uid,
        "nickname": (room_data["members"].get(new_uid) or {}).get("nickname", ""),
        "reason": reason,
    })
    await manager.broadcast_to_room(room_id, {"type": "ROOM_UPDATE", "room_state": room_data})


async def _record_deviations(room_id: str, uid: str, count: int, now_ms: int) -> None:
    """後端自己補記分心（例：主持人開放結束時人還在 App 外，回來才補算），寫法同 LOG_DEVIATION。"""
    room_data = rooms.get(room_id)
    if not room_data or count <= 0 or uid not in (room_data.get("members") or {}):
        return
    user_deviations, _ = _att.record_deviation(room_data, uid, count, now_ms)
    try:
        db.collection("rooms").document(room_id).update({
            "deviations": firestore.Increment(count),
            f"members.{uid}.deviations": firestore.Increment(count),
            f"all_participants.{uid}.deviations": firestore.Increment(count),
        })
    except Exception as e:
        print(f"Error logging deviation in Firestore: {e}")
    await manager.broadcast_to_room(room_id, {
        "type": "DEVIATION_RECORDED",
        "user_id": uid,
        "user_deviations": user_deviations,
        "total_deviations": room_data["deviations"],
    })


async def _leave_room(room_id: str, uid: str, at_ms: int, reason: str,
                      successor_uid: Optional[str] = None) -> Optional[dict]:
    """成員離開進行中的聚會（其他人繼續）。回傳個人結算；不符合離開條件回 None。

    主持人離開時交棒：有指定接手人（開會）就給他，否則自動給目前連續專注最久的人；
    已經沒有其他在場成員就直接結束整場。上課老師不能先離開，在呼叫端（leave_room_http）擋。
    """
    room_data = rooms.get(room_id)
    if not room_data:
        return None
    was_host = _att.acting_host(room_data) == uid
    if not _att.leave(room_data, uid, at_ms, reason, _room_window_sec(room_data)):
        return None

    result = _personal_result(room_data, uid)
    nickname = (room_data["members"].get(uid) or {}).get("nickname", "")
    _write_personal_mirror(room_id, room_data, uid, result, reason)
    _persist_participant(room_id, uid)
    print(f"[LEAVE] room={room_id} user={uid} reason={reason} minutes={result['duration_minutes']}")

    if not _att.present_uids(room_data):
        await _finalize_room(room_id, "all_left")
        result["session_ended"] = True
        return result

    await manager.broadcast_to_room(room_id, {
        "type": "MEMBER_LEFT", "user_id": uid, "nickname": nickname, "reason": reason,
    })
    new_host = None
    if was_host:
        new_host = successor_uid if successor_uid in _att.present_uids(room_data) else \
            _att.pick_successor(room_data, uid, at_ms)
    if new_host:
        await _set_acting_host(room_id, new_host, "host_left")
    else:
        await manager.broadcast_to_room(room_id, {"type": "ROOM_UPDATE", "room_state": room_data})
    await _finish_qa_if_complete(room_id)   # 離開的人不用再等他作答
    return result


def _apply_group_pet_reward(room_id: str, group_id_local: Optional[str], score_by_uid: dict,
                            avg_score: int, duration_minutes: int) -> Optional[dict]:
    # === 若房間屬於某個群組，根據評分更新群組寵物狀態 ===
    # score_by_uid 為空 = 沒有任何參與者留下紀錄，此時 avg_score=0 並非「表現差」，
    # 不可拿來扣寵物能量，直接跳過。
    if group_id_local and score_by_uid:
        try:
            g_ref = db.collection("groups").document(group_id_local)
            pet_transaction = db.transaction()

            @firestore.transactional
            def apply_session_reward(tx):
                g_snap = g_ref.get(transaction=tx)
                if not g_snap.exists:
                    return None
                g_data = g_snap.to_dict() or {}
                ledger_ref = g_ref.collection('pet_reward_ledger').document(room_id)
                if ledger_ref.get(transaction=tx).exists:
                    return None
                member_count = len(set(score_by_uid) & set(g_data.get('member_uids') or []))
                coin_gain = session_coins(avg_score, duration_minutes, member_count)
                coin_updates = {'pet_coins': economy_payload(g_data)['pet_coins'] + coin_gain,
                                'pet_last_reward_coins': coin_gain}
                if not g_data.get("pet_face_url"):
                    tx.update(g_ref, coin_updates)
                    tx.set(ledger_ref, {'coins': coin_gain, 'at': firestore.SERVER_TIMESTAMP})
                    return {'coins': coin_gain, 'xp': 0}
                rewarded_room_ids = list(g_data.get("pet_rewarded_room_ids") or [])
                if room_id in rewarded_room_ids:
                    return None
                # 先套用時間衰減拿到當前基準，讀書成績再往上/往下調
                _s = _group_pet_current_stats(g_data)
                pet_energy      = _s["pet_energy"]
                pet_happiness   = _s["pet_happiness"]
                pet_cleanliness = _s["pet_cleanliness"]
                session_quality = "high" if avg_score >= 70 else ("low" if avg_score < 40 else "mid")
                if avg_score >= 70:                         # 認真讀書：餵飽 + 開心
                    energy_delta = min(10 + int((avg_score - 70) / 3), 20)
                    pet_energy    = min(100.0, pet_energy + energy_delta)
                    pet_happiness = min(100.0, pet_happiness + 5)
                elif avg_score < 40:                        # 混水摸魚：餓 + 掉心情
                    pet_energy    = max(STAT_FLOOR, pet_energy - 5)
                    pet_happiness = max(STAT_FLOOR, pet_happiness - 5)

                new_status = _group_pet_status(pet_energy, pet_happiness, pet_cleanliness)
                old_meetings = int(g_data.get("pet_meetings_completed", 0) or 0)
                old_level = _meetings_to_level(old_meetings)
                xp_gain = _group_pet_session_xp(avg_score, duration_minutes)
                accumulated_xp = max(0, int(g_data.get("pet_accumulated_score", 0) or 0)) + xp_gain
                growth = _group_pet_growth({
                    **g_data,
                    "pet_accumulated_score": accumulated_xp,
                    "pet_meetings_completed": old_meetings + 1,
                })
                new_level = growth["pet_level"]
                current_hp = _group_pet_hp(g_data)
                final_stats = {"pet_energy": pet_energy, "pet_happiness": pet_happiness, "pet_cleanliness": pet_cleanliness}
                new_hp = _group_pet_session_hp_update(current_hp, final_stats)
                tx.update(g_ref, {
                    **coin_updates,
                    "pet_energy":       pet_energy,
                    "pet_happiness":    pet_happiness,
                    "pet_cleanliness":  pet_cleanliness,
                    "pet_status":       new_status,
                    "pet_last_updated": firestore.SERVER_TIMESTAMP,   # 重設衰減 anchor
                    "pet_hp":           new_hp,
                    "pet_last_session_quality": session_quality,
                    "pet_level": new_level,
                    "pet_accumulated_score": accumulated_xp,
                    "pet_accessories": growth["pet_accessories"],
                    "pet_meetings_completed": growth["pet_meetings_completed"],
                    "pet_last_session_score": avg_score,
                    "pet_last_reward_xp": xp_gain,
                    "pet_last_session_at": firestore.SERVER_TIMESTAMP,
                    "pet_rewarded_room_ids": (rewarded_room_ids + [room_id])[-50:],
                })
                # 升級群組送 1 張群組抽獎卷（冪等：整個 transaction 由 ledger 保護）
                leveled_up = new_level > old_level
                if leveled_up:
                    tx.set(g_ref, {GROUP_TICKETS_FIELD: firestore.Increment(1)}, merge=True)
                tx.set(ledger_ref, {"coins": coin_gain, "xp": xp_gain, "at": firestore.SERVER_TIMESTAMP})
                return {"coins": coin_gain, "xp": xp_gain, "level": new_level, "hp": new_hp, "leveled_up": leveled_up}

            pet_result = apply_session_reward(pet_transaction)
            if pet_result:
                lvl_note = f" LEVEL_UP→{pet_result['level']}" if pet_result.get("leveled_up") else ""
                print(f"[END_SESSION] group rewards committed: group={group_id_local} coins=+{pet_result['coins']} xp=+{pet_result['xp']}{lvl_note}")
            return pet_result
        except Exception as pet_err:
            print(f"[END_SESSION] group pet update failed: {pet_err}")


async def _finalize_room(room_id: str, reason: str, client_minutes: int = 0) -> Optional[dict]:
    """結束整場聚會並結算。WS、HTTP、全員離開都走這一條，一律用記憶體中的房間狀態算分。

    重複呼叫只會回傳第一次的結果（前端會同時送 WS 與 HTTP 保底）。
    """
    room_data = rooms.get(room_id)
    if room_data is None:
        return None
    if room_data.get("status") == "ENDED":
        return room_data.get("final_result")

    duration_minutes = _att.settle_room(room_data, _now_ms(), _room_window_sec(room_data), client_minutes)
    room_data["status"] = "ENDED"
    longest_focus = _att.longest_focus_minutes(room_data, int(room_data.get("ended_ms") or 0))
    if longest_focus is not None:
        longest_focus = min(longest_focus, duration_minutes)

    all_ever = _att.scored_participants(room_data)
    host_uid_local = room_data.get("host_uid")
    group_id_local = room_data.get("group_id") or None
    total_deviations = int(room_data.get("deviations", 0) or 0)
    context_local = room_data.get("context", "general")
    difficulty_local = room_data.get("difficulty", "M")
    # 個人計分：每個人依自己的在場分鐘與累計分心算分，排行由高分到低分
    score_ranking, score_by_uid, perf_by_uid, avg_score = _build_score_ranking(
        all_ever, host_uid_local, duration_minutes, context_local, difficulty_local
    )
    # Confirm the atomic reward before showing a coin balance on the summary.
    pet_reward = _apply_group_pet_reward(room_id, group_id_local, score_by_uid, avg_score, duration_minutes)
    pet_xp_gain = (pet_reward or {}).get('xp', 0)
    pet_coin_gain = (pet_reward or {}).get('coins', 0)
    room_data["pet_xp_gain"] = pet_xp_gain

    summary = {
        "type": "SESSION_ENDED",
        "reason": reason,
        "duration_minutes": duration_minutes,
        "total_deviations": total_deviations,
        "avg_score": avg_score,
        "base_score": avg_score,          # 舊欄位相容
        "group_id": group_id_local,
        "group_pet_face_url": room_data.get("group_pet_face_url", ""),
        "group_pet_name": room_data.get("group_pet_name", ""),
        "group_pet_level": room_data.get("group_pet_level", 1),
        "pet_xp_gain": pet_xp_gain,
        "pet_coin_gain": pet_coin_gain,
        "score_ranking": score_ranking,
        "deviation_ranking": score_ranking,   # 舊前端相容
        "context": context_local,
    }
    if context_local == "date":
        summary["first_distracted"] = _att.first_distracted(room_data)    # 約會：誰先拿起手機（沒人分心是 None）
    _q_stats = _study.question_stats(room_data)
    if _q_stats is not None:
        summary["study_questions"] = _q_stats                            # 讀書會：一起解決了幾個問題
    room_data["final_result"] = summary

    # 獎勵確認後廣播，再寫聚會紀錄與個人鏡像。
    print(f"[END_SESSION] room={room_id} reason={reason}")
    await manager.broadcast_to_room(room_id, summary)

    # 廣播之後才做 Firestore 寫入（慢但不影響 UX）
    try:
        db.collection("rooms").document(room_id).update({
            "status": "ENDED",
            "pet_xp_gain": pet_xp_gain,
        "pet_coin_gain": pet_coin_gain,
            "all_participants": room_data.get("all_participants") or {},
        })
    except Exception as e:
        print(f"Error updating status to ENDED in Firestore: {e}")

    # === 把這場聚會 snapshot 寫到 meetings collection ===
    try:
        members_snapshot = []
        participants = []
        for uid, info in all_ever.items():
            is_guest = _is_guest_user_id(uid)
            members_snapshot.append({
                "uid": uid,
                "nickname": info.get("nickname", ""),
                "is_guest": is_guest,
                "attended_minutes": int(info.get("attended_minutes", duration_minutes) or 0),   # 報紙出席名單
            })
            if not is_guest:
                participants.append(uid)

        # 房主一定要在 participants（即使他已經斷線）
        if host_uid_local and not _is_guest_user_id(host_uid_local):
            if host_uid_local not in participants:
                participants.append(host_uid_local)
            if not any(m.get("uid") == host_uid_local for m in members_snapshot):
                members_snapshot.append({
                    "uid": host_uid_local,
                    "nickname": room_data.get("host_nickname", ""),
                    "is_guest": False,
                })

        # 若這場聚會屬於某群組，帶上 group_id / group_name（供群組頁「最近聚會」與聚會標籤用）
        group_name = ""
        record_group_id = group_id_local
        if record_group_id:
            try:
                g_snap = db.collection("groups").document(record_group_id).get()
                if g_snap.exists:
                    group_name = (g_snap.to_dict() or {}).get("name", "")
                else:
                    record_group_id = None
            except Exception as g_err:
                print(f"[meeting finalize] group lookup failed for {record_group_id}: {g_err}")

        meeting_record = {
            "room_id": room_id,
            "host_uid": host_uid_local,
            "host_nickname": room_data.get("host_nickname", ""),
            "mode": room_data.get("mode", ""),
            "group_id": record_group_id,
            "group_name": group_name,
            "ended_at": firestore.SERVER_TIMESTAMP,
            "started_at_ms": room_data.get("active_started_ms") or room_data.get("started_at", 0),
            "duration_minutes": duration_minutes,
            "total_deviations": total_deviations,
            "member_count": len(members_snapshot),
            "members_snapshot": members_snapshot,
            "participants": participants,
            "end_reason": reason,
            "avg_score": avg_score,
            "base_score": avg_score,          # 舊欄位相容：現在代表全場平均分
            "score_ranking": score_ranking,
            "deviation_ranking": score_ranking,   # 舊欄位相容：同一份資料
            # 報紙用：情境、最長連續專注（整場沒人分心最久的一段；算不出來是 None）、群組寵物
            "context": context_local,
            "longest_focus_minutes": longest_focus,
            "group_pet_name": room_data.get("group_pet_name", "") if record_group_id else "",
            "group_pet_face_url": room_data.get("group_pet_face_url", "") if record_group_id else "",
        }
        # merge=True 保留聚會中可能已經寫入的 cover_photo_id
        db.collection("meetings").document(room_id).set(meeting_record, merge=True)
        room_data["final_participants_count"] = len(participants)
        print(f"[END_SESSION] meeting record saved: {room_id}")

        # 幫每個 firebase 使用者在 users/{uid}/meetings/{room_id} 寫一份鏡像 + score
        for p_uid in participants:
            info = all_ever.get(p_uid) or {}
            my_score = _score_for_uid(
                p_uid, score_by_uid, all_ever, host_uid_local, duration_minutes,
                context_local, difficulty_local
            )
            my_perf = perf_by_uid.get(p_uid)
            if my_perf is None:
                my_perf = _compute_perf_points(my_score, difficulty_local, context_local)
            unscored = _is_unscored(p_uid, host_uid_local, context_local)
            if unscored:   # 上課的老師：不計分，排行榜積分 0
                my_score, my_perf = None, 0
            left_early = info.get("presence") == "left"
            mirror = {
                "owner_uid": p_uid,
                "room_id": room_id,
                "is_host": (p_uid == host_uid_local),
                "mode": room_data.get("mode", ""),
                "ended_at": firestore.SERVER_TIMESTAMP,
                "duration_minutes": duration_minutes,
                "attended_minutes": int(info.get("attended_minutes", duration_minutes) or 0),
                "deviations": int(info.get("deviations", 0) or 0),
                "total_room_deviations": total_deviations,
                "score": my_score,
                "perf_points": my_perf,
                "end_reason": info.get("leave_reason", reason) if left_early else reason,
                "left_early": left_early,
                "unscored": unscored,
            }
            try:
                db.collection("users").document(p_uid).collection("meetings") \
                    .document(room_id).set(mirror, merge=True)
            except Exception as mm_err:
                print(f"[END_SESSION] mirror write failed for {p_uid}: {mm_err}")

        # 依聚會排名發放個人金幣（含專注度倍率）；群組共用抽獎卷 +1 張
        try:
            quality_mult = 1.5 if avg_score >= 70 else (1.0 if avg_score >= 40 else 0.7)
            coin_awards: dict = {}
            if len(score_ranking) == 1:
                coin_awards[score_ranking[0]["uid"]] = round(20 * quality_mult)
            else:
                for rank, row in enumerate(score_ranking):
                    base = 50 if rank == 0 else (30 if rank == 1 else 20)
                    coin_awards[row["uid"]] = round(base * quality_mult)

            gacha_batch = db.batch()
            for p_uid, coins in coin_awards.items():
                gacha_batch.set(
                    db.collection("users").document(p_uid),
                    {"ranking_gacha_points": firestore.Increment(coins)},
                    merge=True,
                )
            gacha_batch.commit()
            # Meeting always adds 1 group ticket to the group (if room is linked to a group)
            if group_id_local:
                db.collection("groups").document(group_id_local).set(
                    {GROUP_TICKETS_FIELD: firestore.Increment(1)},
                    merge=True,
                )
        except Exception as gacha_err:
            print(f"[END_SESSION] coin awards batch failed: {gacha_err}")
    except Exception as e:
        print(f"Error saving meeting record: {e}")

    return summary


async def _sweep_rooms() -> None:
    """定期檢查：暫離到期後滿 5 分鐘仍未回 App 的成員 → 視為到期那一刻離開。"""
    now_ms = _now_ms()
    for room_id, room_data in list(rooms.items()):
        for uid, until_ms in _att.overdue_exemptions(room_data, now_ms):
            await _leave_room(room_id, uid, until_ms, "exempt_timeout")


async def _room_sweeper_loop() -> None:
    while True:
        await asyncio.sleep(ROOM_SWEEP_INTERVAL_SEC)
        try:
            await _sweep_rooms()
        except Exception as e:
            print(f"[sweeper] failed: {e}")


def _ensure_room_sweeper() -> None:
    """第一個 WebSocket 連進來時才啟動（之前不會有房間需要檢查）。"""
    global _room_sweeper_task
    if _room_sweeper_task is None or _room_sweeper_task.done():
        _room_sweeper_task = asyncio.get_running_loop().create_task(_room_sweeper_loop())


@app.post("/api/create_room")
async def create_room(body: CreateRoomRequest, decoded: dict = Depends(verify_token_or_guest)):
    """
    建立房間並同步存入 Firestore（Firebase 帳號或本機 UUID 訪客）
    接受 context / difficulty / expected_duration_min / group_id 參數
    """
    host_uid = decoded.get("uid") or decoded.get("user_id")
    is_guest_host = bool(decoded.get("is_guest"))
    host_profile = (
        {"nickname": (body.host_nickname or "訪客房主").strip()[:20] or "訪客房主"}
        if is_guest_host
        else _ensure_user_doc(decoded)
    )

    # 解析情境 / 難度
    ctx = body.context if body.context in VALID_CONTEXTS else "general"
    ctx_defaults = CONTEXT_DEFAULTS[ctx]
    difficulty = body.difficulty if body.difficulty in VALID_DIFFICULTIES else ctx_defaults["difficulty"]
    expected_duration_min = body.expected_duration_min or ctx_defaults["expected_duration_min"]
    default_mode = ctx_defaults["mode"]
    group_id = None if is_guest_host else (body.group_id or None)

    # 驗證 group_id 成員資格；順便把群組寵物臉快照進房間（聚會中吉祥物用，讓全體參與者都看得到）
    group_pet_face_url = ""
    group_pet_name = ""
    group_pet_level = 1
    if group_id:
        try:
            g_snap = db.collection("groups").document(group_id).get()
            gd = g_snap.to_dict() if g_snap.exists else None
            if not gd or host_uid not in gd.get("member_uids", []):
                group_id = None  # 不是成員就忽略
            elif gd.get("pet_face_url"):
                group_pet_face_url = gd.get("pet_face_url") or ""
                group_pet_name = gd.get("pet_name") or "群組寵物"
                group_pet_level = _group_pet_growth(gd)["pet_level"]
        except Exception:
            group_id = None

    session_params = get_session_params(ctx, difficulty)
    room_id = str(uuid.uuid4())[:8]

    firestore_data = {
        "room_id": room_id,
        "host_uid": host_uid,
        "host_nickname": host_profile.get("nickname", ""),
        "status": "WAITING",
        "mode": default_mode,
        "context": ctx,
        "difficulty": difficulty,
        "expected_duration_min": expected_duration_min,
        "group_id": group_id,
        "group_pet_face_url": group_pet_face_url,
        "group_pet_name": group_pet_name,
        "group_pet_level": group_pet_level,
        "session_params": session_params,
        "members": {},
        "all_participants": {},  # 曾加入過的所有成員（含斷線的），不會被清除
        "sync_start_time": None,
        "deviations": 0,
        "qa_state": {"current_question": None, "answers": {}},
        "created_at": firestore.SERVER_TIMESTAMP,
    }

    memory_data = {k: v for k, v in firestore_data.items() if k != "created_at"}
    memory_data["started_at"] = _now_ms()

    try:
        db.collection("rooms").document(room_id).set(firestore_data)
    except Exception as e:
        print(f"Error saving to Firestore: {e}")
    rooms[room_id] = memory_data

    # QR Code: keep the encoded URL identical to the frontend invite link.
    base_url = body.frontend_url if body.frontend_url else "http://localhost:3000"
    host_url = f"{base_url}/?room={room_id}"
    img_str = make_qr_base64(host_url)

    return {
        "room_id": room_id,
        "qr_base64": img_str,
        "url": host_url,
        "context": ctx,
        "difficulty": difficulty,
        "expected_duration_min": expected_duration_min,
        "mode": default_mode,
        "group_id": group_id,
        "session_params": session_params,
        "backend_ip": "",
    }


@app.post("/api/rooms/{room_id}/end")
async def end_room_http(room_id: str, body: EndRoomRequest, decoded: dict = Depends(verify_token_or_guest)):
    """HTTP fallback for ending a meeting when the WebSocket END_SESSION message is lost."""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    room_data = _load_room(room_id)
    if room_data is None:
        raise HTTPException(status_code=404, detail="找不到房間")

    members = room_data.get("members") or {}
    all_participants = room_data.get("all_participants") or {}
    if uid != room_data.get("host_uid") and uid not in members and uid not in all_participants:
        raise HTTPException(status_code=403, detail="你沒有參與這場聚會")
    if room_data.get("status") != "ENDED" and _att.acting_host(room_data) not in (None, uid):
        raise HTTPException(status_code=403, detail="只有主持人可以結束聚會")

    reason = (body.reason or "host_ended").strip()[:40] or "host_ended"
    duration_minutes = max(0, int(body.duration_minutes or 0))
    await _finalize_room(room_id, reason, duration_minutes)
    return {
        "status": "success",
        "room_id": room_id,
        "participants_count": int(room_data.get("final_participants_count", 0) or 0),
    }


@app.post("/api/rooms/{room_id}/leave")
async def leave_room_http(room_id: str, body: LeaveRoomRequest, decoded: dict = Depends(verify_token_or_guest)):
    """個人離開進行中的聚會（其他人繼續）。回傳算到離開為止的個人結算。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    room_data = _load_room(room_id)
    if room_data is None:
        raise HTTPException(status_code=404, detail="找不到房間")
    if room_data.get("status") == "ENDED":
        raise HTTPException(status_code=409, detail="聚會已經結束")

    now_ms = _now_ms()
    ok, why, successor = _att.host_leave_rule(room_data, uid, body.successor_uid, bool(body.from_timeout))
    if not ok:
        raise HTTPException(status_code=409, detail=why)
    at_ms = _att.leave_time(room_data, uid, now_ms, bool(body.from_timeout))
    reason = "exempt_timeout" if at_ms != now_ms else "left_early"
    result = await _leave_room(room_id, uid, at_ms, reason, successor)
    if result is None:
        raise HTTPException(status_code=409, detail="你不在這場進行中的聚會裡")
    if room_data.get("context") == "class" and not result.get("session_ended"):
        # 上課的分數要乘出席比例，整堂課多長要等老師結束才知道 → 先不顯示分數
        result = {**result, "score": None, "perf_points": None, "score_pending": True}
    return {"status": "success", "room_id": room_id, **result}


@app.post("/api/rooms/{room_id}/left-app")
async def left_app_http(room_id: str, body: LeftAppRequest, decoded: dict = Depends(verify_token_or_guest)):
    """iOS App 跑出去後（在背景確認不是在 App 內關螢幕）回報。聚會結束時還沒回來 → 這場 0 分。
    用 HTTP：App 已在背景，WebSocket 多半已斷。網頁版分不出關螢幕，不會送。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")
    room_data = rooms.get(room_id)
    if room_data is None:
        raise HTTPException(status_code=404, detail="找不到房間")
    now_ms = _now_ms()
    left_at = now_ms - max(0, int(body.away_ms)) if body.away_ms is not None else int(body.left_at_ms or 0)
    recorded = _att.note_left_app(room_data, uid, left_at, now_ms)
    print(f"[LEFT_APP] room={room_id} user={uid} recorded={recorded}")
    return {"status": "success", "recorded": recorded}


@app.post("/api/rooms/{room_id}/order-trip")
async def order_trip_http(room_id: str, decoded: dict = Depends(verify_token_or_guest)):
    """點餐網站要把人帶出 App（外部網頁、LINE、付款 App）時登記一次「帶出」。
    每場最多 2 次；15 分鐘內離開 App 不算分心，回到 App 就結束。用 HTTP：點餐瀏覽器開著時 WS 可能已斷。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    room_data = rooms.get(room_id)
    if room_data is None:
        raise HTTPException(status_code=404, detail="找不到房間")
    member = (room_data.get("members") or {}).get(uid)
    if room_data.get("status") != "ACTIVE" or not _att.is_present(member):
        raise HTTPException(status_code=409, detail="你不在這場進行中的聚會裡")

    now_ms = _now_ms()
    ok, reject_reason, until_ms = _ordering.start_order_trip(member, room_data.get("context", "general"), now_ms)
    if not ok:
        raise HTTPException(status_code=409, detail=reject_reason)
    print(f"[ORDER_TRIP] room={room_id} user={uid} used={member.get('order_trips_used')}")
    return {
        "status": "success",
        "window_sec": max(0, int((until_ms - now_ms) / 1000)),
        "remind_sec": _ordering.ORDER_REMIND_SEC,
        "trips_left": _ordering.trips_left(member),
    }


@app.post("/api/rooms/{room_id}/intent/extend")
async def extend_intent_http(room_id: str, decoded: dict = Depends(verify_token_or_guest)):
    """暫離延長一次（從「暫離時間到」通知按下）。用 HTTP：App 在背景時 WebSocket 多半已斷。"""
    uid = decoded.get("uid") or decoded.get("user_id")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 內無 uid")

    room_data = rooms.get(room_id)
    if room_data is None:
        raise HTTPException(status_code=404, detail="找不到房間")

    now_ms = _now_ms()
    window_sec = _room_window_sec(room_data)
    budget = _intent_budget(room_data.get("context", "general"))
    ok, reject_reason, until_ms = _att.extend_exemption(room_data, uid, now_ms, window_sec, budget)
    if not ok:
        raise HTTPException(status_code=409, detail=reject_reason)
    used = int((room_data["members"].get(uid) or {}).get("exempt_count_used", 0) or 0)
    print(f"[EXTEND_INTENT] room={room_id} user={uid} +{window_sec}s used={used}/{budget}")
    return {
        "status": "success",
        "window_sec": window_sec,
        "remaining_sec": max(0, int((until_ms - now_ms) / 1000)),
        "remaining": max(0, budget - used),   # 延長也用掉一次暫離，回傳剩餘次數
    }


@app.websocket("/ws/{room_id}/{user_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str, user_id: str):
    # 從 query param 取得暱稱 (僅用作 fallback,正式 nickname 由 AUTH frame 帶)
    nickname_q = websocket.query_params.get("nickname") or "訪客"
    nickname_q = nickname_q.strip()[:20] or "訪客"

    # ============================================================
    # 🔒 [Bug 5 修正 v15.3] WebSocket 身份驗證改為 first-message handshake
    # ============================================================
    # 修正前: token 放 URL query,可能會被反代理 / Cloud Run access log 記錄
    # 修正後:
    #   1. accept() 接受連線
    #   2. 5 秒內必須收到 first message {action:"AUTH", token?, nickname?}
    #   3. 已登入者: token 必填,且 verified uid 須等於 path user_id
    #      訪客: token 不必填,path user_id 須為合法 uuid4
    #   4. 失敗直接 close;成功後 send {type:"AUTH_OK"} 並進入正常 message loop
    # ============================================================
    await websocket.accept()

    is_guest_uid = _is_guest_user_id(user_id)
    token = None
    nickname = nickname_q
    silent_reconnect = False   # 前端從背景回來的自動重連（不是使用者主動加入）
    try:
        first_raw = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
        first_msg = json.loads(first_raw)
        if first_msg.get("action") != "AUTH":
            print(f"[ws-auth] reject: first action != AUTH ({first_msg.get('action')!r})")
            await websocket.close(code=4400, reason="First frame must be AUTH")
            return
        token = first_msg.get("token")
        if first_msg.get("nickname"):
            nickname = (first_msg.get("nickname") or "").strip()[:20] or "訪客"
        silent_reconnect = bool(first_msg.get("silent"))
    except asyncio.TimeoutError:
        print(f"[ws-auth] reject: AUTH timeout for {user_id!r}")
        await websocket.close(code=4401, reason="AUTH timeout")
        return
    except Exception as e:
        print(f"[ws-auth] reject: AUTH parse error for {user_id!r}: {e}")
        await websocket.close(code=4400, reason="AUTH parse error")
        return

    if is_guest_uid:
        if token:
            print(f"[ws-auth] reject: guest uid {user_id!r} should not carry token")
            await websocket.close(code=4400, reason="Guest cannot have token")
            return
        # Already validated by _is_guest_user_id above.
    else:
        if not token:
            print(f"[ws-auth] reject: non-guest uid {user_id!r} missing token")
            await websocket.close(code=4401, reason="Missing auth token")
            return
        try:
            decoded = _verify_id_token(token)
            verified_uid = decoded.get("uid") or decoded.get("user_id")
        except Exception as e:
            print(f"[ws-auth] reject: token verify failed for path uid {user_id!r}: {e}")
            await websocket.close(code=4401, reason="Invalid auth token")
            return
        if verified_uid != user_id:
            print(f"[ws-auth] reject: path uid={user_id!r} mismatches token uid={verified_uid!r}")
            await websocket.close(code=4403, reason="Identity mismatch")
            return
        print(f"[ws-auth] OK: uid={user_id!r} (room={room_id})")

    # 通知 client AUTH 通過(不能呼叫 manager.connect 因為 connect 內含 accept,
    # 我們已經 accept 過了)
    manager.active_connections[user_id] = websocket
    try:
        await websocket.send_text(json.dumps({"type": "AUTH_OK"}))
    except Exception as e:
        print(f"[ws-auth] failed to send AUTH_OK: {e}")

    # 1. 檢查房間是否存在，若不在記憶體則嘗試從 Firestore 恢復或初始化
    if room_id not in rooms:
        # 嘗試從 Firestore 抓取現有資料
        try:
            doc = db.collection("rooms").document(room_id).get()
            if doc.exists:
                room_dict = doc.to_dict()
                # 移除無法 JSON 序列化的欄位 (datetime, sentinel)
                room_dict.pop("created_at", None)
                rooms[room_id] = room_dict
            else:
                rooms[room_id] = {
                    "status": "WAITING",
                    "mode": "GATHERING",
                    "members": {},
                    "sync_start_time": None,
                    "deviations": 0,
                    "qa_state": {"current_question": None, "answers": {}}
                }
        except Exception as e:
            print(f"Error reading room from Firestore: {e}")
            rooms[room_id] = {
                "status": "WAITING",
                "mode": "GATHERING",
                "members": {},
                "sync_start_time": None,
                "deviations": 0,
                "qa_state": {"current_question": None, "answers": {}}
            }

    # 確保 qa_state 存在 (相容舊資料)
    if "qa_state" not in rooms[room_id]:
        rooms[room_id]["qa_state"] = {"current_question": None, "answers": {}}
    if "mode" not in rooms[room_id]:
        rooms[room_id]["mode"] = "GATHERING"

    _ensure_room_sweeper()

    # 更新成員在記憶體中的狀態。重連只改連線狀態，分心／暫離次數／不專注秒數都保留；
    # 已離開的人再連進來算「加回」（每場有次數上限）。all_participants 記錄所有曾加入的成員。
    join_ms = _now_ms()
    # 暫離超時該自動離開的先處理，才分得出這次連線是重連還是加回
    for overdue_uid, until_ms in _att.overdue_exemptions(rooms[room_id], join_ms):
        await _leave_room(room_id, overdue_uid, until_ms, "exempt_timeout")
    # 已離開的人：只有使用者自己按「加回」才算加回。背景自動重連（例如暫離超時被自動離開後
    # 才回到 App）不佔加回次數，改回傳他離開時的個人結算，讓前端顯示。
    join_rejection = None
    if silent_reconnect and rooms[room_id].get("status") == "ACTIVE" \
            and (rooms[room_id]["members"].get(user_id) or {}).get("state") == _att.STATE_LEFT:
        left_info = rooms[room_id].get("all_participants", {}).get(user_id) or {}
        join_rejection = {
            "type": "JOIN_REJECTED",
            "silent": True,
            "reason": "你已離開這場聚會",
            "result": {**_personal_result(rooms[room_id], user_id),
                       "leave_reason": left_info.get("leave_reason", "left_early")},
        }
    else:
        join_kind, join_reject_reason = _att.admit(rooms[room_id], user_id, nickname, join_ms)
        if join_kind == "rejected":
            join_rejection = {"type": "JOIN_REJECTED", "reason": join_reject_reason}
    if join_rejection:
        print(f"[ws-join] reject: user={user_id} room={room_id} ({join_rejection['reason']})")
        if manager.active_connections.get(user_id) is websocket:
            manager.disconnect(user_id)
        try:
            await websocket.send_text(json.dumps(join_rejection))
            await websocket.close(code=4409, reason="Join rejected")
        except Exception as e:
            print(f"[ws-join] failed to send JOIN_REJECTED: {e}")
        return

    # 同步更新 Firestore 中的成員清單
    try:
        db.collection("rooms").document(room_id).update({
            f"members.{user_id}": rooms[room_id]["members"][user_id],
            f"all_participants.{user_id}": rooms[room_id]["all_participants"][user_id],
        })
    except Exception as e:
        print(f"Error updating member in Firestore: {e}")

    if join_kind == "rejoin":
        print(f"[REJOIN] room={room_id} user={user_id}")
        await manager.broadcast_to_room(room_id, {
            "type": "MEMBER_REJOINED",
            "user_id": user_id,
            "nickname": rooms[room_id]["members"][user_id].get("nickname", ""),
        })
    await manager.broadcast_to_room(room_id, {
        "type": "ROOM_UPDATE",
        "room_state": rooms[room_id]
    })

    try:
        while True:
            data_str = await websocket.receive_text()
            data = json.loads(data_str)
            action = data.get("action")

            # 已離開聚會的人（舊連線還沒關）不再影響房間狀態；要回來得重新連線走加回
            if (rooms[room_id]["members"].get(user_id) or {}).get("state") == _att.STATE_LEFT:
                continue

            # 0. 房主按「開始同步定錨」→ 廣播給全員一起進 HOLD 介面
            if action == "START_SYNC":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[START_SYNC] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue
                if rooms[room_id].get("status") != "WAITING":
                    print(f"[START_SYNC] rejected: room={room_id} status is not WAITING")
                    continue

                rooms[room_id]["status"] = "SYNCING"
                for member in rooms[room_id]["members"].values():
                    member["progress"] = 0
                try:
                    db.collection("rooms").document(room_id).update({
                        "status": "SYNCING",
                        "members": rooms[room_id]["members"],
                    })
                except Exception as e:
                    print(f"Error updating status to SYNCING in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "SYNC_STARTED",
                    "members": rooms[room_id]["members"],
                })
                continue

            # 0.5. 房主結束聚會 / 房主離開（登出）→ 通知所有成員聚會結束
            # 房主在 WAITING 階段按「取消聚會」 → 廣播給所有成員、把房間標 CANCELLED
            # 不像 END_SESSION 那樣寫 meeting 紀錄、算分，因為聚會根本還沒開始
            if action == "CANCEL_ROOM":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[CANCEL_ROOM] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue
                # 只允許 WAITING 階段取消（已經開始同步的要用 END_SESSION）
                current_status = rooms[room_id].get("status", "WAITING")
                if current_status not in ("WAITING",):
                    print(f"[CANCEL_ROOM] rejected: room {room_id} status is {current_status}, not WAITING")
                    continue

                rooms[room_id]["status"] = "CANCELLED"
                try:
                    db.collection("rooms").document(room_id).update({"status": "CANCELLED"})
                except Exception as e:
                    print(f"Error updating status to CANCELLED in Firestore: {e}")

                print(f"[CANCEL_ROOM] host={user_id} cancelled room={room_id}")
                await manager.broadcast_to_room(room_id, {
                    "type": "ROOM_CANCELLED",
                    "reason": "host_cancelled"
                })
                continue

            if action == "END_SESSION":
                # 只有主持人能結束整場；其他人要走是「離開聚會」（POST /api/rooms/{id}/leave）
                if rooms[room_id].get("status") == "ENDED":
                    print(f"[END_SESSION] skipped: room {room_id} already ENDED")
                    continue
                if _att.acting_host(rooms[room_id]) not in (None, user_id):
                    print(f"[END_SESSION] rejected: user={user_id} is not acting host of room {room_id}")
                    await websocket.send_text(json.dumps({
                        "type": "ACTION_REJECTED", "action": action, "reason": "只有主持人可以結束聚會",
                    }))
                    continue

                reason = str(data.get("reason") or "host_ended")[:40]
                try:
                    client_minutes = max(0, int(data.get("duration_minutes", 0) or 0))
                except (TypeError, ValueError):
                    client_minutes = 0
                await _finalize_room(room_id, reason, client_minutes)
                continue

            # 1. 房主切換模式 (上課、開會、聚會、問答)
            # 🔒 [C4 修正 v15.2] 加上 host 檢查 + mode 白名單,防止任何成員亂改 mode
            if action == "CHANGE_MODE":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[CHANGE_MODE] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue

                new_mode = data.get("mode")
                ALLOWED_MODES = {"GATHERING", "FAMILY", "MEETING", "CLASS"}
                if new_mode not in ALLOWED_MODES:
                    print(f"[CHANGE_MODE] rejected: invalid mode={new_mode!r}")
                    continue

                rooms[room_id]["mode"] = new_mode

                try:
                    db.collection("rooms").document(room_id).update({"mode": new_mode})
                except Exception as e:
                    print(f"Error updating mode in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "MODE_CHANGED",
                    "mode": new_mode
                })

            # 2. 房主發布問答題
            # 支援兩種格式：
            # (新) { action:"START_QA", source:"mine|public|specific", question_id?:"..." }
            # (舊) { action:"START_QA", question:"...", options:[...] } → 房主手動傳題目(沒有正解)
            elif action == "START_QA":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[START_QA] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue

                source = data.get("source")
                picked = None
                if source in ("mine", "public", "specific"):
                    picked = _pick_question_for_host(user_id, source, data.get("question_id"))
                    if not picked:
                        # 題庫是空的或找不到該題
                        await websocket.send_text(json.dumps({
                            "type": "QA_ERROR",
                            "message": "找不到可用的題目，請到題庫管理新增題目"
                        }))
                        continue
                else:
                    # 相容舊格式：直接帶題目內容
                    picked = {
                        "question": data.get("question", ""),
                        "options": data.get("options", []),
                        "has_answer": False,
                        "correct_index": None,
                    }

                question_text = picked["question"]
                options_list = picked["options"]
                has_answer = bool(picked.get("has_answer"))
                correct_index = picked.get("correct_index")

                rooms[room_id]["mode"] = "QA_GAME"
                rooms[room_id]["qa_state"]["current_question"] = question_text
                rooms[room_id]["qa_state"]["current_options"] = options_list
                rooms[room_id]["qa_state"]["has_answer"] = has_answer
                rooms[room_id]["qa_state"]["correct_index"] = correct_index
                rooms[room_id]["qa_state"]["answers"] = {}

                try:
                    db.collection("rooms").document(room_id).update({
                        "mode": "QA_GAME",
                        "qa_state.current_question": question_text,
                        "qa_state.answers": {}
                    })
                except Exception as e:
                    print(f"Error updating QA in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "QA_STARTED",
                    "question": question_text,
                    "options": options_list,
                    "has_answer": has_answer
                    # 注意：故意不廣播 correct_index，避免前端能偷看正解
                })

            # 3. 參與者提交答案
            # 🔒 [Bug 2 修正 v15.3]
            #   - 必須處於 QA_GAME 模式且有 current_question 才接受
            #   - answer 必須是當前 options 之一(不接受任意字串)
            #   - 不接受成員重複作答(以「第一次」為準,避免後改)
            elif action == "SUBMIT_ANSWER":
                qa_state = rooms[room_id].get("qa_state") or {}
                if rooms[room_id].get("mode") != "QA_GAME" or not qa_state.get("current_question"):
                    print(f"[SUBMIT_ANSWER] rejected: no active QA in room {room_id}")
                    continue

                answer = data.get("answer")
                allowed_options = qa_state.get("current_options") or []
                if answer not in allowed_options:
                    print(f"[SUBMIT_ANSWER] rejected: answer {answer!r} not in options")
                    continue

                if user_id in qa_state.get("answers", {}):
                    print(f"[SUBMIT_ANSWER] rejected: user {user_id} already answered")
                    continue

                rooms[room_id]["qa_state"]["answers"][user_id] = answer

                try:
                    db.collection("rooms").document(room_id).update({
                        f"qa_state.answers.{user_id}": answer
                    })
                except Exception as e:
                    print(f"Error updating answer in Firestore: {e}")

                # 先廣播當前作答進度 (例如 "2/4 已作答")；已離開的人不算在應答人數內
                answers = rooms[room_id]["qa_state"]["answers"]
                present_count = _present_count(rooms[room_id])

                print(f"[QA] room={room_id} user={user_id} answered={answer} | progress={len(answers)}/{present_count}")

                await manager.broadcast_to_room(room_id, {
                    "type": "QA_PROGRESS",
                    "answered_count": len(answers),
                    "total_count": present_count
                })

                await _finish_qa_if_complete(room_id)

            # 4. 同步進度
            elif action == "SYNC_PROGRESS":
                if rooms[room_id].get("status") != "SYNCING":
                    continue
                try:
                    progress = max(0, min(100, int(data.get("progress", 0))))
                except (TypeError, ValueError):
                    progress = 0
                if user_id not in rooms[room_id]["members"]:
                    continue
                rooms[room_id]["members"][user_id]["progress"] = progress

                members = rooms[room_id]["members"]
                all_100 = bool(members) and all(m.get("progress", 0) == 100 for m in members.values())

                if all_100 and rooms[room_id]["status"] != "ACTIVE":
                    rooms[room_id]["status"] = "ACTIVE"
                    _att.start_active(rooms[room_id], _now_ms())   # 每人的在場時間從這一刻起算

                    # 關鍵狀態變更：同步到 Firestore
                    try:
                        db.collection("rooms").document(room_id).update({
                            "status": "ACTIVE",
                            "active_started_ms": rooms[room_id]["active_started_ms"],
                            "members": rooms[room_id]["members"],
                            "all_participants": rooms[room_id]["all_participants"],
                        })
                    except Exception as e:
                        print(f"Error updating status in Firestore: {e}")

                    await manager.broadcast_to_room(room_id, {
                        "type": "ANCHOR_ESTABLISHED",
                        # 讀書會番茄鐘從這一刻起算（前端用 server_now_ms 換成手機時間）
                        "active_started_ms": rooms[room_id]["active_started_ms"],
                        "server_now_ms": _now_ms(),
                    })
                else:
                    # 進度更新太頻繁，通常只廣播不寫入資料庫，以節省資源
                    await manager.broadcast_to_room(room_id, {
                        "type": "PROGRESS_UPDATE",
                        "members": rooms[room_id]["members"]
                    })

            # 5. 手機螢幕狀態偵測 (僅在非 QA 模式且已啟動時才廣播)
            elif action == "VISIBILITY_CHANGE":
                state = data.get("state")
                rooms[room_id]["members"][user_id]["state"] = state

                # 意圖豁免狀態機（只在聚會進行中）：
                #   離開且仍在窗口內 → 記下開始離開的時間點；
                #   回到 App 專心 → 結束豁免（停止扣、狀態回專心），只結算「實際離開」的
                #   時間（第2次起算 present-not-focus，供 END_SESSION 計分削 focus）。
                if rooms[room_id].get("status") == "ACTIVE":
                    _im = rooms[room_id]["members"][user_id]
                    _im_now = _now_ms()
                    if state != "visible":
                        if _intent_within_exemption(int(_im.get("exempt_window_until_ms", 0) or 0), _im_now) \
                                and not _im.get("exempt_active_since_ms"):
                            _im["exempt_active_since_ms"] = _im_now
                        _ordering.note_hidden(_im, _im_now)
                        _phone.note_hidden(rooms[room_id], _im, _im_now)
                    else:
                        # 回到 App 專心 → 豁免結束（含延長的那一截）；帶出點餐也一併結束
                        _att.settle_exemption(
                            rooms[room_id], user_id, _im_now, _room_window_sec(rooms[room_id]))
                        _ordering.end_order_trip(_im)
                        _att.clear_left_app(_im)   # 回到 App：「跑出去沒回來」的紀錄結束
                        # 主持人「開放到結束」在他離開期間結束了：前端不知道結束時間，由這裡補算
                        _po_over = _phone.overage_on_return(rooms[room_id], _im, _im_now)
                        if _po_over > 0:
                            await _record_deviations(room_id, user_id, _po_over, _im_now)
                            await websocket.send_text(json.dumps({
                                "type": "PHONE_OPEN_OVERAGE", "count": _po_over,
                                "ended_ms": _phone.ended_at(rooms[room_id], _im_now),
                            }))

                if rooms[room_id]["status"] == "ACTIVE" and rooms[room_id].get("mode") != "QA_GAME":
                    # 同步更新資料庫中的使用者狀態
                    try:
                        db.collection("rooms").document(room_id).update({
                            f"members.{user_id}.state": state
                        })
                    except Exception as e:
                        print(f"Error updating visibility in Firestore: {e}")

                    msg_type = "USER_WOKE_SCREEN" if state == "visible" else "USER_HID_SCREEN"
                    await manager.broadcast_to_room(room_id, {
                        "type": msg_type,
                        "user_id": user_id
                    })

            # 6. 紀錄偏差：這是重要數據，直接寫入並使用 Increment 原子操作
            # 🔒 [Bug 1 修正 v15.3] 加上 phase + per-user rate-limit,
            #     防止任一惡意成員透過狂送 LOG_DEVIATION 把全員積分灌成 0
            elif action == "LOG_DEVIATION":
                # 只在 ACTIVE 階段且非 QA/Taboo 模式才接受
                if rooms[room_id].get("status") != "ACTIVE":
                    print(f"[LOG_DEVIATION] rejected: room {room_id} not ACTIVE")
                    continue
                if rooms[room_id].get("mode") in ("QA_GAME", "TABOO_GAME"):
                    print(f"[LOG_DEVIATION] rejected: in {rooms[room_id].get('mode')} mode")
                    continue

                # 意圖豁免：若此使用者正在宣告過的放寬窗口內，這次離開不算分心
                # （第2次起的豁免時間會在回到 App 時另計為 present-not-focus）。
                _exempt_member = rooms[room_id]["members"].get(user_id) or {}
                _exempt_now_ms = _now_ms()
                if _intent_within_exemption(int(_exempt_member.get("exempt_window_until_ms", 0) or 0), _exempt_now_ms):
                    print(f"[LOG_DEVIATION] exempted by intent user={user_id} room={room_id}")
                    continue
                # 帶出 App 點餐（付款、LINE 點餐）的時間內不算分心
                if _ordering.within_order_trip(_exempt_member, _exempt_now_ms):
                    print(f"[LOG_DEVIATION] exempted by ordering trip user={user_id} room={room_id}")
                    continue
                # 專心上課的老師：可以自由用手機，不算分心（老師不計分）
                if _att.is_class_teacher(rooms[room_id], user_id):
                    print(f"[LOG_DEVIATION] ignored for class teacher user={user_id} room={room_id}")
                    continue
                # 讀書會番茄鐘的休息時段：全場都可以用手機
                if _study.on_break(rooms[room_id], _exempt_now_ms):
                    print(f"[LOG_DEVIATION] exempted by study break user={user_id} room={room_id}")
                    continue
                # 主持人開放使用手機中：全場都不算分心
                if _phone.is_open(rooms[room_id], _exempt_now_ms):
                    print(f"[LOG_DEVIATION] exempted by phone open user={user_id} room={room_id}")
                    continue

                # 前端回到 App 時一次補報離開期間的分心次數（count）。每筆都收，但次數不能超過
                # 「距離上次回報經過幾個寬限時間 + 1」；以前是間隔太近就整筆丟掉，連續跳出去會漏記。
                now_ms = _now_ms()
                member = rooms[room_id]["members"].get(user_id) or {}
                count = _att.cap_deviation_count(
                    data.get("count", 1), now_ms, int(member.get("last_deviation_ms", 0) or 0),
                    int(rooms[room_id].get("active_started_ms", 0) or 0),
                    _phone.grace_sec(rooms[room_id].get("difficulty", "M")) * 1000,
                )
                if user_id in rooms[room_id]["members"]:
                    rooms[room_id]["members"][user_id]["last_deviation_ms"] = now_ms
                # members 記「這一段」的分心（畫面用，加回後從 0 開始）；all_participants 記計分用的累計。
                # 同時中斷該用戶的連續專注 → 更新其最長專注時間（只加分用）
                try:   # 這批分心第一次發生的時間（前端用伺服器時間換算後送來；約會的「誰先拿起手機」用）
                    _dev_at = int(data.get("at_ms")) if data.get("at_ms") else None
                except (TypeError, ValueError):
                    _dev_at = None
                user_deviations, _ = _att.record_deviation(rooms[room_id], user_id, count, now_ms, _dev_at)

                try:
                    db.collection("rooms").document(room_id).update({
                        "deviations": firestore.Increment(count),
                        f"members.{user_id}.deviations": firestore.Increment(count),
                        f"all_participants.{user_id}.deviations": firestore.Increment(count),
                    })
                except Exception as e:
                    print(f"Error logging deviation in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "DEVIATION_RECORDED",
                    "user_id": user_id,
                    "user_deviations": user_deviations,
                    "total_deviations": rooms[room_id]["deviations"]
                })

            # 6.5 宣告意圖 → 開一段放寬窗口（此期間離開不算分心）。前端按鈕之後才接。
            elif action == "DECLARE_INTENT":
                if rooms[room_id].get("status") != "ACTIVE":
                    continue
                if rooms[room_id].get("mode") in ("QA_GAME", "TABOO_GAME"):
                    continue
                _di_ctx = rooms[room_id].get("context", "general")
                _di_diff = rooms[room_id].get("difficulty", "M")
                _di_budget = _intent_budget(_di_ctx)
                _di_window = _intent_window_sec(_di_diff, _di_ctx)
                _di_now = _now_ms()
                _di_member = rooms[room_id]["members"].get(user_id) or {}
                _di_used = int(_di_member.get("exempt_count_used", 0) or 0)
                _di_last = int(_di_member.get("exempt_last_declared_ms", 0) or 0)
                _di_ok, _di_reason = _intent_can_declare(_di_used, _di_last, _di_now, _di_budget)
                if _di_ok and (_phone.is_open(rooms[room_id], _di_now) or _study.on_break(rooms[room_id], _di_now)):
                    _di_ok, _di_reason = False, "現在大家都可以用手機，不用暫離"
                if not _di_ok:
                    await websocket.send_text(json.dumps({
                        "type": "INTENT_REJECTED", "reason": _di_reason,
                    }))
                    continue
                rooms[room_id]["members"][user_id]["exempt_count_used"] = _di_used + 1
                rooms[room_id]["members"][user_id]["exempt_last_declared_ms"] = _di_now
                rooms[room_id]["members"][user_id]["exempt_window_until_ms"] = _di_now + _di_window * 1000
                rooms[room_id]["members"][user_id]["exempt_active_since_ms"] = 0
                rooms[room_id]["members"][user_id]["exempt_ext_from_ms"] = 0
                await websocket.send_text(json.dumps({
                    "type": "INTENT_GRANTED",
                    "window_sec": _di_window,
                    "remaining": max(0, _di_budget - (_di_used + 1)),
                }))

            # 6.6 主持人開放使用手機（開會、上課）：全場這段時間離開 App 都不算分心
            elif action in ("OPEN_PHONES", "CLOSE_PHONES"):
                if rooms[room_id].get("status") != "ACTIVE":
                    continue
                _po_room = rooms[room_id]
                _po_now = _now_ms()
                _po_host = _att.acting_host(_po_room)
                if action == "OPEN_PHONES":
                    _po_minutes = data.get("minutes") or 0
                    try:
                        _po_minutes = int(_po_minutes)
                    except (TypeError, ValueError):
                        _po_minutes = -1
                    _po_ok, _po_reason = _phone.can_open(_po_room, user_id, _po_host, _po_minutes, _po_now)
                elif action == "CLOSE_PHONES":
                    _po_ok, _po_reason = _phone.can_close(_po_room, user_id, _po_host, _po_now)
                if not _po_ok:
                    await websocket.send_text(json.dumps({"type": "ACTION_REJECTED", "reason": _po_reason}))
                    continue
                if action == "OPEN_PHONES":
                    # 上一次「開放到結束」結束後一直沒回來的人：先補算兩次開放之間的那段
                    for _gap_uid, _gap_n in _phone.open_phones(_po_room, user_id, _po_minutes, _po_now).items():
                        await _record_deviations(room_id, _gap_uid, _gap_n, _po_now)
                else:
                    _phone.close_phones(_po_room, _po_now)
                print(f"[{action}] room={room_id} by={user_id} state={_po_room.get('phone_open')}")
                try:
                    db.collection("rooms").document(room_id).update({"phone_open": _po_room.get("phone_open")})
                except Exception as e:
                    print(f"Error saving phone_open in Firestore: {e}")
                await manager.broadcast_to_room(room_id, {"type": "ROOM_UPDATE", "room_state": _po_room})

            # 6.7 旅行：投票「休息一下」／「結束休息」（在場一半以上就成立；最長 30 分鐘）
            elif action == "REST_VOTE" or action == "REST_END_VOTE":
                if rooms[room_id].get("status") != "ACTIVE":
                    continue
                _rv_room = rooms[room_id]
                _rv_now = _now_ms()
                if action == "REST_VOTE":
                    _rv_ok, _rv_reason, _rv_result = _phone.rest_vote(_rv_room, user_id, _rv_now)
                elif action == "REST_END_VOTE":
                    _rv_ok, _rv_reason, _rv_result = _phone.rest_end_vote(_rv_room, user_id, _rv_now)
                if not _rv_ok:
                    await websocket.send_text(json.dumps({"type": "ACTION_REJECTED", "reason": _rv_reason}))
                    continue
                for _gap_uid, _gap_n in (_rv_room.pop("_rest_gap", None) or {}).items():
                    await _record_deviations(room_id, _gap_uid, _gap_n, _rv_now)
                print(f"[{action}] room={room_id} user={user_id} result={_rv_result}")
                try:
                    db.collection("rooms").document(room_id).update({
                        "phone_open": _rv_room.get("phone_open"),
                        "rest_votes": _rv_room.get("rest_votes", []),
                        "rest_end_votes": _rv_room.get("rest_end_votes", []),
                    })
                except Exception as e:
                    print(f"Error saving rest vote in Firestore: {e}")
                await manager.broadcast_to_room(room_id, {"type": "ROOM_UPDATE", "room_state": _rv_room})

            # 6.8 讀書會問題板：寫下卡住的問題（全組看得到）、解決了打勾（任何人都能勾）
            elif action == "ADD_QUESTION" or action == "TOGGLE_QUESTION":
                if rooms[room_id].get("status") != "ACTIVE":
                    continue
                _q_room = rooms[room_id]
                if action == "ADD_QUESTION":
                    _q_nick = (_q_room["members"].get(user_id) or {}).get("nickname", "")
                    _q_ok, _q_reason = _study.add_question(_q_room, user_id, _q_nick, data.get("text"), _now_ms(),
                                                           uuid.uuid4().hex[:10], data.get("image_id"))
                elif action == "TOGGLE_QUESTION":
                    _q_ok, _q_reason = _study.toggle_question(_q_room, str(data.get("id") or ""))
                if not _q_ok:
                    await websocket.send_text(json.dumps({"type": "ACTION_REJECTED", "reason": _q_reason}))
                    continue
                try:
                    db.collection("rooms").document(room_id).update({
                        "questions": _q_room.get("questions", []),
                        "question_images": _q_room.get("question_images", {}),
                    })
                except Exception as e:
                    print(f"Error saving study questions in Firestore: {e}")
                await manager.broadcast_to_room(room_id, {"type": "ROOM_UPDATE", "room_state": _q_room})

            # 7. 房主發起關鍵字遊戲 (Taboo Game)
            elif action == "START_TABOO_GAME":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[START_TABOO_GAME] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue

                rooms[room_id]["mode"] = "TABOO_GAME"
                rooms[room_id]["gameState"] = "playing"

                try:
                    db.collection("rooms").document(room_id).update({
                        "mode": "TABOO_GAME",
                        "gameState": "playing"
                    })
                except Exception as e:
                    print(f"Error updating taboo state in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "TABOO_STARTED"
                })

            # 8. 房主結束關鍵字遊戲
            elif action == "END_TABOO_GAME":
                if _att.acting_host(rooms[room_id]) != user_id:
                    print(f"[END_TABOO_GAME] rejected: user={user_id} is not host of room {room_id} (host_uid/acting)")
                    continue

                rooms[room_id]["mode"] = "ACTIVE"
                rooms[room_id]["gameState"] = "idle"

                try:
                    db.collection("rooms").document(room_id).update({
                        "mode": "ACTIVE",
                        "gameState": "idle"
                    })
                except Exception as e:
                    print(f"Error resetting taboo state in Firestore: {e}")

                await manager.broadcast_to_room(room_id, {
                    "type": "TABOO_ENDED"
                })

    except WebSocketDisconnect:
        # 同一人重連時舊連線可能比新連線晚關；這時不能把新連線的登記與狀態蓋掉
        if manager.active_connections.get(user_id) is not websocket:
            return
        manager.disconnect(user_id)
        if room_id in rooms and user_id in rooms[room_id]["members"]:
            room_status = rooms[room_id].get("status", "WAITING")
            member_state = rooms[room_id]["members"][user_id].get("state")

            if member_state == _att.STATE_LEFT:
                return   # 已離開聚會的人關連線，不用再通知
            if room_status in ("ACTIVE", "SYNCING", "ENDED"):
                # 聚會進行中/已結束：只標記斷線狀態，保留成員資料以確保紀錄完整
                # （鎖螢幕專心時 App 被系統暫停也會斷線，所以斷線不等於離開）
                _att.mark_disconnected(rooms[room_id], user_id)
                try:
                    db.collection("rooms").document(room_id).update({
                        f"members.{user_id}.state": "DISCONNECTED"
                    })
                except Exception as e:
                    print(f"Error updating member disconnect state in Firestore: {e}")
            else:
                # WAITING 階段：直接移除成員
                del rooms[room_id]["members"][user_id]
                try:
                    db.collection("rooms").document(room_id).update({
                        f"members.{user_id}": firestore.DELETE_FIELD
                    })
                except Exception as e:
                    print(f"Error removing member from Firestore: {e}")

            await manager.broadcast_to_room(room_id, {
                "type": "ROOM_UPDATE",
                "room_state": rooms[room_id]
            })


if __name__ == "__main__":
    import uvicorn
    # 雲端環境會給一個 PORT 環境變數，如果沒有就預設用 8080
    port = int(os.environ.get("PORT", 8080))
    # 拿掉 reload=True，正式環境不需要熱重載
    uvicorn.run("main:app", host="0.0.0.0", port=port)
