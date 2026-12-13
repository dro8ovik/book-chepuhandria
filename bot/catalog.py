"""Local organizer commands for preparing the adventure catalog."""

import argparse
import json
from pathlib import Path

from .adventures import Adventures
from .config import Config
from .storage import Store


def main():
    parser = argparse.ArgumentParser(description="Управление книжными приключениями")
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish", help="Опубликовать новую версию")
    publish.add_argument("code")
    publish.add_argument("file", type=Path)
    gift = commands.add_parser("gift", help="Оформить подарок выбранному ребёнку")
    gift.add_argument("child", type=int)
    gift.add_argument("code")
    gift.add_argument("days", type=int)
    for name in ("grant", "extend", "revoke"):
        access = commands.add_parser(name, help="Управление доступом выбранного ребёнка")
        access.add_argument("child", type=int)
        access.add_argument("code")
        if name != "revoke":
            access.add_argument("days", type=int)
    finish = commands.add_parser("finish", help="Завершить прохождение")
    finish.add_argument("run", type=int)
    commands.add_parser("profiles", help="Показать номера профилей для организатора")
    runs = commands.add_parser("runs", help="Показать номера прохождений для профиля")
    runs.add_argument("child", type=int)
    args = parser.parse_args()
    store = Store(Config.from_environment().database)
    service = Adventures(store)
    try:
        if args.command == "publish":
            published = service.publish(args.code, json.loads(args.file.read_text(encoding="utf-8")))
            print(f"Версия опубликована. Номер версии в базе: {published}")
        elif args.command == "gift":
            parent = store.one(
                "SELECT p.telegram_id FROM parents p JOIN children c ON c.parent_id=p.id WHERE c.id=?", args.child,
            )
            if not parent or not service.gift(parent[0], args.child, args.code, args.days):
                parser.error("Проверьте номер профиля, код приключения и срок.")
            print("Подарок создан. Родитель может принять его в меню «Подарки».")
        elif args.command in ("grant", "extend", "revoke"):
            if not service.access.change(args.command, args.child, args.code, getattr(args, "days", None)):
                parser.error("Проверьте профиль, код, срок и состояние доступа.")
            print("Доступ обновлён.")
        elif args.command == "profiles":
            for row in store.all("SELECT id,name,age,parent_id FROM children WHERE status<>'deleting' ORDER BY parent_id,id"):
                print(f"№{row['id']} · {row['name']}, {row['age']} лет · семья №{row['parent_id']}")
        elif args.command == "runs":
            for row in store.all(
                """SELECT r.id,r.status,v.title FROM adventure_runs r JOIN adventure_members m ON m.run_id=r.id
                   JOIN adventure_versions v ON v.id=r.version_id WHERE m.child_id=? ORDER BY r.id DESC""", args.child,
            ):
                print(f"{row['id']} · {row['title']} · {row['status']}")
        else:
            parent = store.one(
                "SELECT p.telegram_id FROM parents p JOIN adventure_runs r ON r.parent_id=p.id WHERE r.id=?", args.run,
            )
            if not parent or not service.transition(parent[0], args.run, "completed"):
                parser.error("Это прохождение нельзя завершить.")
            print("Прохождение завершено.")
    except (ValueError, OSError) as error:
        parser.error(f"Не удалось выполнить операцию ({type(error).__name__}).")
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
