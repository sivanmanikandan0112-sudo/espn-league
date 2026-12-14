"""Publish this run's site to GitHub Pages under a commit of its own (the refresh workflow's publish step).

actions/deploy-pages names every deployment after the run's commit, and game-day refreshes publish the same commit
dozens of times (only the data changes). Pages wants a unique version per deployment: given a repeat it answers
"success" at once and sometimes never swaps the files in (Dec 13: 33 runs stuck, some for half an hour). The version
must be a real commit (any other name is a 404), so the workflow's first job makes a throwaway commit object with
main's files (PAGES_VERSION; no branch moves) and this publishes under it, then waits for Pages to finish for real.

Never prints the tokens it uses.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
LIMIT = int(os.environ.get("PUBLISH_LIMIT", 600))  # seconds to wait for Pages to finish
DONE, FAILED = "succeed", ("deployment_failed", "deployment_content_failed", "deployment_cancelled", "deployment_lost",
                           "deployment_perms_error", "deployment_attempt_error")


def call(url, token, data=None, scheme="Bearer"):
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 method="POST" if data is not None else "GET",
                                 headers={"Authorization": "%s %s" % (scheme, token), "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                                          "User-Agent": "espn-league-refresh"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # the status and GitHub's message only, never the request
        raise RuntimeError("HTTP %s from %s: %s" % (e.code, url.split("?")[0], e.read().decode("utf-8", "replace")[:300]))


def main():
    token = os.environ.get("GITHUB_TOKEN")
    run, version = os.environ.get("GITHUB_RUN_ID"), os.environ.get("PAGES_VERSION", "")
    oidc_url, oidc_req = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"), os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not (token and run and REPO and oidc_url and oidc_req and len(version) == 40):
        print("::error::Missing the run's token, id, OIDC settings or deploy commit; can't publish through the Pages API")
        return 1
    try:
        arts = call("%s/repos/%s/actions/runs/%s/artifacts?name=github-pages" % (API, REPO, run), token).get("artifacts") or []
        if not arts:
            print("::warning::This run has no github-pages artifact to publish")
            return 1
        oidc = call(oidc_url, oidc_req, scheme="bearer").get("value")
        dep = call("%s/repos/%s/pages/deployments" % (API, REPO), token,
                   {"artifact_id": arts[0]["id"], "pages_build_version": version, "oidc_token": oidc})
        print("Created Pages deployment %s (version %s)" % (dep.get("id"), version))
        status_url, start, status = dep.get("status_url"), time.time(), None
        while time.time() - start < LIMIT:
            time.sleep(5)
            try:
                status = call(status_url, token).get("status")
            except RuntimeError as e:  # a blip reading the status isn't a failed publish: keep asking
                print("  couldn't read the status yet (%s)" % e)
                continue
            if status == DONE:
                print("Pages finished publishing after %ds" % (time.time() - start))
                out = os.environ.get("GITHUB_OUTPUT")
                if out and dep.get("page_url"):
                    with open(out, "a") as f:
                        f.write("page_url=%s\n" % dep["page_url"])
                return 0
            if status in FAILED:
                print("::warning::Pages reported %s for the new deployment" % status)
                return 1
        print("::warning::Pages hadn't finished after %ds (last status: %s)" % (LIMIT, status))
        return 1
    except Exception as e:  # noqa: BLE001 - report it; the confirm step after this decides whether the run fails
        print("::warning::Publishing under the deploy commit failed (%s); the standard publish runs instead" % e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
