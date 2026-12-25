"""The only code that talks to your mailbox. Gmail and Google Workspace only,
at fixed addresses, so a mistake in a file can't send your password to another server."""

import email
import email.errors
import email.header
import imaplib
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime

SMTP, IMAP = "smtp.gmail.com", "imap.gmail.com"
_FIELDS = "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT IN-REPLY-TO REFERENCES)])"
_LIMIT = re.compile(r"5\.4\.5|sending limit|limit for sending|daily user sending", re.I)


class BadLogin(Exception):
    """Google refused the address or app password."""


class NotSent(Exception):
    """It certainly didn't go, so it's safe to try again later."""


class Refused(Exception):
    """The address itself was turned down."""


class LimitHit(Exception):
    """Google says this mailbox has sent too much."""


def send(address: str, password: str, message: EmailMessage) -> None:
    """Any other exception means we can't tell whether it went. Callers must not resend it."""
    try:
        smtp = smtplib.SMTP(SMTP, 587, timeout=40)
    except OSError as exc:
        raise NotSent from exc
    try:
        try:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(address, password)
        except smtplib.SMTPAuthenticationError as exc:
            raise (NotSent if 400 <= exc.smtp_code < 500 else BadLogin) from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise NotSent from exc
        try:
            smtp.send_message(message)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
            codes = list(exc.recipients.values()) if isinstance(exc, smtplib.SMTPRecipientsRefused) else [(exc.smtp_code, exc.smtp_error)]
            code, text = codes[0]
            if code < 500 and not _LIMIT.search(str(text)):
                raise NotSent from exc
            # Google turning down the message, rather than the address, means the mailbox needs a rest.
            wrong_address = isinstance(exc, smtplib.SMTPRecipientsRefused) and not _LIMIT.search(str(text))
            raise (Refused if wrong_address else LimitHit) from exc
    finally:
        smtp.close()


def _ok(answer) -> list:
    """Google can say no without an error. Taking that for "no new mail" would lose someone's "stop"."""
    if answer[0] != "OK":
        raise NotSent
    return answer[1] or []


def _folders(box) -> list[str]:
    """All mail, so replies that skip the inbox still count, plus spam and trash. Their names vary by language."""
    found = {}
    for line in _ok(box.list()):
        m = re.match(rb'\((.*?)\) "?[^"]*"? (.+)$', line if isinstance(line, bytes) else b"")
        if m:
            for flag in (rb"\All", rb"\Junk", rb"\Trash"):
                if flag in m.group(1).split():
                    found[flag] = m.group(2).decode("latin-1")
    return [found.get(rb"\All", "INBOX"), *(found[f] for f in (rb"\Junk", rb"\Trash") if f in found)]


def read_new(address: str, password: str, marks: dict, wanted) -> tuple[list[bytes], dict]:
    """Mail that arrived since `marks` and that `wanted(headers)` picks out. Nothing is changed in
    the mailbox. Everything else is judged by four header lines and never opened."""
    try:
        box = imaplib.IMAP4_SSL(IMAP, ssl_context=ssl.create_default_context(), timeout=40)
        try:
            box.login(address, password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:  # Google says NO for "too busy" as well
            raise (BadLogin if re.search(r"AUTHENTICATIONFAILED|invalid credentials", str(exc), re.I) else NotSent) from exc
        out, new = [], dict(marks)
        for folder in _folders(box):
            _ok(box.select(folder, readonly=True))
            validity = int((box.response("UIDVALIDITY")[1] or [b"0"])[0] or 0)
            known = marks.get(folder)
            last = known[1] if known and known[0] == validity else None
            if last is None and marks:  # we've lost our place, for example the folder was renamed, so look back over old mail
                last, which = 0, "SINCE " + imaplib.Time2Internaldate(datetime.now(timezone.utc) - timedelta(days=45))[1:12]
            else:
                which = "UID *" if last is None else f"UID {last + 1}:*"
            uids = [int(u) for u in ((_ok(box.uid("SEARCH", None, which)) or [b""])[0] or b"").split()]
            if last is None:  # first look: start from now, not from old mail
                new[folder] = [validity, max(uids, default=0)]
                continue
            uids = sorted(u for u in uids if u > last)
            for i in range(0, len(uids), 200):
                chunk, heads = uids[i:i + 200], {}
                for part in _ok(box.uid("FETCH", ",".join(map(str, chunk)), _FIELDS)):
                    uid = re.search(rb"UID (\d+)", part[0]) if isinstance(part, tuple) else None
                    if uid:
                        heads[int(uid.group(1))] = part[1]
                if set(chunk) - set(heads):
                    raise NotSent
                for uid in chunk:
                    if wanted(email.message_from_bytes(heads[uid])):
                        full = [p[1] for p in _ok(box.uid("FETCH", str(uid), "(BODY.PEEK[]<0.200000>)")) if isinstance(p, tuple)]
                        if not full:
                            raise NotSent
                        out += full
            new[folder] = [validity, max(uids, default=last)]
        box.logout()
        return out, new
    except (OSError, imaplib.IMAP4.error) as exc:
        raise NotSent from exc


def check(address: str, password: str) -> dict:
    """Prove the login works both ways. Returns where reading should start."""
    try:
        with smtplib.SMTP(SMTP, 587, timeout=20) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(address, password)
    except smtplib.SMTPAuthenticationError as exc:
        raise BadLogin from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise NotSent from exc
    return read_new(address, password, {}, lambda _: False)[1]


# ---------------------------------------------------------------- what a message means

_STOP = re.compile(r"(unsubscribe|remove (me|us)|take (me|us) off|^\s*stop\b|please stop|stop (emailing|writing|contacting|sending)|do not (contact|email)|don['’]?t (contact|email)|"
                   r"not interested|leave (me|us) alone)\b", re.I | re.M)
_CLOSED = re.compile(r"\b(no longer (with|at|employed|working|part of|monitored|in use|active|checked)|(has|have) left (the|our|this)|"
                     r"not (being )?monitored|unmonitored|(mailbox|inbox|account|address|email) (is |has been )?(closed|deactivated|disabled|inactive))\b", re.I)
_AUTO = re.compile(r"^\s*(automatic reply|auto[- ]?reply|autoreply|auto[- ]?response|out of (the )?office|ooo\b|away from (the )?office|"
                   r"on (annual )?leave|abwesenheit|réponse automatique|respuesta automática)", re.I)
# What Python raises on badly made mail. One such email mustn't stop the rest from being read.
_MANGLED = (AttributeError, LookupError, TypeError, ValueError, OverflowError, email.errors.MessageError)
_ALERT = re.compile(r"sending limit|limit for sending|(temporarily|has been) (restricted|suspended|disabled|blocked)", re.I)


def _part(part) -> str:
    kind = part.get_content_type()
    if kind == "text/plain":
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if kind == "message/delivery-status":
        return str(part)
    if kind == "text/html":
        return re.sub(r"<(style|script).*?</\1>|<blockquote.*|<[^>]+>", " ", (part.get_payload(decode=True) or b"").decode("utf-8", "replace"), flags=re.S | re.I)
    return part.as_string()[:20000] if kind in ("message/rfc822", "text/rfc822-headers") else ""


def _text(message) -> str:
    out = []
    for part in message.walk():
        try:
            out.append(_part(part))
        except _MANGLED:
            continue
    return "\n".join(out)


def _fresh(text: str) -> str:
    """Their own words, without our email quoted underneath, whose opt-out line would match."""
    keep = []
    for line in text.splitlines():
        if line.lstrip().startswith(">") or re.search(r"\bwrote:\s*$|^-+ ?original message|^\s*from: .+@", line, re.I):
            break
        keep.append(line)
    return "\n".join(keep)


def _header(message, name: str) -> str:
    try:
        return str(email.header.make_header(email.header.decode_header(str(message.get(name, "")))))
    except _MANGLED:
        return str(message.get(name, ""))


def sender_of(headers) -> str:
    return parseaddr(str(headers.get("From", "")))[1].lower()


def dated(raw: bytes) -> datetime | None:
    try:
        return parsedate_to_datetime(email.message_from_bytes(raw)["Date"]).astimezone(timezone.utc)
    except _MANGLED:
        return None


def _unsubscribes(headers, people: set[str]) -> str:
    """The address named by the unsubscribe button, which people may press from another account."""
    m = re.fullmatch(r"\s*unsubscribe\s+(\S+)\s*", _header(headers, "Subject"), re.I)
    return m[1].lower() if m and m[1].lower() in people else ""


def _from_postmaster(sender: str) -> bool:
    return sender.startswith(("mailer-daemon@", "postmaster@"))


def concerns_us(headers, people: set[str], ours: dict[str, str], me: str) -> bool:
    sender, refs = sender_of(headers), f"{headers.get('In-Reply-To', '')} {headers.get('References', '')}"
    if sender == me:  # "All mail" includes what we sent
        return False
    return (sender in people or _from_postmaster(sender) or any(i in refs for i in ours) or bool(_unsubscribes(headers, people))
            or sender.endswith(("@accounts.google.com", "@google.com")))


def meaning(raw: bytes, people: set[str], ours: dict[str, str]) -> tuple[str, str] | None:
    """(who it's about, what happened). `ours` maps the ids of emails we sent to who got them."""
    m = email.message_from_bytes(raw)
    sender, subject, text = sender_of(m), _header(m, "Subject"), _text(m)
    if _from_postmaster(sender):
        if _LIMIT.search(text):
            return "", "limit"
        if re.search(r"^action:\s*delayed", text, re.I | re.M):
            return None
        # `refs` covers a bounce that names our email only in its headers
        refs = f"{text} {m.get('In-Reply-To', '')} {m.get('References', '')}"
        named = {str(m.get("X-Failed-Recipients", "")).strip().lower(), *re.findall(r"^final-recipient:\s*(?:rfc822;)?\s*(\S+)", text.lower(), re.M)}
        who = next((to for i, to in ours.items() if i in refs), "") or next(iter(named & people), "")
        return (who, "bounced") if who else None
    if sender.endswith(("@accounts.google.com", "@google.com")) and sender not in people:
        return ("", "limit") if _ALERT.search(subject) else None
    refs = f"{m.get('In-Reply-To', '')} {m.get('References', '')}"
    who = next((to for i, to in ours.items() if i in refs), "") or _unsubscribes(m, people) or (sender if sender in people else "")
    if not who:
        return None
    words = f"{subject if not re.match(r'(re|fwd?):', subject, re.I) else ''}\n{_fresh(text)}"
    auto = str(m.get("Auto-Submitted", "no")).strip().lower() not in ("no", "") or m.get("X-Autoreply") or _AUTO.search(subject)
    if auto:
        return who, "closed" if _CLOSED.search(words) else "stop" if _STOP.search(words) else "away"
    return who, "stop" if _STOP.search(words) else "replied"
