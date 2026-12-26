#!/usr/bin/env python3
"""Find the newest compatible Gecko checkpoint or downstream artifact."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


WORKFLOW = "ios-gecko-dispatch.yml"
VARIANT = "standard"
PER_PAGE = 100
MAX_PAGES = 100
PRIORITY = {"checkpoint": 0, "dist": 1, "ipa": 2}


class SearchLimitError(RuntimeError):
    """The repository has more artifacts than we can safely inspect."""


def _get_json(api_url: str, path: str, token: str, opener=urlopen):
    request = Request(
        f"{api_url.rstrip('/')}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with opener(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _artifact_kind(name: str, wrapper: str, artifact_scope: str) -> str | None:
    checkpoint = re.compile(
        rf"^maam-gecko-checkpoint-v2-{re.escape(wrapper)}-"
        rf"{re.escape(artifact_scope)}-{VARIANT}-[0-9]+-[0-9]+$"
    )
    if checkpoint.fullmatch(name):
        return "checkpoint"
    if name == f"maam-gecko-dist-v2-{wrapper}-{artifact_scope}-{VARIANT}":
        return "dist"
    if name == "account-manager-gecko-ios":
        return "ipa"
    return None


def _artifacts(api_url: str, repository: str, token: str, opener):
    # Most scheduled runs never receive a Mac and have no artifacts. Listing the
    # repository's artifacts avoids one API call per empty run (and rate limits).
    for page in range(1, MAX_PAGES + 1):
        query = urlencode({"per_page": PER_PAGE, "page": page})
        payload = _get_json(
            api_url, f"/repos/{repository}/actions/artifacts?{query}", token, opener
        )
        artifacts = payload.get("artifacts", [])
        yield from artifacts
        if len(artifacts) < PER_PAGE:
            return
    raise SearchLimitError("artifact search limit reached; refusing to discard older progress")


def discover(
    *,
    api_url: str,
    repository: str,
    ref_name: str,
    current_run_id: str,
    wrapper: str,
    source_ref: str,
    artifact_scope: str,
    target_tag: str,
    token: str,
    opener=urlopen,
):
    """Return the furthest compatible stage, newest within that stage.

    An older completed dist/IPA is more useful than a newer partial checkpoint.
    Failed or cancelled runs may still own valid artifacts, but active runs and
    artifacts from another workflow, tag, source revision or wrapper are ignored.
    """
    if not re.fullmatch(r"[a-f0-9]{40}", wrapper):
        raise ValueError("WRAPPER must be a full lowercase commit SHA")
    if not re.fullmatch(r"[a-f0-9]{40}", source_ref):
        raise ValueError("SOURCE_REF must be the resolved full lowercase source commit SHA")
    if not re.fullmatch(r"[a-f0-9]{16}", artifact_scope):
        raise ValueError("ARTIFACT_SCOPE must be a 16-character lowercase SHA-256 prefix")
    if target_tag and not re.fullmatch(r"ios-gecko-[A-Za-z0-9._-]+", target_tag):
        raise ValueError("TARGET_TAG must use the ios-gecko-* namespace")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("GITHUB_REPOSITORY must be owner/repository")
    if not token:
        raise ValueError("GH_TOKEN is required to inspect previous workflow artifacts")

    metadata_name = (
        "account-manager-gecko-ios-meta-v2-"
        f"{hashlib.sha256(source_ref.encode('utf-8')).hexdigest()[:16]}-{wrapper}-{artifact_scope}"
    )
    metadata_runs = set()
    candidates = []
    allowed_run_refs = {ref_name}
    if target_tag:
        allowed_run_refs.add(target_tag)
    for artifact in _artifacts(api_url, repository, token, opener):
        if artifact.get("expired"):
            continue
        run = artifact.get("workflow_run") or {}
        run_id = str(run.get("id", ""))
        if not run_id.isdecimal() or run_id == str(current_run_id):
            continue
        if run.get("head_branch") not in allowed_run_refs:
            continue
        name = artifact.get("name", "")
        if name == metadata_name:
            metadata_runs.add(run_id)
            continue
        kind = _artifact_kind(name, wrapper, artifact_scope)
        if kind is not None:
            candidates.append((
                PRIORITY[kind],
                _timestamp(artifact["created_at"]),
                int(artifact.get("id", 0)),
                {"kind": kind, "run_id": run_id, "artifact_name": name},
            ))

    if candidates:
        workflow = _get_json(
            api_url, f"/repos/{repository}/actions/workflows/{WORKFLOW}", token, opener
        )
        runs = {}
        for _, _, _, selection in sorted(candidates, key=lambda item: item[:3], reverse=True):
            run_id = selection["run_id"]
            if selection["kind"] == "ipa" and run_id not in metadata_runs:
                continue
            if run_id not in runs:
                runs[run_id] = _get_json(
                    api_url, f"/repos/{repository}/actions/runs/{run_id}", token, opener
                )
            run = runs[run_id]
            if (
                run.get("workflow_id") == workflow["id"]
                and run.get("head_branch") in allowed_run_refs
                and run.get("status") == "completed"
                and run.get("event") in ("workflow_dispatch", "push")
            ):
                return selection

    return {"kind": "", "run_id": "", "artifact_name": ""}


def write_outputs(path: str, selection: dict[str, str]) -> None:
    lines = []
    for key in ("kind", "run_id", "artifact_name"):
        value = selection.get(key, "")
        if "\n" in value or "\r" in value:
            raise ValueError("artifact metadata contains a newline")
        lines.append(f"{key}={value}\n")
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("a", encoding="utf-8") as stream:
        stream.writelines(lines)


def main() -> None:
    try:
        selection = discover(
            api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
            repository=os.environ["GITHUB_REPOSITORY"],
            ref_name=os.environ["RUN_REF_NAME"],
            current_run_id=os.environ["GITHUB_RUN_ID"],
            wrapper=os.environ["WRAPPER"],
            source_ref=os.environ["SOURCE_REF"],
            artifact_scope=os.environ["ARTIFACT_SCOPE"],
            target_tag=os.environ.get("TARGET_TAG", ""),
            token=os.environ["GH_TOKEN"],
        )
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"::warning::Could not inspect earlier Gecko artifacts; starting clean: {exc}")
        selection = {"kind": "", "run_id": "", "artifact_name": ""}
    write_outputs(os.environ["GITHUB_OUTPUT"], selection)
    if selection["kind"]:
        print(
            f"Found {selection['kind']} artifact from run {selection['run_id']}: "
            f"{selection['artifact_name']}"
        )
    else:
        print("No compatible Gecko checkpoint or downstream artifact found; starting fresh.")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, SearchLimitError) as exc:
        raise SystemExit(f"Gecko resume discovery failed: {exc}") from exc
