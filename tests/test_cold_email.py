"""Cold email, against a pretend Gmail. Nothing here touches a real mailbox."""

import email
import io
import os
import ssl
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import unquote

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

import cold_email
import engine
import gmail
import store

MONDAY = datetime(2027, 3, 1, 10, 0, tzinfo=timezone.utc)
PASSWORD = "abcdefghijklmnop"
DRAFT = {"title": "Cafés", "timezone": "Europe/London", "subject": "a question about {business}", "follow": "Hi, did you see my note?",
         "body": "Hi, {note}. Could I ask {business} one question?",
         "people": [{"name": f"Cafe {i}", "email": f"info@cafe{i}.example", "note": f"I like your cake {i}"} for i in range(8)]}


class Gmail:
    """Remembers what was sent and hands back whatever has 'arrived'."""

    def __init__(self):
        self.sent, self.inbox, self.send_error, self.read_error, self.seen = [], [], None, None, set()

    def send(self, address, password, message):
        assert password == "abcdefghijklmnop"
        if self.send_error:
            raise self.send_error
        self.sent.append(message)

    def read_new(self, address, password, marks, wanted):
        if self.read_error:
            raise self.read_error
        out, self.inbox = [r for r in self.inbox if wanted(email.message_from_bytes(r))], []
        return out, marks

    def to(self):
        return [m["To"] for m in self.sent]


@pytest.fixture(autouse=True)
def post(monkeypatch):
    store.Base.metadata.drop_all(store.engine)
    store.create_all()
    with store.tx() as s:
        s.add(store.Mailbox(address="me@gmail.com", sender="Sam Lee", postal="1 High Street, Leeds, UK", marks={"INBOX": [1, 5]}))
    fake = Gmail()
    monkeypatch.setattr(gmail, "send", fake.send)
    monkeypatch.setattr(gmail, "read_new", fake.read_new)
    return fake


def tick(at):
    engine.tick(PASSWORD, at)


def ready(**changes):
    return engine.render(engine.Draft(**DRAFT | changes))


def start(**changes):
    return engine.approve(engine.Draft(**DRAFT | changes), ready(**changes))


def state(column):
    with store.tx() as s:
        return s.scalar(select(column))


def run(at, minutes, step=5):
    for m in range(0, minutes, step):
        tick(at + timedelta(minutes=m))


def reply(message, text="Yes, happy to.", sender=None, subject=None, **headers):
    m = EmailMessage()
    m["From"], m["Subject"] = sender or message["To"], subject or f"Re: {message['Subject']}"
    m["In-Reply-To"] = message["Message-ID"]
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(f"{text}\n\nOn Mon, Sam wrote:\n> {message.get_content()}")
    return m.as_bytes()


def bounce(message, action="failed"):
    m = EmailMessage()
    m["From"], m["Subject"] = "mailer-daemon@googlemail.com", "Delivery Status Notification"
    m.set_content(f"Action: {action}\nFinal-Recipient: {message['To']}\nMessage-ID: {message['Message-ID']}")
    return m.as_bytes()


def test_each_email_carries_a_name_postal_address_and_way_out(post):
    start()
    run(MONDAY, 5)
    m, = post.sent
    text = m.get_content()
    assert "I like your cake 0" in text and "1 High Street" in text and 'reply "stop"' in text and "{" not in text
    assert "unsubscribe" in m["List-Unsubscribe"] and m.get_content_type() == "text/plain"


def test_only_five_on_the_first_day_with_gaps_between(post):
    start()
    tick(MONDAY)
    tick(MONDAY + timedelta(minutes=1))
    assert len(post.sent) == 1
    run(MONDAY, 330)
    assert len(post.sent) == 5 and len(set(post.to())) == 5


@pytest.mark.parametrize("at", [MONDAY.replace(hour=8), MONDAY.replace(hour=16), MONDAY - timedelta(days=1)])
def test_only_in_their_working_hours(post, at):
    start()
    tick(at)
    assert post.sent == []


def test_hours_follow_the_readers_clock(post):
    start(timezone="America/New_York")
    tick(MONDAY)  # 5am there
    assert post.sent == []
    tick(MONDAY + timedelta(hours=5))
    assert len(post.sent) == 1


def test_two_clocks_at_once_send_one_email(post):
    start()
    both = [threading.Thread(target=tick, args=(MONDAY,)) for _ in range(4)]
    [t.start() for t in both]
    [t.join() for t in both]
    assert len(post.sent) == 1


def test_an_unclear_send_is_never_repeated(post):
    start(people=DRAFT["people"][:1])
    post.send_error = ConnectionResetError()
    tick(MONDAY)
    post.send_error = None
    run(MONDAY, 7 * 24 * 60, 60)
    assert post.sent == []


def test_a_clean_failure_is_tried_again(post):
    start(people=DRAFT["people"][:1])
    post.send_error = gmail.NotSent()
    tick(MONDAY)
    post.send_error = None
    run(MONDAY, 60)
    assert len(post.sent) == 1


@pytest.mark.parametrize("words, state", [("Yes please", "replied"), ("STOP", "stop"), ("Please take us off your list", "stop"),
                                          ("Not interested, thanks", "stop"), ("I'm glad you stopped by", "replied")])
def test_an_answer_calls_off_the_follow_up(post, words, state):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0], words)]
    run(MONDAY + timedelta(hours=1), 10 * 24 * 60, 60)
    assert len(post.sent) == 1
    with store.tx() as s:
        assert s.scalar(select(store.Contact.state)) == state


def test_an_answer_from_another_address_counts(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0], sender="The Owner <owner@elsewhere.example>")]
    run(MONDAY + timedelta(hours=1), 10 * 24 * 60, 60)
    assert len(post.sent) == 1


def test_an_answer_that_arrives_just_before_the_follow_up_wins(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0])]
    tick(MONDAY + timedelta(days=4, minutes=1))
    assert len(post.sent) == 1


def test_out_of_office_waits_a_week(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0], "Back soon", Auto_Submitted="auto-replied")]
    run(MONDAY + timedelta(hours=1), 6 * 24 * 60, 60)
    assert len(post.sent) == 1
    run(MONDAY + timedelta(days=7), 3 * 24 * 60, 60)
    assert len(post.sent) == 2


def test_three_bounces_rest_the_mailbox_for_two_weeks(post):
    start()
    run(MONDAY, 100)
    assert len(post.sent) >= 3
    post.inbox = [bounce(m) for m in post.sent[:3]]
    before = len(post.sent)
    run(MONDAY + timedelta(minutes=100), 13 * 24 * 60, 60)
    assert len(post.sent) == before
    run(MONDAY + timedelta(days=14, hours=2), 120)
    assert len(post.sent) > before


def test_a_delay_notice_is_not_a_bounce(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [bounce(post.sent[0], "delayed")]
    tick(MONDAY + timedelta(hours=1))
    with store.tx() as s:
        assert s.scalar(select(store.Contact.state)) == "sent"


@pytest.mark.parametrize("head", [b"Subject: =?b\xffd?q?x?=", b"Subject: x\r\nContent-Type: text/pl\xffain", b"Subject: x\r\nDate: \xff"])
def test_badly_made_mail_is_still_read(post, head):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [b"From: spam@else.example\r\n" + head + b"\r\n\r\nx", b"From: info@cafe0.example\r\n" + head + b"\r\n\r\nyes",
                  b"From: mailer-daemon@googlemail.com\r\n" + head + b"\r\n\r\nx", b"From: x@google.com\r\n" + head + b"\r\n\r\nx"]
    tick(MONDAY + timedelta(hours=1))
    assert state(store.Contact.state) == "replied"


def test_our_own_follow_up_in_all_mail_is_not_a_reply(post):
    start(people=DRAFT["people"][:1])
    run(MONDAY, 5 * 24 * 60, 60)
    assert len(post.sent) == 2
    post.inbox = [post.sent[1].as_bytes()]
    with store.tx() as s:
        s.execute(update(store.Mailbox).values(read_at=None))
    tick(MONDAY + timedelta(days=6))
    assert post.inbox == []
    with store.tx() as s:
        assert s.scalar(select(store.Contact.state)) == "sent"


@pytest.mark.parametrize("text, meaning", [(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)", gmail.BadLogin),
                                           (b"[ALERT] Too many simultaneous connections. (Failure)", gmail.NotSent),
                                           (b"Temporary System Error", gmail.NotSent)])
def test_only_a_refused_password_counts_as_one(real, monkeypatch, text, meaning):
    class Busy(Imap):
        def login(self, a, p): raise gmail.imaplib.IMAP4.error(text)
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Busy)
    with pytest.raises(meaning):
        gmail.read_new("me@gmail.com", "p", {}, lambda h: True)


def test_a_bounce_that_names_only_the_address_still_counts(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    m = EmailMessage()
    m["From"], m["X-Failed-Recipients"] = "mailer-daemon@googlemail.com", "info@cafe0.example"
    m.set_content("Address not found")
    other = EmailMessage()
    other["From"] = "mailer-daemon@googlemail.com"
    other.set_content("Action: failed\nFinal-Recipient: rfc822; someone@else.example")
    post.inbox = [other.as_bytes(), m.as_bytes()]
    run(MONDAY + timedelta(hours=1), 30)
    with store.tx() as s:
        assert [c.state for c in s.scalars(select(store.Contact))] == ["bounced"]
        assert s.scalar(select(store.Mailbox.bounced)) == 1


def test_a_preview_sends_and_queues_nothing(post):
    ready()
    run(MONDAY, 60)
    assert post.sent == [] and state(store.Message.id) is None


def test_stopping_in_the_middle_never_resends(post):
    start(people=DRAFT["people"][:1])
    assert engine._claim(MONDAY)  # and then the computer goes off
    engine.recover()
    run(MONDAY, 7 * 24 * 60, 60)
    assert post.sent == []


def test_one_follow_up_in_the_same_thread_and_no_more(post):
    start(people=DRAFT["people"][:1])
    run(MONDAY, 21 * 24 * 60, 60)
    first, second = post.sent
    assert second["In-Reply-To"] == first["Message-ID"] and "did you see" in second.get_content() and 'reply "stop"' in second.get_content()
    assert state(store.Campaign.status) == "done"


def test_no_reading_means_no_sending(post):
    start()
    post.read_error = gmail.NotSent()
    run(MONDAY, 60)
    assert post.sent == [] and "Couldn't read" in state(store.Mailbox.note)


def test_a_refused_password_stops_everything(post):
    start()
    post.read_error = gmail.BadLogin()
    with pytest.raises(gmail.BadLogin):
        tick(MONDAY)
    post.read_error, post.send_error = None, gmail.BadLogin()
    with pytest.raises(gmail.BadLogin):
        tick(MONDAY)
    post.send_error = None
    assert post.sent == [] and state(store.Message.status) == "waiting"
    run(MONDAY, 60)
    assert post.to()[0] == "info@cafe0.example"  # nobody was lost


def test_googles_sending_limit_rests_the_mailbox(post):
    start()
    post.send_error = gmail.LimitHit()
    tick(MONDAY)
    post.send_error = None
    run(MONDAY, 24 * 60, 30)
    assert post.sent == [] and state(store.Mailbox.note).startswith("Google turned")


def test_an_address_gmail_refuses_counts_as_a_bounce(post):
    start(people=DRAFT["people"][:1])
    post.send_error = gmail.Refused()
    tick(MONDAY)
    post.send_error = None
    run(MONDAY, 10 * 24 * 60, 60)
    assert post.sent == [] and state(store.Contact.state) == "bounced" and state(store.Mailbox.bounced) == 1


def test_pausing_holds_everything(post):
    start()
    cold_email.main(["pause"])
    run(MONDAY, 60)
    assert post.sent == []
    cold_email.main(["resume"])
    run(MONDAY, 5)
    assert len(post.sent) == 1


def test_nobody_is_written_to_twice_across_campaigns(post):
    start(people=DRAFT["people"][:1])
    assert ready(people=DRAFT["people"][:1])["skipped"][0]["why"] == "already waiting to be sent"
    tick(MONDAY)
    again = ready(people=DRAFT["people"][:2])
    assert [p["email"] for p in again["skipped"]] == ["info@cafe0.example"] and len(again["emails"]) == 1


def test_someone_who_asked_by_phone_is_left_alone_for_good(post):
    start(people=DRAFT["people"][:1])
    assert cold_email.main(["stop", "INFO@cafe0.example"]) == 0
    run(MONDAY, 60)
    assert post.sent == []
    with store.tx() as s:
        engine.settle(s, "info@cafe0.example", "replied")
    assert state(store.Contact.state) == "stop"


@pytest.mark.parametrize("change", [{"subject": "Re: our chat"}, {"body": "Hi {first name}"}, {"body": "word " * 201}, {"body": "{note} " * 30, "people": [
    {"name": "A", "email": "a@x.example", "note": "n" * 400}]}])
def test_drafts_that_break_the_rules_cannot_be_approved(change):
    with pytest.raises(ValueError):
        start(**change)
    assert state(store.Message.id) is None


@pytest.mark.parametrize("change", [{"subject": "hi\r\nBcc: all@x.example"}, {"timezone": "../../etc/passwd"}, {"people": []},
                                    {"people": [{"name": "A\nBcc: b@x.example", "email": "a@x.example"}]}])
def test_header_tricks_and_nonsense_are_refused(change):
    with pytest.raises(ValidationError):
        engine.Draft(**DRAFT | change)


def test_a_business_name_cannot_fill_in_other_fields():
    found = ready(body="Hi {business}", people=[{"name": "{note}", "email": "a@x.example", "note": "secret note"}])
    assert "secret note" not in found["emails"][0]["body"]


@pytest.mark.parametrize("address", ["x:info@cafe0.example", "info(1)@cafe0.example", "jösé@cafe0.example", "in..fo@cafe0.example"])
def test_addresses_that_mail_programs_read_differently_are_left_out(address):
    found = ready(people=[{"name": "A", "email": address, "note": "n"}])
    assert found["emails"] == [] and "isn't an email" in found["skipped"][0]["why"]


@pytest.mark.parametrize("change", [{"body": "Hi\r\x1b[2Kgone"}, {"follow": "\x1b[8mhidden"}, {"body": "\u202ereversed"}, {"subject": "a\x85b"}])
def test_nothing_can_hide_from_the_screen(change):
    with pytest.raises(ValidationError):
        engine.Draft(**DRAFT | change)
    engine.Draft(**DRAFT | {"body": "می\u200cخواهم 👩\u200d💻\n\tनमस्ते"})  # joiners that real scripts need


@pytest.mark.parametrize("change", [{"subject": "AW: Termin"}, {"subject": "{business}", "people": [{"name": "Re: us", "email": "a@x.example", "note": "n"}]}])
def test_no_pretend_replies_in_any_form(change):
    assert "Re:" in ready(**change)["problems"][0]


def test_one_working_day_across_midnight_utc_is_one_day(post):
    start(timezone="Pacific/Auckland")
    run(datetime(2027, 2, 28, 20, 0, tzinfo=timezone.utc), 7 * 60)  # 9am to 4pm on Monday there
    assert len(post.sent) == 5


def test_the_limit_rises_with_days_of_sending_only(post):
    start(people=[{"name": "A", "email": f"a{i}@x.example", "note": "n"} for i in range(50)], follow="")
    for day, most in enumerate([5, 5, 5, 5, 5, 7, 7]):  # Monday to Friday, then the next Monday and Tuesday
        before = len(post.sent)
        run(MONDAY.replace(hour=9) + timedelta(days=day + 2 * (day > 4)), 7 * 60)
        assert len(post.sent) - before == most


def test_a_stop_from_another_address_covers_both(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0], "stop", sender="The Owner <owner@elsewhere.example>")]
    tick(MONDAY + timedelta(hours=1))
    found = ready(people=[{"name": "A", "email": "owner@elsewhere.example", "note": "n"}] + DRAFT["people"][:1])
    assert [p["why"] for p in found["skipped"]] == ["asked you to stop"] * 2


def test_the_unsubscribe_button_works_from_any_account(post):
    long = "the.reception.desk+bookings@a-rather-long-business-name.example"
    start(people=[{"name": "A", "email": long, "note": "n"}])
    tick(MONDAY)
    head, = [x for x in post.sent[0].as_bytes().splitlines() if x.startswith(b"List-Unsubscribe")]
    link = gmail.re.search(r"<mailto:me@gmail\.com\?subject=(.+)>", head.decode())[1]
    m = EmailMessage()
    m["From"], m["Subject"] = "phone@elsewhere.example", unquote(link)
    m.set_content("")
    post.inbox = [m.as_bytes()]
    run(MONDAY + timedelta(hours=1), 10 * 24 * 60, 60)
    assert len(post.sent) == 1 and state(store.Contact.state) == "stop"


def test_long_ids_keep_the_thread(post):
    with store.tx() as s:
        s.execute(update(store.Mailbox).values(address="me@a-rather-long-company-name-for-a-domain.example"))
    start(people=DRAFT["people"][:1])
    run(MONDAY, 5 * 24 * 60, 60)
    first, second = (email.message_from_bytes(m.as_bytes()) for m in post.sent)
    assert second["In-Reply-To"].strip() == second["References"].strip() == first["Message-ID"].strip()


def test_an_automatic_stop_is_a_stop(post):
    start(people=DRAFT["people"][:1])
    tick(MONDAY)
    post.inbox = [reply(post.sent[0], "Please stop emailing this address.", Auto_Submitted="auto-replied")]
    run(MONDAY + timedelta(hours=1), 20 * 24 * 60, 60)
    assert len(post.sent) == 1 and state(store.Contact.state) == "stop"


def test_googles_warning_counts_from_when_it_was_sent(post):
    start()
    tick(MONDAY)
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"] = "no-reply@accounts.google.com", "Sending has been suspended", MONDAY
    m.set_content("x")
    post.inbox = [m.as_bytes()]
    run(MONDAY + timedelta(minutes=30), 13 * 24 * 60, 60)
    assert len(post.sent) == 1
    post.inbox = [m.as_bytes()]  # deleted since, so it turns up again in the trash
    run(MONDAY + timedelta(days=14), 60)
    assert len(post.sent) > 1


# ---------------------------------------------------------------- the commands

EXAMPLE = str(cold_email.Path(__file__).parents[1] / "example")


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")


@pytest.mark.parametrize("typed, queued", [("approve", 4), ("yes", 0), ("", 0)])
def test_only_the_word_approve_approves(monkeypatch, capsys, typed, queued):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: typed)
    assert cold_email.main(["approve", EXAMPLE]) == 0
    assert "Harbour Books" in capsys.readouterr().out
    with store.tx() as s:
        assert len(s.scalars(select(store.Message)).all()) == queued


def test_a_script_cannot_approve(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("approve\n"))
    assert cold_email.main(["approve", EXAMPLE]) == 1
    assert state(store.Message.id) is None and "person" in capsys.readouterr().err


def test_a_password_that_would_show_is_not_asked_for(monkeypatch, post, capsys):
    def shown(_):
        cold_email.warnings.warn("echo", cold_email.getpass.GetPassWarning)
        return PASSWORD
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    monkeypatch.setattr(cold_email.getpass, "getpass", shown)
    assert cold_email.main(["test", EXAMPLE]) == 1
    assert post.sent == [] and "can't be hidden" in capsys.readouterr().err


def test_a_mac_without_certificates_is_told_what_to_do(monkeypatch, secret, capsys):
    def check(*_):
        raise gmail.NotSent from ssl.SSLCertVerificationError()
    monkeypatch.setattr(gmail, "check", check)
    assert cold_email.main(["run"]) == 1 and "Install Certificates" in capsys.readouterr().err


def test_the_memory_stays_beside_the_tool(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "COLD_EMAIL_DB"} | {"PYTHONPATH": str(cold_email.Path(store.__file__).parent)}
    found = subprocess.run([sys.executable, "-c", "import store; print(store.FILE)"], cwd=tmp_path, env=env, capture_output=True, text=True, check=True).stdout
    assert cold_email.Path(found.strip()) == cold_email.Path(store.__file__).resolve().with_name("cold-email.db")


TOML = 'title = "Prüfung"\ntimezone = "Asia/Tokyo"\nsubject = "質問 {business}"\nbody = "سلام {note}"\n'


def folder(tmp_path, people, toml=TOML.encode()):
    (tmp_path / "campaign.toml").write_bytes(toml)
    (tmp_path / "people.csv").write_bytes(people)
    return str(tmp_path)


@pytest.mark.parametrize("people", [
    "name,email,note\nカフェ,a@x.example,\"良い, 本当に\"\n",
    "name, email, note\nカフェ, a@x.example, \"良い, 本当に\"\n",
    "\ufeffName;Email;Note\r\nカフェ;a@x.example;良い, 本当に\r\n;;\r\n",  # Excel where commas are decimal points
    " NAME \tEMAIL\tNOTE\tPhone\nカフェ\ta@x.example\t良い, 本当に\t1\n",
    "name,email,note\rカフェ,a@x.example,\"良い, 本当に\"\r"])
def test_lists_from_any_spreadsheet_load(tmp_path, people):
    p, = cold_email.load(folder(tmp_path, people.encode(), b"\xef\xbb\xbf" + TOML.replace("\n", "\r\n").encode())).people
    assert (p.name, p.email, p.note) == ("カフェ", "a@x.example", "良い, 本当に")


@pytest.mark.parametrize("people, words", [
    (b"", "first line"), (b"name,email,note\n,,\n", "no people"), (b"business,mail\nA,a@x.example\n", "first line"),
    (b"name,email,note\nA,a@x.example,nice menu, and eggs\n", "Line 2"), ("name,email,note\nCafé,a@x.example,n\n".encode("cp1252"), "UTF-8"),
    ("name,email\nA,a@x.example\n".encode("utf-16"), "UTF-8"), (b"name,email,note\nA,a@x.example,\"never closed\nB,b@x.example,n\n", "single line"),
    (b"name,email,note\n,a@x.example,n\n", "people number 1 name")])
def test_mistakes_in_a_list_are_explained(tmp_path, capsys, people, words):
    assert cold_email.main(["preview", folder(tmp_path, people)]) == 1
    assert words in capsys.readouterr().err


@pytest.mark.parametrize("toml, words", [(TOML.replace('"', "\u201c"), "straight"), (TOML + 'follow_up = "Hi"\n', "follow_up"), (TOML.replace("Asia/Tokyo", "Tokyo"), "time zone"),
                                         (TOML.replace("سلام {note}", " "), "is empty"), (TOML.replace("سلام", "\\u001b[8m"), "hidden")])
def test_mistakes_in_a_campaign_are_explained(tmp_path, capsys, toml, words):
    assert cold_email.main(["preview", folder(tmp_path, b"name,email,note\nA,a@x.example,n\n", toml.encode())]) == 1
    assert words in capsys.readouterr().err


def test_a_file_that_cannot_be_opened_is_explained(tmp_path, capsys):
    folder(tmp_path, b"")
    (tmp_path / "people.csv").unlink()
    (tmp_path / "people.csv").mkdir()  # like a file Excel has locked, it exists but won't open
    assert cold_email.main(["preview", str(tmp_path)]) == 1 and "Can't open" in capsys.readouterr().err
    assert cold_email.main(["preview", str(tmp_path / "campaign.toml")]) == 1 and "Give the folder" in capsys.readouterr().err


def test_an_old_screen_can_still_show_every_script(tmp_path):
    people = "name,email,note\nカフェ,a@x.example,n\n".encode()
    # a real second process, with a Western Windows code page
    done = subprocess.run([sys.executable, cold_email.__file__, "preview", folder(tmp_path, people)], env=os.environ | {"PYTHONIOENCODING": "cp1252"}, capture_output=True)
    assert done.returncode == 0 and b"a@x.example" in done.stdout


def test_a_test_goes_only_to_yourself(post, secret):
    assert cold_email.main(["test", EXAMPLE]) == 0
    assert post.to() == ["me@gmail.com"] and state(store.Contact.email) is None


def test_a_normal_password_is_turned_away_unused(monkeypatch, post, capsys):
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "hunter2")
    assert cold_email.main(["test", EXAMPLE]) == 1
    assert post.sent == [] and "app password" in capsys.readouterr().err


def test_setup_saves_everything_but_the_password(monkeypatch, secret):
    store.Base.metadata.drop_all(store.engine)
    answers = iter(["Me@gmail.com", "Sam Lee", "1 High Street, Leeds, UK"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(gmail, "check", lambda a, p: {"INBOX": [1, 5]})
    assert cold_email.main(["setup"]) == 0
    assert state(store.Mailbox.address) == "me@gmail.com"
    saved = b"".join(p.read_bytes() for p in cold_email.Path(store.FILE).parent.glob("*.db*"))
    assert b"Sam Lee" in saved and PASSWORD.encode() not in saved


def test_missing_files_and_no_setup_are_explained(capsys):
    assert cold_email.main(["preview", "nowhere"]) == 1 and "Can't find" in capsys.readouterr().err
    store.Base.metadata.drop_all(store.engine)
    assert cold_email.main(["status"]) == 1 and "setup" in capsys.readouterr().err


# ---------------------------------------------------------------- the real mailbox code, against pretend servers

REAL_SEND, REAL_READ = gmail.send, gmail.read_new


@pytest.fixture
def real(post, monkeypatch):
    monkeypatch.setattr(gmail, "send", REAL_SEND)
    monkeypatch.setattr(gmail, "read_new", REAL_READ)


class Imap:
    mail = {5: b"From: old@x.example\r\nSubject: old\r\n\r\nold", 6: b"From: friend@x.example\r\nSubject: private\r\n\r\nprivate",
            7: b"From: info@cafe0.example\r\nSubject: Re: hi\r\n\r\nyes"}
    opened = []
    def __init__(self, host, **_): assert host == "imap.gmail.com"
    def login(self, a, p): pass
    def logout(self): pass
    def list(self): return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/Alle Nachrichten"', b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"']
    def select(self, folder, readonly): assert readonly; self.folder = folder; return "OK", [b"3"]
    def response(self, _): return "UIDVALIDITY", [b"9"]
    def uid(self, what, *a):
        mail = self.mail if "Alle" in self.folder else {}
        if what == "SEARCH":
            return "OK", [b" ".join(str(u).encode() for u in mail)]
        uids, full = a[0].split(","), "PEEK[]" in a[1]
        if full:
            self.opened.extend(uids)
        return "OK", [x for u in uids for x in ((f"1 (UID {u} BODY[] {{9}}".encode(), mail[int(u)] if full else mail[int(u)].split(b"\r\n\r\n")[0]), b")")]


def test_only_new_mail_about_us_is_opened(real, monkeypatch):
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Imap)
    Imap.opened = []
    raws, marks = gmail.read_new("me@gmail.com", "p", {}, lambda h: True)
    assert raws == [] and Imap.opened == [] and marks['"[Gmail]/Alle Nachrichten"'] == [9, 7]
    people = {"info@cafe0.example"}
    raws, marks = gmail.read_new("me@gmail.com", "p", {'"[Gmail]/Alle Nachrichten"': [9, 5], '"[Gmail]/Spam"': [9, 0]},
                                 lambda h: gmail.concerns_us(h, people, {}, "me@gmail.com"))
    assert Imap.opened == ["7"] and len(raws) == 1 and gmail.meaning(raws[0], people, {}) == ("info@cafe0.example", "replied")


@pytest.mark.parametrize("asked, answer", [("LIST", "NO"), ("SEARCH", "NO"), ("HEADER", "NO"), ("PEEK[]", "NO"), ("HEADER", "nothing"), ("PEEK[]", "nothing")])
def test_when_google_says_no_it_is_not_no_mail(real, monkeypatch, asked, answer):
    class No(Imap):
        def list(self): return ("NO", [b"busy"]) if asked == "LIST" else super().list()
        def uid(self, what, *a):
            if asked in (what, *a) or what == "FETCH" and asked in a[1]:
                return ("NO", [b"busy"]) if answer == "NO" else ("OK", [None])
            return super().uid(what, *a)
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", No)
    with pytest.raises(gmail.NotSent):
        gmail.read_new("me@gmail.com", "p", {'"[Gmail]/Alle Nachrichten"': [9, 5], '"[Gmail]/Spam"': [9, 0]}, lambda h: True)


@pytest.mark.parametrize("place", [{'"[Gmail]/All Mail"': [9, 6]}, {'"[Gmail]/Alle Nachrichten"': [8, 900]}])
def test_losing_our_place_looks_back_instead_of_skipping(real, monkeypatch, place):
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Imap)
    raws, marks = gmail.read_new("me@gmail.com", "p", place, lambda h: "cafe0" in h["From"])
    assert len(raws) == 1 and marks['"[Gmail]/Alle Nachrichten"'] == [9, 7]


def test_a_stop_deleted_by_hand_is_still_read(real, monkeypatch):
    class Binned(Imap):
        def list(self): return "OK", [b'(\\All) "/" "[Gmail]/All Mail"', b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Papierkorb Alle"']
        def uid(self, what, *a): return ("OK", [b""]) if "All Mail" in self.folder else super().uid(what, *a)
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", Binned)
    raws, _ = gmail.read_new("me@gmail.com", "p", {'"[Gmail]/All Mail"': [9, 9], '"[Gmail]/Papierkorb Alle"': [9, 6]}, lambda h: True)
    assert len(raws) == 1


def smtp(monkeypatch, fail_at, error):
    class Smtp:
        def __init__(self, host, port, timeout): assert (host, port) == ("smtp.gmail.com", 587)
        def starttls(self, context): assert context.check_hostname
        def login(self, *a): self._at("login")
        def send_message(self, m): self._at("send")
        def close(self): pass
        def _at(self, step):
            if step == fail_at:
                raise error
    monkeypatch.setattr(gmail.smtplib, "SMTP", Smtp)


@pytest.mark.parametrize("step, error, meaning", [
    ("login", gmail.smtplib.SMTPAuthenticationError(535, b"no"), gmail.BadLogin),
    ("login", gmail.smtplib.SMTPAuthenticationError(454, b"later"), gmail.NotSent),
    ("send", gmail.smtplib.SMTPRecipientsRefused({"a": (550, b"no such user")}), gmail.Refused),
    ("send", gmail.smtplib.SMTPRecipientsRefused({"a": (451, b"later")}), gmail.NotSent),
    ("send", gmail.smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded"), gmail.LimitHit),
    ("send", gmail.smtplib.SMTPServerDisconnected("gone"), gmail.smtplib.SMTPServerDisconnected),  # unclear, so not resent
])
def test_gmails_answers_are_read_correctly(real, monkeypatch, step, error, meaning):
    smtp(monkeypatch, step, error)
    with pytest.raises(meaning):
        gmail.send("a@gmail.com", "p", EmailMessage())
