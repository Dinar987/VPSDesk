import json, sys, time
from remote import db, put, task

try:
    v = json.load(sys.stdin).get("rate_limits", {})
    out = {
        k: {f: v[k][f] for f in ("used_percentage", "resets_at") if f in v[k]}
        for k in ("five_hour", "seven_day")
        if isinstance(v.get(k), dict)
    }
    if out:
        put(db(task(sys.argv[1])), "claudeQuota", dict(out, observed=int(time.time())))
except (OSError, ValueError, KeyError):
    pass
print("VPS Desk")
