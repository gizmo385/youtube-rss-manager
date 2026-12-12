"""Settings page's Audiobookshelf parts: the library picker, which feeds show
as already added, and the message when the token isn't an admin. In-memory
SQLite, Audiobookshelf's answers stood in for."""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from youtube_subs_opml.web.db import Base, get_db, make_session_factory
from youtube_subs_opml.web.deps import get_current_user
from youtube_subs_opml.web.models import AudiobookshelfAccount, Category, OpmlToken, User
from youtube_subs_opml.web.routes import settings
from youtube_subs_opml.web.services.audiobookshelf import AudiobookshelfError, Library
from youtube_subs_opml.web.services.crypto import encrypt_token

USER_ID = 1
TOKEN = "tok123"


@pytest.fixture(autouse=True)
def _local_settings(monkeypatch):
    from youtube_subs_opml.web import config

    monkeypatch.setenv("LOCAL_MODE", "1")
    config.get_settings.cache_clear()
    yield
    config.get_settings.cache_clear()


@pytest.fixture
def app_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    TestingSession = make_session_factory(engine)
    with TestingSession() as seed:
        seed.add(User(id=USER_ID, oidc_sub="s1", email="e1"))
        seed.commit()
        seed.add(OpmlToken(user_id=USER_ID, token=TOKEN))
        seed.add(Category(user_id=USER_ID, name="Science", slug="science"))
        seed.add(
            AudiobookshelfAccount(
                user_id=USER_ID, base_url="https://abs", token_encrypted=encrypt_token("t"), library_id="lib_b"
            )
        )
        seed.commit()

    def override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    def override_user(db: Session = Depends(get_db)):
        return db.get(User, USER_ID)

    app = FastAPI()
    app.include_router(settings.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    return TestClient(app), TestingSession


def test_added_feeds_show_as_in_audiobookshelf_and_the_library_is_picked(app_db, monkeypatch):
    client, _ = app_db
    from youtube_subs_opml.web.services.audiobookshelf_sync import feed_url

    monkeypatch.setattr(
        settings,
        "_audiobookshelf_state",
        lambda account: ([Library("lib_a", "Shared"), Library("lib_b", "Chris")], {feed_url(TOKEN, None)}),
    )
    html = client.get("/settings").text
    assert '<option value="lib_b" selected>Chris</option>' in html
    assert html.count("In Audiobookshelf") == 1  # all channels; Science still has its button
    assert html.count("Add to Audiobookshelf</button>") == 1


def test_saving_picks_the_library(app_db, monkeypatch):
    client, Session_ = app_db
    monkeypatch.setattr(settings, "_audiobookshelf_state", lambda account: (None, None))
    client.post("/settings/audiobookshelf", data={"base_url": "https://abs", "library_id": "lib_a"})
    with Session_() as db:
        assert db.get(AudiobookshelfAccount, 1).library_id == "lib_a"


def test_a_non_admin_token_says_so(app_db, monkeypatch):
    client, _ = app_db

    def refuse(*args, **kwargs):
        raise AudiobookshelfError("POST /api/podcasts failed", 403)

    monkeypatch.setattr(settings, "add_feed", refuse)
    resp = client.post("/settings/audiobookshelf/add-feed", data={}, follow_redirects=False)
    assert resp.headers["location"] == "/settings?audiobookshelf_add=not_admin"


def test_adding_a_feed_leaves_the_event_loop_free(app_db, monkeypatch):
    """Audiobookshelf fetches the feed back from this app before it answers, so
    the add must run off the event loop or that fetch can't be served."""
    import asyncio

    client, _ = app_db
    seen = {}

    def add(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return "added"

    monkeypatch.setattr(settings, "add_feed", add)
    resp = client.post("/settings/audiobookshelf/add-feed", data={}, follow_redirects=False)
    assert resp.headers["location"] == "/settings?audiobookshelf_add=added"
    assert seen == {"on_loop": False}
