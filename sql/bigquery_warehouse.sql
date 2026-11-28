CREATE SCHEMA IF NOT EXISTS `ops_sla_dw`;

CREATE TABLE IF NOT EXISTS `ops_sla_dw.dim_clients` (
    client_id INT64 NOT NULL,
    client_name STRING NOT NULL,
    contract_tier STRING NOT NULL,
    breach_penalty_usd NUMERIC NOT NULL
);

CREATE TABLE IF NOT EXISTS `ops_sla_dw.dim_agents` (
    agent_id INT64 NOT NULL,
    agent_name STRING NOT NULL,
    team_name STRING NOT NULL
);

-- Unpartitioned so BigQuery Sandbox doesn't expire historical 2023 dates.
CREATE TABLE IF NOT EXISTS `ops_sla_dw.fact_tickets_enriched` (
    ticket_id INT64 NOT NULL,
    created_at DATETIME NOT NULL,
    created_date DATE NOT NULL,
    client_id INT64 NOT NULL,
    agent_id INT64 NOT NULL,
    priority STRING NOT NULL,
    status STRING NOT NULL,
    channel STRING NOT NULL,
    ticket_type STRING NOT NULL,
    frt_mins INT64,
    resolution_hours FLOAT64,
    sla_breached_any INT64 NOT NULL,
    breach_overrun_mins INT64 NOT NULL,
    sla_penalty_usd NUMERIC NOT NULL,
    csat_score INT64,
    root_cause STRING,
    sentiment STRING,
    escalation_risk STRING,
    controllable_by STRING,
    one_line_summary STRING
)
CLUSTER BY client_id, root_cause;

-- Keep one row per ticket so Looker filters apply before calculating SLA rates.
CREATE OR REPLACE VIEW `ops_sla_dw.vw_looker_sla_overview` AS
SELECT
    t.ticket_id, t.created_date AS ticket_date, t.client_id, c.client_name, c.contract_tier,
    t.agent_id, a.agent_name, a.team_name, t.priority, t.status, t.channel, t.ticket_type,
    t.frt_mins, t.resolution_hours, t.csat_score, t.root_cause, t.sentiment,
    t.escalation_risk, t.controllable_by,
    1 AS total_tickets,
    t.sla_breached_any AS total_breaches,
    1 - t.sla_breached_any AS sla_compliant,
    t.sla_penalty_usd AS total_penalty_usd,
    IF(t.sentiment = 'High Churn Risk', 1, 0) AS high_churn_count
FROM `ops_sla_dw.fact_tickets_enriched` t
LEFT JOIN `ops_sla_dw.dim_clients` c ON t.client_id = c.client_id
LEFT JOIN `ops_sla_dw.dim_agents` a ON t.agent_id = a.agent_id;

-- Show which breach causes contribute the most penalty dollars by date and client.
CREATE OR REPLACE VIEW `ops_sla_dw.vw_looker_root_cause_exposure` AS
SELECT
    ticket_date, client_id, client_name, contract_tier,
    COALESCE(root_cause, 'Untagged') AS root_cause, escalation_risk, controllable_by,
    COUNT(*) AS total_breaches,
    COUNTIF(escalation_risk = 'High') AS high_risk_count,
    SUM(total_penalty_usd) AS total_penalty_usd
FROM `ops_sla_dw.vw_looker_sla_overview`
WHERE total_breaches = 1
GROUP BY ticket_date, client_id, client_name, contract_tier, root_cause, escalation_risk, controllable_by;
