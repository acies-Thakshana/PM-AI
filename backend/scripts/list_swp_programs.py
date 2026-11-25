"""Print what the SWP login token says about this account (it may list the program ids you can use).

The SWP guide documents no "list programs" call: every endpoint takes a ProgramID in the URL. The bearer token is a
JWT, so its claims are decoded here (no signature check, nothing is sent anywhere) to see whether program ids are in it.

Run from backend/:  python scripts/list_swp_programs.py
"""
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config  # noqa: E402  (loads backend/.env)
from app.services.swp import client  # noqa: E402


def claims_of(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def main() -> None:
    claims = claims_of(client.get_token())
    print(f"Configured SWP_PROGRAM_ID: {config.SWP_PROGRAM_ID or '(not set)'}\n")
    print("Token claims:")
    for key, value in claims.items():
        print(f"  {key}: {value}")
    hits = {k: v for k, v in claims.items() if "program" in k.lower()}
    print("\nProgram-related claims:", hits or "none -- ask your Sensitech program manager for the ids")


if __name__ == "__main__":
    main()
