"""Local organizer commands for preparing the adventure catalog."""

import argparse
import json
from pathlib import Path

from .adventures import Adventures
from .config import Config
from .commerce import Commerce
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
    free = commands.add_parser("grant-purchase", help="Выдать право на одно прохождение без оплаты")
    free.add_argument("buyer", type=int, help="Telegram ID покупателя")
    free.add_argument("code")
    commands.add_parser("payments", help="Показать покупки, платежи и возвраты для сверки")
    finish = commands.add_parser("finish", help="Завершить прохождение")
    finish.add_argument("run", type=int)
    commands.add_parser("profiles", help="Показать номера профилей для организатора")
    intake = commands.add_parser("intake", help="Посмотреть участников и ответы для выбранного прохождения")
    intake.add_argument("run", type=int)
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
        elif args.command == "grant-purchase":
            row = store.one(
                """SELECT v.id FROM adventure_versions v JOIN products p ON p.id=v.product_id
                   WHERE p.code=? ORDER BY v.version DESC LIMIT 1""", args.code,
            )
            if not row or not Commerce(store).grant(args.buyer, row[0]):
                parser.error("Проверьте код приключения и аккаунт родителя. Родитель должен открыть бота.")
            print("Право выдано. Оно доступно в разделе «Мои приключения».")
        elif args.command == "payments":
            for row in store.all(
                """SELECT o.id,o.state,o.amount,p.charge_id,p.kind,r.state AS refund
                   FROM orders o LEFT JOIN payments p ON p.order_id=o.id
                   LEFT JOIN refunds r ON r.charge_id=p.charge_id ORDER BY o.id DESC"""
            ):
                print(f"{row['id']} {row['state']} {row['amount']} XTR "
                      f"{row['charge_id'] or ''} {row['kind'] or ''} {row['refund'] or ''}")
            for row in store.all("SELECT charge_id,amount,currency FROM payment_exceptions ORDER BY received_at"):
                print(f"Требуется сверка {row['charge_id']} {row['amount']} {row['currency']}")
        elif args.command == "intake":
            run = store.one(
                """SELECT r.*,v.title,v.content,w.local_date FROM adventure_runs r
                   JOIN adventure_versions v ON v.id=r.version_id
                   LEFT JOIN adventure_wizards w ON w.run_id=r.id WHERE r.id=?""", args.run,
            )
            if not run:
                parser.error("Прохождение не найдено.")
            print(f"{run['title']} | {run['status']} | {run['local_date'] or 'начало по договорённости'}")
            reading = store.one("SELECT reading FROM participation_rights WHERE run_id=?", args.run)
            if reading and reading["reading"]:
                print("Знакомство с книгой: " + ("Уже читали" if reading["reading"] == "familiar" else "Пока не читали"))
            questions = {q["key"]: q for q in json.loads(run["content"]).get("questions", [])}
            for child in service.members(args.run):
                print(f"\n{child['name']}, {child['age']} лет")
                for answer in store.all("SELECT question_key,answer FROM adventure_answers WHERE run_id=? AND child_id=?",
                                        args.run, child["id"]):
                    question = questions.get(answer["question_key"], {})
                    value = json.loads(answer["answer"])
                    options = question.get("options", [])
                    if isinstance(value, list) and options:
                        value = ", ".join(options[index] for index in value)
                    elif type(value) is int and options:
                        value = options[value]
                    print(f"{question.get('text', 'Как будете читать?')} {value if value is not None else 'Пропущен'}")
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
