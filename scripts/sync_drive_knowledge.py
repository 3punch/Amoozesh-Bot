#!/usr/bin/env python3
"""Fetch the private Drive knowledge document without storing credentials in Git.

The service account only needs read access to the one shared file. The file is
written atomically to an ignored runtime directory; it is never printed to logs.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
MAX_FILE_BYTES = 8 * 1024 * 1024
DEFAULT_PATH = ".state/drive_knowledge.txt"
_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")


class SyncError(RuntimeError):
    """An expected, safe-to-display synchronization error."""


def create_session(service_account_json: str) -> Any:
    """Create a short-lived, read-only session from the Actions secret."""
    try:
        info = json.loads(service_account_json)
    except (TypeError, ValueError) as exc:
        raise SyncError("GOOGLE_SERVICE_ACCOUNT_JSON یک JSON معتبر نیست.") from exc
    if not isinstance(info, dict) or info.get("type") != "service_account":
        raise SyncError("GOOGLE_SERVICE_ACCOUNT_JSON باید کلید یک service account باشد.")
    # Do not allow a credential's token endpoint to be redirected to an arbitrary host.
    if info.get("token_uri") != "https://oauth2.googleapis.com/token":
        raise SyncError("نشانی token_uri در کلید service account معتبر نیست.")
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_info(
            info, scopes=[DRIVE_SCOPE]
        )
        return AuthorizedSession(credentials)
    except Exception as exc:
        # Never log the credential, private key, or an HTTP response body.
        raise SyncError(
            "ساخت نشست Google Drive ناموفق بود؛ کلید service account را بررسی کن."
        ) from exc


def _get(session: Any, url: str, *, params: dict[str, str], stream: bool = False) -> Any:
    try:
        response = session.get(url, params=params, timeout=(10, 90), stream=stream)
    except Exception as exc:
        raise SyncError("ارتباط با Google Drive برقرار نشد؛ بعداً دوباره تلاش کن.") from exc
    if response.status_code != 200:
        status = response.status_code
        response.close()
        raise SyncError(
            f"Google Drive پاسخ HTTP {status} داد؛ دسترسی فایل و فعال بودن Drive API را بررسی کن."
        )
    return response


def download_document(session: Any, file_id: str) -> tuple[str, dict[str, Any]]:
    """Read exactly the configured text file, with a hard size limit."""
    file_id = file_id.strip()
    if not _FILE_ID_RE.fullmatch(file_id):
        raise SyncError("GOOGLE_DRIVE_FILE_ID باید شناسهٔ فایل باشد، نه آدرس کامل آن.")
    url = f"{DRIVE_FILES_URL}/{file_id}"
    response = _get(
        session,
        url,
        params={
            "fields": "id,mimeType,size,modifiedTime,capabilities(canDownload)",
            "supportsAllDrives": "true",
        },
    )
    try:
        metadata = response.json()
    except (TypeError, ValueError) as exc:
        raise SyncError("اطلاعات فایل دریافتی از Google Drive معتبر نیست.") from exc
    finally:
        response.close()

    if not isinstance(metadata, dict) or metadata.get("id") != file_id:
        raise SyncError("شناسهٔ فایل دریافتی با فایل درخواستی مطابقت ندارد.")
    if metadata.get("mimeType") != "text/plain":
        raise SyncError("فایل دانش‌نامه باید یک فایل متنی UTF-8 در Google Drive باشد.")
    if (metadata.get("capabilities") or {}).get("canDownload") is False:
        raise SyncError("service account اجازهٔ دانلود این فایل را ندارد.")
    try:
        size = int(metadata.get("size", 0))
    except (TypeError, ValueError) as exc:
        raise SyncError("اندازهٔ فایل دانش‌نامه معتبر نیست.") from exc
    if size <= 0 or size > MAX_FILE_BYTES:
        raise SyncError("فایل دانش‌نامه خالی است یا از سقف ۸ مگابایت بیشتر است.")

    response = _get(
        session,
        url,
        params={"alt": "media", "supportsAllDrives": "true"},
        stream=True,
    )
    data = bytearray()
    try:
        for part in response.iter_content(chunk_size=64 * 1024):
            if part:
                data.extend(part)
                if len(data) > MAX_FILE_BYTES:
                    raise SyncError("فایل دانش‌نامه از سقف ۸ مگابایت بیشتر است.")
    except SyncError:
        raise
    except Exception as exc:
        raise SyncError("دانلود فایل دانش‌نامه ناتمام ماند.") from exc
    finally:
        response.close()

    if len(data) != size:
        raise SyncError("دانلود فایل دانش‌نامه ناقص بود؛ دوباره تلاش کن.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SyncError("فایل دانش‌نامه UTF-8 معتبر نیست.") from exc
    if not text.strip() or "\x00" in text:
        raise SyncError("فایل دانش‌نامه خالی است یا محتوای متنی معتبر ندارد.")
    if text.lstrip().lower().startswith(("<!doctype html", "<html")):
        raise SyncError("به‌جای دانش‌نامه یک صفحهٔ HTML دریافت شد.")
    return text, metadata


def write_document(path: Path, text: str) -> None:
    """Replace the old file only after the complete new file has been validated."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".drive-", delete=False
        ) as handle:
            tmp_path = Path(handle.name)
            os.chmod(tmp_path, 0o600)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def main() -> int:
    file_id = os.getenv("GOOGLE_DRIVE_FILE_ID", "")
    credentials = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if not file_id or not credentials:
        print(
            "::error::Secrets مربوط به GOOGLE_DRIVE_FILE_ID و GOOGLE_SERVICE_ACCOUNT_JSON لازم‌اند."
        )
        return 1
    path = Path(os.getenv("DRIVE_KNOWLEDGE_PATH", DEFAULT_PATH))
    try:
        session = create_session(credentials)
        text, metadata = download_document(session, file_id)
        write_document(path, text)
    except SyncError as exc:
        print(f"::error::{exc}")
        return 1
    except OSError:
        print("::error::ذخیرهٔ امن فایل دانش‌نامه ناموفق بود.")
        return 1
    finally:
        # Do not leave the JSON in the environment for a child process.
        os.environ.pop("GOOGLE_SERVICE_ACCOUNT_JSON", None)
    print(
        "دانش‌نامهٔ خصوصی دریافت شد؛ "
        f"اندازه: {metadata['size']} بایت، آخرین تغییر: {metadata.get('modifiedTime', 'نامشخص')}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
