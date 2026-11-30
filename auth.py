"""Authentication module for email OTP-based authentication"""

import hashlib
import os
import re
import secrets
import smtplib
import socket
import time
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from functools import wraps
from urllib.parse import urlparse

from flask import session, jsonify
from sqlalchemy.exc import IntegrityError
from models import db, Room, User, OTPToken, utcnow


def load_secret_key(instance_path, environ=os.environ):
    """The key Flask signs session cookies with.

    SECRET_KEY from the environment wins. Otherwise we keep a random key in
    instance/secret_key, created once (owner-only) & reused, so sign-ins
    survive restarts. There is no built-in default: a published default
    would let anyone forge a session cookie for any user_id.
    """
    if environ.get("SECRET_KEY"):
        return environ["SECRET_KEY"]
    path = os.path.join(instance_path, "secret_key")
    try:
        with open(path) as handle:
            key = handle.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_hex(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key)
    return key


def generate_otp():
    """Generate a 6-digit OTP code from a cryptographic source."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


_DOMAIN_RE = re.compile(r"^[a-zA-Z0-9.-]+$")


def _valid_sender_domain(candidate):
    if not isinstance(candidate, str):
        return None
    domain = candidate.strip().rstrip(".")
    if (
        not domain
        or len(domain) > 253
        or not _DOMAIN_RE.fullmatch(domain)
        or domain.startswith(".")
        or ".." in domain
    ):
        return None
    return domain


def get_default_from_email(smtp_user=None):
    """Derive a default sender address from OPENCOMPLETION_PUBLIC_URL or the
    system hostname (never raw request.host)."""
    public_url = (os.environ.get("OPENCOMPLETION_PUBLIC_URL") or "").strip()
    if public_url:
        domain = _valid_sender_domain(urlparse(public_url).hostname)
        if domain and domain not in ("localhost", "127.0.0.1"):
            return f"noreply@{domain}"

    try:
        domain = _valid_sender_domain(socket.getfqdn())
        if domain and domain not in ("localhost", "127.0.0.1"):
            return f"noreply@{domain}"
    except Exception:
        pass

    return smtp_user or "noreply@localhost"


def is_reserved_display_name(name):
    """True when `name` is reserved for system/model turns (`system`, a
    configured model id, or an allowed Bedrock model id)."""
    if not isinstance(name, str):
        return False
    stripped = name.strip()
    lowered = stripped.lower()
    if not lowered:
        return False
    if lowered == "system":
        return True
    from routes import DEPS

    system_users = DEPS.get("system_users") or []
    if lowered in {str(n).lower() for n in system_users}:
        return True
    import bedrock

    if bedrock.allowed(stripped):
        return True
    named = os.environ.get("OPENCOMPLETION_BEDROCK_MODELS", "")
    if lowered in {m.strip().lower() for m in named.split(",") if m.strip()}:
        return True
    return False


def send_otp_email(email, otp_code):
    """Send OTP code to user's email via SMTP

    Attempts to send via localhost:25 first. If that fails, tries configured SMTP.
    Falls back to console output if all methods fail.

    Returns where the code went: "email" when a mail server accepted it,
    "console" when it was only printed to this server's log. Both are
    truthy so sign in still works in development, but the page says which
    one happened rather than claiming an email was sent.

    Optional environment variables (only needed if localhost SMTP unavailable):
    - SMTP_HOST: SMTP server hostname (e.g., smtp.gmail.com)
    - SMTP_PORT: SMTP server port (e.g., 587)
    - SMTP_USER: SMTP username/email
    - SMTP_PASSWORD: SMTP password or app-specific password
    - SMTP_FROM_EMAIL: Email address to send from (auto-detected if not set)
    - SMTP_FROM_NAME: Display name for sender
    """
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "587")) if smtp_host else 587
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")

    from_email = (os.environ.get("SMTP_FROM_EMAIL") or "").strip()
    if not from_email:
        from_email = get_default_from_email(smtp_user)
    from_name = os.environ.get("SMTP_FROM_NAME", "OpenCompletion")

    # Create message
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Your OpenCompletion verification code: {otp_code}"
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = email

    # Plain text version
    text = f"""
Your OpenCompletion verification code is: {otp_code}

This code will expire in 10 minutes.

If you didn't request this code, you can safely ignore this email.
"""

    # HTML version
    html = f"""
<html>
  <body style="font-family: Arial, sans-serif; padding: 20px;">
    <h2>Your OpenCompletion Verification Code</h2>
    <p>Enter this code to complete your authentication:</p>
    <h1 style="background-color: #f0f0f0; padding: 15px; text-align: center; letter-spacing: 5px;">
      {otp_code}
    </h1>
    <p style="color: #666;">This code will expire in 10 minutes.</p>
    <p style="color: #999; font-size: 12px;">
      If you didn't request this code, you can safely ignore this email.
    </p>
  </body>
</html>
"""

    # Attach both versions
    msg.attach(MIMEText(text, "plain"))
    msg.attach(MIMEText(html, "html"))

    # Try localhost:25 first (common for development with local mail server)
    try:
        with smtplib.SMTP("localhost", 25, timeout=2) as server:
            server.send_message(msg)
        print(f"[INFO] OTP sent via localhost:25 to {email}")
        return "email"
    except (ConnectionRefusedError, OSError, smtplib.SMTPException):
        # Localhost not available, try configured SMTP if available
        if smtp_host and smtp_user and smtp_password:
            try:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_password)
                    server.send_message(msg)
                print(f"[INFO] OTP sent via {smtp_host} to {email}")
                return "email"
            except Exception as smtp_error:
                print(f"[ERROR] Failed to send OTP via {smtp_host}: {smtp_error}")

        if not otp_console_allowed():
            print("[ERROR] Sign-in code not sent: no mail server took it")
            return None

        # Fall back to console output
        print(f"\n{'='*60}")
        print(f"[DEVELOPMENT] OTP Email - localhost:25 unavailable")
        print(f"{'='*60}")
        print(f"To: {email}")
        print(f"Subject: Your OpenCompletion verification code: {otp_code}")
        print(f"\nOTP CODE: {otp_code}")
        print(f"\nThis code expires in 10 minutes.")
        print(f"{'='*60}\n")
        # Truthy so the development workflow still signs in.
        return "console"


def served_over_https():
    """Whether OPENCOMPLETION_PUBLIC_URL says people reach us over HTTPS:
    our mark of a real deployment, as opposed to a dev server."""
    return os.environ.get("OPENCOMPLETION_PUBLIC_URL", "").startswith("https://")


def _switch(name, default):
    value = os.environ.get(name, "").strip().lower()
    if value in ("on", "1", "true", "yes"):
        return True
    if value in ("off", "0", "false", "no"):
        return False
    return default


def cookie_secure():
    """Session cookies marked Secure: OPENCOMPLETION_COOKIE_SECURE (on/off),
    else whenever we are served over HTTPS."""
    return _switch("OPENCOMPLETION_COOKIE_SECURE", served_over_https())


def otp_console_allowed():
    """A sign-in code we could not email may be printed to our log instead:
    OPENCOMPLETION_OTP_CONSOLE (on/off), else only on a dev server. On a
    real deployment anyone could have codes for any address written into
    our log, & the page told them so."""
    return _switch("OPENCOMPLETION_OTP_CONSOLE", not served_over_https())


def create_otp_token(email):
    """Create and store an OTP token for the given email"""
    # Invalidate any existing unused OTP tokens for this email
    existing_tokens = OTPToken.query.filter_by(email=email, used=False).all()
    for token in existing_tokens:
        token.used = True

    # A fresh code gets a fresh budget of guesses
    _otp_failures.pop(email, None)

    # Generate new OTP
    otp_code = generate_otp()
    otp_token = OTPToken(email=email, otp_code=otp_code)

    db.session.add(otp_token)
    db.session.commit()

    return otp_token


# Wrong guesses allowed per email before every live code for it is burned.
# A 6-digit code would otherwise fall to brute force inside its 10 minutes;
# burning forces a fresh code, which emails its owner. The counter lives in
# memory (a restart only resets counts; burned codes stay burned in the
# database), so no schema change is needed.
MAX_OTP_FAILURES = 5
MAX_OTP_FAILURE_ENTRIES = 10000
OTP_FAILURE_TTL = 600  # matches OTPToken 10-minute lifetime
_otp_failures = {}


def _prune_otp_failures(now):
    expired = [
        k
        for k, entry in _otp_failures.items()
        if not isinstance(entry, tuple) or now - entry[1] >= OTP_FAILURE_TTL
    ]
    for k in expired:
        _otp_failures.pop(k, None)
    while len(_otp_failures) > MAX_OTP_FAILURE_ENTRIES:
        _otp_failures.pop(next(iter(_otp_failures)), None)


def verify_otp(email, otp_code):
    """Verify an OTP code for the given email

    Returns:
        - OTPToken object if valid
        - None if invalid (the MAX_OTP_FAILURES-th miss burns every live
          code for this email)
    """
    otp_token = OTPToken.query.filter_by(
        email=email, otp_code=otp_code, used=False
    ).first()

    if otp_token and otp_token.is_valid():
        # Atomic compare-and-swap so two concurrent requests cannot redeem
        # the same OTP code twice.
        updated = OTPToken.query.filter_by(id=otp_token.id, used=False).update(
            {"used": True}
        )
        if updated != 1:
            db.session.rollback()
            return None
        db.session.commit()
        _otp_failures.pop(email, None)
        return otp_token

    # Only a live code can be guessed, so only it gets a counter; random
    # emails with no code never grow our in-memory table.
    live = [
        token
        for token in OTPToken.query.filter_by(email=email, used=False).all()
        if token.is_valid()
    ]
    if not live:
        _otp_failures.pop(email, None)
        return None
    now = time.monotonic()
    _prune_otp_failures(now)
    prev = _otp_failures.get(email)
    prev_count = prev[0] if isinstance(prev, tuple) else (prev or 0)
    failures = prev_count + 1
    if failures >= MAX_OTP_FAILURES:
        for token in live:
            token.used = True
        db.session.commit()
        _otp_failures.pop(email, None)
    else:
        _otp_failures.pop(email, None)
        _otp_failures[email] = (failures, now)
        if len(_otp_failures) > MAX_OTP_FAILURE_ENTRIES:
            _otp_failures.pop(next(iter(_otp_failures)), None)
    return None


def get_or_create_user(email):
    """Get existing user by email or return None if doesn't exist"""
    return User.query.filter_by(email=email).first()


def create_user(email, display_name):
    """Create a new user with email and display name"""
    if is_reserved_display_name(display_name):
        return None, "Display name is reserved"

    # Check if display name is already taken (case-insensitive)
    existing_user = User.query.filter(
        db.func.lower(User.display_name) == display_name.lower()
    ).first()
    if existing_user:
        return None, "Display name already taken"

    # Check if email already exists
    existing_email = User.query.filter_by(email=email).first()
    if existing_email:
        return None, "Email already registered"

    user = User(email=email, display_name=display_name)
    db.session.add(user)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None, "Display name or email already taken"

    return user, None


# A guest's rooms: their session holds a random key, a room they make keeps
# its sha256 (Room.creator_key), so the browser that made a room may archive
# or delete it & claims it on signing in. Only a digest reaches our database.
GUEST_KEY = "guest_room_key"


def guest_room_key(create=False):
    """sha256 of this browser's guest key, made when `create` (a guest
    making a room); None when it has none."""
    raw = session.get(GUEST_KEY)
    if not raw and create:
        raw = secrets.token_hex(32)
        session[GUEST_KEY] = raw
        session.permanent = True  # outlives a browser restart, as sign in does
    return hashlib.sha256(raw.encode()).hexdigest() if raw else None


def mark_new_room(room, user):
    """A room someone just made: theirs when signed in, else this browser's."""
    if user:
        room.owner_id = user.id
        room.creator_key = None
    else:
        room.owner_id = None
        room.creator_key = guest_room_key(create=True)


def _room_field(room, name):
    # A Room, or a search result's dict (routes.rooms.search_messages)
    return room.get(name) if isinstance(room, dict) else getattr(room, name, None)


def made_here(room):
    """True for an unowned room this browser made."""
    key = _room_field(room, "creator_key") if room else None
    if not key or _room_field(room, "owner_id"):
        return False
    return secrets.compare_digest(key, guest_room_key() or "")


def may_remove(room, user):
    """Who may archive or delete a room: its owner, or for a guest's room
    the browser that made it."""
    if not room:
        return False
    owner_id = _room_field(room, "owner_id")
    if owner_id:
        return bool(user) and user.id == owner_id
    return made_here(room)


def claim_guest_rooms(user):
    """Signing in: the rooms this browser made as a guest become `user`'s."""
    key = guest_room_key()
    if not key:
        return 0
    rooms = Room.query.filter_by(owner_id=None, creator_key=key).all()
    for room in rooms:
        room.owner_id = user.id
        room.creator_key = None
    return len(rooms)


def login_user(user):
    """Create session for authenticated user"""
    session["user_id"] = user.id
    session["user_email"] = user.email
    session["display_name"] = user.display_name
    session.permanent = True  # Use permanent session

    claim_guest_rooms(user)
    session.pop(GUEST_KEY, None)
    session.pop("pending_email", None)
    session.pop("pending_email_at", None)
    session.pop("code_jobs", None)

    # Update last login
    user.last_login = utcnow()
    db.session.commit()


def logout_user():
    """Clear user session"""
    session.pop("user_id", None)
    session.pop("user_email", None)
    session.pop("display_name", None)
    session.pop("pending_email", None)
    session.pop("pending_email_at", None)
    session.pop("code_jobs", None)


def get_current_user():
    """Get currently authenticated user from session"""
    user_id = session.get("user_id")
    if user_id:
        return db.session.get(User, user_id)
    return None


def require_auth(f):
    """Decorator to require authentication for a route"""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = get_current_user()
        if not user:
            return jsonify({"error": "Authentication required"}), 401
        return f(*args, **kwargs)

    return decorated_function


def is_authenticated():
    """Check if current request is authenticated"""
    return "user_id" in session
