"""Shared by every part of the system: the live-stream wire formats (protocol.py), the real-time
capture clock (clock.py), the streaming decimator (dsp.py), buoy status (status.py) and test calls
(testcalls.py, also the tdoa-testcall command).

This package also runs on the Pis (push.sh copies it there), so its modules may only import the
standard library, numpy and each other; tests/test_stream.py checks this.
"""
