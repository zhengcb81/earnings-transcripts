"""Reuse a successful batch of the same workflow on the same release branch."""

import json
import os
from pathlib import Path
import subprocess
from urllib.parse import quote


def api(path):
    return json.loads(
        subprocess.check_output(["gh", "api", path], text=True, encoding="utf-8")
    )


def previous(key, env, get):
    repo = env["GITHUB_REPOSITORY"]
    workflow = env["GITHUB_WORKFLOW_REF"].split(repo + "/", 1)[1].rsplit("@", 1)[0]
    branch = env["GITHUB_REF_NAME"]
    # The proof job only succeeds after all required platform shards succeed.
    # A successful reused run skips it and cannot become the source of a new proof.
    route = f"repos/{repo}/actions/workflows/{workflow.split('/')[-1]}/runs"
    page = 1
    while True:
        runs = get(
            f"{route}?event=workflow_dispatch&status=completed&branch={quote(branch, safe='')}"
            f"&per_page=100&page={page}"
        )["workflow_runs"]
        for run in runs:
            if (
                str(run["id"]) == env["GITHUB_RUN_ID"]
                or run["head_branch"] != branch
                or (run.get("head_repository") or {}).get("full_name") != repo
                or run["path"] != workflow
            ):
                continue
            jobs = get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")[
                "jobs"
            ]
            for job in jobs:
                if job["name"] != f"Release verified {key}":
                    continue
                if run["conclusion"] != "success":
                    return None
                if job["conclusion"] == "success":
                    return run["html_url"]
        if len(runs) < 100:
            return None
        page += 1


if __name__ == "__main__":
    from ci_scope import inputs_key, output

    key = inputs_key()
    try:
        url = previous(key, os.environ, api)
    except (OSError, subprocess.CalledProcessError):
        print("Previous release records unavailable; executing the requested batch.")
        url = None
    output("key", key)
    output("run", str(not url).lower())
    if url:
        print(f"Reusing {url}")
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open(
            "a", encoding="utf-8"
        ) as summary:
            print(
                f"Same tested inputs. [Successful release batch]({url})", file=summary
            )
