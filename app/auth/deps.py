import base64
from functools import lru_cache
from typing import Any
from typing import Dict
from typing import Optional

import requests
import jwt
from fastapi import Header
from fastapi import HTTPException
from fastapi import Request
from fastapi import status
from google.api_core import exceptions as gcp_exceptions
from opteryx_shared_services.logging import get_logger

from app.auth.external_auth import authenticate_with_external_service
from opteryx_shared_services.config import get_config
from app.secret_store import decode_with_public_keys
from app.secret_store import load_public_keys

# PyJWT, not python-jose: python-jose let a caller who picked `alg: HS256`
# sign with our *public* key as the HMAC secret whenever that key was DER
# (GHSA-3qf3-8w2g-rqmx), and has no fixed release. authenticate.opteryx moved
# to PyJWT for the same reason.
#
# Every refusal - bad signature, wrong algorithm, malformed key or token -
# must be a 401, never an unhandled 500 reachable by anonymous callers.
# `PyJWTError` is the base of all of PyJWT's; `ValueError` covers a key the
# crypto backend itself cannot parse.
TOKEN_ERRORS = (jwt.PyJWTError, ValueError)

# The only algorithm authenticate.opteryx signs with. Never the token's own
# `alg` header: that is how the caller chooses HS256.
ALLOWED_ALGORITHMS = ["RS256"]


@lru_cache(maxsize=30)
def _fetch_jwks(auth_url: str, timeout: float = 2.0):
    """Fetch JWKS from the auth server using optional discovery.
    Falls back to `/.well-known/jwks.json`. Returns dict or None.

    Cached: this is up to two sequential HTTP round trips, and it sits on the
    verification path for every request whose key isn't already in the secret
    store. There are at most ~30 keys in play, so 30 slots holds the working
    set. Matches how `secret_store.load_public_keys` caches the same material.
    """
    try:
        discovery = requests.get(
            f"{auth_url.rstrip('/')}/.well-known/openid-configuration", timeout=timeout
        )
        if discovery.status_code == 200:
            jwks_uri = discovery.json().get("jwks_uri")
            if jwks_uri:
                r = requests.get(jwks_uri, timeout=timeout)
                if r.status_code == 200:
                    return r.json()
    except requests.RequestException:
        pass
    try:
        r = requests.get(f"{auth_url.rstrip('/')}/.well-known/jwks.json", timeout=timeout)
        if r.status_code == 200:
            return r.json()
    except requests.RequestException:
        pass
    return None


logger = get_logger()


def _jwks_keys(doc: Optional[dict], kid: Optional[str]) -> list:
    """The verification keys in a JWKS document that could have signed a
    token naming `kid`: the one carrying that `kid`, or every key when the
    token names none."""
    if not doc:
        return []
    try:
        keys = jwt.PyJWKSet.from_dict(doc).keys
    except TOKEN_ERRORS:
        return []
    return [k.key for k in keys if kid is None or k.key_id == kid]


def _normalize_claims(claims: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize JWT claims to consistent structure.

    Ensures all claims have:
    - identity: extracted from sub/email/preferred_username
    - billing_account: from the billing_account claim, falling back to sub
    - permissions: list of tuples [(role, workspace), ...]

    Args:
        claims: Raw JWT claims

    Returns:
        dict: Normalized claims with consistent structure
    """
    from app.auth.permissions import billing_account_from_claims

    # Extract identity from standard JWT claims
    identity = claims.get("sub") or claims.get("email") or claims.get("preferred_username")

    if identity:
        claims["identity"] = identity

    # Who pays for this caller's usage. Not the same as identity. Resolving in place is
    # idempotent: the resolver reads this same key off the raw token first.
    claims["billing_account"] = billing_account_from_claims(claims)

    # "policies" claim may be present in tokens and encodes what a user can access.
    # We will NOT write or rely on a separate "permissions" claim (that was incorrect).
    # Leave policies untouched and do not mutate the claims with derived permission keys.
    # Any conversion/formatting should be done by helpers when needed.

    # Do NOT touch or create a "permissions" key here.

    # Ensure policies, if present, are a list; otherwise leave as-is
    policies = claims.get("policies")
    if policies and not isinstance(policies, list):
        # If policies is a single dict/tuple, wrap it for convenience
        claims["policies"] = [policies]

    return claims


def require_bearer_token(authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
    """Require and verify a bearer JWT.

    This function verifies the JWT's signature, ensures the token is within its
    validity window and checks the `iss` claim against a configured authority.
    The verification uses `app.secret_store.load_key(kid)` first (dev-friendly),
    and falls back to fetching JWKS from `AUTH_URL` when needed.
    Returns the decoded claims on success.

    Deliberately sync, not async: this does blocking network I/O (secret-store
    lookups, JWKS fetch/discovery) via `requests`.
    FastAPI runs sync dependencies in the thread pool, whereas an `async def`
    here would run directly on the event loop and a slow auth call would stall
    every other in-flight request on this worker for its duration.
    """
    if not (authorization and authorization.lower().startswith("bearer ")):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
    token = authorization.split(" ", 1)[1]

    # Resolve expected values from environment
    auth_url = get_config("AUTH_URL", "https://authenticate.opteryx.app")
    issuer = get_config("JWT_ISSUER", auth_url)
    audience = get_config("DATA_AUDIENCE", "opteryx")

    try:
        headers = jwt.get_unverified_header(token)
    except TOKEN_ERRORS as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token header"
        ) from exc
    kid = headers.get("kid")

    # Check issuer/audience in the token claims (unverified) first
    try:
        claims_unverified = jwt.decode(token, options={"verify_signature": False})
    except TOKEN_ERRORS as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token claims"
        ) from exc
    iss = claims_unverified.get("iss")
    aud = claims_unverified.get("aud")
    if iss != issuer or aud != audience:
        logger.info(
            f"token claims mismatch; iss={iss} aud={aud} expected_iss={issuer} expected_aud={audience}"
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token claims"
        )

    # Best-effort: try fetching the public key via the secret store first
    try:
        # First attempt strict date-based public load
        pub_keys = load_public_keys(kid)
    except (
        RuntimeError,
        gcp_exceptions.GoogleAPIError,
    ):  # pragma: no cover - best-effort fallback
        pub_keys = []

    # exp, nbf, iat, iss and aud are all verified by default; these must be present.
    options = {"require": ["exp", "iss"]}

    # If we got a public key from the secret store, use it directly
    if pub_keys:
        try:
            claims = decode_with_public_keys(
                kid,
                pub_keys,
                lambda key: jwt.decode(
                    token,
                    key,
                    algorithms=ALLOWED_ALGORITHMS,
                    options=options,
                    issuer=issuer,
                    audience=audience,
                ),
                (jwt.InvalidSignatureError,),
            )
            # Normalize claims structure
            return _normalize_claims(claims)
        except TOKEN_ERRORS as exc:
            logger.info(f"Token verification failed with secret store key: {exc}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
            ) from exc

    # Otherwise, attempt JWKS fallback
    keys = _jwks_keys(_fetch_jwks(auth_url), kid)
    failure: Optional[Exception] = None
    for key in keys:
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=ALLOWED_ALGORITHMS,
                options=options,
                issuer=issuer,
                audience=audience,
            )
        except TOKEN_ERRORS as exc:
            failure = exc
            continue
        # Normalize claims structure
        return _normalize_claims(claims)
    if failure is not None:
        logger.info(f"Token verification failed using remote JWKS: {failure}")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token"
        ) from failure

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


def _verify_basic_auth(username: str, password: str) -> Dict[str, Any]:
    """Verify basic authentication via external auth service.

    Calls authenticate.opteryx.app/token to convert basic auth credentials
    to a JWT. The external service validates credentials and returns claims
    including user identity and permissions.

    Returns claims dict on success.
    Raises HTTPException(401) for invalid credentials.
    Raises HTTPException(503) for service unavailability.
    """
    # Call external auth service to validate credentials and get JWT claims
    return authenticate_with_external_service(username, password)


def require_authentication(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Require and verify either bearer token or basic authentication.

    Tries authentication methods in order:
    1. Bearer token (JWT)
    2. Basic authentication (username:password in base64)

    Returns the decoded claims on success.
    Stores claims in request.state for use by endpoints.

    A request with no Authorization header at all is let through as anonymous
    rather than rejected here: identity=None, and as its `policies` claim the
    policies issued to the principal `anonymous` (see app.auth.anonymous) --
    what authenticate.opteryx adds to every token, read here because a
    tokenless request never reaches authenticate. This service is the only one
    that serves requests without a token. opteryx-access decides what an
    anonymous caller may read from that claim: whatever has been published to
    `anonymous`, READ only -- there is no implicit anonymous read. A request that DOES send
    credentials, even if malformed, is still rejected: only omitting auth
    entirely counts as "anonymous". Every endpoint is responsible for refusing
    an anonymous caller whatever opteryx-access does not let one read.

    Deliberately sync (see require_bearer_token) so FastAPI dispatches this
    dependency, and the blocking auth I/O it does, to the thread pool instead
    of the event loop.
    """
    if not authorization:
        from app.auth.anonymous import anonymous_policy_claim

        claims = {
            "identity": None,
            "policies": anonymous_policy_claim(),
            "billing_account": None,
        }
        request.state.claims = claims
        return claims

    claims = None

    # Try bearer token first
    if authorization.lower().startswith("bearer "):
        try:
            claims = require_bearer_token(authorization)
        except HTTPException:
            # If bearer fails, we'll try basic auth next
            pass

    # Try basic authentication
    if not claims and authorization.lower().startswith("basic "):
        try:
            encoded_credentials = authorization.split(" ", 1)[1]
            decoded_credentials = base64.b64decode(encoded_credentials).decode("utf-8")
            username, password = decoded_credentials.split(":", 1)
            claims = _verify_basic_auth(username, password)
        except (ValueError, IndexError, TypeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid basic credentials"
            ) from exc

    if not claims:
        # No recognized auth scheme
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid credentials",
        )

    # Store claims in request state for endpoint access
    request.state.claims = claims

    return claims
