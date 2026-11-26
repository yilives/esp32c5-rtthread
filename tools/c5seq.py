"""Reset the C5 once, then run several msh commands in the same session.

c5cmd.py and c5run.py both reset first, which is fine for one command but wrong
for anything stateful: `c5tcp` needs the association that `c5all` established, and
a reset in between wipes it. Measured that way: `c5tcp` on a freshly reset board
trips lwIP's own `tcpip_send_msg_wait_sem` assert ("Invalid mbox") because the
tcpip thread does not exist yet.

Usage: c5seq.py <PORT> "cmd1" "cmd2" ...
       c5seq.py <PORT> --wait 40 "cmd1" "cmd2"
"""
import subprocess
import sys
import time

import serial

PROMPT = b"msh >"

# Longest silence a command may produce before it is assumed finished.
# Measured: a 5 GHz scan prints nothing for ~10 s, association for ~15 s.
IDLE_LIMIT = 25.0


def main() -> int:
    args = sys.argv[1:]
    if len(args) < 2:
        print(__doc__)
        return 2

    port = args[0]
    rest = args[1:]
    wait = 8.0
    no_reset = False
    while rest and rest[0].startswith("--"):
        if rest[0] == "--wait":
            wait = float(rest[1])
            rest = rest[2:]
        elif rest[0] == "--no-reset":
            no_reset = True
            rest = rest[1:]
        else:
            break

    # Windows releases a serial handle asynchronously. A long session followed
    # immediately by another invocation fails inside read() with
    #
    #   SerialException: GetOverlappedResult failed (PermissionError(13, ...))
    #
    # which says "access denied", not "port busy" - and the third attempt then
    # works. Retrying the whole open/close is what makes repeated invocations
    # reliable; it is not a workaround for a board problem.
    # THE CH340 (COM25) DROPS OFF THE USB BUS REPEATEDLY ON THIS BENCH.
    #
    # Measured: `[System.IO.Ports.SerialPort]::GetPortNames()` loses COM25 for
    # seconds to minutes, then `pnputil /scan-devices` brings it back; the board
    # itself keeps running (it still answers ping on its Wi-Fi address while its
    # console port is absent). So the port is a peripheral problem, not a target
    # problem, and the tool has to wait for it instead of failing.
    #
    # FileNotFoundError is the "port is not there" case and is retried for longer
    # than the "handle still held" case above it.
    last_error = None
    for attempt in range(20):
        try:
            return _run_session(port, rest, wait, no_reset)
        except (serial.SerialException, OSError) as exc:
            last_error = exc
            # pyserial reports a vanished device as SerialException wrapping
            # FileNotFoundError, so `except FileNotFoundError` never fires. Match
            # the text instead - that is the case that needs the long wait.
            if "could not open port" in str(exc) or "FileNotFoundError" in str(exc) \
                    or "拒绝访问" in str(exc) or "PermissionError" in str(exc):
                # Nudge Windows to re-enumerate. Measured on this bench: the
                # CH340 (COM25) leaves the USB bus for seconds to minutes and
                # `pnputil /scan-devices` is what brings it back; the board itself
                # never stops running (it still answers ping while its console
                # port is absent).
                try:
                    subprocess.run(["pnputil", "/scan-devices"],
                                   capture_output=True, timeout=20)
                except Exception:
                    pass
                time.sleep(5.0)
            else:
                time.sleep(1.0 + attempt * 0.5)
    raise last_error


def _reopen(port, timeout_deadline):
    """Wait for a dropped USB serial link to come back and reopen it."""
    while time.time() < timeout_deadline:
        time.sleep(0.3)
        try:
            sp = serial.Serial(port, 115200, timeout=0.05, write_timeout=2.0)
            sp.reset_input_buffer()
            print("\n[serial link dropped and came back; continuing]\n",
                  file=sys.stderr)
            return sp
        except (serial.SerialException, OSError):
            continue
    return None

def _run_session(port, rest, wait, no_reset):
    with serial.Serial(port, 115200, timeout=0.05, write_timeout=2.0) as sp:
        # --no-reset: talk to the board AS IT IS.
        #
        # Every invocation used to reset, which is fine for one command and wrong
        # for anything that has to stay up across two tools. Measuring BLE
        # coexistence is exactly that: the BLE link is opened from the PC while
        # the board must keep the association that `c5all` established. Resetting
        # wiped it, so the next `c5iperf` ran against a stack that had never been
        # initialised and asserted "Invalid mbox" - which reads like a coexistence
        # bug and is not one.
        if not no_reset:
            # esptool polarity: DTR -> IO0, RTS -> EN.
            sp.dtr = True
            sp.rts = True
            time.sleep(0.2)
            sp.dtr = False
            time.sleep(0.1)
            sp.rts = False
        sp.reset_input_buffer()
        if no_reset:
            # Wake the shell without rebooting it.
            sp.write(b"\r\n")
            sp.flush()
            time.sleep(0.5)
            sp.reset_input_buffer()

        # Boot window: wait for the shell. A board that was not reset is already
        # at the prompt, so the budget only needs to cover the wake-up above.
        boot = bytearray()
        deadline = time.time() + (2 if no_reset else 12)
        while time.time() < deadline:
            chunk = sp.read(4096)
            if chunk:
                boot += chunk
                if PROMPT in boot:
                    break
        if PROMPT not in boot:
            sp.write(b"\r\n")
            sp.flush()
        print("=== boot ok (%d bytes) ===" % len(boot))

        for cmd in rest:
            sp.write((cmd + "\r\n").encode())
            sp.flush()

            # RETURN WHEN THE PROMPT COMES BACK, not after a fixed delay.
            #
            # `--wait` used to be how long to read, in full, for every command:
            #
            #     deadline = time.time() + wait
            #     while time.time() < deadline: out += sp.read(4096)
            #
            # So `--wait 700` with six commands took 4200 seconds regardless of
            # what the commands did, and a four-join sequence looked hung for
            # 20+ minutes with no output. It was not hung; it was sleeping.
            #
            # `--wait` is now an UPPER BOUND: reading stops as soon as the prompt
            # reappears, which is the only signal that the command finished.
            out = bytearray()
            deadline = time.time() + wait
            idle_since = time.time()
            while time.time() < deadline:
                try:
                    chunk = sp.read(4096)
                except (serial.SerialException, OSError):
                    # THE USB SERIAL/JTAG LINK DROPS DURING WI-FI ASSOCIATION.
                    #
                    # Watched directly: COM25 disappears from the port list for
                    # ~2 s while `c5join5` runs, then returns. A read in that
                    # window raises
                    #
                    #   GetOverlappedResult failed (PermissionError(13, ...))
                    #
                    # which reads like "the board died" and is not: the join
                    # completes, `c5stat` immediately afterwards shows
                    # `GOT_IP, associated ... connects=1`. Every earlier
                    # "serial denied" in this project's logs was this, and it was
                    # misread as a driver or flash problem.
                    #
                    # So: wait for the port to come back and keep reading. The
                    # command is NOT re-sent - it was accepted once and is running
                    # on the board.
                    sp = _reopen(port, timeout_deadline=deadline)
                    if sp is None:
                        break
                    idle_since = time.time()
                    continue
                if chunk:
                    out += chunk
                    idle_since = time.time()
                    # The prompt is printed after the command returns. Require it
                    # to arrive after some output, so a stale prompt from the
                    # previous command cannot end this one immediately.
                    # The prompt must END what has arrived, not merely appear in
                    # it. `PROMPT in out` matched the prompt left over from the
                    # PREVIOUS command as soon as a few bytes of WiFi log had
                    # arrived, so `c5join5` was cut off mid-connection - which
                    # looked exactly like the board rebooting mid-sequence and
                    # produced a false "join x4 restarts" reading.
                    if out.rstrip().endswith(PROMPT):
                        break
                elif (time.time() - idle_since) > IDLE_LIMIT and len(out) > 0:
                    # Fallback for a swallowed prompt. It has to be LONGER than
                    # the quietest legitimate pause: a Wi-Fi scan prints nothing
                    # for ~10 s, and at 3 s this cut `c5all` off after `set_ps`,
                    # which reads exactly like a hang in the driver.
                    break

            text = out.decode("utf-8", "replace").replace("\r", "")
            print("\n=== %s ===" % cmd)
            sys.stdout.write(text)

    return 0


if __name__ == "__main__":
    sys.exit(main())
