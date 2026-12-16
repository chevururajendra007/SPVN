import os

# Tests log in hundreds of times with the same numbers; the real limits have their own test.
for k in ("OTP_SENDS_PER_HOUR", "OTP_TRIES_PER_PHONE_HOUR", "OTP_TRIES_PER_IP_HOUR", "OTP_SENDS_PER_IP_HOUR"):
    os.environ.setdefault(k, "100000")
