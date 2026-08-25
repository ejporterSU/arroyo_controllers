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
|  T  [  24.500 ] C  [+0.1][+0.01]    24.487  +0.09  ^  [ TEC ON ] |
|                    [-0.1][-0.01]                                 |
|  I  [  128.00 ] mA [ +1 ][ +0.1]   128.15             [LASER ON] |
|                    [ -1 ][ -0.1]                                 |
+------------------------------------------------------------------+
  ^ click to disconnect                 ^ both measured values share a
    and free the port                     decimal column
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
| Click the status dot | disconnect that device, or reconnect it if parked |
| Ctrl+backtick | show / hide the wire console |
| **🔒 Lock UI** | freezes every control; values stay readable |
| **▦** | column count (1 / 2 / 3) |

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
  hollow = offline, barred = disconnected on purpose, slashed = fault. A virtual
  combo shows two half-discs, so a single dead link points at the instrument
  responsible — and clicking the dot is how you release the port.
- **Mode:** if a unit is in `R` or `ITE` mode the temperature field disables with
  a tooltip. This app never writes a control mode.

## Letting go of a port

Clicking the status dot disconnects that device and **closes the serial port**.
That is the point: the port is exclusive on Windows, so releasing it is what lets
Arroyo's own software — or any other tool — take the instrument for a manual
tweak. Click the dot again to take it back.

A parked link is genuinely idle: polling stops, the reconnect backoff is
suppressed, and nothing at all goes to the instrument until you say so. It shows
as a barred grey dot with a `disconnected` badge, and the toolbar counter reads
e.g. `2/3 · 1 off` without turning red, because a park is a state you chose
rather than a failure to report.

Two refusals, each with a one-line explanation in the status area:

- **Locked** (🔒) — unlock first. An accidental click that blinds you to your
  readings mid-experiment is exactly what the lock is for. Reconnecting is still
  allowed, since that only restores visibility.
- **A ramp is running on that panel** — abort it first. Going off the link
  mid-ramp would also trip the stranded-setpoint warning, which for a disconnect
  you asked for is both alarming and untrue.

The panel's `⋮` menu carries the same action, labelled, plus **Reconnect** for a
force-retry-now that works from any state.

A park is never persisted. Every launch connects, because an app that quietly
starts up not talking to the hardware is the worst failure this GUI could have.

## The wire console

The strip at the bottom of the window (Ctrl+backtick, or click the header) logs
every command sent to a connected instrument, so "nothing unexpected is going to
the hardware" is something you can check rather than assume. Because all traffic
leaves through one function in the transport, there is no second path a command
could take.

```
15:48:23.252  SIM1    >> TEC:T 24.750
15:48:23.264  SIM1     ✓ tec_setpoint confirmed 24.75
15:48:31.007  SIM1    -- standby: released by request
```

**Routine reads are hidden by default.** The fast tier alone is ~20 lines a
second per device; shown unfiltered, the write you care about scrolls away in
well under a second. Tick **polling** to see everything, including replies.

With polling hidden, an idle app logs *nothing* — which is the property that
makes the view worth trusting. Setpoint confirmations still appear, because they
come from the command ack rather than from the readback query (which the filter
would otherwise hide).

Instrument error strings and transport failures land here too. The log is capped
at 2000 lines, `⧉` copies it for a lab notebook, and `✕` clears it. Collapsed —
the default — it costs one string append per line and nothing else, and the line
counter keeps ticking so you can see traffic without opening it.

Not covered: the short-lived probes the setup dialog uses for a port scan and for
"Identify (beep)". Those answer a button press in a modal dialog, so they cannot
be the source of an unexplained command.

## Safety behaviour

- **Nothing is written on connect.** Fields populate from readback only.
- **Setpoints are clamped** to the hardware limits read from the instrument,
  less a 0.05 °C margin that absorbs rounding. A clamped request flashes the
  field — never silent.
- **A ramp captures its base setpoint from a confirmed readback** and restores it
  on abort, on disconnect, and on app close. If a peak would exceed the high-temperature limit the ramp is
  **refused with the delta that would fit**, not quietly truncated.
- **If the link dies mid-ramp** the ramp suspends and resumes if the instrument
  returns within 30 s; past that it is abandoned, the base setpoint written, and
  you get a dialog saying the physical setpoint is unknown.
- **Killed mid-ramp?** Nothing records the base setpoint across a launch, so a
  hard crash or power cut leaves the setpoint up to `delta_c` high. Quitting
  normally still restores it. This was a deliberate trade for the cross-launch
  recovery machinery it removed.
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
```

`scpi`, `transport`, `ramp`, `config`, `state` and `sim` are Qt-free and import
straight into a notebook.

### Why not the vendor library

Arroyo ships its own Python library
([ArroyoInst/arroyo_tec](https://github.com/ArroyoInst/arroyo_tec)), which was
read as a protocol reference. It is not used, because:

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
  reordering, and forgetting a device.

`test_gui` runs headless via Qt's offscreen platform and takes a couple of
minutes because it waits on real thread and timer behaviour.

## Hardware bring-up notes

Verified against an `Arroyo 4205-DR 230423052 v2.21` (a current-only 4200-series)
on 2026-08-18:

- `*IDN?` answers in the documented space-separated form, `Arroyo Model SN Ver
  Build` — **not** the comma-separated ILX style. `SN?`, `VER?` and `EQUIP?` all
  work and agree with it.
- A command addressed to a missing subsystem **stays silent** and queues
  `998,"Not supported"`. This is why capabilities come from the model number
  rather than from probing: probing a laser-only unit for a temperature queued two
  of those errors on every single connect.
- `REMSET?` reads `0` — the factory default, meaning the front panel cannot change
  the setpoint or the output while the instrument is in remote mode. `LOCAL` is
  accepted and is the only way back; there is **no query that reports
  remote/local state**, so the only proof the knob is live is the knob.
- `KNOB?` times out: it needs firmware 3.17+ and this unit is v2.21. Do not rely
  on it.

Still unconfirmed on hardware:

1. **If the median round trip is over 50 ms, set the FTDI Latency Timer from
   16 ms to 1 ms**: Device Manager → Ports → the COM port → Properties → Port
   Settings → Advanced → Latency Timer. Driver setting, not code, and the single
   biggest real-world speed-up for FTDI instruments.
2. The `TEC:T` write resolution. We send three decimals assuming the instrument
   keeps two and rounds the third; `TEC:SET:T?` will show what it actually holds.
   Needs a TEC-capable unit.
3. `LAS:LDI` units per model (mA vs A); set `laser_units` in the config to match.
4. Run the first ramp with the laser output **off**.

## Config

`%APPDATA%\ArroyoPanel\config.json`, or a `config.json` next to the code if one
exists. Written atomically with a `.bak` fallback; a corrupt file degrades to
defaults rather than preventing you from turning a laser off.

A panel names a temperature device and a current device. Same id twice is one
physical ComboSource; two different ids is a virtual combo; one id is a
single-channel unit. That is the whole abstraction — there is no special case
anywhere else in the code.
