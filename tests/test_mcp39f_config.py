"""TOML configuration, device selection and channel selection (docs/configuration.md).

Every rule of the "Rules" table is refused with a message located as
``<file>: device[i].channels[k].<key>: ...`` (the location format is the
spec's; the wording after it is pinned as shipped, scoped to its rule); the
boundaries of each limit are accepted.
"""

import math
from pathlib import Path

import pytest
from mcp39f.config import load_config
from mcp39f.errors import ConfigError, UsageError
from mcp39f.measure import select
from mcp39f_support import PACKAGE_DIR, Raw, channel, device, series_order, write_config

TEXT64 = "must be printable text of 1 to 64 bytes in UTF-8"
TEXT32 = "must be printable text of 1 to 32 bytes in UTF-8"
TEXT4096 = "must be printable text of 1 to 4096 bytes in UTF-8"
# docs/configuration.md, "Rules" and "Resolution": one LSB is worth more than 0 and at
# most 1 V, A, W.
RESOLUTION_RULE = "is required: a positive number of at most 1, e.g. 0.1"

# One character of each UTF-8 width.
WIDE = {1: "a", 2: chr(0xE9), 3: chr(0x20AC), 4: chr(0x1F600)}


def refused(tmp_path: Path, devices, top: dict | None = None) -> tuple[Path, str]:
    path = write_config(tmp_path, devices, top=top)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert type(info.value) is ConfigError
    return path, str(info.value)


def loaded(tmp_path: Path, d: dict):
    return load_config(write_config(tmp_path, d)).device()


def of_bytes(limit: int, width: int) -> str:
    """Exactly ``limit`` UTF-8 bytes ending with characters of ``width`` bytes."""
    k = limit // width
    text = "a" * (limit - k * width) + WIDE[width] * k
    assert len(text.encode()) == limit
    return text


# --------------------------------------------------------------------------- accepted


def test_the_documented_shape_loads_with_every_declared_value(tmp_path):
    d = device(
        "bench",
        "/dev/serial/by-id/usb-x",
        channels=[
            channel(1, "monitor B", group="desk", tags=["screen", "b"]),
            channel(2, "monitor A", enabled=False),
        ],
        resolution={"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01},
    )
    dev = loaded(tmp_path, d)
    assert (dev.name, dev.port, dev.model, dev.mains_hz) == (
        "bench",
        "/dev/serial/by-id/usb-x",
        "MCP39F511N",
        50,
    )
    assert (dev.resolution.voltage_v, dev.resolution.current_a, dev.resolution.power_w) == (
        0.1,
        0.0001,
        0.01,
    )
    ch1, ch2 = dev.channels
    assert (ch1.index, ch1.name, ch1.enabled, ch1.group, tuple(ch1.tags)) == (
        1,
        "monitor B",
        True,
        "desk",
        ("screen", "b"),
    )
    assert (ch2.index, ch2.name, ch2.enabled, ch2.group, tuple(ch2.tags)) == (
        2,
        "monitor A",
        False,
        None,
        (),
    )
    assert (ch1.id, ch2.id) == ("m0.ch1", "m0.ch2")


@pytest.mark.parametrize("name", ["mcp39f.example.toml"])
def test_the_example_files_load(name):
    dev = load_config(PACKAGE_DIR / "examples" / name).device()
    assert dev.model == "MCP39F511N" and dev.mains_hz == 50
    assert [c.index for c in dev.channels] == [1, 2]
    assert (dev.resolution.voltage_v, dev.resolution.current_a, dev.resolution.power_w) == (
        0.1,
        0.0001,
        0.01,
    )


def test_the_table_layout_of_the_docs_loads(tmp_path):
    """docs/configuration.md: the inline channels array before [device.resolution]."""
    path = tmp_path / "doc.toml"
    path.write_text(
        "[[device]]\n"
        'name = "bench"\n'
        'port = "/dev/ttyACM0"\n'
        'model = "MCP39F511N"\n'
        "channels = [\n"
        '  { index = 1, name = "monitor B", group = "desk", tags = ["screen"] },\n'
        '  { index = 2, name = "monitor A", enabled = false },\n'
        "]\n"
        "  [device.resolution]\n"
        "  voltage_v = 0.1\n"
        "  current_a = 0.0001\n"
        "  power_w = 0.01\n",
        encoding="utf-8",
    )
    dev = load_config(path).device()
    assert dev.mains_hz == 50  # optional, default 50
    assert [(c.index, c.enabled) for c in dev.channels] == [(1, True), (2, False)]


def test_mains_hz_defaults_to_50(tmp_path):
    d = device()
    del d["mains_hz"]
    assert loaded(tmp_path, d).mains_hz == 50


def test_one_channel_is_enough(tmp_path):
    dev = loaded(tmp_path, device(channels=[channel(2, "only")]))
    assert [(c.index, c.name) for c in dev.channels] == [(2, "only")]


def test_an_integer_resolution_of_1_is_accepted(tmp_path):
    dev = loaded(tmp_path, device(resolution={"voltage_v": 1, "current_a": 1, "power_w": 1}))
    assert (dev.resolution.voltage_v, dev.resolution.current_a, dev.resolution.power_w) == (1, 1, 1)


@pytest.mark.parametrize(
    "value",
    [1, 1.0, 5e-324, 2.2250738585072014e-308, math.nextafter(1.0, 0.0)],
    ids=["one-int", "one-float", "smallest-subnormal", "smallest-normal", "just-below-1"],
)
@pytest.mark.parametrize("key", ["voltage_v", "current_a", "power_w"])
def test_resolution_values_from_the_smallest_positive_to_1_are_accepted(tmp_path, key, value):
    resolution = {"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01}
    resolution[key] = value
    dev = loaded(tmp_path, device(resolution=resolution))
    assert getattr(dev.resolution, key) == value


@pytest.mark.parametrize(
    "value",
    [math.nextafter(1.0, 2.0), 2, 2.0, 1e308],
    ids=["next-float-above-1", "two-int", "two-float", "huge"],
)
@pytest.mark.parametrize("key", ["voltage_v", "current_a", "power_w"])
def test_resolution_values_above_1_are_refused(tmp_path, key, value):
    resolution = {"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01}
    resolution[key] = value
    path, message = refused(tmp_path, device(resolution=resolution))
    assert message == f"{path}: device[0].resolution.{key}: {RESOLUTION_RULE}"


def test_eight_distinct_tags_of_32_bytes_are_accepted(tmp_path):
    tags = [f"{k}" * 32 for k in range(8)]
    dev = loaded(tmp_path, device(channels=[channel(1, tags=tags)]))
    assert list(dev.channels[0].tags) == tags


def test_names_64_bytes_and_a_port_of_4096_are_accepted(tmp_path):
    d = device(
        "n" * 64,
        "/" + "p" * 4095,
        channels=[channel(1, "c" * 64, group="g" * 64)],
    )
    dev = loaded(tmp_path, d)
    assert len(dev.name) == 64 and len(dev.port) == 4096
    assert dev.channels[0].name == "c" * 64 and dev.channels[0].group == "g" * 64


def test_the_device_name_charset(tmp_path):
    name = "A-z_0.9"
    assert loaded(tmp_path, device(name)).name == name


# --------------------------------------------------------------------------- byte limits


def _limit_cases():
    for width in (1, 2, 3, 4):
        yield "channel-name", width, 64
        yield "group", width, 64
        yield "tag", width, 32
        yield "port", width, 4096


def _with(target: str, text: str) -> tuple[dict, str]:
    if target == "channel-name":
        return device(channels=[channel(1, text)]), "device[0].channels[0].name"
    if target == "group":
        return device(channels=[channel(1, group=text)]), "device[0].channels[0].group"
    if target == "tag":
        return device(channels=[channel(1, tags=[text])]), "device[0].channels[0].tags[0]"
    return device(port=text), "device[0].port"


@pytest.mark.parametrize(("target", "width", "limit"), list(_limit_cases()))
def test_byte_limits_count_utf8_bytes(tmp_path, target, width, limit):
    at_limit = of_bytes(limit, width)
    over = "a" + at_limit
    accepted, _ = _with(target, at_limit)
    write_config(tmp_path, accepted, name="ok.toml")
    load_config(tmp_path / "ok.toml")  # the last accepted byte
    d, where = _with(target, over)
    path, message = refused(tmp_path, d)
    rule = {64: TEXT64, 32: TEXT32, 4096: TEXT4096}[limit]
    assert message == f"{path}: {where}: {rule}"


@pytest.mark.parametrize(("target", "limit"), [("channel-name", 64), ("group", 64), ("tag", 32)])
def test_a_four_byte_character_straddling_the_limit_is_refused(tmp_path, target, limit):
    fits = "a" * (limit - 4) + WIDE[4]
    straddles = "a" * (limit - 3) + WIDE[4]
    write_config(tmp_path, _with(target, fits)[0], name="ok.toml")
    load_config(tmp_path / "ok.toml")
    d, where = _with(target, straddles)
    path, message = refused(tmp_path, d)
    assert message == f"{path}: {where}: {TEXT64 if limit == 64 else TEXT32}"


# --------------------------------------------------------------------------- refused


def _set(key, value, ch: int | None = None):
    def mutate(d: dict) -> None:
        (d if ch is None else d["channels"][ch])[key] = value

    return mutate


def _del(key, ch: int | None = None):
    def mutate(d: dict) -> None:
        del (d if ch is None else d["channels"][ch])[key]

    return mutate


def _res(key, value):
    def mutate(d: dict) -> None:
        d["resolution"] = {"voltage_v": 0.1, "current_a": 0.0001, "power_w": 0.01}
        if value is _ABSENT:
            del d["resolution"][key]
        else:
            d["resolution"][key] = value

    return mutate


_ABSENT = object()
D0 = "device[0]"
C0 = "device[0].channels[0]"
C1 = "device[0].channels[1]"
RES = "device[0].resolution"
DEVICE_KEYS = "channels, mains_hz, model, name, port, resolution"
CHANNEL_KEYS = "enabled, group, index, name, tags"

CASES = [
    # name
    ("name-missing", _del("name"), f"{D0}.name: is required"),
    ("name-empty", _set("name", ""), f"{D0}.name: {TEXT64}"),
    ("name-65", _set("name", "n" * 65), f"{D0}.name: {TEXT64}"),
    ("name-int", _set("name", 3), f"{D0}.name: {TEXT64}"),
    ("name-space", _set("name", "bench lab"), f"{D0}.name: 'bench lab' must match [A-Za-z0-9._-]+"),
    ("name-slash", _set("name", "a/b"), f"{D0}.name: 'a/b' must match [A-Za-z0-9._-]+"),
    (
        "name-non-ascii",
        _set("name", "b" + chr(0xE9)),
        f"{D0}.name: {'b' + chr(0xE9)!r} must match [A-Za-z0-9._-]+",
    ),
    # port
    ("port-missing", _del("port"), f"{D0}.port: is required"),
    ("port-empty", _set("port", ""), f"{D0}.port: {TEXT4096}"),
    ("port-4097", _set("port", "/" + "p" * 4096), f"{D0}.port: {TEXT4096}"),
    ("port-newline", _set("port", "/dev/ttyACM0\n"), f"{D0}.port: {TEXT4096}"),
    ("port-tab", _set("port", "/dev/tty\tACM0"), f"{D0}.port: {TEXT4096}"),
    ("port-zwsp", _set("port", "/dev/ttyACM0" + chr(0x200B)), f"{D0}.port: {TEXT4096}"),
    ("port-int", _set("port", 0), f"{D0}.port: {TEXT4096}"),
    # model
    ("model-missing", _del("model"), f"{D0}.model: is required"),
    (
        "model-511",
        _set("model", "MCP39F511"),
        f"{D0}.model: the MCP39F511 is not supported (another register map); only the MCP39F511N",
    ),
    (
        "model-511A",
        _set("model", "MCP39F511A"),
        f"{D0}.model: the MCP39F511A is not supported (another register map); only the MCP39F511N",
    ),
    ("model-lower", _set("model", "mcp39f511n"), f"{D0}.model: 'mcp39f511n' must be 'MCP39F511N'"),
    ("model-other", _set("model", "PPK2"), f"{D0}.model: 'PPK2' must be 'MCP39F511N'"),
    ("model-int", _set("model", 3), f"{D0}.model: {TEXT64}"),
    ("model-65", _set("model", "M" * 65), f"{D0}.model: {TEXT64}"),
    # mains_hz
    (
        "mains-60",
        _set("mains_hz", 60),
        f"{D0}.mains_hz: 60 Hz is not validated: the driver was only run on 50 Hz mains",
    ),
    ("mains-49", _set("mains_hz", 49), f"{D0}.mains_hz: 49 is not supported; only 50"),
    ("mains-0", _set("mains_hz", 0), f"{D0}.mains_hz: 0 is not supported; only 50"),
    ("mains-float", _set("mains_hz", 50.0), f"{D0}.mains_hz: must be an integer"),
    ("mains-bool", _set("mains_hz", True), f"{D0}.mains_hz: must be an integer"),
    ("mains-string", _set("mains_hz", "50"), f"{D0}.mains_hz: must be an integer"),
    # resolution
    (
        "resolution-missing",
        _del("resolution"),
        f"{RES}: is required: a table with voltage_v, current_a and power_w, what one LSB of "
        "the registers is worth on this board",
    ),
    ("resolution-scalar", _set("resolution", 0.1), f"{RES}: must be a table"),
    (
        "resolution-unknown",
        _res("energy_wh", 1.0),
        f"{RES}: unknown key 'energy_wh' (allowed: current_a, power_w, voltage_v)",
    ),
    # channels
    (
        "channels-missing",
        _del("channels"),
        f"{D0}.channels: is required: an array of at least one inline table",
    ),
    (
        "channels-empty",
        _set("channels", []),
        f"{D0}.channels: is required: an array of at least one inline table",
    ),
    (
        "channels-table",
        _set("channels", {"index": 1, "name": "x"}),
        f"{D0}.channels: is required: an array of at least one inline table",
    ),
    ("channel-not-table", _set("channels", [1]), f"{C0}: must be a table"),
    (
        "channels-three",
        _set("channels", [channel(1), channel(2), channel(1, "third")]),
        "device[0].channels[2].index: channel index 1 is already used at index 0",
    ),
    ("index-missing", _del("index", 0), f"{C0}.index: is required: an integer"),
    ("index-0", _set("index", 0, 0), f"{C0}.index: 0 is out of range 1..2"),
    ("index-3", _set("index", 3, 1), f"{C1}.index: 3 is out of range 1..2"),
    ("index-negative", _set("index", -1, 0), f"{C0}.index: -1 is out of range 1..2"),
    ("index-string", _set("index", "1", 0), f"{C0}.index: is required: an integer"),
    ("index-float", _set("index", 1.0, 0), f"{C0}.index: is required: an integer"),
    ("index-bool", _set("index", True, 0), f"{C0}.index: is required: an integer"),
    ("index-twice", _set("index", 1, 1), f"{C1}.index: channel index 1 is already used at index 0"),
    ("cname-missing", _del("name", 0), f"{C0}.name: is required"),
    ("cname-empty", _set("name", "", 0), f"{C0}.name: {TEXT64}"),
    ("cname-tab", _set("name", "a\tb", 0), f"{C0}.name: {TEXT64}"),
    ("cname-newline", _set("name", "a\nb", 0), f"{C0}.name: {TEXT64}"),
    ("cname-del", _set("name", "a" + chr(0x7F), 0), f"{C0}.name: {TEXT64}"),
    ("cname-zwsp", _set("name", "a" + chr(0x200B), 0), f"{C0}.name: {TEXT64}"),
    ("cname-int", _set("name", 1, 0), f"{C0}.name: {TEXT64}"),
    (
        "cname-twice",
        _set("name", "outlet 1", 1),
        f"{C1}.name: channel name 'outlet 1' is already used at index 0",
    ),
    ("enabled-string", _set("enabled", "yes", 0), f"{C0}.enabled: must be true or false"),
    ("enabled-int", _set("enabled", 1, 0), f"{C0}.enabled: must be true or false"),
    ("group-empty", _set("group", "", 0), f"{C0}.group: {TEXT64}"),
    ("group-65", _set("group", "g" * 65, 0), f"{C0}.group: {TEXT64}"),
    ("group-newline", _set("group", "a\nb", 0), f"{C0}.group: {TEXT64}"),
    ("group-zwsp", _set("group", chr(0x200B), 0), f"{C0}.group: {TEXT64}"),
    ("group-int", _set("group", 2, 0), f"{C0}.group: {TEXT64}"),
    (
        "tags-nine",
        _set("tags", [f"t{k}" for k in range(9)], 0),
        f"{C0}.tags: must be an array of at most 8 strings",
    ),
    ("tags-string", _set("tags", "screen", 0), f"{C0}.tags: must be an array of at most 8 strings"),
    ("tag-empty", _set("tags", ["a", ""], 0), f"{C0}.tags[1]: {TEXT32}"),
    ("tag-33", _set("tags", ["t" * 33], 0), f"{C0}.tags[0]: {TEXT32}"),
    ("tag-int", _set("tags", [1], 0), f"{C0}.tags[0]: {TEXT32}"),
    # tags are printable like names and groups (coordinator's answer 9)
    ("tag-tab", _set("tags", ["ok", "a\tb"], 0), f"{C0}.tags[1]: {TEXT32}"),
    ("tag-newline", _set("tags", ["a\n"], 0), f"{C0}.tags[0]: {TEXT32}"),
    ("tag-del", _set("tags", [chr(0x7F)], 0), f"{C0}.tags[0]: {TEXT32}"),
    ("tag-zwsp", _set("tags", ["x", "y", chr(0x200B)], 0), f"{C0}.tags[2]: {TEXT32}"),
    (
        "tag-twice",
        _set("tags", ["a", "b", "a"], 0),
        f"{C0}.tags[2]: tag 'a' is already used at index 0",
    ),
    # unknown keys at each table
    (
        "device-unknown",
        _set("colour", "red"),
        f"{D0}: unknown key 'colour' (allowed: {DEVICE_KEYS})",
    ),
    (
        "device-serial-number",
        _set("serial_number", "1"),
        f"{D0}: unknown key 'serial_number' (allowed: {DEVICE_KEYS})",
    ),
    (
        "channel-unknown",
        _set("phase", 1, 1),
        f"{C1}: unknown key 'phase' (allowed: {CHANNEL_KEYS})",
    ),
    # ADR 0024 A1: N is not exposed (a run's -s picks it): no accumulation_n key, even
    # with a value a run could set
    *[
        (
            f"device-accumulation-n-{label}",
            _set("accumulation_n", value),
            f"{D0}: unknown key 'accumulation_n' (allowed: {DEVICE_KEYS})",
        )
        for label, value in (("0", 0), ("4", 4), ("5", 5), ("string", "0"))
    ],
]

for _key in ("voltage_v", "current_a", "power_w"):
    for _label, _value in [
        ("missing", _ABSENT),
        ("zero", 0),
        ("zero-float", 0.0),
        ("negative", -0.1),
        ("inf", Raw("inf")),
        ("minus-inf", Raw("-inf")),
        ("nan", Raw("nan")),
        ("bool", True),
        ("bool-false", False),
        ("string", "0.1"),
        ("array", [0.1]),
        ("above-1", 1.5),
    ]:
        CASES.append((f"{_key}-{_label}", _res(_key, _value), f"{RES}.{_key}: {RESOLUTION_RULE}"))


@pytest.mark.parametrize(
    ("mutate", "where_message"), [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_each_rule_is_refused_at_its_location(tmp_path, mutate, where_message):
    d = device()
    mutate(d)
    path, message = refused(tmp_path, d)
    assert message == f"{path}: {where_message}"


def test_an_unknown_top_level_key_is_refused(tmp_path):
    path, message = refused(tmp_path, device(), top={"version": 1})
    assert message == f"{path}: (top level): unknown key 'version' (allowed: device)"


@pytest.mark.parametrize(
    "top", [{}, {"device": Raw("[]")}, {"device": 3}], ids=["no-table", "empty", "scalar"]
)
def test_at_least_one_device_table_is_required(tmp_path, top):
    path, message = refused(tmp_path, [], top=top)
    assert message == f"{path}: device: at least one [[device]] table is required"


def test_a_device_entry_must_be_a_table(tmp_path):
    path, message = refused(tmp_path, [], top={"device": Raw("[1]")})
    assert message == f"{path}: device[0]: must be a table"


def test_device_names_are_unique_in_the_file(tmp_path):
    path, message = refused(tmp_path, [device("a"), device("b", "/dev/ttyACM1"), device("a")])
    assert message == f"{path}: device[2].name: device name 'a' is already used at index 0"


def test_errors_in_a_second_device_name_its_index(tmp_path):
    second = device("b")
    second["channels"][1]["index"] = 3
    path, message = refused(tmp_path, [device("a"), second])
    assert message == f"{path}: device[1].channels[1].index: 3 is out of range 1..2"


@pytest.mark.parametrize("value", [2, math.nextafter(1.0, 2.0), 0])
def test_a_resolution_refused_in_a_second_device_names_its_index(tmp_path, value):
    """The resolution rule's message, <file>: device[<i>].resolution.<key>: ..."""
    second = device("b", resolution={"voltage_v": 0.1, "current_a": value, "power_w": 0.01})
    path, message = refused(tmp_path, [device("a"), second])
    assert message == f"{path}: device[1].resolution.current_a: {RESOLUTION_RULE}"


def test_a_toml_syntax_error_is_located(tmp_path):
    import tomllib

    text = '[[device]]\nname = "bench"\nport = \n'
    path = tmp_path / "bad.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(tomllib.TOMLDecodeError) as oracle:
        tomllib.loads(text)
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(info.value) == f"{path}: TOML syntax error: {oracle.value}"
    assert "line 3" in str(oracle.value)  # the oracle itself names the line


def test_a_file_that_is_not_utf8_is_located(tmp_path):
    raw = b'[[device]]\nname = "b\xe9nch"\n'
    path = tmp_path / "latin1.toml"
    path.write_bytes(raw)
    with pytest.raises(UnicodeDecodeError) as oracle:
        raw.decode("utf-8")
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(info.value) == f"{path}: cannot read: {oracle.value}"


def test_a_missing_file_is_a_config_error(tmp_path):
    path = tmp_path / "absent.toml"
    with pytest.raises(ConfigError) as info:
        load_config(path)
    assert str(info.value) == f"{path}: cannot read: [Errno 2] No such file or directory: '{path}'"


def test_values_above_the_bmp_round_trip_through_toml(tmp_path):
    name = "plug " + chr(0x1F50C)
    dev = loaded(
        tmp_path, device(channels=[channel(1, name, group=chr(0x1F3E0), tags=[chr(0x2600)])])
    )
    assert dev.channels[0].name == name
    assert dev.channels[0].group == chr(0x1F3E0)
    assert list(dev.channels[0].tags) == [chr(0x2600)]


# --------------------------------------------------------------------------- device selection


def test_the_only_device_is_chosen_without_a_name(tmp_path):
    config = load_config(write_config(tmp_path, device("solo")))
    assert config.device().name == "solo"
    assert config.device("solo").name == "solo"


def test_several_devices_need_a_name(tmp_path):
    path = write_config(tmp_path, [device("a"), device("b", "/dev/ttyACM1")])
    config = load_config(path)
    assert config.device("b").port == "/dev/ttyACM1"
    with pytest.raises(UsageError) as info:
        config.device()
    assert str(info.value) == f"{path} declares 2 devices (a, b): choose one with --device NAME"


@pytest.mark.parametrize("name", ["c", "", "A"])
def test_an_unknown_device_name_is_refused(tmp_path, name):
    path = write_config(tmp_path, [device("a"), device("b", "/dev/ttyACM1")])
    with pytest.raises(UsageError) as info:
        load_config(path).device(name)
    assert str(info.value) == f"no device named {name} in {path} (a, b)"


# --------------------------------------------------------------------------- channel selection


def _dev(tmp_path, channels):
    return loaded(tmp_path, device(channels=channels))


def test_default_selection_is_the_enabled_channels_in_config_order(tmp_path):
    dev = _dev(tmp_path, [channel(2, "second"), channel(1, "first")])
    sel = select(dev, "rich")
    assert [c.index for c in sel.channels] == [2, 1]
    assert [s.id for s in sel.series] == series_order("bench", (2, 1))


def test_a_disabled_channel_is_left_out_by_default(tmp_path):
    dev = _dev(tmp_path, [channel(1), channel(2, enabled=False)])
    assert [c.index for c in select(dev, "rich").channels] == [1]


def test_given_ids_keep_config_order(tmp_path):
    dev = _dev(tmp_path, [channel(2, "second"), channel(1, "first")])
    sel = select(dev, "rich", ["m0.ch1", "m0.ch2"])
    assert [c.index for c in sel.channels] == [2, 1]
    assert [s.id for s in sel.series] == series_order("bench", (2, 1))


def test_one_given_id_selects_only_it(tmp_path):
    dev = _dev(tmp_path, [channel(1), channel(2)])
    sel = select(dev, "rich", ["m0.ch2"])
    assert [c.index for c in sel.channels] == [2]
    assert [s.id for s in sel.series] == series_order("bench", (2,))


@pytest.mark.parametrize(
    ("ids", "message"),
    [
        (["m0.ch2"], "channel m0.ch2 is not declared for bench (m0.ch1)"),
        (["m1.ch1"], "channel m1.ch1 is not declared for bench (m0.ch1)"),
        (["m0.ch1", "m0.ch1"], "channel m0.ch1 given twice"),
    ],
)
def test_undeclared_or_repeated_ids_are_refused(tmp_path, ids, message):
    dev = _dev(tmp_path, [channel(1)])
    with pytest.raises(UsageError) as info:
        select(dev, "rich", ids)
    assert str(info.value) == message


def test_a_disabled_id_is_refused(tmp_path):
    dev = _dev(tmp_path, [channel(1), channel(2, enabled=False)])
    with pytest.raises(UsageError) as info:
        select(dev, "rich", ["m0.ch2"])
    assert str(info.value) == "channel m0.ch2 is disabled in the config"


@pytest.mark.parametrize("bad", ["ch1", "m0.ch", "m0ch1", "m0.ch1x", "", " "])
def test_malformed_ids_are_refused(tmp_path, bad):
    dev = _dev(tmp_path, [channel(1)])
    with pytest.raises(UsageError):
        select(dev, "rich", [bad])


def test_no_enabled_channel_is_refused(tmp_path):
    dev = _dev(tmp_path, [channel(1, enabled=False)])
    with pytest.raises(UsageError) as info:
        select(dev, "rich")
    assert str(info.value) == "the config enables no channel: enable one or pass --channels"


def test_legacy_needs_exactly_one_channel(tmp_path):
    two = _dev(tmp_path, [channel(1), channel(2)])
    with pytest.raises(UsageError) as info:
        select(two, "legacy")
    assert str(info.value) == (
        "the config enables 2 channels and legacy carries exactly one: "
        "choose it with --channels m0.ch<index>"
    )
    with pytest.raises(UsageError) as info:
        select(two, "legacy", ["m0.ch1", "m0.ch2"])
    assert str(info.value) == "legacy carries exactly one channel, 2 given"
    sel = select(two, "legacy", ["m0.ch2"])
    assert [s.id for s in sel.series] == ["bench/m0.ch2/current"]


def test_legacy_takes_the_one_enabled_channel(tmp_path):
    dev = _dev(tmp_path, [channel(1, enabled=False), channel(2)])
    sel = select(dev, "legacy")
    assert [c.index for c in sel.channels] == [2]
    assert [s.id for s in sel.series] == ["bench/m0.ch2/current"]
