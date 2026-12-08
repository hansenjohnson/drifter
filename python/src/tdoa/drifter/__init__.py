"""Runs on the buoy Pis: stream_tx (tx.py), the live-streaming sender.

push.sh copies this package and tdoa.common to the Pis, so its modules may only import the
standard library, numpy, tdoa.common and each other; tests/test_stream.py checks this.
"""
