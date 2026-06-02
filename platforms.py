"""ارسال پست به تلگرام، بله و روبیکا."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

_SESSION = requests.Session()
_ig_client = None
_ig_lock = threading.Lock()

# ── تلگرام ──────────────────────────────────────────────────────────────────

TELEGRAM_API = "https://api.telegram.org/bot"
TELEGRAM_FILE_API = "https://api.telegram.org/file/bot"

TG_MEDIA_METHODS = {
    "photo": ("sendPhoto", "photo"),
    "video": ("sendVideo", "video"),
    "audio": ("sendAudio", "audio"),
    "voice": ("sendVoice", "voice"),
    "document": ("sendDocument", "document"),
}


def get_telegram_file_url(token: str, file_id: str) -> str:
    response = requests.get(
        f"{TELEGRAM_API}{token}/getFile",
        params={"file_id": file_id},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise ValueError(data.get("description", "getFile failed"))
    return f"{TELEGRAM_FILE_API}{token}/{data['result']['file_path']}"


# ── بله ─────────────────────────────────────────────────────────────────────

BALE_API = "https://tapi.bale.ai/bot"
BALE_MEDIA_METHODS = {
    "photo": ("sendPhoto", "photo"),
    "video": ("sendVideo", "video"),
    "audio": ("sendAudio", "audio"),
    "document": ("sendDocument", "document"),
}
AUDIO_EXTENSIONS = {
    ".mp3", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".opus",
    ".aac", ".wma", ".amr", ".aiff", ".aif", ".mp2", ".mp1", ".mid", ".midi",
}


def _parse_api_response(response) -> dict:
    try:
        data = response.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        text = (response.text or "").strip()
        if text:
            print(f"[api] non-json response ({response.status_code}): {text[:200]}")
        return {}


def _is_bale_ok(response, result: dict) -> bool:
    if response.status_code not in (200, 201, 204):
        return False
    if not result:
        return True
    ok = result.get("ok")
    if ok is True or ok == "true" or ok == 1:
        return True
    if ok is False or ok == "false" or ok == 0:
        return False
    payload = result.get("result")
    if isinstance(payload, dict) and payload.get("message_id") is not None:
        return True
    if result.get("message_id") is not None:
        return True
    if result.get("status") in ("OK", "Success", "success"):
        return True
    return response.status_code in (200, 201)


def get_bale_file_path(token: str, file_id: str) -> str:
    response = _SESSION.get(
        f"{BALE_API}{token}/getFile",
        params={"file_id": file_id},
        timeout=30,
    )
    data = response.json()
    if not data.get("ok"):
        raise ValueError(data.get("description", "getFile failed"))
    file_path = data["result"]["file_path"]
    content = _SESSION.get(f"https://tapi.bale.ai/file/bot{token}/{file_path}", timeout=120).content
    suffix = os.path.splitext(file_path)[1] or ".bin"
    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    temp_file.write(content)
    temp_file.close()
    return temp_file.name


def _safe_remove(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def download_file(source: str, telegram_token: str | None = None) -> tuple[str, str, bool]:
    """مسیر فایل، نام فایل، و اینکه آیا فایل موقت ساخته شده و باید پاک شود."""
    if os.path.isfile(source):
        return source, os.path.basename(source) or "file.bin", False

    if source.startswith(("http://", "https://")):
        url = source
    else:
        if not telegram_token:
            raise ValueError("telegram_token is required for Telegram file_id")
        url = get_telegram_file_url(telegram_token, source)

    response = _SESSION.get(url, timeout=120)
    response.raise_for_status()
    parsed = urlparse(url)
    filename = os.path.basename(parsed.path) or "file.bin"
    if not os.path.splitext(filename)[1]:
        content_type = response.headers.get("Content-Type", "application/octet-stream").split(";")[0]
        extension = mimetypes.guess_extension(content_type) or ".bin"
        filename = f"file{extension}"

    temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1] or ".bin")
    temp_file.write(response.content)
    temp_file.close()
    return temp_file.name, filename, True


def _load_media_bytes(source: str, telegram_token: str | None = None) -> tuple[bytes, str, str | None]:
    """خواندن بایت‌های مدia. مسیر برگشتی فقط برای فایل‌های موقتِ ساخته‌شده است."""
    if os.path.isfile(source):
        with open(source, "rb") as media_file:
            return media_file.read(), os.path.basename(source) or "file.bin", None

    temp_path, filename, owned = download_file(source, telegram_token)
    with open(temp_path, "rb") as media_file:
        data = media_file.read()
    return data, filename, temp_path if owned else None


def _reply_markup_payload(reply_markup) -> dict | None:
    if reply_markup is None:
        return None
    if isinstance(reply_markup, dict):
        return reply_markup
    if hasattr(reply_markup, "to_dict"):
        return reply_markup.to_dict()
    if hasattr(reply_markup, "to_json"):
        return json.loads(reply_markup.to_json())
    return None


def send_telegram(
    token: str,
    channel_id: str,
    text: str,
    *,
    photo=None,
    video=None,
    audio=None,
    voice=None,
    document=None,
    reply_markup=None,
) -> tuple[bool, dict | None]:
    if not token:
        return False, None

    base_url = f"{TELEGRAM_API}{token}/"
    media_key = None
    media_source = None
    if photo:
        media_key, media_source = "photo", photo
    elif video:
        media_key, media_source = "video", video
    elif voice:
        media_key, media_source = "voice", voice
    elif audio:
        media_key, media_source = "audio", audio
    elif document:
        media_key, media_source = "document", document

    owned_path = None
    try:
        markup = _reply_markup_payload(reply_markup)

        if media_source:
            file_data, filename, owned_path = _load_media_bytes(media_source, token)
            method, field_name = TG_MEDIA_METHODS[media_key]
            data: dict[str, Any] = {"chat_id": channel_id}
            if text:
                data["caption"] = text
            if markup:
                data["reply_markup"] = json.dumps(markup)
            buffer = BytesIO(file_data)
            response = _SESSION.post(
                f"{base_url}{method}",
                data=data,
                files={field_name: (filename, buffer)},
                timeout=180,
            )
        else:
            payload: dict[str, Any] = {"chat_id": channel_id, "text": text}
            if markup:
                payload["reply_markup"] = markup
            response = _SESSION.post(f"{base_url}sendMessage", json=payload, timeout=120)

        result = response.json()
        if response.status_code == 200 and result.get("ok"):
            msg = result.get("result") or {}
            return True, {
                "message_id": msg.get("message_id"),
                "has_media": bool(media_source),
                "media_type": media_key,
            }
        print(f"❌ خطا در تلگرام: {result}")
        return False, None
    except Exception as exc:
        print(f"خطا در ارسال به تلگرام: {exc}")
        return False, None
    finally:
        _safe_remove(owned_path)


def _ensure_audio_filename(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext in AUDIO_EXTENSIONS:
        return filename
    base = os.path.splitext(filename)[0] or "audio"
    return f"{base}.mp3"


def _guess_audio_mime(filename: str) -> str:
    mime, _ = mimetypes.guess_type(filename)
    if mime and mime.startswith("audio/"):
        return mime
    ext = os.path.splitext(filename)[1].lower()
    mapping = {
        ".mp3": "audio/mpeg",
        ".m4a": "audio/mp4",
        ".wav": "audio/wav",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".oga": "audio/ogg",
        ".opus": "audio/opus",
        ".aac": "audio/aac",
        ".wma": "audio/x-ms-wma",
        ".amr": "audio/amr",
        ".aiff": "audio/aiff",
        ".aif": "audio/aiff",
    }
    return mapping.get(ext, "audio/mpeg")


def _bale_message_id(result: dict) -> Any:
    payload = result.get("result") if isinstance(result.get("result"), dict) else result
    if isinstance(payload, dict):
        return payload.get("message_id")
    return result.get("message_id")


def _rubika_message_id(result: dict) -> Any:
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    return data.get("message_id")


def send_bale(
    chat_id: str,
    text: str,
    *,
    bot_token: str | None = None,
    reply_markup: dict | None = None,
    photo: str | None = None,
    video: str | None = None,
    audio: str | None = None,
    voice: str | None = None,
    document: str | None = None,
    telegram_token: str | None = None,
) -> tuple[bool, Any]:
    if not bot_token:
        return False, "توکن بله تنظیم نشده است"

    base_url = f"{BALE_API}{bot_token}/"
    media_key = None
    media_source = None
    if photo:
        media_key, media_source = "photo", photo
    elif video:
        media_key, media_source = "video", video
    elif voice:
        media_key, media_source = "audio", voice
    elif audio:
        media_key, media_source = "audio", audio
    elif document:
        media_key, media_source = "document", document

    temp_path = None
    try:
        if media_source:
            file_data, filename, temp_path = _load_media_bytes(media_source, telegram_token)
            if media_key == "audio":
                filename = _ensure_audio_filename(filename)

            data: dict[str, Any] = {"chat_id": chat_id}
            if text:
                data["caption"] = text
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)

            methods_to_try = [media_key]
            if media_key == "audio":
                methods_to_try.append("document")

            response = None
            result: dict = {}
            for attempt_key in methods_to_try:
                method, field_name = BALE_MEDIA_METHODS[attempt_key]
                mime = _guess_audio_mime(filename) if attempt_key == "audio" else None
                buffer = BytesIO(file_data)
                file_tuple = (filename, buffer, mime) if mime else (filename, buffer)
                response = _SESSION.post(
                    f"{base_url}{method}",
                    data=data,
                    files={field_name: file_tuple},
                    timeout=180,
                )
                result = _parse_api_response(response)
                if _is_bale_ok(response, result):
                    return True, result
        else:
            payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            response = _SESSION.post(f"{base_url}sendMessage", json=payload, timeout=120)
            result = _parse_api_response(response)
            if _is_bale_ok(response, result):
                return True, result
            response = _SESSION.post(f"{base_url}sendMessage", data=payload, timeout=120)
            result = _parse_api_response(response)

        if response is not None and _is_bale_ok(response, result):
            return True, result
        print(f"❌ خطا در بله: status={getattr(response, 'status_code', '?')} body={result}")
        return False, result
    except Exception as exc:
        print(f"❌ خطا در ارسال به بله: {exc}")
        return False, str(exc)
    finally:
        _safe_remove(temp_path)


# ── روبیکا ──────────────────────────────────────────────────────────────────

RUBIKA_API = "https://botapi.rubika.ir/v3"
RUBIKA_FILE_TYPES = {"photo": "Image", "video": "Video", "audio": "Music", "document": "File"}


def _rubika_post(token: str, method: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    started = time.time()
    response = _SESSION.post(f"{RUBIKA_API}/{token}/{method}", json=payload, timeout=timeout)
    print(f"[rubika] {method} took {time.time() - started:.1f}s")
    try:
        return response.json()
    except ValueError:
        return {"status": "ERROR", "detail": response.text}


def _guess_mime(filename: str, file_type: str) -> str:
    mime, _ = mimetypes.guess_type(filename)
    if mime:
        return mime
    defaults = {"Image": "image/jpeg", "Video": "video/mp4", "Music": "audio/mpeg", "File": "application/octet-stream"}
    return defaults.get(file_type, "application/octet-stream")


def _rubika_upload(token: str, file_type: str, source: str, telegram_token: str | None) -> tuple[str | None, dict]:
    request_result = _rubika_post(token, "requestSendFile", {"type": file_type})
    if request_result.get("status") != "OK":
        return None, request_result
    upload_url = request_result.get("data", {}).get("upload_url")
    if not upload_url:
        return None, {"status": "ERROR", "detail": "upload_url not found"}

    temp_path = None
    try:
        file_data, filename, temp_path = _load_media_bytes(source, telegram_token)
        if file_type == "Image" and not filename.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
            filename = f"{os.path.splitext(filename)[0] or 'photo'}.jpg"
        mime_type = _guess_mime(filename, file_type)
        upload_response = _SESSION.post(
            upload_url,
            files={"file": (filename, file_data, mime_type)},
            timeout=300,
        )
        try:
            upload_result = upload_response.json()
        except ValueError:
            return None, {"status": "ERROR", "detail": upload_response.text[:300]}
        if upload_result.get("status") != "OK":
            return None, upload_result
        file_id = upload_result.get("data", {}).get("file_id")
        if not file_id:
            return None, {"status": "ERROR", "detail": "file_id not found after upload"}
        return file_id, upload_result
    finally:
        _safe_remove(temp_path)


def send_rubika(
    token: str,
    chat_id: str,
    text: str,
    *,
    photo: str | None = None,
    video: str | None = None,
    audio: str | None = None,
    voice: str | None = None,
    document: str | None = None,
    telegram_token: str | None = None,
) -> tuple[bool, Any]:
    if not token:
        return False, "توکن روبیکا تنظیم نشده است"

    normalized_chat_id = str(chat_id).strip().lstrip("@")
    media_source = photo or video or voice or audio or document

    if media_source:
        media_key = (
            "photo" if photo else
            "video" if video else
            "audio" if (voice or audio) else
            "document"
        )
        source = photo or video or voice or audio or document
        file_type = RUBIKA_FILE_TYPES[media_key]
        file_id, upload_info = _rubika_upload(token, file_type, source, telegram_token)
        if not file_id:
            print(f"❌ خطا در آپلود فایل روبیکا: {upload_info}")
            return False, upload_info
        payload: dict[str, Any] = {"chat_id": normalized_chat_id, "file_id": file_id, "text": text or ""}
        result = _rubika_post(token, "sendFile", payload)
    else:
        result = _rubika_post(token, "sendMessage", {"chat_id": normalized_chat_id, "text": text})

    if result.get("status") == "OK":
        return True, {
            "message_id": _rubika_message_id(result),
            "has_media": bool(media_source),
            "media_type": media_key if media_source else None,
        }
    print(f"❌ خطا در روبیکا: {result}")
    return False, None


# ── واتساپ (Web — ورود با کد لینک) ───────────────────────────────────────────

_wa_manager = None
_wa_manager_lock = threading.Lock()


def _wa_status_file(session_dir: Path) -> Path:
    return session_dir / "status.json"


def _write_wa_status(session_dir: Path, connected: bool) -> None:
    session_dir.mkdir(exist_ok=True)
    payload = {"connected": connected, "at": time.time(), "pid": os.getpid()}
    with open(_wa_status_file(session_dir), "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _read_wa_status_connected(session_dir: Path) -> bool:
    path = _wa_status_file(session_dir)
    if not path.is_file():
        return False
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return bool(data.get("connected"))
    except Exception:
        return False


def _wa_is_master_process() -> bool:
    return os.environ.get("WA_MASTER") == "1"


def normalize_wa_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("0") and len(digits) >= 10:
        digits = "98" + digits[1:]
    return digits


_normalize_wa_phone = normalize_wa_phone


class WhatsAppWebManager:
    def __init__(self, session_dir: Path):
        self.session_dir = session_dir
        self.session_dir.mkdir(exist_ok=True)
        self.session_name = str(self.session_dir / "wa_session")
        self.client = None
        self.connected = False
        self.paired = False
        self.login_running = False
        self.last_error: str | None = None
        self._pair_code: str | None = None
        self._pair_code_version = 0
        self._login_phone: str | None = None
        self._send_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._connected_event = threading.Event()

    def is_connected(self) -> bool:
        if self.connected and self.client is not None:
            return True
        cl = self.client
        if cl is not None and getattr(cl, "connected", False):
            self.connected = True
            return True
        return False

    def is_paired(self) -> bool:
        return self.paired

    def get_pair_code(self) -> str | None:
        return self._pair_code

    def get_pair_code_version(self) -> int:
        return self._pair_code_version

    def wait_until_connected(self, timeout: float) -> bool:
        if self.is_connected():
            return True
        return self._connected_event.wait(timeout=timeout)

    def start_login(self, phone: str | None = None) -> bool:
        if not _wa_is_master_process():
            return False
        with _wa_manager_lock:
            if self.is_connected():
                return True
            if self.login_running:
                return True
            self.login_running = True
            self.connected = False
            self.paired = False
            self.last_error = None
            self._pair_code = None
            self._pair_code_version = 0
            self._login_phone = normalize_wa_phone(phone) if phone else None
            self._connected_event.clear()
            self._thread = threading.Thread(
                target=self._run_client,
                args=(self._login_phone,),
                daemon=True,
            )
            self._thread.start()
            return True

    def wait_for_pair_code(self, timeout: float) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._pair_code:
                return self._pair_code
            if self.is_connected():
                return self._pair_code
            time.sleep(0.3)
        return self._pair_code

    def _store_pair_code(self, code: str) -> None:
        code = (code or "").strip().replace("-", "").replace(" ", "")
        if not code:
            return
        display = code
        if len(code) == 8 and code.isalnum():
            display = f"{code[:4]}-{code[4:]}"
        with self._send_lock:
            if display != self._pair_code:
                self._pair_code = display
                self._pair_code_version += 1
                print(f"[whatsapp] pair code ready: {display}")

    def _fetch_pair_code_loop(self, client, phone: str) -> None:
        retryable = ("nil", "not found", "timeout", "connect")
        for _ in range(180):
            if self.is_connected() or self._pair_code:
                return
            try:
                code = client.PairPhone(phone, True)
                if code:
                    self._store_pair_code(code)
                    return
            except Exception as exc:
                err = str(exc).lower()
                if any(token in err for token in retryable):
                    time.sleep(0.5)
                    continue
                self.last_error = str(exc)
                self._connected_event.set()
                print(f"[whatsapp] pair phone error: {exc}")
                return
            time.sleep(0.5)
        if not self._pair_code:
            self.last_error = (
                "کد اتصال دریافت نشد. اتصال سرور به web.whatsapp.com را بررسی کنید."
            )
            self._connected_event.set()

    def _run_client(self, phone: str | None) -> None:
        try:
            from neonize.client import NewClient
            from neonize.events import ConnectedEv, DisconnectedEv, PairStatusEv
            from neonize.proto.Neonize_pb2 import PairStatus

            client = NewClient(self.session_name)

            @client.qr
            def _ignore_qr(_client, _qr_data: bytes):
                pass

            @client.event.paircode
            def on_pair_code(_cl, code: str, connected: bool):
                if connected:
                    self.paired = True
                    return
                self._store_pair_code(code)

            @client.event(PairStatusEv)
            def on_pair(cl, evt):
                if evt.Status == PairStatus.SUCCESS:
                    self.paired = True
                    self.client = cl
                    print("[whatsapp] pair success — waiting for sync")

            @client.event(ConnectedEv)
            def on_connected(cl, _evt):
                self.client = cl
                self.connected = True
                self.paired = True
                self.login_running = False
                self._connected_event.set()
                _write_wa_status(self.session_dir, True)
                print("[whatsapp] connected")

            @client.event(DisconnectedEv)
            def on_disconnected(_cl, _evt):
                self.connected = False
                self.paired = False
                self.client = None
                self._connected_event.clear()
                _write_wa_status(self.session_dir, False)
                print("[whatsapp] disconnected")

            self.client = client

            if phone:
                def _connect_worker():
                    try:
                        client.connect()
                    except Exception as exc:
                        if not self.last_error:
                            self.last_error = f"خطای اتصال: {exc}"
                        self.login_running = False
                        self._connected_event.set()
                        print(f"[whatsapp] connect error: {exc}")

                threading.Thread(target=_connect_worker, name="wa-connect", daemon=True).start()
                self._fetch_pair_code_loop(client, phone)
            else:
                client.connect()
        except Exception as exc:
            self.last_error = str(exc)
            self.login_running = False
            self.connected = False
            self.paired = False
            self._connected_event.set()
            print(f"[whatsapp] login error: {exc}")

    def logout(self) -> None:
        self.connected = False
        self.paired = False
        self.client = None
        self.login_running = False
        self._pair_code = None
        self._pair_code_version = 0
        self._login_phone = None
        self._connected_event.set()
        for pattern in ("*.db", "*.sqlite", "*.sqlite3"):
            for path in self.session_dir.glob(pattern):
                _safe_remove(str(path))
        legacy_qr = self.session_dir / "whatsapp_qr.png"
        if legacy_qr.is_file():
            _safe_remove(str(legacy_qr))
        _write_wa_status(self.session_dir, False)

    def _resolve_jid(self, recipient: str):
        from neonize.utils import build_jid

        raw = (recipient or "").strip()
        if "@g.us" in raw:
            user = raw.split("@", 1)[0]
            return build_jid(user, server="g.us")
        if "@s.whatsapp.net" in raw:
            user = raw.split("@", 1)[0]
            return build_jid(user)
        if "@newsletter" in raw:
            user = raw.split("@", 1)[0]
            return build_jid(user, server="newsletter")
        digits = re.sub(r"\D", "", raw)
        return build_jid(digits)

    def send(
        self,
        to: str,
        text: str,
        *,
        photo=None,
        video=None,
        audio=None,
        voice=None,
        document=None,
        telegram_token: str | None = None,
    ) -> tuple[bool, dict | None]:
        if not self.is_connected():
            return False, None

        media_key = None
        media_source = None
        if photo:
            media_key, media_source = "photo", photo
        elif video:
            media_key, media_source = "video", video
        elif voice:
            media_key, media_source = "voice", voice
        elif audio:
            media_key, media_source = "audio", audio
        elif document:
            media_key, media_source = "document", document

        owned_path = None
        try:
            jid = self._resolve_jid(to)
            with self._send_lock:
                if media_source:
                    file_data, filename, owned_path = _load_media_bytes(media_source, telegram_token)
                    temp_path = owned_path
                    if not temp_path:
                        suffix = {
                            "photo": ".jpg", "video": ".mp4", "audio": ".mp3",
                            "voice": ".ogg", "document": ".bin",
                        }.get(media_key, ".bin")
                        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
                        temp_file.write(file_data)
                        temp_file.close()
                        temp_path = temp_file.name
                        owned_path = temp_path

                    caption = (text or "")[:1024] or None
                    if media_key == "photo":
                        self.client.send_image(jid, temp_path, caption=caption)
                    elif media_key == "video":
                        self.client.send_video(jid, temp_path, caption=caption)
                    elif media_key in ("audio", "voice"):
                        self.client.send_audio(jid, temp_path, caption=caption)
                    else:
                        self.client.send_document(jid, temp_path, caption=caption)
                else:
                    self.client.send_message(jid, text=text or "")

            return True, {
                "message_id": f"wa_{int(time.time())}",
                "has_media": bool(media_source),
                "media_type": media_key,
            }
        except Exception as exc:
            print(f"[whatsapp] send error: {exc}")
            return False, None
        finally:
            _safe_remove(owned_path)


def get_whatsapp_manager(session_dir: Path) -> WhatsAppWebManager:
    global _wa_manager
    with _wa_manager_lock:
        if _wa_manager is None:
            _wa_manager = WhatsAppWebManager(session_dir)
        return _wa_manager


def whatsapp_is_configured(config: dict) -> bool:
    return bool((config.get("whatsapp") or {}).get("enabled"))


def whatsapp_is_connected(session_dir: Path) -> bool:
    manager = get_whatsapp_manager(session_dir)
    if manager.is_connected():
        return True
    if _wa_is_master_process():
        return False
    return _read_wa_status_connected(session_dir)


def start_whatsapp_login(session_dir: Path, phone: str | None = None) -> bool:
    return get_whatsapp_manager(session_dir).start_login(phone)


def whatsapp_runs_in_this_process() -> bool:
    return _wa_is_master_process()


def logout_whatsapp(session_dir: Path) -> None:
    global _wa_manager
    with _wa_manager_lock:
        if _wa_manager is not None:
            _wa_manager.logout()
        _wa_manager = None


def send_whatsapp(
    to: str,
    text: str,
    config: dict,
    *,
    channel: dict | None = None,
    photo=None,
    video=None,
    audio=None,
    voice=None,
    document=None,
    telegram_token: str | None = None,
    session_dir: Path | None = None,
) -> tuple[bool, dict | None]:
    if session_dir is None:
        return False, None
    manager = get_whatsapp_manager(session_dir)
    if not manager.is_connected() and whatsapp_is_configured(config):
        manager.start_login()
        return False, None
    if not manager.is_connected():
        return False, None
    return manager.send(
        to, text,
        photo=photo, video=video, audio=audio, voice=voice, document=document,
        telegram_token=telegram_token,
    )


# ── ویرایش / حذف پیام ───────────────────────────────────────────────────────

def _telegram_api(token: str, method: str, payload: dict) -> tuple[bool, dict]:
    try:
        response = _SESSION.post(f"{TELEGRAM_API}{token}/{method}", json=payload, timeout=120)
        result = response.json()
        if response.status_code == 200 and result.get("ok"):
            return True, result
        print(f"❌ telegram {method}: {result}")
        return False, result
    except Exception as exc:
        print(f"❌ telegram {method}: {exc}")
        return False, {}


def _bale_api(token: str, method: str, payload: dict) -> tuple[bool, dict]:
    try:
        response = _SESSION.post(f"{BALE_API}{token}/{method}", json=payload, timeout=120)
        result = _parse_api_response(response)
        if _is_bale_ok(response, result):
            return True, result
        print(f"❌ bale {method}: {result}")
        return False, result
    except Exception as exc:
        print(f"❌ bale {method}: {exc}")
        return False, {}


def edit_message_on_platform(
    config: dict,
    platform: str,
    channel_id: str,
    message_id,
    text: str,
    *,
    has_media: bool = False,
) -> bool:
    if message_id is None:
        return False

    if platform == "telegram":
        token = config.get("bot_token", "")
        method = "editMessageCaption" if has_media else "editMessageText"
        field = "caption" if has_media else "text"
        ok, _ = _telegram_api(token, method, {"chat_id": channel_id, "message_id": message_id, field: text})
        return ok

    if platform == "bale":
        ch_token = None
        for ch in config.get("channels", []):
            if ch.get("platform") == "bale" and ch.get("channel_id") == channel_id:
                ch_token = ch.get("bot_token")
                break
        token = ch_token or config.get("bale_bot_token", "")
        method = "editMessageCaption" if has_media else "editMessageText"
        field = "caption" if has_media else "text"
        ok, _ = _bale_api(token, method, {"chat_id": channel_id, "message_id": message_id, field: text})
        return ok

    if platform == "rubika":
        token = config.get("rubika_bot_token", "")
        chat_id = str(channel_id).strip().lstrip("@")
        result = _rubika_post(
            token,
            "editMessageText",
            {"chat_id": chat_id, "message_id": str(message_id), "text": text or ""},
        )
        return result.get("status") == "OK"

    return False


def delete_message_on_platform(
    config: dict,
    platform: str,
    channel_id: str,
    message_id,
) -> bool:
    if message_id is None:
        return False

    if platform == "telegram":
        token = config.get("bot_token", "")
        ok, _ = _telegram_api(token, "deleteMessage", {"chat_id": channel_id, "message_id": message_id})
        return ok

    if platform == "bale":
        ch_token = None
        for ch in config.get("channels", []):
            if ch.get("platform") == "bale" and ch.get("channel_id") == channel_id:
                ch_token = ch.get("bot_token")
                break
        token = ch_token or config.get("bale_bot_token", "")
        ok, _ = _bale_api(token, "deleteMessage", {"chat_id": channel_id, "message_id": message_id})
        return ok

    if platform == "rubika":
        token = config.get("rubika_bot_token", "")
        chat_id = str(channel_id).strip().lstrip("@")
        result = _rubika_post(
            token,
            "deleteMessage",
            {"chat_id": chat_id, "message_id": str(message_id)},
        )
        return result.get("status") == "OK"

    return False


def _platform_label(platform: str) -> str:
    return {
        "telegram": "تلگرام",
        "bale": "بله",
        "rubika": "روبیکا",
        "whatsapp": "واتساپ",
    }.get(platform, platform)


def edit_messages_in_channels(config: dict, channel_messages: list, new_text: str) -> list[str]:
    results = []
    for item in channel_messages:
        platform = item.get("platform")
        ok = edit_message_on_platform(
            config,
            platform,
            item.get("channel_id"),
            item.get("message_id"),
            new_text,
            has_media=item.get("has_media", False),
        )
        results.append(f"{_platform_label(platform)}: {'✅' if ok else '❌'}")
    return results


def delete_messages_in_channels(config: dict, channel_messages: list) -> list[str]:
    results = []
    for item in channel_messages:
        platform = item.get("platform")
        ok = delete_message_on_platform(
            config,
            platform,
            item.get("channel_id"),
            item.get("message_id"),
        )
        results.append(f"{_platform_label(platform)}: {'✅' if ok else '❌'}")
    return results


def _bale_send_info(result: dict, has_media: bool, media_type: str | None) -> dict | None:
    message_id = _bale_message_id(result if isinstance(result, dict) else {})
    if message_id is None:
        return None
    return {"message_id": message_id, "has_media": has_media, "media_type": media_type}


def forward_to_all(
    channels: list,
    config: dict,
    *,
    text: str,
    photo=None,
    video=None,
    audio=None,
    voice=None,
    document=None,
    panel_token: str = "",
    session_dir: Path | None = None,
) -> tuple[list[str], list[dict]]:
    tg_token = config.get("bot_token", "")
    bale_token = config.get("bale_bot_token", "")
    rubika_token = config.get("rubika_bot_token", "")
    media_key = (
        "photo" if photo else
        "video" if video else
        "voice" if voice else
        "audio" if audio else
        "document" if document else
        None
    )
    has_media = media_key is not None
    tasks = []
    results = []
    channel_messages: list[dict] = []

    for channel in channels:
        if not channel.get("enabled", True):
            continue
        platform = channel["platform"]
        channel_id = channel["channel_id"]

        if platform == "telegram":
            tasks.append((
                "telegram",
                "تلگرام",
                channel_id,
                lambda cid=channel_id: send_telegram(
                    tg_token, cid, text,
                    photo=photo, video=video, audio=audio, voice=voice, document=document,
                ),
            ))
        elif platform == "rubika":
            tasks.append((
                "rubika",
                "روبیکا",
                channel_id,
                lambda cid=channel_id: send_rubika(
                    rubika_token, cid, text,
                    photo=photo, video=video, audio=audio, voice=voice, document=document,
                    telegram_token=panel_token or tg_token,
                ),
            ))
        elif platform == "bale":
            ch_token = channel.get("bot_token") or bale_token
            if ch_token:
                tasks.append((
                    "bale",
                    "بله",
                    channel_id,
                    lambda cid=channel_id, tok=ch_token: send_bale(
                        cid, text, bot_token=tok,
                        photo=photo, video=video, audio=audio, voice=voice, document=document,
                        telegram_token=panel_token or tg_token,
                    ),
                ))
            else:
                results.append("بله: ⚠️ توکن ندارد")
        elif platform == "whatsapp":
            if not _wa_is_master_process():
                continue
            if whatsapp_is_connected(session_dir):
                tasks.append((
                    "whatsapp",
                    "واتساپ",
                    channel_id,
                    lambda cid=channel_id, ch=channel, sd=session_dir: send_whatsapp(
                        cid, text, config, channel=ch,
                        photo=photo, video=video, audio=audio, voice=voice, document=document,
                        telegram_token=panel_token or tg_token,
                        session_dir=sd,
                    ),
                ))
            else:
                results.append("واتساپ: ⚠️ متصل نیست")

    if not tasks:
        return results or ["هیچ کانال فعالی نیست"], channel_messages

    with ThreadPoolExecutor(max_workers=max(len(tasks), 1)) as executor:
        futures = {
            executor.submit(task): (platform, name, channel_id)
            for platform, name, channel_id, task in tasks
        }
        for future in futures:
            platform, name, channel_id = futures[future]
            try:
                ok, info = future.result()
                results.append(f"{name}: {'✅' if ok else '❌'}")
                if ok and info:
                    if platform == "bale":
                        info = _bale_send_info(info, has_media, media_key)
                    if info and info.get("message_id") is not None:
                        channel_messages.append({
                            "platform": platform,
                            "channel_id": channel_id,
                            "message_id": info["message_id"],
                            "has_media": info.get("has_media", has_media),
                            "media_type": info.get("media_type", media_key),
                        })
            except Exception as exc:
                print(f"خطا در ارسال به {name}: {exc}")
                results.append(f"{name}: ❌")
    return results, channel_messages


# ── اینستاگرام (ورود مستقیم + استوری) ───────────────────────────────────────

def _instagram_settings(config: dict) -> dict:
    return config.get("instagram") or {}


def _instagram_session_file(session_path: Path) -> Path:
    return session_path


def instagram_is_configured(config: dict) -> bool:
    ig = _instagram_settings(config)
    if not ig.get("enabled"):
        return False
    return bool((ig.get("username") or "").strip() and (ig.get("password") or "").strip())


def reset_instagram_client() -> None:
    global _ig_client
    with _ig_lock:
        _ig_client = None


def clear_instagram_session(session_path: Path) -> None:
    reset_instagram_client()
    path = str(session_path)
    if os.path.isfile(path):
        _safe_remove(path)


def _login_instagram_client(
    config: dict,
    session_path: Path,
    verification_code: str | None = None,
) -> tuple[Any | None, str | None]:
    from instagrapi import Client
    from instagrapi.exceptions import TwoFactorRequired, ChallengeRequired, BadPassword

    ig = _instagram_settings(config)
    username = (ig.get("username") or "").strip()
    password = (ig.get("password") or "").strip()
    if not username or not password:
        return None, "نام کاربری یا رمز اینستاگرام تنظیم نشده."

    session_file = _instagram_session_file(session_path)
    client = Client()
    client.delay_range = [1, 3]

    if session_file.is_file():
        try:
            client.load_settings(str(session_file))
            client.login(username, password, verification_code=verification_code)
            client.get_timeline_feed()
            client.dump_settings(str(session_file))
            return client, None
        except TwoFactorRequired:
            if verification_code:
                return None, "کد دو مرحله‌ای نامعتبر است."
            return None, "NEED_2FA"
        except ChallengeRequired:
            return None, "اینستاگرام تأیید امنیتی خواست. از اپ موبایل تأیید کنید و دوباره تلاش کنید."
        except BadPassword:
            clear_instagram_session(session_file)
            return None, "رمز عبور اشتباه است."
        except Exception:
            clear_instagram_session(session_file)

    try:
        client.login(username, password, verification_code=verification_code)
        client.dump_settings(str(session_file))
        return client, None
    except TwoFactorRequired:
        if verification_code:
            return None, "کد دو مرحله‌ای نامعتبر است."
        return None, "NEED_2FA"
    except ChallengeRequired:
        return None, "اینستاگرام تأیید امنیتی خواست. از اپ موبایل تأیید کنید و دوباره تلاش کنید."
    except BadPassword:
        return None, "رمز عبور اشتباه است."
    except Exception as exc:
        return None, str(exc)


def get_instagram_client(
    config: dict,
    session_path: Path,
    verification_code: str | None = None,
    force_relogin: bool = False,
) -> tuple[Any | None, str | None]:
    global _ig_client
    with _ig_lock:
        if _ig_client is not None and not force_relogin and not verification_code:
            return _ig_client, None
        if force_relogin:
            _ig_client = None
        client, err = _login_instagram_client(config, session_path, verification_code)
        if client is not None:
            _ig_client = client
        return client, err


def test_instagram_login(
    config: dict,
    session_path: Path,
    verification_code: str | None = None,
) -> tuple[bool, str]:
    client, err = get_instagram_client(
        config, session_path, verification_code=verification_code, force_relogin=True,
    )
    if client is None:
        return False, err or "ورود ناموفق"
    try:
        profile = client.account_info()
        name = profile.full_name or profile.username
        return True, f"ورود موفق ✅ (@{profile.username} — {name})"
    except Exception as exc:
        return False, str(exc)


def publish_instagram_story(
    local_path: str,
    media_type: str,
    config: dict,
    session_path: Path,
    verification_code: str | None = None,
) -> tuple[bool, str]:
    if not instagram_is_configured(config):
        return False, "اکانت اینستاگرام متصل نیست. از منو «اتصال اینستاگرام» استفاده کنید."

    client, err = get_instagram_client(config, session_path, verification_code=verification_code)
    if client is None:
        if err == "NEED_2FA":
            return False, "NEED_2FA"
        return False, err or "ورود به اینستاگرام ناموفق بود."

    try:
        if media_type == "photo":
            story = client.photo_upload_to_story(local_path)
        else:
            story = client.video_upload_to_story(local_path)
        story_id = getattr(story, "pk", None) or getattr(story, "id", None) or "—"
        return True, f"استوری منتشر شد ✅ (ID: {story_id})"
    except Exception as exc:
        err_text = str(exc)
        if "login" in err_text.lower() or "403" in err_text:
            reset_instagram_client()
            clear_instagram_session(_instagram_session_file(session_path))
        return False, err_text
