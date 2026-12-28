# Release checklist

## GitHub

- [ ] Check the public [repository](https://github.com/seanjethro/simatic7-mcp) for a concise About description and relevant MCP, Siemens and PLC topics.
- [ ] Run the [quick start](README.md#run-the-demo) outside the checkout. Verify the expected block at step 2 and the final success line.
- [ ] Check the diagram, PDF, setup snippets and issue links on GitHub. Reproduce the [conveyor example](examples/conveyor.py) in an isolated environment.
- [ ] Confirm all Python versions in [CI](.github/workflows/ci.yml) pass. Review [security reporting instructions](SECURITY.md#reporting-a-vulnerability).

## Package release

- [ ] Check the package, manifest and changelog versions. Run `python scripts/verify.py --with-build`.
- [ ] Verify the PyPI trusted publisher for `simatic-s7-classic-mcp` matches `seanjethro/simatic7-mcp`, workflow `release.yml` and GitHub environment `pypi`.
- [ ] Review the [release workflow](.github/workflows/release.yml) before pushing an approved version tag. A `v*` tag starts publication to PyPI followed by a GitHub release.
- [ ] Test the published package in a clean environment before pointing the README, client generators or badges at PyPI. Confirm the project description, links and assets render on the package page.

## MCP directories

- [ ] Verify ownership of the namespace and package, then validate [server.json](server.json) against the [MCP Registry](https://github.com/modelcontextprotocol/registry) requirements before submitting it.
- [ ] Test the [Smithery command](smithery.yaml) with physical writes disabled. Verify discovery and an offline call.
- [ ] Link only to entries that are published and installable.
