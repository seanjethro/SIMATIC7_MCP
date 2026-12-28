# Simatic7 MCP for Siemens S7 PLCs

[![CI](https://github.com/seanjethro/simatic7-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/seanjethro/simatic7-mcp/actions/workflows/ci.yml)
[![Python 3.10 through 3.13](https://img.shields.io/badge/Python-3.10%E2%80%933.13-3776ab)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/License-MIT-087f74)](LICENSE)

**Review STEP 7 logic, test it on a virtual PLC, and export ladder diagrams from your AI assistant.** This Python [Model Context Protocol](https://modelcontextprotocol.io/) server runs locally on Windows, macOS and Linux.

[![An S7 conveyor starter converted from STL to LAD. Start and the motor holding contact are in parallel, followed by Stop and the motor coil. Open the generated PDF.](docs/conveyor.svg)](examples/conveyor.pdf)

[**View the ladder PDF**](examples/conveyor.pdf) · [Run the example](#try-the-conveyor-example) · [Connect a client](#connect-an-mcp-client) · [PLC support](#plc-support) · [Tool reference](docs/reference.md)

## Run the demo

With [uv](https://docs.astral.sh/uv/getting-started/installation/) and Git installed, run this in a terminal. No PLC, Siemens software, AI account or API key is required.

```sh
uvx --from git+https://github.com/seanjethro/simatic7-mcp simatic-s7-mcp demo
```

**Expect `BLOCKED` at step 2.** The demo rejects a proposed write to a protected relay at `Q0.7`. It then checks revised logic and replays three input cycles. The simulated interlock blocks approval at 12.5 m/s and allows it at standstill. Look for `ALL 6 STAGES VERIFIED`.

## Connect an MCP client

Install once from GitHub with [uv](https://docs.astral.sh/uv/). These configurations select `read-only` and disable physical PLC writes.

```sh
uv tool install git+https://github.com/seanjethro/simatic7-mcp
simatic-s7-mcp --mode read-only doctor
```

<details>
<summary><strong>Claude Code</strong></summary>

```sh
claude mcp add --env S7_WRITES_ENABLED=false --transport stdio simatic7 -- simatic-s7-mcp --mode read-only
```

</details>

<details>
<summary><strong>OpenAI Codex</strong></summary>

```sh
codex mcp add simatic7 --env S7_WRITES_ENABLED=false -- simatic-s7-mcp --mode read-only
```

</details>

<details>
<summary><strong>Claude for Desktop, Cursor or Antigravity</strong></summary>

Merge the `simatic7` entry into `mcpServers` in your client's settings. Use **Settings → Developer → Edit Config** for Claude for Desktop (`claude_desktop_config.json`), `.cursor/mcp.json` for Cursor, or the MCP configuration editor in Antigravity.

```json
{
  "mcpServers": {
    "simatic7": {
      "command": "simatic-s7-mcp",
      "args": ["--mode", "read-only"],
      "env": { "S7_WRITES_ENABLED": "false" }
    }
  }
}
```

</details>

<details>
<summary><strong>VS Code with GitHub Copilot</strong></summary>

Merge this into `.vscode/mcp.json`. VS Code uses a top-level `servers` key.

```json
{
  "servers": {
    "simatic7": {
      "type": "stdio",
      "command": "simatic-s7-mcp",
      "args": ["--mode", "read-only"],
      "env": { "S7_WRITES_ENABLED": "false" }
    }
  }
}
```

</details>

Restart your client. You should see four tools, `s7_discover`, `s7_call`, `s7_pipeline` and `s7_artifact`. They give the assistant access to [44 operations](docs/reference.md#tool-catalog) without loading every schema up front.

[Setup help](docs/reference.md#setup-help) · [MCP Inspector (`@modelcontextprotocol/inspector`)](docs/reference.md#mcp-inspector) · [Local HTTP (`streamable-http`)](docs/reference.md#local-http)

## Try the conveyor example

Paste this into your connected assistant to reproduce the logic in the diagram.

```text
Use Simatic7 MCP to check this STEP 7 STL network for LAD compatibility.
Run s7_block_convert with action "validate", then "convert". Explain
the original violation and report the STL fallback count after conversion.
Work offline. Do not write files or connect to a PLC.

NETWORK
A I 0.0
O Q 0.0
AN I 0.1
= Q 0.0
```

The validator flags `Parenthesized_OR_Rule`. The converter groups Start and the motor's holding contact in parallel, then checks Stop. The converted network reports **zero STL fallbacks**.

To generate the [two-page PDF](examples/conveyor.pdf) yourself, run the [Python example](examples/conveyor.py) from a checkout. It starts a local MCP session and downloads the ladder drawing and converted OB1 source as `conveyor.pdf`.

```sh
git clone https://github.com/seanjethro/simatic7-mcp.git
cd simatic7-mcp
uv run --no-project --with . examples/conveyor.py
```

## PLC support

| Target | What you can do | Requirements and limits |
| --- | --- | --- |
| Built-in virtual S7 | Step through scans, trace tags, inject faults and run factory acceptance tests (FAT) | Runs locally. Simulation covers a subset of CPU behavior. |
| S7-300 and S7-400 | Work with STEP 7 Classic blocks, S7comm tags and diagnostic buffers | Native STEP 7 and S7-PLCSIM integration requires Windows and the corresponding Siemens software. |
| S7-1200 and S7-1500 | Access tags over S7comm PUT/GET where permitted | DB access requires non-optimized blocks. Classic block transfer and TIA Portal project editing are outside this interface. |

> [!IMPORTANT]
> The demo uses a virtual controller. A passing simulation or compile check does not qualify a physical PLC download. The server defaults to `read-write` for offline work. Physical writes are disabled by default. Review [access modes and approval policy](SECURITY.md) before connecting to equipment.

## Contribute

If this helped you review a STEP 7 project, **star the repository**. A [sanitized hardware report](https://github.com/seanjethro/simatic7-mcp/issues/new?template=plc_compatibility.md) or a [minimal example of a failing network](https://github.com/seanjethro/simatic7-mcp/issues/new?template=bug_report.md) helps other engineers assess compatibility.

[Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Agent skill](skills/simatic-s7-plc/SKILL.md) · [llms.txt](llms.txt) · [MIT license](LICENSE)
