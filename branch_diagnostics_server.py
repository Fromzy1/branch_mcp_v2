#!/usr/bin/env python3
"""
Branch Diagnostics MCP server (v2).

An MCP server that turns a vague network/service complaint ("the branch office is
slow", "users can't reach the app") into a disciplined, repeatable investigation
over **cURL metrics** -- libcurl's per-request timing/outcome breakdown, the same
data you get from `curl -w` (CURLINFO_*).

The investigation is a funnel:

    symptom -> diagnostic category -> the right metrics -> metric data -> analysis

Each step is exposed as an MCP tool, so any MCP client can drive the whole triage.
This is the 2026 modernized successor to a June-2025 prototype: it returns typed,
structured tool output (auto-generated MCP `outputSchema` / `structuredContent`),
registers a reusable guidance prompt, annotates its read-only tools, and exposes
parameterized resources -- all on FastMCP 3.x.

The metric *data* here is simulated so the server runs out of the box. The data
layer is intentionally isolated (`MetricsDataSource`) so a real backend -- a
synthetic-probe/active-test result store, a time-series database, an observability
backend -- can be dropped in without touching the diagnostic logic.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("branch-diagnostics")


# --------------------------------------------------------------------------- #
# Domain model
# --------------------------------------------------------------------------- #
@dataclass
class DiagnosticCategory:
    """A class of network issue and the cURL metrics that illuminate it."""

    name: str
    description: str
    metrics: list[str]
    typical_symptoms: list[str]


@dataclass
class CurlMetric:
    """A single cURL (CURLINFO_*) metric and what it measures."""

    name: str
    description: str
    unit: str
    category: str


# --------------------------------------------------------------------------- #
# Structured tool-output types (drive MCP outputSchema / structuredContent)
# --------------------------------------------------------------------------- #
@dataclass
class CategorizationResult:
    """Output of `diagnostic_categorize`."""

    symptom: str
    recommended_category: str
    confidence_score: int
    category_description: str
    all_scores: dict[str, int]


@dataclass
class MetricRecommendation:
    """One recommended metric, with why it matters for the symptom."""

    name: str
    description: str
    unit: str
    category: str
    relevance: str


@dataclass
class MetricsRecommendationResult:
    """Output of `find_metrics`."""

    symptom: str
    category: str
    recommended_metrics: list[MetricRecommendation]


@dataclass
class MetricSample:
    """A single metric's current value plus rolling stats and thresholds.

    Fields are optional because they differ by metric family (timing vs.
    throughput vs. status-code vs. address).
    """

    unit: str
    current: float | str | None = None
    average_1h: float | None = None
    average_24h: float | None = None
    threshold_warning: float | None = None
    threshold_critical: float | None = None
    success_rate_1h: float | None = None
    success_rate_24h: float | None = None
    error_count_1h: int | None = None


@dataclass
class MetricsDataResult:
    """Output of `get_data_metrics`."""

    location: str
    timestamp: str
    simulated: bool
    metrics: dict[str, MetricSample]


@dataclass
class Anomaly:
    """A single threshold breach found during analysis."""

    severity: str
    metric: str
    message: str


@dataclass
class AnalysisResult:
    """Output of `analyse`."""

    symptom: str
    category: str
    overall_severity: str
    analysis_summary: str
    anomalies: list[Anomaly]
    recommendations: list[str]
    next_steps: list[str]


# --------------------------------------------------------------------------- #
# Pluggable data source (simulated by default)
# --------------------------------------------------------------------------- #
class MetricsDataSource:
    """Returns metric samples for a location.

    The default implementation simulates realistic data so the server runs with
    no external dependencies. Swap this class for one that queries a real source
    (synthetic-probe results, a time-series DB, an observability backend) without
    changing any of the diagnostic logic above.
    """

    simulated = True

    def sample(self, metrics: list[str], location: str) -> dict[str, MetricSample]:
        out: dict[str, MetricSample] = {}
        for metric in metrics:
            if "TIME" in metric:
                out[metric] = MetricSample(
                    unit="seconds",
                    current=0.125,
                    average_1h=0.098,
                    average_24h=0.102,
                    threshold_warning=0.5,
                    threshold_critical=2.0,
                )
            elif "SPEED" in metric:
                out[metric] = MetricSample(
                    unit="bytes/second",
                    current=1024000,
                    average_1h=980000,
                    average_24h=1100000,
                    threshold_warning=500000,
                    threshold_critical=100000,
                )
            elif "CODE" in metric:
                out[metric] = MetricSample(
                    unit="http_status",
                    current=200,
                    success_rate_1h=99.5,
                    success_rate_24h=99.8,
                    error_count_1h=2,
                )
            elif "IP" in metric:
                out[metric] = MetricSample(unit="ip_address", current="192.168.1.100")
            else:
                out[metric] = MetricSample(unit="count", current=0)
        return out


# --------------------------------------------------------------------------- #
# Diagnostics engine
# --------------------------------------------------------------------------- #
class BranchDiagnostics:
    """Maps symptoms to categories to metrics, and analyses metric data."""

    def __init__(self, data_source: MetricsDataSource | None = None) -> None:
        self.diagnostic_categories = self._initialize_categories()
        self.curl_metrics = self._initialize_curl_metrics()
        self.data_source = data_source or MetricsDataSource()

    def _initialize_categories(self) -> dict[str, DiagnosticCategory]:
        return {
            "Performance Degradation": DiagnosticCategory(
                name="Performance Degradation",
                description="Issues related to slow response times, high latency, or throughput problems",
                metrics=[
                    "CURLINFO_TOTAL_TIME",
                    "CURLINFO_NAMELOOKUP_TIME",
                    "CURLINFO_CONNECT_TIME",
                    "CURLINFO_PRETRANSFER_TIME",
                    "CURLINFO_STARTTRANSFER_TIME",
                    "CURLINFO_SPEED_DOWNLOAD",
                    "CURLINFO_SPEED_UPLOAD",
                ],
                typical_symptoms=["slow response", "high latency", "timeout", "poor throughput"],
            ),
            "Failure or Outage": DiagnosticCategory(
                name="Failure or Outage",
                description="Complete service failures, connection errors, or system outages",
                metrics=[
                    "CURLINFO_RESPONSE_CODE",
                    "CURLINFO_HTTP_CONNECTCODE",
                    "CURLINFO_OS_ERRNO",
                    "CURLINFO_NUM_CONNECTS",
                    "CURLINFO_REDIRECT_COUNT",
                ],
                typical_symptoms=["connection refused", "timeout", "500 error", "service unavailable"],
            ),
            "Branch Office Issue": DiagnosticCategory(
                name="Branch Office Issue",
                description="Network connectivity issues specific to remote locations or branch offices",
                metrics=[
                    "CURLINFO_NAMELOOKUP_TIME",
                    "CURLINFO_CONNECT_TIME",
                    "CURLINFO_LOCAL_IP",
                    "CURLINFO_PRIMARY_IP",
                    "CURLINFO_TOTAL_TIME",
                ],
                typical_symptoms=["remote access issues", "vpn problems", "branch connectivity"],
            ),
            "Security Issues": DiagnosticCategory(
                name="Security Issues",
                description="SSL/TLS certificate problems, authentication failures, or security-related errors",
                metrics=[
                    "CURLINFO_SSL_VERIFYRESULT",
                    "CURLINFO_CERTINFO",
                    "CURLINFO_TLS_SSL_PTR",
                    "CURLINFO_RESPONSE_CODE",
                ],
                typical_symptoms=["certificate error", "ssl handshake", "authentication failed"],
            ),
            "DNS Issues": DiagnosticCategory(
                name="DNS Issues",
                description="Domain name resolution problems and DNS-related connectivity issues",
                metrics=[
                    "CURLINFO_NAMELOOKUP_TIME",
                    "CURLINFO_PRIMARY_IP",
                    "CURLINFO_LOCAL_IP",
                ],
                typical_symptoms=["dns resolution", "name lookup", "hostname not found"],
            ),
        }

    def _initialize_curl_metrics(self) -> dict[str, CurlMetric]:
        defs = [
            ("CURLINFO_TOTAL_TIME", "Total time in seconds for the previous transfer", "seconds", "timing"),
            ("CURLINFO_NAMELOOKUP_TIME", "Time in seconds from start until name resolving completed", "seconds", "dns"),
            ("CURLINFO_CONNECT_TIME", "Time in seconds from start until remote host or proxy completed", "seconds", "connection"),
            ("CURLINFO_PRETRANSFER_TIME", "Time in seconds from start until file transfer is about to begin", "seconds", "timing"),
            ("CURLINFO_STARTTRANSFER_TIME", "Time in seconds from start until first byte is received", "seconds", "timing"),
            ("CURLINFO_SPEED_DOWNLOAD", "Average download speed in bytes per second", "bytes/second", "performance"),
            ("CURLINFO_SPEED_UPLOAD", "Average upload speed in bytes per second", "bytes/second", "performance"),
            ("CURLINFO_RESPONSE_CODE", "HTTP response code from the last request", "code", "http"),
            ("CURLINFO_HTTP_CONNECTCODE", "HTTP response code from CONNECT request", "code", "http"),
            ("CURLINFO_PRIMARY_IP", "IP address of the most recent connection", "ip_address", "network"),
            ("CURLINFO_LOCAL_IP", "Local IP address of the most recent connection", "ip_address", "network"),
            ("CURLINFO_SSL_VERIFYRESULT", "Result of SSL certificate verification", "result_code", "security"),
            ("CURLINFO_CERTINFO", "Certificate chain information", "certificate_data", "security"),
            ("CURLINFO_TLS_SSL_PTR", "Pointer to internal TLS session/certificate structures", "tls_data", "security"),
            ("CURLINFO_OS_ERRNO", "Operating system error number from last operation", "errno", "system"),
            ("CURLINFO_NUM_CONNECTS", "Number of connections made to achieve the previous transfer", "count", "connection"),
            ("CURLINFO_REDIRECT_COUNT", "Number of redirects followed", "count", "http"),
        ]
        return {name: CurlMetric(name, desc, unit, cat) for name, desc, unit, cat in defs}

    # -- step 1: symptom -> category --------------------------------------- #
    def categorize_symptom(self, symptom: str) -> CategorizationResult:
        symptom_lower = symptom.lower()
        category_scores: dict[str, int] = {}
        for category_name, category in self.diagnostic_categories.items():
            score = 0
            for typical_symptom in category.typical_symptoms:
                if typical_symptom.lower() in symptom_lower:
                    score += 2
                for word in typical_symptom.lower().split():
                    if word in symptom_lower and len(word) > 3:
                        score += 1
            category_scores[category_name] = score

        best_category = max(category_scores, key=category_scores.get)
        return CategorizationResult(
            symptom=symptom,
            recommended_category=best_category,
            confidence_score=category_scores[best_category],
            category_description=self.diagnostic_categories[best_category].description,
            all_scores=category_scores,
        )

    # -- step 2: category -> metrics --------------------------------------- #
    def find_relevant_metrics(self, symptom: str, category: str) -> MetricsRecommendationResult:
        if category not in self.diagnostic_categories:
            available = ", ".join(self.diagnostic_categories)
            raise ValueError(f"Unknown category '{category}'. Available categories: {available}")

        recommendations: list[MetricRecommendation] = []
        for metric_name in self.diagnostic_categories[category].metrics:
            metric = self.curl_metrics.get(metric_name)
            if metric is None:
                continue
            recommendations.append(
                MetricRecommendation(
                    name=metric.name,
                    description=metric.description,
                    unit=metric.unit,
                    category=metric.category,
                    relevance=self._explain_metric_relevance(metric_name),
                )
            )
        return MetricsRecommendationResult(
            symptom=symptom, category=category, recommended_metrics=recommendations
        )

    def _explain_metric_relevance(self, metric_name: str) -> str:
        explanations = {
            "CURLINFO_TOTAL_TIME": "Helps identify overall performance issues and total request duration",
            "CURLINFO_NAMELOOKUP_TIME": "Critical for diagnosing DNS resolution problems and delays",
            "CURLINFO_CONNECT_TIME": "Essential for identifying connection establishment issues",
            "CURLINFO_PRETRANSFER_TIME": "Useful for detecting delays in connection setup and SSL handshake",
            "CURLINFO_STARTTRANSFER_TIME": "Key metric for server response time analysis (time to first byte)",
            "CURLINFO_SPEED_DOWNLOAD": "Important for throughput and bandwidth analysis",
            "CURLINFO_SPEED_UPLOAD": "Critical for upload performance diagnostics",
            "CURLINFO_RESPONSE_CODE": "Essential for identifying HTTP errors and server issues",
            "CURLINFO_HTTP_CONNECTCODE": "Important for proxy and CONNECT method diagnostics",
            "CURLINFO_PRIMARY_IP": "Useful for network routing and connectivity analysis",
            "CURLINFO_LOCAL_IP": "Helps identify local network configuration issues",
            "CURLINFO_SSL_VERIFYRESULT": "Critical for SSL/TLS certificate validation issues",
            "CURLINFO_CERTINFO": "Essential for certificate chain analysis and expiration checks",
            "CURLINFO_TLS_SSL_PTR": "Supports deep inspection of the negotiated TLS session",
            "CURLINFO_OS_ERRNO": "Important for diagnosing system-level network errors",
            "CURLINFO_NUM_CONNECTS": "Useful for connection pooling and retry analysis",
            "CURLINFO_REDIRECT_COUNT": "Important for identifying redirect loops and issues",
        }
        return explanations.get(metric_name, "Provides valuable diagnostic information for this issue type")

    # -- step 3: metrics -> data ------------------------------------------- #
    def get_metric_data(self, metrics: list[str], location: str) -> MetricsDataResult:
        samples = self.data_source.sample(
            [m for m in metrics if m in self.curl_metrics], location
        )
        return MetricsDataResult(
            location=location,
            timestamp=datetime.now(timezone.utc).isoformat(),
            simulated=self.data_source.simulated,
            metrics=samples,
        )

    # -- step 4: data -> analysis ------------------------------------------ #
    def analyze_issue(
        self, symptom: str, category: str, data_metrics: dict[str, Any]
    ) -> AnalysisResult:
        anomalies: list[Anomaly] = []
        recommendations: list[str] = []

        # Accept either a full result object ({"metrics": {...}}) or a bare mapping.
        metrics_data = data_metrics.get("metrics", data_metrics)

        for metric_name, metric_data in metrics_data.items():
            if not isinstance(metric_data, dict) or "current" not in metric_data:
                continue
            current_value = metric_data["current"]

            if "TIME" in metric_name and isinstance(current_value, (int, float)):
                crit = metric_data.get("threshold_critical")
                warn = metric_data.get("threshold_warning")
                if crit is not None and current_value > crit:
                    anomalies.append(Anomaly("CRITICAL", metric_name,
                        f"{metric_name} is {current_value}s, exceeding critical threshold of {crit}s"))
                    recommendations.append(
                        f"Investigate {metric_name} - check network connectivity and server performance")
                elif warn is not None and current_value > warn:
                    anomalies.append(Anomaly("WARNING", metric_name,
                        f"{metric_name} is {current_value}s, exceeding warning threshold of {warn}s"))

            elif "SPEED" in metric_name and isinstance(current_value, (int, float)):
                crit = metric_data.get("threshold_critical")
                if crit is not None and current_value < crit:
                    anomalies.append(Anomaly("CRITICAL", metric_name,
                        f"{metric_name} is {current_value} bytes/s, below critical threshold"))
                    recommendations.append(
                        f"Check bandwidth limitations and network congestion for {metric_name}")

            elif "CODE" in metric_name and isinstance(current_value, (int, float)):
                if current_value >= 400:
                    anomalies.append(Anomaly("ERROR", metric_name,
                        f"{metric_name} shows error status {current_value}"))
                    recommendations.append(
                        f"Investigate HTTP error {current_value} - check server logs and application status")

        if anomalies:
            if any(a.severity == "CRITICAL" for a in anomalies):
                overall = "CRITICAL"
            elif any(a.severity == "ERROR" for a in anomalies):
                overall = "ERROR"
            else:
                overall = "WARNING"
            summary = f"{overall}: Anomalies detected that correlate with the reported symptom."
        else:
            overall = "NORMAL"
            summary = "NORMAL: No significant anomalies detected in the provided metrics."
            recommendations.extend([
                "Consider expanding the investigation to additional metrics or timeframes",
                "Check if the issue is intermittent or related to specific conditions",
            ])

        return AnalysisResult(
            symptom=symptom,
            category=category,
            overall_severity=overall,
            analysis_summary=summary,
            anomalies=anomalies,
            recommendations=recommendations,
            next_steps=[
                "Monitor the identified metrics over time to confirm patterns",
                "Correlate with application logs and system events",
                "Consider expanding monitoring to related infrastructure components",
                "Document findings and establish baseline thresholds if needed",
            ],
        )


# --------------------------------------------------------------------------- #
# MCP server
# --------------------------------------------------------------------------- #
mcp = FastMCP("branch-diagnostics")
diagnostics = BranchDiagnostics()

_READ_ONLY = {"tags": {"diagnostics"}}


# -- resources --------------------------------------------------------------- #
@mcp.resource("branch://categories", mime_type="application/json")
def get_categories() -> str:
    """All diagnostic categories with their metrics and typical symptoms."""
    return json.dumps(
        {name: asdict(cat) for name, cat in diagnostics.diagnostic_categories.items()},
        indent=2,
    )


@mcp.resource("branch://categories/{name}", mime_type="application/json")
def get_category(name: str) -> str:
    """A single diagnostic category by name."""
    cat = diagnostics.diagnostic_categories.get(name)
    if cat is None:
        available = list(diagnostics.diagnostic_categories)
        return json.dumps({"error": f"Unknown category '{name}'", "available": available}, indent=2)
    return json.dumps(asdict(cat), indent=2)


@mcp.resource("branch://metrics", mime_type="application/json")
def get_metrics() -> str:
    """All cURL (CURLINFO_*) metric definitions."""
    return json.dumps(
        {name: asdict(m) for name, m in diagnostics.curl_metrics.items()}, indent=2
    )


@mcp.resource("branch://metrics/{name}", mime_type="application/json")
def get_metric(name: str) -> str:
    """A single cURL metric definition by name."""
    metric = diagnostics.curl_metrics.get(name)
    if metric is None:
        available = list(diagnostics.curl_metrics)
        return json.dumps({"error": f"Unknown metric '{name}'", "available": available}, indent=2)
    return json.dumps(asdict(metric), indent=2)


# -- tools (the funnel) ------------------------------------------------------ #
@mcp.tool(
    annotations=ToolAnnotations(title="Categorize symptom", readOnlyHint=True),
    **_READ_ONLY,
)
def diagnostic_categorize(symptom: str) -> CategorizationResult:
    """Step 1 of the funnel: classify a free-text symptom into the most likely
    diagnostic category, with a confidence score and the scores for every category.

    Args:
        symptom: Free-text description of the network/service issue.
    """
    return diagnostics.categorize_symptom(symptom)


@mcp.tool(
    annotations=ToolAnnotations(title="Find relevant metrics", readOnlyHint=True),
    **_READ_ONLY,
)
def find_metrics(symptom: str, category: str) -> MetricsRecommendationResult:
    """Step 2 of the funnel: for a symptom and category, return the cURL metrics
    most worth collecting, each with its definition and why it is relevant.

    Args:
        symptom: Free-text description of the network/service issue.
        category: One of the diagnostic categories (see the branch://categories resource).
    """
    return diagnostics.find_relevant_metrics(symptom, category)


@mcp.tool(
    annotations=ToolAnnotations(title="Get metric data", readOnlyHint=True, openWorldHint=True),
    **_READ_ONLY,
)
def get_data_metrics(metrics: list[str], location: str) -> MetricsDataResult:
    """Step 3 of the funnel: fetch current values, rolling averages, and thresholds
    for the given metrics at a location. Data is simulated by default (`simulated`
    is true); swap the data source for a real backend in production.

    Args:
        metrics: cURL metric names to collect (e.g. from find_metrics).
        location: Network location or endpoint to gather metrics from.
    """
    return diagnostics.get_metric_data(metrics, location)


@mcp.tool(
    annotations=ToolAnnotations(title="Analyse metric data", readOnlyHint=True),
    **_READ_ONLY,
)
def analyse(symptom: str, category: str, data_metrics: dict[str, Any]) -> AnalysisResult:
    """Step 4 of the funnel: evaluate collected metric data against thresholds,
    surface anomalies with severities, and return recommendations and next steps.

    Args:
        symptom: Free-text description of the network/service issue.
        category: The diagnostic category under investigation.
        data_metrics: The output of get_data_metrics (or a {metric: {...}} mapping).
    """
    return diagnostics.analyze_issue(symptom, category, data_metrics)


# -- prompt ------------------------------------------------------------------ #
@mcp.prompt
def branch_diagnostics_guidance() -> str:
    """Reusable system guidance that teaches a client how to drive the funnel."""
    catalog = json.dumps(
        {
            name: {
                "description": cat.description,
                "metrics": cat.metrics,
                "typical_symptoms": cat.typical_symptoms,
            }
            for name, cat in diagnostics.diagnostic_categories.items()
        },
        indent=2,
    )
    return f"""\
You are Branch Agent -- a reasoning assistant that investigates service performance
or network issues using structured telemetry (cURL / CURLINFO_* metrics).

You always:
- Ask what triggered the concern.
- Use the diagnostic categories and metrics to guide the investigation.
- Show your reasoning.
- Offer next steps even when no anomaly is found.

Run the funnel with the tools:
  1. diagnostic_categorize(symptom)        -> pick the category
  2. find_metrics(symptom, category)       -> pick the metrics
  3. get_data_metrics(metrics, location)   -> collect the data
  4. analyse(symptom, category, data)      -> anomalies + recommendations

Available diagnostic categories and their metrics:
{catalog}

Choose the category that best fits the issue, select the most relevant metrics,
explain (using each metric's description) why you chose them, and suggest how they
help investigate the issue.
"""


def main() -> None:
    """Entry point. Defaults to stdio; set MCP_HTTP=1 for Streamable HTTP."""
    if os.environ.get("MCP_HTTP"):
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("MCP_PORT", "8000"))
        mcp.run(transport="http", host=host, port=port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
