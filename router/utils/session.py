from __future__ import annotations

from router.config import APP_CONFIG

# Fixed priority order across the supported agents. Headers are matched
# case-insensitively; the session id is stored as the header sent it, without
# an agent prefix, because the user-agent column already identifies the agent.
# The one exception is the trivial chrys role below (issue #376).
SESSION_HEADERS = (
    "Chrys-Session-Id",
    "X-Session-Affinity",
    "x-session-id",
    "X-Snap-Traceid",
    "X-Run-Id",
    "sssc-harness-ses-id",
)

# Chrys (iCode) stamps every model call with its purpose. A trivial purpose
# is stored under the session "{role}/{id}", so router.forced_routing_sessions
# can match every request of that role by its "{role}/*" entry and send it to
# the routing model (issue #376). Every other purpose keeps the id as sent.
CHRYS_REQUEST_ROLE_HEADER = "Chrys-Request-Role"
# requests.session is a 255-char column.
SESSION_MAX_LENGTH = 255


def is_forced_routing_session(session: str | None) -> bool:
    """True when ``session`` is listed in ``router.forced_routing_sessions``
    (issue #357). An entry matches exactly after stripping; an entry ending in
    ``*`` matches every session that starts with the text before it, which is
    how the chrys roles match: ``pet/*`` covers every ``pet/{id}`` session."""
    if not isinstance(session, str) or not session.strip():
        return False
    session = session.strip()
    for name in APP_CONFIG.get("router", {}).get("forced_routing_sessions") or []:
        name = str(name).strip()
        if name.endswith("*"):
            # A bare "*" would force every session: a typo, not a rule.
            prefix = name[:-1].strip()
            if prefix and session.startswith(prefix):
                return True
        elif session == name:
            return True
    return False


def extract_session_id(headers: dict | None) -> str | None:
    """The session id to store in ``requests.session``.

    A request that carries Chrys-Request-Role is stored as ``{role}/{id}``
    when that is a forced session, i.e. for the trivial chrys purposes
    (issue #376). Every other request keeps the id exactly as the header sent
    it, so a conversation keeps one session whatever roles it calls.
    """
    if not headers:
        return None
    lowered = {str(key).lower(): value for key, value in headers.items()}
    role = str(lowered.get(CHRYS_REQUEST_ROLE_HEADER.lower()) or "").strip()
    for header in SESSION_HEADERS:
        value = lowered.get(header.lower())
        if value is None:
            continue
        session_id = str(value).strip()
        if not session_id:
            continue
        if role:
            forced_session = f"{role}/{session_id}"[:SESSION_MAX_LENGTH]
            if is_forced_routing_session(forced_session):
                return forced_session
        return session_id[:SESSION_MAX_LENGTH]
    return None
