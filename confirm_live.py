"""After a deploy, wait until the live site serves this build's data (the refresh workflow's last step).

GitHub Pages has reported a publish as successful while still serving the previous copy for an hour. This reads
the live data/status.json until its "updated" time reaches the one this build wrote, and exits 1 if it hasn't
after the time limit, so the run shows as failed and the worker's watchdog can alert.
"""
import json
import os
import sys
import time
import urllib.request

LIMIT = int(os.environ.get("CONFIRM_LIMIT", 300))  # seconds
EVERY = int(os.environ.get("CONFIRM_EVERY", 15))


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
    if live is None:
        print("::error::GitHub says the publish worked, but the live site couldn't be read for %d minutes." % (LIMIT // 60))
    else:
        print("::error::GitHub says the publish worked, but after %d minutes the live site still serves data from %s "
              "(this build: %s). Usually GitHub Pages catching up; the next refresh normally fixes it." % (LIMIT // 60, live, built))
    return 1


if __name__ == "__main__":
    sys.exit(main())
