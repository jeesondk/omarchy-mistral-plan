"""Ask Mistral's billing API as Vibe does. Runs in Vibe's own Python, not the system's.

Vibe keeps a browser sign-in as rotating tokens in the system keyring, renews them
under its own lock and adds workspace headers. Borrowing its code keeps the plugin
from ever handling a token, or breaking Vibe's session by renewing one behind it.

Prints one JSON object: {"budget": ..., "subscription": ...}, each {"status", "body"},
or {"unavailable": reason}. Exits with UNSUPPORTED when this Vibe lacks the modules.
"""

import asyncio
import json
import sys

UNSUPPORTED = 3
API_BASE = "https://api.mistral.ai/v1"
MAX_RESPONSE_BYTES = 64 * 1024

try:
  from vibe.app_server._credential_selection import cli_process_credentials
  from vibe.core.platform_auth import MistralPlatformHTTPClient, PlatformCredentialUnavailable
except ImportError as error:
  print(f"mistral-plan: this Vibe can't be asked: {error}", file=sys.stderr)
  raise SystemExit(UNSUPPORTED)


API_HOST = "api.mistral.ai"


async def ask(client, path):
  # Vibe's client never follows redirects; asked outright so a later Vibe
  # can't change that under the plugin. An answer from anywhere but the API's
  # own HTTPS host is not read.
  response = await client.get(path, follow_redirects=False)
  url = response.request.url
  if url.scheme != "https" or url.host != API_HOST:
    raise ValueError("answer from outside the Mistral API")
  body = None
  if response.status_code == 200 and len(response.content) <= MAX_RESPONSE_BYTES:
    try:
      body = response.json()
    except ValueError:
      pass
  return {"status": response.status_code, "body": body}


async def read():
  credentials = cli_process_credentials("MISTRAL_API_KEY")
  async with MistralPlatformHTTPClient(base_url=API_BASE, credentials=credentials, timeout=15) as client:
    try:
      answer = {"budget": await ask(client, "billing/budget")}
    except PlatformCredentialUnavailable as error:
      return {"unavailable": error.required.reason}
    try:
      answer["subscription"] = await ask(client, "billing/subscription")
    except Exception as error:
      print(f"mistral-plan: subscription unavailable: {type(error).__name__}", file=sys.stderr)
    return answer


if __name__ == "__main__":
  try:
    result = asyncio.run(read())
  except Exception as error:
    # Only the type: a message could quote the request.
    print(f"mistral-plan: Vibe's request failed: {type(error).__name__}", file=sys.stderr)
    raise SystemExit(1)
  print(json.dumps(result))
