from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import json
import os
import secrets
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from typing import List
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from flask_sqlalchemy import SQLAlchemy
from pywebpush import WebPushException, webpush
from py_vapid import Vapid
from requests.exceptions import RequestException
from sqlalchemy import func
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from werkzeug.security import check_password_hash, generate_password_hash

from recovery_email import recovery_configured, send_login_code_email, send_password_reset_email

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("LFS_SECRET_KEY", "dev-secret-key")

_db_path = os.environ.get("LFS_DB_PATH")
if _db_path:
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{_db_path}"
else:
    _db_name = os.environ.get("LFS_DB_NAME", "last_fan_standing.db")
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{_db_name}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=21)
app.config.update(
    PUBLIC_BASE_URL=os.environ.get("LFS_PUBLIC_BASE_URL", "").rstrip("/"),
    SMTP_HOST=os.environ.get("LFS_SMTP_HOST", ""),
    SMTP_PORT=int(os.environ.get("LFS_SMTP_PORT", "587")),
    SMTP_USERNAME=os.environ.get("LFS_SMTP_USERNAME", ""),
    SMTP_PASSWORD=os.environ.get("LFS_SMTP_PASSWORD", ""),
    SMTP_FROM=os.environ.get("LFS_SMTP_FROM", ""),
    SMTP_SSL=os.environ.get("LFS_SMTP_SSL", "0") == "1",
)

# Set LFS_NOTIFICATIONS=1 to enable the push-notification feature.
NOTIFICATIONS_ENABLED: bool = os.environ.get("LFS_NOTIFICATIONS", "0") == "1"
NOTIFICATION_POLL_MINUTES = max(1, int(os.environ.get("LFS_NOTIFICATION_POLL_MINUTES", "5")))

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"

# --- Web Push (VAPID) configuration -----------------------------------------
# NOTE: iOS Safari only supports Web Push for sites that have been added to the
# Home Screen as an installed web app (iOS 16.4+). In a normal Safari tab, iOS
# does not support the Push API at all. This is a platform limitation, not a
# bug in this app - see the notifications page for the user-facing caveat.
VAPID_CLAIM_EMAIL = os.environ.get("LFS_VAPID_SUBJECT", "https://lastfanstanding.uk")


def _vapid_private_key_path() -> Path:
    configured = os.environ.get("LFS_VAPID_PRIVATE_KEY_FILE")
    if configured:
        return Path(configured)
    instance_dir = Path(app.instance_path)
    instance_dir.mkdir(parents=True, exist_ok=True)
    return instance_dir / "vapid_private_key.pem"


def _load_or_create_vapid_private_key() -> ec.EllipticCurvePrivateKey:
    key_path = _vapid_private_key_path()
    if not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        generated = ec.generate_private_key(ec.SECP256R1())
        pem_bytes = generated.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        fd, temporary_path = tempfile.mkstemp(prefix=".vapid-", dir=key_path.parent)
        try:
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(pem_bytes)
                key_file.flush()
                os.fsync(key_file.fileno())
            try:
                os.link(temporary_path, key_path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary_path)
    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
        raise ValueError("The VAPID private key must use the P-256 curve.")
    return private_key


def get_vapid_private_key_pem() -> str:
    private_key = _load_or_create_vapid_private_key()
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def get_vapid_public_key_b64() -> str:
    public_key = _load_or_create_vapid_private_key().public_key()
    raw_point = public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(raw_point).rstrip(b"=").decode("utf-8")


class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    phone = db.Column(db.String(30), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)

    def get_id(self) -> str:
        # Changing the password invalidates sessions and remember cookies everywhere.
        tag = hmac.new(str(app.config["SECRET_KEY"]).encode(), self.password_hash.encode(), hashlib.sha256).hexdigest()
        return f"{self.id}:{tag}"


class PasswordResetToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    password_fingerprint = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    used_at = db.Column(db.DateTime, nullable=True)


class RecoveryRateLimit(db.Model):
    key = db.Column(db.String(64), primary_key=True)
    window = db.Column(db.Integer, primary_key=True)
    count = db.Column(db.Integer, nullable=False)


class LoginCode(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False)
    password_fingerprint = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    used_at = db.Column(db.DateTime, nullable=True)


class Competition(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    code = db.Column(db.String(20), unique=True, nullable=False)
    admin_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    start_matchweek = db.Column(db.Integer, default=1)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    archived_at = db.Column(db.DateTime, nullable=True)
    winner_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)


class CompetitionMember(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    lives = db.Column(db.Integer, default=3)
    active = db.Column(db.Boolean, default=True)
    joined_at = db.Column(db.DateTime, default=datetime.utcnow)


class CompetitionPaymentStatus(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    paid = db.Column(db.Boolean, default=False)

    __table_args__ = (
        db.UniqueConstraint("competition_id", "user_id", name="uix_competition_user_payment"),
    )


class Selection(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    matchweek = db.Column(db.Integer, nullable=False)
    team_name = db.Column(db.String(80), nullable=False)
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("competition_id", "user_id", "matchweek", name="uix_user_week"),
    )


class MatchweekOutcome(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False)
    matchweek = db.Column(db.Integer, nullable=False)
    resolved = db.Column(db.Boolean, default=False)

    __table_args__ = (
        db.UniqueConstraint("competition_id", "matchweek", name="uix_competition_week_outcome"),
    )


class MemberMatchweekResolution(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    matchweek = db.Column(db.Integer, nullable=False)
    lost_life = db.Column(db.Boolean, default=False)

    __table_args__ = (
        db.UniqueConstraint("competition_id", "user_id", "matchweek", name="uix_member_week_resolution"),
    )


class FixtureResult(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    matchweek = db.Column(db.Integer, nullable=False)
    home_team = db.Column(db.String(80), nullable=False)
    away_team = db.Column(db.String(80), nullable=False)
    result = db.Column(db.String(20), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("matchweek", "home_team", "away_team", name="uix_fixture_result"),
    )


class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    endpoint = db.Column(db.String(500), nullable=False, unique=True)
    p256dh = db.Column(db.String(200), nullable=False)
    auth = db.Column(db.String(200), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class NotificationPreference(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True)
    deadline_48h = db.Column(db.Boolean, default=False)
    deadline_24h = db.Column(db.Boolean, default=False)
    deadline_passed = db.Column(db.Boolean, default=False)
    results_confirmed = db.Column(db.Boolean, default=False)
    # Set the first time the user enables push or saves the form; until then the first
    # successful device activation switches all four categories on by default.
    activated_at = db.Column(db.DateTime, nullable=True)


class NotificationLog(db.Model):
    """One row per user / competition / matchweek / category: the event has been raised
    for that user. Per-device outcomes live in NotificationDelivery."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    competition_id = db.Column(db.Integer, db.ForeignKey("competition.id"), nullable=False, index=True)
    matchweek = db.Column(db.Integer, nullable=False)
    notification_type = db.Column(db.String(30), nullable=False)
    sent_at = db.Column(db.DateTime, default=datetime.utcnow)
    # The matchweek deadline this notification was raised for. If an admin later moves the
    # fixture (new deadline), the row is reset and the notification can go out again.
    deadline_at = db.Column(db.DateTime, nullable=True)

    __table_args__ = (
        db.UniqueConstraint(
            "user_id", "competition_id", "matchweek", "notification_type",
            name="uix_notification_log",
        ),
    )


class NotificationDelivery(db.Model):
    """Per-device delivery record for a NotificationLog entry."""
    id = db.Column(db.Integer, primary_key=True)
    log_id = db.Column(db.Integer, db.ForeignKey("notification_log.id"), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey("push_subscription.id"), nullable=False, index=True)
    status = db.Column(db.String(10), nullable=False)  # pending | sent | failed
    attempts = db.Column(db.Integer, nullable=False, default=0)
    last_error = db.Column(db.String(200), nullable=True)
    last_attempt_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint("log_id", "subscription_id", name="uix_notification_delivery"),
    )


@login_manager.user_loader
def load_user(user_id: str):
    try:
        identifier, _ = user_id.split(":", 1)
        user = db.session.get(User, int(identifier))
    except (ValueError, AttributeError):
        return None
    if user and secrets.compare_digest(user.get_id().encode(), user_id.encode()):
        return user
    return None


def get_schedule() -> List[dict]:
    base_time = datetime.utcnow().replace(minute=0, second=0, microsecond=0)
    return [
        {
            "week": 1,
            "kickoff": base_time + timedelta(days=3, hours=2),
            "fixtures": [
                {"home": "Arsenal", "away": "Leicester", "winner": "Arsenal"},
                {"home": "Chelsea", "away": "Brighton", "winner": "Chelsea"},
                {"home": "Tottenham", "away": "Man United", "winner": "Tottenham"},
            ],
        },
        {
            "week": 2,
            "kickoff": base_time + timedelta(days=10, hours=2),
            "fixtures": [
                {"home": "Liverpool", "away": "Everton", "winner": "Liverpool"},
                {"home": "Man City", "away": "Fulham", "winner": "Man City"},
                {"home": "Newcastle", "away": "West Ham", "winner": "Newcastle"},
            ],
        },
        {
            "week": 3,
            "kickoff": base_time + timedelta(days=17, hours=2),
            "fixtures": [
                {"home": "Aston Villa", "away": "Crystal Palace", "winner": "Aston Villa"},
                {"home": "Bournemouth", "away": "Southampton", "winner": "Bournemouth"},
                {"home": "Brentford", "away": "Wolves", "winner": "Brentford"},
            ],
        },
        {
            "week": 4,
            "kickoff": base_time + timedelta(days=24, hours=2),
            "fixtures": [
                {"home": "Nottingham Forest", "away": "Ipswich", "winner": "Nottingham Forest"},
                {"home": "Sunderland", "away": "Burnley", "winner": "Sunderland"},
                {"home": "Sheffield United", "away": "Luton", "winner": "Sheffield United"},
            ],
        },
        {
            "week": 5,
            "kickoff": base_time + timedelta(days=31, hours=2),
            "fixtures": [
                {"home": "Arsenal", "away": "Liverpool", "winner": "Liverpool"},
                {"home": "Chelsea", "away": "Man City", "winner": "Man City"},
                {"home": "Tottenham", "away": "Brighton", "winner": "Brighton"},
            ],
        },
        {
            "week": 6,
            "kickoff": base_time + timedelta(days=38, hours=2),
            "fixtures": [
                {"home": "Man United", "away": "Arsenal", "winner": "Man United"},
                {"home": "Everton", "away": "Chelsea", "winner": "Chelsea"},
                {"home": "Fulham", "away": "Tottenham", "winner": "Tottenham"},
            ],
        },
    ]


SCHEDULE = get_schedule()
FIXTURES_CSV_PATH = Path(__file__).parent / "files" / "202627 EPL fixtures.csv"

# EPL fixture kickoff times are published in UK local time (BST in summer, GMT in
# winter), but the rest of the app compares everything against datetime.utcnow().
UK_TIMEZONE = ZoneInfo("Europe/London")


def parse_uk_kickoff_to_utc(date_str: str) -> datetime | None:
    """Parse a 'DD/MM/YYYY HH:MM' UK-local kickoff time into a naive UTC datetime."""
    try:
        naive_local = datetime.strptime(date_str, "%d/%m/%Y %H:%M")
    except ValueError:
        return None
    return naive_local.replace(tzinfo=UK_TIMEZONE).astimezone(timezone.utc).replace(tzinfo=None)


def load_fixtures_from_csv() -> List[dict]:
    if not FIXTURES_CSV_PATH.exists():
        return []

    grouped: dict[int, list[dict]] = {}
    with FIXTURES_CSV_PATH.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            matchweek = int(row["Round Number"])
            grouped.setdefault(matchweek, []).append({
                "match_number": row["Match Number"],
                "home_team": row["Home Team"],
                "away_team": row["Away Team"],
                "location": row["Location"],
                "date": row["Date"],
            })

    return [
        {
            "matchweek": matchweek,
            "fixtures": grouped[matchweek],
        }
        for matchweek in sorted(grouped)
    ]


def update_fixture_schedule(match_number: str, new_matchweek: int, new_date: str) -> None:
    """Rewrite the fixtures CSV, updating a single fixture's round number / kickoff date."""
    if not FIXTURES_CSV_PATH.exists():
        raise FileNotFoundError(FIXTURES_CSV_PATH)

    with FIXTURES_CSV_PATH.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = list(reader)

    found = False
    for row in rows:
        if row["Match Number"] == str(match_number):
            row["Round Number"] = str(new_matchweek)
            row["Date"] = new_date
            found = True
            break

    if not found:
        raise ValueError(f"No fixture found with Match Number {match_number}")

    tmp_path = FIXTURES_CSV_PATH.with_suffix(".tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    tmp_path.replace(FIXTURES_CSV_PATH)


FIXTURES_BY_MATCHWEEK = load_fixtures_from_csv()
FILES_DIR = Path(__file__).parent / "files"

FIXTURE_INDEX_CACHE = {
    "source_id": None,
    "matchweek_data": {},
    "kickoffs": {},
    "all_matchweeks": [],
}
FIXTURE_ROWS_CACHE = {
    "rows": [],
    "expires_at": 0.0,
    "fingerprint": None,
}
STARTUP_INITIALISED = False


def get_fixture_index() -> dict:
    source_id = id(FIXTURES_BY_MATCHWEEK)
    if FIXTURE_INDEX_CACHE["source_id"] == source_id:
        return FIXTURE_INDEX_CACHE

    matchweek_data: dict[int, dict] = {}
    kickoffs: dict[int, datetime | None] = {}
    all_matchweeks: list[int] = []

    for entry in FIXTURES_BY_MATCHWEEK:
        week = entry["matchweek"]
        all_matchweeks.append(week)
        matchweek_data[week] = {
            "matchweek": week,
            "fixtures": [
                {
                    "home": fixture["home_team"],
                    "away": fixture["away_team"],
                    "winner": None,
                }
                for fixture in entry["fixtures"]
            ],
        }

        kickoff_times = [
            parsed for fixture in entry["fixtures"]
            if (parsed := parse_uk_kickoff_to_utc(fixture["date"])) is not None
        ]
        kickoffs[week] = min(kickoff_times) if kickoff_times else None

    FIXTURE_INDEX_CACHE["source_id"] = source_id
    FIXTURE_INDEX_CACHE["matchweek_data"] = matchweek_data
    FIXTURE_INDEX_CACHE["kickoffs"] = kickoffs
    FIXTURE_INDEX_CACHE["all_matchweeks"] = all_matchweeks
    return FIXTURE_INDEX_CACHE


def get_matchweek_data(matchweek: int) -> dict:
    fixture_index = get_fixture_index()
    return fixture_index["matchweek_data"].get(matchweek, {"matchweek": matchweek, "fixtures": []})


def get_matchweek_kickoff(matchweek: int):
    fixture_index = get_fixture_index()
    return fixture_index["kickoffs"].get(matchweek)


def get_matchweek_deadline(matchweek: int) -> datetime | None:
    kickoff = get_matchweek_kickoff(matchweek)
    if kickoff is None:
        return None

    return kickoff - timedelta(hours=3)


def get_upcoming_matchweek(now: datetime | None = None) -> int:
    current_time = now or datetime.utcnow()
    fixture_index = get_fixture_index()
    all_matchweeks = fixture_index["all_matchweeks"]
    for week in all_matchweeks:
        kickoff = get_matchweek_kickoff(week)
        if kickoff and kickoff > current_time:
            return week
    return all_matchweeks[-1] if all_matchweeks else 1


def normalise_team_name(team_name: str) -> str:
    return (
        team_name.lower()
        .replace("&", "and")
        .replace(" ", "")
        .replace("-", "")
        .replace("'", "")
        .replace(".", "")
    )


def get_team_badge_filename(team_name: str) -> str | None:
    badge_map = {
        "arsenal": "arsenal.png",
        "astonvilla": "astonvilla.png",
        "bournemouth": "bournemouth.png",
        "brentford": "brentford.png",
        "brighton": "brighton.png",
        "brightonandhovealbion": "brighton.png",
        "chelsea": "chelsea.png",
        "coventry": "coventry.png",
        "crystalpalace": "crystalpalace.png",
        "everton": "everton.png",
        "forest": "forest.png",
        "nottinghamforest": "nottmforest.png",
        "nottmforest": "nottmforest.png",
        "fulham": "fulham.png",
        "hull": "hull.png",
        "ipswich": "ipswich.png",
        "leeds": "leeds.png",
        "liverpool": "liverpool.png",
        "mancity": "mancity.png",
        "manutd": "manutd.png",
        "newcastle": "newcastle.png",
        "spurs": "spurs.png",
        "tottenham": "spurs.png",
        "tottenhamhotspur": "spurs.png",
        "sunderland": "sunderland.png",
    }
    return badge_map.get(normalise_team_name(team_name))


def get_team_short_name(team_name: str) -> str:
    short_name_map = {
        "Crystal Palace": "Palace",
        "Nott'm Forest": "Forest",
        "Nottingham Forest": "Forest",
    }
    return short_name_map.get(team_name, team_name)


def get_team_fixtures(
    team_name: str,
    result_lookup: dict[tuple[int, str, str], str] | None = None,
    now: datetime | None = None,
) -> dict:
    result_lookup = result_lookup or {}
    fixtures = []
    for entry in FIXTURES_BY_MATCHWEEK:
        for fixture in entry["fixtures"]:
            if fixture["home_team"] != team_name and fixture["away_team"] != team_name:
                continue

            kickoff = None
            raw_date = fixture.get("date")
            if raw_date:
                kickoff = parse_uk_kickoff_to_utc(raw_date)

            result_value = result_lookup.get((entry["matchweek"], fixture["home_team"], fixture["away_team"]))
            if result_value is None:
                result = FixtureResult.query.filter_by(
                    matchweek=entry["matchweek"],
                    home_team=fixture["home_team"],
                    away_team=fixture["away_team"],
                ).first()
                result_value = result.result if result else None

            result_status = None
            if result_value:
                if result_value == "draw":
                    result_status = "draw"
                elif fixture["home_team"] == team_name and result_value == "home_win":
                    result_status = "win"
                elif fixture["away_team"] == team_name and result_value == "away_win":
                    result_status = "win"
                elif fixture["home_team"] == team_name and result_value == "away_win":
                    result_status = "loss"
                elif fixture["away_team"] == team_name and result_value == "home_win":
                    result_status = "loss"

            fixtures.append({
                "matchweek": entry["matchweek"],
                "home_team": fixture["home_team"],
                "away_team": fixture["away_team"],
                "opponent_team": fixture["away_team"] if fixture["home_team"] == team_name else fixture["home_team"],
                "opponent_short_name": get_team_short_name(
                    fixture["away_team"] if fixture["home_team"] == team_name else fixture["home_team"]
                ),
                "is_home": fixture["home_team"] == team_name,
                "kickoff": kickoff,
                "badge_filename": get_team_badge_filename(fixture["away_team"] if fixture["home_team"] == team_name else fixture["home_team"]),
                "date_label": kickoff.strftime("%a %d %b %H:%M") if kickoff else "TBC",
                "result_status": result_status,
            })

    current_time = now or datetime.utcnow()

    for fixture in fixtures:
        fixture["is_played"] = fixture["kickoff"] is not None and fixture["kickoff"] < current_time
        fixture["is_next"] = False

    next_fixture = next(
        (fixture for fixture in fixtures if fixture["kickoff"] is None or fixture["kickoff"] >= current_time),
        None,
    )
    if next_fixture is not None:
        next_fixture["is_next"] = True

    return {
        "team": team_name,
        "slug": normalise_team_name(team_name),
        "badge_filename": get_team_badge_filename(team_name),
        "fixtures": fixtures,
        "played_count": sum(1 for fixture in fixtures if fixture["is_played"]),
    }


def build_fixture_rows(
    result_lookup: dict[tuple[int, str, str], str] | None = None,
    now: datetime | None = None,
) -> list[dict]:
    teams = sorted({
        fixture["home_team"]
        for entry in FIXTURES_BY_MATCHWEEK
        for fixture in entry["fixtures"]
    } | {
        fixture["away_team"]
        for entry in FIXTURES_BY_MATCHWEEK
        for fixture in entry["fixtures"]
    })

    return [get_team_fixtures(team, result_lookup=result_lookup, now=now) for team in teams]


def _get_fixture_results_signature() -> tuple[int, int]:
    count, max_id = db.session.query(
        func.count(FixtureResult.id),
        func.max(FixtureResult.id),
    ).one()
    return int(count or 0), int(max_id or 0)


def _build_fixture_results_lookup() -> dict[tuple[int, str, str], str]:
    return {
        (item.matchweek, item.home_team, item.away_team): item.result
        for item in FixtureResult.query.all()
        if item.result
    }


def get_cached_fixture_rows(cache_seconds: int = 120) -> list[dict]:
    now_mono = monotonic()
    signature = _get_fixture_results_signature()
    cache_valid = (
        FIXTURE_ROWS_CACHE["rows"]
        and FIXTURE_ROWS_CACHE["fingerprint"] == signature
        and now_mono < FIXTURE_ROWS_CACHE["expires_at"]
    )
    if cache_valid:
        return FIXTURE_ROWS_CACHE["rows"]

    rows = build_fixture_rows(result_lookup=_build_fixture_results_lookup(), now=datetime.utcnow())
    FIXTURE_ROWS_CACHE["rows"] = rows
    FIXTURE_ROWS_CACHE["fingerprint"] = signature
    FIXTURE_ROWS_CACHE["expires_at"] = now_mono + cache_seconds
    return rows


def invalidate_fixture_rows_cache() -> None:
    FIXTURE_ROWS_CACHE["rows"] = []
    FIXTURE_ROWS_CACHE["fingerprint"] = None
    FIXTURE_ROWS_CACHE["expires_at"] = 0.0


def get_competition_schedule(competition: Competition) -> List[dict]:
    start = competition.start_matchweek
    return [entry for entry in FIXTURES_BY_MATCHWEEK if start <= entry["matchweek"] <= start + 2]


def sync_admin_status() -> None:
    target_email = "jamie.clarke20@hotmail.co.uk"
    target_user = User.query.filter_by(email=target_email).first()

    if target_user is not None:
        target_user.is_admin = True
        db.session.add(target_user)
    else:
        for user in User.query.all():
            user.is_admin = True
            db.session.add(user)

    db.session.commit()


def ensure_default_admin_account() -> None:
    default_name = "Jamie C"
    default_email = "jamie.clarke20@hotmail.co.uk"
    default_phone = "07469198329"
    default_password = "charlton20"

    user = User.query.filter_by(email=default_email).first()
    if user is None:
        user = User.query.filter_by(phone=default_phone).first()

    if user is None:
        user = User(name=default_name, email=default_email, phone=default_phone, is_admin=True)
        user.set_password(default_password)
        db.session.add(user)
    else:
        user.name = default_name
        user.email = default_email
        user.phone = default_phone
        user.is_admin = True

    db.session.commit()


def ensure_performance_indexes() -> None:
    """Add indexes for databases created before the index=True columns above existed.

    db.create_all() only adds indexes when creating a brand new table, so an
    already-deployed SQLite database needs these added explicitly. CREATE INDEX IF
    NOT EXISTS makes this a safe no-op once the index is present (including on a
    fresh DB, where db.create_all() already created it under the same name).
    """
    index_statements = [
        "CREATE INDEX IF NOT EXISTS ix_competition_member_competition_id ON competition_member (competition_id)",
        "CREATE INDEX IF NOT EXISTS ix_competition_member_user_id ON competition_member (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_competition_payment_status_competition_id ON competition_payment_status (competition_id)",
        "CREATE INDEX IF NOT EXISTS ix_competition_payment_status_user_id ON competition_payment_status (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_selection_competition_id ON selection (competition_id)",
        "CREATE INDEX IF NOT EXISTS ix_selection_user_id ON selection (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_member_matchweek_resolution_competition_id ON member_matchweek_resolution (competition_id)",
        "CREATE INDEX IF NOT EXISTS ix_member_matchweek_resolution_user_id ON member_matchweek_resolution (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_notification_log_user_id ON notification_log (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_notification_log_competition_id ON notification_log (competition_id)",
    ]
    for statement in index_statements:
        db.session.execute(db.text(statement))
    db.session.commit()


def ensure_schema_upgrades() -> None:
    """Add columns introduced after a database was first created.

    db.create_all() never alters existing tables, so new nullable columns are added
    here with ALTER TABLE. Each step is skipped once the column exists, making this
    safe to run on every start-up against a live SQLite database.
    """
    upgrades = [
        ("competition", "archived_at", "ALTER TABLE competition ADD COLUMN archived_at DATETIME"),
        ("competition", "winner_id", "ALTER TABLE competition ADD COLUMN winner_id INTEGER REFERENCES user(id)"),
        ("notification_log", "deadline_at", "ALTER TABLE notification_log ADD COLUMN deadline_at DATETIME"),
        ("notification_preference", "activated_at", "ALTER TABLE notification_preference ADD COLUMN activated_at DATETIME"),
    ]
    for table, column, statement in upgrades:
        existing_columns = {
            row[1] for row in db.session.execute(db.text(f"PRAGMA table_info({table})")).fetchall()
        }
        if not existing_columns or column in existing_columns:
            continue
        db.session.execute(db.text(statement))
        if table == "notification_preference":
            # Rows that predate the "first activation" concept keep their current choices.
            db.session.execute(db.text(
                "UPDATE notification_preference SET activated_at = CURRENT_TIMESTAMP WHERE activated_at IS NULL"
            ))
    db.session.commit()


def prepare_database() -> None:
    """Create any missing tables/indexes/columns. Used by the web app on first request
    and by the scheduled notification job, so both see the same schema."""
    db.create_all()
    ensure_performance_indexes()
    ensure_schema_upgrades()


def initialise_admin_if_needed() -> None:
    if User.query.count() == 0:
        admin = User(name="Admin", email="admin@example.com", phone="00000000000", is_admin=True)
        admin.set_password("admin123")
        db.session.add(admin)
        db.session.commit()

    ensure_default_admin_account()
    sync_admin_status()


def get_current_user_competition() -> Competition | None:
    if not current_user.is_authenticated:
        return None

    if hasattr(g, "current_user_competition"):
        return g.current_user_competition

    competition = (
        Competition.query
        .join(CompetitionMember, CompetitionMember.competition_id == Competition.id)
        .filter(CompetitionMember.user_id == current_user.id, Competition.archived_at.is_(None))
        .order_by(Competition.id.desc())
        .first()
    )
    g.current_user_competition = competition
    return competition


def _translate_raw_fixture_result(raw_result: str | None) -> str | None:
    """Translate a stored FixtureResult.result value (home_win/away_win/draw) to home/away/draw."""
    if not raw_result:
        return None
    if raw_result == "home_win":
        return "home"
    if raw_result == "away_win":
        return "away"
    return "draw"


def get_fixture_result(matchweek: int, home_team: str, away_team: str):
    result = FixtureResult.query.filter_by(matchweek=matchweek, home_team=home_team, away_team=away_team).first()
    if not result:
        return None
    return _translate_raw_fixture_result(result.result)


def get_matchweek_teams(matchweek: int) -> list[str]:
    teams = set()
    for fixture in get_matchweek_data(matchweek)["fixtures"]:
        teams.add(fixture["home"])
        teams.add(fixture["away"])
    return sorted(teams)


def assign_missing_picks_for_matchweek(
    competition: Competition,
    matchweek: int,
    members: list["CompetitionMember"],
    selection_by_key: dict[tuple[int, int], str],
    used_teams_by_user: dict[int, set[str]],
) -> None:
    """Auto-assign a fallback pick to any member missing a selection for this matchweek.

    selection_by_key/used_teams_by_user are shared, in-memory lookups covering the whole
    competition (see resolve_completed_matchweeks_for_competition) - they are updated in
    place here so later matchweeks in the same pass see any picks just assigned.
    """
    teams = get_matchweek_teams(matchweek)
    if not teams:
        return

    for member in members:
        if (member.user_id, matchweek) in selection_by_key:
            continue

        used_teams = used_teams_by_user.get(member.user_id, set())
        fallback_team = next((team for team in teams if team not in used_teams), None)
        if fallback_team is None:
            continue

        db.session.add(
            Selection(
                competition_id=competition.id,
                user_id=member.user_id,
                matchweek=matchweek,
                team_name=fallback_team,
            )
        )
        selection_by_key[(member.user_id, matchweek)] = fallback_team
        used_teams_by_user.setdefault(member.user_id, set()).add(fallback_team)


def get_pick_outcome(
    matchweek: int,
    team_name: str | None,
    result_lookup: dict[tuple[int, str, str], str] | None = None,
) -> str | None:
    if not team_name:
        return None

    result_lookup = result_lookup or {}

    for fixture in get_matchweek_data(matchweek)["fixtures"]:
        if team_name not in {fixture["home"], fixture["away"]}:
            continue

        raw_result = result_lookup.get((matchweek, fixture["home"], fixture["away"]))
        if raw_result is not None:
            result = _translate_raw_fixture_result(raw_result)
        else:
            result = get_fixture_result(matchweek, fixture["home"], fixture["away"])

        if result is None:
            return None
        if result == "draw":
            return "loss"
        if result == "home":
            return "win" if team_name == fixture["home"] else "loss"
        if result == "away":
            return "win" if team_name == fixture["away"] else "loss"

    return None


def resolve_matchweek_for_competition(
    competition: Competition,
    matchweek: int,
    members: list["CompetitionMember"],
    results_lookup: dict[tuple[int, str, str], str],
    selection_by_key: dict[tuple[int, int], str],
    resolution_by_key: dict[tuple[int, int], "MemberMatchweekResolution"],
    outcome_by_week: dict[int, "MatchweekOutcome"],
) -> None:
    """Resolve one matchweek using shared, pre-loaded lookups instead of per-fixture/per-member queries."""
    week_data = get_matchweek_data(matchweek)
    if not week_data["fixtures"]:
        return

    all_results_recorded = all(
        results_lookup.get((matchweek, fixture["home"], fixture["away"])) is not None
        for fixture in week_data["fixtures"]
    )

    for member in members:
        team_name = selection_by_key.get((member.user_id, matchweek))
        outcome_for_pick = get_pick_outcome(matchweek, team_name, result_lookup=results_lookup)
        should_lose_life = team_name is not None and outcome_for_pick == "loss"
        resolution = resolution_by_key.get((member.user_id, matchweek))

        if resolution is None:
            resolution = MemberMatchweekResolution(
                competition_id=competition.id,
                user_id=member.user_id,
                matchweek=matchweek,
            )
            db.session.add(resolution)
            resolution_by_key[(member.user_id, matchweek)] = resolution

        resolution.lost_life = should_lose_life

    outcome = outcome_by_week.get(matchweek)
    if outcome is None:
        outcome = MatchweekOutcome(competition_id=competition.id, matchweek=matchweek, resolved=all_results_recorded)
        db.session.add(outcome)
        outcome_by_week[matchweek] = outcome
    else:
        outcome.resolved = all_results_recorded


def resolve_completed_matchweeks_for_competition(competition: Competition, now: datetime | None = None) -> None:
    """Resolve every due matchweek for a competition.

    Loads all the data this needs (fixture results, existing resolutions/outcomes,
    selections) once up front rather than issuing a query per fixture/member/matchweek,
    and skips matchweeks that are already fully resolved for every current member.
    """
    if competition.archived_at is not None:
        return
    current_time = now or datetime.utcnow()

    members = CompetitionMember.query.filter_by(competition_id=competition.id).all()
    member_user_ids = {member.user_id for member in members}

    results_lookup = _build_fixture_results_lookup()

    outcome_by_week = {
        item.matchweek: item
        for item in MatchweekOutcome.query.filter_by(competition_id=competition.id).all()
    }

    resolution_by_key: dict[tuple[int, int], MemberMatchweekResolution] = {}
    resolved_user_ids_by_week: dict[int, set[int]] = {}
    for item in MemberMatchweekResolution.query.filter_by(competition_id=competition.id).all():
        resolution_by_key[(item.user_id, item.matchweek)] = item
        resolved_user_ids_by_week.setdefault(item.matchweek, set()).add(item.user_id)

    selection_by_key: dict[tuple[int, int], str] = {}
    used_teams_by_user: dict[int, set[str]] = {}
    for item in Selection.query.filter_by(competition_id=competition.id).all():
        selection_by_key[(item.user_id, item.matchweek)] = item.team_name
        used_teams_by_user.setdefault(item.user_id, set()).add(item.team_name)

    for entry in FIXTURES_BY_MATCHWEEK:
        week = entry["matchweek"]
        if week < competition.start_matchweek:
            continue

        week_data = get_matchweek_data(week)
        if not week_data["fixtures"]:
            continue

        all_results_recorded = all(
            results_lookup.get((week, fixture["home"], fixture["away"])) is not None
            for fixture in week_data["fixtures"]
        )
        any_results_recorded = any(
            results_lookup.get((week, fixture["home"], fixture["away"])) is not None
            for fixture in week_data["fixtures"]
        )

        deadline = get_matchweek_deadline(week)
        if not any_results_recorded and (deadline is None or deadline > current_time):
            continue

        selection_count = len(selection_by_key)
        if deadline is not None and deadline <= current_time:
            assign_missing_picks_for_matchweek(competition, week, members, selection_by_key, used_teams_by_user)

        existing_outcome = outcome_by_week.get(week)
        already_resolved = (
            existing_outcome is not None
            and existing_outcome.resolved
            and member_user_ids <= resolved_user_ids_by_week.get(week, set())
            and len(selection_by_key) == selection_count
        )
        if already_resolved:
            continue

        resolve_matchweek_for_competition(
            competition, week, members, results_lookup, selection_by_key, resolution_by_key, outcome_by_week,
        )
        resolved_user_ids_by_week[week] = set(member_user_ids)

    loss_counts = {member.user_id: 0 for member in members}
    for (user_id, _matchweek), resolution in resolution_by_key.items():
        if resolution.lost_life and user_id in loss_counts:
            loss_counts[user_id] += 1

    for member in members:
        member.lives = max(0, 3 - loss_counts.get(member.user_id, 0))
        member.active = member.lives > 0

    db.session.commit()


def resolve_completed_matchweeks_for_competition_if_due(
    competition: Competition,
    now: datetime | None = None,
) -> None:
    resolve_completed_matchweeks_for_competition(competition, now=now)


NOTIFICATION_TYPES = ("deadline_48h", "deadline_24h", "deadline_passed", "results_confirmed")
PUSH_ENDPOINT_SUFFIXES = (
    "fcm.googleapis.com",
    "push.services.mozilla.com",
    "push.apple.com",
    "notify.windows.com",
    "push.example.com",
)

# Who may receive each notification category. Deadline reminders go only to players
# still in the competition who have not yet picked; "selections viewable" goes to every
# member (eliminated players included); "new matchweek open" goes to players still in.
NOTIFICATION_RULES: dict[str, dict[str, bool]] = {
    "deadline_48h": {"requires_lives": True, "requires_no_pick": True},
    "deadline_24h": {"requires_lives": True, "requires_no_pick": True},
    "deadline_passed": {"requires_lives": False, "requires_no_pick": False},
    "results_confirmed": {"requires_lives": True, "requires_no_pick": False},
}

# How long after a deadline passes the "selections viewable" notification may still be
# raised. Covers an hourly scheduler running late without flooding late joiners with
# old events.
SELECTIONS_VIEWABLE_GRACE = timedelta(hours=6)

# Transient push failures (network errors, 5xx, 429) are retried on later scheduler
# runs up to this many attempts per device.
MAX_DELIVERY_ATTEMPTS = 3


def get_notification_target_url(notification_type: str, competition: Competition, matchweek: int) -> str:
    if notification_type == "deadline_passed":
        return f"/view_selections/{competition.id}/{matchweek}"
    return f"/submit_pick/{competition.id}/{matchweek}"


def build_notification_message(notification_type: str, competition: Competition, matchweek: int) -> dict | None:
    """Title/body/url for a notification. Returns None when the event cannot apply
    (e.g. no matchweek follows a confirmed one). Shared by the scheduler and the
    admin test tool so test sends look exactly like real ones."""
    if notification_type == "deadline_48h":
        return {
            "title": "48 hours left to make your pick! ⚽",
            "body": f"Don't forget to choose your winning team for {competition.name} "
                    f"(Matchweek {matchweek}) before the deadline.",
            "url": get_notification_target_url(notification_type, competition, matchweek),
        }
    if notification_type == "deadline_24h":
        return {
            "title": "Just 24 hours until the deadline! ⏳",
            "body": f"Make sure your {competition.name} selection for Matchweek {matchweek} "
                    f"is locked in before time runs out.",
            "url": get_notification_target_url(notification_type, competition, matchweek),
        }
    if notification_type == "deadline_passed":
        return {
            "title": "The picks are in! 👀",
            "body": f"Everyone's {competition.name} selections for Matchweek {matchweek} "
                    f"are now available to view.",
            "url": get_notification_target_url(notification_type, competition, matchweek),
        }
    if notification_type == "results_confirmed":
        all_matchweeks = get_fixture_index()["all_matchweeks"]
        next_matchweek = next((week for week in all_matchweeks if week > matchweek), None)
        if next_matchweek is None:
            return None
        return {
            "title": "A new week is open! 🏆",
            "body": f"Matchweek {matchweek} results are confirmed - time to choose your next winning team "
                    f"for {competition.name} (Matchweek {next_matchweek}).",
            "url": get_notification_target_url(notification_type, competition, next_matchweek),
        }
    raise ValueError(f"Unknown notification type: {notification_type}")


# How long the push service should hold a message for a device that is offline.
DEFAULT_PUSH_TTL_SECONDS = 24 * 60 * 60
PUSH_REQUEST_TIMEOUT_SECONDS = 10


def deliver_push(
    subscription: "PushSubscription",
    title: str,
    body: str,
    url: str,
    ttl: int = DEFAULT_PUSH_TTL_SECONDS,
) -> tuple[str, str | None]:
    """Send one push message to one device.

    Returns ("sent", None), ("invalid", reason) when the push service says the
    subscription is gone (caller should delete it), or ("failed", reason) for a
    transient problem worth retrying later.
    """
    try:
        vapid_key = Vapid(_load_or_create_vapid_private_key())
    except (OSError, ValueError, TypeError):
        app.logger.exception("Could not configure push notifications.")
        return "failed", "Push notification configuration or subscription is invalid"

    try:
        webpush(
            subscription_info={
                "endpoint": subscription.endpoint,
                "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
            },
            data=json.dumps({"title": title, "body": body, "url": url}),
            vapid_private_key=vapid_key,
            vapid_claims={"sub": VAPID_CLAIM_EMAIL},
            ttl=max(60, int(ttl)),
            timeout=PUSH_REQUEST_TIMEOUT_SECONDS,
        )
    except WebPushException as exc:
        status_code = exc.response.status_code if exc.response is not None else None
        if status_code in (404, 410):
            return "invalid", f"HTTP {status_code}"
        return "failed", f"HTTP {status_code}" if status_code else str(exc)[:200]
    except RequestException:
        app.logger.warning("Could not connect to a push service.")
        return "failed", "Could not connect to the push service"
    except Exception as exc:  # network errors etc. - never let one device abort the run
        app.logger.exception("Unexpected push notification failure.")
        return "failed", str(exc)[:200]
    return "sent", None


def send_push_notification(user: "User", title: str, body: str, url: str = "/", ttl: int = 60 * 60) -> list[dict]:
    """Send a one-off message to every device a user has registered (used by the admin
    test tool). Invalid subscriptions are removed. Returns one result per device."""
    results = []
    for subscription in PushSubscription.query.filter_by(user_id=user.id).all():
        status, error = deliver_push(subscription, title, body, url, ttl=ttl)
        results.append({"endpoint": subscription.endpoint, "status": status, "error": error})
        if status == "invalid":
            _delete_subscription(subscription)
    db.session.commit()
    return results


def _delete_subscription(subscription: "PushSubscription") -> None:
    NotificationDelivery.query.filter_by(subscription_id=subscription.id).delete()
    db.session.delete(subscription)


def _valid_push_endpoint(endpoint: str) -> bool:
    try:
        parsed = urlparse(endpoint)
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and not parsed.username
        and not parsed.password
        and any(host == suffix or host.endswith(f".{suffix}") for suffix in PUSH_ENDPOINT_SUFFIXES)
    )


def is_member_eligible_for_notification(
    member: "CompetitionMember",
    notification_type: str,
    has_selection: bool,
) -> bool:
    """Per-competition eligibility check, evaluated against the member's current lives.

    Callers must have already run resolve_completed_matchweeks_for_competition so that
    member.lives reflects the app's authoritative calculation (including restored lives).
    """
    rules = NOTIFICATION_RULES[notification_type]
    if rules["requires_lives"] and member.lives <= 0:
        return False
    if rules["requires_no_pick"] and has_selection:
        return False
    return True


def _delivery_is_retryable(delivery: "NotificationDelivery") -> bool:
    return delivery.status in ("pending", "failed") and delivery.attempts < MAX_DELIVERY_ATTEMPTS


def _send_notifications_for_type(
    competition: Competition,
    matchweek: int,
    notification_type: str,
    message: dict,
    deadline_at: datetime | None = None,
    now: datetime | None = None,
    ttl: int = DEFAULT_PUSH_TTL_SECONDS,
    retries_only: bool = False,
) -> None:
    """Raise one notification event for every eligible member and deliver it to each of
    their devices, recording the outcome per device.

    Idempotent: a member/competition/matchweek/type/deadline combination is raised once.
    Re-running only retries devices whose earlier attempt failed transiently. If the
    matchweek deadline has moved since the event was raised, it is raised again for the
    new deadline.

    Runs in three steps so SQLite is never write-locked while talking to push services:
    1. decide who gets what and commit the log/delivery rows (status "pending"),
    2. send to each device over the network,
    3. record the outcomes in one short transaction.
    A crash between 2 and 3 leaves rows "pending", which are retried on the next run.
    """
    current_time = now or datetime.utcnow()

    # Refresh lives at the moment of dispatch so eligibility never relies on a stale value.
    resolve_completed_matchweeks_for_competition(competition, now=current_time)

    members = CompetitionMember.query.filter_by(competition_id=competition.id).all()
    if not members:
        return
    user_ids = [member.user_id for member in members]

    preferences_by_user = {
        item.user_id: item
        for item in NotificationPreference.query.filter(NotificationPreference.user_id.in_(user_ids)).all()
    }
    logs_by_user = {
        item.user_id: item
        for item in NotificationLog.query.filter_by(
            competition_id=competition.id,
            matchweek=matchweek,
            notification_type=notification_type,
        ).all()
    }
    deliveries_by_log: dict[int, dict[int, NotificationDelivery]] = {}
    if logs_by_user:
        log_ids = [item.id for item in logs_by_user.values()]
        for delivery in NotificationDelivery.query.filter(NotificationDelivery.log_id.in_(log_ids)).all():
            deliveries_by_log.setdefault(delivery.log_id, {})[delivery.subscription_id] = delivery
    selected_user_ids = {
        item.user_id
        for item in Selection.query.filter_by(competition_id=competition.id, matchweek=matchweek).all()
    }
    subscriptions_by_user: dict[int, list[PushSubscription]] = {}
    for subscription in PushSubscription.query.filter(PushSubscription.user_id.in_(user_ids)).all():
        subscriptions_by_user.setdefault(subscription.user_id, []).append(subscription)

    # Step 1: plan.
    planned: list[tuple[NotificationDelivery, PushSubscription]] = []
    for member in members:
        preference = preferences_by_user.get(member.user_id)
        if preference is None or not getattr(preference, notification_type):
            continue

        log = logs_by_user.get(member.user_id)
        if retries_only and log is None:
            continue
        deadline_changed = (
            log is not None
            and deadline_at is not None
            and log.deadline_at is not None
            and log.deadline_at != deadline_at
        )
        if log is not None and not deadline_changed:
            if not any(_delivery_is_retryable(d) for d in deliveries_by_log.get(log.id, {}).values()):
                continue

        if not is_member_eligible_for_notification(
            member, notification_type, has_selection=member.user_id in selected_user_ids,
        ):
            continue

        if log is None:
            log = NotificationLog(
                user_id=member.user_id,
                competition_id=competition.id,
                matchweek=matchweek,
                notification_type=notification_type,
                sent_at=current_time,
                deadline_at=deadline_at,
            )
            db.session.add(log)
            db.session.flush()
            logs_by_user[member.user_id] = log
            deliveries_by_log[log.id] = {}
        elif deadline_changed:
            NotificationDelivery.query.filter_by(log_id=log.id).delete(synchronize_session=False)
            deliveries_by_log[log.id] = {}
            log.sent_at = current_time
            log.deadline_at = deadline_at
            db.session.flush()

        existing_deliveries = deliveries_by_log.setdefault(log.id, {})
        for subscription in subscriptions_by_user.get(member.user_id, []):
            delivery = existing_deliveries.get(subscription.id)
            if delivery is None:
                if retries_only:
                    continue
                # Devices registered after the event was raised don't get old notifications.
                if subscription.created_at is not None and subscription.created_at > log.sent_at:
                    continue
                delivery = NotificationDelivery(
                    log_id=log.id, subscription_id=subscription.id, status="pending", attempts=0,
                )
                db.session.add(delivery)
                existing_deliveries[subscription.id] = delivery
            elif not _delivery_is_retryable(delivery):
                continue
            planned.append((delivery, subscription))

    db.session.commit()
    if not planned:
        return

    # Step 2: network I/O with no open transaction.
    outcomes = [
        (delivery, subscription, *deliver_push(subscription, message["title"], message["body"], message["url"], ttl=ttl))
        for delivery, subscription in planned
    ]

    # Step 3: record.
    for delivery, subscription, status, error in outcomes:
        if status == "invalid":
            _delete_subscription(subscription)
            continue
        delivery.attempts += 1
        delivery.last_attempt_at = current_time
        delivery.last_error = error
        delivery.status = "sent" if status == "sent" else "failed"

    db.session.commit()


def check_and_send_deadline_notifications(now: datetime | None = None) -> None:
    """Raise the time-based notifications for every competition and matchweek that is
    currently inside one of these windows (deadline D):

      48h reminder          D-48h <= now < D-24h
      24h reminder          D-24h <= now < D
      selections viewable   D     <= now < D + SELECTIONS_VIEWABLE_GRACE

    The windows are wide enough for an hourly scheduler and nothing is sent once the
    deadline has passed, so a late run never produces a stale reminder. Safe to call
    repeatedly: NotificationLog/NotificationDelivery make it idempotent and eligibility
    is re-checked on every run."""
    if not NOTIFICATIONS_ENABLED:
        return

    current_time = now or datetime.utcnow()
    all_matchweeks = get_fixture_index()["all_matchweeks"]
    competitions = Competition.query.filter(Competition.archived_at.is_(None)).all()

    for matchweek in all_matchweeks:
        deadline = get_matchweek_deadline(matchweek)
        if deadline is None:
            continue

        due_types = []
        if deadline - timedelta(hours=48) <= current_time < deadline - timedelta(hours=24):
            due_types.append("deadline_48h")
        if deadline - timedelta(hours=24) <= current_time < deadline:
            due_types.append("deadline_24h")
        if deadline <= current_time < deadline + SELECTIONS_VIEWABLE_GRACE:
            due_types.append("deadline_passed")
        if not due_types:
            continue

        for competition in competitions:
            if matchweek < competition.start_matchweek:
                continue
            for notification_type in due_types:
                message = build_notification_message(notification_type, competition, matchweek)
                # Reminders are useless after the deadline, so let the push service drop them then.
                ttl = DEFAULT_PUSH_TTL_SECONDS
                if notification_type in ("deadline_48h", "deadline_24h"):
                    ttl = int((deadline - current_time).total_seconds())
                _send_notifications_for_type(
                    competition, matchweek, notification_type, message,
                    deadline_at=deadline, now=current_time, ttl=ttl,
                )

    # Result notifications originate in the admin request; retry only previously
    # planned deliveries while the next selection deadline is still open.
    result_events = db.session.query(NotificationLog.competition_id, NotificationLog.matchweek).join(
        NotificationDelivery, NotificationDelivery.log_id == NotificationLog.id,
    ).filter(
        NotificationLog.notification_type == "results_confirmed",
        NotificationDelivery.status.in_(("pending", "failed")),
        NotificationDelivery.attempts < MAX_DELIVERY_ATTEMPTS,
    ).distinct().all()
    competitions_by_id = {competition.id: competition for competition in competitions}
    for competition_id, matchweek in result_events:
        competition = competitions_by_id.get(competition_id)
        next_week = next((week for week in all_matchweeks if week > matchweek), None)
        deadline = get_matchweek_deadline(next_week) if next_week is not None else None
        if competition is None or deadline is None or current_time >= deadline:
            continue
        message = build_notification_message("results_confirmed", competition, matchweek)
        if message is not None:
            _send_notifications_for_type(
                competition, matchweek, "results_confirmed", message,
                now=current_time, ttl=int((deadline - current_time).total_seconds()),
                retries_only=True,
            )


def notify_results_confirmed(competition: Competition, matchweek: int) -> None:
    """Called once every result for `matchweek` has been recorded: tells players still in
    the competition that the following matchweek is open for selection."""
    if not NOTIFICATIONS_ENABLED or competition.archived_at is not None:
        return

    message = build_notification_message("results_confirmed", competition, matchweek)
    if message is None:
        return

    _send_notifications_for_type(competition, matchweek, "results_confirmed", message)


@app.before_request
def ensure_database_ready() -> None:
    global STARTUP_INITIALISED

    if not NOTIFICATIONS_ENABLED and request.path.startswith("/notifications"):
        abort(404)

    if STARTUP_INITIALISED:
        return

    with app.app_context():
        prepare_database()
        if not app.config.get("TESTING"):
            initialise_admin_if_needed()

    STARTUP_INITIALISED = True


@app.route("/")
def home():
    fixture_rows = get_cached_fixture_rows()

    competition = None
    current_week = None
    selection = None
    fixture = None
    member = None
    payment_paid = False
    deadline_label = None
    selected_team_badge_filename = None

    competition = get_current_user_competition()
    if competition is not None:
        resolve_completed_matchweeks_for_competition_if_due(competition)
        current_week = max(competition.start_matchweek, get_upcoming_matchweek(datetime.utcnow()))
        selection = Selection.query.filter_by(competition_id=competition.id, user_id=current_user.id, matchweek=current_week).first()
        deadline = get_matchweek_deadline(current_week)
        deadline_label = deadline.replace(tzinfo=timezone.utc).astimezone(UK_TIMEZONE) if deadline else None
        if selection is not None:
            current_week_data = get_matchweek_data(current_week)
            fixture = next((item for item in current_week_data["fixtures"] if item["home"] == selection.team_name or item["away"] == selection.team_name), None)
            selected_team_badge_filename = get_team_badge_filename(selection.team_name)
        member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=current_user.id).first()
        payment = CompetitionPaymentStatus.query.filter_by(
            competition_id=competition.id,
            user_id=current_user.id,
        ).first()
        payment_paid = payment.paid if payment else False

    return render_template(
        "home.html",
        competition=competition,
        current_week=current_week,
        pick=selection,
        fixture=fixture,
        member=member,
        payment_paid=payment_paid,
        deadline_label=deadline_label,
        selected_team_badge_filename=selected_team_badge_filename,
        now=datetime.utcnow(),
        fixture_rows=fixture_rows,
    )


@app.context_processor
def inject_navigation_context():
    submit_pick_url = None
    view_selections_url = None
    competition = get_current_user_competition()
    if competition is not None:
        matchweek = max(competition.start_matchweek, get_upcoming_matchweek(datetime.utcnow()))
        submit_pick_url = url_for("submit_pick", competition_id=competition.id, matchweek=matchweek)
        view_selections_url = url_for("view_selections", competition_id=competition.id, matchweek=matchweek)
    return {
        "submit_pick_url": submit_pick_url,
        "view_selections_url": view_selections_url,
        "notifications_enabled": NOTIFICATIONS_ENABLED,
    }


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        users = User.query.filter(func.lower(User.email) == email).limit(2).all()
        user = users[0] if len(users) == 1 else None
        if user and user.check_password(password):
            login_user(user, remember=True)
            flash("Welcome back, {}".format(user.name), "success")
            return redirect(url_for("home"))
        flash("Invalid email or password", "danger")
    return render_template("login.html")


@app.route("/login/code", methods=["GET", "POST"])
def login_code():
    if current_user.is_authenticated:
        return redirect(url_for("home"))
    configured = recovery_configured(app.config)
    recovery_csrf_token()
    if request.method == "POST" and configured:
        if not recovery_csrf_valid():
            flash("This form has expired. Please try again.", "warning")
            return render_template("login.html", code_mode=True, code_enabled=True, code_sent=bool(session.get("login_code_id"))), 400
        action = request.form.get("action")
        if action == "request":
            email = request.form.get("email", "").strip().lower()
            if not email or len(email) > 120 or "@" not in email:
                flash("Please enter your registered email address.", "danger")
                return render_template("login.html", code_mode=True, code_enabled=True), 400
            ip_allowed = allow_recovery_attempt("login-code-request-ip", request.remote_addr or "unknown", 10)
            email_allowed = allow_recovery_attempt("login-code-request-email", email, 3)
            session["login_code_id"] = secrets.token_hex(32)
            session["login_code_email"] = email
            if ip_allowed and email_allowed:
                users = User.query.filter(func.lower(User.email) == email).limit(2).all()
                if len(users) == 1:
                    code = f"{secrets.randbelow(1000000):06d}"
                    challenge = LoginCode(
                        id=session["login_code_id"], user_id=users[0].id,
                        code_hash=login_code_hash(session["login_code_id"], code),
                        password_fingerprint=hashlib.sha256(users[0].password_hash.encode()).hexdigest(),
                        expires_at=recovery_now() + timedelta(minutes=10),
                    )
                    db.session.add(challenge)
                    db.session.commit()
                    try:
                        send_login_code_email(app.config, users[0].email, code)
                    except Exception as exc:
                        app.logger.error("Sign-in code delivery failed (%s)", type(exc).__name__)
                        challenge.used_at = recovery_now()
                        db.session.commit()
            flash("If an account exists for that email, a sign-in code has been sent. Check your inbox and spam folder.", "success")
            return render_template("login.html", code_mode=True, code_enabled=True, code_sent=True)
        if action == "verify":
            challenge_id = session.get("login_code_id", "")
            email = session.get("login_code_email", "")
            code = request.form.get("code", "").strip()
            ip_allowed = allow_recovery_attempt("login-code-verify-ip", request.remote_addr or "unknown", 30)
            email_allowed = allow_recovery_attempt("login-code-verify-email", email, 10)
            if ip_allowed and email_allowed and challenge_id and len(code) == 6 and code.isascii() and code.isdigit():
                now = recovery_now()
                updated = LoginCode.query.filter(
                    LoginCode.id == challenge_id, LoginCode.used_at.is_(None),
                    LoginCode.expires_at > now, LoginCode.attempts < 5,
                ).update({"attempts": LoginCode.attempts + 1}, synchronize_session=False)
                db.session.commit()
                challenge = db.session.get(LoginCode, challenge_id) if updated else None
                user = db.session.get(User, challenge.user_id) if challenge else None
                if (challenge and user
                        and hmac.compare_digest(challenge.code_hash, login_code_hash(challenge_id, code))
                        and hmac.compare_digest(challenge.password_fingerprint, hashlib.sha256(user.password_hash.encode()).hexdigest())):
                    claimed = LoginCode.query.filter(
                        LoginCode.id == challenge_id, LoginCode.used_at.is_(None),
                        LoginCode.expires_at > recovery_now(),
                    ).update({"used_at": recovery_now()}, synchronize_session=False)
                    db.session.commit()
                    if claimed:
                        session.pop("login_code_id", None)
                        session.pop("login_code_email", None)
                        login_user(user, remember=True)
                        flash("Welcome back, {}".format(user.name), "success")
                        return redirect(url_for("home"))
            flash("The code is incorrect, expired or unavailable. Please try again or request a new code.", "danger")
            return render_template("login.html", code_mode=True, code_enabled=True, code_sent=True), 400
    return render_template("login.html", code_mode=True, code_enabled=configured, code_sent=bool(session.get("login_code_id")))


def login_code_hash(challenge_id, code):
    return hmac.new(str(app.config["SECRET_KEY"]).encode(), f"{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("home"))

    if request.method == "POST":
        first_name = request.form.get("first_name", "").strip()
        last_initial = request.form.get("last_initial", "").strip()
        legacy_name = request.form.get("name", "").strip()
        legacy_initial = request.form.get("initial", "").strip()

        # Backward compatibility for older cached register forms.
        if not first_name and legacy_name:
            name_parts = legacy_name.split()
            first_name = name_parts[0]
            if not last_initial and len(name_parts) > 1:
                last_initial = name_parts[-1][:3]

        if not last_initial and legacy_initial:
            last_initial = legacy_initial

        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        display_name = f"{first_name} {last_initial.upper()}".strip()

        if not first_name or not last_initial or not email or not phone or not password:
            flash("All fields are required", "danger")
            return render_template("register.html")
        if len(last_initial) > 3:
            flash("Last initial can be a maximum of 3 characters", "danger")
            return render_template("register.html")
        if "@" not in email:
            flash("Please enter a valid email address", "danger")
            return render_template("register.html")
        if len(phone) < 7:
            flash("Please enter a valid phone number", "danger")
            return render_template("register.html")
        if password != confirm_password:
            flash("Passwords do not match", "danger")
            return render_template("register.html")
        if User.query.filter(func.lower(User.name) == display_name.lower()).first():
            flash("That first name and last initial is already taken. Please try something a little different e.g. a nickname or the first two letters of your last name", "danger")
            return render_template("register.html")
        if User.query.filter(func.lower(User.email) == email).first() or User.query.filter_by(phone=phone).first():
            flash("An account with that email or phone already exists", "danger")
            return render_template("register.html")

        user = User(name=display_name, email=email, phone=phone, is_admin=True)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        sync_admin_status()
        login_user(user, remember=True)
        flash("Account created successfully", "success")
        return redirect(url_for("home"))
    return render_template("register.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been logged out", "success")
    return redirect(url_for("login"))


def recovery_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def recovery_csrf_token():
    if "recovery_csrf" not in session:
        session["recovery_csrf"] = secrets.token_urlsafe(32)
    return session["recovery_csrf"]


def recovery_csrf_valid():
    return secrets.compare_digest(
        recovery_csrf_token().encode(), request.form.get("csrf_token", "").encode()
    )


def allow_recovery_attempt(scope, identifier, limit):
    """Atomic SQLite upsert: shared limits work across processes and restarts."""
    window = int(recovery_now().replace(tzinfo=timezone.utc).timestamp()) // 900
    key = hmac.new(
        str(app.config["SECRET_KEY"]).encode(), f"{scope}:{identifier}".encode(), hashlib.sha256
    ).hexdigest()
    statement = sqlite_insert(RecoveryRateLimit).values(key=key, window=window, count=1)
    statement = statement.on_conflict_do_update(
        index_elements=[RecoveryRateLimit.key, RecoveryRateLimit.window],
        set_={"count": RecoveryRateLimit.count + 1},
        where=RecoveryRateLimit.count < limit,
    )
    allowed = db.session.execute(statement).rowcount == 1
    RecoveryRateLimit.query.filter(RecoveryRateLimit.window < window - 1).delete()
    PasswordResetToken.query.filter(PasswordResetToken.expires_at < recovery_now()).delete()
    LoginCode.query.filter(LoginCode.expires_at < recovery_now()).delete()
    db.session.commit()
    return allowed


def pending_password_reset():
    token_hash = session.get("password_reset_hash")
    if not token_hash:
        return None, None
    reset = PasswordResetToken.query.filter_by(token_hash=token_hash, used_at=None).first()
    if reset is None or reset.expires_at <= recovery_now():
        return None, None
    user = db.session.get(User, reset.user_id)
    if user is None or hashlib.sha256(user.password_hash.encode()).hexdigest() != reset.password_fingerprint:
        return None, None
    return reset, user


@app.after_request
def protect_password_pages(response):
    if request.endpoint in {"forgot_password", "reset_password", "change_password", "login_code"}:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.route("/forgot_password", methods=["GET", "POST"])
def forgot_password():
    if current_user.is_authenticated:
        return redirect(url_for("change_password"))
    configured = recovery_configured(app.config)
    recovery_csrf_token()
    if request.method == "POST" and configured:
        if not recovery_csrf_valid():
            flash("This form has expired. Please try again.", "warning")
            return render_template("forgot_password.html", recovery_enabled=True), 400
        email = request.form.get("email", "").strip().lower()
        if not email or len(email) > 120 or "@" not in email:
            flash("Please enter your registered email address.", "danger")
            return render_template("forgot_password.html", recovery_enabled=True), 400
        ip_allowed = allow_recovery_attempt("request-ip", request.remote_addr or "unknown", 10)
        if not ip_allowed:
            flash("Too many requests. Please wait 15 minutes and try again.", "warning")
            return render_template("forgot_password.html", recovery_enabled=True), 429
        email_allowed = allow_recovery_attempt("request-email", email, 3)
        if email_allowed:
            # Refuse ambiguous legacy accounts differing only in email case.
            users = User.query.filter(func.lower(User.email) == email).limit(2).all()
            if len(users) == 1:
                user = users[0]
                token = secrets.token_urlsafe(32)
                reset = PasswordResetToken(
                    user_id=user.id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    password_fingerprint=hashlib.sha256(user.password_hash.encode()).hexdigest(),
                    expires_at=recovery_now() + timedelta(minutes=30),
                )
                db.session.add(reset)
                db.session.commit()
                reset_url = app.config["PUBLIC_BASE_URL"].rstrip("/") + url_for("reset_password", token=token)
                try:
                    send_password_reset_email(app.config, user.email, reset_url)
                except Exception as exc:
                    # Never log SMTP exception text: it may contain addresses or secrets.
                    app.logger.error("Password recovery delivery failed (%s)", type(exc).__name__)
                    reset.used_at = recovery_now()
                    db.session.commit()
        flash("If an account exists for that email, we have sent a password reset link. Check your inbox and spam folder. The link expires in 30 minutes.", "success")
        return redirect(url_for("forgot_password"))
    return render_template("forgot_password.html", recovery_enabled=configured)


@app.route("/reset_password", methods=["GET", "POST"])
def reset_password():
    recovery_csrf_token()
    if request.method == "GET" and "token" in request.args:
        token = request.args.get("token", "")
        session["password_reset_hash"] = hashlib.sha256(token.encode()).hexdigest() if len(token) == 43 else "invalid"
    reset, user = pending_password_reset()
    if reset is None:
        session.pop("password_reset_hash", None)
        # 200, not 400: the host replaces 4xx bodies with plain text, which phones download.
        return render_template("reset_password.html", valid_link=False)
    if request.method == "POST":
        if not recovery_csrf_valid():
            flash("This form has expired. Please try again.", "warning")
            return render_template("reset_password.html", valid_link=True), 400
        if not allow_recovery_attempt("reset-ip", request.remote_addr or "unknown", 20):
            flash("Too many attempts. Please wait 15 minutes and try again.", "warning")
            return render_template("reset_password.html", valid_link=True), 429
        # The rate-limit transaction may have refreshed the user after a password
        # change in another process. Revalidate the link against that latest state.
        reset, user = pending_password_reset()
        if reset is None:
            session.pop("password_reset_hash", None)
            return render_template("reset_password.html", valid_link=False)
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")
        if not 12 <= len(new_password) <= 128:
            flash("Choose a new password between 12 and 128 characters.", "danger")
        elif new_password != confirm_password:
            flash("The new passwords do not match.", "danger")
        elif user.check_password(new_password):
            flash("Choose a password different from your current password.", "danger")
        else:
            old_hash = user.password_hash
            new_hash = generate_password_hash(new_password)
            # Claim the token and update the password in one transaction. Concurrent
            # submissions can never reuse a token or overwrite a newer password.
            claimed = PasswordResetToken.query.filter(
                PasswordResetToken.id == reset.id,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > recovery_now(),
            ).update({"used_at": recovery_now()}, synchronize_session=False)
            changed = User.query.filter_by(id=user.id, password_hash=old_hash).update(
                {"password_hash": new_hash}, synchronize_session=False
            ) if claimed == 1 else 0
            if claimed != 1 or changed != 1:
                db.session.rollback()
                session.pop("password_reset_hash", None)
                return render_template("reset_password.html", valid_link=False)
            db.session.commit()
            logout_user()
            session.pop("password_reset_hash", None)
            session.pop("recovery_csrf", None)
            flash("Your password has been reset. Please log in with your new password. Other devices have been signed out.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html", valid_link=True)


@app.route("/change_password", methods=["GET", "POST"])
@login_required
def change_password():
    if "password_change_csrf" not in session:
        session["password_change_csrf"] = secrets.token_urlsafe(32)

    if request.method == "POST":
        submitted_token = request.form.get("csrf_token", "")
        if not secrets.compare_digest(session["password_change_csrf"].encode(), submitted_token.encode()):
            flash("This form has expired. Please try again.", "warning")
            session["password_change_csrf"] = secrets.token_urlsafe(32)
            return render_template("change_password.html"), 400

        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not current_user.check_password(current_password):
            flash("Your current password is incorrect. Please try again.", "danger")
        elif not 12 <= len(new_password) <= 128:
            flash("Choose a new password between 12 and 128 characters.", "danger")
        elif new_password != confirm_password:
            flash("The new passwords do not match.", "danger")
        elif current_user.check_password(new_password):
            flash("Choose a password different from your current password.", "danger")
        else:
            current_user.set_password(new_password)
            db.session.commit()
            session.pop("password_change_csrf", None)
            logout_user()
            flash("Your password has been changed. Please log in with your new password.", "success")
            return redirect(url_for("login"))

    return render_template("change_password.html")


@app.route("/competitions")
@login_required
def competitions():
    competitions_list = Competition.query.filter(Competition.archived_at.is_(None)).all()
    member_competitions = [comp for comp in competitions_list if CompetitionMember.query.filter_by(competition_id=comp.id, user_id=current_user.id).first()]
    return render_template("competitions.html", competitions=competitions_list, member_competitions=member_competitions)


def competition_csrf_token() -> str:
    if "competition_csrf" not in session:
        session["competition_csrf"] = secrets.token_urlsafe(32)
    return session["competition_csrf"]


def competition_csrf_valid() -> bool:
    return secrets.compare_digest(
        session.get("competition_csrf", "").encode(),
        request.form.get("csrf_token", "").encode(),
    ) and bool(session.get("competition_csrf"))


@app.route("/past-competitions")
@login_required
def past_competitions():
    archived = Competition.query.filter(Competition.archived_at.is_not(None)).order_by(
        Competition.archived_at.desc(), Competition.id.desc()
    ).all()
    users = User.query.order_by(User.name, User.id).all()
    users_by_id = {user.id: user for user in users}
    summaries = [
        {
            "competition": competition,
            "winner": users_by_id.get(competition.winner_id),
            "player_count": CompetitionMember.query.filter_by(competition_id=competition.id).count(),
        }
        for competition in archived
    ]
    return render_template(
        "past_competitions.html", summaries=summaries, users=users,
        csrf_token=competition_csrf_token(),
    )


@app.route("/competitions/<int:competition_id>/end", methods=["POST"])
@login_required
def end_competition(competition_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if current_user.id != competition.admin_id:
        abort(403)
    if not competition_csrf_valid():
        abort(400, "Invalid form token. Reload the page and try again.")
    if competition.archived_at is not None:
        flash("This competition has already ended.", "warning")
        return redirect(url_for("past_competitions"))
    winner_id = request.form.get("winner_id", type=int)
    winner = db.session.get(User, winner_id) if winner_id is not None else None
    if winner is None:
        flash("Choose a registered player as the winner.", "danger")
        return redirect(url_for("competition_detail", competition_id=competition.id))

    resolve_completed_matchweeks_for_competition(competition)
    competition.winner_id = winner.id
    competition.archived_at = datetime.utcnow()
    db.session.commit()
    flash("Competition ended and moved to Past competitions.", "success")
    return redirect(url_for("past_competitions"))


@app.route("/competitions/<int:competition_id>/winner", methods=["POST"])
@login_required
def update_competition_winner(competition_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if current_user.id != competition.admin_id:
        abort(403)
    if not competition_csrf_valid():
        abort(400, "Invalid form token. Reload the page and try again.")
    if competition.archived_at is None:
        abort(400, "This competition has not ended.")
    winner_id = request.form.get("winner_id", type=int)
    winner = db.session.get(User, winner_id) if winner_id is not None else None
    if winner is None:
        flash("Choose a registered player as the winner.", "danger")
    else:
        competition.winner_id = winner.id
        db.session.commit()
        flash("Winner updated.", "success")
    return redirect(url_for("past_competitions"))


@app.route("/competitions/create", methods=["GET", "POST"])
@login_required
def create_competition():
    if not current_user.is_admin:
        flash("Only the admin can create a new competition", "danger")
        return redirect(url_for("competitions"))

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        code = request.form.get("code", "").strip().upper()
        start_matchweek = int(request.form.get("start_matchweek", "1"))

        if not name or not code:
            flash("Please provide a name and code", "danger")
            return render_template("create_competition.html")
        if Competition.query.filter_by(code=code).first():
            flash("That competition code is already in use", "danger")
            return render_template("create_competition.html")

        competition = Competition(name=name, code=code, admin_id=current_user.id, start_matchweek=start_matchweek)
        db.session.add(competition)
        db.session.commit()
        flash("Competition created successfully", "success")
        return redirect(url_for("competitions"))
    return render_template("create_competition.html")


@app.route("/competitions/join", methods=["POST"])
@login_required
def join_competition():
    code = request.form.get("code", "").strip().upper()
    competition = Competition.query.filter_by(code=code).first()
    if not competition:
        flash("No competition matched that code", "danger")
        return redirect(url_for("competitions"))
    if competition.archived_at is not None:
        flash("This competition has ended and cannot be joined.", "warning")
        return redirect(url_for("competitions"))

    existing = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=current_user.id).first()
    if existing:
        flash("You are already a member of this competition", "warning")
        return redirect(url_for("competition_detail", competition_id=competition.id))

    member = CompetitionMember(competition_id=competition.id, user_id=current_user.id, lives=3, active=True)
    db.session.add(member)
    db.session.commit()
    flash("You joined the competition", "success")
    return redirect(url_for("competition_detail", competition_id=competition.id))


@app.route("/competitions/<int:competition_id>")
@login_required
def competition_detail(competition_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        return redirect(url_for("past_competitions"))
    member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=current_user.id).first()
    if not member and current_user.id != competition.admin_id:
        flash("You must join this competition first", "warning")
        return redirect(url_for("competitions"))

    resolve_completed_matchweeks_for_competition_if_due(competition)
    current_week = max(competition.start_matchweek, get_upcoming_matchweek(datetime.utcnow()))
    members = []
    for item in CompetitionMember.query.filter_by(competition_id=competition.id).all():
        user = User.query.get(item.user_id)
        members.append({"user": user, "member": item})

    return render_template(
        "competition_detail.html",
        competition=competition,
        members=members,
        member=member,
        current_week=current_week,
        can_manage_players=current_user.id == competition.admin_id,
        users=User.query.order_by(User.name, User.id).all() if current_user.id == competition.admin_id else [],
        csrf_token=competition_csrf_token(),
    )


@app.route("/competitions/<int:competition_id>/players")
@login_required
def competition_players_admin(competition_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        return redirect(url_for("past_competitions"))
    if current_user.id != competition.admin_id:
        flash("Only the competition owner can view this page", "danger")
        return redirect(url_for("competition_detail", competition_id=competition.id))

    members = []
    for membership in CompetitionMember.query.filter_by(competition_id=competition.id).all():
        user = User.query.get(membership.user_id)
        if user is None:
            continue
        payment = CompetitionPaymentStatus.query.filter_by(
            competition_id=competition.id,
            user_id=user.id,
        ).first()
        members.append({
            "user": user,
            "member": membership,
            "paid": payment.paid if payment else False,
        })

    members.sort(key=lambda item: item["user"].name.lower())
    return render_template("competition_players_admin.html", competition=competition, members=members)


@app.route("/competitions/<int:competition_id>/players/<int:user_id>/toggle_payment", methods=["POST"])
@login_required
def toggle_competition_payment(competition_id: int, user_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        abort(403)
    if current_user.id != competition.admin_id:
        flash("Only the competition owner can update payment status", "danger")
        return redirect(url_for("competition_detail", competition_id=competition.id))

    member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=user_id).first()
    if member is None:
        flash("Player is not in this competition", "danger")
        return redirect(url_for("competition_players_admin", competition_id=competition.id))

    payment = CompetitionPaymentStatus.query.filter_by(competition_id=competition.id, user_id=user_id).first()
    if payment is None:
        payment = CompetitionPaymentStatus(competition_id=competition.id, user_id=user_id, paid=True)
        db.session.add(payment)
    else:
        payment.paid = not payment.paid

    db.session.commit()
    flash("Payment status updated", "success")
    return redirect(url_for("competition_players_admin", competition_id=competition.id))


@app.route("/competitions/<int:competition_id>/players/<int:user_id>/remove", methods=["POST"])
@login_required
def remove_competition_player(competition_id: int, user_id: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        abort(403)
    if current_user.id != competition.admin_id:
        flash("Only the competition owner can remove players", "danger")
        return redirect(url_for("competition_detail", competition_id=competition.id))

    if user_id == competition.admin_id:
        flash("You cannot remove the competition owner", "danger")
        return redirect(url_for("competition_players_admin", competition_id=competition.id))

    member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=user_id).first()
    if member is None:
        flash("Player is not in this competition", "danger")
        return redirect(url_for("competition_players_admin", competition_id=competition.id))

    Selection.query.filter_by(competition_id=competition.id, user_id=user_id).delete()
    MemberMatchweekResolution.query.filter_by(competition_id=competition.id, user_id=user_id).delete()
    CompetitionPaymentStatus.query.filter_by(competition_id=competition.id, user_id=user_id).delete()
    NotificationLog.query.filter_by(competition_id=competition.id, user_id=user_id).delete()
    db.session.delete(member)
    db.session.commit()

    flash("Player and their selections were removed from the competition", "success")
    return redirect(url_for("competition_players_admin", competition_id=competition.id))


@app.route("/view_selections/<int:competition_id>/<int:matchweek>")
@login_required
def view_selections(competition_id: int, matchweek: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        return redirect(url_for("past_competitions"))
    member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=current_user.id).first()
    if not member:
        flash("You must join this competition first", "warning")
        return redirect(url_for("competitions"))

    resolve_completed_matchweeks_for_competition_if_due(competition)

    all_matchweeks = get_fixture_index()["all_matchweeks"]
    if matchweek not in all_matchweeks:
        matchweek = get_upcoming_matchweek(datetime.utcnow())

    matchweek = max(matchweek, competition.start_matchweek)
    week_data = get_matchweek_data(matchweek)
    deadline = get_matchweek_deadline(matchweek)
    now = datetime.utcnow()
    current_week_revealed = deadline is not None and now >= deadline
    weeks = [week for week in all_matchweeks if competition.start_matchweek <= week <= matchweek]

    week_revealed_map: dict[int, bool] = {}
    for week in weeks:
        week_deadline = get_matchweek_deadline(week)
        week_revealed_map[week] = week_deadline is not None and now >= week_deadline

    selections = Selection.query.filter(
        Selection.competition_id == competition.id,
        Selection.matchweek.in_(weeks),
    ).all()
    selection_map = {(item.user_id, item.matchweek): item for item in selections}

    fixture_result_lookup = {
        (item.matchweek, item.home_team, item.away_team): item.result
        for item in FixtureResult.query.filter(FixtureResult.matchweek.in_(weeks)).all()
        if item.result
    }

    fixtures_by_week_and_team: dict[int, dict[str, str]] = {}
    for week in weeks:
        fixtures_by_week_and_team[week] = {}
        for fixture in get_matchweek_data(week)["fixtures"]:
            label = f"{fixture['home']} vs {fixture['away']}"
            fixtures_by_week_and_team[week][fixture["home"]] = label
            fixtures_by_week_and_team[week][fixture["away"]] = label

    players = []
    memberships = CompetitionMember.query.filter_by(competition_id=competition.id).all()
    user_ids = [membership.user_id for membership in memberships]
    users_by_id = {
        user.id: user
        for user in User.query.filter(User.id.in_(user_ids)).all()
    } if user_ids else {}

    for membership in memberships:
        user = users_by_id.get(membership.user_id)
        if user is None:
            continue

        picks = []
        for week in weeks:
            selection = selection_map.get((membership.user_id, week))
            team_name = selection.team_name if selection else None
            outcome = get_pick_outcome(week, team_name, result_lookup=fixture_result_lookup)

            if not week_revealed_map.get(week, False):
                picks.append({
                    "display": "status",
                    "has_submitted": selection is not None,
                })
                continue

            picks.append({
                "display": "team",
                "team_name": team_name,
                "team_badge_filename": get_team_badge_filename(team_name) if team_name else None,
                "fixture_label": fixtures_by_week_and_team.get(week, {}).get(team_name),
                "outcome": outcome,
            })

        players.append({
            "name": user.name,
            "lives": membership.lives,
            "eliminated": membership.lives <= 0,
            "picks": picks,
        })

    if not players:
        players.append({
            "name": current_user.name,
            "lives": member.lives,
            "eliminated": member.lives <= 0,
            "picks": [],
        })

    # Eliminated players (zero lives) sink to the bottom, alphabetical within each group.
    players.sort(key=lambda item: (item["eliminated"], item["name"].lower()))

    summary_players = []
    if current_week_revealed:
        losses = dict(
            db.session.query(MemberMatchweekResolution.user_id, func.count(MemberMatchweekResolution.id))
            .filter(
                MemberMatchweekResolution.competition_id == competition.id,
                MemberMatchweekResolution.matchweek <= matchweek,
                MemberMatchweekResolution.lost_life.is_(True),
            )
            .group_by(MemberMatchweekResolution.user_id)
            .all()
        )
        current_fixtures = {}
        for fixture in week_data["fixtures"]:
            current_fixtures[fixture["home"]] = f"{fixture['away']} (H)"
            current_fixtures[fixture["away"]] = f"{fixture['home']} (A)"

        def badge_data(team_name, week):
            filename = get_team_badge_filename(team_name)
            return {
                "team_name": team_name,
                "badge_url": url_for("files_asset", filename=filename) if filename else None,
                "outcome": get_pick_outcome(week, team_name, result_lookup=fixture_result_lookup),
            }

        for membership in memberships:
            user = users_by_id.get(membership.user_id)
            lives = max(0, 3 - losses.get(membership.user_id, 0))
            if user is None or lives == 0:
                continue
            current_pick = selection_map.get((membership.user_id, matchweek))
            previous_picks = [
                selection_map[(membership.user_id, week)]
                for week in weeks
                if week < matchweek and week_revealed_map.get(week, False)
                and (membership.user_id, week) in selection_map
            ][-5:]
            summary_players.append({
                "name": user.name,
                "lives": lives,
                "current_pick": badge_data(current_pick.team_name, matchweek) if current_pick else None,
                "fixture": current_fixtures.get(current_pick.team_name) if current_pick else None,
                "previous_picks": [badge_data(pick.team_name, pick.matchweek) for pick in previous_picks],
            })
        summary_players.sort(key=lambda player: player["name"].lower())

    return render_template(
        "view_selections.html",
        competition=competition,
        matchweek=matchweek,
        week_data=week_data,
        players=players,
        weeks=weeks,
        deadline=deadline,
        deadline_display=deadline.replace(tzinfo=timezone.utc).astimezone(UK_TIMEZONE) if deadline else None,
        current_week_revealed=current_week_revealed,
        summary_players=summary_players,
        summary_deadline=deadline.replace(tzinfo=timezone.utc).astimezone(UK_TIMEZONE).strftime("%d %b %Y %H:%M") if deadline else "",
    )


@app.route("/submit_pick/<int:competition_id>/<int:matchweek>", methods=["GET", "POST"])
@login_required
def submit_pick(competition_id: int, matchweek: int):
    competition = Competition.query.get_or_404(competition_id)
    if competition.archived_at is not None:
        if request.method == "POST":
            abort(403)
        return redirect(url_for("past_competitions"))
    member = CompetitionMember.query.filter_by(competition_id=competition.id, user_id=current_user.id).first()
    if not member:
        flash("You must join this competition first", "warning")
        return redirect(url_for("competitions"))

    resolve_completed_matchweeks_for_competition_if_due(competition)
    week_data = get_matchweek_data(matchweek)
    deadline = get_matchweek_deadline(matchweek)
    picks_locked = deadline is not None and datetime.utcnow() >= deadline
    pick_fixtures = []
    for fixture in week_data["fixtures"]:
        pick_fixtures.append({
            "home": fixture["home"],
            "away": fixture["away"],
            "home_badge_filename": get_team_badge_filename(fixture["home"]),
            "away_badge_filename": get_team_badge_filename(fixture["away"]),
        })

    existing_selection = Selection.query.filter_by(
        competition_id=competition.id,
        user_id=current_user.id,
        matchweek=matchweek,
    ).first()
    all_user_selections = Selection.query.filter_by(competition_id=competition.id, user_id=current_user.id).all()
    used_teams = {item.team_name for item in all_user_selections}
    blocked_teams = {
        team_name
        for team_name in used_teams
        if existing_selection is None or existing_selection.team_name != team_name
    }

    available_matchweeks = [
        entry["matchweek"]
        for entry in FIXTURES_BY_MATCHWEEK
        if entry["matchweek"] >= competition.start_matchweek
    ]
    current_index = available_matchweeks.index(matchweek) if matchweek in available_matchweeks else 0
    previous_matchweek = available_matchweeks[current_index - 1] if current_index > 0 else None
    next_matchweek = available_matchweeks[current_index + 1] if current_index < len(available_matchweeks) - 1 else None

    if request.method == "POST":
        if picks_locked:
            flash("This matchweek has already started. Picks can no longer be changed.", "danger")
            return redirect(url_for("submit_pick", competition_id=competition.id, matchweek=matchweek))

        action = request.form.get("action", "save")
        if action == "clear":
            if existing_selection is not None:
                db.session.delete(existing_selection)
                db.session.commit()
            flash("Pick removed", "success")
            return redirect(url_for("submit_pick", competition_id=competition.id, matchweek=matchweek))

        team = request.form.get("team", "").strip()
        if not team:
            flash("Please choose a team", "danger")
            return render_template(
                "submit_pick.html",
                competition=competition,
                matchweek=matchweek,
                week_data=week_data,
                pick_fixtures=pick_fixtures,
                existing_selection=existing_selection,
                blocked_teams=blocked_teams,
                previous_matchweek=previous_matchweek,
                next_matchweek=next_matchweek,
                available_matchweeks=available_matchweeks,
                picks_locked=picks_locked,
            )

        if team in blocked_teams:
            flash("That team has already been used in another matchweek", "danger")
            return render_template(
                "submit_pick.html",
                competition=competition,
                matchweek=matchweek,
                week_data=week_data,
                pick_fixtures=pick_fixtures,
                existing_selection=existing_selection,
                blocked_teams=blocked_teams,
                previous_matchweek=previous_matchweek,
                next_matchweek=next_matchweek,
                available_matchweeks=available_matchweeks,
                picks_locked=picks_locked,
            )

        selection = Selection.query.filter_by(
            competition_id=competition.id,
            user_id=current_user.id,
            matchweek=matchweek,
        ).first()
        if selection is None:
            selection = Selection(
                competition_id=competition.id,
                user_id=current_user.id,
                matchweek=matchweek,
                team_name=team,
            )
            db.session.add(selection)
        else:
            selection.team_name = team
        db.session.commit()
        flash("Pick saved", "success")
        return redirect(url_for("submit_pick", competition_id=competition.id, matchweek=matchweek))

    return render_template(
        "submit_pick.html",
        competition=competition,
        matchweek=matchweek,
        week_data=week_data,
        pick_fixtures=pick_fixtures,
        existing_selection=existing_selection,
        blocked_teams=blocked_teams,
        previous_matchweek=previous_matchweek,
        next_matchweek=next_matchweek,
        available_matchweeks=available_matchweeks,
        picks_locked=picks_locked,
    )


@app.route("/files/<path:filename>")
def files_asset(filename: str):
    return send_from_directory(FILES_DIR, filename)


@app.route("/fixtures")
def fixtures():
    return render_template("fixtures.html", fixture_rows=get_cached_fixture_rows())


@app.route("/rules-and-prizes")
def rules_and_prizes():
    return render_template("rules_prizes.html")


@app.route("/admin/results", methods=["GET", "POST"])
@login_required
def admin_results():
    if not current_user.is_admin:
        flash("Only the admin can manage fixture results", "danger")
        return redirect(url_for("home"))

    if request.method == "POST":
        if "changes" in request.form:
            if not competition_csrf_valid():
                abort(400, "Invalid form token. Reload the page and try again.")
            try:
                changes = json.loads(request.form["changes"])
            except (ValueError, TypeError):
                abort(400, "Invalid results. Reload the page and try again.")
            valid_fixtures = {
                (entry["matchweek"], fixture["home_team"], fixture["away_team"])
                for entry in FIXTURES_BY_MATCHWEEK for fixture in entry["fixtures"]
            }
            if not isinstance(changes, list):
                abort(400, "Invalid results. Reload the page and try again.")
            parsed_changes = []
            seen = set()
            for change in changes:
                if not isinstance(change, dict):
                    abort(400, "Invalid results. Reload the page and try again.")
                week, home, away, result = (
                    change.get("matchweek"), change.get("home_team"),
                    change.get("away_team"), change.get("result"),
                )
                if (type(week) is not int or not isinstance(home, str)
                        or not isinstance(away, str) or not isinstance(result, str)):
                    abort(400, "Invalid results. Reload the page and try again.")
                key = (week, home, away)
                if key not in valid_fixtures or key in seen or result not in ("", "home_win", "draw", "away_win"):
                    abort(400, "Invalid results. Reload the page and try again.")
                seen.add(key)
                parsed_changes.append((week, home, away, result))
            if not parsed_changes:
                flash("No result changes to save.", "warning")
                return redirect(url_for("admin_results"))
        else:
            # Retain compatibility with existing single-result submissions.
            matchweek = request.form.get("matchweek", type=int)
            home_team = request.form.get("home_team", "").strip()
            away_team = request.form.get("away_team", "").strip()
            result = request.form.get("result", "").strip()
            if matchweek is None or not home_team or not away_team or result not in ("", "home_win", "draw", "away_win"):
                abort(400, "Invalid fixture result.")
            parsed_changes = [(matchweek, home_team, away_team, result)]

        affected_weeks = set()
        for matchweek, home_team, away_team, result in parsed_changes:
            existing = FixtureResult.query.filter_by(
                matchweek=matchweek, home_team=home_team, away_team=away_team
            ).first()
            if result:
                if existing is None:
                    existing = FixtureResult(matchweek=matchweek, home_team=home_team, away_team=away_team)
                    db.session.add(existing)
                existing.result = result
            elif existing is not None:
                db.session.delete(existing)
            affected_weeks.add(matchweek)

        active_ids = db.session.query(Competition.id).filter(Competition.archived_at.is_(None))
        MatchweekOutcome.query.filter(
            MatchweekOutcome.matchweek.in_(affected_weeks),
            MatchweekOutcome.competition_id.in_(active_ids),
        ).update({"resolved": False}, synchronize_session=False)

        db.session.flush()

        affected_competitions = Competition.query.filter(
            Competition.archived_at.is_(None),
            Competition.start_matchweek <= max(affected_weeks),
        ).all()
        for affected_competition in affected_competitions:
            resolve_completed_matchweeks_for_competition(affected_competition)
            for matchweek in sorted(affected_weeks):
                if matchweek < affected_competition.start_matchweek:
                    continue
                outcome = MatchweekOutcome.query.filter_by(
                    competition_id=affected_competition.id, matchweek=matchweek,
                ).first()
                if outcome is not None and outcome.resolved:
                    notify_results_confirmed(affected_competition, matchweek)

        db.session.commit()
        invalidate_fixture_rows_cache()

        flash("Fixture result saved" if "changes" not in request.form else "Fixture results saved", "success")
        return redirect(url_for("admin_results"))

    fixtures_by_week = []
    for entry in FIXTURES_BY_MATCHWEEK:
        current_entries = []
        for fixture in entry["fixtures"]:
            result = FixtureResult.query.filter_by(
                matchweek=entry["matchweek"],
                home_team=fixture["home_team"],
                away_team=fixture["away_team"],
            ).first()
            current_entries.append({
                "home_team": fixture["home_team"],
                "away_team": fixture["away_team"],
                "result": result.result if result else None,
            })
        fixtures_by_week.append({"matchweek": entry["matchweek"], "fixtures": current_entries})

    return render_template("admin_results.html", fixtures_by_week=fixtures_by_week, csrf_token=competition_csrf_token())


@app.route("/admin/fixtures", methods=["GET", "POST"])
@login_required
def admin_fixtures():
    if not current_user.is_admin:
        flash("Only the admin can edit the fixture schedule", "danger")
        return redirect(url_for("home"))

    global FIXTURES_BY_MATCHWEEK

    if request.method == "POST":
        match_number = request.form.get("match_number", "").strip()
        new_matchweek_raw = request.form.get("matchweek", "").strip()
        new_date = request.form.get("date", "").strip()

        try:
            new_matchweek = int(new_matchweek_raw)
        except ValueError:
            flash("Matchweek must be a whole number", "danger")
            return redirect(url_for("admin_fixtures"))

        try:
            datetime.strptime(new_date, "%d/%m/%Y %H:%M")
        except ValueError:
            flash("Date must be in the format DD/MM/YYYY HH:MM, e.g. 17/08/2026 15:00", "danger")
            return redirect(url_for("admin_fixtures"))

        try:
            update_fixture_schedule(match_number, new_matchweek, new_date)
        except (FileNotFoundError, ValueError) as error:
            flash(str(error), "danger")
            return redirect(url_for("admin_fixtures"))

        FIXTURES_BY_MATCHWEEK = load_fixtures_from_csv()
        invalidate_fixture_rows_cache()

        flash("Fixture schedule updated", "success")
        return redirect(url_for("admin_fixtures"))

    return render_template("admin_fixtures.html", fixtures_by_week=FIXTURES_BY_MATCHWEEK)


def build_form_table() -> list[dict]:
    fixture_teams = {
        fixture["home_team"]
        for entry in FIXTURES_BY_MATCHWEEK
        for fixture in entry["fixtures"]
    } | {
        fixture["away_team"]
        for entry in FIXTURES_BY_MATCHWEEK
        for fixture in entry["fixtures"]
    }
    result_teams = {
        result.home_team
        for result in FixtureResult.query.all()
    } | {
        result.away_team
        for result in FixtureResult.query.all()
    }
    teams = sorted(fixture_teams | result_teams)

    all_results = FixtureResult.query.order_by(FixtureResult.matchweek.asc(), FixtureResult.id.asc()).all()

    table = []
    for team in teams:
        results = []
        seen_keys = set()

        for entry in FIXTURES_BY_MATCHWEEK:
            for fixture in entry["fixtures"]:
                if fixture["home_team"] != team and fixture["away_team"] != team:
                    continue

                result = FixtureResult.query.filter_by(
                    matchweek=entry["matchweek"],
                    home_team=fixture["home_team"],
                    away_team=fixture["away_team"],
                ).first()
                if not result or not result.result:
                    continue

                key = (entry["matchweek"], fixture["home_team"], fixture["away_team"])
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                if fixture["home_team"] == team:
                    if result.result == "home_win":
                        label, css_class = "W", "win"
                        opponent = fixture["away_team"]
                    elif result.result == "away_win":
                        label, css_class = "L", "loss"
                        opponent = fixture["away_team"]
                    else:
                        label, css_class = "D", "draw"
                        opponent = fixture["away_team"]
                else:
                    if result.result == "away_win":
                        label, css_class = "W", "win"
                        opponent = fixture["home_team"]
                    elif result.result == "home_win":
                        label, css_class = "L", "loss"
                        opponent = fixture["home_team"]
                    else:
                        label, css_class = "D", "draw"
                        opponent = fixture["home_team"]

                results.append({
                    "matchweek": entry["matchweek"],
                    "label": label,
                    "class": css_class,
                    "opponent": f"vs {opponent}",
                })

        for result in all_results:
            if team not in {result.home_team, result.away_team}:
                continue

            key = (result.matchweek, result.home_team, result.away_team)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            if result.home_team == team:
                if result.result == "home_win":
                    label, css_class = "W", "win"
                    opponent = result.away_team
                elif result.result == "away_win":
                    label, css_class = "L", "loss"
                    opponent = result.away_team
                else:
                    label, css_class = "D", "draw"
                    opponent = result.away_team
            else:
                if result.result == "away_win":
                    label, css_class = "W", "win"
                    opponent = result.home_team
                elif result.result == "home_win":
                    label, css_class = "L", "loss"
                    opponent = result.home_team
                else:
                    label, css_class = "D", "draw"
                    opponent = result.home_team

            results.append({
                "matchweek": result.matchweek,
                "label": label,
                "class": css_class,
                "opponent": f"vs {opponent}",
            })

        recent_results = sorted(results, key=lambda item: item["matchweek"])[-6:]
        slots = [None] * 6
        for index, result in enumerate(recent_results):
            slots[5 - (len(recent_results) - 1 - index)] = result

        table.append({"team": team, "slots": slots})

    return table


@app.route("/league_table")
@login_required
def league_table():
    table = build_form_table()
    return render_template("league_table.html", table=table)


def _get_or_create_preference(user_id: int) -> NotificationPreference:
    preference = NotificationPreference.query.filter_by(user_id=user_id).first()
    if preference is None:
        preference = NotificationPreference(user_id=user_id)
        db.session.add(preference)
        db.session.commit()
    return preference


def _preference_payload(preference: NotificationPreference) -> dict:
    return {name: bool(getattr(preference, name)) for name in NOTIFICATION_TYPES}


@app.route("/notifications", methods=["GET", "POST"])
@login_required
def notifications():
    if not NOTIFICATIONS_ENABLED:
        abort(404)

    preference = _get_or_create_preference(current_user.id)

    if request.method == "POST":
        for name in NOTIFICATION_TYPES:
            setattr(preference, name, request.form.get(name) == "on")
        if preference.activated_at is None:
            preference.activated_at = datetime.utcnow()
        db.session.commit()
        flash("Preferences updated ✓", "success")
        return redirect(url_for("notifications"))

    return render_template(
        "notifications.html",
        preference=preference,
        vapid_public_key=get_vapid_public_key_b64(),
    )


@app.route("/notifications/subscribe", methods=["POST"])
@login_required
def notifications_subscribe():
    """Register (or refresh) this device's push subscription for the logged-in user.

    The first time a user ever activates push, all four categories are switched on so
    that enabling notifications does something useful straight away. After that their
    saved choices are left untouched, however many devices they add."""
    if not NOTIFICATIONS_ENABLED:
        abort(404)

    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if (
        not isinstance(endpoint, str)
        or not _valid_push_endpoint(endpoint)
        or not isinstance(p256dh, str)
        or not p256dh
        or not isinstance(auth, str)
        or not auth
    ):
        return jsonify({"error": "Invalid push subscription"}), 400

    subscription = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if subscription is None:
        subscription = PushSubscription(
            user_id=current_user.id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
        )
        db.session.add(subscription)
    else:
        subscription.user_id = current_user.id
        subscription.p256dh = p256dh
        subscription.auth = auth

    preference = _get_or_create_preference(current_user.id)
    first_activation = preference.activated_at is None
    if first_activation:
        for name in NOTIFICATION_TYPES:
            setattr(preference, name, True)
        preference.activated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({
        "status": "ok",
        "first_activation": first_activation,
        "preferences": _preference_payload(preference),
    })


@app.route("/notifications/unsubscribe", methods=["POST"])
@login_required
def notifications_unsubscribe():
    """Remove this device's push subscription. Only the owning user may remove it."""
    if not NOTIFICATIONS_ENABLED:
        abort(404)

    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if not isinstance(endpoint, str) or not _valid_push_endpoint(endpoint):
        return jsonify({"error": "Invalid endpoint"}), 400

    subscription = PushSubscription.query.filter_by(endpoint=endpoint, user_id=current_user.id).first()
    if subscription is not None:
        _delete_subscription(subscription)
        db.session.commit()
    return jsonify({"status": "ok"})


@app.route("/notifications/status", methods=["POST"])
@login_required
def notifications_status():
    """Tell the page whether the device's current subscription is known to the server."""
    if not NOTIFICATIONS_ENABLED:
        abort(404)

    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    known = (
        isinstance(endpoint, str)
        and _valid_push_endpoint(endpoint)
        and PushSubscription.query.filter_by(endpoint=endpoint, user_id=current_user.id).first() is not None
    )
    return jsonify({"subscribed": known})


@app.route("/notifications/vapid-public-key")
def notifications_vapid_public_key():
    if not NOTIFICATIONS_ENABLED:
        abort(404)

    return jsonify({"publicKey": get_vapid_public_key_b64()})


# Served from the site root so the worker controls every page, including /notifications.
@app.route("/sw.js")
def service_worker():
    response = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


if __name__ == "__main__":
    with app.app_context():
        db.create_all()

    from apscheduler.schedulers.background import BackgroundScheduler

    def run_deadline_notification_check() -> None:
        with app.app_context():
            check_and_send_deadline_notifications()

    if NOTIFICATIONS_ENABLED:
        scheduler = BackgroundScheduler(daemon=True)
        scheduler.add_job(
            run_deadline_notification_check,
            "interval",
            minutes=NOTIFICATION_POLL_MINUTES,
            id="deadline_notifications",
        )
        scheduler.start()

    _port = int(os.environ.get("LFS_PORT", "5000"))
    app.run(host="0.0.0.0", port=_port, debug=True, use_reloader=False)
