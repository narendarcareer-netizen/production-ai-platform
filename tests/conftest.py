"""Test setup: configure the gateway BEFORE app.main is imported.

Settings are read from the environment at import time, so the keys and
limits below must be in place before any test module imports the app.
"""
import os

os.environ.setdefault("API_KEYS", "key-a,key-b,key-ratelimit,key-headers")
os.environ.setdefault("RATE_LIMIT_CAPACITY", "5")
os.environ.setdefault("RATE_LIMIT_REFILL_PER_SEC", "1")
os.environ.setdefault("CANARY_WEIGHTS", "v1=90,v2=10")
