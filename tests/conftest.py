"""Pytest configuration of the MCP39F511N driver's own test suite.

Two tiers, like the parent project:

* default    : pure software, runs anywhere: transactions with chosen stamps,
               the captures of ``tests/data/``, a pty standing in for the port
               (answered in-process by the tests, or by ``tools/fake_meter.py``).
               No serial device is ever opened.
* ``mcp39f`` : needs a real MCP39F511N board over USB; enabled with
               ``--run-mcp39f`` and ``MCP39F_TEST_CONFIG`` (the TOML of the
               host's real meter, see test_mcp39f_hardware.py).

The driver is imported the way monitoring imports it (``import mcp39f``): the
directory *containing* the package goes first on ``sys.path``, so a checkout or
a scratch copy named ``mcp39f`` tests itself. A checkout under another name
(CI clones ``mcp39f-api-python``) imports through the editable install uv makes
of the project.
"""

import signal
import sys
from pathlib import Path

import pytest

# .../<parent>/mcp39f/tests/conftest.py -> <parent> first, so "import mcp39f"
# resolves to the package this suite lives in.
_PACKAGE_PARENT = str(Path(__file__).resolve().parents[2])
if _PACKAGE_PARENT in sys.path:
    sys.path.remove(_PACKAGE_PARENT)
sys.path.insert(0, _PACKAGE_PARENT)


def pytest_addoption(parser):
    try:
        parser.addoption(
            "--run-mcp39f",
            action="store_true",
            default=False,
            help="run tests that require an MCP39F511N board over USB",
        )
    except ValueError:
        # An outer conftest (monitoring's) already registered the flag; collecting
        # both suites in one run must not fail on the duplicate.
        pass


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "mcp39f: requires an MCP39F511N board over USB (enable with --run-mcp39f)"
    )


@pytest.fixture(autouse=True)
def _restore_signal_handlers():
    """``read`` and ``capture`` run in-process install SIGINT/SIGTERM handlers:
    put pytest's back after each test."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-mcp39f"):
        return
    skip = pytest.mark.skip(reason="needs --run-mcp39f (opt-in tier 'mcp39f')")
    for item in items:
        # Markers only: node names such as test_mcp39f_* also land in item.keywords.
        if item.get_closest_marker("mcp39f") is not None:
            item.add_marker(skip)
