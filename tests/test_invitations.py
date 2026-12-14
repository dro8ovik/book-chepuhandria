from bot.invitations import Invitations
from test_registration import register, store  # noqa: F401


def test_invite_one_time_and_requires_owner_approval(store):
    child = register(store, store.parent(10)["id"], mode="separate")
    invites = Invitations(store, lambda: 100)
    assert invites.issue(99, child) is None
    token = invites.issue(10, child)
    assert token not in repr(tuple(store.one("SELECT * FROM invitations")))
    assert invites.claim(token, 10) is None
    request = invites.claim(token, 20)["request_id"]
    assert invites.claim(token, 21) is None
    assert store.one("SELECT * FROM chat_bindings") is None
    assert invites.decide(99, request, True) is None
    assert invites.decide(10, request, True) == 20
    assert store.one("SELECT telegram_id FROM chat_bindings")[0] == 20
    assert invites.claim(token, 21) is None
    assert invites.set_mode(10, child, "separate")
    assert store.one("SELECT * FROM chat_bindings") is None


def test_expired_and_rejected_claim(store):
    child = register(store, store.parent(10)["id"], mode="separate")
    now = [100]
    invites = Invitations(store, lambda: now[0])
    expired = invites.issue(10, child)
    now[0] += 86400
    assert invites.claim(expired, 20) is None
    token = invites.issue(10, child)
    request = invites.claim(token, 99)["request_id"]
    assert invites.decide(10, request, False) == 99
    assert invites.claim(token, 20) is None
    token = invites.issue(10, child)
    request = invites.claim(token, 20)["request_id"]
    now[0] += 86400
    assert invites.decide(10, request, True) is None
    assert store.one("SELECT * FROM chat_bindings") is None


def test_two_sqlite_connections_cannot_accept_same_invitation(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from bot.storage import Store

    child = register(store, store.parent(10)["id"], mode="separate")
    token = Invitations(store, lambda: 100).issue(10, child)
    path = store.one("PRAGMA database_list")["file"]
    barrier = Barrier(2)

    def claim(account):
        connection = Store(path)
        try:
            barrier.wait(timeout=5)
            return Invitations(connection, lambda: 100).claim(token, account)
        finally:
            connection.db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(row is not None for row in pool.map(claim, [20, 21])) == 1
