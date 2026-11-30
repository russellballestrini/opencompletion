"""Pages people open: home, sign in, profile, our style guide, favicon."""

import os
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    request,
    send_from_directory,
    url_for,
)

import auth
from blob_store import max_bytes as max_upload_bytes
from models import Room
from routes.rooms import activity_cards, room_access_denied

bp = Blueprint("pages", __name__)


@bp.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(current_app.root_path, "static"), "favicon.ico"
    )


@bp.app_context_processor
def brand():
    """Our name atop every page: OPENCOMPLETION_BRAND (say "uncloseai")
    lets one deployment carry its own, OpenCompletion otherwise."""
    limit = max_upload_bytes()
    return {
        "brand_name": os.environ.get("OPENCOMPLETION_BRAND") or "OpenCompletion",
        # Our composer refuses a file over this before uploading it.
        "max_upload_bytes": limit,
        "max_upload_mb": f"{limit / (1024 * 1024):g}",
    }


@bp.app_context_processor
def sidebar():
    """Every page's sidebar (_app_sidebar.html) lists our chats; a route
    that passes its own `user` still decides who that is."""
    return sidebar_chats(auth.get_current_user())


# How many chats each sidebar list shows; /browse has every room.
SIDEBAR_CHATS = 30


def sidebar_chats(user):
    """What _app_sidebar.html lists, on our home & every chat: rooms you
    own (private ones too), newest first, and public rooms. Never anyone
    else's private room, & no room in both lists: a public room of yours
    sits under Your rooms only (a walk of our app, 2026-11-10: the open room showed
    twice, both rows highlighted)."""
    your_chats = []
    if user:
        your_chats = (
            Room.query.filter_by(is_archived=False, owner_id=user.id)
            .order_by(Room.updated_at.desc(), Room.id.desc())
            .limit(SIDEBAR_CHATS)
            .all()
        )
    public_chats = Room.query.filter_by(is_private=False, is_archived=False)
    if your_chats:
        public_chats = public_chats.filter(
            Room.id.notin_([room.id for room in your_chats])
        )
    public_chats = (
        public_chats.order_by(Room.updated_at.desc(), Room.id.desc())
        .limit(SIDEBAR_CHATS)
        .all()
    )
    return {"user": user, "your_chats": your_chats, "public_chats": public_chats}


@bp.route("/")
def index():
    """Our home: an empty chat. The first message makes a room (private,
    or a multiplayer chatroom) & opens it."""
    return render_template("home.html", user=auth.get_current_user())


def safe_next_url(value):
    """A same-site path to return to after sign in, else home.

    Only a single leading slash is accepted, so `//evil.example` and
    `https://...` can never turn our sign-in page into an open redirect.
    """
    # Browsers drop tabs & newlines inside URLs, so "/\t/evil.example" would
    # become "//evil.example": refuse any control character or backslash.
    if not value or any(ord(c) < 0x20 or ord(c) == 0x7F or c == "\\" for c in value):
        return "/"
    parts = urlsplit(value)
    if value.startswith("/") and not value.startswith("//") and not parts.netloc:
        if not parts.scheme:
            return value
    return "/"


@bp.route("/auth")
def auth_page():
    """Authentication page"""
    return render_template(
        "auth.html",
        user=auth.get_current_user(),
        next_url=safe_next_url(request.args.get("next", "")),
    )


@bp.route("/manifest.webmanifest")
def web_manifest():
    """Our web app manifest: phones (& desktop browsers) install us as an
    app under our brand, opening on an empty chat. Icons: static/images."""
    brand = os.environ.get("OPENCOMPLETION_BRAND") or "OpenCompletion"

    def icon(name, size, purpose="any"):
        return {
            "src": url_for("static", filename=f"images/{name}"),
            "sizes": f"{size}x{size}",
            "type": "image/png",
            "purpose": purpose,
        }

    manifest = {
        "name": brand,
        "short_name": brand[:12],
        "description": "Chat rooms where people & machine learning models work together.",
        "id": "/",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#000000",
        "theme_color": "#f5f5f7",
        "icons": [
            icon("icon-192.png", 192),
            icon("icon-512.png", 512),
            icon("icon-512.png", 512, "maskable"),
        ],
    }
    response = jsonify(manifest)
    response.mimetype = "application/manifest+json"
    response.cache_control.max_age = 3600
    return response


@bp.route("/styleguide")
def styleguide():
    """Our living style guide: every shared component, rendered by our CSS.

    docs/STYLEGUIDE.md explains the rules; this page shows them & is what
    tests/functional/test_ui_contract.py loads at phone & desktop widths.
    """
    return render_template("styleguide.html", user=auth.get_current_user())


@bp.route("/verify")
def verify_page():
    """Verify a transcript: a room's JSON download checked against its own
    chain root by the reader's browser (static/js/verify.js, a port of
    chain.verify_message). Nothing is uploaded; this route only serves
    the page."""
    return render_template("verify.html", user=auth.get_current_user())


@bp.route("/profile")
def profile_page():
    """Profile settings page — works for both authenticated users and guests."""
    user = auth.get_current_user()
    return render_template("profile.html", user=user)


# Cap each room section returned to the command palette.
PALETTE_ROOMS_LIMIT = 50


def _palette_room(room):
    return {
        "id": room.id,
        "name": room.name,
        "title": room.title or room.name,
        "is_private": bool(room.is_private),
        "url": url_for("chat", room_name=room.name),
    }


@bp.route("/api/palette/items", methods=["GET"])
def palette_items():
    """Rooms and activities for the command palette (respects room_access_denied)."""
    user = auth.get_current_user()

    your_rooms = []
    if user:
        your_rooms = [
            room
            for room in (
                Room.query.filter_by(is_archived=False, owner_id=user.id)
                .order_by(Room.updated_at.desc(), Room.id.desc())
                .limit(PALETTE_ROOMS_LIMIT)
                .all()
            )
            if not room_access_denied(room, user)
        ]

    public_query = Room.query.filter_by(is_private=False, is_archived=False)
    if your_rooms:
        public_query = public_query.filter(
            Room.id.notin_([room.id for room in your_rooms])
        )
    public_rooms = [
        room
        for room in (
            public_query.order_by(Room.updated_at.desc(), Room.id.desc())
            .limit(PALETTE_ROOMS_LIMIT)
            .all()
        )
        if not room_access_denied(room, user)
    ]

    cards = [
        card
        for card in activity_cards()
        if card["name"].lower().startswith("activity")
        and card.get("listed", True)
        and card.get("readable", True)
    ]
    cards.sort(key=lambda card: card["title"].lower())
    activities = [
        {
            "title": card["title"],
            "path": card["path"],
            "kind": card.get("kind"),
            "description": card.get("description") or "",
        }
        for card in cards
    ]

    return jsonify(
        {
            "your_rooms": [_palette_room(room) for room in your_rooms],
            "public_rooms": [_palette_room(room) for room in public_rooms],
            "activities": activities,
        }
    )
