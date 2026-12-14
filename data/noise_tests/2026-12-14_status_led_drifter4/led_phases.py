# Runs on the Pi: shuffled LED phases, logging the system time of every change (JSON lines).
import json, os, random, subprocess, sys, time
from tdoa.drifter import led as L
PHASE_S, ROUNDS = 15.0, 8
led = L.Led()
def dim_frame(v):   # white at brightness v of 255 (the service never does this)
    z, o = L.TIMINGS["ucs1903"]; bits = "".join(o if c == "1" else z for c in f"{v:08b}" * 3)
    return bytes(L.LEAD_BYTES) + int(bits, 2).to_bytes(9, "big") + bytes(L.RESET_BYTES)
dim = dim_frame(128)
log = open(sys.argv[1], "w", buffering=1)
def put(**k): log.write(json.dumps(k) + "\n")
rng = random.Random()
try:
    for r in range(ROUNDS):
        order = ["off", "green", "white", "flash", "dim"]; rng.shuffle(order)
        for p in order:
            led.set("off"); time.sleep(0.5)
            t0 = time.time(); end = time.monotonic() + PHASE_S
            if p == "flash":
                while time.monotonic() < end:
                    a = time.time(); led.set("white"); time.sleep(0.1)
                    b = time.time(); led.set("off"); put(flash=[a, b]); time.sleep(rng.uniform(0.15, 0.45))
            else:
                os.write(led.fd, dim if p == "dim" else led.frames[p]); time.sleep(PHASE_S)
            put(phase=p, round=r, t0=t0, t1=time.time())
finally:
    led.set("off"); put(done=time.time())
    subprocess.run(["sudo", "-n", "systemctl", "start", "led"])
