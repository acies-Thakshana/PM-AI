"""List every alarm profile of one SWP (SensiWatch) program. READ ONLY.

Standalone: needs only `requests` and `python-dotenv`; credentials come from backend/.env
(SWP_BASE_URL, SWP_SECURITY_KEY, SWP_USER, SWP_PASS and a subscription key, see below).

  GET /api/remote-configuration/external/external/alarm/profiles/{programId}

No trip id or monitor id is needed, only the program id. Alarm profiles belong to the Remote Config API, which has its
own subscription product: set SWP_REMOTE_CONFIG_KEY in backend/.env if you have that key, otherwise SWP_TRIP_KEY is
tried (HTTP 401/403 then means that key is not subscribed to Remote Config).

The full answer is saved to backend/data/swp_view/<program>/alarm_profiles.json.

Run from the backend folder:
    python scripts/swp_list_alarm_profiles.py              # program 651
    python scripts/swp_list_alarm_profiles.py --program 4521
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")

BASE_URL = os.getenv("SWP_BASE_URL", "https://api.sensiwatch.com").rstrip("/")
SECURITY_KEY = os.getenv("SWP_SECURITY_KEY", "")
KEY = os.getenv("SWP_REMOTE_CONFIG_KEY", "") or os.getenv("SWP_TRIP_KEY", "")
USER = os.getenv("SWP_USER", "")
PASSWORD = os.getenv("SWP_PASS", "")
CLIENT_ID = os.getenv("SWP_CLIENT_ID", "common_client_jwt")
CLIENT_SECRET = os.getenv("SWP_CLIENT_SECRET", "secret")


def call(method: str, path: str, key: str, token: str | None = None, **kwargs):
    headers = {"Ocp-Apim-Subscription-Key": key}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(method, BASE_URL + path, headers=headers, timeout=120, **kwargs)
    except requests.RequestException as exc:
        sys.exit(f"Could not reach the API: {exc}")
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, response.text


def get_token() -> str:
    status, body = call(
        "POST", "/api/security-external/external/auth/connect/token", SECURITY_KEY,
        data={"grant_type": "password", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
              "scope": "rtweb.api offline_access", "username": USER, "password": PASSWORD},
    )
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        sys.exit(f"Login failed ({status}): {str(body)[:300]}")
    return body["access_token"]


def profile_rows(body) -> list:
    """The list of profiles, whether the API returns a bare list or wraps it (records / items / data)."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for name in ("records", "items", "data", "profiles", "result"):
            if isinstance(body.get(name), list):
                return body[name]
    return []


def main() -> None:
    parser = argparse.ArgumentParser(description="List all alarm profiles of a SWP program (read only).")
    parser.add_argument("--program", default="651", help="program id (default 651)")
    args = parser.parse_args()
    if not (SECURITY_KEY and KEY and USER and PASSWORD):
        sys.exit("Set SWP_SECURITY_KEY, SWP_USER, SWP_PASS and SWP_REMOTE_CONFIG_KEY (or SWP_TRIP_KEY) in backend/.env")

    token = get_token()
    status, body = call("GET", f"/api/remote-configuration/external/external/alarm/profiles/{args.program}", KEY, token)
    print(f"GET alarm profiles of program {args.program}: HTTP {status}")
    if status >= 400:
        print(str(body)[:600])
        if status in (401, 403):
            print("-> The key is not subscribed to Remote Config (or the user has no permission). "
                  "Set SWP_REMOTE_CONFIG_KEY in backend/.env.")
        sys.exit(1)

    out = BACKEND_DIR / "data" / "swp_view" / args.program / "alarm_profiles.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(body, indent=2, ensure_ascii=False), encoding="utf-8")

    rows = profile_rows(body)
    print(f"{len(rows)} alarm profile(s). Full answer saved to {out}\n")
    for row in rows:
        if isinstance(row, dict):
            # print the id and name whatever the API calls them, then every other simple field
            ident = next((row[k] for k in row if k.lower() in ("id", "alarmprofileid", "profileid")), "?")
            name = next((row[k] for k in row if k.lower() in ("name", "profilename", "alarmprofilename")), "?")
            extras = {k: v for k, v in row.items() if not isinstance(v, (dict, list)) and v not in (None, "")}
            print(f"- {name}  (id {ident})")
            print("    " + json.dumps(extras, ensure_ascii=False)[:300])
        else:
            print(f"- {row}")
    if not rows:
        print(json.dumps(body, indent=2, ensure_ascii=False)[:1500])


if __name__ == "__main__":
    main()
