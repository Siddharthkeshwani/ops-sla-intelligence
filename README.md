# Operations and Customer Support SLA Intelligence

## What Problem This Solves

Support teams can see ticket counts in MySQL, but the reason for a breach often sits in free text.

This project joins ticket, client, agent, and SLA data, then adds labels for root cause, sentiment, and escalation risk.

It creates daily exports and Excel reporting from the same SQL totals used for reconciliation.

The project uses a 90-day sample with a historical baseline and a separate Day 90 demo.

## Architecture

```text
Ticket CSV
    |
    v
01_prep_and_load_mysql.py ----> MySQL tickets, clients, agents, and SLA views
                                      |
                                      v
02_ai_enrich_and_eval.py -----> PII masking, ticket labels, 50-row prompt check
                                      |
                                      v
03_sync_cloud_and_bi.py ------> CSV, Excel, BigQuery, Google Sheets
                                |                      |
                                v                      v
                            AWS S3 + OneDrive     Looker Studio
                                |
                                v
                        EventBridge + Lambda
```

`pipeline/run_all.py` runs the historical, daily, and demo paths. The daily path also saves an email preview and can send it through configured Gmail or Teams settings.

## Tech Stack

- MySQL OLTP stores normalized tickets and calculates SLA breaches and penalties.
- Google BigQuery OLAP holds client and agent dimensions, an enriched ticket table, and reporting views.
- Python and pandas prepare, check, and export the ticket data.
- Gemini or Groq can label masked ticket notes. Mock mode uses local rules.
- AWS S3 stores dated exports. OneDrive receives files for Excel and Power Automate.
- Excel Power Query reads the export folder. Google Sheets holds an action tracker. Looker Studio reads the BigQuery views.
- Power Automate sends Microsoft 365 alerts. EventBridge starts the AWS Lambda monitor. Windows Task Scheduler starts the local daily run.

## Repo Layout

```text
.env.example
config.yaml
requirements.txt
README.md
sql/
  mysql_setup_and_views.sql
  bigquery_warehouse.sql
pipeline/
  01_prep_and_load_mysql.py
  02_ai_enrich_and_eval.py
  03_sync_cloud_and_bi.py
  run_all.py
cloud/
  lambda_s3_monitor.py
bi_and_automation/
  setup_guides.md
  Ops_SLA_Dashboard.xlsx
tests/
  test_pipeline.py
```

`data/` and `outputs/` hold runtime files. They are not core project files.

## How to Run

Set MySQL access in `.env` and install the packages from `requirements.txt`.

Run all commands from the project folder. Add `--mock-llm` to use local tagging rules without Gemini or Groq.

```powershell
python pipeline/run_all.py --mode historical --mock-llm
python pipeline/run_all.py --mode daily --mock-llm
python pipeline/run_all.py --mode demo --mock-llm
```

Historical mode reloads Days 1 through 89 and removes Day 90 demo tickets and their tags.

Daily mode tags the waiting queue, writes the brief and exports, and saves an email preview.

Demo mode adds the 94 Day 90 tickets once, then prints the before and after SLA totals.

Run the focused checks with `pytest -v`.

Set `enable_s3`, `enable_bigquery`, or `enable_sheets` in `config.yaml` after adding the matching credentials to `.env`.

## Verified Results

The historical export contains **8,375 tickets**. Adding Day 90 brings the total to **8,469**.

The original enrichment queue contained **2,167 tickets**, a **74.13% reduction** from the full 8,375-ticket set.

Overall SLA compliance changed from **84.18%** to **83.99%**. Penalties changed from **$107,760.00** to **$109,965.00**.

Client B's SLA compliance changed from **83.16%** to **81.14%**. Day 90 added **27 breaches across 32 Client B tickets** and **$2,025.00** in penalties.

MySQL and the exported CSV reconciled with **0.00% variance** for ticket counts, breach counts, SLA compliance, and penalty dollars.

The current pytest suite passes **12/12 checks**.

On the 50-row live evaluation with Groq's `openai/gpt-oss-20b`, accuracy rose from **84.00% (V1)** to **96.00% (V2)**. High-risk recall rose from **80.00%** to **100.00%**, and macro-F1 rose from **82.26%** to **96.04%**. The same 50 rows were used to review misses and rerun the prompts.

## Dashboard & Setup Links

See [setup guides](bi_and_automation/setup_guides.md) for Excel, Google Sheets, Looker Studio, alerting, and schedules.

Live Looker Studio report: `https://datastudio.google.com/reporting/8cc4098a-69e1-490d-99db-b83d0ef02dc3`
