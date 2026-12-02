"""구글 드라이브 업로드 — 광고 탐정 승규와 같은 OAuth 키(drive.file 권한) 사용.

캡처 이미지는 공개 쇼핑몰 화면이라 보관함 폴더를 '링크가 있는 사람 보기'로 열어둔다.
그래야 뷰어에서 로그인 없이 바로 이미지가 뜬다.
"""
from __future__ import annotations

import os

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
FOLDER = "application/vnd.google-apps.folder"
ROOT_NAME = "프로모션수집기_보관함"


def available() -> bool:
    return all((os.environ.get(k) or "").strip() for k in
               ["GOOGLE_REFRESH_TOKEN", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"])


class Drive:
    def __init__(self):
        creds = Credentials(
            None,
            refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"].strip(),
            client_id=os.environ["GOOGLE_CLIENT_ID"].strip(),
            client_secret=os.environ["GOOGLE_CLIENT_SECRET"].strip(),
            token_uri="https://oauth2.googleapis.com/token",
            scopes=SCOPES,
        )
        self.svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        self._cache: dict[tuple, str] = {}
        self.root = self.folder(ROOT_NAME, None, public=True)

    def folder(self, name: str, parent: str | None, public: bool = False) -> str:
        key = (name, parent)
        if key in self._cache:
            return self._cache[key]
        safe = name.replace("'", "\\'")
        q = f"name = '{safe}' and mimeType = '{FOLDER}' and trashed = false"
        q += f" and '{parent}' in parents" if parent else " and 'root' in parents"
        res = self.svc.files().list(q=q, fields="files(id)", pageSize=1).execute().get("files", [])
        if res:
            fid = res[0]["id"]
        else:
            meta = {"name": name, "mimeType": FOLDER}
            if parent:
                meta["parents"] = [parent]
            fid = self.svc.files().create(body=meta, fields="id").execute()["id"]
            if public:
                self.svc.permissions().create(
                    fileId=fid, body={"type": "anyone", "role": "reader"}).execute()
        self._cache[key] = fid
        return fid

    def download(self, file_id: str) -> bytes:
        return self.svc.files().get_media(fileId=file_id).execute()

    def trash(self, file_id: str):
        self.svc.files().update(fileId=file_id, body={"trashed": True}).execute()

    def upload(self, path: str, name: str, *folders: str) -> str:
        parent = self.root
        for f in folders:
            parent = self.folder(f, parent)
        media = MediaFileUpload(path, mimetype="image/webp", resumable=False)
        return self.svc.files().create(body={"name": name, "parents": [parent]},
                                       media_body=media, fields="id").execute()["id"]
