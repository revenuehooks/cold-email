"""What the tool remembers, in one SQLite file. The app password is never written here."""

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import JSON, URL, DateTime, ForeignKey, Integer, String, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

# Beside this file, wherever it's run from, so nobody who said stop is forgotten.
FILE = os.environ.get("COLD_EMAIL_DB") or str(Path(__file__).resolve().with_name("cold-email.db"))


def new_id() -> str:
    return uuid.uuid4().hex


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(v: datetime) -> datetime:
    """SQLite hands back times without a time zone. They're all UTC."""
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


Stamp = DateTime(timezone=True)


class Mailbox(Base):
    """The one Gmail this folder sends from."""
    __tablename__ = "mailbox"
    address: Mapped[str] = mapped_column(String(254), primary_key=True)
    sender: Mapped[str] = mapped_column(String(80))
    postal: Mapped[str] = mapped_column(String(200))
    marks: Mapped[dict] = mapped_column(JSON, default=dict)  # how far each folder has been read
    sent: Mapped[int] = mapped_column(Integer, default=0)  # since the last rest
    bounced: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(300), default="")
    next_at: Mapped[datetime | None] = mapped_column(Stamp)
    rest_until: Mapped[datetime | None] = mapped_column(Stamp)
    read_at: Mapped[datetime | None] = mapped_column(Stamp)


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    title: Mapped[str] = mapped_column(String(80))
    timezone: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(10), default="running")  # running paused done
    created_at: Mapped[datetime] = mapped_column(Stamp, default=now)


class Message(Base):
    """One email, exactly as approved."""
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    campaign_id: Mapped[str] = mapped_column(String(32), ForeignKey("campaigns.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    follow: Mapped[bool] = mapped_column(default=False)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(254))
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(String(6000))
    # waiting sending sent replied stopped bounced skipped unknown
    status: Mapped[str] = mapped_column(String(10), default="waiting")
    message_id: Mapped[str] = mapped_column(String(300), default="")
    due_at: Mapped[datetime | None] = mapped_column(Stamp)
    sent_at: Mapped[datetime | None] = mapped_column(Stamp)


class Contact(Base):
    """Everyone you've written to, and whether you may again."""
    __tablename__ = "contacts"
    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    state: Mapped[str] = mapped_column(String(10))  # sent replied bounced closed stop
    since: Mapped[datetime] = mapped_column(Stamp, default=now)


engine = create_engine(URL.create("sqlite", database=FILE), connect_args={"check_same_thread": False, "timeout": 15})


@event.listens_for(engine, "connect")
def _pragmas(conn, _):
    conn.isolation_level = None  # so _begin below decides how transactions start
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")


@event.listens_for(engine, "begin")
def _begin(conn):
    conn.exec_driver_sql("BEGIN IMMEDIATE")  # one at a time, so two copies of this program can't trip over each other


_Session = sessionmaker(engine, expire_on_commit=False)


@contextmanager
def tx():
    """One transaction: commits on success, rolls back on error."""
    with _Session() as s, s.begin():
        yield s


def create_all() -> None:
    Base.metadata.create_all(engine)
