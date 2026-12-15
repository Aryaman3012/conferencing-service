#!/usr/bin/env python3
"""Verify Maqsam's Conferencing API (`POST https://api.{base_url}/v1/conferences`).

Validates the exact form payload locally (`--dry-run`) or places a live 2-party
conference test call to confirm the provider prerequisites from
`docs/conferencing-service-design.md`:
  1. Mix-minus per participant (does leg A hear its own audio?)
  2. Press-1 confirmation (`ConfirmUrl`) & leg-B dial timing
  3. Callback state machine vocabulary (hyphenated vs underscored events)

Examples:
    # Validate payload and print the exact curl command without dialing:
    python scripts/verify_maqsam_conference.py \\
        --first-party +918047361551 \\
        --second-party +919876543210 \\
        --confirm-url https://example.com/press1.mp3 \\
        --dry-run

    # Place a live test call using credentials from .env (or env vars):
    python scripts/verify_maqsam_conference.py \\
        --first-party +918047361551 \\
        --second-party +919876543210 \\
        --callback-url https://your-tunnel.ngrok-free.app/v1/webhooks/maqsam/conference?secret=dev
"""

from __future__ import annotations

import argparse
import asyncio
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.providers.base import ProviderCreateParams  # noqa: E402
from app.providers.maqsam import MaqsamConferenceProvider  # noqa: E402


def _build_curl(url: str, form_data: dict[str, str]) -> str:
    parts = [
        "curl -X POST",
        shlex.quote(url),
        '-u "$MAQSAM_ACCESS_KEY_ID:$MAQSAM_ACCESS_SECRET"',
        '-H "Content-Type: application/x-www-form-urlencoded"',
    ]
    for k, v in form_data.items():
        parts.append(f"--data-urlencode {shlex.quote(f'{k}={v}')}")
    return " \\\n  ".join(parts)


async def _run(args: argparse.Namespace) -> int:
    base_url = args.base_url or settings.maqsam_base_url or "mq.maqsam.com"
    key_id = args.access_key_id or settings.maqsam_access_key_id
    secret = args.access_secret or settings.maqsam_access_secret

    provider = MaqsamConferenceProvider(
        base_url=base_url,
        access_key_id=key_id,
        access_secret=secret,
    )

    params = ProviderCreateParams(
        conference_id="cli-verify",
        first_party=args.first_party,
        second_party=args.second_party,
        callback_url=args.callback_url,
        confirm_url=args.confirm_url,
        tune_url=args.tune_url,
        apology_url=args.apology_url,
        timeout_seconds=args.timeout,
        first_party_max_trials=args.max_trials,
        second_party_max_trials=args.max_trials,
    )

    form_data = provider.build_form_payload(params)
    print("Endpoint :", provider.endpoint_url)
    print("Form data:", form_data)
    print("\nEquivalent curl:")
    print(_build_curl(provider.endpoint_url, form_data))

    if args.dry_run:
        print("\n[dry-run] Validation passed. No call was placed.")
        return 0

    if not provider.is_configured:
        print(
            "\nERROR: Set MAQSAM_BASE_URL, MAQSAM_ACCESS_KEY_ID, and MAQSAM_ACCESS_SECRET "
            "(or pass --base-url / --access-key-id / --access-secret).",
            file=sys.stderr,
        )
        return 2

    res = await provider.create_conference(params)
    print(f"\nConference started! Provider ConferenceId = {res.provider_conference_id}")
    print("\nLive verification checklist (from conferencing-service-design.md):")
    print("  [ ] 1. Mix-minus: Does leg A receive ONLY leg B audio (no echo of its own speech)?")
    print("  [ ] 2. Press-1 gate: Did leg A hear ConfirmUrl and connect leg B upon pressing '1'?")
    print("  [ ] 3. Callback vocabulary: Check whether Event/FromState/ToState used hyphens or underscores.")
    print("  [ ] 4. Teardown: When one leg hangs up, does the conference terminate immediately?")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--first-party", required=True, help="Leg A number (agent DID or sales agent phone)")
    ap.add_argument("--second-party", required=True, help="Leg B number (lead phone)")
    ap.add_argument("--callback-url", default=None, help="Public CallbackUrl for state machine POSTs")
    ap.add_argument("--confirm-url", default=None, help="MP3 URL prompting FirstParty to press 1")
    ap.add_argument("--tune-url", default=None, help="MP3 URL played to FirstParty while SecondParty rings")
    ap.add_argument("--apology-url", default=None, help="MP3 URL played if SecondParty fails to connect")
    ap.add_argument("--timeout", type=int, default=300, help="Conference timeout in seconds (1..21600)")
    ap.add_argument("--max-trials", type=int, default=1, help="Retry attempts per party (0..10)")
    ap.add_argument("--base-url", default="", help="Maqsam {base_url} token (e.g. mq.maqsam.com)")
    ap.add_argument("--access-key-id", default="", help="Maqsam Basic Auth username")
    ap.add_argument("--access-secret", default="", help="Maqsam Basic Auth password")
    ap.add_argument("--dry-run", action="store_true", help="Validate payload and print curl without dialing")
    return asyncio.run(_run(ap.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
