import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import pandas as pd
import pymysql
import yaml
from dotenv import dotenv_values
from faker import Faker


ROOT = Path(__file__).resolve().parents[1]
PRIORITIES = ("Critical", "High", "Medium", "Low")
SLA_TARGETS = {
    "Premium": [(15, 4), (30, 8), (60, 16), (120, 24)],
    "Standard": [(30, 8), (60, 16), (120, 24), (240, 48)],
    "Basic": [(60, 12), (120, 24), (240, 48), (480, 72)],
}
NOTES = {
    "Billing inquiry": "The customer disputed a charge. Billing is checking the invoice.",
    "Technical issue": "The app returned an error after sign-in. Support asked for the error code.",
    "Refund request": "The customer asked when the refund would reach their card.",
    "Cancellation request": "The customer asked to cancel and wanted written confirmation.",
    "Product inquiry": "The customer asked whether their device supports the feature.",
}


def read_tickets(rng):
    path = ROOT / "data/raw/customer_support_tickets.csv"
    if path.exists():
        return pd.read_csv(path)

    fake = Faker()
    fake.seed_instance(21)
    rows = []
    for ticket_id in range(1, 5001):
        ticket_type = rng.choice(list(NOTES))
        status = rng.choice(["Open", "Pending Customer Response", "Closed"])
        rows.append({
            "Ticket ID": ticket_id,
            "Customer Name": fake.name(),
            "Ticket Type": ticket_type,
            "Ticket Subject": ticket_type,
            "Ticket Description": NOTES[ticket_type],
            "Ticket Status": status,
            "Ticket Priority": rng.choice(PRIORITIES),
            "Ticket Channel": rng.choice(["Email", "Phone", "Chat", "Social media"]),
            "Customer Satisfaction Rating": rng.randint(1, 5) if status == "Closed" else None,
        })
    return pd.DataFrame(rows)


def make_dimensions(config):
    tiers = ("Premium", "Standard", "Basic", "Standard", "Basic", "Premium", "Standard", "Basic")
    clients = [
        {"client_id": i, "client_name": f"Client {letter}", "contract_tier": tier}
        for i, (letter, tier) in enumerate(zip("ABCDEFGH", tiers), 1)
    ]
    teams = ("Billing", "Technical", "Accounts", "Customer Care")
    agents = [
        {"agent_id": i, "agent_name": f"Agent {i:02d}", "team_name": teams[(i - 1) // 7]}
        for i in range(1, 29)
    ]
    policies = []
    for tier, targets in SLA_TARGETS.items():
        for priority, (response_mins, resolution_hours) in zip(PRIORITIES, targets):
            policies.append({
                "policy_id": len(policies) + 1,
                "contract_tier": tier,
                "priority": priority,
                "frt_target_mins": response_mins,
                "resolution_target_hours": resolution_hours,
                "breach_penalty_usd": config["sla_penalty_usd"][tier],
            })
    return clients, agents, policies


def clean_tickets(raw, clients, policies, rng):
    policy_by_tier = {(p["contract_tier"], p["priority"]): p for p in policies}
    raw = raw.sort_values("Ticket ID").drop_duplicates("Ticket ID")
    # The CSV has no creation timestamp and some response and resolution dates are reversed.
    start = datetime(2023, 3, 5, 8)
    historical, demo = [], []
    spike_count = 0
    for i, row in enumerate(raw.to_dict("records")):
        ticket_id = int(row["Ticket ID"])
        day = i * 90 // len(raw)
        created_at = start + timedelta(days=day, minutes=rng.randrange(720))
        status = row["Ticket Status"]
        client = rng.choice(clients)
        priority = row["Ticket Priority"]
        ticket_type = row["Ticket Type"]
        subject = row["Ticket Subject"]
        score = row["Customer Satisfaction Rating"]
        description = row["Ticket Description"]
        notes = str(description).replace("{product_purchased}", str(row.get("Product Purchased", "")))
        notes = " ".join(notes.split()) if pd.notna(description) else ""
        spike = day == 89 and status == "Closed" and spike_count < 24
        if spike:
            client = clients[1]
            priority = "Critical" if spike_count % 3 == 0 else "High"
            ticket_type = "Billing inquiry" if spike_count % 2 == 0 else "Technical issue"
            subject = "Duplicate charge" if ticket_type == "Billing inquiry" else "Sign-in failure"
            notes = (
                "Duplicate charges appeared after the billing update. Billing reversed the extra charge."
                if ticket_type == "Billing inquiry"
                else "The customer could not sign in after the release. Access returned after the rollback."
            )
            score = rng.choice([1, 2])
            spike_count += 1
        else:
            notes = f"{notes} {NOTES[ticket_type]}".strip()

        policy = policy_by_tier[client["contract_tier"], priority]
        frt_target = policy["frt_target_mins"]
        resolution_target = policy["resolution_target_hours"] * 60
        response_mins = rng.randint(1, frt_target)
        resolution_mins = rng.randint(response_mins, resolution_target)
        if spike or rng.random() < 0.17:
            response_mins = frt_target + rng.randint(15, 120)
        if spike or rng.random() < 0.18:
            resolution_mins = resolution_target + rng.randint(30, 480)
        first_response_at = (
            created_at + timedelta(minutes=response_mins) if status != "Open" else None
        )
        resolved_at = (
            created_at + timedelta(minutes=max(response_mins, resolution_mins))
            if status == "Closed" else None
        )
        name = row["Customer Name"]
        notes += (
            f" Contact: {name}, ticket{ticket_id}@support.example, "
            f"+1-202-555-01{ticket_id % 100:02d}. Order ORD-{10000 + ticket_id}."
        )
        batch = demo if day == 89 else historical
        batch.append({
            "ticket_id": ticket_id,
            "client_id": client["client_id"],
            "agent_id": rng.randint(1, 28),
            "policy_id": policy["policy_id"],
            "customer_name": name,
            "ticket_type": ticket_type,
            "subject": subject,
            "ticket_notes": notes,
            "status": status,
            "channel": row["Ticket Channel"],
            "created_at": created_at,
            "first_response_at": first_response_at,
            "resolved_at": resolved_at,
            "csat_score": int(score) if pd.notna(score) else None,
        })
    return historical, demo


def upsert(cursor, table, rows):
    columns = list(rows[0])
    names = ", ".join(columns)
    placeholders = ", ".join(["%s"] * len(columns))
    updates = ", ".join(f"{name} = VALUES({name})" for name in columns[1:])
    cursor.executemany(
        f"INSERT INTO {table} ({names}) VALUES ({placeholders}) ON DUPLICATE KEY UPDATE {updates}",
        [tuple(row[name] for name in columns) for row in rows],
    )


def load_mysql(dimensions, historical):
    env = dotenv_values(ROOT / ".env")
    required = ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DB")
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise SystemExit("Missing MySQL settings: " + ", ".join(missing))
    database = env["MYSQL_DB"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", database):
        raise SystemExit("MYSQL_DB must contain only letters, numbers, underscores, or hyphens.")
    try:
        port = int(env.get("MYSQL_PORT") or 3306)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("MYSQL_PORT must be a number from 1 to 65535.") from None

    sql = (ROOT / "sql/mysql_setup_and_views.sql").read_text(encoding="utf-8")
    try:
        with pymysql.connect(
            host=env["MYSQL_HOST"], port=port, user=env["MYSQL_USER"],
            password=env["MYSQL_PASSWORD"], charset="utf8mb4", connect_timeout=5,
        ) as conn:
            with conn.cursor() as cursor:
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET utf8mb4")
                conn.select_db(database)
                for statement in sql.split(";"):
                    if statement.strip():
                        cursor.execute(statement)
                for table, rows in dimensions.items():
                    upsert(cursor, table, rows)
                upsert(cursor, "tickets", historical)
            conn.commit()
            with conn.cursor() as cursor:
                for table in (*dimensions, "tickets", "ticket_ai_enrichment"):
                    cursor.execute(f"SELECT COUNT(*) FROM {table}")
                    print(f"{table}: {cursor.fetchone()[0]}")
    except pymysql.MySQLError as exc:
        raise SystemExit(f"MySQL error {exc.args[0]} during Phase 1.") from None


def write_csv(name, rows):
    folder = ROOT / "data/processed"
    folder.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as file:
        temp_path = Path(file.name)
    try:
        pd.DataFrame(rows).to_csv(temp_path, index=False)
        temp_path.replace(folder / f"{name}.csv")
    finally:
        temp_path.unlink(missing_ok=True)


def main():
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    clients, agents, policies = make_dimensions(config)
    dimensions = {"clients": clients, "agents": agents, "sla_policies": policies}
    rng = random.Random(21)
    historical, demo = clean_tickets(read_tickets(rng), clients, policies, rng)
    load_mysql(dimensions, historical)
    for name, rows in dimensions.items():
        write_csv(name, rows)
    write_csv("tickets_historical", historical)
    write_csv("tickets_day90_demo", demo)
    print(f"CSV split: {len(historical)} historical, {len(demo)} demo")


if __name__ == "__main__":
    main()
