"""The per-session token every form posts, so other sites cannot post."""

import secrets

from flask import abort, request, session

TOKEN = "csrf_token"  # nosec B105 - the form field's name, not a secret


def form_token() -> str:
    """This session's form token, created on first use."""
    if TOKEN not in session:
        session[TOKEN] = secrets.token_hex(16)
    return str(session[TOKEN])


def require_token() -> None:
    """Refuse a post that does not carry this session's token."""
    sent = request.form.get(TOKEN)
    if not sent or sent != session.get(TOKEN):
        abort(400, "The form expired: reload the page and try again.")
