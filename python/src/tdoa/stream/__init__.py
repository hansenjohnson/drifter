"""Live streaming of buoy audio and status (recorder tap -> stream_tx on the Pi -> stream_rx on the boat).

This package also runs on the Pis (push.sh copies it there), so its modules may only import the
standard library, numpy and each other; tests/test_stream.py checks this.
"""
