import csv
import json
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile, TemporaryDirectory

import pandas as pd
import pymysql
import yaml
from dotenv import dotenv_values
from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.chart.axis import DateAxis
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.table import Table, TableStyleInfo


ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = ROOT / "outputs"
BI_FOLDER = ROOT / "bi_and_automation"
QUEUE_COLUMNS = [
    "ticket_id", "created_date", "client_name", "agent_name", "status",
    "root_cause", "escalation_risk", "sla_breached_any", "sla_penalty_usd", "one_line_summary",
]
NAVY = "1F4E79"
GRAY = "F5F7FA"
TOTALS_SQL = """
    SELECT COUNT(*), COALESCE(SUM(sla_breached_any), 0), COALESCE(SUM(sla_penalty_usd), 0)
    FROM {table}
"""


def read_mysql(env, config):
    with pymysql.connect(
        host=env["MYSQL_HOST"], port=int(env.get("MYSQL_PORT") or 3306),
        user=env["MYSQL_USER"], password=env["MYSQL_PASSWORD"], database=env["MYSQL_DB"],
        charset="utf8mb4", connect_timeout=5,
    ) as conn, conn.cursor(pymysql.cursors.DictCursor) as cursor:
        # Read tickets, dimensions, and totals from the same snapshot.
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        cursor.execute("""
            SELECT ticket_id, created_at, DATE(created_at) AS created_date,
                client_id, client_name, contract_tier, agent_id, agent_name, team_name,
                priority, status, channel, ticket_type, frt_mins, resolution_hours,
                sla_breached_any, breach_overrun_mins, sla_penalty_usd, csat_score,
                root_cause, sentiment, escalation_risk, controllable_by, one_line_summary
            FROM vw_ticket_sla_master
            ORDER BY ticket_id
        """)
        tickets = pd.DataFrame(cursor.fetchall(), columns=[col[0] for col in cursor.description])
        cursor.execute("SELECT client_id, client_name, contract_tier FROM clients")
        clients = pd.DataFrame(cursor.fetchall(), columns=[col[0] for col in cursor.description])
        cursor.execute("SELECT agent_id, agent_name, team_name FROM agents")
        agents = pd.DataFrame(cursor.fetchall(), columns=[col[0] for col in cursor.description])
        cursor.execute(TOTALS_SQL.format(table="vw_ticket_sla_master"))
        totals = tuple(cursor.fetchone().values())

    tickets["created_at"] = pd.to_datetime(tickets["created_at"])
    for column in ("frt_mins", "csat_score"):
        tickets[column] = tickets[column].astype("Int64")
    tickets["resolution_hours"] = tickets["resolution_hours"].astype(float)
    clients["breach_penalty_usd"] = clients["contract_tier"].map(
        {tier: Decimal(str(rate)) for tier, rate in config["sla_penalty_usd"].items()}
    )
    return tickets, clients, agents, totals


def write_high_risk_workbook(rows, path):
    headers = [
        "ticket_id", "created_date", "client_name", "agent_name", "priority", "status",
        "root_cause", "escalation_risk", "sla_breached_any", "sla_penalty_usd",
        "controllable_by", "one_line_summary",
    ]
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "High Risk Breaches"
    sheet.freeze_panes = "A2"
    sheet.append(headers)
    for row in rows[headers].itertuples(index=False, name=None):
        sheet.append(row)
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    # Keep the table usable even when there are no high-risk breaches.
    last_column = get_column_letter(len(headers))
    table = Table(displayName="tbl_HighRisk_Breaches", ref=f"A1:{last_column}{max(2, sheet.max_row)}")
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    sheet.add_table(table)
    for column, cells in enumerate(sheet.columns, start=1):
        width = max(len(str(cell.value or "")) for cell in cells) + 3
        sheet.column_dimensions[get_column_letter(column)].width = min(60, width)
    for row_number in range(2, sheet.max_row + 1):
        sheet.cell(row_number, 2).number_format = "yyyy-mm-dd"
        sheet.cell(row_number, 10).number_format = "$#,##0.00"
    workbook.save(path)


def write_exports(tickets, export_date):
    high_risk = tickets.loc[
        tickets["escalation_risk"].eq("High") & tickets["sla_breached_any"].eq(1)
    ]
    causes = high_risk["root_cause"].value_counts()
    summary = {
        "date": export_date,
        "high_risk_count": len(high_risk),
        "top_root_cause": causes.idxmax() if not causes.empty else None,
        "penalty_usd": float(sum(high_risk["sla_penalty_usd"])),
    }
    names = (
        f"enriched_tickets_{export_date}.csv",
        "high_risk_summary.json",
        "high_risk_breaches_latest.xlsx",
    )
    OUTPUTS.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=OUTPUTS) as temp_dir:
        csv_path, summary_path, workbook_path = (Path(temp_dir) / name for name in names)
        tickets.to_csv(csv_path, index=False, encoding="utf-8-sig")
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        write_high_risk_workbook(high_risk, workbook_path)
        for path in (csv_path, summary_path, workbook_path):
            path.replace(OUTPUTS / path.name)
    print(f"Exported {len(tickets):,} tickets and {len(high_risk):,} high-risk breaches.")
    return tuple(OUTPUTS / name for name in names)


def reconcile_totals(mysql_totals, csv_path, bigquery_totals=None):
    """Compare counts and exact dollar totals before rounding anything for display."""
    with csv_path.open(newline="", encoding="utf-8-sig") as file:
        rows = csv.DictReader(file)
        total_tickets, total_breaches, total_penalty = 0, 0, Decimal("0.00")
        for row in rows:
            total_tickets += 1
            total_breaches += int(row["sla_breached_any"])
            total_penalty += Decimal(row["sla_penalty_usd"])

    sources = {"MySQL": mysql_totals, "CSV": (total_tickets, total_breaches, total_penalty)}
    if bigquery_totals is not None:
        sources["BigQuery"] = bigquery_totals
    totals = {}
    for source, (tickets, breaches, penalty) in sources.items():
        breaches = int(breaches)
        compliance = Decimal(100) * (tickets - breaches) / tickets if tickets else Decimal(0)
        totals[source] = (tickets, breaches, compliance, penalty)

    labels = ("Total Tickets", "Total Breaches", "SLA Compliance %", "Total Penalty $")
    for idx, label in enumerate(labels):
        expected = totals["MySQL"][idx]
        for source, values in totals.items():
            if values[idx] != expected:
                raise AssertionError(f"{label} differs: MySQL {expected}, {source} {values[idx]}.")
        shown = f"{expected:,.2f}" if idx >= 2 else f"{expected:,}"
        print(f"{label}: {shown} | 0.00% variance ({', '.join(totals)})")


def upload_to_s3(env, export_date, csv_path, summary_path, brief):
    import boto3

    if not env.get("S3_BUCKET_NAME"):
        raise ValueError("Set S3_BUCKET_NAME before enabling S3.")
    access_key = env.get("AWS_ACCESS_KEY_ID")
    secret_key = env.get("AWS_SECRET_ACCESS_KEY")
    if bool(access_key) != bool(secret_key):
        raise ValueError("Set both AWS access keys or use your AWS profile.")
    s3 = boto3.client(
        "s3",
        region_name=env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or None,
        aws_access_key_id=access_key or None,
        aws_secret_access_key=secret_key or None,
        aws_session_token=env.get("AWS_SESSION_TOKEN") or None,
    )
    bucket = env["S3_BUCKET_NAME"]
    if brief.is_file():
        s3.upload_file(str(brief), bucket, f"briefs/morning_brief_{export_date}.html",
                       ExtraArgs={"ContentType": "text/html"})
    s3.upload_file(str(summary_path), bucket, "latest/high_risk_summary.json",
                   ExtraArgs={"ContentType": "application/json"})
    # The monitor checks the dated CSV as the signal that the drop is ready.
    s3.upload_file(str(csv_path), bucket, f"enriched/date={export_date}/enriched_tickets.csv",
                   ExtraArgs={"ContentType": "text/csv"})
    print("S3 upload finished.")


def copy_to_onedrive(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    for source in files:
        with NamedTemporaryFile(dir=folder, suffix=".tmp", delete=False) as file:
            temp_path = Path(file.name)
        try:
            copyfile(source, temp_path)
            temp_path.replace(folder / source.name)
        finally:
            temp_path.unlink(missing_ok=True)
    print("OneDrive files copied.")


def load_bigquery(env, dataset, tickets, clients, agents):
    from google.cloud import bigquery

    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", dataset):
        raise ValueError("BQ_DATASET must be a BigQuery dataset name.")
    credentials = env.get("GOOGLE_APPLICATION_CREDENTIALS")
    project = env.get("GCP_PROJECT_ID") or None
    if credentials:
        client = bigquery.Client.from_service_account_json(str(ROOT / credentials), project=project)
    else:
        client = bigquery.Client(project=project)

    sql = (ROOT / "sql" / "bigquery_warehouse.sql").read_text(encoding="utf-8")
    sql = sql.replace("ops_sla_dw", dataset)
    for statement in sql.split(";"):
        if statement.strip():
            client.query(statement).result()

    fact = tickets.drop(columns=["client_name", "contract_tier", "agent_name", "team_name"])
    for table_name, data in (
        ("dim_clients", clients), ("dim_agents", agents), ("fact_tickets_enriched", fact),
    ):
        table = client.get_table(f"{client.project}.{dataset}.{table_name}")
        job = bigquery.LoadJobConfig(
            schema=table.schema,
            create_disposition=bigquery.CreateDisposition.CREATE_NEVER,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        # Unpartitioned so BigQuery Sandbox doesn't expire historical 2023 dates.
        if table_name == "fact_tickets_enriched" and table.time_partitioning:
            raise ValueError("Replace the old partitioned BigQuery fact table before loading.")
        if table.clustering_fields:
            job.clustering_fields = table.clustering_fields
        client.load_table_from_dataframe(data, table.reference, job_config=job).result()

    fact_table = f"{client.project}.{dataset}.fact_tickets_enriched"
    rows = client.query(TOTALS_SQL.format(table=f"`{fact_table}`")).result()
    print("BigQuery tables loaded.")
    return tuple(next(iter(rows)))


def active_high_risk(tickets):
    closed = tickets["status"].str.casefold().isin(["closed", "resolved", "canceled", "cancelled"])
    return tickets.loc[
        tickets["escalation_risk"].eq("High") & tickets["sla_breached_any"].eq(1) & ~closed
    ]


def add_excel_table(sheet, data, name, formats):
    headers = list(data.columns)
    sheet.append(headers)
    clean = data.astype(object).where(data.notna(), None)
    for row in clean.itertuples(index=False, name=None):
        sheet.append(row)

    body_font = Font(name="Calibri", size=10)
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor=NAVY)
    stripe = PatternFill("solid", fgColor=GRAY)
    for column, cells in enumerate(sheet.columns):
        header = headers[column]
        number_format = formats.get(header)
        for cell in cells:
            if cell.row == 1:
                cell.font = header_font
                cell.fill = header_fill
                continue
            cell.font = body_font
            if cell.row % 2 == 0:
                cell.fill = stripe
            if isinstance(cell.value, str):
                cell.data_type = "s"
            if number_format:
                cell.number_format = number_format
        width = max(len(str(cell.value)) for cell in cells if cell.value is not None)
        sheet.column_dimensions[get_column_letter(column + 1)].width = min(width + 3, 65)

    end_column = get_column_letter(len(headers))
    sheet.add_table(Table(displayName=name, ref=f"A1:{end_column}{max(2, sheet.max_row)}"))
    sheet.freeze_panes = "A2"
    sheet.sheet_view.showGridLines = False


def build_excel_dashboard(tickets, clients, config, export_folder):
    """Build the Excel starter from the reconciled ticket snapshot."""
    workbook = Workbook()
    dashboard = workbook.active
    dashboard.title = "Executive_Dashboard"
    data = workbook.create_sheet("Enriched_Data")
    queue = workbook.create_sheet("High_Risk_Queue")
    settings = workbook.create_sheet("Config_&_AI_Eval")

    enriched = tickets.copy()
    enriched["sla_compliance"] = 1 - enriched["sla_breached_any"]
    enriched["ticket_month"] = enriched["created_at"].dt.strftime("%Y-%m")
    formats = {
        "created_at": "yyyy-mm-dd hh:mm", "created_date": "yyyy-mm-dd",
        "sla_penalty_usd": "$#,##0", "sla_compliance": "0.0%", "resolution_hours": "0.0",
    }
    add_excel_table(data, enriched, "tbl_Enriched_Tickets", formats)
    active = active_high_risk(tickets)[QUEUE_COLUMNS]
    add_excel_table(queue, active, "tbl_Active_High_Risk", formats)
    last_row = max(2, queue.max_row)
    queue.conditional_formatting.add(
        f"G2:G{last_row}", CellIsRule(operator="equal", formula=['"High"'],
                                     fill=PatternFill("solid", fgColor="FCE8C3")),
    )
    queue.conditional_formatting.add(
        f"H2:H{last_row}", CellIsRule(operator="equal", formula=["1"],
                                     fill=PatternFill("solid", fgColor="F4D7DA")),
    )

    settings.append(["Export folder", str(export_folder)])
    workbook.defined_names.add(DefinedName("Param_ExportFolder", attr_text="'Config_&_AI_Eval'!$B$1"))
    settings["A3"], settings["B3"] = "Setting", "Value"
    settings["A4"], settings["B4"] = "SLA target", config["sla_target_pct"] / 100
    settings["B4"].number_format = "0.0%"
    settings["A5"], settings["A6"] = "Eval sample size", "Eval mode"
    settings["D3"], settings["E3"], settings["F3"] = "Eval metric", "V1", "V2"
    report_path = OUTPUTS / "eval_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    settings["B5"], settings["B6"] = report.get("sample_size"), report.get("mode")
    for row, (label, key) in enumerate([
        ("Accuracy", "accuracy_pct"), ("Macro F1", "macro_f1_pct"),
        ("High-risk recall", "high_risk_recall_pct"),
    ], start=4):
        settings.cell(row, 4, label)
        for column, version in enumerate(("v1", "v2"), start=5):
            value = report.get(version, {}).get(key)
            if value is not None:
                cell = settings.cell(row, column, value / 100)
                cell.number_format = "0.0%"
    settings["K3"], settings["L3"] = "Contract tier", "Breach penalty"
    for row, (tier, rate) in enumerate(config["sla_penalty_usd"].items(), start=4):
        settings.cell(row, 11, tier)
        settings.cell(row, 12, rate).number_format = "$#,##0"

    # Keep the references when Power Query replaces the starter data table.
    refs = {}
    for column, name in enumerate(enriched.columns, start=1):
        letter = get_column_letter(column)
        refs[name] = f"Enriched_Data!{letter}:{letter}"
    ids = refs["ticket_id"]
    breaches = refs["sla_breached_any"]
    penalties = refs["sla_penalty_usd"]
    risk = refs["escalation_risk"]
    hours = refs["resolution_hours"]
    cards = [
        ("Total Tickets", f'=COUNTIFS({ids},">0")', "#,##0"),
        ("Total Breaches", f"=COUNTIFS({breaches},1)", "#,##0"),
        ("SLA Compliance", "=IFERROR(1-D4/A4,0)", "0.00%"),
        ("Total Penalty", f"=SUMIFS({penalties},{breaches},1)", "$#,##0.00"),
        ("High-Risk Breaches", f'=COUNTIFS({risk},"High",{breaches},1)', "#,##0"),
        ("Avg. Resolution (hrs)", f'=IFERROR(AVERAGEIFS({hours},{ids},">0",{hours},"<>"),0)', "0.0"),
    ]
    dashboard.merge_cells("A1:Q1")
    dashboard["A1"] = "Support SLA Dashboard"
    dashboard["A1"].font = Font(name="Calibri", size=20, color=NAVY, bold=True)
    dashboard.row_dimensions[1].height = 32
    dashboard.row_dimensions[3].height = 22
    dashboard.row_dimensions[4].height = 30
    dashboard.sheet_view.showGridLines = False
    for column in range(1, 18):
        dashboard.column_dimensions[get_column_letter(column)].width = 10
    for column, (label, formula, number_format) in zip(range(1, 18, 3), cards):
        for row, value in ((3, label), (4, formula)):
            dashboard.merge_cells(start_row=row, start_column=column, end_row=row, end_column=column + 1)
            cell = dashboard.cell(row, column, value)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.font = Font(name="Calibri", size=11 if row == 3 else 16, bold=True,
                             color="FFFFFF" if row == 3 else NAVY)
            cell.fill = PatternFill("solid", fgColor=NAVY if row == 3 else GRAY)
        dashboard.cell(4, column).number_format = number_format

    headers = {1: "Root cause", 2: "Breaches", 4: "Date", 5: "SLA compliance",
               6: "SLA target", 8: "Client", 9: "Penalty"}
    for column, label in headers.items():
        settings.cell(9, column, label)
    causes = [*config["root_cause"], "Untagged"]
    for row, cause in enumerate(causes, start=10):
        settings.cell(row, 1, cause)
        match = '""' if cause == "Untagged" else f"A{row}"
        settings.cell(row, 2, f'=COUNTIFS({refs["root_cause"]},{match},{breaches},1)')
    client_names = sorted(clients["client_name"].unique())
    for row, name in enumerate(client_names, start=10):
        settings.cell(row, 8, name)
        settings.cell(row, 9, f'=SUMIFS({penalties},{refs["client_name"]},H{row})').number_format = "$#,##0"
    dates = refs["created_date"]
    days = min(90, (tickets["created_date"].max() - tickets["created_date"].min()).days + 1) if len(tickets) else 0
    for row in range(10, 10 + max(1, days)):
        offset = 9 + days - row
        if days:
            settings.cell(row, 4, f"=MAX({dates})-{offset}").number_format = "yyyy-mm-dd"
            formula = f'=IFERROR(AVERAGEIFS({refs["sla_compliance"]},{dates},D{row}),"")'
            settings.cell(row, 5, formula).number_format = "0.0%"
            settings.cell(row, 6, '=_xlfn.XLOOKUP("SLA target",$A$4:$A$6,$B$4:$B$6)').number_format = "0.0%"

    root_chart = BarChart()
    root_chart.type = "bar"
    root_chart.x_axis.scaling.orientation = "maxMin"
    root_chart.y_axis.title = "Tickets"
    sla_chart = LineChart()
    sla_chart.x_axis = DateAxis(crossAx=100, numFmt="mmm d", majorUnit=14, majorTimeUnit="days")
    sla_chart.y_axis.crossAx = 500
    sla_chart.y_axis.numFmt = "0%"
    sla_chart.y_axis.scaling.min = 0
    sla_chart.y_axis.scaling.max = 1
    client_chart = BarChart()
    client_chart.y_axis.numFmt = "$#,##0"
    charts = [
        (root_chart, "Breaches by Root Cause", "A7", 1, 2, 2, len(causes)),
        (sla_chart, "Daily SLA % vs Target", "J7", 4, 5, 6, days),
        (client_chart, "Penalty $ by Client", "A24", 8, 9, 9, len(client_names)),
    ]
    for chart, title, anchor, category, start, end, count in charts:
        last = 9 + max(1, count)
        chart.title, chart.width, chart.height = title, 15, 8
        chart.add_data(Reference(settings, min_col=start, max_col=end, min_row=9, max_row=last),
                       titles_from_data=True)
        chart.set_categories(Reference(settings, min_col=category, min_row=10, max_row=last))
        if chart is sla_chart:
            chart.series[0].graphicalProperties.line.solidFill = NAVY
            chart.series[1].graphicalProperties.line.solidFill = "ABB4BE"
            chart.series[1].graphicalProperties.line.prstDash = "dash"
        else:
            chart.legend = None
            chart.series[0].graphicalProperties.solidFill = NAVY
        dashboard.add_chart(chart, anchor)

    settings.sheet_view.showGridLines = False
    for cells in settings.columns:
        width = max((len(str(cell.value)) for cell in cells if cell.value is not None
                     and cell.data_type != "f"), default=12) + 3
        settings.column_dimensions[cells[0].column_letter].width = min(65, max(14, width))
        for cell in cells:
            if cell.value is None:
                continue
            if cell.row in (3, 9) or cell.coordinate == "A1":
                cell.font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor=NAVY)
            else:
                cell.font = Font(name="Calibri", size=10)
                if cell.row % 2 == 0:
                    cell.fill = PatternFill("solid", fgColor=GRAY)

    BI_FOLDER.mkdir(exist_ok=True)
    destination = BI_FOLDER / "Ops_SLA_Dashboard.xlsx"
    with TemporaryDirectory(dir=BI_FOLDER) as folder:
        temp_path = Path(folder) / destination.name
        workbook.save(temp_path)
        temp_path.replace(destination)
    print(f"Saved Excel dashboard with {len(active):,} active high-risk breaches.")


def sync_google_sheet(env, tickets):
    import gspread

    sheet_id = env.get("GOOGLE_SHEET_ID")
    credentials = env.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not sheet_id or not credentials:
        raise ValueError("Set GOOGLE_SHEET_ID and GOOGLE_APPLICATION_CREDENTIALS before enabling Sheets.")
    client = gspread.service_account(filename=str(ROOT / credentials))
    book = client.open_by_key(sheet_id)

    columns = [name for name in QUEUE_COLUMNS if name != "one_line_summary"]
    queue = active_high_risk(tickets).sort_values(
        ["created_date", "sla_penalty_usd", "ticket_id"], ascending=[False, False, True]
    ).head(300)
    tracker = [[*columns, "Manager_Status", "Notes"]]
    for row in queue[columns].itertuples(index=False, name=None):
        rows = list(row)
        rows[1] = rows[1].isoformat()
        rows[8] = float(rows[8])
        tracker.append([*rows, "", ""])

    daily = tickets.groupby("created_date", sort=True).agg(
        total_tickets=("ticket_id", "size"),
        total_breaches=("sla_breached_any", "sum"),
        total_penalty_usd=("sla_penalty_usd", "sum"),
    ).tail(90)
    kpis = [["ticket_date", "total_tickets", "total_breaches", "sla_compliance", "total_penalty_usd"]]
    for day, count, breaches, penalty in daily.itertuples():
        kpis.append([day.isoformat(), count, breaches, (count - breaches) / count, float(penalty)])

    for title, values in (("High_Risk_Action_Tracker", tracker), ("Daily_KPI_Summary", kpis)):
        width = len(values[0])
        try:
            sheet = book.worksheet(title)
        except gspread.WorksheetNotFound:
            sheet = book.add_worksheet(title=title, rows=301, cols=width)
        previous = sheet.get_all_values()
        if title == "High_Risk_Action_Tracker" and previous and previous[0] == values[0]:
            notes = {row[0]: (row[width - 2:] + ["", ""])[:2] for row in previous[1:] if row}
            for row in values[1:]:
                row[-2:] = notes.get(str(row[0]), ["", ""])
        # Clear any rows left from the previous run in the same update.
        values.extend([[""] * width for _ in range(len(previous) - len(values))])
        if sheet.row_count < len(values) or sheet.col_count < width:
            sheet.resize(rows=max(sheet.row_count, len(values)), cols=max(sheet.col_count, width))
        sheet.update(values=values, range_name="A1", raw=True)
        sheet.freeze(rows=1)
        sheet.format("A1:" + get_column_letter(width) + "1", {"textFormat": {"bold": True}})
        if title == "Daily_KPI_Summary":
            sheet.format("D2:D", {"numberFormat": {"type": "PERCENT", "pattern": "0.00%"}})
            sheet.format("E2:E", {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}})
        else:
            sheet.format("I2:I", {"numberFormat": {"type": "CURRENCY", "pattern": "$#,##0.00"}})
    print(f"Google Sheets updated with {len(queue):,} active high-risk breaches and {len(daily):,} daily totals.")


def main():
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    env = {**dotenv_values(ROOT / ".env"), **os.environ}
    if any(not env.get(key) for key in ("MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD", "MYSQL_DB")):
        raise SystemExit("MySQL settings are missing from .env.")

    tickets, clients, agents, mysql_totals = read_mysql(env, config)
    export_date = date.today().isoformat()
    csv_path, summary_path, workbook_path = write_exports(tickets, export_date)
    brief = OUTPUTS / "morning_brief_latest.html"
    bigquery_totals = None
    if config.get("enable_bigquery"):
        dataset = env.get("BQ_DATASET") or config["bq_dataset"]
        bigquery_totals = load_bigquery(env, dataset, tickets, clients, agents)
    else:
        print("BigQuery disabled in config.yaml.")
    reconcile_totals(mysql_totals, csv_path, bigquery_totals)

    onedrive_folder = (env.get("ONEDRIVE_EXPORT_DIR") or "").strip()
    export_folder = Path(onedrive_folder).expanduser() if onedrive_folder else OUTPUTS
    build_excel_dashboard(tickets, clients, config, export_folder)

    if config.get("enable_s3"):
        upload_to_s3(env, export_date, csv_path, summary_path, brief)
    else:
        print("S3 disabled in config.yaml.")
    if onedrive_folder:
        files = [csv_path, summary_path]
        if brief.is_file():
            files.append(brief)
        copy_to_onedrive(Path(onedrive_folder).expanduser(), [*files, workbook_path])
    else:
        print("OneDrive skipped. ONEDRIVE_EXPORT_DIR is not set.")
    if config.get("enable_sheets"):
        sync_google_sheet(env, tickets)
    else:
        print("Google Sheets disabled in config.yaml.")


if __name__ == "__main__":
    main()
