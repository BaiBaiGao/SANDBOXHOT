"""Print the public halves only. Nothing secret is printed or stored."""
import os
from seal import face
for i in range(4):
    s = os.getenv(f"K{i}") or ""
    print(f"[r18-pub] slot {i}", face(s, i) if s else "missing", flush=True)
