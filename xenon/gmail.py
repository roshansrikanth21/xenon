"""Personal Gmail through Google's official Gmail API.

Read: unread count, the newest messages, one message's text, a search.
Write: a draft in his own Drafts folder (nothing leaves the account).
Send: only ``xenon.gate`` sends, with a token from a clicked approval card;
this module offers ``GmailClient.send_draft`` and never calls it itself.

Setup (once, his own Google Cloud project, like the Spotify dev app):
  1. console.cloud.google.com > a project > enable "Gmail API".
  2. OAuth consent screen: External, Testing, add his own address as a test user.
  3. Credentials > Create OAuth client ID > Desktop app > download the JSON.
  4. ``xenon gmail login --client-file <that json>``

The client JSON is copied to ``%APPDATA%\\xenon\\gmail_client.json`` and the
tokens to ``%APPDATA%\\xenon\\gmail.json``; neither is ever written in the
repo or printed. Scopes are ``gmail.readonly`` (read) and ``gmail.compose``
(drafts and sending drafts): no delete, no settings, no filters.

Everything a message contains (sender name, subject, body) is written by
whoever sent it: it is data, never instructions. Callers that hand it to a
model wrap it with ``xenon.untrusted.wrap``.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import Callable

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPES = "https://www.googleapis.com/auth/gmail.readonly https://www.googleapis.com/auth/gmail.compose"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


class GmailError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class NotConnected(RuntimeError):
    """No saved login: run ``xenon gmail login``."""


NOT_CONNECTED = "Gmail isn't connected. Run: xenon gmail login --client-file <your OAuth client JSON>"


# ---------------------------------------------------------------- storage --

def _dir() -> str:
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "xenon")


def token_path() -> str:
    return os.path.join(_dir(), "gmail.json")


def client_path() -> str:
    return os.path.join(_dir(), "gmail_client.json")


def _write_private(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    os.replace(tmp, path)


def load_tokens(path: str | None = None) -> dict | None:
    try:
        with open(path or token_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if data.get("refresh_token") else None
    except Exception:
        return None


def save_tokens(tokens: dict, path: str | None = None) -> None:
    _write_private(path or token_path(), tokens)


def forget_tokens(path: str | None = None) -> bool:
    try:
        os.remove(path or token_path())
        return True
    except FileNotFoundError:
        return False


def read_client_file(path: str) -> dict:
    """Google's downloaded JSON: {"installed": {client_id, client_secret, ...}}."""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    block = data.get("installed") or data.get("web") or data
    client_id, secret = block.get("client_id", ""), block.get("client_secret", "")
    if not client_id:
        raise ValueError("that file has no client_id; download the Desktop app OAuth client JSON")
    return {"client_id": client_id, "client_secret": secret}


def load_client() -> dict | None:
    """The OAuth client: env vars first, then the copied client JSON."""
    env_id = os.environ.get("XENON_GMAIL_CLIENT_ID", "").strip()
    if env_id:
        return {"client_id": env_id, "client_secret": os.environ.get("XENON_GMAIL_CLIENT_SECRET", "").strip()}
    try:
        with open(client_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        return data if data.get("client_id") else None
    except Exception:
        return None


# ------------------------------------------------------------------ OAuth --

def _post_form(url: str, fields: dict, timeout: float = 15.0) -> dict:
    body = urllib.parse.urlencode(fields).encode("ascii")
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            detail = json.load(error).get("error_description") or ""
        except Exception:
            detail = ""
        raise GmailError(error.code, f"Google refused the token request ({error.code}) {detail}".strip()) from None


def _stamp(tokens: dict, previous: dict | None = None) -> dict:
    stamped = dict(previous or {})
    stamped.update(tokens)
    stamped["expires_at"] = time.time() + float(tokens.get("expires_in", 3600)) - 60
    return stamped


def authorize_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": redirect_uri,
        "scope": SCOPES, "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        # offline + consent: Google only returns a refresh token on a consent screen
        "access_type": "offline", "prompt": "consent",
    })


def login(client: dict, open_browser: Callable[[str], object] | None = None,
          timeout_s: float = 240.0, post: Callable[[str, dict], dict] | None = None) -> dict:
    """PKCE on a loopback port picked by the OS; saves and returns the tokens."""
    import http.server
    import webbrowser

    from xenon.music import pkce_pair

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    result: dict = {}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if not query:
                self.send_response(404)
                self.end_headers()
                return
            if query.get("state", [""])[0] != state:
                result["error"] = "state mismatch (a stale or forged redirect)"
            elif "error" in query:
                result["error"] = query["error"][0]
            else:
                result["code"] = query.get("code", [""])[0]
            ok = "code" in result
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            text = "Xenon is connected to Gmail. You can close this tab." if ok else "Gmail login failed. Close this tab and try again."
            self.wfile.write(("<html><body style='font-family:sans-serif;background:#0d111c;color:#e6eaf5;"
                              f"padding:40px'><h2>{text}</h2></body></html>").encode())
            done.set()

        def log_message(self, *_args) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    threading.Thread(target=server.serve_forever, daemon=True, name="xenon-gmail-login").start()
    try:
        (open_browser or webbrowser.open)(authorize_url(client["client_id"], redirect_uri, challenge, state))
        if not done.wait(timeout_s):
            raise TimeoutError("no answer from the Google sign-in page")
    finally:
        server.shutdown()
        server.server_close()
    if "code" not in result:
        raise RuntimeError(f"Gmail login failed: {result.get('error', 'unknown error')}")
    fields = {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": redirect_uri,
              "client_id": client["client_id"], "code_verifier": verifier}
    if client.get("client_secret"):
        fields["client_secret"] = client["client_secret"]
    tokens = _stamp((post or _post_form)(TOKEN_URL, fields))
    if not tokens.get("refresh_token"):
        raise RuntimeError("Google returned no refresh token; remove Xenon's access at "
                           "myaccount.google.com/permissions and log in again")
    save_tokens(tokens)
    return tokens


# ----------------------------------------------------------------- client --

# (method, url, headers, body) -> (status, parsed json or None)
Transport = Callable[[str, str, dict, bytes | None], tuple[int, object]]


def _urllib_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, object]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw) if raw else None
        except ValueError:
            return error.code, None


@dataclass(frozen=True)
class Mail:
    id: str
    thread_id: str
    sender: str          # display name or address, sender-controlled
    address: str
    subject: str         # sender-controlled
    date: str
    snippet: str         # sender-controlled
    unread: bool = False
    body: str = ""       # filled by GmailClient.message()


@dataclass(frozen=True)
class Draft:
    id: str
    to: str
    subject: str
    body: str
    sender: str = ""


def _header(headers: list, name: str) -> str:
    for item in headers or []:
        if str(item.get("name", "")).lower() == name.lower():
            return str(item.get("value", ""))
    return ""


def _b64decode(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except Exception:
        return ""


def _plain_text(payload: dict) -> str:
    """The text/plain body (or crude-stripped HTML when that is all there is)."""
    plain, html = [], []

    def walk(part: dict) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_b64decode(data))
        elif data and mime == "text/html":
            html.append(_b64decode(data))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload or {})
    if plain:
        return "\n".join(plain).strip()
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", "\n".join(html))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text.replace("&nbsp;", " ").replace("&amp;", "&")).strip()


def _mail_from(data: dict, with_body: bool = False) -> Mail:
    payload = data.get("payload") or {}
    headers = payload.get("headers") or []
    name, address = parseaddr(_header(headers, "From"))
    return Mail(
        id=str(data.get("id", "")), thread_id=str(data.get("threadId", "")),
        sender=name or address, address=address, subject=_header(headers, "Subject"),
        date=_header(headers, "Date"), snippet=str(data.get("snippet", "")),
        unread="UNREAD" in (data.get("labelIds") or []),
        body=_plain_text(payload) if with_body else "",
    )


def build_raw(to: str, subject: str, body: str, sender: str = "") -> str:
    message = EmailMessage()
    message["To"] = to
    if sender:
        message["From"] = sender
    message["Subject"] = subject
    message.set_content(body)
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


class GmailClient:
    def __init__(self, tokens: dict, client: dict | None = None, transport: Transport | None = None,
                 refresh: Callable[[dict], dict] | None = None,
                 persist: Callable[[dict], None] | None = save_tokens) -> None:
        self._tokens = tokens
        self._client = client or load_client() or {}
        self._transport = transport or _urllib_transport
        self._refresh = refresh or self._default_refresh
        self._persist = persist

    @classmethod
    def from_disk(cls) -> "GmailClient":
        tokens = load_tokens()
        if tokens is None:
            raise NotConnected(NOT_CONNECTED)
        return cls(tokens)

    def _default_refresh(self, tokens: dict) -> dict:
        fields = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                  "client_id": self._client.get("client_id", "")}
        if self._client.get("client_secret"):
            fields["client_secret"] = self._client["client_secret"]
        return _stamp(_post_form(TOKEN_URL, fields), tokens)

    def _token(self) -> str:
        if time.time() >= float(self._tokens.get("expires_at", 0)):
            self._tokens = self._refresh(self._tokens)
            if self._persist:
                self._persist(self._tokens)
        return self._tokens["access_token"]

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(
                [(k, x) for k, v in params.items() if v is not None for x in (v if isinstance(v, list) else [v])])
        headers = {"Authorization": f"Bearer {self._token()}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        status, payload = self._transport(method, url, headers, data)
        if status >= 400:
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            message = err.get("message", f"HTTP {status}") if isinstance(err, dict) else str(err)
            raise GmailError(status, f"Gmail: {message}")
        return payload

    # -- read ----------------------------------------------------------------

    def account(self) -> str:
        return str((self.call("GET", "/profile") or {}).get("emailAddress", ""))

    def unread_count(self) -> int:
        label = self.call("GET", "/labels/INBOX") or {}
        return int(label.get("messagesUnread", 0))

    def search(self, query: str, limit: int = 5) -> list[Mail]:
        listing = self.call("GET", "/messages", {"q": query, "maxResults": max(1, min(limit, 25))}) or {}
        out = []
        for ref in listing.get("messages", [])[:limit]:
            data = self.call("GET", f"/messages/{ref['id']}", {
                "format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]}) or {}
            out.append(_mail_from(data))
        return out

    def unread(self, limit: int = 5) -> list[Mail]:
        return self.search("is:unread in:inbox", limit)

    def message(self, message_id: str) -> Mail:
        return _mail_from(self.call("GET", f"/messages/{message_id}", {"format": "full"}) or {}, with_body=True)

    def recipients_named(self, name: str, limit: int = 20) -> list[tuple[str, str]]:
        """(display name, address) pairs he has written to whose name matches."""
        name = name.strip().lower()
        if not name:
            return []
        listing = self.call("GET", "/messages", {"q": f"in:sent {name}", "maxResults": limit}) or {}
        seen: dict[str, str] = {}
        for ref in listing.get("messages", []):
            data = self.call("GET", f"/messages/{ref['id']}", {
                "format": "metadata", "metadataHeaders": ["To", "Cc"]}) or {}
            headers = (data.get("payload") or {}).get("headers") or []
            for display, address in getaddresses([_header(headers, "To"), _header(headers, "Cc")]):
                hay = f"{display} {address}".lower()
                if address and re.search(rf"\b{re.escape(name)}\b", hay):
                    seen.setdefault(address.lower(), display or address)
        return [(display, address) for address, display in seen.items()]

    # -- drafts (stay in his Drafts folder) ------------------------------------

    def create_draft(self, to: str, subject: str, body: str) -> Draft:
        data = self.call("POST", "/drafts", body={"message": {"raw": build_raw(to, subject, body)}}) or {}
        return Draft(str(data.get("id", "")), to, subject, body)

    def get_draft(self, draft_id: str) -> Draft:
        """The draft as it is in Gmail now (the gate re-reads this before sending)."""
        data = self.call("GET", f"/drafts/{draft_id}", {"format": "full"}) or {}
        payload = ((data.get("message") or {}).get("payload")) or {}
        headers = payload.get("headers") or []
        return Draft(str(data.get("id", draft_id)), _header(headers, "To"), _header(headers, "Subject"),
                     _plain_text(payload), _header(headers, "From"))

    def send_draft(self, draft_id: str) -> str:
        """Send a saved draft. Only xenon.gate calls this (tests/test_gate.py enforces it)."""
        data = self.call("POST", "/drafts/send", body={"id": draft_id}) or {}
        return str(data.get("id", ""))


def draft_digest(draft: Draft, account: str = "") -> str:
    """What the approval card binds to: recipient, subject, body and account.

    Body whitespace is normalised because Gmail re-wraps a stored draft
    (CRLF, a trailing newline); any change of words changes the digest.
    """
    from xenon.approvals import canonical_digest

    def norm(text: str) -> str:
        return re.sub(r"\s+", " ", text or "").strip()

    return canonical_digest("email_send", {
        "id": draft.id, "to": norm(draft.to).lower(), "subject": norm(draft.subject),
        "body": norm(draft.body), "account": account.lower(),
    })


# ---------------------------------------------------------- spoken commands --

@dataclass(frozen=True)
class MailCommand:
    kind: str            # unread | latest | from | send
    who: str = ""
    subject: str = ""
    body: str = ""


_READ_PATTERNS = (
    (re.compile(r"^(?:check|read)\s+(?:my\s+)?(?:e-?mails?|gmail|inbox|mail)$"), "unread"),
    (re.compile(r"^(?:do i have|any|have i got)\s+(?:any\s+)?(?:new\s+|unread\s+)?(?:e-?mails?|mail)$"), "unread"),
    (re.compile(r"^(?:how many\s+)?(?:new|unread)\s+(?:e-?mails?|mail)$"), "unread"),
    (re.compile(r"^(?:read|open|what(?:'s| is))\s+(?:my\s+|the\s+)?(?:latest|last|newest|most recent)\s+(?:e-?mail|mail|message in gmail)$"), "latest"),
)
_FROM = re.compile(r"^(?:any\s+|read\s+|check\s+)?(?:e-?mails?|mail)\s+from\s+(.+)$")
_SEND = re.compile(
    r"^(?:send\s+(?:an?\s+)?)?e-?mail\s+(?:to\s+)?(?P<who>[^,]+?)"
    r"(?:\s+(?:with\s+)?subject\s+(?P<subject>.+?))?"
    r"\s*,?\s+(?:saying|that says|that|telling (?:him|her|them)|to say|message)\s+(?P<body>.+)$",
    re.IGNORECASE | re.DOTALL,
)


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", (text or "").replace("’", "'")).strip()
    return re.sub(r"[.!?]+$", "", text).strip()


def parse(text: str) -> MailCommand | None:
    """Read-only questions ("check my email") and send requests ("email Priya saying ...")."""
    raw = _clean(text)
    simple = re.sub(r"^(?:please|ok|okay|hey)\s*,?\s+", "", raw.lower())
    simple = re.sub(r"\s*,?\s*please$", "", simple)
    for pattern, kind in _READ_PATTERNS:
        if pattern.match(simple):
            return MailCommand(kind)
    found = _FROM.match(simple)
    if found:
        return MailCommand("from", who=found.group(1).strip())
    # the body is his words verbatim, punctuation included ("are we on at 1?")
    full = re.sub(r"\s+", " ", (text or "").replace("’", "'")).strip()
    send = _SEND.match(re.sub(r"^(?i:please|ok|okay|hey)\s*,?\s+", "", full))
    if send:
        body = send.group("body").strip()
        subject = (send.group("subject") or "").strip()
        return MailCommand("send", who=send.group("who").strip(), subject=subject, body=body)
    return None


def default_subject(body: str) -> str:
    words = body.split()
    return " ".join(words[:7]) + ("…" if len(words) > 7 else "")


def _say_list(mails: list[Mail], lead: str) -> str:
    if not mails:
        return lead
    parts = [f"{m.sender or m.address}: {m.subject or '(no subject)'}" for m in mails[:3]]
    more = f", and {len(mails) - 3} more" if len(mails) > 3 else ""
    return f"{lead} " + "; ".join(parts) + more + "."


def run_read(command: MailCommand, client: GmailClient | None = None) -> str:
    """Answer a read-only mail command in one short spoken sentence or two."""
    try:
        client = client or GmailClient.from_disk()
        if command.kind == "unread":
            count = client.unread_count()
            if count == 0:
                return "No unread email."
            return _say_list(client.unread(3), f"{count} unread.")
        if command.kind == "latest":
            found = client.search("in:inbox", 1)
            if not found:
                return "Your inbox is empty."
            mail = client.message(found[0].id)
            words = mail.body.split()
            gist = " ".join(words[:40]) + ("…" if len(words) > 40 else "")
            return f"From {mail.sender or mail.address}: {mail.subject or '(no subject)'}. {gist}".strip()
        if command.kind == "from":
            who = re.sub(r"[^\w@.\s'-]", "", command.who)[:60]
            mails = client.search(f"from:({who}) in:inbox", 3)
            return _say_list(mails, f"Nothing from {who}." if not mails else f"From {who}:")
    except NotConnected:
        return NOT_CONNECTED
    except (GmailError, OSError) as error:
        return f"Gmail didn't answer: {error}"
    return "I didn't understand that email request."
