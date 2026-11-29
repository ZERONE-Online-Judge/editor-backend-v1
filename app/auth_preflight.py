"""Read-only deployment probe: an unsigned-in caller must be rejected normally."""

from fastapi import HTTPException
from starlette.requests import Request
from .config import get_settings
from .shared_auth import call
from . import sso_auth


def main():
    request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 0)})
    try:
        if get_settings().auth_mode == "sso":
            sso_auth.call("session", {"session_token": "editor-preflight-no-session"})
        else:
            call(request, "me")
    except HTTPException as error:
        if (
            error.status_code == 401
            and error.detail.get("code") == "authentication_required"
        ):
            print("Central shared authentication and TLS verified.")
            return
    except Exception:
        pass
    raise SystemExit(
        "Central shared authentication preflight failed; keep the current release and check the private configuration."
    )


if __name__ == "__main__":
    main()
