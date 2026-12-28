# Simatic7 MCP reference

[Quick start](../README.md#run-the-demo) · [Client settings](../README.md#connect-an-mcp-client) · [Tool catalog](#tool-catalog) · [Access and approvals](../SECURITY.md)

## Setup help

The [demo](../README.md#run-the-demo) runs in a temporary environment. For the commands on this page, install the server using `uv tool install git+https://github.com/seanjethro/simatic7-mcp` or follow the [source installation instructions](../CONTRIBUTING.md).

| Symptom | What to check |
| --- | --- |
| The client cannot find `simatic-s7-mcp` | Run `uv tool update-shell` and restart the terminal and client. For desktop apps, set `command` to the absolute path from `where.exe simatic-s7-mcp` on Windows or `command -v simatic-s7-mcp` on macOS or Linux. |
| The server appears to wait | With no subcommand, the server waits for JSON-RPC on standard input. Use `simatic-s7-mcp --mode read-only doctor` for a one-shot environment report. |
| STEP 7 checks are missing or fail | The virtual PLC and the conveyor example work without native Siemens software. For native COM integration, use the appropriate Windows engineering installation and install the optional dependencies from a checkout with `python -m pip install -e ".[windows]"`. |
| Only four tools appear | The default gateway lets a client discover individual operations on demand. Try the calls below. |
| A response contains an artifact ID | The server offloads large results to local storage. Use `s7_artifact` to inspect a slice or select fields with `s7_call`. |

To print a configuration, run `simatic-s7-mcp --mode read-only init-client --client vscode`. Other options include `claude-desktop`, `claude`, `codex` and `antigravity`. Review the paths and merge the settings into your client. The command does not edit your files. The generated Claude Desktop configuration uses `uvx` with the GitHub source. Its `python_fallback_config` uses your local installation.

## MCP Inspector

With [MCP Inspector's Node.js prerequisites](https://modelcontextprotocol.io/docs/tools/inspector) installed, start the inspector from a terminal.

```sh
npx @modelcontextprotocol/inspector simatic-s7-mcp --mode read-only
```

Open **Tools** and list the available tools. Call `s7_discover` with these arguments to get the schema for the local module catalog.

```json
{ "tools": ["s7_hw_catalog_search"], "detail": "schema" }
```

Then call `s7_call` to compare input modules without connecting to a controller.

```json
{
  "tool": "s7_hw_catalog_search",
  "args": { "query": "SM 321", "limit": 3 },
  "format": "json"
}
```

The built-in catalog includes `DI16xDC24V` and `DI32xDC24V` with two and four input bytes respectively. For a complete example using the Python MCP SDK, see [conveyor.py](../examples/conveyor.py).

## Local HTTP

Standard input and output (stdio) is the default. For a local Streamable HTTP session, start the server separately and configure the client with `http://127.0.0.1:8000/mcp`.

```sh
simatic-s7-mcp --mode read-only --transport streamable-http --host 127.0.0.1 --port 8000 --http-path /mcp
```

Keep this endpoint on loopback. See the [security policy](../SECURITY.md) before considering any network access. For transport diagnostics, add `--log-level INFO`. Logs go to stderr. Hard tool failures set `isError` in the MCP response by default.

## Tool catalog

The gateway exposes `s7_discover` for lookup, `s7_call` for execution, `s7_pipeline` for dependent calls and `s7_artifact` for stored results. The table lists the underlying operations. Access mode and project prerequisites still apply.

| Task | Operations |
| --- | --- |
| Inspect the environment | `s7_doctor`, `s7_workspace_status`, `s7_generate_client_config` |
| Explore a project | `s7_project_scaffold`, `s7_project_browse` |
| Plan a rack and check I/O | `s7_hw_catalog_search`, `s7_hw_configure_station`, `s7_hw_manage_module`, `s7_hw_validate_and_verify_io`, `s7_hw_cfg_io`, `s7_hw_compile_station` |
| Read and edit blocks | `s7_block_read`, `s7_block_write`, `s7_block_manage`, `s7_block_convert`, `s7_block_validate`, `s7_symbols_manage` |
| Analyze and build | `s7_analyze_program`, `s7_project_build_and_check` |
| Debug the virtual PLC | `s7_verify_load_project`, `s7_verify_debug`, `s7_verify_io_and_force`, `s7_verify_trace`, `s7_verify_inject_fault`, `s7_verify_run_fat` |
| Run scenarios | `s7_plcsim_control`, `s7_plcsim_run_scenario`, `s7_run_closed_loop_sim` |
| Review a change | `s7_safety_evaluate_change`, `s7_safety_shadow_replay`, `s7_safety_policy_status` |
| Diagnose and monitor | `s7_plc_diagnose_connectivity`, `s7_plc_diagnose_faults`, `s7_plc_diff_online_offline`, `s7_plc_read`, `s7_collect_plc_data` |
| Manage a controller | `s7_plc_write`, `s7_plc_cpu_control`, `s7_plc_snapshot_and_restore_db`, `s7_plc_deploy_program`, `s7_plc_rollback`, `s7_plc_block_ops` |
| Export documentation | `s7_generate_handover_package`, `s7_export_documentation_pdf` |

For clients that need individual schemas, choose `--surface direct` or a subset with `--surface profile:authoring`, `--surface profile:verify` or `--surface profile:commissioning`. Run `simatic-s7-mcp token-audit` to compare estimated schema sizes for your installation.

### Resources and prompts

| Purpose | MCP resource URI or template |
| --- | --- |
| Module catalog | `s7://catalog/modules` |
| Language reference | `s7://reference/iec-61131-3` |
| Diagnostic codes | `s7://reference/szl-event-codes` |
| Workspace status | `s7://workspace/status` |
| Stored responses | `s7://artifacts/{artifact_id}` |
| Binary PDF | `s7://documents/{doc_id}.pdf` |

Clients that support prompts can request `s7_autonomous_project_pipeline`, `s7_safe_commissioning_checklist`, `s7_fault_triage_playbook` and `s7_fat_verification_loop`. Review the proposed steps before authorizing any action.

### PDF reports

The [sample report](../examples/conveyor.pdf) uses only the `ladder` and `source_appendix` sections. A full report can also include the module layout, symbol table, data block offsets, cross-references, fault checks and acceptance test records.

```sh
simatic-s7-mcp export-pdf --demo --output plc_dossier.pdf
```

This separate CLI example uses a larger sample project. Full PDF exports can include existing workspace audit and transaction history, even with `--demo`. Inspect the file before sharing. The [conveyor example](../examples/conveyor.py) uses an isolated temporary workspace.

In read-only mode, omit `output_path` and retrieve the document through the returned `resource_uri`. The server stores reports in `~/Documents/Codex-Simatic7/docs/`.
