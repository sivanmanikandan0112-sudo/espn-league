"""After a deploy, wait until the live site serves this build's data (the refresh workflow's last step).

GitHub Pages has reported a publish as successful while still serving the previous copy for an hour. This reads
the live data/status.json until its "updated" time reaches the one this build wrote, and exits 1 if it hasn't
after the time limit, so the run shows as failed and the worker's watchdog can alert.

With CONFIRM_RETRY set (the first check, before the workflow publishes again) a miss is only a warning; exit 1 still
tells the workflow to publish again, and the step itself doesn't fail the run.
"""
import json
import os
import sys
import time
import urllib.request

LIMIT = int(os.environ.get("CONFIRM_LIMIT", 300))  # seconds
EVERY = int(os.environ.get("CONFIRM_EVERY", 15))
RETRY = bool(os.environ.get("CONFIRM_RETRY"))
SOFT = bool(os.environ.get("CONFIRM_SOFT"))  # the last check: warn, don't fail (the watchdog alerts on stale data)
LEVEL = "warning" if SOFT else "error"


def main():
    built = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "site", "data", "status.json")))["updated"]
    base = (os.environ.get("PAGE_URL") or "").rstrip("/")
    if not base:
        print("::warning::No page URL from the deploy step; skipped the live check")
        return 0
    start, live = time.time(), None
    while True:
        try:
            req = urllib.request.Request("%s/data/status.json?t=%d" % (base, time.time() * 1000), headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=20) as r:
                live = json.load(r).get("updated")
        except Exception as e:  # a blip reading the site isn't the problem this checks for: keep trying
            print("  couldn't read the live site yet (%s)" % e)
        waited = time.time() - start
        if live and live >= built:  # ISO times in UTC compare correctly as text
            print("Live after %ds: the site serves data from %s" % (waited, live))
            return 0
        if waited >= LIMIT:
            break
        time.sleep(EVERY)
    mins = "%d minutes" % (LIMIT // 60) if LIMIT >= 120 else "%d seconds" % LIMIT
    if RETRY:
        print("::warning::The live site didn't show this build after %s (it serves data from %s; this build: %s). "
              "Publishing it again." % (mins, live or "unreadable", built))
    elif live is None:
        print("::%s::GitHub says the publish worked, but the live site couldn't be read for %s." % (LEVEL, mins))
    else:
        print("::%s::GitHub says the publish worked, but after %s the live site still serves data from %s "
              "(this build: %s), even after publishing it twice.%s" % (LEVEL, mins, live, built,
              " The next refresh publishes again; if the data goes stale, the watchdog alerts the admins." if SOFT else ""))
    return 0 if SOFT else 1


if __name__ == "__main__":
    sys.exit(main())
