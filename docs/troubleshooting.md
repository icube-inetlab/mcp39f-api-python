# Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `no answer to the ID probe` | the board's mains input is off (the chip is supplied from the mains side; the USB bridge enumerates without it), or the wrong port | power the board's mains input; check the port path |
| `unexpected answer to the ID probe` | another device on that port, or bytes left by another program | check the port path; run again |
| `the chip is an MCP39F511 ... not supported` | a single-channel part | only the MCP39F511N is supported |
| `accumulation interval parameter is N: not 0..4` | another tool set the chip's N register, and saved it to flash, outside the values the driver writes | a run does not write from such a value: cut the board's mains if the flash holds 4, else restore it with the vendor tool |
| `the write of the accumulation interval parameter ...` or `after the write of ... the chip holds ...` at the start | the chip did not take the write of the run's N | the run does not start: check the board's mains input and the port, run again; `check` shows the chip's N |
| `units: channel 1: ...` from `check` | the configured `resolution` contradicts the chip's apparent power divisor | fix `[device.resolution]` (docs/configuration.md) |
| `not_found` error | wrong port path, board unplugged | use the `/dev/serial/by-id/` path |
| `permission` error | user not in dialout | `usermod -aG dialout <user>` and log in again |
| `busy` error | another reader holds the port | `fuser -v <port>`; stop it |
| `device_silent` in mid-run, then `device_restored` | the board's mains input was cut, or the chip stopped answering | the run goes on; rows resume in a new segment. After a mains return the chip's first results are not valid: zeros (`UNCHANGED`), then up to about 400 V at N=0, and the line frequency settles within about 2.6 s: no flag of their own marks these rows, and at N=0 some come after `AC_STATUS` has cleared (docs/capabilities.md, "Mains loss and return") |
| `polls_failed` now and then | a reply lost or late on the USB link | nothing: no result is lost below the silence threshold |
| `polling_stalled` | an answer came too long after the one before to be sure that no result was missed: more than about 280 ms at N=4, a result period at N=0..3, counted from the earlier one's request (overloaded host, suspended process, slow reply) | check the host's load; at N=0 (20 ms results) a busy host stalls more often |
| `accumulation_n_set` mid-run | the chip restarted (mains cut) and reloaded its flash's N: the driver wrote the run's N back | nothing: a new segment starts after the settle |
| exit 1 `port_lost` | USB unplugged | replug, start a new run |
| a stray byte answered at the first open after plugging the board | ModemManager probes every new `ttyACM` port and writes AT commands to it | no command can run from it (a frame needs its header, length and checksum); the chip answered one NAK byte, and the driver flushes its input before each request. To stop it, the udev rule below |

## ModemManager

ModemManager treats the board's USB bridge as a modem candidate
(`ID_MM_CANDIDATE=1`) and writes to it when it is plugged. To make it ignore
the bridge, as root:

```sh
cat > /etc/udev/rules.d/77-mm-mcp2221-ignore.rules <<'RULE'
ATTRS{idVendor}=="04d8", ATTRS{idProduct}=="00dd", ENV{ID_MM_DEVICE_IGNORE}="1"
RULE
udevadm control --reload
```

The rule applies to the devices udev processes after it is loaded: replug the
board, or re-run the rules for its tty. A trigger matched on `idVendor`
reaches only the USB device, not its tty, whose properties ModemManager reads:

```sh
udevadm trigger --settle --name-match=/dev/serial/by-id/usb-Microchip_Technology_Inc._MCP2221_USB-I2C_UART_Combo-if00
```

Check, on the same path: `udevadm info -q property -n <by-id path> | grep
ID_MM` shows `ID_MM_DEVICE_IGNORE=1`. The rule covers every MCP2221 on the
host. On the bench it held at a replug (docs/hardware-testing.md): the
new tty had the property and ModemManager logged nothing.
