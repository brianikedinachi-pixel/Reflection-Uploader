import io
import json
import os
from datetime import datetime

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

import config

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

GOOGLE_DOC = "application/vnd.google-apps.document"
WORD_DOC = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def get_drive():
    """Signs in using the saved token. Never opens a browser (it must work on a server)."""
    creds = None
    token_from_env = os.getenv("GOOGLE_TOKEN_JSON")  # used on Render instead of token.json
    if token_from_env:
        creds = Credentials.from_authorized_user_info(json.loads(token_from_env), SCOPES)
    elif os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", SCOPES)

    if creds and not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        raise RuntimeError(
            "Google sign-in is missing or expired. Run drive_auth.py on your computer "
            "to create a fresh token.json."
        )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def list_recent_files(drive, since: datetime) -> list:
    """Every non-folder file in the folder modified after `since`, newest first."""
    query = (
        f"'{config.FOLDER_ID}' in parents and trashed=false "
        "and mimeType != 'application/vnd.google-apps.folder' "
        f"and modifiedTime > '{since.isoformat()}'"
    )
    result = drive.files().list(
        q=query,
        orderBy="modifiedTime desc",
        pageSize=100,
        fields="files(id, name, mimeType, modifiedTime)",
    ).execute()
    return result.get("files", [])


def read_text(drive, file: dict) -> str:
    """Returns the file's text. Supports Google Docs, .txt and .docx."""
    mime = file["mimeType"]
    if mime == GOOGLE_DOC:
        data = drive.files().export_media(fileId=file["id"], mimeType="text/plain").execute()
    elif mime.startswith("text/"):
        data = drive.files().get_media(fileId=file["id"]).execute()
    elif mime == WORD_DOC:
        from docx import Document

        raw = drive.files().get_media(fileId=file["id"]).execute()
        document = Document(io.BytesIO(raw))
        return "\n".join(p.text for p in document.paragraphs).strip()
    else:
        raise ValueError(f"Unsupported file type: {mime}")

    if isinstance(data, bytes):
        return data.decode("utf-8-sig", errors="replace").strip()
    return str(data).strip()
