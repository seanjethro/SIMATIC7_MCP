"""Reproduce the README's STEP 7 example over MCP. No PLC or API key required."""

import asyncio
import base64
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

SOURCE = """NETWORK
A I 0.0
O Q 0.0
AN I 0.1
= Q 0.0"""


async def call(session, tool, **args):
    result = await session.call_tool("s7_call", {"tool": tool, "args": args, "format": "json"})
    text = result.content[0].text
    # The MCP Python SDK renamed isError to is_error in v2.
    if getattr(result, "is_error", getattr(result, "isError", False)):
        raise RuntimeError(text)
    return json.loads(text)


async def run(home):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # Keep the example separate from any existing projects, logs and reports.
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "simatic_s7_mcp_server", "--transport", "stdio", "--mode", "read-only"],
        env={"HOME": home, "USERPROFILE": home, "S7_WRITES_ENABLED": "false"},
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        block = {"target_language": "LAD", "source_code": SOURCE}
        before = await call(session, "s7_block_convert", action="validate", **block)
        after = await call(session, "s7_block_convert", action="convert", **block)
        print("Before:", [v["rule_name"] for v in before["violations"]])
        print("After:", after["stl_fallback_networks"], "networks falling back to STL")
        if not after["is_lad_compliant"]:
            raise RuntimeError(after["fallback_details"])

        report = await call(
            session, "s7_export_documentation_pdf",
            project_name="Conveyor starter",
            blocks={"OB1": after["converted_code"]},
            symbols=[
                {"symbol": "Start", "address": "I 0.0", "data_type": "BOOL"},
                {"symbol": "Stop", "address": "I 0.1", "data_type": "BOOL"},
                {"symbol": "Motor", "address": "Q 0.0", "data_type": "BOOL"},
            ],
            sections=["ladder", "source_appendix"],
            include_virtual_plc=False,
        )
        resource = await session.read_resource(report["resource_uri"])
        return base64.b64decode(resource.contents[0].blob, validate=True)


if __name__ == "__main__":
    with TemporaryDirectory() as home:
        pdf = asyncio.run(run(home))
    # Leave existing files alone.
    with Path("conveyor.pdf").open("xb") as output:
        output.write(pdf)
    print("Saved conveyor.pdf")
