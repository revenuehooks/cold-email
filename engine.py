"""A few approved emails a day from your own Gmail, in the reader's working hours. It reads
replies before every send and stops for a reply, a "stop" or a bounce.

Each email is claimed in the database before it's sent, and one whose outcome is unclear is
never sent again.
"""

import logging
import random
import re
import unicodedata
from datetime import datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import EmailPolicy
from email.utils import formataddr, formatdate, make_msgid
from urllib.parse import quote
from zoneinfo import ZoneInfo, available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import or_, select, update

import gmail
from store import Campaign, Contact, Mailbox, Message, aware, now, tx

log = logging.getLogger("cold-email")

FOLLOW_AFTER, REST = timedelta(days=4), timedelta(days=14)
GAP = (7, 23)  # minutes between two emails
HOURS = range(9, 16)  # Monday to Friday, where the reader is
MOST_A_DAY = 10
OPT_OUT = "If you'd rather not hear from me, just reply \"stop\" and I won't write again."
STOCK = ["hope this finds you well", "hope you're doing well", "reaching out", "touch base", "synergy", "circle back",
         "limited spots", "act now", "just following up", "per my last email"]
REPLY = re.compile(r"\s*(re|fwd?|aw|wg|sv|antw|rv|回复|答复|转发)\s*[:：]", re.I)
ZONES = available_timezones()
# Plain addresses only. Mail programs read "x:sam@a.example" as sam@a.example, which would slip past "stop".
PLAIN = re.compile(r"[a-z0-9_%'-]+([.+][a-z0-9_%'-]+)*@([a-z0-9-]+\.)+[a-z0-9-]+")


# ---------------------------------------------------------------- what you write

def _visible(value: str) -> str:
    """Control and direction codes can make the screen show something other than what's sent."""
    if any(unicodedata.category(c) == "Cc" and c not in "\n\t" or c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069" for c in value):
        raise ValueError("has hidden control characters in it. Please type it again as plain text")
    return value


def _one_line(value: str) -> str:
    value = value.strip()
    if any(c in "\t\r\n\u2028\u2029" for c in value):
        raise ValueError("must be a single line")
    return _visible(value)


class Sender(BaseModel):
    address: str = Field(max_length=254)
    sender: str = Field(min_length=1, max_length=80)
    postal: str = Field(min_length=6, max_length=200)
    _lines = field_validator("sender", "postal")(_one_line)

    @field_validator("address")
    @classmethod
    def plain(cls, value):
        value = value.strip().lower()
        if not PLAIN.fullmatch(value):
            raise ValueError("isn't an email address")
        return value


class Person(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(max_length=254)
    note: str = Field("", max_length=400)
    _lines = field_validator("name", "email", "note")(_one_line)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid")  # so a misspelt "follow" isn't quietly ignored
    title: str = Field(min_length=1, max_length=80)
    timezone: str = Field(max_length=60)
    subject: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=3000)
    follow: str = Field("", max_length=1500)
    people: list[Person] = Field(min_length=1, max_length=50)
    _lines = field_validator("title", "subject")(_one_line)
    _seen = field_validator("body", "follow")(_visible)

    @field_validator("body")
    @classmethod
    def written(cls, value):
        if not value.strip():
            raise ValueError("is empty")
        return value

    @field_validator("timezone")
    @classmethod
    def known(cls, value):
        if value not in ZONES:
            raise ValueError("isn't a time zone we know, such as Europe/London")
        return value


# ---------------------------------------------------------------- turning a draft into emails

def _fill(text: str, person: Person) -> str:
    # One pass, so a business called "{note}" can't pull anything else in.
    return re.sub(r"\{(business|note)\}", lambda m: person.name if m[1] == "business" else person.note, text)


def _sign(text: str, box: Mailbox) -> str:
    return f"{text.strip()}\n\n{box.sender}\n{box.postal}\n\n{OPT_OUT}"


def render(draft: Draft) -> dict:
    """The exact emails that would go, who is left out and why, and what needs fixing first."""
    with tx() as s:
        box = mailbox(s)
        known = dict(s.execute(select(Contact.email, Contact.state)).all())
        # approved but not sent yet, so in no other list
        queued = set(s.scalars(select(Message.email).where(Message.status.in_(("waiting", "sending")))))
    problems, tips, emails, skipped, seen = [], [], [], [], set()
    words = f"{draft.subject}\n{draft.body}\n{draft.follow}"
    odd = sorted(set(re.findall(r"\{[^{}]*\}", words)) - {"{business}", "{note}"})
    if odd:
        problems.append(f"There's nothing to put in {', '.join(odd)}. Use {{business}} or {{note}}.")
    if len(draft.body.split()) > 200:
        problems.append("Keep the email under 200 words.")
    elif len(draft.body.split()) > 120:
        tips.append("Shorter emails get read. Try for under 120 words.")
    stock = [p for p in STOCK if p in words.lower()]
    if stock:
        tips.append(f"These sound like a mass email: {', '.join(stock)}.")
    if "{note}" not in words:
        tips.append("Add {note} somewhere, with something true about each business. It shows you looked.")
    why = {"stop": "asked you to stop", "bounced": "that address doesn't work", "closed": "that address is closed"}
    for p in draft.people:
        to = p.email.lower()
        if not PLAIN.fullmatch(to):
            reason = "that isn't an email address this tool can use"
        elif to in seen:
            reason = "listed twice"
        elif to in known:
            reason = why.get(known[to], "you've already written to them")
        elif to in queued:
            reason = "already waiting to be sent"
        elif to == box.address:
            reason = "that's your own address"
        elif "{note}" in words and not p.note:
            reason = "needs a note"
        else:
            seen.add(to)
            emails.append({"name": p.name, "email": to, "subject": _fill(draft.subject, p)[:200], "body": _sign(_fill(draft.body, p), box),
                           "follow": _sign(_fill(draft.follow, p), box) if draft.follow.strip() else ""})
            continue
        skipped.append({"name": p.name, "email": p.email, "why": reason})
    if any(REPLY.match(e["subject"]) for e in emails) or REPLY.match(draft.subject):
        problems.append("The subject can't start with \"Re:\" or \"Fwd:\", in any language. That pretends you've already been talking.")
    if any(len(e[part]) > 6000 for e in emails for part in ("body", "follow")):
        problems.append("One of the emails is too long. Shorten its note.")
    if not emails:
        problems.append("There's nobody left to write to.")
    return {"problems": problems, "tips": tips, "emails": emails, "skipped": skipped}


def follow_subject(e: dict) -> str:
    return f"Re: {e['subject']}"[:200]


def approve(draft: Draft, ready: dict) -> str:
    """Queue exactly the emails in `ready`, which is what was on screen."""
    if ready["problems"]:
        raise ValueError(ready["problems"][0])
    with tx() as s:
        c = Campaign(title=draft.title, timezone=draft.timezone)
        s.add(c)
        s.flush()
        for i, e in enumerate(ready["emails"]):
            common = {"campaign_id": c.id, "position": i, "name": e["name"], "email": e["email"]}
            s.add(Message(subject=e["subject"], body=e["body"], **common))
            if e["follow"]:
                s.add(Message(subject=follow_subject(e), body=e["follow"], follow=True, **common))
        return c.id


# ---------------------------------------------------------------- the mailbox and its limits

def mailbox(s) -> Mailbox | None:
    return s.scalar(select(Mailbox))


def resting(box: Mailbox, at: datetime) -> bool:
    return bool(box.rest_until and aware(box.rest_until) > at)


def allowance(s, at: datetime) -> tuple[int, int]:
    """(sent in the last 24 hours, the most allowed). Starts at 5 and adds 2 after every five days of sending, up to 10.
    A rolling day, because one working day in Auckland or Honolulu falls on two dates elsewhere."""
    sent = [(aware(t), zone) for t, zone in s.execute(
        select(Message.sent_at, Campaign.timezone).join(Campaign, Campaign.id == Message.campaign_id).where(Message.sent_at.is_not(None)))]
    earlier = [(t, zone) for t, zone in sent if t <= at - timedelta(days=1)]
    days = {t.astimezone(ZoneInfo(zone)).date() for t, zone in earlier}
    return len(sent) - len(earlier), min(5 + 2 * (len(days) // 5), MOST_A_DAY)


def _rest(box: Mailbox, at: datetime, why: str) -> None:
    until = at + REST
    box.rest_until = max(until, aware(box.rest_until)) if box.rest_until else until
    box.note, box.sent, box.bounced = why, 0, 0


def _check_bounces(box: Mailbox, at: datetime) -> None:
    if not resting(box, at) and box.bounced and (box.bounced >= 3 or box.sent >= 10 and box.bounced / box.sent >= 0.05):
        _rest(box, at, "Too many addresses didn't work, which harms your mailbox. It's resting for 14 days. Check your list before then.")


# ---------------------------------------------------------------- sending and reading

class _Whole(EmailPolicy):
    """Python scrambles these when they're long, which breaks the unsubscribe button and the thread."""
    def _fold(self, name, value, *rest, **more):
        if name.lower() in ("list-unsubscribe", "in-reply-to", "references"):
            return f"{name}: {value}{self.linesep}"
        return super()._fold(name, value, *rest, **more)


def compose(box: Mailbox, to: str, subject: str, body: str, message_id: str, reply_to: str = "") -> EmailMessage:
    m = EmailMessage(policy=_Whole())
    m["From"], m["To"], m["Subject"] = formataddr((box.sender, box.address)), to, subject
    m["Date"], m["Message-ID"] = formatdate(), message_id
    m["List-Unsubscribe"] = f"<mailto:{box.address}?subject=unsubscribe%20{quote(to)}>"
    if reply_to:
        m["In-Reply-To"] = m["References"] = reply_to
    m.set_content(body)  # plain text: no tracking, no hidden links
    return m


def settle(s, who: str, state: str) -> None:
    """Record what happened with someone, and call off anything still waiting for them."""
    found = s.get(Contact, who)
    if found is None:
        s.add(Contact(email=who, state=state))
    elif found.state != "stop":  # "stop" is final
        found.state, found.since = state, now()
    label = {"replied": "replied", "stop": "stopped", "closed": "stopped", "bounced": "bounced"}[state]
    s.execute(update(Message).where(Message.email == who, Message.follow.is_(False), Message.status.in_(("sent", "replied", "unknown"))).values(status=label))
    s.execute(update(Message).where(Message.email == who, Message.status == "waiting").values(status="skipped"))


def _read(password: str, at: datetime) -> bool:
    """Take in replies, stops and bounces. If this fails, nothing may be sent."""
    with tx() as s:
        box = mailbox(s)
        sent = s.execute(select(Message.message_id, Message.email).where(Message.message_id != "")).all()
    ours, people = dict(map(tuple, sent)), {e for _, e in sent}
    try:
        raws, marks = gmail.read_new(box.address, password, box.marks, lambda h: gmail.concerns_us(h, people, ours, box.address))
    except gmail.NotSent:
        with tx() as s:
            s.execute(update(Mailbox).values(next_at=at + timedelta(minutes=10),
                                             note="Couldn't read your replies just now, so nothing is being sent. Trying again soon."))
        return False
    with tx() as s:
        box = mailbox(s)
        box.note = ""
        for raw in raws:
            what = gmail.meaning(raw, people, ours)
            if what is None:
                continue
            who, state = what
            if state == "limit":
                began = min(gmail.dated(raw) or at, at)  # an old notice, seen again in the trash, isn't a new one
                if began + REST > at:
                    _rest(box, began, "Google says this mailbox sent too much. It's resting for 14 days.")
            elif state == "away":
                s.execute(update(Message).where(Message.email == who, Message.status == "waiting").values(due_at=at + timedelta(days=7)))
            else:
                already = s.get(Contact, who)
                if state == "bounced" and not (already and already.state == "bounced"):
                    box.bounced += 1
                settle(s, who, state)
                s.flush()
                sender = gmail.sender_of(message_from_bytes(raw))
                if state in ("stop", "replied") and sender != who and PLAIN.fullmatch(sender):
                    settle(s, sender, state)  # they may answer from another address, which might be on a later list
                    s.flush()
        _check_bounces(box, at)
        box.marks, box.read_at = marks, at
        return not resting(box, at)


def _due(s, box: Mailbox, at: datetime) -> Message | None:
    if resting(box, at) or (box.next_at and aware(box.next_at) > at):
        return None
    sent, most = allowance(s, at)
    if sent >= most:
        return None
    for c in s.scalars(select(Campaign).where(Campaign.status == "running").order_by(Campaign.created_at)):
        there = at.astimezone(ZoneInfo(c.timezone))
        if there.weekday() > 4 or there.hour not in HOURS:
            continue
        waiting = select(Message).where(Message.campaign_id == c.id, Message.status == "waiting")
        found = s.scalar(waiting.where(Message.follow.is_(True), Message.due_at <= at).order_by(Message.due_at).limit(1)) or s.scalar(
            waiting.where(Message.follow.is_(False), or_(Message.due_at.is_(None), Message.due_at <= at)).order_by(Message.position).limit(1))
        if found:
            return found
    return None


def _claim(at: datetime) -> tuple[Mailbox, Message, str] | None:
    """Take the next email and one of today's places in a single step, before anything is sent."""
    with tx() as s:
        box = mailbox(s)
        m = _due(s, box, at)
        if not m:
            return None
        first, to = not m.follow, m.email
        contact = s.get(Contact, to)
        if (contact is not None) if first else (contact is None or contact.state != "sent"):
            s.execute(update(Message).where(Message.campaign_id == m.campaign_id, Message.email == to, Message.status == "waiting").values(status="skipped"))
            return None
        slot = update(Mailbox).where(or_(Mailbox.next_at.is_(None), Mailbox.next_at <= at))
        mine = update(Message).where(Message.id == m.id, Message.status == "waiting")
        blind = {"synchronize_session": False}
        if not s.execute(slot.values(next_at=at + timedelta(minutes=random.uniform(*GAP))), execution_options=blind).rowcount or not s.execute(
                mine.values(status="sending", message_id=make_msgid(domain=box.address.split("@")[1]), sent_at=at), execution_options=blind).rowcount:
            return None  # another copy of this program got there first
        s.refresh(box)
        box.sent += 1
        reply_to = "" if first else s.scalar(select(Message.message_id).where(
            Message.campaign_id == m.campaign_id, Message.email == to, Message.follow.is_(False))) or ""
        if first:
            s.add(Contact(email=to, state="sent"))
        s.flush()
        s.refresh(m)
        return box, m, reply_to


def _send(password: str, box: Mailbox, m: Message, reply_to: str, at: datetime) -> None:
    outcome, error = "sent", None
    try:
        gmail.send(box.address, password, compose(box, m.email, m.subject, m.body, m.message_id, reply_to))
        log.info("Sent to %s%s", m.name, " (follow-up)" if m.follow else "")
    except (gmail.NotSent, gmail.BadLogin, gmail.LimitHit, gmail.Refused) as exc:
        outcome, error = type(exc).__name__, exc
    except Exception as exc:
        outcome = "unknown"
        log.error("Can't tell whether the email to %s went (%s), so it won't be sent again.", m.name, type(exc).__name__)
    with tx() as s:
        mine = mailbox(s)
        this = update(Message).where(Message.id == m.id, Message.status == "sending")
        follow = update(Message).where(Message.campaign_id == m.campaign_id, Message.email == m.email, Message.follow.is_(True), Message.status == "waiting")
        if outcome in ("sent", "unknown"):
            s.execute(this.values(status=outcome))
            if not m.follow:
                s.execute(follow.values(due_at=at + FOLLOW_AFTER) if outcome == "sent" else follow.values(status="skipped"))
        elif outcome == "Refused":
            s.execute(this.values(status="bounced"))
            mine.bounced += 1
            settle(s, m.email, "bounced")
            _check_bounces(mine, at)
        else:  # it certainly didn't go, so put it back
            if not m.follow:
                contact = s.get(Contact, m.email)
                if contact and contact.state == "sent":
                    s.delete(contact)
            s.execute(this.values(status="waiting", message_id="", sent_at=None))
            mine.sent = max(mine.sent - 1, 0)
            if outcome == "LimitHit":
                _rest(mine, at, "Google turned an email down, so this mailbox is resting for 14 days.")
            elif outcome == "NotSent":
                mine.note = "Gmail didn't answer just now. Trying again shortly."
    if outcome == "BadLogin":
        raise error


def tick(password: str, at: datetime | None = None) -> None:
    """One turn: read replies if something is due, then send at most one email. Raises gmail.BadLogin if Google refuses the password."""
    at = at or now()
    with tx() as s:
        box = mailbox(s)
        if resting(box, at):
            return
        due = _due(s, box, at) is not None
        stale = (box.read_at is None or aware(box.read_at) < at - timedelta(minutes=30)) and s.scalar(
            select(Message.id).where(Message.sent_at > at - timedelta(days=45)).limit(1)) is not None
    if (due or stale) and _read(password, at) and due:
        claimed = _claim(at)
        if claimed:
            _send(password, *claimed, at)
    with tx() as s:  # finished once nothing is waiting or in the air
        open_ = select(Message.id).where(Message.campaign_id == Campaign.id, Message.status.in_(("waiting", "sending"))).exists()
        s.execute(update(Campaign).where(Campaign.status == "running", ~open_).values(status="done"))


def recover() -> None:
    """Stopping mid-send leaves the outcome unknown. Those are never sent again."""
    with tx() as s:
        for m in s.scalars(select(Message).where(Message.status == "sending")).all():
            m.status = "unknown"
            s.execute(update(Message).where(Message.campaign_id == m.campaign_id, Message.email == m.email, Message.status == "waiting").values(status="skipped"))
