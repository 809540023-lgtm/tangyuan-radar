"""軌道 C：FB 社團 Email 通知信側錄解析器（零 FB 自動化風險）。"""

from __future__ import annotations

import email
import imaplib
import os
import re
from email.header import decode_header
from typing import Any

from bs4 import BeautifulSoup

from app.modules.normalizer import canonicalize_fb_url, normalize_text
from app.modules.storage import RadarRepository, get_default_repo

_FB_POST_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|mbasic\.)?facebook\.com/(?:groups/[^/\s\"'<>]+/(?:posts|permalink)/\d+|permalink\.php\?[^\s\"'<>]+)",
    re.IGNORECASE,
)


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def parse_fb_notification_email(raw_subject: str, body_text: str, body_html: str = "") -> dict[str, Any] | None:
    """從單封 FB 社團通知信擷取社團名稱、貼文網址與摘要；若無有效貼文連結回傳 None。"""
    subject = normalize_text(raw_subject)
    combined_source = f"{body_text}\n{body_html}"
    urls = _FB_POST_URL_RE.findall(combined_source)
    if not urls:
        return None

    post_url = canonicalize_fb_url(urls[0])

    # 優先從純文字抽取內容；若只有 HTML 則去標籤抽取
    snippet = normalize_text(body_text)
    if not snippet and body_html:
        soup = BeautifulSoup(body_html, "html.parser")
        snippet = normalize_text(soup.get_text(" ", strip=True))

    # 嘗試從主旨抽取社團名稱，例如：「王小明在「台北二手餐飲設備交流」發佈了新貼文」
    group_match = re.search(r"[「『\"]([^」』\"]+)[」』\"]", subject)
    group_name = group_match.group(1) if group_match else "FB 通知信社團"

    return {
        "group_name": group_name,
        "post_url": post_url,
        "author_name": "",
        "posted_at": "",
        "raw_text": f"{subject} | {snippet}"[:1800],
        "image_urls": [],
    }


def poll_imap_fb_alerts(repo: RadarRepository, limit: int = 20) -> dict[str, Any]:
    """透過 IMAP 讀取未讀的 Facebook 通知信並寫入資料庫（只讀信箱，不碰 FB）。"""
    host = os.getenv("IMAP_HOST", "imap.gmail.com")
    user = os.getenv("IMAP_USER", "")
    password = os.getenv("IMAP_APP_PASSWORD", "")
    mailbox = os.getenv("IMAP_MAILBOX", "INBOX")

    if not user or not password:
        raise RuntimeError("Missing IMAP_USER or IMAP_APP_PASSWORD environment variables.")

    parsed_posts: list[dict[str, Any]] = []
    with imaplib.IMAP4_SSL(host) as imap:
        imap.login(user, password)
        imap.select(mailbox, readonly=True)
        status, data = imap.search(None, '(FROM "facebookmail.com" UNSEEN)')
        if status != "OK":
            return repo.record_failure(
                source_id="fb_email_alerts",
                track="email_alert",
                error_message="imap_search_failed",
            )

        msg_ids = (data[0].split() if data and data[0] else [])[-limit:]
        for msg_id in msg_ids:
            _, msg_data = imap.fetch(msg_id, "(RFC822)")
            if not msg_data or not msg_data[0]:
                continue
            raw_bytes = msg_data[0][1]
            if not isinstance(raw_bytes, bytes):
                continue
            msg = email.message_from_bytes(raw_bytes)
            subject = _decode_mime_header(msg.get("Subject"))
            body_text, body_html = "", ""

            if msg.is_multipart():
                for part in msg.walk():
                    ctype = part.get_content_type()
                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue
                    decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    if ctype == "text/plain":
                        body_text += "\n" + decoded
                    elif ctype == "text/html":
                        body_html += "\n" + decoded
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body_text = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")

            parsed = parse_fb_notification_email(subject, body_text, body_html)
            if parsed:
                parsed_posts.append(parsed)

    return repo.ingest_posts(
        source_id="fb_email_alerts",
        track="email_alert",
        group_name="FB Email 通知信",
        posts=parsed_posts,
        http_status=200,
    )


if __name__ == "__main__":
    print(poll_imap_fb_alerts(get_default_repo()))
