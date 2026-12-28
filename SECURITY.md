# Security and PLC access

Start with the [virtual conveyor demo](README.md#run-the-demo). It uses a temporary workspace, a loopback S7 server and test keys. It does not connect to plant equipment.

## Access modes

| Mode | Intended use |
| --- | --- |
| `read-only` | Inspect data, validate supplied code and generate reports. Use this mode for the [client examples](README.md#connect-an-mcp-client). |
| `read-write` | Work on offline projects and simulations. This is the default when neither CLI nor environment specifies a mode. |
| `full` | Allow operations that require physical PLC access, subject to additional controls. |

The CLI flag `--mode` takes priority over `S7_ACCESS_MODE` and `S7_MCP_MODE`. Check the resolved mode with `s7_doctor` in the connected session. Physical writes are disabled by default. The physical write path requires `full`, `S7_WRITES_ENABLED=true` and explicit live-write confirmation. Virtual and local test targets have separate rules.

**Read-only mode is not a sandbox.** The process can still read files and tags, contact network endpoints, and store local reports, logs and artifacts. Run it with limited OS permissions. Keep experimental sessions isolated from plant networks and credentials. Keep the HTTP listener on loopback. Treat PLC source, symbols, tool results and exported PDFs as potentially sensitive when choosing a model provider or sharing a report.

## Change review

1. **Define the target.** Have the responsible engineer review the target mapping, protected I/O and safe-state interlocks. Pin the engineer-owned policy with `S7_SAFETY_POLICY_PATH` and `S7_SAFETY_POLICY_SHA256`. Approval requirements and interlock coverage depend on that policy. Inspect `s7_safety_policy_status` before relying on them.
2. **Validate offline.** Review the source diff and static findings. Retain a known-good backup and rollback plan. Verify builds, acceptance scenarios and readback independently. Shadow replay compares the proposed logic with recorded inputs. It cannot establish that every plant state was covered.
3. **Separate approval.** For Ed25519 approvals, keep `S7_APPROVAL_PRIVATE_KEY` exclusively with the human approver. Only the public verification key belongs on the server. The engineer reviews the change outside MCP with `simatic-s7-mcp review-change --request <id>`. The CLI handles approval and rejection. There is no MCP approval tool.
4. **Check the evidence.** The ticket mechanism binds approval to a change and target. The gate evaluates configured interlocks and tracks single-use tickets. Inspect the hash-linked audit log with `simatic-s7-mcp audit-verify` and protect the log and policy from modification.

Simulation, static checks and native compilation are engineering aids. None qualifies a download to a physical controller or establishes a safety integrity level. Retain independent safety systems and follow the site's commissioning procedures. For broader guidance, see [NIST SP 800-82 Rev. 3](https://csrc.nist.gov/pubs/sp/800/82/r3/final) and [Siemens' PUT/GET access notes](https://docs.tia.siemens.cloud/r/simatic_s7_1200_manual_collection_enus_20/communication/s7-communication/get-and-put-read-and-write-from-a-remote-cpu?contentId=9F2fBTYvki2lr0gIBd7XMQ).

## Reporting a vulnerability

Keep security and safety findings private. If **Report a vulnerability** is available on the [Security tab](https://github.com/seanjethro/simatic7-mcp/security), use it. Otherwise, [request a private contact](https://github.com/seanjethro/simatic7-mcp/issues/new?title=Request%20for%20a%20private%20security%20contact) without disclosing the issue. Include the affected version, impact and a minimal, sanitized reproduction only in the private exchange. We aim to acknowledge reports within 48 hours.
