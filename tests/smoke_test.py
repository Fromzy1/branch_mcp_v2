#!/usr/bin/env python3
"""In-memory smoke test for the Branch Diagnostics MCP server.

Drives the server through FastMCP's in-memory client (no network) and exercises
the full funnel: list tools, run each step, confirm structured output, the
registered prompt, and the resources/templates. Run with:

    uv run python tests/smoke_test.py
"""

import asyncio

from fastmcp import Client

from branch_diagnostics_server import mcp

EXPECTED_TOOLS = {"diagnostic_categorize", "find_metrics", "get_data_metrics", "analyse"}


async def main() -> None:
    async with Client(mcp) as client:
        # Tools are all present.
        tool_names = {t.name for t in await client.list_tools()}
        assert EXPECTED_TOOLS <= tool_names, f"missing tools: {EXPECTED_TOOLS - tool_names}"

        # Step 1: categorize -> structured output.
        r1 = await client.call_tool("diagnostic_categorize", {"symptom": "branch office is slow"})
        assert r1.structured_content, "expected structuredContent from diagnostic_categorize"
        category = r1.structured_content["recommended_category"]
        assert category, "no category recommended"

        # Step 2: find metrics for that category.
        r2 = await client.call_tool("find_metrics", {"symptom": "branch office is slow", "category": category})
        metric_names = [m["name"] for m in r2.structured_content["recommended_metrics"]]
        assert metric_names, "no metrics recommended"

        # Step 3: get (simulated) data.
        r3 = await client.call_tool("get_data_metrics", {"metrics": metric_names, "location": "branch-paris-01"})
        assert r3.structured_content["simulated"] is True
        assert r3.structured_content["metrics"], "no metric samples returned"

        # Step 4: analyse.
        r4 = await client.call_tool(
            "analyse",
            {"symptom": "branch office is slow", "category": category, "data_metrics": r3.structured_content},
        )
        assert "overall_severity" in r4.structured_content

        # Prompt registered.
        prompt_names = {p.name for p in await client.list_prompts()}
        assert "branch_diagnostics_guidance" in prompt_names, "guidance prompt not registered"

        # Resources + a template resolve.
        await client.read_resource("branch://metrics")
        single = await client.read_resource("branch://metrics/CURLINFO_TOTAL_TIME")
        assert "CURLINFO_TOTAL_TIME" in single[0].text

    print("SMOKE OK:", sorted(EXPECTED_TOOLS), "| category:", category, "| severity:", r4.structured_content["overall_severity"])


if __name__ == "__main__":
    asyncio.run(main())
