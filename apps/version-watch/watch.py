"""Check upstream GitHub releases for manually pinned homelab workloads and
POST a signed webhook to Grok Bot when a new release is detected.

State (last notified version per app) is stored in ConfigMap
version-watch-state in the version-watch namespace so each release is
reported once."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

API = "https://kubernetes.default.svc"
ACCOUNT = "/var/run/secrets/kubernetes.io/serviceaccount"
STATE_CM = "version-watch-state"
STATE_KEY = "last_notified.json"
USER_AGENT = "homelab-version-watch/1.0"

APPS: list[dict[str, str]] = [
    {"app": "aiostreams", "namespace": "stremio", "kind": "deployments", "workload": "aiostreams", "container": "aiostreams", "repo": "Viren070/AIOStreams"},
    {"app": "aiometadata", "namespace": "stremio", "kind": "deployments", "workload": "aiometadata", "container": "aiometadata", "repo": "cedya77/aiometadata"},
    {"app": "home-assistant", "namespace": "home-automation", "kind": "statefulsets", "workload": "homeassistant", "container": "homeassistant", "repo": "home-assistant/core"},
    {"app": "zigbee2mqtt", "namespace": "home-automation", "kind": "deployments", "workload": "z2m", "container": "z2m", "repo": "Koenkk/zigbee2mqtt"},
    {"app": "openposterdb", "namespace": "stremio", "kind": "deployments", "workload": "openposterdb", "container": "openposterdb", "repo": "pnrxa/openposterdb"},
    {"app": "grimmory", "namespace": "grimmory", "kind": "deployments", "workload": "grimmory", "container": "grimmory", "repo": "grimmory-tools/grimmory"},
    {"app": "shelfarr", "namespace": "shelfarr", "kind": "deployments", "workload": "shelfarr", "container": "shelfarr", "repo": "pedro-revez-silva/shelfarr"},
    {"app": "wallabag", "namespace": "wallabag", "kind": "deployments", "workload": "wallabag", "container": "wallabag", "repo": "wallabag/wallabag"},
    {"app": "wine-tracker", "namespace": "wine-tracker", "kind": "deployments", "workload": "wine-tracker", "container": "wine-tracker", "repo": "xenofex7/ha-wine-tracker"},
    {"app": "antennarr", "namespace": "antennarr", "kind": "deployments", "workload": "antennarr", "container": "antennarr", "repo": "fxPPC/Antennarr"},
    {"app": "threadfin", "namespace": "threadfin", "kind": "deployments", "workload": "threadfin", "container": "threadfin", "repo": "Threadfin/Threadfin"},
    {"app": "calibre", "namespace": "default", "kind": "deployments", "workload": "calibre", "container": "calibre", "repo": "kovidgoyal/calibre"},
]


def read_sa_file(name: str) -> str:
    with open(f"{ACCOUNT}/{name}", encoding="utf-8") as fh:
        return fh.read().strip()


def k8s_request(method: str, path: str, body: dict | None = None) -> dict:
    token = read_sa_file("token")
    ctx = ssl.create_default_context(cafile=f"{ACCOUNT}/ca.crt")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{API}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, context=ctx, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_image_tag(image: str) -> str:
    without_digest = image.split("@", 1)[0]
    last_slash = without_digest.rfind("/")
    last_colon = without_digest.rfind(":")
    if last_colon > last_slash:
        return without_digest[last_colon + 1 :]
    return "latest"


def get_deployed_tag(app: dict[str, str]) -> str:
    path = f"/apis/apps/v1/namespaces/{app['namespace']}/{app['kind']}/{app['workload']}"
    obj = k8s_request("GET", path)
    containers = obj.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    for c in containers:
        if c.get("name") == app["container"]:
            return extract_image_tag(c["image"])
    raise RuntimeError(f"container {app['container']} not found in {app['namespace']}/{app['workload']}")


def get_latest_github_release(repo: str) -> tuple[str, str]:
    latest_url = f"https://github.com/{repo}/releases/latest"
    req = urllib.request.Request(latest_url, headers={"User-Agent": USER_AGENT}, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            req_get = urllib.request.Request(latest_url, headers={"User-Agent": USER_AGENT}, method="GET")
            with urllib.request.urlopen(req_get, timeout=20) as resp:
                final_url = resp.geturl()
        else:
            raise

    match = re.search(r"/releases/tag/([^/?#]+)$", final_url)
    if match:
        tag = urllib.parse.unquote(match.group(1))
        return tag, final_url

    # Fallback for repos with only prereleases (where /releases/latest redirects to /releases)
    releases_url = f"https://github.com/{repo}/releases"
    req_rel = urllib.request.Request(releases_url, headers={"User-Agent": USER_AGENT}, method="GET")
    with urllib.request.urlopen(req_rel, timeout=20) as resp:
        html = resp.read(512 * 1024).decode("utf-8", errors="replace")
    m = re.search(rf"/{re.escape(repo)}/releases/tag/([^\"/?#]+)", html, re.IGNORECASE)
    if not m:
        raise RuntimeError(f"no release tag found at {releases_url}")
    tag = urllib.parse.unquote(m.group(1))
    return tag, f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}"


def normalize_version(version: str) -> str:
    v = version.strip()
    if v.startswith(("v", "V")):
        v = v[1:]
    v = re.sub(r"-ls\d+$", "", v, flags=re.IGNORECASE)
    return v.lower()


def load_state(namespace: str) -> tuple[dict[str, str], bool]:
    try:
        cm = k8s_request("GET", f"/api/v1/namespaces/{namespace}/configmaps/{STATE_CM}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {}, False
        raise
    raw = (cm.get("data") or {}).get(STATE_KEY, "{}")
    return json.loads(raw), True


def save_state(namespace: str, state: dict[str, str], exists: bool) -> None:
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": STATE_CM,
            "namespace": namespace,
        },
        "data": {
            STATE_KEY: json.dumps(state, sort_keys=True, indent=2),
        },
    }
    if exists:
        k8s_request("PUT", f"/api/v1/namespaces/{namespace}/configmaps/{STATE_CM}", cm)
    else:
        k8s_request("POST", f"/api/v1/namespaces/{namespace}/configmaps", cm)


def post_webhook(url: str, secret: str, payload: dict) -> int:
    body = json.dumps(payload, separators=(",", ":"))
    ts = int(time.time())
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.{body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "X-Homelab-Signature": f"t={ts},v1={sig}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def main() -> int:
    namespace = read_sa_file("namespace")
    webhook_url = os.environ.get("WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not webhook_url or not webhook_secret:
        print("ERROR: WEBHOOK_URL or WEBHOOK_SECRET is missing", file=sys.stderr)
        return 1

    last_notified, state_exists = load_state(namespace)
    updates: list[dict[str, str]] = []
    errors = 0

    print(f"{'app':<16} | {'deployed':<16} | {'latest':<16} | status")
    print("-" * 74)

    for entry in APPS:
        app = entry["app"]
        repo = entry["repo"]
        try:
            deployed = get_deployed_tag(entry)
            latest, release_url = get_latest_github_release(repo)
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"{app:<16} | {'?':<16} | {'?':<16} | error: {exc}")
            continue

        norm_deployed = normalize_version(deployed)
        norm_latest = normalize_version(latest)
        prev_notified = last_notified.get(app, "")

        if norm_latest == norm_deployed:
            status = "up-to-date"
        elif prev_notified and normalize_version(prev_notified) == norm_latest:
            status = "already-notified"
        else:
            status = "update-available"
            updates.append(
                {
                    "app": app,
                    "repo": repo,
                    "deployed": deployed,
                    "latest": latest,
                    "release_url": release_url,
                }
            )
        print(f"{app:<16} | {deployed:<16} | {latest:<16} | {status}")

    if errors > len(APPS) / 2:
        print(f"ERROR: too many check failures ({errors}/{len(APPS)})", file=sys.stderr)
        return 1

    if updates:
        payload = {
            "updates": updates,
            "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        try:
            status_code = post_webhook(webhook_url, webhook_secret, payload)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: webhook POST failed: {exc}", file=sys.stderr)
            return 1
        if not (200 <= status_code < 300):
            print(f"ERROR: webhook returned HTTP {status_code}", file=sys.stderr)
            return 1
        print(f"webhook: sent {len(updates)} update(s) (HTTP {status_code})")
        for u in updates:
            last_notified[u["app"]] = u["latest"]
        save_state(namespace, last_notified, state_exists)
        print(f"state: saved {STATE_CM} ({len(last_notified)} entries)")
    else:
        if not state_exists:
            save_state(namespace, last_notified, False)
        print("webhook: skipped (no new updates)")

    return 0


if __name__ == "__main__":
    sys.exit(main())

