CREATE TABLE IF NOT EXISTS clients (
    client_id TINYINT UNSIGNED PRIMARY KEY,
    client_name VARCHAR(50) NOT NULL,
    contract_tier ENUM('Premium', 'Standard', 'Basic') NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    agent_id TINYINT UNSIGNED PRIMARY KEY,
    agent_name VARCHAR(50) NOT NULL,
    team_name VARCHAR(30) NOT NULL
);

CREATE TABLE IF NOT EXISTS sla_policies (
    policy_id TINYINT UNSIGNED PRIMARY KEY,
    contract_tier ENUM('Premium', 'Standard', 'Basic') NOT NULL,
    priority ENUM('Critical', 'High', 'Medium', 'Low') NOT NULL,
    frt_target_mins SMALLINT NOT NULL,
    resolution_target_hours SMALLINT NOT NULL,
    breach_penalty_usd DECIMAL(8, 2) NOT NULL,
    UNIQUE (contract_tier, priority)
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id INT UNSIGNED PRIMARY KEY,
    client_id TINYINT UNSIGNED NOT NULL,
    agent_id TINYINT UNSIGNED NOT NULL,
    policy_id TINYINT UNSIGNED NOT NULL,
    customer_name VARCHAR(120) NOT NULL,
    ticket_type VARCHAR(30) NOT NULL,
    subject VARCHAR(120) NOT NULL,
    ticket_notes TEXT NOT NULL,
    status VARCHAR(35) NOT NULL,
    channel VARCHAR(20) NOT NULL,
    created_at DATETIME NOT NULL,
    first_response_at DATETIME,
    resolved_at DATETIME,
    csat_score TINYINT UNSIGNED,
    FOREIGN KEY (client_id) REFERENCES clients (client_id),
    FOREIGN KEY (agent_id) REFERENCES agents (agent_id),
    FOREIGN KEY (policy_id) REFERENCES sla_policies (policy_id),
    CHECK (first_response_at >= created_at),
    CHECK (resolved_at IS NULL OR (first_response_at IS NOT NULL AND resolved_at >= first_response_at)),
    CHECK (csat_score BETWEEN 1 AND 5)
);

CREATE TABLE IF NOT EXISTS ticket_ai_enrichment (
    ticket_id INT UNSIGNED PRIMARY KEY,
    root_cause VARCHAR(40) NOT NULL,
    sentiment VARCHAR(20) NOT NULL,
    escalation_risk VARCHAR(10) NOT NULL,
    controllable_by VARCHAR(20) NOT NULL,
    one_line_summary VARCHAR(150) NOT NULL,
    tag_source ENUM('live', 'mock') NOT NULL DEFAULT 'live',
    tagged_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (ticket_id) REFERENCES tickets (ticket_id)
);

-- Charge once per ticket when a recorded response or resolution misses its target.
CREATE OR REPLACE VIEW vw_ticket_sla_master AS
WITH elapsed AS (
    SELECT
        t.ticket_id, t.client_id, c.client_name, c.contract_tier,
        t.agent_id, a.agent_name, a.team_name, t.policy_id, s.priority,
        t.customer_name, t.ticket_type, t.subject, t.ticket_notes, t.status, t.channel,
        t.created_at, t.first_response_at, t.resolved_at, t.csat_score,
        s.frt_target_mins, s.resolution_target_hours, s.breach_penalty_usd,
        TIMESTAMPDIFF(MINUTE, t.created_at, t.first_response_at) AS frt_mins,
        TIMESTAMPDIFF(MINUTE, t.created_at, t.resolved_at) / 60.0 AS resolution_hours,
        COALESCE(TIMESTAMPDIFF(MINUTE, t.created_at, t.first_response_at) - s.frt_target_mins, 0)
            AS frt_overrun,
        COALESCE(TIMESTAMPDIFF(MINUTE, t.created_at, t.resolved_at) - s.resolution_target_hours * 60, 0)
            AS resolution_overrun,
        ai.root_cause, ai.sentiment, ai.escalation_risk, ai.controllable_by, ai.one_line_summary
    FROM tickets t
    JOIN clients c ON c.client_id = t.client_id
    JOIN agents a ON a.agent_id = t.agent_id
    JOIN sla_policies s ON s.policy_id = t.policy_id
    LEFT JOIN ticket_ai_enrichment ai ON ai.ticket_id = t.ticket_id
)
SELECT
    ticket_id, client_id, client_name, contract_tier, agent_id, agent_name, team_name,
    policy_id, priority, customer_name, ticket_type, subject, ticket_notes, status, channel,
    created_at, first_response_at, resolved_at, csat_score, frt_target_mins, resolution_target_hours,
    frt_mins, resolution_hours,
    CASE WHEN GREATEST(frt_overrun, resolution_overrun) > 0 THEN 1 ELSE 0 END AS sla_breached_any,
    GREATEST(frt_overrun, resolution_overrun, 0) AS breach_overrun_mins,
    CASE WHEN GREATEST(frt_overrun, resolution_overrun) > 0 THEN breach_penalty_usd ELSE 0 END
        AS sla_penalty_usd,
    root_cause, sentiment, escalation_risk, controllable_by, one_line_summary
FROM elapsed;

-- Pick untagged breaches and tickets with low satisfaction.
CREATE OR REPLACE VIEW vw_ai_queue AS
SELECT v.*
FROM vw_ticket_sla_master v
LEFT JOIN ticket_ai_enrichment ai ON ai.ticket_id = v.ticket_id
WHERE ai.ticket_id IS NULL
    AND (v.sla_breached_any = 1 OR v.csat_score <= 2 OR (v.priority = 'Critical' AND v.csat_score <= 3));

-- Rank each agent by SLA compliance within their team.
CREATE OR REPLACE VIEW vw_agent_rankings AS
WITH agent_totals AS (
    SELECT agent_id, agent_name, team_name, COUNT(*) AS total_tickets,
        SUM(sla_breached_any) AS total_breaches,
        100.0 * (COUNT(*) - SUM(sla_breached_any)) / COUNT(*) AS sla_compliance_pct
    FROM vw_ticket_sla_master
    GROUP BY agent_id, agent_name, team_name
)
SELECT agent_id, agent_name, team_name, total_tickets, total_breaches,
    ROUND(sla_compliance_pct, 2) AS sla_compliance_pct,
    DENSE_RANK() OVER (PARTITION BY team_name ORDER BY sla_compliance_pct DESC) AS sla_rank
FROM agent_totals;

-- Compare each day's breach rate with the previous day and the seven-day average.
CREATE OR REPLACE VIEW vw_daily_sla_trends AS
WITH daily AS (
    SELECT DATE(created_at) AS ticket_date, COUNT(*) AS total_tickets,
        SUM(sla_breached_any) AS total_breaches,
        100.0 * SUM(sla_breached_any) / COUNT(*) AS breach_rate_pct,
        SUM(sla_penalty_usd) AS total_penalty_usd
    FROM vw_ticket_sla_master
    GROUP BY DATE(created_at)
)
SELECT ticket_date, total_tickets, total_breaches, total_penalty_usd,
    ROUND(100 - breach_rate_pct, 2) AS sla_compliance_pct,
    ROUND(breach_rate_pct, 2) AS breach_rate_pct,
    ROUND(LAG(breach_rate_pct, 1) OVER (ORDER BY ticket_date), 2) AS prior_breach_rate_pct,
    ROUND(AVG(breach_rate_pct) OVER (ORDER BY ticket_date ROWS BETWEEN 6 PRECEDING AND CURRENT ROW), 2)
        AS avg_breach_rate_pct_7d
FROM daily;

-- Show each client's ticket volume, penalties, and high-risk cases.
CREATE OR REPLACE VIEW vw_client_exposure AS
SELECT client_id, client_name, contract_tier, COUNT(*) AS total_tickets,
    SUM(sla_breached_any) AS total_breaches,
    ROUND(100.0 * (COUNT(*) - SUM(sla_breached_any)) / COUNT(*), 2) AS sla_compliance_pct,
    SUM(sla_penalty_usd) AS total_penalty_usd,
    SUM(CASE WHEN escalation_risk = 'High' THEN 1 ELSE 0 END) AS high_risk_count
FROM vw_ticket_sla_master
GROUP BY client_id, client_name, contract_tier;
