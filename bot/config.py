import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    group: int
    admins: frozenset[int]
    database: str = "chepuhandria.sqlite3"
    video: str = ""
    game_token: str = field(default="", repr=False)
    stars_test: bool = False
    purchase_terms: str = ""
    support: str = ""
    hosts_photo: str = ""

    @classmethod
    def from_environment(cls):
        load_dotenv()
        try:
            token = os.environ["BOT_TOKEN"].strip()
            group = int(os.environ["ADMIN_GROUP_ID"])
            admins = frozenset(
                int(value) for value in
                (os.environ["ADMIN_USER_ID"] + "," + os.getenv("ADMIN_USER_IDS", "")).split(",")
                if value.strip()
            )
            if not token or group >= 0 or not admins or min(admins) <= 0:
                raise ValueError
        except (KeyError, ValueError):
            raise ValueError("Проверьте BOT_TOKEN, ADMIN_GROUP_ID и ADMIN_USER_ID.") from None
        return cls(token, group, admins, os.getenv("DATABASE_PATH", "chepuhandria.sqlite3"),
                   os.getenv("INTRO_VIDEO_FILE_ID", ""), os.getenv("GAME_BOT_TOKEN", "").strip(),
                   os.getenv("STARS_MODE", "").strip() == "test",
                   os.getenv("PURCHASE_TERMS", "").strip(), os.getenv("PAYMENT_SUPPORT", "").strip(),
                   os.getenv("HOSTS_PHOTO_FILE_ID", "").strip())
