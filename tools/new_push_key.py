"""Make a new Web Push (VAPID) key pair for the reminders.

The private key goes straight into the GitHub secret VAPID_PRIVATE (it is
never written to disk). The public key is written to vapid-public.txt next
to this folder, to be pasted into index.html (VAPID_PUB).
Run:  python tools/new_push_key.py
"""
import base64
import os
import subprocess
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

GH = r"C:\Program Files\GitHub CLI\gh.exe"
REPO = "surveyorahmedecc-web/daily-dashboard"

key = ec.generate_private_key(ec.SECP256R1())
b64 = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
private = b64(key.private_numbers().private_value.to_bytes(32, "big"))
public = b64(key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))

r = subprocess.run([GH, "secret", "set", "VAPID_PRIVATE", "--repo", REPO], input=private.encode())
if r.returncode:
    sys.exit("لم يتم حفظ السر في GitHub")
out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vapid-public.txt")
with open(out, "w") as f:
    f.write(public)
print("OK - public key saved to", out)
