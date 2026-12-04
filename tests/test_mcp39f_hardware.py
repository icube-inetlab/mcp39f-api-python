"""Opt-in tier ``mcp39f``: a real MCP39F511N board over USB (``--run-mcp39f``).

Needs ``MCP39F_TEST_CONFIG``: the TOML of the meter on this host (its ``port``
the board's by-id path, its ``[device.resolution]`` the board's). ``check`` only
reads; a run writes its N at its start when the chip holds another one (ADR 0024
A1: without ``-s`` N=0, ``-s 3`` N=4) and leaves it so. The ``-s 3`` read runs last
and leaves the chip at its factory N=4 (a node still on a driver older than ADR
0024 refuses any other N; a mains cut restores 4 too). The board's mains input
must be on (the chip is supplied from the mains side). Never run in CI.
"""

import os
from pathlib import Path

import pytest
from mcp39f_support import (
    N_FOR_ROWS_PER_S,
    N_WITHOUT_S,
    by_seq,
    events,
    records,
    run_cli,
    series_order,
    t_us,
)

pytestmark = pytest.mark.mcp39f


@pytest.fixture
def config() -> Path:
    path = os.environ.get("MCP39F_TEST_CONFIG")
    if not path:
        pytest.skip("set MCP39F_TEST_CONFIG to the TOML of the connected MCP39F511N")
    return Path(path)


def test_check_on_the_real_meter(config):
    out = run_cli("check", "--config", str(config), timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode().splitlines()[-1] == "check: ok"


@pytest.mark.parametrize("rows_per_s", [None, "3"], ids=["n0", "s3-n4"])
def test_a_5_s_rich_read(config, tmp_path, rows_per_s):
    """Without -s: N=0, a result every line cycle, about 50 per second per series
    (ADR 0024's characterization: 3000 in 60 s), none after the start's write for its
    settle (16 cycles of the N=4 the chip held plus two 10 ms polls, 340 ms). -s 3: N=4,
    rows on a 1/3 s grid, a result every 16 cycles (3.1 per second)."""
    target = tmp_path / "run.ndjson"
    extra = [] if rows_per_s is None else ["-s", rows_per_s]
    out = run_cli(
        "read", "--config", str(config), "--seconds", "5", "-o", str(target), *extra, timeout=60
    )
    assert out.returncode == 0, out.stderr
    lines = target.read_text().splitlines()
    recs = records(lines)
    assert recs[0]["record"] == "run" and recs[-1]["record"] == "summary"
    n = N_WITHOUT_S if rows_per_s is None else N_FOR_ROWS_PER_S[int(rows_per_s)]
    assert recs[0]["meter"]["accumulation_n"] == n
    written = events(recs, "accumulation_n_set")
    assert [e["n_set"] for e in written] in ([], [n])
    s = recs[-1]
    assert s["end_reason"] == "seconds"
    assert s["polls"]["failed"] == {} and s["polls"]["frame_b_failed"] == 0
    seqs = by_seq(recs)
    results = s["results"]["changed"] + s["results"]["unchanged"]
    if rows_per_s is None:
        stamps = [t_us(x) for x in lines]
        assert stamps == sorted(stamps)  # t never decreases
        # 50 results per second for 5 s, less the settle when the start wrote; a host
        # stall may cost one now and then (ADR 0024's characterization: about one
        # per 2 to 4 minutes).
        expected = 50 * (5 - (0.34 if written else 0))
        assert 0.9 * expected <= results <= expected + 2, results
        assert len(seqs) == results and sorted(seqs) == list(range(len(seqs)))
    else:
        # One result per 16 cycles of 50 Hz (3.1/s), less the baseline: 15 in 5 s; a
        # 1/3 s bucket holds one, sometimes two (none empty at N=4, ADR 0024's
        # characterization).
        assert 11 <= results <= 18, results
        voltage = [r for r in recs if r.get("quantity") == "voltage"]
        assert 12 <= len(voltage) <= 17, len(voltage)
        assert sum(r["n"] for r in voltage) == results
    device = recs[0]["device"]
    channels = [c["channel"] for c in recs[0]["channels"]]
    for group in seqs.values():
        assert [r["series"] for r in group] == series_order(device, channels)
        assert len({r["t"] for r in group}) == 1
