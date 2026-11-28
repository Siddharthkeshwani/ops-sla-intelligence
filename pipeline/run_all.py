import argparse
import csv
import json
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from email.message import EmailMessage
from html import unescape
from importlib import import_module
from pathlib import Path
from smtplib import SMTP_SSL
from ssl import create_default_context
from urllib.request import Request, urlopen

import pandas as pd
import pymysql
import yaml
from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = ROOT / "outputs"
PREP = "01_prep_and_load_mysql"
ENRICH = "02_ai_enrich_and_eval"
SYNC = "03_sync_cloud_and_bi"


def run_script(name, *args):
    sys.stdout.flush()
    subprocess.run([sys.executable, str(ROOT / "pipeline" / f"{name}.py"), *args], check=True)


def connect_mysql(env):
    return pymysql.connect(
        host=env["MYSQL_HOST"], port=int(env.get("MYSQL_PORT") or 3306),
        user=env["MYSQL_USER"], password=env["MYSQL_PASSWORD"], database=env["MYSQL_DB"],
        charset="utf8mb4", connect_timeout=5,
    )


def read_demo_tickets():
    path = ROOT / "data/processed/tickets_day90_demo.csv"
    if not path.is_file():
        raise SystemExit("Run historical mode first to generate the Day 90 CSV.")
    with path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError("The Day 90 CSV is empty. Run historical mode to rebuild it.")
    for row in rows:
        for key in ("ticket_id", "client_id", "agent_id", "policy_id"):
            row[key] = int(row[key])
        for key in ("created_at", "first_response_at", "resolved_at"):
            row[key] = datetime.fromisoformat(row[key]) if row[key] else None
        row["csat_score"] = int(float(row["csat_score"])) if row["csat_score"] else None
    return rows


def change_demo_tickets(conn, rows, reset=False):
    expected = {row["ticket_id"]: row["created_at"] for row in rows}
    if not expected:
        return
    ids = tuple(expected)
    marks = ", ".join(["%s"] * len(ids))
    with conn.cursor() as cursor:
        cursor.execute(f"SELECT ticket_id, created_at FROM tickets WHERE ticket_id IN ({marks}) FOR UPDATE", ids)
        existing = {}
        for ticket_id, created_at in cursor.fetchall():
            if created_at != expected[ticket_id]:
                raise ValueError(f"Ticket {ticket_id} conflicts with the Day 90 CSV.")
            existing[ticket_id] = created_at

        if reset and existing:
            ids = tuple(existing)
            marks = ", ".join(["%s"] * len(ids))
            # Remove the dependent tags before deleting the demo tickets.
            cursor.execute(f"DELETE FROM ticket_ai_enrichment WHERE ticket_id IN ({marks})", ids)
            cursor.execute(f"DELETE FROM tickets WHERE ticket_id IN ({marks})", ids)
            print(f"Removed {len(ids)} Day 90 tickets.")
        elif not reset:
            new_rows = [row for row in rows if row["ticket_id"] not in existing]
            if new_rows:
                prep = import_module(f"{__package__}.{PREP}" if __package__ else PREP)
                prep.upsert(cursor, "tickets", new_rows)
            print(f"Day 90 tickets inserted: {len(new_rows)} of {len(rows)}.")
    conn.commit()


def tag_and_brief(enrich, conn, config, env, mock, ticket_ids=None):
    labels = {key: config[key] for key in ("root_cause", "sentiment", "escalation_risk", "controllable_by")}
    providers = {} if mock else enrich.make_providers(env)
    usage = defaultdict(lambda: [0, 0])
    enrich.enrich_queue(conn, config["batch_size"], None, mock, labels, providers, usage, ticket_ids)
    enrich.make_brief(conn, providers, usage)
    if mock:
        print("Mock run. Zero LLM API calls.")
    for provider, (input_tokens, output_tokens) in usage.items():
        print(f"{provider}: {input_tokens} input and {output_tokens} output tokens.")


def demo_totals(conn, end_date):
    with conn.cursor() as cursor:
        cursor.execute("""
            SELECT client_name, COUNT(*), SUM(sla_breached_any), SUM(sla_penalty_usd)
            FROM vw_ticket_sla_master
            WHERE created_at < %s
            GROUP BY client_name WITH ROLLUP
        """, (end_date,))
        return {name or "All clients": (count, int(breaches), penalty)
                for name, count, breaches, penalty in cursor.fetchall()}


def format_totals(totals):
    tickets, breaches, penalty = totals
    compliance = 100 * (tickets - breaches) / tickets if tickets else 0
    return f"{tickets:,} tickets, {breaches:,} breaches, {compliance:.2f}% SLA, ${penalty:,.2f} penalties"


def notify(enrich, env, send):
    brief = (OUTPUTS / "morning_brief_latest.html").read_text(encoding="utf-8").split("<h1>", 1)[1]
    rows = pd.read_excel(OUTPUTS / "high_risk_breaches_latest.xlsx")
    columns = {"ticket_id": "Ticket", "client_name": "Client", "priority": "Priority",
               "root_cause": "Root cause", "escalation_risk": "Risk", "sla_penalty_usd": "Penalty"}
    table = rows[list(columns)].rename(columns=columns).to_html(
        index=False, na_rep="", border=0, formatters={"Penalty": "${:,.2f}".format},
    )
    heading = f"High-risk breaches ({len(rows):,})"
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<title>Support SLA brief</title><style>'
            'body{font:16px Calibri,Arial,sans-serif;margin:24px;color:#20252d}'
            'table{border-collapse:collapse}th,td{padding:6px 10px;text-align:left}'
            'th{background:#1F4E79;color:white}tbody tr:nth-child(even){background:#F5F7FA}'
            f'</style></head><body><h1>{brief}'
            f'<h2>{heading}</h2>{table}</body></html>')
    enrich.write_output("email_preview_latest.html", html)
    print("Saved outputs/email_preview_latest.html.")
    if not send:
        return

    text = unescape(re.sub(r"<[^>]+>", "", brief)).strip() + f"\n\n{heading}"
    address, password = env.get("SMTP_EMAIL"), env.get("SMTP_APP_PASSWORD")
    if address and password:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = address, address, "Support SLA brief"
        message.set_content(text)
        message.add_alternative(html, subtype="html")
        with SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=create_default_context()) as smtp:
            smtp.login(address, password.replace(" ", ""))
            smtp.send_message(message)
    elif env.get("TEAMS_WEBHOOK_URL"):
        card = {"type": "AdaptiveCard", "version": "1.2",
                "body": [{"type": "TextBlock", "text": text, "wrap": True}]}
        payload = {"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "content": card},
        ]}
        request = Request(env["TEAMS_WEBHOOK_URL"], data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=15):
            pass


def main():
    parser = argparse.ArgumentParser(description="Run the support SLA pipeline.")
    parser.add_argument("--mode", required=True, choices=("historical", "daily", "demo"))
    parser.add_argument("--mock-llm", action="store_true", help="Use local rules for enrichment.")
    args = parser.parse_args()
    env = dotenv_values(ROOT / ".env")
    if any(not env.get(key) for key in ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DB")):
        raise SystemExit("MySQL settings are missing from .env.")
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    enrich = import_module(f"{__package__}.{ENRICH}" if __package__ else ENRICH)

    if args.mode == "historical":
        run_script(PREP)
        with connect_mysql(env) as conn:
            change_demo_tickets(conn, read_demo_tickets(), reset=True)
        run_script(ENRICH, *(["--mock-llm"] if args.mock_llm else []))
    else:
        ticket_ids = None
        with connect_mysql(env) as conn:
            if args.mode == "demo":
                demo_rows = read_demo_tickets()
                demo_date = demo_rows[0]["created_at"].date()
                before = demo_totals(conn, demo_date)
                change_demo_tickets(conn, demo_rows)
                ticket_ids = [row["ticket_id"] for row in demo_rows]
            tag_and_brief(enrich, conn, config, env, args.mock_llm, ticket_ids)
    run_script(SYNC)
    notify(enrich, env, send=args.mode == "daily")

    if args.mode == "demo":
        with connect_mysql(env) as conn:
            after = demo_totals(conn, demo_date + timedelta(days=1))
        print("Before vs. After (Days 1-89 -> Days 1-90)")
        for name in ("All clients", "Client B"):
            print(f"{name}: {format_totals(before[name])} -> {format_totals(after[name])}")
        spike = tuple(new - old for new, old in zip(after["Client B"], before["Client B"]))
        print(f"Client B on Day 90 ({demo_date}): {format_totals(spike)}.")


if __name__ == "__main__":
    main()
