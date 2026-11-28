import csv
import io
import json
from decimal import Decimal
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError
from pydantic import ValidationError


ROOT = Path(__file__).resolve().parents[1]


def load_script(path):
    spec = spec_from_file_location(Path(path).stem, ROOT / path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


enrich = load_script("pipeline/02_ai_enrich_and_eval.py")
sync = load_script("pipeline/03_sync_cloud_and_bi.py")
monitor = load_script("cloud/lambda_s3_monitor.py")


def test_pii_is_redacted():
    private = ("Asha Rao", "asha.rao@example.com", "+1-202-555-0198", "ORD-85642", "4111 1111 1111 1111")
    clean, count = enrich.mask_pii("Contact " + ", ".join(private), private[0])
    assert count == len(private)
    assert all(value.casefold() not in clean.casefold() for value in (*private, "Asha", "Rao"))
    assert not any(pattern.search(clean) for pattern in
                   (enrich.EMAIL_RE, enrich.PHONE_RE, enrich.ID_RE, enrich.CARD_RE))
    assert {"[CUSTOMER]", "[EMAIL]", "[PHONE]", "[ID]"} <= set(clean.replace(",", "").split())


@pytest.mark.parametrize("field", ["root_cause", "sentiment", "escalation_risk", "controllable_by"])
def test_ticket_tag_rejects_invalid_label(field):
    tag = {
        "root_cause": "Billing & Invoicing", "sentiment": "Neutral",
        "escalation_risk": "High", "controllable_by": "Billing",
        "one_line_summary": "The customer disputed a charge.",
    }
    assert enrich.TicketTag.model_validate(tag).root_cause == "Billing & Invoicing"
    with pytest.raises(ValidationError) as error:
        enrich.TicketTag.model_validate({**tag, field: "invented label"})
    assert error.value.errors()[0]["loc"] == (field,)


def test_reconciliation_checks_exact_totals(tmp_path, capsys):
    path = tmp_path / "tickets.csv"
    with path.open("w", newline="", encoding="utf-8") as file:
        csv.writer(file).writerows([("sla_breached_any", "sla_penalty_usd"), (0, "0.00"), (1, "150.00")])
    baseline = (2, 1, Decimal("150.00"))
    sync.reconcile_totals(baseline, path, baseline)
    assert capsys.readouterr().out.count("0.00% variance (MySQL, CSV, BigQuery)") == 4
    path.write_text(path.read_text().replace("150.00", "150.01"), encoding="utf-8")
    with pytest.raises(AssertionError, match=r"Total Penalty \$ differs"):
        sync.reconcile_totals(baseline, path)


@pytest.mark.parametrize("fake", ["99.99%", "$999,999.00"])
def test_brief_rejects_unverified_figures(fake):
    kpis = {
        "date": "2023-06-02", "lookback_days": 7, "tickets": 94, "breaches": 28,
        "sla_today": "70.21%", "sla_prior_7_days": "84.00%",
        "penalty_today": "$2,100.00", "avg_daily_penalty_prior_7_days": "$1,100.00",
    }
    bullets = ["94 tickets had 28 breaches.", "Compliance was 70.21%.",
               "The prior 7 days were at 84.00%.", "Penalties were $2,100.00 versus $1,100.00."]
    assert enrich.verify_brief({"bullets": bullets}, kpis) == bullets
    bullets[-1] += f" Another reported figure was {fake}."
    with pytest.raises(ValueError, match="unverified"):
        enrich.verify_brief({"bullets": bullets}, kpis)


@pytest.mark.parametrize(
    "count, error, title",
    [(4, None, "Daily SLA Pipeline OK"), (5, None, "Cloud SLA Spike Alert"),
     (0, "404", "Pipeline Missed Daily Drop"), (0, "403", None)],
)
def test_lambda_monitor(monkeypatch, count, error, title):
    day, topic = "2023-06-02", "arn:aws:sns:us-east-1:123456789012:sla"
    url = "https://example.com/report"
    for key, value in {
        "S3_BUCKET_NAME": "sla-test", "SNS_TOPIC_ARN": topic,
        "HIGH_RISK_THRESHOLD": "5", "LOOKER_DASHBOARD_URL": url,
    }.items():
        monkeypatch.setenv(key, value)
    s3, sns = Mock(), Mock()
    s3.exceptions.ClientError = ClientError
    if error:
        s3.head_object.side_effect = ClientError({"Error": {"Code": error}}, "HeadObject")
    body = io.BytesIO(json.dumps({
        "date": day, "high_risk_count": count,
        "top_root_cause": "Billing & Invoicing", "penalty_usd": 375.00,
    }).encode())
    s3.get_object.return_value = {"Body": body}
    monkeypatch.setattr(monitor.boto3, "client", {"s3": s3, "sns": sns}.__getitem__)

    if error == "403":
        with pytest.raises(ClientError, match="403"):
            monitor.lambda_handler({"date": day}, None)
        sns.publish.assert_not_called()
    else:
        result = monitor.lambda_handler({"date": day}, None)
        assert result["statusCode"] == 200 and result["body"].startswith(title)
        sns.publish.assert_called_once_with(TopicArn=topic, Subject=f"{title} ({day})", Message=result["body"])
        if count == 5:
            assert all(text in result["body"] for text in ("5", "Billing & Invoicing", "$375.00", url))

    s3.head_object.assert_called_once_with(Bucket="sla-test", Key=f"enriched/date={day}/enriched_tickets.csv")
    if error:
        s3.get_object.assert_not_called()
    else:
        s3.get_object.assert_called_once_with(Bucket="sla-test", Key="latest/high_risk_summary.json")
        assert body.closed
