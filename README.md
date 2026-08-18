# Arroyo Panel

A compact controller for up to eight Arroyo Instruments TEC / laser / combo
sources, for the Kasevich group lab. Replaces Arroyo's bundled application with
the four things you actually touch — temperature setpoint, current setpoint,
output on/off, connection state — plus three things the vendor app doesn't do.

Eight instruments fit in about **730 × 390 px** — two columns, one panel each,
measured 100% scale on Windows 11.

```
+------------------------------------------------------------------+
| (o) Repump 780                            6305-COM4         ...  |
| | T  [  24.500 ] C  [+0.1][+0.01]    24.487  +0.09  ^  [ TEC ON ]|
| |                   [-0.1][-0.01]                                |
| | I  [  128.00 ] mA [ +1 ][ +0.1]   128.15             [LASER ON]|
| |                   [ -1 ][ -0.1]                                |
+------------------------------------------------------------------+
     ^ health rail                        ^ both measured values share a
                                            decimal column
```

## What it does

- **Click-nudge temperature by ±0.1 / ±0.01 °C.** Four buttons laid out 2×2 —
  rows carry the sign, columns carry the magnitude — plus `↑`/`↓` for 0.01 and
  `PageUp`/`PageDown` for 0.10 on a focused field.
- **Reinjection-locking ramp.** One button jumps the TEC setpoint up (0.30 °C by
  default), dwells briefly, then walks slowly back down to the base setpoint.
  Right-click the button to change delta, dwell and return time.
- **Virtual combos.** Pair an independent TEC controller with an independent
  current controller and they render as a single panel, the same size and shape
  as a real ComboSource.
- **One global laser off.** Kills every laser current output immediately. Never
  touches a TEC output.
- **Deliberately minimal.** No PID, autotune, fan, tolerance or limit editing —
  those live on the hardware front panel. Limits are read and used to clamp the
  setpoint fields, never written.

## Running it

```
pip install -r requirements.txt

python run_arroyo.py                       # GUI, real hardware
python run_arroyo.py --simulate            # GUI, simulated instruments
python run_arroyo.py --scan-only           # identify what is plugged in
python run_arroyo.py --help
```

First run: click **⚙**, then **Scan ports**. Devices are remembered by their
instrument serial number, so nicknames and pairings follow the instrument even
when Windows renumbers the COM ports.

### No hardware? Everything works simulated

```
python run_arroyo.py --simulate --sim-roster mixed8
```

Rosters: `mixed3` (one of each type), `mixed8` (eight devices, two pairable
TEC+current sets), `combo8`, `flaky` (drops replies and delivers late ones, for
exercising the stale/reconnect paths). The **🧪** toolbar button opens simulator
controls — ambient temperature, per-device fault injection, forced unplugs and
limit trips.

The simulator has a real first-order thermal model, so setpoint changes take time
to settle and the ramp behaves the way it will in the lab. A simulated session is
labelled `[SIM]` in the title bar and carries a permanent orange banner.

## Controls

| | |
|---|---|
| Double-click a name / `F2` | rename a panel |
| `Ctrl+Shift+O` | all lasers off |
| `Ctrl+L` | lock / unlock the interface |
| `Ctrl+1`…`Ctrl+8` | focus a panel's temperature field |
| `Ctrl+D` | device setup |
| `Esc` in a setpoint field | revert an uncommitted edit |
| `Esc` on a ramping panel | abort the ramp |
| Click the status dot | reconnect that device |
| **🔒 Lock UI** | freezes every control; values stay readable |
| **📌** | keep the window above other software |
| **▦** / **▤** | column count / collapse all |

Wheel-over-a-setpoint only works when the field has focus — otherwise scrolling
the panel list would silently change setpoints you scrolled past.

### Size

Every dimension derives from font metrics, so **UI scale** in the setup dialog
rescales the whole app coherently. Measured widths for eight instruments in two
columns, Segoe UI + Consolas on Windows 11:

| | 90% | 100% | 115% | 130% |
|---|---|---|---|---|
| Compact | 675 px | **727 px** | 819 px | 909 px |
| Comfortable | 784 px | 848 px | 948 px | 1034 px |

Compact at 100% is the default. **Comfortable** adds a couple of points to every
font and a few pixels to each row — worth switching to for a visitor, or at 3 a.m.

## Reading a panel

- **Boxed = editable, flat = the world.** Setpoints sit in a frame; measured
  values are flat monospace text.
- **Measured value colour:** white = settled, amber = still moving (with a
  `+0.09` delta chip), red = not converging for over two minutes, which usually
  means the TEC is railed at its current limit.
- **Amber left edge** on a field = write in flight. **Blue** = you typed
  something not yet committed (press Enter). **Red** = the instrument did not
  accept it.
- **Stale readings decay honestly.** Under 1.5 s: normal. 1.5–3 s: dimmed and
  italic with an age tag. Over 3 s: the number becomes `--.---`, the controls
  disable, and the status dot goes hollow. A frozen number never looks live.
- **Status dot topology, not just colour:** filled = fine, ringed = stale,
  hollow = offline, slashed = fault. A virtual combo shows two half-discs so a
  single dead link points at the instrument responsible.
- **Mode:** if a unit is in `R` or `ITE` mode the temperature field disables with
  a tooltip. This app never writes a control mode.

## Safety behaviour

- **Nothing is written on connect.** Fields populate from readback only.
- **Setpoints are clamped** to the hardware limits (less a 0.05 °C margin) and to
  any per-panel soft limits. A clamped request flashes the field — never silent.
- **A ramp captures its base setpoint from a confirmed readback**, records it to
  the config file synchronously, and restores it on abort, on disconnect, and on
  app close. If a peak would exceed the high-temperature limit the ramp is
  **refused with the delta that would fit**, not quietly truncated.
- **If the link dies mid-ramp** the ramp suspends and resumes if the instrument
  returns within 30 s; past that it is abandoned, the base setpoint written, and
  you get a dialog saying the physical setpoint is unknown.
- **Interrupted by a crash?** The next launch shows a banner offering to restore
  the recorded base setpoint.
- **Closing the app leaves outputs on.** The hardware holds its own state and
  closing a control window should not kill running lasers. Ramp setpoints are
  still restored.
- **One instance only.** A second copy would fight over the same serial ports.

## Layout

```
arroyoctl/
  scpi.py          command strings + reply parsers + IDN/model table   (pure)
  transport.py     framing, timeout, retry, desync recovery            (pure)
  ports.py         port enumeration, candidate filter, port factory
  ioworker.py      DeviceWorker: one QThread per instrument
  device.py        ChannelSet: one shape for all four topologies
  scanner.py       off-thread parallel *IDN? probing
  ramp.py          ramp state machine, injected clock                  (pure)
  rampservice.py   drives every ramp from one GUI-thread timer
  config.py        atomic JSON persistence                             (pure)
  state.py         immutable telemetry snapshots                       (pure)
  sim/             instrument simulator behind a fake serial port      (pure)
  ui/              widgets
arroyo_tec/        vendor reference clone -- never imported or modified
```

`scpi`, `transport`, `ramp`, `config`, `state` and `sim` are Qt-free and import
straight into a notebook.

### Why not the vendor library

[arroyo_tec/](arroyo_tec/) is Arroyo's own Python library, kept here as the
protocol reference. It is not used, because:

- `arroyo.__init__` calls `input()` to ask which port to open — there is no way
  to open a specific one, which is fatal for auto-connecting eight devices.
- It opens the port with `timeout=0` (non-blocking) and then does
  `write` → `sleep(0.1)` → `read(256)`. That is a race, not a protocol: the FTDI
  driver's latency timer alone is 16 ms by default, so 100 ms usually wins — and
  when it loses you get `''` and a `ValueError` from `float('')`.
- **After any timeout it is permanently desynchronized**: the late reply sits in
  the buffer and is returned as the *next* command's answer, forever, silently,
  showing plausible wrong numbers. Our transport drains `in_waiting` before every
  write, which makes the link self-heal; there is a test for exactly this.
- No `LAS:` commands at all, no `*IDN?` parsing, no device-type detection, no
  thread safety, no reconnect.

## Tests

Standard library `unittest`, no hardware, nothing extra to install:

```
python -m unittest discover -s tests -t .
```

- `test_scpi` — command builders and every parser against empty, garbled,
  multi-value and non-finite replies; `*IDN?` for all four model families.
- `test_sim_instrument` — the simulator's SCPI conformance and physics.
- `test_transport` — retry, reconnect, and the late-reply desync case.
- `test_ramp` — geometry, write economy, and a termination invariant swept over
  ~200 abort points: the last setpoint written is always the base setpoint.
- `test_config` — round-trip, corrupt-file fallback, serial-number rebinding.
- `test_state` — snapshot staleness and settling logic.
- `test_gui` — the real UI against simulated devices: nudge accumulation, output
  toggles, global laser off with partial-failure reporting, a full ramp cycle,
  virtual combo pairing, and dead-link rendering. Also asserts layout integrity —
  nothing clipped, decimal columns aligned, no wasted window width — because a
  clipped button still works and so fails silently until someone looks at it.
- `test_setup_dialog` — scanning, pairing into virtual combos, unpairing,
  reordering, identify-by-beep, and forgetting a device.

`test_gui` runs headless via Qt's offscreen platform and takes a couple of
minutes because it waits on real thread and timer behaviour.

## Hardware bring-up checklist

Not yet run — no hardware was available during development.

1. `python run_arroyo.py --scan-only` — prints every port, its `*IDN?`, the
   detected capabilities, and per-command latency. Do this before the GUI ever
   touches an instrument.
2. **If the median round trip is over 50 ms, set the FTDI Latency Timer from
   16 ms to 1 ms**: Device Manager → Ports → the COM port → Properties → Port
   Settings → Advanced → Latency Timer. Driver setting, not code, and the single
   biggest real-world speed-up for FTDI instruments.
3. Confirm the `TEC:T` write resolution. We send three decimals on the assumption
   the instrument keeps two and rounds the third; `TEC:SET:T?` will show what it
   actually holds.
4. Confirm the `ERRSTR?` reply format, and whether a command addressed to a
   missing subsystem replies at all or stays silent. **Then correct
   `sim/instrument.py` to match and re-run the suite** — the simulator is only as
   good as this reconciliation.
5. Confirm `LAS:LDI` units per model (mA vs A) and set `laser_units` in the
   config accordingly.
6. Capture a session with `--log-wire`; it becomes ground truth for the
   simulator.
7. Run the first ramp with the laser output **off**.

## Config

`%APPDATA%\ArroyoPanel\config.json`, or a `config.json` next to the code if one
exists. Written atomically with a `.bak` fallback; a corrupt file degrades to
defaults rather than preventing you from turning a laser off.

A panel names a temperature device and a current device. Same id twice is one
physical ComboSource; two different ids is a virtual combo; one id is a
single-channel unit. That is the whole abstraction — there is no special case
anywhere else in the code.
