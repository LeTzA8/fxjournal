from datetime import date, datetime, timedelta

from ai_service import AIRequestError, build_journal_chat_messages
from helpers.journal_context import MAX_DAY_SCOPE_TRADES, build_journal_payload
from helpers.trade_interpretation import apply_interpretation
from helpers.utils import utcnow_naive
import routes.admin_journal as admin_journal_routes
from models import JournalMessage, JournalSession, Trade, TradeAccount, User, db


def _create_user(username, email, *, is_admin=False):
    user = User(
        username=username,
        email=email,
        password="hashed-password",
        email_verified=True,
        signup_status="approved",
        is_admin=is_admin,
    )
    db.session.add(user)
    db.session.flush()
    return user


def _login_as(client, user):
    with client.session_transaction() as session_state:
        session_state["user_id"] = user.id
        session_state["username"] = user.username


def _create_account(user, *, is_default=True):
    account = TradeAccount(
        user_id=user.id,
        name=f"{user.username} Main",
        is_default=is_default,
    )
    db.session.add(account)
    db.session.flush()
    return account


def _create_trade(user, account, *, symbol="EURUSD", pnl=25.0, opened_at=None, closed_at=None):
    opened = opened_at or datetime(2026, 5, 8, 9, 0)
    closed = closed_at or opened + timedelta(minutes=45)
    trade = Trade(
        user_id=user.id,
        trade_account_id=account.id,
        symbol=symbol,
        side="BUY",
        entry_price=1.1,
        exit_price=1.105,
        lot_size=0.1,
        pnl=pnl,
        opened_at=opened,
        closed_at=closed,
    )
    db.session.add(trade)
    db.session.flush()
    return trade


def test_admin_journal_routes_return_404_for_non_admin(app_ctx, client):
    user = _create_user("journal-plain", "journal-plain@example.com")
    db.session.commit()
    _login_as(client, user)

    assert client.get("/admin/journal").status_code == 404
    assert client.post("/admin/journal/sessions", data={"scope_type": "freeform"}).status_code == 404
    assert client.post("/admin/journal/sessions/1/chat", json={"message": "hi"}).status_code == 404


def test_admin_can_create_trade_day_and_freeform_sessions(app_ctx, client):
    admin = _create_user("journal-admin-scope", "journal-admin-scope@example.com", is_admin=True)
    account = _create_account(admin)
    recent_day = (utcnow_naive() - timedelta(days=2)).date()
    trade_closed_1 = datetime(recent_day.year, recent_day.month, recent_day.day, 10, 0)
    trade_closed_2 = datetime(recent_day.year, recent_day.month, recent_day.day, 11, 0)
    trade = _create_trade(admin, account, symbol="GBPJPY", closed_at=trade_closed_1)
    _create_trade(admin, account, symbol="EURUSD", closed_at=trade_closed_2)
    db.session.commit()
    _login_as(client, admin)

    response = client.get("/admin/journal")
    assert response.status_code == 200
    assert b"Journal - admin research" in response.data
    assert b"GBPJPY" in response.data

    trade_response = client.post(
        "/admin/journal/sessions",
        data={"scope_type": "trade", "scope_trade_pubkey": trade.pubkey},
        follow_redirects=True,
    )
    assert trade_response.status_code == 200
    assert b"T1 GBPJPY" in trade_response.data

    day_response = client.post(
        "/admin/journal/sessions",
        data={"scope_type": "day", "scope_date": recent_day.isoformat()},
        follow_redirects=True,
    )
    assert day_response.status_code == 200
    assert b"T1 GBPJPY" in day_response.data
    assert b"T2 EURUSD" in day_response.data

    freeform_response = client.post(
        "/admin/journal/sessions",
        data={"scope_type": "freeform"},
        follow_redirects=True,
    )
    assert freeform_response.status_code == 200
    assert b"freeform scope with 2 trade refs" in freeform_response.data


def test_journal_chat_persists_messages_and_feedback(app_ctx, client, monkeypatch):
    admin = _create_user("journal-admin-chat", "journal-admin-chat@example.com", is_admin=True)
    account = _create_account(admin)
    trade = _create_trade(admin, account, symbol="EURUSD")
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_TRADE,
        scope_trade_pubkey=trade.pubkey,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session)
    db.session.commit()
    _login_as(client, admin)

    def fake_generate(session_row, payload, user_message, chat_history=None, **kwargs):
        assert session_row.id == journal_session.id
        assert payload["trades"][0]["ref"] == "T1"
        assert user_message == "What did I do wrong?"
        assert chat_history == []
        return "You rushed the EURUSD entry [T1]. What were you feeling before entry?", {"id": "resp_123"}, "test-model"

    monkeypatch.setattr(admin_journal_routes, "generate_journal_chat_reply", fake_generate)

    response = client.post(
        f"/admin/journal/sessions/{journal_session.id}/chat",
        json={"message": "What did I do wrong?"},
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["message_id"]
    assert any(segment["type"] == "citation" for segment in payload["segments"])

    messages = (
        JournalMessage.query.filter_by(session_id=journal_session.id)
        .order_by(JournalMessage.id.asc())
        .all()
    )
    assert [message.role for message in messages] == ["user", "assistant"]
    assert messages[1].model_used == "test-model"
    assert messages[1].prompt_version == "journal_v1"

    feedback_response = client.post(
        f"/admin/journal/messages/{messages[1].id}/feedback",
        json={"feedback": "generic", "feedback_note": "Too broad"},
    )
    assert feedback_response.status_code == 200
    assert db.session.get(JournalMessage, messages[1].id).feedback == "generic"


def test_trade_scoped_journal_payload_uses_only_selected_trade(app_ctx):
    admin = _create_user("journal-admin-single-trade", "journal-admin-single-trade@example.com", is_admin=True)
    account = _create_account(admin)
    older_btc = _create_trade(
        admin,
        account,
        symbol="BTCUSD",
        closed_at=datetime(2026, 4, 24, 10, 0),
    )
    selected_btc = _create_trade(
        admin,
        account,
        symbol="BTCUSD",
        closed_at=datetime(2026, 5, 14, 10, 0),
    )
    db.session.commit()
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_TRADE,
        scope_trade_pubkey=selected_btc.pubkey,
        started_at=datetime(2026, 5, 15, 9, 0),
    )

    payload = build_journal_payload(admin, journal_session)

    assert payload["summary"]["trade_count"] == 1
    assert [trade["trade_pubkey"] for trade in payload["trades"]] == [selected_btc.pubkey]
    assert older_btc.pubkey not in [trade["trade_pubkey"] for trade in payload["trades"]]


def test_journal_tags_save_and_reload(app_ctx, client):
    admin = _create_user("journal-admin-tags", "journal-admin-tags@example.com", is_admin=True)
    account = _create_account(admin)
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session)
    db.session.commit()
    _login_as(client, admin)

    response = client.post(
        f"/admin/journal/sessions/{journal_session.id}/tags",
        json={
            "title": "revenge on EURUSD",
            "tags": "emotion:tilted, theme:revenge",
            "notes": "Needed screenshots.",
        },
    )
    assert response.status_code == 200

    reloaded = db.session.get(JournalSession, journal_session.id)
    assert reloaded.title == "revenge on EURUSD"
    assert "theme:revenge" in reloaded.tags_json
    assert reloaded.notes == "Needed screenshots."

    page = client.get(f"/admin/journal/sessions/{journal_session.id}")
    assert b"revenge on EURUSD" in page.data
    assert b"theme:revenge" in page.data


def test_journal_prompt_loader_is_used(monkeypatch):
    session_row = JournalSession(
        id=99,
        user_id=1,
        trade_account_id=10,
        scope_type=JournalSession.SCOPE_TRADE,
        scope_trade_pubkey="abc",
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    payload = {
        "scope_type": "trade",
        "session_id": 99,
        "trade_account_id": 10,
        "trades": [
            {
                "ref": "T1",
                "trade_pubkey": "abc",
                "symbol": "EURUSD",
                "closed_at": "2026-05-09T10:00:00",
            }
        ],
    }

    monkeypatch.setattr("ai_service.load_journal_chat_prompt_text", lambda: "scope refusal interview marker")
    messages = build_journal_chat_messages(session_row, payload, "Explain this")

    assert messages[0]["content"][0]["text"] == "scope refusal interview marker"
    assert "TRADE_LINK_REFS_AVAILABLE_FOR_OUTPUT" in messages[1]["content"][0]["text"]
    assert "T1: EURUSD closed 2026-05-09" in messages[1]["content"][0]["text"]


def test_journal_end_session_sets_ended_at(app_ctx, client):
    admin = _create_user("journal-admin-end", "journal-admin-end@example.com", is_admin=True)
    account = _create_account(admin)
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session)
    db.session.commit()
    _login_as(client, admin)

    response = client.post(f"/admin/journal/sessions/{journal_session.id}/end")
    assert response.status_code == 302
    assert db.session.get(JournalSession, journal_session.id).ended_at is not None


def test_admin_can_purge_own_journal_session_and_messages(app_ctx, client):
    admin = _create_user("journal-admin-purge", "journal-admin-purge@example.com", is_admin=True)
    account = _create_account(admin)
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session)
    db.session.flush()
    message = JournalMessage(
        session_id=journal_session.id,
        user_id=admin.id,
        role=JournalMessage.ROLE_USER,
        content="purge this",
    )
    db.session.add(message)
    db.session.commit()
    session_id = journal_session.id
    message_id = message.id
    _login_as(client, admin)

    page = client.get("/admin/journal")
    assert page.status_code == 200
    assert f"/admin/journal/sessions/{session_id}/purge".encode() in page.data
    response = client.post(f"/admin/journal/sessions/{session_id}/purge")

    assert response.status_code == 302
    assert db.session.get(JournalSession, session_id) is None
    assert db.session.get(JournalMessage, message_id) is None


def test_day_scope_payload_caps_chronologically_with_truncation_note(app_ctx):
    admin = _create_user("journal-day-cap", "journal-day-cap@example.com", is_admin=True)
    account = _create_account(admin)
    day = date(2026, 5, 8)
    base = datetime(2026, 5, 8, 8, 0)
    total = MAX_DAY_SCOPE_TRADES + 5
    for i in range(total):
        _create_trade(
            admin,
            account,
            symbol="EURUSD",
            pnl=1.0,
            opened_at=base + timedelta(minutes=i),
            closed_at=base + timedelta(minutes=i, seconds=30),
        )
    db.session.commit()

    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_DAY,
        scope_date=day,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    payload = build_journal_payload(admin, journal_session)

    assert len(payload["trades"]) == MAX_DAY_SCOPE_TRADES
    assert payload["trades"][0]["ref"] == "T1"
    assert payload["trades"][-1]["ref"] == f"T{MAX_DAY_SCOPE_TRADES}"
    assert payload["summary"]["day_closed_trade_total"] == total
    assert payload["summary"]["day_trades_in_payload"] == MAX_DAY_SCOPE_TRADES
    assert payload["summary"]["trade_count"] == MAX_DAY_SCOPE_TRADES
    assert f"showing {MAX_DAY_SCOPE_TRADES} of {total}" in payload["summary"]["day_scope_truncation"]


def test_week_scope_payload_uses_active_account_new_york_market_week(app_ctx):
    admin = _create_user("journal-week-scope", "journal-week-scope@example.com", is_admin=True)
    account = _create_account(admin)
    other_account = _create_account(admin, is_default=False)
    before_week = _create_trade(
        admin,
        account,
        symbol="EURUSD",
        closed_at=datetime(2026, 5, 4, 3, 30),
    )
    in_week = _create_trade(
        admin,
        account,
        symbol="BTCUSD",
        closed_at=datetime(2026, 5, 4, 4, 30),
    )
    later_in_week = _create_trade(
        admin,
        account,
        symbol="XAUUSD",
        closed_at=datetime(2026, 5, 8, 15, 0),
    )
    other_account_trade = _create_trade(
        admin,
        other_account,
        symbol="GBPJPY",
        closed_at=datetime(2026, 5, 8, 15, 0),
    )
    after_week = _create_trade(
        admin,
        account,
        symbol="US30",
        closed_at=datetime(2026, 5, 11, 4, 1),
    )
    db.session.commit()

    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_WEEK,
        scope_date=date(2026, 5, 4),
        started_at=datetime(2026, 5, 12, 9, 0),
    )
    payload = build_journal_payload(admin, journal_session)

    trade_pubkeys = [trade["trade_pubkey"] for trade in payload["trades"]]
    assert trade_pubkeys == [in_week.pubkey, later_in_week.pubkey]
    assert before_week.pubkey not in trade_pubkeys
    assert other_account_trade.pubkey not in trade_pubkeys
    assert after_week.pubkey not in trade_pubkeys
    assert payload["summary"]["market_week_start"] == "2026-05-04"
    assert payload["summary"]["trade_count"] == 2


def test_trade_scope_payload_expands_confirmed_bundle_to_one_trade_idea(app_ctx):
    admin = _create_user("journal-bundle-scope", "journal-bundle-scope@example.com", is_admin=True)
    account = _create_account(admin)
    first_leg = _create_trade(
        admin,
        account,
        pnl=100.0,
        opened_at=datetime(2026, 5, 8, 9, 0),
        closed_at=datetime(2026, 5, 8, 9, 20),
    )
    second_leg = _create_trade(
        admin,
        account,
        pnl=-30.0,
        opened_at=datetime(2026, 5, 8, 9, 5),
        closed_at=datetime(2026, 5, 8, 9, 30),
    )
    first_leg.commission = 2.0
    second_leg.commission = 3.0
    apply_interpretation(
        first_leg,
        bundle_pubkey="journal-bundle",
        source="test",
        user_id=admin.id,
    )
    apply_interpretation(
        second_leg,
        bundle_pubkey="journal-bundle",
        source="test",
        user_id=admin.id,
    )
    db.session.commit()

    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_TRADE,
        scope_trade_pubkey=second_leg.pubkey,
        started_at=datetime(2026, 5, 9, 9, 0),
    )

    payload = build_journal_payload(admin, journal_session)

    assert payload["summary"]["focal_ref"] == "B1"
    assert payload["summary"]["trade_count"] == 1
    assert len(payload["trades"]) == 1
    trade = payload["trades"][0]
    assert trade["ref"] == "B1"
    assert trade["trade_pubkey"] is None
    assert trade["bundle_pubkey"] == "journal-bundle"
    assert set(trade["bundle_member_pubkeys"]) == {first_leg.pubkey, second_leg.pubkey}
    assert trade["is_bundle"] is True
    assert trade["bundle_trade_count"] == 2
    assert trade["pnl"] == 65.0


def test_day_scope_payload_summarizes_confirmed_bundle_once(app_ctx):
    admin = _create_user("journal-day-bundle", "journal-day-bundle@example.com", is_admin=True)
    account = _create_account(admin)
    first_leg = _create_trade(
        admin,
        account,
        pnl=80.0,
        opened_at=datetime(2026, 5, 7, 23, 40),
        closed_at=datetime(2026, 5, 7, 23, 55),
    )
    second_leg = _create_trade(
        admin,
        account,
        pnl=20.0,
        opened_at=datetime(2026, 5, 8, 0, 5),
        closed_at=datetime(2026, 5, 8, 0, 20),
    )
    apply_interpretation(
        first_leg,
        bundle_pubkey="journal-day-bundle",
        source="test",
        user_id=admin.id,
    )
    apply_interpretation(
        second_leg,
        bundle_pubkey="journal-day-bundle",
        source="test",
        user_id=admin.id,
    )
    db.session.commit()
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_DAY,
        scope_date=date(2026, 5, 8),
        started_at=datetime(2026, 5, 9, 9, 0),
    )

    payload = build_journal_payload(admin, journal_session)

    assert payload["summary"]["trade_count"] == 1
    assert payload["summary"]["net_pnl"] == 100.0
    assert payload["trades"][0]["ref"] == "B1"
    assert payload["trades"][0]["is_bundle"] is True
    assert payload["trades"][0]["bundle_trade_count"] == 2
    assert set(payload["trades"][0]["bundle_member_pubkeys"]) == {first_leg.pubkey, second_leg.pubkey}


def test_day_scope_payload_excludes_bundle_with_open_member(app_ctx):
    admin = _create_user("journal-open-bundle", "journal-open-bundle@example.com", is_admin=True)
    account = _create_account(admin)
    closed_leg = _create_trade(
        admin,
        account,
        pnl=80.0,
        opened_at=datetime(2026, 5, 8, 9, 0),
        closed_at=datetime(2026, 5, 8, 9, 20),
    )
    open_leg = Trade(
        user_id=admin.id,
        trade_account_id=account.id,
        symbol="EURUSD",
        side="BUY",
        entry_price=1.101,
        lot_size=0.1,
        pnl=20.0,
        opened_at=datetime(2026, 5, 8, 9, 5),
        closed_at=None,
    )
    db.session.add(open_leg)
    db.session.flush()
    apply_interpretation(
        closed_leg,
        bundle_pubkey="journal-open-bundle",
        source="test",
        user_id=admin.id,
    )
    apply_interpretation(
        open_leg,
        bundle_pubkey="journal-open-bundle",
        source="test",
        user_id=admin.id,
    )
    db.session.commit()
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_DAY,
        scope_date=date(2026, 5, 8),
        started_at=datetime(2026, 5, 9, 9, 0),
    )

    payload = build_journal_payload(admin, journal_session)

    assert payload["summary"]["trade_count"] == 0
    assert payload["summary"]["net_pnl"] == 0.0
    assert payload["trades"] == []


def test_admin_a_cannot_access_admin_b_journal_session(app_ctx, client):
    admin_a = _create_user("journal-a-view", "journal-a-view@example.com", is_admin=True)
    admin_b = _create_user("journal-b-view", "journal-b-view@example.com", is_admin=True)
    account_b = _create_account(admin_b)
    journal_session_b = JournalSession(
        user_id=admin_b.id,
        trade_account_id=account_b.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session_b)
    db.session.commit()
    _login_as(client, admin_a)

    assert client.get(f"/admin/journal/sessions/{journal_session_b.id}").status_code == 404


def test_admin_a_cannot_post_chat_to_admin_b_session(app_ctx, client):
    admin_a = _create_user("journal-a-chat", "journal-a-chat@example.com", is_admin=True)
    admin_b = _create_user("journal-b-chat", "journal-b-chat@example.com", is_admin=True)
    account_b = _create_account(admin_b)
    journal_session_b = JournalSession(
        user_id=admin_b.id,
        trade_account_id=account_b.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session_b)
    db.session.commit()
    _login_as(client, admin_a)

    assert (
        client.post(
            f"/admin/journal/sessions/{journal_session_b.id}/chat",
            json={"message": "hello"},
        ).status_code
        == 404
    )


def test_admin_a_cannot_feedback_admin_b_message(app_ctx, client):
    admin_a = _create_user("journal-a-fb", "journal-a-fb@example.com", is_admin=True)
    admin_b = _create_user("journal-b-fb", "journal-b-fb@example.com", is_admin=True)
    account_b = _create_account(admin_b)
    journal_session_b = JournalSession(
        user_id=admin_b.id,
        trade_account_id=account_b.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session_b)
    db.session.flush()
    message_b = JournalMessage(
        session_id=journal_session_b.id,
        user_id=admin_b.id,
        role=JournalMessage.ROLE_ASSISTANT,
        content="B reply",
    )
    db.session.add(message_b)
    db.session.commit()
    _login_as(client, admin_a)

    assert (
        client.post(
            f"/admin/journal/messages/{message_b.id}/feedback",
            json={"feedback": "useful"},
        ).status_code
        == 404
    )


def test_admin_a_cannot_update_admin_b_session_tags_or_end(app_ctx, client):
    admin_a = _create_user("journal-a-tags", "journal-a-tags@example.com", is_admin=True)
    admin_b = _create_user("journal-b-tags", "journal-b-tags@example.com", is_admin=True)
    account_b = _create_account(admin_b)
    journal_session_b = JournalSession(
        user_id=admin_b.id,
        trade_account_id=account_b.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session_b)
    db.session.commit()
    _login_as(client, admin_a)

    assert (
        client.post(
            f"/admin/journal/sessions/{journal_session_b.id}/tags",
            json={"title": "hijack", "tags": "theme:bad"},
        ).status_code
        == 404
    )
    assert client.post(f"/admin/journal/sessions/{journal_session_b.id}/end").status_code == 404
    assert client.post(f"/admin/journal/sessions/{journal_session_b.id}/purge").status_code == 404
    reloaded = db.session.get(JournalSession, journal_session_b.id)
    assert reloaded.title is None
    assert reloaded.ended_at is None


def test_journal_chat_ai_failure_returns_clean_json(app_ctx, client, monkeypatch):
    admin = _create_user("journal-admin-ai-fail", "journal-admin-ai-fail@example.com", is_admin=True)
    account = _create_account(admin)
    journal_session = JournalSession(
        user_id=admin.id,
        trade_account_id=account.id,
        scope_type=JournalSession.SCOPE_FREEFORM,
        started_at=datetime(2026, 5, 9, 9, 0),
    )
    db.session.add(journal_session)
    db.session.commit()
    _login_as(client, admin)

    def fake_generate(*_args, **_kwargs):
        raise AIRequestError("upstream unavailable")

    monkeypatch.setattr(admin_journal_routes, "generate_journal_chat_reply", fake_generate)

    response = client.post(
        f"/admin/journal/sessions/{journal_session.id}/chat",
        json={"message": "Start reflection"},
        headers={"X-Requested-With": "XMLHttpRequest"},
    )

    assert response.status_code == 502
    payload = response.get_json()
    assert payload["error"] == "Could not answer that right now. Please try again shortly."
    assert JournalMessage.query.filter_by(session_id=journal_session.id).count() == 0


def test_admin_a_cannot_create_trade_session_with_admin_b_trade_pubkey(app_ctx, client):
    admin_a = _create_user("journal-a-pub", "journal-a-pub@example.com", is_admin=True)
    admin_b = _create_user("journal-b-pub", "journal-b-pub@example.com", is_admin=True)
    account_b = _create_account(admin_b)
    trade_b = _create_trade(admin_b, account_b, symbol="XAUUSD")
    db.session.commit()
    _login_as(client, admin_a)

    assert (
        client.post(
            "/admin/journal/sessions",
            data={"scope_type": "trade", "scope_trade_pubkey": trade_b.pubkey},
        ).status_code
        == 404
    )


def test_non_admin_cannot_hit_journal_endpoints_with_guessed_ids(app_ctx, client):
    plain = _create_user("journal-plain-guess", "journal-plain-guess@example.com", is_admin=False)
    db.session.commit()
    _login_as(client, plain)
    sid = 9_999_991
    mid = 9_999_992

    assert client.get("/admin/journal").status_code == 404
    assert client.get(f"/admin/journal/sessions/{sid}").status_code == 404
    assert client.post("/admin/journal/sessions", data={"scope_type": "freeform"}).status_code == 404
    assert (
        client.post(f"/admin/journal/sessions/{sid}/chat", json={"message": "x"}).status_code == 404
    )
    assert (
        client.post(f"/admin/journal/sessions/{sid}/tags", json={"title": "x"}).status_code == 404
    )
    assert client.post(f"/admin/journal/messages/{mid}/feedback", json={"feedback": "useful"}).status_code == 404
    assert client.post(f"/admin/journal/sessions/{sid}/end").status_code == 404
    assert client.post(f"/admin/journal/sessions/{sid}/purge").status_code == 404
