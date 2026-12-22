# Tests

Two tiers (`conftest.py`): the default tier needs no hardware (transactions
with chosen stamps, the captures of `data/`, a pty standing in for the port,
answered in-process by the tests or by `tools/fake_meter.py`); the `mcp39f`
tier (`--run-mcp39f`, plus `MCP39F_TEST_CONFIG=<the host's TOML>`) needs a real
MCP39F511N board over USB, its mains input on.

```sh
uv run pytest -q                                   # default tier
uv run ruff check
MCP39F_TEST_CONFIG=<the host's TOML> uv run pytest --run-mcp39f -m mcp39f   # bench only
```

Expected values come from the specs (the datasheet's section 4 and table 6-1,
`docs/`, the monitoring project's ADR 0024) and from the captures'
independent decode (`data/README.md`), never from the driver: frames, replies,
payloads and decoded values are built by hand in `mcp39f_support.py`. Message
texts the docs do not spell out are pinned whole as shipped, located as
`docs/configuration.md` says. Basenames are unique across monitoring's test
paths (`test_mcp39f_*`, `mcp39f_support.py`); there is no `__init__.py`. Child
processes (the CLI, the fake meter) import the package of this suite
(`PYTHONPATH` = its parent), so a scratch copy named `mcp39f` tests itself.
Non-root-only checks (TIOCEXCL, file modes) skip themselves as root (CI).

One module per subject, `test_mcp39f_<subject>.py`; its docstring says what it
covers. `mcp39f_support.py` holds the frames and helpers built from the specs,
`data/` the bench captures with their provenance (`data/README.md`), and
`test_mcp39f_hardware.py` the `mcp39f` tier.
