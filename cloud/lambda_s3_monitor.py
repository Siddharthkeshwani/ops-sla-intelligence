import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import boto3


IST = timezone(timedelta(hours=5, minutes=30))
SUMMARY_KEY = "latest/high_risk_summary.json"


def lambda_handler(event, context):
    bucket = os.environ["S3_BUCKET_NAME"]
    topic = os.getenv("SNS_TOPIC_ARN")
    threshold = int(os.getenv("HIGH_RISK_THRESHOLD", "5"))
    dashboard_url = os.getenv("LOOKER_DASHBOARD_URL")

    run_date = datetime.now(IST).date()
    if event and "date" in event:
        run_date = date.fromisoformat(event["date"])

    key = f"enriched/date={run_date}/enriched_tickets.csv"
    s3 = boto3.client("s3")
    try:
        s3.head_object(Bucket=bucket, Key=key)
        key = SUMMARY_KEY
        response = s3.get_object(Bucket=bucket, Key=key)
        with response["Body"] as body:
            summary = json.load(body, parse_float=Decimal)
    except s3.exceptions.ClientError as exc:
        if exc.response["Error"]["Code"] not in ("404", "NoSuchKey", "NotFound"):
            raise
        title = "Pipeline Missed Daily Drop"
        msg = f"{title} ({run_date}). Missing s3://{bucket}/{key}."
    else:
        if summary["date"] != run_date.isoformat():
            raise ValueError(f"Summary date {summary['date']} does not match {run_date}.")

        count = summary["high_risk_count"]
        if count >= threshold:
            title = "Cloud SLA Spike Alert"
            cause = summary["top_root_cause"] or "Uncategorized"
            penalty = summary["penalty_usd"]
            msg = (
                f"{title} ({run_date}). High-risk breaches: {count}. "
                f"Top root cause: {cause}. Penalty exposure: ${penalty:,.2f}."
            )
            if dashboard_url:
                msg += f" Looker dashboard: {dashboard_url}"
        else:
            title = "Daily SLA Pipeline OK"
            msg = f"{title} ({run_date}). High-risk breaches: {count}."

    print(msg)
    if topic:
        sns = boto3.client("sns")
        sns.publish(TopicArn=topic, Subject=f"{title} ({run_date})", Message=msg)
    return {"statusCode": 200, "body": msg}
