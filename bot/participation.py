import secrets
import time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest


DELETE_TTL_MINUTES = 10


class Participation:
    def __init__(self, store, bot, clock=time.time):
        self.store = store
        self.bot = bot
        self.clock = clock

    def set_pause(self, child_id, pause):
        target, source = ("paused", "active") if pause else ("active", "paused")
        return bool(self.store.write(
            "UPDATE children SET status=? WHERE id=? AND status=?", target, child_id, source,
        ))

    def request_delete(self, child_id, actor_id, *, staff=False):
        token = secrets.token_hex(16)
        channel = "staff" if staff else "parent"
        with self.store.transaction() as db:
            if not staff and not self.store.owner(actor_id, child_id):
                return None
            db.execute(
                """INSERT INTO delete_requests VALUES (?,?,?,?,?)
                   ON CONFLICT(child_id,actor_id,channel) DO UPDATE
                   SET token=excluded.token, expires_at=excluded.expires_at""",
                (child_id, actor_id, channel, token, int(self.clock()) + DELETE_TTL_MINUTES * 60),
            )
        return token

    def cancel_delete(self, actor_id, token):
        with self.store.transaction() as db:
            row = db.execute(
                """DELETE FROM delete_requests WHERE actor_id=? AND channel='parent'
                   AND token=? RETURNING child_id""", (actor_id, token),
            ).fetchone()
        return row["child_id"] if row else None

    async def confirm_delete(self, actor_id, *, token=None, staff_child=None):
        # Consume consent and block routing in the same transaction.
        with self.store.transaction() as db:
            now = int(self.clock())
            if staff_child is None:
                request = db.execute(
                    """SELECT child_id FROM delete_requests WHERE actor_id=? AND channel='parent'
                       AND token=? AND expires_at>?""", (actor_id, token, now),
                ).fetchone()
                if not request or not self.store.owner(actor_id, request["child_id"]):
                    return None
            else:
                request = db.execute(
                    """SELECT child_id FROM delete_requests WHERE actor_id=? AND channel='staff'
                       AND child_id=? AND expires_at>?""", (actor_id, staff_child, now),
                ).fetchone()
                if not request:
                    return None
            child_id = request["child_id"]
            db.execute("DELETE FROM delete_requests WHERE child_id=?", (child_id,))
            db.execute("UPDATE children SET status='deleting' WHERE id=?", (child_id,))
            db.execute("UPDATE consents SET revoked_at=? WHERE child_id=? AND revoked_at IS NULL",
                       (int(self.clock()), child_id))
            db.execute("UPDATE parents SET active_child=NULL WHERE active_child=?", (child_id,))
            db.execute(
                """DELETE FROM pending_routes WHERE chat_id IN (
                   SELECT claimant FROM invitations WHERE child_id=? UNION
                   SELECT telegram_id FROM chat_bindings WHERE child_id=?)""", (child_id, child_id),
            )
            db.execute("UPDATE parent_prompts SET child_id=NULL,run_id=NULL,action='closed',item='' WHERE child_id=?",
                       (child_id,))
            db.execute("DELETE FROM adventure_members WHERE child_id=?", (child_id,))
            db.execute("DELETE FROM adventure_gifts WHERE child_id=?", (child_id,))
            db.execute("DELETE FROM invitations WHERE child_id=?", (child_id,))
            topic = self.store.one("SELECT * FROM admin_topics WHERE child_id=?", child_id)

        if topic and topic["state"] == "creating":
            return False
        if topic and topic["thread_id"] is not None:
            try:
                await self.bot.delete_forum_topic(topic["group_id"], topic["thread_id"])
            except TelegramBadRequest as error:
                # Telegram returns this when the topic was already removed.
                if "message thread not found" not in error.message.casefold():
                    return False
            except TelegramAPIError:
                return False
        self.store.write("DELETE FROM children WHERE id=? AND status='deleting'", child_id)
        return True
