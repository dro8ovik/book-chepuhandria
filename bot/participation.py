import time

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest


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

    async def delete(self, child_id):
        # Commit the routing block before making any network calls.
        with self.store.transaction() as db:
            db.execute("UPDATE children SET status='deleting' WHERE id=?", (child_id,))
            db.execute("UPDATE consents SET revoked_at=? WHERE child_id=? AND revoked_at IS NULL",
                       (int(self.clock()), child_id))
            db.execute("UPDATE parents SET active_child=NULL WHERE active_child=?", (child_id,))
            db.execute(
                """DELETE FROM pending_routes WHERE chat_id IN (
                   SELECT claimant FROM invitations WHERE child_id=? UNION
                   SELECT telegram_id FROM chat_bindings WHERE child_id=?)""", (child_id, child_id),
            )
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
