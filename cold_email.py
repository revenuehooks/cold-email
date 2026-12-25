"""Cold email from your own Gmail, a few a day, and only what you've read and approved. See README.md."""

import sys

if sys.version_info < (3, 11):
    sys.exit("This needs Python 3.11 or newer. Get it free from https://www.python.org/downloads/")

import argparse
import csv
import getpass
import io
import logging
import os
import re
import smtplib
import ssl
import time
import tomllib
import warnings
from collections import Counter
from email.utils import make_msgid
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select, update

import engine
import gmail
import store
from store import Campaign, Mailbox, Message, aware, now, tx


class Failed(Exception):
    """A failure whose message is written for the person running this."""


def _explain(exc: ValidationError) -> str:
    return "\n".join(f"  {' '.join(f'number {x + 1}' if isinstance(x, int) else x for x in e['loc'])}: {e['msg'].removeprefix('Value error, ')}" for e in exc.errors())


def ask_password() -> str:
    """Asked for each time, or taken from the environment. Never saved."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # it would show on screen
            typed = os.environ.get("GMAIL_APP_PASSWORD") or getpass.getpass("Gmail app password (it won't show as you type): ")
    except getpass.GetPassWarning as exc:
        raise Failed("Your password can't be hidden in this window. Open an ordinary terminal and try again there.") from exc
    password = re.sub(r"\s", "", typed)
    if not re.fullmatch(r"[A-Za-z]{16}", password):
        raise Failed("That isn't an app password. Google makes them for you, 16 letters long. Never type your normal password here.")
    return password


def _box() -> Mailbox:
    with tx() as s:
        box = engine.mailbox(s)
    if box is None:
        raise Failed("Run this first: python cold_email.py setup")
    return box


def _read(path: Path) -> str:
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return f.read()
    except FileNotFoundError as exc:
        raise Failed(f"Can't find {path}. A campaign folder needs campaign.toml and people.csv.") from exc
    except OSError as exc:
        raise Failed(f"Can't open {path}. If it's open in another program, such as Excel, close it there first.") from exc
    except UnicodeDecodeError as exc:
        raise Failed(f"{path} isn't saved as UTF-8. In Excel, choose Save As, then \"CSV UTF-8\". In a text editor, choose the encoding UTF-8.") from exc


def _people(path: Path) -> list[dict]:
    """Commas, semicolons or tabs between columns, as Excel, Numbers and Google Sheets save them."""
    text, rows = _read(path), []
    first = text.splitlines()[0] if text else ""
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=max(",;\t", key=first.count), skipinitialspace=True)
    try:
        reader.fieldnames = [h.strip().lower() for h in reader.fieldnames or []]
        if not {"name", "email"} <= set(reader.fieldnames):
            raise Failed(f"The first line of {path} must name its columns: name,email,note. It says: {first}")
        for r in reader:
            if any(x.strip() for x in r.pop(None, [])):
                raise Failed(f"Line {reader.line_num} of {path} has too many columns. If a note has a comma in it, put \"straight quotes\" round the whole note.")
            if any((v or "").strip() for v in r.values()):
                rows.append({k: r.get(k) or "" for k in ("name", "email", "note")})
    except csv.Error as exc:
        raise Failed(f"{path} can't be read near line {reader.line_num}: {exc}") from exc
    if not rows:
        raise Failed(f"There are no people in {path} yet.")
    return rows


def load(folder: str) -> engine.Draft:
    base = Path(folder)
    if base.is_file():
        raise Failed(f"{folder} is a file. Give the folder it's in.")
    try:
        words = tomllib.loads(_read(base / "campaign.toml"))
    except tomllib.TOMLDecodeError as exc:
        raise Failed(f"{base / 'campaign.toml'} can't be read: {exc}. Quotes must be straight (\") and not curly, as in the example.") from exc
    rows = _people(base / "people.csv")
    try:
        return engine.Draft(**words | {"people": rows})
    except ValidationError as exc:
        raise Failed(f"These need fixing in {folder}:\n{_explain(exc)}") from exc


def show(ready: dict) -> None:
    for e in ready["emails"]:
        print(f"{'=' * 72}\nTo: {e['name']} <{e['email']}>\nSubject: {e['subject']}\n\n{e['body']}\n")
        if e["follow"]:
            print(f"{'-' * 20} 4 days later, if there's no answer {'-' * 20}\nSubject: {engine.follow_subject(e)}\n\n{e['follow']}\n")
    print("=" * 72)
    for p in ready["skipped"]:
        print(f"Left out: {p['name']} <{p['email']}>, {p['why']}")
    for t in ready["tips"]:
        print(f"Tip: {t}")
    for p in ready["problems"]:
        print(f"Fix first: {p}")


def setup(_) -> None:
    with tx() as s:
        old = engine.mailbox(s)
    address = old.address if old else input("Your Gmail or Google Workspace address: ")
    if old:
        print(f"This folder belongs to {address}. For another mailbox, use a fresh copy of the tool.")
    try:
        who = engine.Sender(address=address, sender=input("Your name, as readers will see it: "),
                            postal=input("Your business postal address (it goes in every email): "))
    except ValidationError as exc:
        raise Failed(f"Please try again:\n{_explain(exc)}") from exc
    marks = gmail.check(who.address, ask_password())
    with tx() as s:
        box = engine.mailbox(s)
        if box:
            box.sender, box.postal = who.sender, who.postal
        else:
            s.add(Mailbox(marks=marks, **who.model_dump()))
    print("Connected. Your password wasn't saved.")


def preview(a) -> None:
    _box()
    show(engine.render(load(a.folder)))


def test(a) -> None:
    """The first email, sent only to your own mailbox."""
    box, ready = _box(), engine.render(load(a.folder))
    if not ready["emails"]:
        raise Failed("There's nothing to send yet. Run preview to see why.")
    first = ready["emails"][0]
    message = engine.compose(box, box.address, f"[Test] {first['subject']}", first["body"], make_msgid(domain="gmail.com"))
    password = ask_password()
    try:
        gmail.send(box.address, password, message)
    except (gmail.LimitHit, gmail.Refused, OSError, smtplib.SMTPException) as exc:
        raise Failed("Gmail didn't accept the test. Look in your mailbox before trying again.") from exc
    print(f"Sent a test to {box.address}, and to nobody else.")


def approve(a) -> None:
    _box()
    if not sys.stdin.isatty():
        raise Failed("A person has to read these and type the answer. Run this yourself in an ordinary terminal.")
    draft = load(a.folder)
    ready = engine.render(draft)
    show(ready)
    if ready["problems"]:
        raise Failed("Nothing was approved.")
    print(f"\n{len(ready['emails'])} people will get these emails, a few a day. You are the sender, so check that the law where they are allows it.")
    if input('Type "approve" if you\'ve read them all and may send them: ').strip().lower() != "approve":
        print("Nothing was approved.")
        return
    engine.approve(draft, ready)
    print("Approved. They go out while this is running: python cold_email.py run")


def run(_) -> None:
    box = _box()
    password = ask_password()
    gmail.check(box.address, password)
    engine.recover()
    print("Running. Keep this window open and the computer awake. Press Ctrl+C to stop.\n"
          "Emails go out from 9 to 4, Monday to Friday, on the reader's clock, so nothing may happen for hours.")
    last = ""
    while True:
        try:
            engine.tick(password)
        except gmail.BadLogin:
            raise
        except Exception:
            logging.exception("That turn failed. Trying again in a minute.")
        note = _box().note
        if note and note != last:
            print(note)
        last = note
        time.sleep(60)


def status(_) -> None:
    box, at = _box(), now()
    with tx() as s:
        sent, most = engine.allowance(s, at)
    print(f"{box.address}: {sent} sent in the last 24 hours, of {most} allowed")
    if engine.resting(box, at):
        print(f"Resting until {aware(box.rest_until):%d %B %Y}.")
    if box.note:
        print(box.note)
    with tx() as s:
        for c in s.scalars(select(Campaign).order_by(Campaign.created_at)):
            counts = Counter(s.scalars(select(Message.status).where(Message.campaign_id == c.id, Message.follow.is_(False))))
            print(f"\n{c.title} ({c.status}): " + ", ".join(f"{n} {what}" for what, n in counts.most_common()))
            for m in s.scalars(select(Message).where(Message.campaign_id == c.id, Message.status.in_(("replied", "stopped", "bounced", "unknown"))).order_by(Message.position)):
                print(f"  {m.status}: {m.name} <{m.email}>")


def stop(a) -> None:
    """For someone who asked by phone or in person."""
    _box()
    who = a.email.strip().lower()
    if not engine.PLAIN.fullmatch(who):
        raise Failed("That isn't an email address.")
    with tx() as s:
        engine.settle(s, who, "stop")
    print(f"{who} won't be written to again.")


def _switch(before: str, after: str) -> None:
    _box()
    with tx() as s:
        n = s.execute(update(Campaign).where(Campaign.status == before).values(status=after)).rowcount
    print(f"{n} campaign{'' if n == 1 else 's'} now {after}.")


def main(argv=None) -> int:
    sys.stdout.reconfigure(errors="backslashreplace")  # Windows can't always print every script
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M")
    p = argparse.ArgumentParser(description="Cold email from your own Gmail, a few a day, and only what you've approved.")
    sub = p.add_subparsers(dest="what", required=True)
    sub.add_parser("setup", help="connect your Gmail").set_defaults(go=setup)
    for name, go, words in (("preview", preview, "show every email, sending nothing"), ("test", test, "send the first email to yourself"),
                            ("approve", approve, "read them all, then queue them")):
        c = sub.add_parser(name, help=words)
        c.add_argument("folder", help="the campaign's folder, for example my-campaign")
        c.set_defaults(go=go)
    sub.add_parser("run", help="send approved emails, a few a day, until you stop it").set_defaults(go=run)
    sub.add_parser("status", help="see how it's going").set_defaults(go=status)
    c = sub.add_parser("stop", help="never write to someone again")
    c.add_argument("email")
    c.set_defaults(go=stop)
    sub.add_parser("pause", help="hold everything").set_defaults(go=lambda _: _switch("running", "paused"))
    sub.add_parser("resume", help="carry on").set_defaults(go=lambda _: _switch("paused", "running"))
    a = p.parse_args(argv)
    store.create_all()
    try:
        a.go(a)
    except Failed as exc:
        print(exc, file=sys.stderr)
        return 1
    except gmail.BadLogin:
        print("Google didn't accept that. Check the address and app password, and that 2-Step Verification is on.", file=sys.stderr)
        return 1
    except EOFError:
        print("This needs a person to type an answer. Run it yourself in an ordinary terminal.", file=sys.stderr)
        return 1
    except gmail.NotSent as exc:
        if isinstance(exc.__cause__, ssl.SSLCertVerificationError):
            print("Python can't check that this is really Google. On a Mac, open Applications, then your Python folder, and double-click "
                  "\"Install Certificates.command\". On a work computer, ask whoever runs it.", file=sys.stderr)
            return 1
        print("Couldn't reach Gmail. Please try again in a few minutes.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Nothing more is sent until you run it again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
