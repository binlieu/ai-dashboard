# Codex task spec: re-find cameras and plugs that move to a new IP

Effort: high

## Goal
When the router hands a camera, plug or switch a new IP address (typically after an internet or
power outage), the running dashboard finds it again within a few minutes, by MAC address, without
a restart.

## Why it breaks today
- Devices are stored by MAC only; the IP is looked up from the macOS ARP table (`arp -an`).
- `DashboardApplication.refresh_once` (app/server.py) runs every 60 s but only reads the ARP table.
  It never scans the network. The Mac has never talked to the camera's *new* IP, so the new
  address is not in the ARP table, the lookup returns `None`, and the code keeps the old IP forever.
  The only network sweep (`sweep_local_network`, pings every host in the /24) runs at startup and
  when a camera or device is being added.
- If the old ARP entry has not expired yet, the lookup even returns the old, wrong IP.
- `DeviceService._exchange` (app/devices.py) has the same gap: after a failed read it re-reads the
  ARP table but never sweeps.

## Scope — touch ONLY these
- app/discovery.py
- app/server.py
- app/devices.py
- app/__main__.py (wiring only)
- tests/test_discovery.py, tests/test_server.py, tests/test_devices.py (add tests; keep existing ones passing)
Do NOT modify anything else. Do NOT modify any `tests/*_acceptance.py` file or tests/test_security.py.
You MAY rewrite the existing test `test_background_refresh_applies_once_and_never_sweeps` in
tests/test_server.py, because background refresh now sweeps (rate-limited) by design.

## Acceptance tests (written by Claude — do NOT modify)
- tests/test_refind_acceptance.py — `/usr/bin/python3 -m unittest tests.test_refind_acceptance`;
  all must pass. Do not edit, skip, or weaken these tests; if one looks wrong, stop and say why in
  your final message instead of changing it. They fix the exact names and signatures:
  `Rescan(sweep, clock=...)` with `__call__()` and `reset()`; `relocate(mac, current, reachable=,
  lookup_all=, rescan=)`; `DashboardApplication(..., rescan=, lookup_all=, camera_reachable=)`.

## What to do
1. **app/discovery.py**
   - `ips_for_mac(mac, arp_text=None) -> list[str]`: every valid IPv4 the ARP table maps to that MAC,
     in table order, de-duplicated. Same `arp -an` call, timeout and error handling as `ip_for_mac`.
     Keep `ip_for_mac` and `parse_arp` behaving exactly as now (existing tests rely on them).
   - `port_open(ip, port, timeout=1.0) -> bool`: plain TCP connect then close; `False` on any
     `OSError`/timeout or invalid IP. No data sent.
   - `class Rescan(sweep, clock=time.monotonic)`: rate-limits a sweep with back-off.
     `__call__()` runs the sweep and returns `True` if allowed, else `False` without sweeping.
     The first call always runs. After each run the next one is allowed 120 s, then 300 s, then
     900 s (ceiling) after the previous run started. `reset()` (called when a moved device is
     found) puts the next wait back to 120 s, measured from the last run. Thread-safe; if another
     thread is already sweeping, return `False` immediately instead of waiting. Exceptions from
     the sweep are swallowed (still counted as a run).
   - `relocate(mac, current, reachable, lookup_all=ips_for_mac, rescan=None) -> str | None`:
     a. If `current` is a valid IP, `reachable(current)` is true, and `current` is in `lookup_all(mac)`
        (checked after the reachability probe, which refreshes the ARP entry), return `current`.
     b. Otherwise return the first IP from `lookup_all(mac)` that is not `current` and is reachable.
     c. If none, and `rescan` is given, call `rescan()`; if it ran, repeat step b.
     d. Return `None` if nothing was found. Callers treat `None` as "keep what you have".
     If an IP other than `current` is returned after a rescan ran, call `rescan.reset()` when it has one.
2. **app/server.py** — `DashboardApplication`
   - New constructor arguments `rescan=None` (default `Rescan(self.sweep)`) and
     `lookup_all=ips_for_mac`.
   - `refresh_once`: for each camera call `relocate(mac, current_ip, reachable=lambda ip: port_open(ip, 19443))`
     with the rescan. Injectable `reachable` for tests (constructor argument
     `camera_reachable=None`, default the port-19443 probe; port 19443 is where go2rtc reads the
     Kasa stream, see app/go2rtc.py `probe_camera`). Verified on real cameras: a bare TCP connect
     to 19443 succeeds while go2rtc streams, and does not disturb the stream.
   - **Do the probing and the sweep without holding `self.lock`.** Take a snapshot of cameras and
     current IPs under the lock, probe outside it, then under the lock apply only results for cameras
     that still exist and whose IP did not change meanwhile. Then, if anything changed, call
     `self.bridge.apply(self.camera_list())` exactly as now.
   - Keep the rule "a camera that is not found keeps its current IP" (no flapping, no blanking an
     active stream).
   - Leave the add-camera path (immediate `self.sweep()` when not found) unchanged.
3. **app/devices.py** — `DeviceService`
   - New constructor argument `rescan=None` (default `Rescan(self.sweep)`) and
     `reachable=None` (default: `port_open(ip, 9999) or port_open(ip, 80)`; Kasa plugs answer on
     9999 (legacy) or 80 (KLAP)).
   - **Button presses stay fast.** In `_exchange` (also used by `set_state`) keep today's behaviour:
     on failure, only a plain ARP re-lookup, no probes, no rescan. Never repeat a write.
   - **Background poll only:** when a background read of a device fails or its IP is unknown, call
     `relocate(...)` with the rescan to update the remembered IP for the next poll. Do this at most
     once per 120 s per device (devices in the "unknown" state are retried every 3 s; they must not
     pay probes each time). Do not hold `self._lock` while probing or sweeping.
   - Leave `add` unchanged.
4. **app/__main__.py**: create one `Rescan(sweep_local_network)` and pass it to both
   `DeviceService` and `DashboardApplication`, so the two never sweep more than once per interval
   between them.

## Constraints
- Python 3.9 standard library only. Match the existing style.
- No new subprocess calls beyond the existing `arp`, `ping`, `route`, `ipconfig`; argument lists only, never a shell.
- Nothing prints or logs credentials. Don't log IPs or MACs either (the repo is public; keep logging as is).
- Run the suite with: `/usr/bin/python3 -m unittest discover -s tests -t .`

## Done when
- [ ] New unit tests cover: `ips_for_mac` with several entries and `(incomplete)` lines; `Rescan`
      interval, first-call, concurrent-call and exception behaviour; each `relocate` branch;
      a swapped address (old IP reachable but ARP maps it to another MAC) not being kept;
      a button press failure never probing or sweeping; per-device relocate limit;
      `refresh_once` moving a camera whose old IP is unreachable to the new IP found only after a
      rescan, and calling `bridge.apply`; `refresh_once` keeping the IP when nothing is found;
      `refresh_once` not holding `self.lock` while probing (e.g. a probe that asserts the lock is
      free from another thread); a device whose read fails being re-found at its new IP for the next poll.
- [ ] tests/test_refind_acceptance.py passes unmodified, and the full suite passes.
