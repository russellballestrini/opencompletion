"""File uploads (blob_store.py, routes/files.py): stored once per content
in SQLite, served under the room's access rule, limited in size & rate,
read by models; plus our Stop button & voice input's transcription."""

import io
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(autouse=True)
def fresh_limits():
    from routes import files, speech

    files.UPLOAD_THROTTLE.reset()
    speech.TRANSCRIBE_THROTTLE.reset()
    yield
    files.UPLOAD_THROTTLE.reset()
    speech.TRANSCRIBE_THROTTLE.reset()


def make_user(email, name):
    from models import User, db

    user = User(email=email, display_name=name)
    db.session.add(user)
    db.session.commit()
    return user


def make_room(name, owner=None, private=False):
    from models import Room, db

    room = Room(name=name, is_private=private, owner_id=owner.id if owner else None)
    db.session.add(room)
    db.session.commit()
    return room


def client_for(test_app, user=None, ip="203.0.113.7"):
    client = test_app.test_client()
    client.environ_base["HTTP_X_FORWARDED_FOR"] = ip
    if user:
        with client.session_transaction() as session:
            session["user_id"] = user.id
    return client


def upload(client, room, data, name, mime="application/octet-stream"):
    return client.post(
        f"/api/rooms/{room}/attachments",
        data={"file": (io.BytesIO(data), name, mime)},
        content_type="multipart/form-data",
    )


# --- uploading & serving --------------------------------------------------


def test_upload_then_fetch_a_file(test_app):
    make_room("lobby")
    client = client_for(test_app)
    response = upload(client, "lobby", b"hello world\n", "notes.txt", "text/plain")
    assert response.status_code == 201, response.json
    body = response.json
    assert body["filename"] == "notes.txt" and body["size"] == 12
    assert not body["is_image"]
    served = client.get(body["url"])
    assert served.status_code == 200 and served.data == b"hello world\n"
    assert served.headers["X-Content-Type-Options"] == "nosniff"
    assert served.headers["Content-Disposition"].startswith("inline")


def test_images_show_inline_but_svg_and_html_download(test_app):
    make_room("lobby")
    client = client_for(test_app)
    image = upload(client, "lobby", PNG, "dot.png", "image/png").json
    assert image["is_image"]
    assert client.get(image["url"]).mimetype == "image/png"
    for name, mime in (("x.svg", "image/svg+xml"), ("x.html", "text/html")):
        got = client.get(
            upload(client, "lobby", b"<script>1</script>", name, mime).json["url"]
        )
        assert got.headers["Content-Disposition"].startswith("attachment")
        assert got.mimetype == "application/octet-stream"
        assert "sandbox" in got.headers["Content-Security-Policy"]


def test_unchanged_files_answer_304(test_app):
    make_room("lobby")
    client = client_for(test_app)
    url = upload(client, "lobby", b"same", "a.txt").json["url"]
    etag = client.get(url).headers["ETag"]
    assert client.get(url, headers={"If-None-Match": etag}).status_code == 304


def test_files_over_our_limit_are_refused(test_app, monkeypatch):
    monkeypatch.setenv("OPENCOMPLETION_UPLOAD_MAX_MB", "0.001")  # ~1 KB
    make_room("lobby")
    response = upload(client_for(test_app), "lobby", b"x" * 2000, "big.bin")
    assert response.status_code == 413
    assert "limited to" in response.json["error"]


def test_a_body_naming_no_length_is_capped_too(test_app, monkeypatch):
    """Chunked uploads carry no Content-Length; parsing stops at our cap."""
    import io

    monkeypatch.setenv("OPENCOMPLETION_UPLOAD_MAX_MB", "0.001")  # ~1 KB
    make_room("lobby")
    boundary = "b0undary"

    def part(name, data):
        head = (
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{name}"; filename="{name}.bin"\r\n\r\n'
        )
        return head.encode() + data + b"\r\n"

    # Our file is small; the body around it is not, & says so nowhere.
    body = (
        part("file", b"tiny")
        + part("padding", b"x" * 200_000)
        + f"--{boundary}--\r\n".encode()
    )
    response = client_for(test_app).post(
        "/api/rooms/lobby/attachments",
        input_stream=io.BytesIO(body),
        content_type=f"multipart/form-data; boundary={boundary}",
        environ_overrides={"wsgi.input_terminated": True, "CONTENT_LENGTH": ""},
    )
    assert response.status_code == 413
    assert "limited to" in response.json["error"]


def test_empty_or_missing_files_are_refused(test_app):
    make_room("lobby")
    client = client_for(test_app)
    assert upload(client, "lobby", b"", "empty.txt").status_code == 400
    assert client.post("/api/rooms/lobby/attachments").status_code == 400


def test_a_solo_chats_files_are_its_owners_alone(test_app):
    owner = make_user("owner@example.test", "owner")
    make_room("secret", owner=owner, private=True)
    mine = upload(client_for(test_app, owner), "secret", b"diary", "diary.txt")
    assert mine.status_code == 201
    url = mine.json["url"]
    stranger = make_user("x@example.test", "x")
    for client in (client_for(test_app), client_for(test_app, stranger)):
        # Told whose it is, never handed a byte of it.
        refused = client.get(url)
        assert refused.status_code == 403 and b"solo chat" in refused.data
        assert b"diary" not in refused.data.replace(b"diary.txt", b"")
        assert upload(client, "secret", b"spam", "spam.txt").status_code == 404
    assert client_for(test_app, owner).get(url).data == b"diary"


def test_a_file_is_found_by_its_random_id_and_name_together(test_app):
    make_room("lobby")
    client = client_for(test_app)
    body = upload(client, "lobby", b"public notes", "notes.txt", "text/plain").json
    assert client.get(body["url"]).status_code == 200
    from models import Attachment

    row = Attachment.query.one()
    # Its address carries a random id, never the row id that counts up.
    assert len(body["id"]) == 32 and body["id"] in body["url"]
    assert client.get(f"/attachments/{row.id}/notes.txt").status_code == 404
    assert client.get(f"/attachments/{'0' * 32}/notes.txt").status_code == 404
    # & the name must match too.
    assert client.get(f"/attachments/{body['id']}/x").status_code == 404
    assert client.get(f"/attachments/{body['id']}/notes.TXT").status_code == 404


def test_one_files_id_with_anothers_name_leads_to_the_file_named(test_app):
    """A model that shared a .wav & a .mp3 wrote the mp3's link with the
    wav's id (fox, 2026-11-10): the name is what it meant."""
    make_room("lobby")
    make_room("other")
    client = client_for(test_app)
    wav = upload(client, "lobby", b"RIFF wav", "ring.wav", "audio/wav").json
    old = upload(client, "lobby", b"ID3 first", "ring.mp3", "audio/mpeg").json
    mp3 = upload(client, "lobby", b"ID3 newest", "ring.mp3", "audio/mpeg").json
    upload(client, "other", b"elsewhere", "secret.txt", "text/plain")

    crossed = client.get(f"/attachments/{wav['id']}/ring.mp3")
    # Sent to this room's file of that name, its newest; never the wav.
    assert crossed.status_code == 302 and crossed.headers["Location"] == mp3["url"]
    assert mp3["url"] != old["url"]
    assert client.get(crossed.headers["Location"]).data == b"ID3 newest"
    # A name no file here has, or another room's file's name, is a 404.
    assert client.get(f"/attachments/{wav['id']}/ring.ogg").status_code == 404
    assert client.get(f"/attachments/{wav['id']}/secret.txt").status_code == 404


def test_a_solo_chats_file_names_cannot_be_tried_by_anyone_else(test_app):
    from models import Attachment, Room, db

    make_room("lobby")
    client = client_for(test_app)
    wav = upload(client, "lobby", b"RIFF wav", "ring.wav", "audio/wav").json
    upload(client, "lobby", b"ID3", "ring.mp3", "audio/mpeg")
    room = Room.query.filter_by(name="lobby").one()
    room.is_private, room.owner_id = True, 4242
    db.session.commit()
    assert Attachment.query.count() == 2
    # Not its owner: a right name & a wrong one read exactly the same. Each
    # says whose it is & what to do, never a byte or another file's name.
    names = ("ring.mp3", "ring.wav", "nope")
    answers = [client.get(f"/attachments/{wav['id']}/{name}") for name in names]
    assert [a.status_code for a in answers] == [403, 403, 403]
    # Each page differs only by the address asked for (where Sign in
    # returns to): take that out & all three are one page.
    pages = {
        a.get_data(as_text=True).replace(name, "NAME")
        for a, name in zip(answers, names)
    }
    assert len(pages) == 1
    page = pages.pop()
    assert "solo chat" in page and "sign in" in page and 'name="viewport"' in page
    assert "RIFF" not in page and "ring" not in page
    # An id no file has stays a plain 404: nothing to say about nothing.
    assert client.get(f"/attachments/{'0' * 32}/ring.wav").status_code == 404


def test_every_file_reads_as_the_markdown_our_composer_writes(test_app):
    from blob_store import attachment_markdown
    from models import Attachment

    make_room("lobby")
    client = client_for(test_app)
    image = upload(client, "lobby", PNG, "a (b).png", "image/png").json
    text = upload(client, "lobby", b"x" * 2048, "*notes*.txt", "text/plain").json
    assert (
        image["markdown"]
        == f"![a \\(b\\)\\.png](/attachments/{image['id']}/a%20%28b%29.png)"
    )
    # (an upload's name loses * on the way in; the label escapes _ & .)
    assert text["markdown"] == (
        f"[📎 \\_notes\\_\\.txt · 2 KB](/attachments/{text['id']}/_notes_.txt)"
    )
    # The link it writes opens the file.
    link = image["markdown"].split("](")[1].rstrip(")")
    assert client.get(link).data == PNG
    attachment = Attachment.query.filter_by(public_id=image["id"]).one()
    assert attachment_markdown(attachment, "a [label]") == (
        f"![a \\[label\\]](/attachments/{image['id']}/a%20%28b%29.png)"
    )


def test_base64_images_inside_messages_move_to_the_blob_store(test_app):
    import base64

    import app as app_module
    from models import Attachment, Message, db

    room = make_room("lobby")
    encoded = base64.b64encode(PNG).decode()
    old = Message(
        username="dall-e",
        room_id=room.id,
        content=f'<img src="data:image/png;base64,{encoded}" alt="a &amp; cat"><p>p</p>',
    )
    plain = Message(username="fox", room_id=room.id, content="no images here")
    db.session.add_all([old, plain])
    db.session.commit()
    assert app_module.backfill_blobs() == (1, 1)
    attachment = Attachment.query.one()
    assert attachment.room_id == room.id and attachment.mime_type == "image/png"
    content = db.session.get(Message, old.id).content
    assert (
        content == f"![a & cat](/attachments/{attachment.public_id}/image.png)<p>p</p>"
    )
    assert client_for(test_app).get(attachment.url).data == PNG
    assert app_module.backfill_blobs() == (0, 0)  # twice changes nothing


def image_client(monkeypatch, app_module, answer):
    """Our endpoint for image models, answered in-process; what it was asked."""
    asked = []

    def generate(**request):
        asked.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    fake = SimpleNamespace(images=SimpleNamespace(generate=generate))
    monkeypatch.setattr(app_module, "get_client_for_model", lambda model: fake)
    sent = []
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: sent.append(a))
    return asked, sent


def test_a_generated_image_is_kept_as_an_attachment_and_is_its_models_reply(
    test_app, monkeypatch
):
    import base64

    import app as app_module
    from models import Attachment, Message

    make_room("lobby")
    image = SimpleNamespace(
        b64_json=base64.b64encode(PNG).decode(), revised_prompt="A cat <b>"
    )
    asked, sent = image_client(
        monkeypatch, app_module, SimpleNamespace(data=[image], output_format="png")
    )
    app_module.generate_image("lobby", "a cat", "fox", "gpt-image-2")

    # A GPT image model always answers base64 & refuses response_format.
    assert asked == [
        {"model": "gpt-image-2", "prompt": "a cat", "n": 1, "size": "1024x1024"}
    ]
    attachment = Attachment.query.one()
    message = Message.query.one()
    assert message.username == "gpt-image-2"
    assert message.content == (
        f"![a cat](/attachments/{attachment.public_id}/image.png)\n\nA cat &lt;b&gt;"
    )
    assert "base64" not in message.content
    assert client_for(test_app).get(attachment.url).data == PNG
    posted = [a[1] for a in sent if a[0] == "chat_message"]
    assert posted[0]["from_model"] is True and posted[0]["username"] == "gpt-image-2"
    assert [a[0] for a in sent][0] == "delete_processing_message"


def test_an_image_request_follows_its_model_and_our_settings(monkeypatch):
    import app as app_module

    monkeypatch.delenv("OPENCOMPLETION_IMAGE_SIZE", raising=False)
    monkeypatch.delenv("OPENCOMPLETION_IMAGE_QUALITY", raising=False)
    # A DALL-E another server still offers answers a URL unless asked.
    assert app_module.image_request("dall-e-3", "a cat")["response_format"] == (
        "b64_json"
    )
    assert "quality" not in app_module.image_request("gpt-image-2", "a cat")
    monkeypatch.setenv("OPENCOMPLETION_IMAGE_SIZE", "1536x1024")
    monkeypatch.setenv("OPENCOMPLETION_IMAGE_QUALITY", "low")
    request = app_module.image_request("gpt-image-2", "a cat")
    assert (request["size"], request["quality"]) == ("1536x1024", "low")


@pytest.mark.parametrize(
    "model, draws",
    [
        ("gpt-image-2", True),
        ("gpt-image-1-mini", True),
        ("chatgpt-image-latest", True),
        ("dall-e-3", True),
        ("gpt-5", False),
        ("adamo1139/Hermes-3-Llama-3.1-8B-FP8-Dynamic", False),
        ("None", False),
        (None, False),
    ],
)
def test_image_models_are_told_from_chat_models_by_id(model, draws):
    import app as app_module

    assert app_module.is_image_model(model) is draws


def test_a_refused_image_says_which_model_and_why(test_app, monkeypatch):
    import app as app_module
    from models import Attachment, Message

    make_room("lobby")
    image_client(monkeypatch, app_module, RuntimeError("model <gone>"))
    app_module.generate_image("lobby", "a cat", "fox", "dall-e-3")

    assert Attachment.query.count() == 0
    assert Message.query.one().content == (
        "Error generating image with dall-e-3: model &lt;gone&gt;"
    )


def test_picking_an_image_model_draws_instead_of_chatting(test_app, monkeypatch):
    import app as app_module

    room = make_room("lobby")
    spawned = []
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda fn, *a, **k: spawned.append((fn, a))
    )
    monkeypatch.setattr(app_module, "emit", lambda *a, **k: None)
    monkeypatch.setitem(app_module.MODEL_CLIENT_MAP, "gpt-image-2", object())
    app_module.dispatch_message(room, "fox", "a cat", ["gpt-image-2"])
    assert spawned == [
        (app_module.generate_image, ("lobby", "a cat", "fox", "gpt-image-2"))
    ]


def test_uploads_are_limited_per_address(test_app):
    from routes import files

    make_room("lobby")
    bot = client_for(test_app, ip="198.51.100.9")
    for n in range(files.UPLOAD_THROTTLE.count):
        assert upload(bot, "lobby", f"{n}".encode(), f"{n}.txt").status_code == 201
    blocked = upload(bot, "lobby", b"one more", "more.txt")
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0


# --- storage: once per content, cleaned up with its room --------------------


def test_same_bytes_are_stored_once(test_app):
    from models import Attachment, Blob

    make_room("one")
    make_room("two")
    client = client_for(test_app)
    upload(client, "one", b"shared bytes", "a.txt")
    upload(client, "two", b"shared bytes", "b.txt")
    assert Attachment.query.count() == 2
    assert Blob.query.count() == 1


def test_deleting_a_room_drops_its_files_and_unshared_bytes(test_app):
    from models import Attachment, Blob

    owner = make_user("owner@example.test", "owner")
    make_room("doomed", owner=owner)
    make_room("keeper")
    client = client_for(test_app, owner)
    upload(client, "doomed", b"only here", "only.txt")
    upload(client, "doomed", b"in both", "both.txt")
    upload(client, "keeper", b"in both", "both.txt")
    from models import Room

    doomed = Room.query.filter_by(name="doomed").one()
    assert client.delete(f"/api/rooms/{doomed.id}/delete").status_code == 200
    assert Attachment.query.count() == 1
    assert [b.size for b in Blob.query.all()] == [len(b"in both")]


def test_a_fork_keeps_its_own_copies_of_files(test_app):
    from models import Attachment, Message, Room, db

    room = make_room("source")
    client = client_for(test_app)
    url = upload(client, "source", b"data", "data.csv").json["url"]
    db.session.add(
        Message(username="ada", content=f"see [data]({url})", room_id=room.id)
    )
    trail = f'[{{"tool": "run_code", "sources": [{{"url": "{url}"}}]}}]'
    answer = Message(username="hermes", content="ok", room_id=room.id)
    answer.tool_trail = trail
    db.session.add(answer)
    db.session.commit()
    reply = Message.query.filter_by(username="hermes").one()
    fork_name = client.post(f"/api/messages/{reply.id}/fork", json={}).json["room"][
        "name"
    ]
    fork = Room.query.filter_by(name=fork_name).one()
    copied = Message.query.filter_by(room_id=fork.id, username="ada").one().content
    copy = Attachment.query.filter_by(room_id=fork.id).one()
    assert copy.url in copied and url not in copied
    assert client.get(copy.url).data == b"data"
    # A reply's tool line links the fork's copy too (one copy for both).
    copied_trail = Message.query.filter_by(room_id=fork.id, username="hermes").one()
    assert copy.url in copied_trail.tool_trail and url not in copied_trail.tool_trail


# --- what a model reads ---------------------------------------------------


def test_text_files_are_inlined_and_images_ride_along(test_app):
    from blob_store import attachment_context

    room = make_room("lobby")
    client = client_for(test_app)
    text = upload(client, "lobby", b"print('hi')\n", "hello.py").json["url"]
    image = upload(client, "lobby", PNG, "dot.png", "image/png").json["url"]
    message = f"look [hello.py]({text}) ![dot]({image})"

    plain = attachment_context(message, room.id)
    assert "[File: hello.py]\nprint('hi')" in plain

    parts = attachment_context(message, room.id, include_images=True)
    assert parts[0]["type"] == "text" and "print('hi')" in parts[0]["text"]
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_a_message_never_pulls_in_another_rooms_file(test_app):
    from blob_store import attachment_context

    owner = make_user("owner@example.test", "owner")
    make_room("secret", owner=owner, private=True)
    leak = upload(client_for(test_app, owner), "secret", b"password=1", "s.txt").json
    public = make_room("public")
    content = f"what is in {leak['url']}"
    assert attachment_context(content, public.id) == content


def test_fetched_web_images_are_kept_as_blobs(test_app):
    import app as app_module
    from models import Attachment, Message

    room = make_room("vision")
    data_url = "data:image/png;base64," + __import__("base64").b64encode(PNG).decode()
    app_module._external_image_cache.clear()
    app_module.save_fetched_image_as_message(
        "https://example.test/a.png", data_url, room.id
    )
    saved = Attachment.query.filter_by(source_url="https://example.test/a.png").one()
    assert saved.room_id == room.id and saved.mime_type == "image/png"
    assert Message.query.count() == 0  # no base64 message any more
    app_module._external_image_cache.clear()
    assert (
        app_module.find_saved_base64_for_url("https://example.test/a.png", room.id)
        == data_url
    )


# --- Stop -----------------------------------------------------------------


def test_stop_ends_a_streaming_reply(test_app, monkeypatch):
    import app as app_module
    from models import Message

    make_room("stoppable")

    def endless():
        while True:
            delta = SimpleNamespace(
                reasoning_content=None, reasoning=None, content="la "
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=delta, finish_reason=None)]
            )

    sent = []

    def emit(event, data=None, **kwargs):
        sent.append(event)
        # Our Stop button, pressed once the reply is under way.
        if event == "message_chunk" and len(sent) > 5:
            app_module.stop_requests.add("stoppable")

    stream = endless()
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: stream))
    )
    monkeypatch.setattr(
        app_module, "get_openai_client_and_model", lambda n: (client, n)
    )
    monkeypatch.setattr(app_module.socketio, "emit", emit)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda s: None)
    monkeypatch.setattr(app_module, "title_untitled_room", lambda name: None)

    app_module.stoppable_reply(app_module.chat_gpt, "ada", "stoppable", model_name="m")

    reply = Message.query.filter_by(username="m").one().content
    assert reply.startswith("la ") and len(reply) < 200
    assert stream.gi_frame is None  # hung up: the model server stops too
    assert "stoppable" not in app_module.stop_requests
    assert "stoppable" not in app_module.streaming_replies
    assert sent.count("replies_streaming") == 2  # one up, one down


def test_stop_while_it_still_thinks_says_so_and_never_waits_on_a_title(
    test_app, monkeypatch
):
    """Stop pressed before any answer left a name over nothing; & a room's
    first reply kept Stop on screen while its title was being made."""
    import app as app_module
    from models import Message

    make_room("thinker")

    def thinking_forever():
        while True:
            delta = SimpleNamespace(
                reasoning_content="hmm ", reasoning=None, content=None
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=delta, finish_reason=None)]
            )

    sent = []

    def emit(event, data=None, **kwargs):
        sent.append((event, data))
        if event == "message_chunk" and len(sent) > 5:
            app_module.stop_requests.add("thinker")

    stream = thinking_forever()
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: stream))
    )
    monkeypatch.setattr(
        app_module, "get_openai_client_and_model", lambda n: (client, n)
    )
    monkeypatch.setattr(app_module.socketio, "emit", emit)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda s: None)
    titled, beside = [], []
    monkeypatch.setattr(app_module, "title_untitled_room", titled.append)
    monkeypatch.setattr(
        app_module.gevent, "spawn", lambda fn, *a, **k: beside.append((fn, a))
    )

    app_module.stoppable_reply(app_module.chat_gpt, "ada", "thinker", model_name="m")

    reply = Message.query.filter_by(username="m").one()
    assert reply.content.strip() == "_Stopped before it answered._"
    assert reply.thinking.startswith("hmm ")
    # Its last words on our page are that note, its thinking left open.
    notes = [d for e, d in sent if e == "message_chunk" and d.get("content")]
    assert notes[-1]["content"].strip() == "_Stopped before it answered._"
    assert notes[-1]["keep_thinking_open"] is True
    # Titling was handed off, never run inside the reply: by the time our
    # count dropped (Stop goes), no title had been asked for.
    assert titled == []
    assert (app_module.title_untitled_room, ("thinker",)) in beside
    assert "thinker" not in app_module.streaming_replies


def test_a_reply_stopped_mid_answer_keeps_its_words_and_gets_no_note(
    test_app, monkeypatch
):
    import app as app_module
    from models import Message

    make_room("halfway")

    def endless():
        while True:
            delta = SimpleNamespace(
                reasoning_content=None, reasoning=None, content="la "
            )
            yield SimpleNamespace(
                choices=[SimpleNamespace(delta=delta, finish_reason=None)]
            )

    count = []

    def emit(event, data=None, **kwargs):
        count.append(event)
        if event == "message_chunk" and len(count) > 5:
            app_module.stop_requests.add("halfway")

    stream = endless()
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: stream))
    )
    monkeypatch.setattr(
        app_module, "get_openai_client_and_model", lambda n: (client, n)
    )
    monkeypatch.setattr(app_module.socketio, "emit", emit)
    monkeypatch.setattr(app_module.socketio, "sleep", lambda s: None)
    monkeypatch.setattr(app_module, "title_untitled_room", lambda name: None)

    app_module.stoppable_reply(app_module.chat_gpt, "ada", "halfway", model_name="m")

    reply = Message.query.filter_by(username="m").one().content
    assert reply.startswith("la ") and "Stopped" not in reply


def test_stop_needs_access_to_the_room(test_app):
    import app as app_module

    owner = make_user("owner@example.test", "owner")
    make_room("secret", owner=owner, private=True)
    app_module.streaming_replies["secret"] = 1
    try:
        guest = app_module.socketio.test_client(
            app_module.app, flask_test_client=test_app.test_client()
        )
        guest.emit("stop_replies", {"room_name": "secret"})
        assert "secret" not in app_module.stop_requests
    finally:
        app_module.streaming_replies.pop("secret", None)
        app_module.stop_requests.discard("secret")


def stop_client(test_app):
    import app as app_module

    return app_module.socketio.test_client(
        app_module.app, flask_test_client=test_app.test_client()
    )


def acks(client):
    return [m["args"][0] for m in client.get_received() if m["name"] == "stop_received"]


def test_stop_answers_the_one_who_pressed_it(test_app):
    """Our page shows "Stopping…" from the click; the server says it got
    the stop, & how many replies are still to end, to that socket alone."""
    import app as app_module

    make_room("busy")
    app_module.streaming_replies["busy"] = 2
    try:
        presser, onlooker = stop_client(test_app), stop_client(test_app)
        presser.get_received(), onlooker.get_received()
        presser.emit("stop_replies", {"room_name": "busy"})
        assert acks(presser) == [{"count": 2}]
        assert acks(onlooker) == []
        assert "busy" in app_module.stop_requests
    finally:
        app_module.streaming_replies.pop("busy", None)
        app_module.stop_requests.discard("busy")


def test_stop_with_nothing_streaming_says_so(test_app):
    """A stop that lands after the last reply ended: nothing is marked to
    stop (a later reply would end at once), & the answer says 0 so our
    button stops waiting."""
    import app as app_module

    make_room("quiet")
    presser = stop_client(test_app)
    presser.get_received()
    presser.emit("stop_replies", {"room_name": "quiet"})
    assert acks(presser) == [{"count": 0}]
    assert "quiet" not in app_module.stop_requests


def test_stop_in_a_room_one_may_not_use_answers_nothing(test_app):
    import app as app_module

    owner = make_user("owner@example.test", "owner")
    make_room("secret", owner=owner, private=True)
    app_module.streaming_replies["secret"] = 1
    try:
        guest = stop_client(test_app)
        guest.get_received()
        guest.emit("stop_replies", {"room_name": "secret"})
        assert acks(guest) == []
    finally:
        app_module.streaming_replies.pop("secret", None)
        app_module.stop_requests.discard("secret")


# --- voice input ----------------------------------------------------------


def transcribe(client, data=b"RIFFaudio", name="speech.webm"):
    return client.post(
        "/speech/transcribe",
        data={"file": (io.BytesIO(data), name, "audio/webm")},
        content_type="multipart/form-data",
    )


def test_voice_is_transcribed_by_our_speech_service(test_app, monkeypatch):
    from routes import speech

    calls = []

    def post(url, files, data, headers, timeout):
        calls.append((url, data["model"]))
        return SimpleNamespace(ok=True, json=lambda: {"text": "  hello muppets "})

    monkeypatch.setenv("SPEECH_ENDPOINT_1", "http://stt.example.test/v1")
    monkeypatch.setattr(speech.requests, "post", post)
    monkeypatch.setattr(speech, "_models_cache", {})
    listed = {"data": [{"id": "tts-1-f5"}, {"id": "stt-1-parakeet"}]}
    monkeypatch.setattr(
        speech.requests,
        "get",
        lambda url, headers, timeout: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: listed
        ),
    )
    response = transcribe(client_for(test_app))
    assert response.json == {"text": "hello muppets"}
    # The model our speech endpoint lists, not a name it may not know.
    assert calls == [
        ("http://stt.example.test/v1/audio/transcriptions", "stt-1-parakeet")
    ]
    # SPEECH_STT_MODEL still wins; with nothing listed, whisper-1.
    monkeypatch.setenv("SPEECH_STT_MODEL", "my-whisper")
    assert speech.stt_model() == ("my-whisper", "SPEECH_STT_MODEL")
    monkeypatch.delenv("SPEECH_STT_MODEL")
    listed["data"] = [{"id": "tts-1-f5"}]
    monkeypatch.setattr(speech, "_models_cache", {})
    assert speech.stt_model()[0] == "whisper-1"


def test_startup_names_tools_settings_and_site_never_secrets(test_app, monkeypatch):
    import app as app_module

    monkeypatch.setenv("UNSANDBOX_PUBLIC_KEY", "unsb-pk-secret")
    monkeypatch.setenv("UNSANDBOX_SECRET_KEY", "unsb-sk-secret")
    monkeypatch.setenv("OPENCOMPLETION_SERVER_EGRESS_USERS", "fox@unturf.com,a@b.c")
    monkeypatch.setitem(
        app_module.app.config,
        "SQLALCHEMY_DATABASE_URI",
        "postgresql://oc:hunter2@db.example/oc",
    )
    text = "\n".join(app_module.startup_summary())
    assert "run_code (everyone)" in text and "sandbox (" in text
    assert "delegate" in text and "max_tokens 24576" in text
    assert "thinking budget 16384" in text
    for secret in ("unsb-pk-secret", "unsb-sk-secret", "hunter2", "fox@unturf.com"):
        assert secret not in text
    assert "postgresql://oc:***@db.example/oc" in text


def test_voice_input_says_when_no_service_transcribes(test_app, monkeypatch):
    from routes import speech

    monkeypatch.setenv("SPEECH_ENDPOINT_1", "http://stt.example.test/v1")
    monkeypatch.setattr(
        speech.requests,
        "post",
        lambda *a, **k: SimpleNamespace(ok=False, status_code=404),
    )
    response = transcribe(client_for(test_app))
    assert response.status_code == 502 and "unavailable" in response.json["error"]
    assert transcribe(client_for(test_app), data=b"").status_code == 400


def test_a_model_reads_the_files_in_its_chat(test_app, monkeypatch):
    import app as app_module
    from models import Message, db

    room = make_room("reading")
    url = upload(client_for(test_app), "reading", b"Elmo,red\n", "muppets.csv").json[
        "url"
    ]
    db.session.add(
        Message(username="ada", content=f"colours? [csv]({url})", room_id=room.id)
    )
    db.session.commit()
    sent = {}

    def create(**kwargs):
        sent.update(kwargs)
        return iter(())

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(
        app_module, "get_openai_client_and_model", lambda n: (client, n)
    )
    monkeypatch.setattr(app_module.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(app_module, "title_untitled_room", lambda name: None)
    app_module.chat_gpt("ada", "reading", model_name="m")
    question = sent["messages"][-1]["content"]
    assert "[File: muppets.csv]\nElmo,red" in question
