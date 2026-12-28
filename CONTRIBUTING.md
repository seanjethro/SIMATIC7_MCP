# Contributing to Simatic7 MCP

A short, reproducible example is especially useful. Include the commit, Python version, client and the smallest synthetic input that shows the problem.

- [Report a bug](https://github.com/seanjethro/simatic7-mcp/issues/new?template=bug_report.md) with the expected and actual results.
- [Share compatibility observations](https://github.com/seanjethro/simatic7-mcp/issues/new?template=plc_compatibility.md) from an authorized test. Distinguish loopback, simulation and physical hardware.
- Follow [SECURITY.md](SECURITY.md) for security or safety issues. Remove plant identifiers, addresses, credentials and customer logic from public reports.

## Local setup

Use Python 3.10–3.13 in an activated virtual environment. Keep the environment outside the checkout so the repository checks only scan project code.

```sh
git clone https://github.com/seanjethro/simatic7-mcp.git
cd simatic7-mcp
python -m pip install -e ".[dev]"
simatic-s7-mcp demo --no-color
```

## Check a change

Run the same verification used by [CI](.github/workflows/ci.yml) before submitting a pull request. The Linux jobs use virtual controllers and local loopback sessions.

```sh
python scripts/verify.py --with-build
```

On Windows with STEP 7 COM available, `test_priority4_real_step7_com_bridge_integration` also reads a local project named `TEST`. It expects a LAD block named `OB1` with 69 networks. For an offline run without that local fixture, use `python -m pytest -q -k "not test_priority4_real_step7_com_bridge_integration"` and report that exclusion.

For a shorter iteration, run a single test module such as `python -m pytest -q tests/test_demo_and_modern_s7.py`. For changes to tool schemas, run `simatic-s7-mcp token-audit` and compare the gateway and direct surfaces.

## Engineering conventions

- Use `VirtualS7PLC` or `EnhancedS7LoopbackServer` for deterministic tests. Document what a test actually verifies.
- Keep concrete annotations in `simatic_s7_mcp_server.py`. The MCP SDK and Pydantic use those types when generating tool schemas.
- Preserve write restrictions, change review, backups, approval checks and rollback. Do not run tests against plant equipment.
- If a command or schema changes, update the [quick start](README.md), [reference](docs/reference.md) and [agent index](llms.txt) where relevant.

## Reproduce the README drawing

Run `python examples/conveyor.py` from a clean checkout after installation. It creates `conveyor.pdf` in the working directory and refuses to overwrite an existing file. Check both pages before replacing the sample under `examples/`. The export includes a timestamp, so compare the rung, addresses and OB1 source rather than the binary hash.
