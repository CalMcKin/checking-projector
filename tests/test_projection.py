import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import app


class HandlerResponse:
    required_text = staticmethod(app.Handler.required_text)
    recurring_emoji = staticmethod(app.Handler.recurring_emoji)

    def send_json(self, status, data):
        self.response = (status, data)


class FrozenDate(date):
    @classmethod
    def today(cls):
        return cls(2025, 1, 1)


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.previous_db_path = app.DB_PATH
        app.DB_PATH = f"{self.temp_dir.name}/test.db"
        app.initialize_database()
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO users(email, name, password_salt, password_hash, created_at)
                   VALUES ('one@example.test', 'One', 'salt', 'hash', '2025-01-01T00:00:00+00:00')"""
            )
            db.execute("INSERT INTO settings(user_id, warning_threshold) VALUES (1, 1000)")

    def tearDown(self):
        app.DB_PATH = self.previous_db_path
        self.temp_dir.cleanup()

    def add_snapshot(self, day, balance, user_id=1):
        with app.connect_db() as db:
            db.execute(
                "INSERT INTO snapshots(user_id, as_of_date, balance, created_at) VALUES (?, ?, ?, ?)",
                (user_id, day.isoformat(), balance, "2025-01-01T00:00:00+00:00"),
            )

    def add_recurring(
        self,
        name,
        amount,
        frequency,
        anchor,
        user_id=1,
        amount_variable=False,
        emoji="",
        end_date=None,
    ):
        with app.connect_db() as db:
            cursor = db.execute(
                """INSERT INTO recurring(user_id, description, amount, amount_variable, emoji,
                                          frequency, anchor_date, end_date, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    name,
                    amount,
                    int(amount_variable),
                    emoji,
                    frequency,
                    anchor.isoformat(),
                    end_date.isoformat() if end_date else None,
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            return cursor.lastrowid

    def test_daily_balance_and_warning_include_recurring_income_and_expenses(self):
        self.add_snapshot(date(2025, 1, 1), 900)
        self.add_recurring("Paycheck", 400, "weekly", date(2025, 1, 3))
        self.add_recurring("Rent", -250, "monthly", date(2025, 1, 5))

        with app.connect_db() as db:
            result = app.build_projection(db, 1, days=10)

        balances = {item["date"]: item["balance"] for item in result["days"]}
        self.assertEqual(balances["2025-01-01"], 900)
        self.assertEqual(balances["2025-01-03"], 1300)
        self.assertEqual(balances["2025-01-05"], 1050)
        self.assertEqual(balances["2025-01-10"], 1450)
        self.assertEqual(result["low_days"][0]["date"], "2025-01-01")
        self.assertEqual(result["threshold"], 1000)

    def test_actual_statement_replaces_recurring_occurrence(self):
        self.add_snapshot(date(2025, 1, 1), 2000)
        recurring_id = self.add_recurring(
            "Card payment", -300, "monthly", date(2025, 1, 5)
        )
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             recurrence_id, recurrence_date, created_at, updated_at)
                   VALUES (1, '2025-01-05', 'Card statement actual', -425, 'actual', ?, '2025-01-05',
                           '2025-01-02T00:00:00+00:00', '2025-01-02T00:00:00+00:00')""",
                (recurring_id,),
            )
            result = app.build_projection(db, 1, days=5)

        balances = {item["date"]: item["balance"] for item in result["days"]}
        self.assertEqual(balances["2025-01-05"], 1575)
        events = [event for event in result["events"] if event["date"] == "2025-01-05"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["amount"], -425)
        self.assertEqual(events[0]["status"], "actual")

    def test_recurring_typical_amount_uses_historical_actual_average(self):
        today = date.today()
        self.add_snapshot(today, 5000)
        recurring_id = self.add_recurring(
            "Card payment",
            -200,
            "weekly",
            today - timedelta(days=21),
            amount_variable=True,
        )
        fixed_recurring_id = self.add_recurring(
            "Fixed utility",
            -200,
            "weekly",
            today - timedelta(days=21),
        )
        historical_actuals = [
            (today - timedelta(days=21), -200),
            (today - timedelta(days=14), -300),
            (today - timedelta(days=7), -400),
        ]
        with app.connect_db() as db:
            for actual_date, amount in historical_actuals:
                db.execute(
                    """INSERT INTO transactions(user_id, transaction_date, description, amount,
                                                 status, recurrence_id, recurrence_date, created_at,
                                                 updated_at)
                       VALUES (1, ?, 'Card payment', ?, 'actual', ?, ?, ?, ?)""",
                    (
                        actual_date.isoformat(),
                        amount,
                        recurring_id,
                        actual_date.isoformat(),
                        "2025-01-01T00:00:00+00:00",
                        "2025-01-01T00:00:00+00:00",
                    ),
                )
                db.execute(
                    """INSERT INTO transactions(user_id, transaction_date, description, amount,
                                                 status, recurrence_id, recurrence_date, created_at,
                                                 updated_at)
                       VALUES (1, ?, 'Fixed utility', -900, 'actual', ?, ?, ?, ?)""",
                    (
                        actual_date.isoformat(),
                        fixed_recurring_id,
                        actual_date.isoformat(),
                        "2025-01-01T00:00:00+00:00",
                        "2025-01-01T00:00:00+00:00",
                    ),
                )
            planned_date = today + timedelta(days=7)
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount,
                                             status, recurrence_id, recurrence_date, created_at,
                                             updated_at)
                   VALUES (1, ?, 'Card payment', -500, 'planned', ?, ?, ?, ?)""",
                (
                    planned_date.isoformat(),
                    recurring_id,
                    planned_date.isoformat(),
                    "2025-01-01T00:00:00+00:00",
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            unlinked_date = today - timedelta(days=1)
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount,
                                             status, created_at, updated_at)
                   VALUES (1, ?, 'Unlinked card payment', -9000, 'actual', ?, ?)""",
                (
                    unlinked_date.isoformat(),
                    "2025-01-01T00:00:00+00:00",
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            projection = app.build_projection(db, 1, days=15)
            handler = HandlerResponse()
            app.Handler.get_me(
                handler,
                db,
                {
                    "id": 1,
                    "email": "one@example.test",
                    "name": "One",
                    "csrf_token": "csrf",
                },
            )

        schedule_items = {
            item["id"]: item for item in handler.response[1]["recurring"]
        }
        schedule_item = schedule_items[recurring_id]
        self.assertEqual(schedule_item["amount"], -200)
        self.assertEqual(schedule_item["typical_amount"], -300)
        self.assertEqual(schedule_item["actual_count"], 3)
        fixed_item = schedule_items[fixed_recurring_id]
        self.assertEqual(fixed_item["typical_amount"], -200)
        self.assertEqual(fixed_item["actual_count"], 0)
        events_by_recurrence_and_date = {
            (event["recurrence_id"], event["date"]): event
            for event in projection["events"]
        }
        self.assertEqual(
            events_by_recurrence_and_date[(recurring_id, planned_date.isoformat())][
                "amount"
            ],
            -500,
        )
        self.assertEqual(
            events_by_recurrence_and_date[
                (recurring_id, (today + timedelta(days=14)).isoformat())
            ]["amount"],
            -300,
        )
        self.assertEqual(
            events_by_recurrence_and_date[
                (fixed_recurring_id, (today + timedelta(days=14)).isoformat())
            ]["amount"],
            -200,
        )

    def test_future_dated_actual_updates_variable_recurring_average(self):
        today = date.today()
        self.add_snapshot(today, 5000)
        actual_date = today + timedelta(days=30)
        recurring_id = self.add_recurring(
            "Card payment",
            -200,
            "weekly",
            actual_date,
            amount_variable=True,
        )
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount,
                                             status, recurrence_id, recurrence_date, created_at,
                                             updated_at)
                   VALUES (1, ?, 'Card payment', -450, 'actual', ?, ?, ?, ?)""",
                (
                    actual_date.isoformat(),
                    recurring_id,
                    actual_date.isoformat(),
                    "2025-01-01T00:00:00+00:00",
                    "2025-01-01T00:00:00+00:00",
                ),
            )
            projection = app.build_projection(db, 1, days=45)

        following_occurrence = today + timedelta(days=37)
        event = next(
            event
            for event in projection["events"]
            if event["date"] == following_occurrence.isoformat()
        )
        self.assertEqual(event["amount"], -450)

    def test_actual_transaction_can_be_corrected_but_not_reverted_to_planned(self):
        self.add_snapshot(date(2025, 1, 1), 2000)
        with app.connect_db() as db:
            cursor = db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             created_at, updated_at)
                   VALUES (1, '2025-01-05', 'Card payment', -425, 'actual',
                           '2025-01-05T00:00:00+00:00', '2025-01-05T00:00:00+00:00')"""
            )
            transaction_id = cursor.lastrowid
            handler = HandlerResponse()
            app.Handler.update_transaction(
                handler,
                db,
                {"id": 1},
                transaction_id,
                {
                    "date": "2025-01-06",
                    "description": "Corrected card payment",
                    "amount": -452,
                    "status": "actual",
                },
            )
            corrected = db.execute(
                "SELECT transaction_date, description, amount, status FROM transactions WHERE id = ?",
                (transaction_id,),
            ).fetchone()
            result = app.build_projection(db, 1, days=10)

            with self.assertRaises(app.ApiError):
                app.Handler.update_transaction(
                    handler,
                    db,
                    {"id": 1},
                    transaction_id,
                    {"status": "planned"},
                )

        self.assertEqual(handler.response[0], 200)
        self.assertEqual(
            tuple(corrected),
            ("2025-01-06", "Corrected card payment", -452, "actual"),
        )
        balances = {item["date"]: item["balance"] for item in result["days"]}
        self.assertEqual(balances["2025-01-06"], 1548)

    def test_planned_override_replaces_one_variable_recurring_occurrence(self):
        self.add_snapshot(date(2025, 1, 1), 2000)
        recurring_id = self.add_recurring(
            "Card payment",
            -200,
            "monthly",
            date(2025, 1, 5),
            amount_variable=True,
            emoji="💳",
        )
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             recurrence_id, recurrence_date, created_at, updated_at)
                   VALUES (1, '2025-02-05', 'Card payment', -415, 'planned', ?, '2025-02-05',
                           '2025-01-05T00:00:00+00:00', '2025-01-05T00:00:00+00:00')""",
                (recurring_id,),
            )
            result = app.build_projection(db, 1, days=65)

        balances = {item["date"]: item["balance"] for item in result["days"]}
        self.assertEqual(balances["2025-01-05"], 1800)
        self.assertEqual(balances["2025-02-05"], 1385)
        self.assertEqual(balances["2025-03-05"], 1185)
        february_events = [
            event for event in result["events"] if event["date"] == "2025-02-05"
        ]
        self.assertEqual(len(february_events), 1)
        self.assertEqual(february_events[0]["amount"], -415)
        self.assertEqual(february_events[0]["status"], "planned")
        self.assertTrue(february_events[0]["amount_variable"])
        self.assertEqual(february_events[0]["emoji"], "💳")
        january_event = next(
            event for event in result["events"] if event["date"] == "2025-01-05"
        )
        self.assertTrue(january_event["amount_variable"])
        self.assertEqual(january_event["emoji"], "💳")

    def test_recurring_end_date_stops_occurrences_and_future_planned_overrides(self):
        self.add_snapshot(date(2025, 1, 1), 2000)
        recurring_id = self.add_recurring(
            "Temporary bill",
            -100,
            "weekly",
            date(2025, 1, 3),
            end_date=date(2025, 1, 10),
        )
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             recurrence_id, recurrence_date, created_at, updated_at)
                   VALUES (1, '2025-01-17', 'Temporary bill', -100, 'planned', ?, '2025-01-17',
                           '2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00')""",
                (recurring_id,),
            )
            result = app.build_projection(db, 1, days=20)

        event_dates = [event["date"] for event in result["events"]]
        balances = {item["date"]: item["balance"] for item in result["days"]}
        self.assertEqual(event_dates, ["2025-01-03", "2025-01-10"])
        self.assertEqual(balances["2025-01-10"], 1800)
        self.assertEqual(balances["2025-01-17"], 1800)

    def test_recurring_end_date_validation_and_clearing(self):
        handler = HandlerResponse()
        with app.connect_db() as db:
            with self.assertRaises(app.ApiError):
                app.Handler.create_recurring(
                    handler,
                    db,
                    {"id": 1},
                    {
                        "description": "Temporary bill",
                        "amount": -100,
                        "frequency": "weekly",
                        "anchor_date": "2025-01-10",
                        "end_date": "2025-01-09",
                    },
                )

            app.Handler.create_recurring(
                handler,
                db,
                {"id": 1},
                {
                    "description": "Temporary bill",
                    "amount": -100,
                    "frequency": "weekly",
                    "anchor_date": "2025-01-03",
                    "end_date": "2025-01-17",
                },
            )
            recurring_id = db.execute(
                "SELECT id FROM recurring WHERE description = 'Temporary bill'"
            ).fetchone()["id"]

            with self.assertRaises(app.ApiError):
                app.Handler.update_recurring(
                    handler,
                    db,
                    {"id": 1},
                    recurring_id,
                    {"end_date": "2025-01-02"},
                )
            rule = db.execute(
                "SELECT end_date FROM recurring WHERE id = ?", (recurring_id,)
            ).fetchone()
            self.assertEqual(rule["end_date"], "2025-01-17")

            app.Handler.update_recurring(
                handler,
                db,
                {"id": 1},
                recurring_id,
                {"end_date": ""},
            )
            rule = db.execute(
                "SELECT end_date FROM recurring WHERE id = ?", (recurring_id,)
            ).fetchone()

        self.assertIsNone(rule["end_date"])

    def test_edit_recurring_updates_emoji_and_schedule_fields(self):
        recurring_id = self.add_recurring(
            "Card payment", -200, "monthly", date(2025, 1, 5)
        )
        handler = HandlerResponse()
        with app.connect_db() as db:
            app.Handler.update_recurring(
                handler,
                db,
                {"id": 1},
                recurring_id,
                {
                    "description": "Main card",
                    "amount": -325,
                    "amount_variable": True,
                    "emoji": "💳",
                    "frequency": "monthly",
                    "anchor_date": "2025-01-10",
                },
            )
            rule = db.execute(
                "SELECT * FROM recurring WHERE id = ?", (recurring_id,)
            ).fetchone()

        self.assertEqual(handler.response[0], 200)
        self.assertEqual(rule["description"], "Main card")
        self.assertEqual(rule["amount"], -325)
        self.assertEqual(rule["amount_variable"], 1)
        self.assertEqual(rule["emoji"], "💳")
        self.assertEqual(rule["anchor_date"], "2025-01-10")

    def test_recurring_emoji_accepts_device_emoji_sequences(self):
        family_emoji = "👨‍👩‍👧‍👦"
        self.assertEqual(app.Handler.recurring_emoji(family_emoji), family_emoji)
        with self.assertRaises(app.ApiError):
            app.Handler.recurring_emoji("icon\nname")
        with self.assertRaises(app.ApiError):
            app.Handler.recurring_emoji("😀" * 41)

    def test_upcoming_includes_a_calendar_month_without_truncating_items(self):
        self.add_snapshot(date(2025, 1, 1), 5000)
        for index in range(13):
            self.add_recurring(
                f"Weekly item {index}",
                -10,
                "weekly",
                date(2025, 1, 2),
            )
        self.add_recurring("Month-end item", -10, "monthly", date(2025, 2, 1))
        handler = HandlerResponse()

        with app.connect_db() as db, patch.object(app, "date", FrozenDate):
            app.Handler.get_dashboard(
                handler,
                db,
                {"id": 1},
                SimpleNamespace(query="days=60"),
            )

        response = handler.response[1]
        self.assertEqual(response["next_month_count"], 66)
        self.assertEqual(len(response["upcoming"]), 66)
        self.assertEqual(max(event["date"] for event in response["upcoming"]), "2025-02-01")

    def test_delete_recurring_preserves_history_and_voids_planned_overrides(self):
        self.add_snapshot(date(2025, 1, 1), 2000)
        recurring_id = self.add_recurring(
            "Card payment", -200, "monthly", date(2025, 1, 5)
        )
        with app.connect_db() as db:
            db.executemany(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             recurrence_id, recurrence_date, created_at, updated_at)
                   VALUES (1, ?, 'Card payment', ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "2025-01-05",
                        -175,
                        "actual",
                        recurring_id,
                        "2025-01-05",
                        "2025-01-05T00:00:00+00:00",
                        "2025-01-05T00:00:00+00:00",
                    ),
                    (
                        "2025-02-05",
                        -250,
                        "planned",
                        recurring_id,
                        "2025-02-05",
                        "2025-01-10T00:00:00+00:00",
                        "2025-01-10T00:00:00+00:00",
                    ),
                ],
            )
            handler = HandlerResponse()
            app.Handler.delete_recurring(handler, db, {"id": 1}, recurring_id)
            result = app.build_projection(db, 1, days=40)
            statuses = {
                row["transaction_date"]: row["status"]
                for row in db.execute(
                    "SELECT transaction_date, status FROM transactions WHERE recurrence_id = ?",
                    (recurring_id,),
                )
            }
            rule = db.execute(
                "SELECT active, deleted FROM recurring WHERE id = ?", (recurring_id,)
            ).fetchone()

        self.assertEqual(handler.response[0], 200)
        self.assertEqual(statuses, {"2025-01-05": "actual", "2025-02-05": "void"})
        self.assertEqual(tuple(rule), (0, 1))
        self.assertEqual(
            [(event["date"], event["status"]) for event in result["events"]],
            [("2025-01-05", "actual")],
        )

    def test_initialize_migrates_existing_schedules(self):
        with app.connect_db() as db:
            db.executescript(
                """
                DROP TABLE transactions;
                DROP TABLE recurring;
                CREATE TABLE recurring (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    description TEXT NOT NULL,
                    amount REAL NOT NULL,
                    frequency TEXT NOT NULL CHECK (frequency IN ('weekly', 'biweekly', 'monthly')),
                    anchor_date TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
                    created_at TEXT NOT NULL
                );
                """
            )
            db.execute(
                """INSERT INTO recurring(user_id, description, amount, frequency, anchor_date,
                                         created_at)
                   VALUES (1, 'Existing card', -150, 'monthly', '2025-01-05',
                           '2025-01-01T00:00:00+00:00')"""
            )

        app.initialize_database()
        with app.connect_db() as db:
            rule = db.execute("SELECT * FROM recurring WHERE id = 1").fetchone()
        self.assertEqual(rule["amount_variable"], 0)
        self.assertEqual(rule["emoji"], "")
        self.assertEqual(rule["deleted"], 0)
        self.assertIsNone(rule["end_date"])

    def test_new_balance_snapshot_reanchors_without_deleting_history(self):
        self.add_snapshot(date(2025, 1, 1), 5000)
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO transactions(user_id, transaction_date, description, amount, status,
                                             created_at, updated_at)
                   VALUES (1, '2025-01-02', 'Old expense', -700, 'actual',
                           '2025-01-02T00:00:00+00:00', '2025-01-02T00:00:00+00:00')"""
            )
            db.execute(
                """INSERT INTO snapshots(user_id, as_of_date, balance, created_at)
                   VALUES (1, '2025-01-02', 2400, '2025-01-02T12:00:00+00:00')"""
            )
            result = app.build_projection(db, 1, days=1)
            history_count = db.execute(
                "SELECT COUNT(*) FROM transactions WHERE user_id = 1"
            ).fetchone()[0]

        self.assertEqual(result["snapshot"]["balance"], 2400)
        self.assertEqual(result["days"][0]["balance"], 2400)
        self.assertEqual(history_count, 1)

    def test_accounts_do_not_share_balance_or_schedules(self):
        with app.connect_db() as db:
            db.execute(
                """INSERT INTO users(email, name, password_salt, password_hash, created_at)
                   VALUES ('two@example.test', 'Two', 'salt', 'hash', '2025-01-01T00:00:00+00:00')"""
            )
        self.add_snapshot(date(2025, 1, 1), 2500, user_id=1)
        self.add_snapshot(date(2025, 1, 1), 50, user_id=2)
        self.add_recurring("Private income", 1000, "weekly", date(2025, 1, 3), user_id=1)

        with app.connect_db() as db:
            one = app.build_projection(db, 1, days=3)
            two = app.build_projection(db, 2, days=3)

        self.assertEqual(one["days"][-1]["balance"], 3500)
        self.assertEqual(two["days"][-1]["balance"], 50)
        self.assertEqual(two["events"], [])

    def test_monthly_end_of_month_date_clamps_without_drifting(self):
        rule = {
            "frequency": "monthly",
            "anchor_date": "2025-01-31",
            "end_date": None,
        }
        dates = list(app.occurrences(rule, date(2025, 1, 31), date(2025, 4, 30)))
        self.assertEqual(
            dates,
            [date(2025, 2, 28), date(2025, 3, 31), date(2025, 4, 30)],
        )

    def test_dates_are_canonical_and_csv_text_is_safe_to_open(self):
        with self.assertRaises(app.ApiError):
            app.parse_date("20250101")
        self.assertEqual(app.Handler.csv_safe("=1+1"), "'=1+1")
        self.assertEqual(app.Handler.csv_safe("rent"), "rent")


if __name__ == "__main__":
    unittest.main()
