# BI and daily run setup

## Excel desktop

1. Run the sync script and open `Ops_SLA_Dashboard.xlsx` in Excel for Microsoft 365 or Excel 2021 or later. Save a separate working copy before setting up Power Query and pivots. The script rebuilds the starter workbook each run.
2. On `Config_&_AI_Eval`, set `Param_ExportFolder` (cell B1) to the local `outputs` folder or your synced OneDrive export folder. Use a folder path your Windows account can open.
3. On `Enriched_Data`, click the starter table, choose **Table Design > Convert to Range**, then clear the contents of that sheet without deleting the sheet. The dashboard formulas refer to its columns.
4. Choose **Data > Get Data > From Other Sources > Blank Query**. Open **Advanced Editor**, paste the query below, and name it `EnrichedTickets`. Use **Close & Load To > Table > Existing worksheet** and select `Enriched_Data!$A$1`. Keep the column order. [Power Query loading steps](https://support.microsoft.com/en-us/excel/create-load-or-edit-a-query-in-excel-power-query)

~~~powerquery
let
    FolderPath = Excel.CurrentWorkbook(){[Name="Param_ExportFolder"]}[Content]{0}[Column1],
    Files = Folder.Contents(FolderPath),
    Exports = Table.SelectRows(Files, each
        [Extension] = ".csv" and Text.StartsWith([Name], "enriched_tickets_")
        and Text.Length([Name]) = Text.Length("enriched_tickets_2026-01-01.csv")),
    Sorted = Table.Sort(Exports, {{"Name", Order.Descending}}),
    Latest = if Table.IsEmpty(Sorted) then error "No dated ticket export in this folder."
             else Sorted{0}[Content],
    Csv = Csv.Document(Latest, [Delimiter=",", Encoding=65001, QuoteStyle=QuoteStyle.Csv]),
    Headers = Table.PromoteHeaders(Csv, [PromoteAllScalars=true]),
    BlankNumbers = Table.ReplaceValue(Headers, "", null, Replacer.ReplaceValue,
        {"frt_mins", "resolution_hours", "csat_score"}),
    Typed = Table.TransformColumnTypes(BlankNumbers, {
        {"ticket_id", Int64.Type}, {"created_at", type datetime}, {"created_date", type date},
        {"client_id", Int64.Type}, {"agent_id", Int64.Type}, {"frt_mins", Int64.Type},
        {"resolution_hours", type number}, {"sla_breached_any", Int64.Type},
        {"breach_overrun_mins", Int64.Type}, {"sla_penalty_usd", Currency.Type},
        {"csat_score", Int64.Type}
    }, "en-US"),
    Tickets = Table.Distinct(Typed, {"ticket_id"}),
    Compliance = Table.AddColumn(Tickets, "sla_compliance", each 1 - [sla_breached_any], type number),
    Month = Table.AddColumn(Compliance, "ticket_month", each Date.ToText([created_date], "yyyy-MM"), type text)
in
    Month
~~~

5. Format `sla_penalty_usd` as currency and `sla_compliance` as a percentage. Select the loaded table and choose **Insert > PivotTable**. Use `root_cause` in Rows and Sum of `sla_breached_any` in Values. Copy the pivot for a client view with `client_name` in Rows and Sum of `sla_penalty_usd` in Values.
6. Select a pivot and choose **PivotTable Analyze > Insert Slicer**. Select `client_name`, `ticket_month`, `root_cause`, and `escalation_risk`. For each slicer, use **Report Connections** to tick both pivots. Slicers control those pivots. The starter KPI cards and charts show the full export.
7. Use **Data > Refresh All** after each drop. Wait for the query to finish and refresh the pivots again if they still show the previous snapshot. If Power Query imported only a connection, use **Queries & Connections > Load To** to place the table. [PivotTable and slicer setup](https://support.microsoft.com/en-us/excel/create-and-share-a-dashboard-with-excel-and-microsoft-groups)

## Google Sheets

1. Enable the Google Sheets API in the service account's Google Cloud project. Keep the account's JSON key in the path set by `GOOGLE_APPLICATION_CREDENTIALS`.
2. Create a spreadsheet named `Ops_SLA_Live_Tracker`. Copy the spreadsheet ID between `/d/` and `/edit` in its URL into `GOOGLE_SHEET_ID`.
3. In Sheets, click **Share** and add the key's `client_email` as an **Editor**. If the sync returns 403, check that this exact email has Editor access and that the Sheets API is enabled. [Google service-account sharing](https://developers.google.com/workspace/guides/create-credentials#service-account)
4. Set `enable_sheets: true` in `config.yaml` and run `python pipeline/03_sync_cloud_and_bi.py`. The sync creates `High_Risk_Action_Tracker` and `Daily_KPI_Summary` if needed. Enter `Manager_Status` and `Notes` in the tracker. The sync keeps these edits for tickets that are still listed.

## Looker Studio

1. Run the sync with `enable_bigquery: true`. In Looker Studio, choose **Create > Report > BigQuery**. Pick your project, `ops_sla_dw`, and `vw_looker_sla_overview`. The connector needs a Cloud project with billing enabled. [BigQuery connector](https://docs.cloud.google.com/data-studio/connect-to-google-bigquery)
2. Add scorecards for Sum of `total_tickets`, Average of `sla_compliant` formatted as a percentage, Sum of `total_penalty_usd`, Sum of `high_churn_count`, and Average of `resolution_hours`.
3. Use `ticket_date` for the time series and Average of `sla_compliant` for the metric. Add a 90% reference line. Add a horizontal chart for penalties by `root_cause` and a table grouped by `client_name` with tickets, breaches, compliance, and penalties.
4. Add a date range control and dropdowns for `client_name` and `escalation_risk`. Test the filters before sharing. Keep ticket reporting restricted to intended viewers.
5. Sandbox can run the batch load without billing, but tables, views, and partitions expire after 60 days. A billing-enabled project can use the Free Tier's 1 TiB of queries and 10 GiB of storage per month. Check expiration settings if you upgraded from Sandbox. [Sandbox limits](https://docs.cloud.google.com/bigquery/docs/sandbox) and [BigQuery Free Tier](https://docs.cloud.google.com/free/docs/free-cloud-features#bigquery).

## Power Automate

Use a work or school account with OneDrive for Business, Excel Online (Business), and Office 365 Outlook or Teams. Run the local sync once so the workbook and brief already exist.

1. Create an automated cloud flow with **OneDrive for Business > When a file is modified (properties only)**. Select the synced export folder and add a filename condition for `high_risk_breaches_latest.xlsx`. Test a second pipeline run to check that OneDrive sees the replacement as a modification. [OneDrive trigger reference](https://learn.microsoft.com/en-us/connectors/onedriveforbusinessconnector/)
2. Add **Delay** for 15 seconds so OneDrive has time to finish syncing.
3. Add **Excel Online (Business) > List rows present in a table**. Use the trigger's file ID, enter `tbl_HighRisk_Breaches` as the table, and turn on pagination with a threshold above the expected row count. The action otherwise returns up to 256 rows. [Excel connector reference](https://learn.microsoft.com/en-us/connectors/excelonlinebusiness/)
4. Add **Filter array** using the Excel action's `value` array. Keep rows where `escalation_risk` is `High`, then pass the filtered array to **Create HTML table**.
5. Use **OneDrive for Business > Get file content using path** on `morning_brief_latest.html` in the same folder. If the action returns a base64 `$content` field, convert it with `base64ToString()` before adding it to the message body.
6. Add **Office 365 Outlook > Send an email (V2)** with the brief, the HTML table, and links to the workbook and Looker report. For Teams, post the brief and workbook link to the agreed channel. Test using your own address or a test channel first.

## Windows Task Scheduler

After the daily runner is available, create a task with a **Daily** trigger at **8:30 AM IST** on the Windows computer. Under **Actions > Start a program**, use the full path to `.venv\Scripts\python.exe` as the program, `pipeline\run_all.py --mode daily` as arguments, and the repo folder as **Start in**. Run the task under the account that can reach MySQL and sync OneDrive. Right-click **Run**, check the result in Task Scheduler, and confirm a new dated CSV appears. [Task Scheduler daily trigger](https://learn.microsoft.com/en-us/windows/win32/taskschd/starting-an-executable-daily)

## EventBridge and Lambda

Deploy `cloud/lambda_s3_monitor.py` as `lambda_s3_monitor.py` in a Python 3.12 Lambda function. Set the handler to `lambda_s3_monitor.lambda_handler`. Lambda includes Boto3. [Lambda Python runtime](https://docs.aws.amazon.com/lambda/latest/dg/lambda-python.html)

| Environment variable | Value |
| --- | --- |
| `S3_BUCKET_NAME` | Bucket that receives the daily exports. |
| `SNS_TOPIC_ARN` | Optional. Topic to receive status and alert messages. Confirm the recipient's subscription. |
| `HIGH_RISK_THRESHOLD` | Optional. High-risk breach count that triggers a spike alert. Defaults to `5`. |
| `LOOKER_DASHBOARD_URL` | Optional. Report link included in spike alerts. |

Give the Lambda role `s3:GetObject` for `enriched/*` and `latest/high_risk_summary.json` and `s3:ListBucket` for the export bucket. S3 needs the bucket permission to return a 404 for a missing object. If SNS is set, give the role `sns:Publish` on the topic. Test with `{"date": "YYYY-MM-DD"}` using the date in the current summary for a present drop, then a date with no CSV for a missing drop. [S3 HeadObject permissions](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/head_object.html)

In **EventBridge Scheduler**, create a recurring schedule with `cron(15 3 * * ? *)`, time zone `UTC`, and **Flexible time window** off. Select the Lambda monitor as the target and give the scheduler role permission to invoke it. Check the Lambda logs after the first **8:45 AM IST** run. [EventBridge scheduling](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html)
