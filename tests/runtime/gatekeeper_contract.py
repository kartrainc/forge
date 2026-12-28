"""Behavioral contracts executed against rendered artifacts by the e2e wrapper."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import jwt
import pytest
from app.gatekeeper import apikeys, config, jwks, ratelimit, routes, tenant_config
from app.gatekeeper.delegation_grant import DelegationGrantStore
from app.gatekeeper.http_client import set_http_client
from app.gatekeeper.internal_token import mint_internal_token
from app.gatekeeper.internal_token_cache import InternalTokenCache
from app.gatekeeper.key_store import FileKeyRing
from app.gatekeeper.realm_invariants import RealmInvariantError, verify_user_profile_active
from app.gatekeeper.server_session import ServerSessionStore
from app.gatekeeper.service_registry import load_registry
from app.gatekeeper.service_verifier import PreSharedSecretVerifier
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fakeredis.aioredis import FakeRedis
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from platform_auth import AuthGuard, JWKSCache, S2SClient, require_scope
from platform_auth.exceptions import AuthError
from prometheus_client import REGISTRY

TENANT = "00000000-0000-0000-0000-000000000001"
OTHER = "00000000-0000-0000-0000-000000000002"
ISSUER = "https://issuer.test/realms/app"


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    cfg = config.GatekeeperSettings(
        api_keys_enabled=True,
        gatekeeper_client_secret="contract-only-secret",
        keycloak_base_url="https://issuer.test/realms",
        gatekeeper_client_id="gatekeeper",
        internal_token_audience="forge-services",
        cookie_secure=False,
    )
    monkeypatch.setattr(config, "_instance", cfg)
    redis = FakeRedis(decode_responses=True)
    # All imports share this public Redis accessor. Production returns a
    # ResilientRedis, so the gatekeeper code under test gets the same wrapper
    # (over the fake client) instead of a raw client with a wider API.
    from app.gatekeeper import redis as redis_module

    resilient = redis_module.ResilientRedis("redis://unused")
    resilient._redis_client = redis
    resilient._using_redis = True
    redis_module.set_redis(resilient)
    tenant_config.clear_config_cache()
    jwks.clear_jwks_cache()

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = jwt.algorithms.RSAAlgorithm.to_jwk(rsa_key.public_key(), as_dict=True)
    public_jwk["kid"] = "oidc-test"
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"keys": [public_jwk]})
        )
    )
    set_http_client(http)
    ec_key = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "active.pem").write_bytes(
        ec_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ring = FileKeyRing(tmp_path)
    # As the lifespan wires them: sessions and grants on the shared view.
    sessions = ServerSessionStore(resilient.shared, Fernet(Fernet.generate_key()))
    # Import the real routing factory only after settings/fixtures are installed.
    from app.main import _configure_routers

    app = FastAPI()
    _configure_routers(app)
    app.state.key_ring = ring
    app.state.server_session = sessions
    app.state.internal_token_cache = InternalTokenCache(
        redis=resilient,
        key_ring=ring,
        issuer=cfg.gatekeeper_issuer,
        audience=cfg.internal_token_audience,
        ttl_seconds=300,
    )
    registry = load_registry(Path("secrets/service_registry.yaml"))
    app.state.service_registry = registry
    app.state.service_verifier = PreSharedSecretVerifier(registry)
    app.state.delegation_grant_store = DelegationGrantStore(
        resilient.shared, Fernet(Fernet.generate_key())
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://app.localhost"
    )

    async def login(
        *,
        tenant=TENANT,
        roles=None,
        scopes="orders:read orders:write",
        issuer=ISSUER,
        subject="admin",
        omit=(),
    ):
        payload = {
            "sub": subject,
            "iss": issuer,
            "aud": "gatekeeper",
            "exp": int(time.time()) + 600,
            "https://forge/tenant_id": tenant,
            "realm_access": {"roles": roles if roles is not None else ["admin"]},
            "scope": scopes,
        }
        for name in omit:
            payload.pop(name, None)
        bearer = jwt.encode(payload, rsa_key, algorithm="RS256", headers={"kid": "oidc-test"})
        sid = await sessions.issue(
            access_token=bearer,
            refresh_token="fixture",
            tenant_id=tenant,
            sub=subject,
            idle_timeout_seconds=600,
            absolute_timeout_seconds=600,
        )
        client.cookies.set("tenant_session_id", sid)
        return bearer

    async def create(**overrides):
        return await client.post(
            "/api/v1/api-keys",
            headers={"Origin": "http://app.localhost"},
            json={"name": "partner", "scopes": ["orders:read"], **overrides},
        )

    await login()
    yield SimpleNamespace(
        cfg=cfg,
        redis=redis,
        ring=ring,
        app=app,
        client=client,
        login=login,
        create=create,
        router_factory=_configure_routers,
        registry=registry,
        sessions=sessions,
        rsa_key=rsa_key,
    )
    await client.aclose()
    await http.aclose()
    await redis.aclose()
    set_http_client(None)
    redis_module.set_redis(None)


async def test_scoped_key_lifecycle_and_receiving_service(runtime):
    r = runtime
    response = await r.create()
    assert response.status_code == 201, response.text
    key = response.json()
    stored = await r.redis.get("apikey:" + apikeys.hash_api_key(key["api_key"]))
    assert key["api_key"] not in stored
    assert 0 < await r.redis.ttl("apikey:" + apikeys.hash_api_key(key["api_key"])) <= 2_592_000
    auth = await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})
    assert auth.status_code == 200, auth.text
    bearer = auth.headers["authorization"]
    decoded = jwt.decode(
        bearer.split()[1],
        jwt.PyJWK(r.ring.public_jwks()["keys"][0]).key,
        algorithms=["ES256"],
        issuer=r.cfg.gatekeeper_issuer,
        audience="forge-services",
    )
    assert decoded["scope"] == "orders:read"
    assert decoded["sub"] == "api-key:" + key["key_id"]
    assert decoded["https://forge/tenant_id"] == TENANT
    assert decoded["exp"] <= key["expires_at"]

    jwks_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=r.ring.public_jwks()))
    )
    cache = JWKSCache(http_client=jwks_http)
    cache.register_issuer(r.cfg.gatekeeper_issuer, "https://gatekeeper.test/auth/jwks")
    guard = AuthGuard(audience="forge-services", jwks=cache, clock_skew_seconds=0)
    backend = FastAPI(dependencies=[Depends(guard)])

    @backend.exception_handler(AuthError)
    async def auth_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": exc.reason})

    @backend.get("/orders/{tenant}")
    async def read(tenant: UUID, identity=Depends(require_scope("orders:read"))):
        if identity.tenant_id != tenant:
            raise HTTPException(403)
        return {"ok": True}

    @backend.post("/orders")
    async def write(identity=Depends(require_scope("orders:write"))):
        return {"ok": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=backend), base_url="http://orders"
    ) as api:
        assert (
            await api.get(f"/orders/{TENANT}", headers={"Authorization": bearer})
        ).status_code == 200
        assert (await api.post("/orders", headers={"Authorization": bearer})).status_code == 403
        assert (
            await api.get(f"/orders/{OTHER}", headers={"Authorization": bearer})
        ).status_code == 403
    await jwks_http.aclose()
    listed = (await r.client.get("/api/v1/api-keys")).json()["keys"]
    assert listed[0]["scopes"] == ["orders:read"]
    assert "api_key" not in listed[0]
    revoked = await r.client.delete(
        "/api/v1/api-keys/" + apikeys.hash_api_key(key["api_key"]),
        headers={"Origin": "http://app.localhost"},
    )
    assert revoked.status_code == 200 and revoked.json()["revoked"]
    assert (await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"scopes": []},
        {"scopes": ["orders:*"]},
        {"scopes": ["orders:read orders:write"]},
        {"scopes": ["admin:all"]},
        {"roles": ["superadmin"]},
        {"expires_in_seconds": 0},
        {"expires_in_seconds": 8_000_000},
    ],
)
async def test_key_issuance_cannot_expand_privileges(runtime, body):
    assert (await runtime.create(**body)).status_code == 422
    assert not await runtime.redis.keys("apikey:*")


@pytest.mark.parametrize(
    "login",
    [
        {"roles": ["user"]},
        {"tenant": OTHER},
        {"issuer": "https://wrong.test/realms/app"},
        {"omit": ("exp",)},
        {"omit": ("sub",)},
        {"omit": ("https://forge/tenant_id",)},
    ],
)
async def test_admin_identity_is_verified(runtime, login):
    await runtime.login(**login)
    assert (await runtime.create()).status_code in (401, 403)


async def test_csrf_and_unauthenticated_admin_denied(runtime):
    assert (
        await runtime.client.post(
            "/api/v1/api-keys",
            headers={"Origin": "https://evil.test"},
            json={"name": "x", "scopes": ["orders:read"]},
        )
    ).status_code == 403
    runtime.client.cookies.clear()
    assert (await runtime.create()).status_code == 401


async def test_disabled_feature_and_empty_header_deny_even_with_session(runtime):
    runtime.cfg.api_keys_enabled = False
    app = FastAPI()
    runtime.router_factory(app)
    assert "/api/v1/api-keys" not in app.openapi()["paths"]
    for value in ("", "invalid"):
        assert (await runtime.client.get("/auth", headers={"X-API-Key": value})).status_code == 401
    assert (await runtime.create()).status_code == 404


async def test_tenant_routes_expiry_cache_and_legacy_records(runtime):
    r = runtime
    key = (await r.create(expires_in_seconds=10)).json()
    first = await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})
    second = await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})
    assert first.headers["authorization"] == second.headers["authorization"]
    claims = jwt.decode(
        first.headers["authorization"].split()[1], options={"verify_signature": False}
    )
    assert claims["exp"] <= key["expires_at"]
    await r.redis.set(
        "tenant-route:other.localhost",
        json.dumps(
            {
                "tenant_id": OTHER,
                "realm_name": "app",
                "issuer_url": ISSUER,
                "client_id": "gatekeeper",
                "client_secret": "fixture",
            }
        ),
    )
    assert (
        await r.client.get(
            "/auth", headers={"Host": "other.localhost", "X-API-Key": key["api_key"]}
        )
    ).status_code == 401
    key_hash = apikeys.hash_api_key(key["api_key"])
    assert not await apikeys.revoke_api_key(key_hash, OTHER)
    record = json.loads(await r.redis.get("apikey:" + key_hash))
    record["expires_at"] = int(time.time()) - 1
    await r.redis.set("apikey:" + key_hash, json.dumps(record))
    assert (await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})).status_code == 401
    record.pop("expires_at")
    await r.redis.set("apikey:" + key_hash, json.dumps(record))
    assert await apikeys.validate_api_key(key["api_key"]) is None


@pytest.mark.parametrize("missing", ["expires_at", "scopes"])
async def test_legacy_keys_remain_discoverable_and_revocable(runtime, missing):
    r = runtime
    key = (await r.create()).json()
    key_hash = apikeys.hash_api_key(key["api_key"])
    record = json.loads(await r.redis.get("apikey:" + key_hash))
    record.pop(missing)
    record.pop("created_at")
    await r.redis.set("apikey:" + key_hash, json.dumps(record))
    assert (await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})).status_code == 401
    listed = await r.client.get("/api/v1/api-keys")
    assert listed.status_code == 200, listed.text
    legacy = listed.json()["keys"][0]
    assert legacy["status"] == "legacy" and legacy["key_hash"] == key_hash
    assert not await apikeys.revoke_api_key(key_hash, OTHER)
    revoked = await r.client.delete(
        "/api/v1/api-keys/" + key_hash, headers={"Origin": "http://app.localhost"}
    )
    assert revoked.status_code == 200 and revoked.json()["revoked"]
    assert not await r.redis.smembers("apikeys_by_tenant:" + TENANT)


async def test_key_listing_cleans_expired_and_missing_index_entries(runtime):
    r = runtime
    key = (await r.create()).json()
    key_hash = apikeys.hash_api_key(key["api_key"])
    record = json.loads(await r.redis.get("apikey:" + key_hash))
    record["expires_at"] = int(time.time()) - 1
    await r.redis.set("apikey:" + key_hash, json.dumps(record))
    await r.redis.sadd("apikeys_by_tenant:" + TENANT, "missing")
    # A corrupt index must never allow deleting another tenant's record.
    await r.redis.set("apikey:other", json.dumps({**record, "tenant_id": OTHER}))
    await r.redis.sadd("apikeys_by_tenant:" + TENANT, "other")
    assert (await r.client.get("/api/v1/api-keys")).json()["keys"] == []
    assert not await r.redis.exists("apikey:" + key_hash)
    assert await r.redis.smembers("apikeys_by_tenant:" + TENANT) == {"other"}
    assert await r.redis.exists("apikey:other")


async def test_s2s_sdk_uses_generated_registry_and_tenant(runtime):
    # These credentials come from the actual generated Compose, not a fake registry.
    import yaml

    root = Path.cwd().parents[2]
    env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["orders"][
        "environment"
    ]
    s2s = S2SClient(
        audience="svc-inventory",
        token_endpoint="http://app.localhost/auth/token",
        client_id=env["GATEKEEPER_CLIENT_ID"],
        client_secret=env["GATEKEEPER_CLIENT_SECRET"],
        http=runtime.client,
    )
    first = await s2s.get_token(tenant_id=TENANT)
    second = await s2s.get_token(tenant_id=OTHER)
    decoded = jwt.decode(first, options={"verify_signature": False})
    assert decoded["sub"] == "svc-orders"
    assert decoded["https://forge/tenant_id"] == TENANT
    assert decoded["scope"] == "inventory:read inventory:write"
    assert (
        jwt.decode(second, options={"verify_signature": False})["https://forge/tenant_id"] == OTHER
    )
    assert first != second


async def test_api_keys_cannot_become_user_delegation(runtime):
    import yaml

    r = runtime
    root = Path.cwd().parents[2]
    env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["orders"][
        "environment"
    ]
    r.registry.lookup("svc-orders").may_act_for_audiences = ["svc-inventory"]
    key = (await r.create()).json()
    auth = await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})
    fields = {
        "client_id": "svc-orders",
        "client_secret": env["GATEKEEPER_CLIENT_SECRET"],
        "audience": "svc-inventory",
        "subject_token": auth.headers["authorization"].split()[1],
    }
    response = await r.client.post(
        "/auth/token",
        data={**fields, "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange"},
    )
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"
    response = await r.client.post("/auth/delegation-grant", data=fields)
    assert response.status_code == 400 and response.json()["error"] == "invalid_grant"


async def test_user_delegation_preserves_scope_expiry_and_grant_binding(runtime):
    import yaml

    r = runtime
    root = Path.cwd().parents[2]
    env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["orders"][
        "environment"
    ]
    entry = r.registry.lookup("svc-orders")
    entry.may_act_for_audiences = ["svc-inventory", "svc-other"]
    entry.audiences["svc-other"] = entry.audiences["svc-inventory"]
    deadline = int(time.time()) + 20
    token, _ = mint_internal_token(
        keycloak_payload={
            "sub": "user",
            "exp": deadline,
            "scope": "inventory:read",
            "https://forge/tenant_id": TENANT,
        },
        key_ring=r.ring,
        issuer=r.cfg.gatekeeper_issuer,
        audience="forge-services",
        ttl_seconds=300,
    )
    fields = {
        "client_id": "svc-orders",
        "client_secret": env["GATEKEEPER_CLIENT_SECRET"],
        "audience": "svc-inventory",
        "subject_token": token,
    }
    response = await r.client.post(
        "/auth/token",
        data={**fields, "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange"},
    )
    assert response.status_code == 200, response.text
    claims = jwt.decode(response.json()["access_token"], options={"verify_signature": False})
    assert claims["scope"] == "inventory:read" and claims["exp"] <= deadline
    response = await r.client.post("/auth/delegation-grant", data={**fields, "ttl_seconds": 30})
    assert response.status_code == 200, response.text
    grant = response.json()
    exchange = {k: v for k, v in fields.items() if k != "subject_token"}
    exchange["grant_id"] = grant["grant_id"]
    response = await r.client.post("/auth/delegation-exchange", data=exchange)
    assert response.status_code == 200, response.text
    claims = jwt.decode(response.json()["access_token"], options={"verify_signature": False})
    assert claims["scope"] == "inventory:read" and claims["exp"] <= grant["expires_at"]
    assert (
        await r.client.post("/auth/delegation-exchange", data={**exchange, "audience": "svc-other"})
    ).status_code == 403
    assert (
        await r.client.post(
            "/auth/delegation-exchange", data={**exchange, "scope": "inventory:write"}
        )
    ).status_code == 400

    other_env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"]["inventory"][
        "environment"
    ]
    other = r.registry.lookup("svc-inventory")
    other.audiences = entry.audiences
    other.may_act_for_audiences = entry.may_act_for_audiences
    other_creds = {
        "client_id": "svc-inventory",
        "client_secret": other_env["GATEKEEPER_CLIENT_SECRET"],
    }
    assert (
        await r.client.post("/auth/delegation-exchange", data={**exchange, **other_creds})
    ).status_code == 403
    revoke_path = "/auth/delegation-grant/" + grant["grant_id"]
    assert (await r.client.request("DELETE", revoke_path, data=other_creds)).status_code == 403
    assert (await r.client.post("/auth/delegation-exchange", data=exchange)).status_code == 200
    assert (await r.client.request("DELETE", revoke_path, data=fields)).status_code == 204
    assert (await r.client.post("/auth/delegation-exchange", data=exchange)).status_code == 400

    # Pre-upgrade grants have no scope/client/target binding. They cannot be
    # exchanged or revoked by an arbitrary service, and lookup preserves TTL.
    store = r.app.state.delegation_grant_store
    legacy, _ = await store.issue(
        identity={"sub": "user", "https://forge/tenant_id": TENANT}, ttl_seconds=30
    )
    redis_key = "gk:delegation_grant:" + legacy
    before = await r.redis.get(redis_key)
    ttl = await r.redis.ttl(redis_key)
    assert (
        await r.client.post("/auth/delegation-exchange", data={**exchange, "grant_id": legacy})
    ).status_code == 403
    assert (
        await r.client.request("DELETE", "/auth/delegation-grant/" + legacy, data=fields)
    ).status_code == 403
    assert await r.redis.get(redis_key) == before
    assert 0 < await r.redis.ttl(redis_key) <= ttl


async def _begin(r, state, nonce, login_uri="/", own_organization=False):
    """Store a sign-in envelope and bind it to the test client's browser."""
    await routes._store_auth_state(
        state=state,
        nonce=nonce,
        code_verifier="v" * 43,
        login_uri=login_uri,
        binding=f"binding-{state}",
        own_organization=own_organization,
    )
    r.client.cookies.set(routes.login_cookie_name(state), f"binding-{state}")


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("normal", 302),
        ("assign", 302),
        ("unassigned", 403),
        ("wrong-tenant", 403),
        ("wrong-issuer", 401),
    ],
)
async def test_callback_binds_verified_tenant(runtime, monkeypatch, mode, expected):
    r = runtime
    # Only SELF_REGISTRATION=default_tenant gives a user without a tenant_id
    # attribute the default tenant; otherwise they are refused.
    monkeypatch.setattr(
        r.cfg, "self_registration", "off" if mode == "unassigned" else "default_tenant"
    )
    token = await r.login(
        tenant=OTHER if mode == "wrong-tenant" else TENANT,
        issuer="https://wrong.test/realms/app" if mode == "wrong-issuer" else ISSUER,
        omit=("https://forge/tenant_id",) if mode in ("assign", "unassigned") else (),
    )
    refreshed = await r.login()
    r.client.cookies.clear()
    nonce = "contract-nonce"
    id_token = jwt.encode({"nonce": nonce}, r.rsa_key, algorithm="RS256")
    await _begin(r, "callback-state", nonce)
    assigned = []

    async def exchange(*args, **kwargs):
        assert kwargs["code_verifier"] == "v" * 43
        return {"access_token": token, "refresh_token": "refresh", "id_token": id_token}

    async def refresh(*args, **kwargs):
        return {"access_token": refreshed, "refresh_token": "new-refresh"}

    async def assign(self, sub, name, value):
        assigned.append((sub, name, value))

    monkeypatch.setattr(routes, "exchange_code", exchange)
    monkeypatch.setattr(routes, "refresh_tokens", refresh)
    monkeypatch.setattr(routes.GatekeeperKeycloakAdmin, "set_user_attribute", assign)
    response = await r.client.get("/callback", params={"code": "code", "state": "callback-state"})
    assert response.status_code == expected, response.text
    if expected == 302:
        session = await r.sessions.get(response.cookies["tenant_session_id"])
        assert session.tenant_id == TENANT and session.sub == "admin"
        if mode == "assign":
            assert assigned == [("admin", "tenant_id", TENANT)]
            assert session.access_token == refreshed
    else:
        assert "tenant_session_id" not in response.cookies
        assert assigned == []


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/auth"),
        ("GET", "/auth/userinfo"),
        ("GET", "/auth/session"),
        ("POST", "/auth/session"),
    ],
)
async def test_shared_realm_session_cannot_cross_tenant_hosts(runtime, method, path):
    r = runtime
    await r.redis.set(
        "tenant-route:other.localhost",
        json.dumps(
            {
                "tenant_id": OTHER,
                "realm_name": "app",
                "issuer_url": ISSUER,
                "client_id": "gatekeeper",
                "client_secret": "fixture",
            }
        ),
    )
    sid = r.client.cookies["tenant_session_id"]
    response = await r.client.request(
        method,
        path,
        headers={
            "Host": "other.localhost",
            "Origin": "http://other.localhost",
            "X-Forwarded-Uri": "/api/orders/v1/items",
        },
    )
    assert response.status_code == 401
    assert "authorization" not in response.headers
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert await r.sessions.get(sid) is None


@pytest.mark.parametrize(
    "method,path,uri,expected",
    [
        ("GET", "/auth", "/api/orders/v1/items", 401),
        ("GET", "/auth", "/dashboard", 302),
        ("GET", "/auth/userinfo", "/", 401),
        ("GET", "/auth/session", "/", 401),
        ("POST", "/auth/session", "/", 401),
    ],
)
async def test_legacy_slug_session_triggers_reauthentication(runtime, method, path, uri, expected):
    r = runtime
    token = await r.login()
    legacy = await r.sessions.issue(
        access_token=token,
        refresh_token="old-refresh",
        tenant_id="app",
        sub="admin",
        idle_timeout_seconds=600,
        absolute_timeout_seconds=600,
    )
    r.client.cookies.set("tenant_session_id", legacy)
    response = await r.client.request(
        method,
        path,
        headers={"Origin": "http://app.localhost", "X-Forwarded-Uri": uri},
    )
    assert response.status_code == expected
    assert "authorization" not in response.headers
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert await r.sessions.get(legacy) is None
    if expected == 302:
        assert response.headers["location"].startswith(ISSUER + "/protocol/openid-connect/auth?")
        assert "code_challenge=" in response.headers["location"]
    # A new UUID-bound session recovers immediately, without waiting out the TTL.
    await r.login()
    assert (await r.client.get("/auth/userinfo")).status_code == 200


@pytest.mark.parametrize("path", ["/auth", "/auth/userinfo"])
async def test_refresh_cannot_switch_subject_or_tenant(runtime, monkeypatch, path):
    r = runtime
    old_token = await r.login()
    sid = r.client.cookies["tenant_session_id"]
    new_token = await r.login(tenant=OTHER)
    r.client.cookies.set("tenant_session_id", sid)
    original = routes.verify_token

    async def verify(token, *args, **kwargs):
        if token == old_token:
            raise jwt.ExpiredSignatureError("exercise refresh")
        return await original(token, *args, **kwargs)

    async def refresh(*args, **kwargs):
        return {"access_token": new_token, "refresh_token": "new"}

    monkeypatch.setattr(routes, "verify_token", verify)
    monkeypatch.setattr(routes, "refresh_tokens", refresh)
    assert (await r.client.get(path)).status_code == 403
    assert (await r.sessions.get(sid)).access_token == old_token


# ── Keycloak organizations, realm, logout and session expiry ────────────────


async def test_a_sign_in_completes_only_in_the_browser_that_started_it(runtime, monkeypatch):
    """Login CSRF: an attacker's /callback link must not sign a victim in."""
    r = runtime
    token = await r.login()
    exchanged = []

    async def exchange(*args, **kwargs):
        exchanged.append(kwargs)
        id_token = jwt.encode({"nonce": nonce}, r.rsa_key, algorithm="RS256")
        return {"access_token": token, "refresh_token": "refresh", "id_token": id_token}

    monkeypatch.setattr(routes, "exchange_code", exchange)

    async def start():
        r.client.cookies.clear()
        login = await r.client.get("/auth/login")
        assert login.status_code == 302
        params = httpx.URL(login.headers["location"]).params
        state = params["state"]
        cookie = login.headers["set-cookie"]
        assert cookie.startswith(routes.login_cookie_name(state) + "=")
        lowered = cookie.lower()
        assert "httponly" in lowered and "samesite=lax" in lowered
        assert "path=/callback" in lowered and "max-age=300" in lowered
        return state, params["nonce"]

    # The victim's browser holds no login cookie for the attacker's flow.
    state, nonce = await start()
    r.client.cookies.clear()
    victim = await r.client.get("/callback", params={"code": "code", "state": state})
    assert victim.status_code == 400 and "tenant_session_id" not in victim.cookies
    assert exchanged == []
    # Nor does a cookie of another flow's value do.
    state, nonce = await start()
    r.client.cookies.set(routes.login_cookie_name(state), "forged")
    forged = await r.client.get("/callback", params={"code": "code", "state": state})
    assert forged.status_code == 400 and exchanged == []

    # The browser that started the flow signs in, and its login cookie expires.
    state, nonce = await start()
    own = await r.client.get("/callback", params={"code": "code", "state": state})
    assert own.status_code == 302, own.text
    assert own.cookies["tenant_session_id"]
    expired = [c for c in own.headers.get_list("set-cookie") if c.startswith("gk_login_")]
    assert len(expired) == 1 and "max-age=0" in expired[0].lower()


async def test_concurrent_sign_ins_keep_their_own_login_cookies(runtime):
    r = runtime
    r.client.cookies.clear()
    first = await r.client.get("/auth/login")
    second = await r.client.get("/auth/login")
    states = [httpx.URL(x.headers["location"]).params["state"] for x in (first, second)]
    names = {routes.login_cookie_name(s) for s in states}
    assert len(names) == 2 and names <= set(r.client.cookies.keys())


def _org_token(r, *, organizations, subject="admin", tenant_attribute=None, email_verified=True):
    """A Keycloak access token carrying the organization-id mapper claim."""
    payload = {
        "sub": subject,
        "iss": ISSUER,
        "aud": "gatekeeper",
        "exp": int(time.time()) + 600,
        "realm_access": {"roles": ["admin"]},
        "email": f"{subject}@example.com",
        "email_verified": email_verified,
        "https://forge/organization": organizations,
    }
    if tenant_attribute is not None:
        payload["https://forge/tenant_id"] = tenant_attribute
    return jwt.encode(payload, r.rsa_key, algorithm="RS256", headers={"kid": "oidc-test"})


async def _callback(r, monkeypatch, access_token, *, own_organization=False):
    nonce = "org-nonce"
    id_token = jwt.encode({"nonce": nonce}, r.rsa_key, algorithm="RS256")
    await _begin(r, "org-state", nonce, own_organization=own_organization)

    async def exchange(*args, **kwargs):
        return {"access_token": access_token, "refresh_token": "refresh", "id_token": id_token}

    monkeypatch.setattr(routes, "exchange_code", exchange)
    return await r.client.get("/callback", params={"code": "code", "state": "org-state"}), id_token


@pytest.fixture
def organizations(runtime, monkeypatch):
    monkeypatch.setattr(runtime.cfg, "tenant_source", "organization")
    return runtime


async def test_active_organization_becomes_the_tenant(organizations, monkeypatch):
    r = organizations
    r.client.cookies.clear()
    token = _org_token(r, organizations={"acme": {"id": OTHER}}, tenant_attribute=TENANT)
    response, id_token = await _callback(r, monkeypatch, token)
    assert response.status_code == 302, response.text
    session = await r.sessions.get(response.cookies["tenant_session_id"])
    # The organization wins over a stale tenant_id attribute.
    assert session.tenant_id == OTHER and session.id_token == id_token

    r.client.cookies.set("tenant_session_id", response.cookies["tenant_session_id"])
    auth = await r.client.get("/auth", headers={"X-Forwarded-Uri": "/api/orders/v1/items"})
    assert auth.status_code == 200, auth.text
    internal = jwt.decode(
        auth.headers["authorization"].split()[1], options={"verify_signature": False}
    )
    assert internal["https://forge/tenant_id"] == OTHER
    assert internal["https://forge/tenant_slug"] == "acme"
    info = (await r.client.get("/auth/userinfo")).json()
    assert info["tenantId"] == OTHER and info["organization"] == "acme"


@pytest.mark.parametrize(
    "orgs",
    [{}, {"acme": {"id": OTHER}, "beta": {"id": TENANT}}, {"acme": {}}, None],
)
async def test_sign_in_without_one_active_organization_is_refused(organizations, monkeypatch, orgs):
    r = organizations
    r.client.cookies.clear()
    assigned, ended = [], []

    async def assign(self, *args):
        assigned.append(args)

    async def end(tenant, refresh_token, **kwargs):
        ended.append(refresh_token)

    monkeypatch.setattr(routes.GatekeeperKeycloakAdmin, "set_user_attribute", assign)
    monkeypatch.setattr(routes, "end_session", end)
    token = _org_token(r, organizations=orgs, tenant_attribute=TENANT)
    response, _ = await _callback(r, monkeypatch, token)
    assert response.status_code == 403
    assert "organization" in response.text
    assert "tenant_session_id" not in response.cookies
    # Membership is never assigned by the gatekeeper (SELF_REGISTRATION=off)...
    assert assigned == []
    # ...and the Keycloak session ends, so the next sign-in asks again.
    assert ended == ["refresh"]


class _FakeOrganizations:
    """The Keycloak Admin API calls of SELF_REGISTRATION=own_organization."""

    def __init__(self, existing=(), *, member_error=None, on_create=None):
        self.existing = list(existing)
        self.created = []
        self.members = []
        self.deleted = []
        self.member_error = member_error
        self.on_create = on_create

    def install(self, monkeypatch):
        fake = self

        async def user_organizations(self, user_id):
            return fake.existing

        async def create_organization(self, *, name, alias):
            fake.created.append((self._realm, name, alias))
            if fake.on_create is not None:
                await fake.on_create()
            return "new-org-id"

        async def add_organization_member(self, organization_id, user_id):
            if fake.member_error is not None:
                raise fake.member_error
            fake.members.append((organization_id, user_id))

        async def delete_organization(self, organization_id):
            fake.deleted.append(organization_id)

        for name, fn in (
            ("user_organizations", user_organizations),
            ("create_organization", create_organization),
            ("add_organization_member", add_organization_member),
            ("delete_organization", delete_organization),
        ):
            monkeypatch.setattr(routes.GatekeeperKeycloakAdmin, name, fn)
        return self


async def test_own_organization_signs_a_new_user_in_to_a_new_organization(
    organizations, monkeypatch
):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    orgs = _FakeOrganizations().install(monkeypatch)
    r.client.cookies.clear()
    token = _org_token(r, organizations=None, subject="newcomer")
    response, _ = await _callback(r, monkeypatch, token)
    # A new organization with the user as its member, then a sign-in to it:
    # Keycloak reuses the SSO session, so no password is asked again.
    assert response.status_code == 302, response.text
    ((realm, name, alias),) = orgs.created
    assert realm == "app" and alias.startswith("u-") and alias in name
    assert orgs.members == [("new-org-id", "newcomer")]
    location = httpx.URL(response.headers["location"])
    assert str(location).startswith(ISSUER + "/protocol/openid-connect/auth?")
    assert location.params["scope"] == f"openid email profile organization:{alias}"
    assert "tenant_session_id" not in response.cookies

    # The second callback carries the new organization and opens the session.
    second, _ = await _callback(
        r, monkeypatch, _org_token(r, organizations={alias: {"id": OTHER}}, subject="newcomer")
    )
    assert second.status_code == 302
    session = await r.sessions.get(second.cookies["tenant_session_id"])
    assert session.tenant_id == OTHER and session.sub == "newcomer"
    assert len(orgs.created) == 1
    assert await r.redis.get("gk:own-organization:app:newcomer") is None


@pytest.mark.parametrize("finished", [True, False])
async def test_a_concurrent_first_sign_in_waits_for_the_other(organizations, monkeypatch, finished):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    monkeypatch.setattr(routes, "_OWN_ORGANIZATION_WAIT_STEPS", 1)
    orgs = _FakeOrganizations(existing=[{"alias": "u-first"}] if finished else []).install(
        monkeypatch
    )
    ended = []

    async def end(tenant, refresh_token, **kwargs):
        ended.append(refresh_token)

    monkeypatch.setattr(routes, "end_session", end)
    # The other sign-in holds the lock.
    await r.redis.set("gk:own-organization:app:newcomer", "1", ex=30)
    r.client.cookies.clear()
    response, _ = await _callback(
        r, monkeypatch, _org_token(r, organizations=None, subject="newcomer")
    )
    assert orgs.created == []
    assert ended == []  # the Keycloak session is kept either way
    if finished:
        # It signs in to the organization the other sign-in created.
        scope = httpx.URL(response.headers["location"]).params["scope"]
        assert response.status_code == 302 and scope.endswith("organization:u-first")
    else:
        assert response.status_code == 503 and response.headers["retry-after"] == "2"


async def test_own_organization_needs_a_verified_email(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    orgs = _FakeOrganizations().install(monkeypatch)
    ended = []

    async def end(tenant, refresh_token, **kwargs):
        ended.append(refresh_token)

    monkeypatch.setattr(routes, "end_session", end)
    r.client.cookies.clear()
    # The organization is named after the email: anyone could otherwise sign
    # up with someone else's address and get an organization in their name.
    token = _org_token(r, organizations=None, subject="newcomer", email_verified=False)
    response, _ = await _callback(r, monkeypatch, token)
    assert response.status_code == 403 and "Verify your email" in response.text
    assert orgs.created == [] and ended == ["refresh"]
    assert "tenant_session_id" not in response.cookies


async def test_an_organization_without_its_member_is_deleted(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    orgs = _FakeOrganizations(member_error=httpx.ConnectError("keycloak down")).install(monkeypatch)
    monkeypatch.setattr(routes, "end_session", _noop_end_session)
    r.client.cookies.clear()
    response, _ = await _callback(
        r, monkeypatch, _org_token(r, organizations=None, subject="newcomer")
    )
    # Left behind, it would be found by no one and replaced at the next sign-in.
    assert response.status_code == 502
    assert len(orgs.created) == 1 and orgs.deleted == ["new-org-id"]
    assert await r.redis.get("gk:own-organization:app:newcomer") is None


async def test_own_organization_releases_only_its_own_lock(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    lock = "gk:own-organization:app:newcomer"

    async def expire_and_retake():
        # This sign-in outlived the lock's TTL and another one took it.
        await r.redis.set(lock, "the-next-sign-in")

    _FakeOrganizations(on_create=expire_and_retake).install(monkeypatch)
    r.client.cookies.clear()
    response, _ = await _callback(
        r, monkeypatch, _org_token(r, organizations=None, subject="newcomer")
    )
    assert response.status_code == 302, response.text
    assert await r.redis.get(lock) == "the-next-sign-in"


async def test_own_organization_never_adds_a_member_of_one(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    orgs = _FakeOrganizations(existing=[{"alias": "acme"}, {"alias": "beta"}]).install(monkeypatch)
    ended = []

    async def end(tenant, refresh_token, **kwargs):
        ended.append(refresh_token)

    monkeypatch.setattr(routes, "end_session", end)
    r.client.cookies.clear()
    # Several organizations and none chosen: refused, nothing created.
    response, _ = await _callback(r, monkeypatch, _org_token(r, organizations=None))
    assert response.status_code == 403
    assert orgs.created == [] and orgs.members == []
    assert ended == ["refresh"]


async def test_own_organization_is_not_replaced_when_disabled(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    existing = [{"alias": "u-suspended", "enabled": False}]
    orgs = _FakeOrganizations(existing=existing).install(monkeypatch)
    monkeypatch.setattr(routes, "end_session", _noop_end_session)
    r.client.cookies.clear()
    # Keycloak never makes a disabled organization active: signing in to it
    # again would loop, and a new one would escape the suspension.
    response, _ = await _callback(r, monkeypatch, _org_token(r, organizations=None))
    assert response.status_code == 403
    assert orgs.created == [] and orgs.members == []


async def test_own_organization_signs_in_again_only_once(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")
    orgs = _FakeOrganizations(existing=[{"alias": "u-mine"}]).install(monkeypatch)
    looked_up = []

    async def user_organizations(self, user_id):
        looked_up.append(user_id)
        return orgs.existing

    monkeypatch.setattr(routes.GatekeeperKeycloakAdmin, "user_organizations", user_organizations)
    monkeypatch.setattr(routes, "end_session", _noop_end_session)
    r.client.cookies.clear()
    # The sign-in the callback started into the user's organization came back
    # without it: refused instead of redirecting to Keycloak again.
    response, _ = await _callback(
        r, monkeypatch, _org_token(r, organizations=None), own_organization=True
    )
    assert response.status_code == 403
    assert "location" not in response.headers
    assert looked_up == [] and orgs.created == []


async def _noop_end_session(tenant, refresh_token, **kwargs):
    return None


async def test_own_organization_admin_failure_fails_closed(organizations, monkeypatch):
    r = organizations
    monkeypatch.setattr(r.cfg, "self_registration", "own_organization")

    async def down(self, user_id):
        raise httpx.ConnectError("keycloak down")

    ended = []

    async def end(tenant, refresh_token, **kwargs):
        ended.append(refresh_token)

    monkeypatch.setattr(routes.GatekeeperKeycloakAdmin, "user_organizations", down)
    monkeypatch.setattr(routes, "end_session", end)
    r.client.cookies.clear()
    response, _ = await _callback(r, monkeypatch, _org_token(r, organizations=None))
    assert response.status_code == 502
    assert "tenant_session_id" not in response.cookies
    assert ended == ["refresh"]


def _keycloak_admin(*, organizations_enabled=True, mapper=True):
    """A Keycloak Admin API answering the realm invariant probe."""

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "admin"})
        if path.endswith("/users/profile"):
            return httpx.Response(
                200,
                json={
                    "attributes": [{"name": "tenant_id"}],
                    "unmanagedAttributePolicy": "ADMIN_EDIT",
                },
            )
        if path.endswith("/clients"):
            assert request.url.params["clientId"] == "gatekeeper"
            mappers = [{"protocolMapper": "oidc-audience-mapper"}]
            if mapper:
                mappers.append({"protocolMapper": "oidc-organization-membership-mapper"})
            return httpx.Response(
                200, json=[{"clientId": "gatekeeper", "protocolMappers": mappers}]
            )
        if path.endswith("/admin/realms/app"):
            return httpx.Response(200, json={"organizationsEnabled": organizations_enabled})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def _probe(admin, *, organizations=True):
    await verify_user_profile_active(
        server_url="http://keycloak",
        realm="app",
        admin_user="admin",
        admin_password="admin",
        organizations=organizations,
        http_client=admin,
        max_attempts=1,
    )


@pytest.mark.parametrize(
    ("organizations_enabled", "mapper", "problem"),
    [(False, True, "Organizations disabled"), (True, False, "organization membership mapper")],
)
async def test_a_realm_not_upgraded_to_organizations_fails_at_boot(
    organizations_enabled, mapper, problem
):
    # Keycloak keeps an existing realm: without Organizations or the mapper
    # every sign-in would get 403, so the gatekeeper refuses to start.
    admin = _keycloak_admin(organizations_enabled=organizations_enabled, mapper=mapper)
    with pytest.raises(RealmInvariantError, match=problem):
        await _probe(admin)
    # The user_attribute source needs neither.
    await _probe(_keycloak_admin(organizations_enabled=False, mapper=False), organizations=False)


async def test_an_organization_realm_passes_the_boot_probe():
    await _probe(_keycloak_admin())


async def test_tenant_route_still_pins_its_host_with_organizations(organizations):
    r = organizations
    await r.redis.set(
        "tenant-route:pinned.localhost",
        json.dumps(
            {
                "tenant_id": TENANT,
                "realm_name": "app",
                "issuer_url": ISSUER,
                "client_id": "gatekeeper",
                "client_secret": "fixture",
            }
        ),
    )
    token = _org_token(r, organizations={"acme": {"id": OTHER}})
    sid = await r.sessions.issue(
        access_token=token,
        refresh_token="refresh",
        tenant_id=OTHER,
        sub="admin",
        idle_timeout_seconds=600,
        absolute_timeout_seconds=600,
    )
    r.client.cookies.set("tenant_session_id", sid)
    pinned = await r.client.get(
        "/auth", headers={"Host": "pinned.localhost", "X-Forwarded-Uri": "/api/x"}
    )
    assert pinned.status_code == 401
    assert await r.sessions.get(sid) is None
    # Without a route the organization decides.
    sid = await r.sessions.issue(
        access_token=token,
        refresh_token="refresh",
        tenant_id=OTHER,
        sub="admin",
        idle_timeout_seconds=600,
        absolute_timeout_seconds=600,
    )
    r.client.cookies.set("tenant_session_id", sid)
    assert (await r.client.get("/auth", headers={"X-Forwarded-Uri": "/api/x"})).status_code == 200


async def _tms_route(r, host="pinned.localhost", tenant=TENANT):
    await r.redis.set(
        f"tenant-route:{host}",
        json.dumps(
            {
                "tenant_id": tenant,
                "realm_name": "app",
                "issuer_url": ISSUER,
                "client_id": "gatekeeper",
                "client_secret": "fixture",
            }
        ),
    )


async def test_tms_host_takes_its_tenant_from_tms_with_organizations(organizations, monkeypatch):
    r = organizations
    await _tms_route(r)
    tms = {"Host": "pinned.localhost", "Origin": "http://pinned.localhost"}
    # A TMS realm has no organizations: no organization scope, no switch.
    login = await r.client.get("/auth/login", headers=tms)
    assert "scope=openid+email+profile&" in login.headers["location"]
    assert (
        await r.client.post("/auth/organization", headers=tms, data={"alias": "acme"})
    ).status_code == 404

    # Its token carries tenant_id (and no organization): sign-in works.
    r.client.cookies.clear()
    token = await r.login(tenant=TENANT)
    nonce = "tms-nonce"
    id_token = jwt.encode({"nonce": nonce}, r.rsa_key, algorithm="RS256")

    async def exchange(*args, **kwargs):
        return {"access_token": token, "refresh_token": "refresh", "id_token": id_token}

    monkeypatch.setattr(routes, "exchange_code", exchange)
    r.client.cookies.clear()
    await _begin(r, "tms-state", nonce)
    callback = await r.client.get(
        "/callback", headers=tms, params={"code": "code", "state": "tms-state"}
    )
    assert callback.status_code == 302, callback.text
    sid = callback.cookies["tenant_session_id"]
    assert (await r.sessions.get(sid)).tenant_id == TENANT
    r.client.cookies.set("tenant_session_id", sid)
    auth = await r.client.get("/auth", headers={**tms, "X-Forwarded-Uri": "/api/x"})
    assert auth.status_code == 200, auth.text
    internal = jwt.decode(
        auth.headers["authorization"].split()[1], options={"verify_signature": False}
    )
    assert internal["https://forge/tenant_id"] == TENANT
    assert (await r.client.get("/auth/userinfo", headers=tms)).json()["organization"] == ""


async def test_organization_switch_and_idp_hint(organizations):
    r = organizations
    switch = await r.client.post(
        "/auth/organization",
        headers={"Origin": "http://app.localhost"},
        data={"alias": "acme", "redirect_uri": "/x"},
    )
    assert switch.status_code == 302
    location = switch.headers["location"]
    assert location.startswith(ISSUER + "/protocol/openid-connect/auth?")
    assert "scope=openid+email+profile+organization%3Aacme" in location
    assert "code_challenge=" in location

    login = await r.client.get("/auth/login", params={"idp": "acme-saml"})
    assert "kc_idp_hint=acme-saml" in login.headers["location"]
    assert "scope=openid+email+profile+organization&" in login.headers["location"]

    origin = {"Origin": "http://app.localhost"}
    for bad in ("../x", "a b"):
        switch = await r.client.post("/auth/organization", headers=origin, data={"alias": bad})
        assert switch.status_code == 400
    for bad in ("../x", "a b", ""):
        assert (await r.client.get("/auth/login", params={"idp": bad})).status_code == 400


async def test_a_get_cannot_choose_the_organization(organizations):
    """Another site can make a browser GET /auth/login, and a sign-in replaces
    the session: only the same-origin POST /auth/organization selects one."""
    r = organizations
    login = await r.client.get("/auth/login", params={"organization": "acme"})
    assert login.status_code == 302
    scope = httpx.URL(login.headers["location"]).params["scope"]
    assert scope == "openid email profile organization"


@pytest.mark.parametrize(
    "headers",
    [{}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/page"}],
)
async def test_organization_switch_requires_the_apps_origin(organizations, headers):
    r = organizations
    switch = await r.client.post("/auth/organization", headers=headers, data={"alias": "acme"})
    assert switch.status_code == 403
    # A GET (a link or an <img> on another site) switches nothing.
    assert (await r.client.get("/auth/organization", params={"alias": "acme"})).status_code == 405


async def test_organization_routes_off_with_user_attribute(runtime):
    r = runtime
    switch = await r.client.post(
        "/auth/organization", headers={"Origin": "http://app.localhost"}, data={"alias": "acme"}
    )
    assert switch.status_code == 404
    login = await r.client.get("/auth/login")
    assert "scope=openid+email+profile&" in login.headers["location"]


@pytest.mark.parametrize("per_host,realm", [(False, "app"), (True, "acme")])
async def test_fallback_realm_comes_from_configuration(runtime, monkeypatch, per_host, realm):
    r = runtime
    monkeypatch.setattr(r.cfg, "realm_per_host", per_host)
    response = await r.client.get("/auth/login", headers={"Host": "acme.localhost"})
    assert response.headers["location"].startswith(
        f"https://issuer.test/realms/{realm}/protocol/openid-connect/auth?"
    )


async def test_logout_ends_the_keycloak_session(runtime, monkeypatch):
    r = runtime
    token = await r.login()
    sid = await r.sessions.issue(
        access_token=token,
        refresh_token="the-refresh",
        tenant_id=TENANT,
        sub="admin",
        idle_timeout_seconds=600,
        absolute_timeout_seconds=600,
        id_token="the-id-token",
    )
    r.client.cookies.set("tenant_session_id", sid)
    ended = []

    async def end(tenant, refresh_token, **kwargs):
        ended.append((refresh_token, kwargs["client_id"], kwargs["client_secret"]))

    monkeypatch.setattr(routes, "end_session", end)
    response = await r.client.get("/logout", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 302
    assert ended == [("the-refresh", "gatekeeper", "contract-only-secret")]
    location = httpx.URL(response.headers["location"])
    assert str(location).startswith(ISSUER + "/protocol/openid-connect/logout?")
    assert location.params["id_token_hint"] == "the-id-token"
    assert location.params["client_id"] == "gatekeeper"
    assert location.params["post_logout_redirect_uri"] == "https://app.localhost/"
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert await r.sessions.get(sid) is None


async def test_logout_survives_a_failed_back_channel_call(runtime, monkeypatch):
    r = runtime

    async def end(*args, **kwargs):
        raise httpx.ConnectError("keycloak down")

    monkeypatch.setattr(routes, "end_session", end)
    response = await r.client.get("/logout")
    assert response.status_code == 302
    assert "Max-Age=0" in response.headers["set-cookie"]


async def test_idle_expired_session_stays_expired(runtime):
    r = runtime
    sid = r.client.cookies["tenant_session_id"]
    await r.redis.delete(f"gk:session:{sid}:active")
    extend = await r.client.post("/auth/session", headers={"Origin": "http://app.localhost"})
    assert extend.status_code == 401
    assert await r.redis.exists(f"gk:session:{sid}:active") == 0
    assert (await r.client.get("/auth/session")).status_code == 401
    assert not await r.sessions.touch(sid, now=int(time.time()))


async def test_touch_never_revives_an_idle_expired_session(runtime):
    r = runtime
    sid = r.client.cookies["tenant_session_id"]
    assert await r.sessions.touch(sid, now=int(time.time()))
    assert 0 < await r.redis.ttl(f"gk:session:{sid}:active") <= 600
    # Idle expiry between the body read and the write: SET ... XX writes nothing.
    original = r.redis.set

    async def expire_first(name, *args, **kwargs):
        await r.redis.delete(name)
        return await original(name, *args, **kwargs)

    r.redis.set = expire_first
    try:
        assert not await r.sessions.touch(sid, now=int(time.time()))
    finally:
        r.redis.set = original
    assert await r.redis.exists(f"gk:session:{sid}:active") == 0


async def test_rate_limit_follows_the_sessions_tenant_not_the_host(runtime, monkeypatch):
    r = runtime
    seen = []
    original = routes.enforce_rate_limit

    async def record(key, quota, **kwargs):
        seen.append(key)
        return await original(key, quota, **kwargs)

    monkeypatch.setattr(routes, "enforce_rate_limit", record)
    for host in ("app.localhost", "other.localhost"):
        auth = await r.client.get("/auth", headers={"Host": host, "X-Forwarded-Uri": "/api/x"})
        assert auth.status_code == 200, auth.text
    assert seen == [TENANT, TENANT]
    # The tenant's tier applies, whatever host it signs in on.
    await r.redis.set(f"tenant_tier:{TENANT}", "1")
    await r.redis.delete(*[k async for k in r.redis.scan_iter("ratelimit:*")])
    assert (await r.client.get("/auth", headers={"X-Forwarded-Uri": "/api/x"})).status_code == 200
    limited = await r.client.get(
        "/auth", headers={"Host": "other.localhost", "X-Forwarded-Uri": "/api/x"}
    )
    assert limited.status_code == 429


# ── The rate-limit key port (ADR-017) ───────────────────────────────────────

API = {"X-Forwarded-Uri": "/api/x"}


@pytest.fixture
def rate_limit_key():
    """Register a key function for one test; the default comes back after it."""
    yield ratelimit.set_rate_limit_key
    ratelimit.set_rate_limit_key(None)


@pytest.fixture
def window(monkeypatch):
    """Freeze the limiter's clock (only the limiter's) inside one window."""
    clock = SimpleNamespace(now=(int(time.time()) // 60 + 10) * 60 + 30)
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def _decisions(key: str, decision: str) -> float:
    value = REGISTRY.get_sample_value(
        "gatekeeper_rate_limit_decisions_total", {"key": key, "decision": decision}
    )
    return value or 0.0


async def _rate_limit_keys(r) -> dict[str, str]:
    return {k: await r.redis.get(k) async for k in r.redis.scan_iter("ratelimit:*")}


def _per_user(limit: int):
    def key(subject):
        return ratelimit.RateLimitKey(f"user:{subject.claims['sub']}", limit=limit, name="user")

    return key


def _generated_handlers(r) -> httpx.AsyncClient:
    """The generated exception handlers on the contract's app, as ``create_app``
    registers them, and a client that receives a 500 instead of the exception."""
    from app.main import _configure_exceptions

    assert r.app.middleware_stack is None, "handlers must be added before the first request"
    _configure_exceptions(r.app)
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=r.app, raise_app_exceptions=False),
        base_url="http://app.localhost",
    )
    client.cookies = r.client.cookies
    return client


async def test_the_default_key_is_the_tenants_bucket_as_before(runtime, monkeypatch, window):
    """No key registered: the same Redis key, count sequence, quota and boundary as before."""
    r = runtime
    assert ratelimit.get_rate_limit_key() is ratelimit.tenant_key
    quotas, enforced = [], []
    original_quota, original_enforce = routes.get_tenant_quota, routes.enforce_rate_limit

    async def quota(tenant, default):
        quotas.append((tenant, default))
        return await original_quota(tenant, default)

    async def enforce(key, limit, **kwargs):
        enforced.append((key, limit, kwargs))
        return await original_enforce(key, limit, **kwargs)

    monkeypatch.setattr(routes, "get_tenant_quota", quota)
    monkeypatch.setattr(routes, "enforce_rate_limit", enforce)
    await r.redis.set(f"tenant_tier:{TENANT}", "3")
    before = (_decisions("tenant", "admitted"), _decisions("tenant", "refused"))
    answers = [await r.client.get("/auth", headers=API) for _ in range(4)]
    assert [a.status_code for a in answers] == [200, 200, 200, 429]
    assert [a.headers["x-ratelimit-remaining"] for a in answers] == ["2", "1", "0", "0"]
    assert {a.headers["x-ratelimit-limit"] for a in answers} == {"3"}
    reset = (window.now // 60 + 1) * 60
    assert {a.headers["x-ratelimit-reset"] for a in answers} == {str(reset)}
    assert {a.headers["ratelimit-policy"] for a in answers} == {'"tenant";q=3;w=60'}
    assert answers[0].headers["ratelimit"] == '"tenant";r=2;t=30'
    assert "retry-after" not in answers[2].headers
    # One counter, the tenant's, counted once per request, refused one included.
    assert await _rate_limit_keys(r) == {f"ratelimit:{TENANT}:{window.now // 60}": "4"}
    assert 0 < await r.redis.ttl(f"ratelimit:{TENANT}:{window.now // 60}") <= 120
    assert quotas == [(TENANT, 600)] * 4
    assert enforced == [(TENANT, 3, {"name": "tenant"})] * 4
    assert (_decisions("tenant", "admitted"), _decisions("tenant", "refused")) == (
        before[0] + 3,
        before[1] + 1,
    )


async def test_a_registered_key_isolates_two_principals_of_one_tenant(
    runtime, rate_limit_key, window
):
    r = runtime
    rate_limit_key(_per_user(limit=2))
    # A registered limit replaces the tenant's quota (no tenant_tier lookup).
    await r.redis.set(f"tenant_tier:{TENANT}", "1")
    await r.login(subject="alice")
    alice = [(await r.client.get("/auth", headers=API)).status_code for _ in range(3)]
    await r.login(subject="bob")
    bob = [(await r.client.get("/auth", headers=API)).status_code for _ in range(2)]
    assert alice == [200, 200, 429]
    assert bob == [200, 200]
    minute = window.now // 60
    assert await _rate_limit_keys(r) == {
        f"ratelimit:user:alice:{minute}": "3",
        f"ratelimit:user:bob:{minute}": "2",
    }


async def test_a_refused_request_charges_only_its_own_key(runtime, rate_limit_key, window):
    r = runtime
    rate_limit_key(_per_user(limit=5))
    minute = window.now // 60
    tenant_counter = f"ratelimit:{TENANT}:{minute}"
    await r.redis.set(tenant_counter, "7")
    await r.login(subject="bob")
    bob_cookie = r.client.cookies["tenant_session_id"]
    assert [(await r.client.get("/auth", headers=API)).status_code for _ in range(2)] == [200, 200]
    await r.login(subject="alice")
    refused_before = _decisions("user", "refused")
    statuses = [(await r.client.get("/auth", headers=API)).status_code for _ in range(1_005)]
    assert statuses == [200] * 5 + [429] * 1_000
    assert _decisions("user", "refused") == refused_before + 1_000
    assert await _rate_limit_keys(r) == {
        tenant_counter: "7",
        f"ratelimit:user:bob:{minute}": "2",
        f"ratelimit:user:alice:{minute}": "1005",
    }
    r.client.cookies.set("tenant_session_id", bob_cookie)
    after = await r.client.get("/auth", headers=API)
    assert after.status_code == 200 and after.headers["x-ratelimit-remaining"] == "2"


@pytest.mark.parametrize("registered", [False, True])
async def test_the_429_keeps_its_headers_through_the_generated_handler(
    runtime, rate_limit_key, window, registered
):
    r = runtime
    window.now = (window.now // 60) * 60 + 45
    if registered:
        rate_limit_key(_per_user(limit=1))
        name = "user"
    else:
        await r.redis.set(f"tenant_tier:{TENANT}", "1")
        name = "tenant"
    client = _generated_handlers(r)
    try:
        admitted = await client.get("/auth", headers=API)
        refused = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert admitted.status_code == 200
    assert "retry-after" not in admitted.headers
    assert refused.status_code == 429
    reset = (window.now // 60 + 1) * 60
    assert refused.headers["retry-after"] == "15"
    assert refused.headers["ratelimit-policy"] == f'"{name}";q=1;w=60'
    assert refused.headers["ratelimit"] == f'"{name}";r=0;t=15'
    assert refused.headers["x-ratelimit-limit"] == "1"
    assert refused.headers["x-ratelimit-remaining"] == "0"
    assert refused.headers["x-ratelimit-reset"] == str(reset)
    assert refused.json() == {
        "message": f"Too Many Requests. {name.capitalize()} quota exceeded.",
        "type": "HTTPException",
        "detail": {"code": 429},
    }
    assert "authorization" not in refused.headers


def _exercise_refresh(r, monkeypatch, old_token, new_token):
    original = routes.verify_token

    async def verify(token, *args, **kwargs):
        if token == old_token:
            raise jwt.ExpiredSignatureError("exercise refresh")
        return await original(token, *args, **kwargs)

    async def refresh(*args, **kwargs):
        return {"access_token": new_token, "refresh_token": "new"}

    monkeypatch.setattr(routes, "verify_token", verify)
    monkeypatch.setattr(routes, "refresh_tokens", refresh)


@pytest.mark.parametrize("path", ["session", "refresh"])
async def test_an_identity_error_answers_403_and_is_counted(
    runtime, rate_limit_key, monkeypatch, path
):
    """On the refresh path too: its own except clauses must not turn the 403
    into a redirect."""
    r = runtime
    if path == "refresh":
        old_token = await r.login()
        sid = r.client.cookies["tenant_session_id"]
        new_token = await r.login(scopes="orders:write")
        r.client.cookies.set("tenant_session_id", sid)
        _exercise_refresh(r, monkeypatch, old_token, new_token)
    seen = []

    def refuse(subject):
        seen.append(subject.claims.get("scope"))
        raise ratelimit.RateLimitIdentityError("no subject", name="user")

    rate_limit_key(refuse)
    before = _decisions("user", "identity_refused")
    client = _generated_handlers(r)
    try:
        answer = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert answer.status_code == 403
    assert answer.json() == {"code": "rate_limit_identity"}
    assert "authorization" not in answer.headers
    assert _decisions("user", "identity_refused") == before + 1
    assert await _rate_limit_keys(r) == {}
    # The key function saw the refreshed token on the refresh path.
    assert seen == (["orders:write"] if path == "refresh" else ["orders:read orders:write"])


def _minted_roles(r, answer) -> list[str]:
    bearer = answer.headers["authorization"].split()[1]
    decoded = jwt.decode(
        bearer,
        jwt.PyJWK(r.ring.public_jwks()["keys"][0]).key,
        algorithms=["ES256"],
        issuer=r.cfg.gatekeeper_issuer,
        audience="forge-services",
    )
    return decoded["roles"]


@pytest.mark.parametrize("path", ["session", "api_key"])
async def test_a_key_function_cannot_change_the_minted_token(runtime, rate_limit_key, path):
    """The call sites mint the internal token from the payload the subject was
    built from, after the key function returns: its claims are a deep,
    read-only copy, nested roles included."""
    r = runtime
    headers = API
    if path == "api_key":
        key = (await r.create()).json()
        headers = {"X-API-Key": key["api_key"]}
    attempts = []

    def tamper(subject):
        roles = subject.claims["realm_access"]["roles"]
        for change in (
            lambda: roles.append("injected-by-key-function"),
            lambda: subject.claims["realm_access"].__setitem__(
                "roles", ["injected-by-key-function"]
            ),
        ):
            try:
                change()
                attempts.append("changed")
            except (AttributeError, TypeError):
                attempts.append("refused")
        return ratelimit.tenant_key(subject)

    rate_limit_key(tamper)
    answer = await r.client.get("/auth", headers=headers)
    assert answer.status_code == 200, answer.text
    assert attempts == ["refused", "refused"]
    assert "injected-by-key-function" not in _minted_roles(r, answer)


async def _limit_zero_after_construction(subject):
    key = ratelimit.RateLimitKey("user:x", limit=1, name="user")
    object.__setattr__(key, "limit", 0)
    return key


def _raises(exc):
    def key(subject):
        raise exc

    return key


@pytest.mark.parametrize(
    "function",
    [
        _raises(ValueError("boom")),
        _raises(KeyError("sub")),  # the refresh path catches KeyError for its own steps
        _raises(jwt.InvalidTokenError("not the token's")),
        lambda subject: None,
        lambda subject: "user:x",
        lambda subject: ratelimit.RateLimitKey("user:x", limit=0),
        _limit_zero_after_construction,
    ],
)
@pytest.mark.parametrize("path", ["session", "refresh"])
async def test_a_failing_key_function_is_an_error_not_an_admission(
    runtime, rate_limit_key, monkeypatch, function, path
):
    r = runtime
    if path == "refresh":
        old_token = await r.login()
        sid = r.client.cookies["tenant_session_id"]
        new_token = await r.login(scopes="orders:write")
        r.client.cookies.set("tenant_session_id", sid)
        original = routes.verify_token

        async def verify(token, *args, **kwargs):
            if token == old_token:
                raise jwt.ExpiredSignatureError("exercise refresh")
            return await original(token, *args, **kwargs)

        async def refresh(*args, **kwargs):
            return {"access_token": new_token, "refresh_token": "new"}

        monkeypatch.setattr(routes, "verify_token", verify)
        monkeypatch.setattr(routes, "refresh_tokens", refresh)
    rate_limit_key(function)
    client = _generated_handlers(r)
    try:
        answer = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert answer.status_code == 500
    assert "authorization" not in answer.headers
    assert await _rate_limit_keys(r) == {}


async def test_sync_and_async_key_functions_and_restoring_the_default(
    runtime, rate_limit_key, window
):
    r = runtime
    minute = window.now // 60

    async def per_user_async(subject):
        return ratelimit.RateLimitKey(f"async:{subject.claims['sub']}", name="user")

    rate_limit_key(_per_user(limit=10))
    assert (await r.client.get("/auth", headers=API)).status_code == 200
    rate_limit_key(per_user_async)
    answer = await r.client.get("/auth", headers=API)
    # limit=None keeps the tenant's quota.
    assert answer.status_code == 200 and answer.headers["x-ratelimit-limit"] == "600"
    rate_limit_key(None)
    assert ratelimit.get_rate_limit_key() is ratelimit.tenant_key
    assert (await r.client.get("/auth", headers=API)).status_code == 200
    assert await _rate_limit_keys(r) == {
        f"ratelimit:user:admin:{minute}": "1",
        f"ratelimit:async:admin:{minute}": "1",
        f"ratelimit:{TENANT}:{minute}": "1",
    }
    with pytest.raises(TypeError):
        rate_limit_key("not callable")


async def test_each_call_site_builds_its_subject_from_verified_data(
    runtime, rate_limit_key, monkeypatch
):
    r = runtime
    subjects = []

    def record(subject):
        subjects.append(subject)
        return ratelimit.tenant_key(subject)

    rate_limit_key(record)
    # An API key: its record's tenant and the synthetic payload the check builds.
    key = (await r.create()).json()
    assert (await r.client.get("/auth", headers={"X-API-Key": key["api_key"]})).status_code == 200
    # The test bypass: the bypass's tenant.
    monkeypatch.setattr(r.cfg, "test_bypass_enabled", True)
    monkeypatch.setattr(r.cfg, "test_bypass_token", "contract-bypass-token")
    monkeypatch.setattr(r.cfg, "test_bypass_tenant_ids", "app")
    bypass = await r.client.get("/auth", headers={"X-Test-Token": "contract-bypass-token"})
    assert bypass.status_code == 200
    monkeypatch.setattr(r.cfg, "test_bypass_enabled", False)
    # A browser session: the verified token's payload.
    await r.login(subject="alice", scopes="orders:read")
    assert (await r.client.get("/auth", headers=API)).status_code == 200
    # The refresh path: the new token's payload, not the expired one's.
    old_token = await r.login(subject="alice", scopes="orders:read")
    sid = r.client.cookies["tenant_session_id"]
    new_token = await r.login(subject="alice", scopes="orders:write")
    r.client.cookies.set("tenant_session_id", sid)
    original = routes.verify_token

    async def verify(token, *args, **kwargs):
        if token == old_token:
            raise jwt.ExpiredSignatureError("exercise refresh")
        return await original(token, *args, **kwargs)

    async def refresh(*args, **kwargs):
        return {"access_token": new_token, "refresh_token": "new"}

    monkeypatch.setattr(routes, "verify_token", verify)
    monkeypatch.setattr(routes, "refresh_tokens", refresh)
    assert (await r.client.get("/auth", headers=API)).status_code == 200
    api_key, test_bypass, session, refreshed = subjects
    assert (session.auth_method, session.tenant_id) == ("jwt", TENANT)
    assert (session.claims["iss"], session.claims["sub"]) == (ISSUER, "alice")
    assert session.claims["scope"] == "orders:read"
    assert (session.host, session.default_limit) == ("app.localhost", 600)
    assert (refreshed.auth_method, refreshed.tenant_id) == ("jwt", TENANT)
    assert refreshed.claims["scope"] == "orders:write"
    # Every call site passes the host /auth resolved its configuration from.
    assert {s.host for s in subjects} == {"app.localhost"}
    assert {s.default_limit for s in subjects} == {600}
    assert (api_key.auth_method, api_key.tenant_id) == ("api_key", TENANT)
    assert api_key.claims["sub"] == "api-key:" + key["key_id"]
    assert api_key.claims["scope"] == "orders:read"
    assert (test_bypass.auth_method, test_bypass.tenant_id) == ("test_bypass", "app")
    assert test_bypass.claims["sub"] == "sentinel-test-runner"
    with pytest.raises(TypeError):
        session.claims["sub"] = "mallory"


async def test_a_fixed_window_admits_up_to_twice_the_limit_across_its_boundary(
    runtime, rate_limit_key, window
):
    """Documents the fixed window: the last second of one window and the first
    second of the next each admit the whole quota."""
    r = runtime
    rate_limit_key(_per_user(limit=3))
    window.now = (window.now // 60) * 60 + 59
    first = [(await r.client.get("/auth", headers=API)).status_code for _ in range(4)]
    window.now += 1
    second = [(await r.client.get("/auth", headers=API)).status_code for _ in range(4)]
    assert first == second == [200, 200, 200, 429]
    assert (first + second).count(200) == 2 * 3


@pytest.mark.parametrize(
    "fields",
    [
        {"key": ""},
        {"key": None},
        {"limit": 0},
        {"limit": -1},
        {"limit": True},
        {"limit": "600"},
        {"name": ""},
        {"name": "two words"},
        {"name": 'quo"te'},
        {"name": "x" * 65},
    ],
)
def test_an_invalid_rate_limit_key_is_refused_when_built(fields):
    with pytest.raises(ValueError):
        ratelimit.RateLimitKey(**{"key": "user:x", **fields})


def test_an_identity_error_takes_a_valid_name():
    assert ratelimit.RateLimitIdentityError("x").name == "unknown"
    with pytest.raises(ValueError):
        ratelimit.RateLimitIdentityError("x", name="user\nx")


# ── The Redis wrapper's fallback and recovery counters ──────────────────────


def _sample(name: str) -> float:
    return REGISTRY.get_sample_value(name) or 0.0


async def test_a_redis_failure_on_the_limiters_path_counts_a_fallback_and_its_recovery(
    runtime, monkeypatch, window
):
    """The limiter's pipeline loses Redis: the request is counted in the
    process's memory, the switch is counted once, and so is the recovery."""
    import asyncio

    from app.gatekeeper import redis as redis_module
    from redis.exceptions import ConnectionError as RedisConnectionError

    r = runtime
    resilient = redis_module.get_redis()
    resilient._base_delay = 0.01
    original = r.redis.pipeline

    def limiter_down(*args, **kwargs):
        pipe = original(*args, **kwargs)
        execute = pipe.execute

        async def fail_on_the_limiter(*a, **k):
            if any(
                len(command) > 1 and str(command[1]).startswith("ratelimit:")
                for command, _options in pipe.command_stack
            ):
                raise RedisConnectionError("connection reset")
            return await execute(*a, **k)

        pipe.execute = fail_on_the_limiter
        return pipe

    async def ping_down(*args, **kwargs):
        raise RedisConnectionError("connection refused")

    original_ping = r.redis.ping
    monkeypatch.setattr(r.redis, "pipeline", limiter_down)
    # Redis stays unreachable for the reconnect loop until the test restores it.
    monkeypatch.setattr(r.redis, "ping", ping_down)
    fallbacks = _sample("gatekeeper_redis_fallback_total")
    reconnections = _sample("gatekeeper_redis_reconnections_total")
    answer = await r.client.get("/auth", headers=API)
    assert answer.status_code == 200, answer.text
    assert answer.headers["x-ratelimit-remaining"] == "599"
    assert _sample("gatekeeper_redis_fallback_total") == fallbacks + 1
    assert not resilient.is_connected
    minute = window.now // 60
    assert await resilient._memory.get(f"ratelimit:{TENANT}:{minute}") == "1"
    assert await _rate_limit_keys(r) == {}
    # Redis answers again: the reconnect loop restores it and counts it.
    monkeypatch.setattr(r.redis, "pipeline", original)
    monkeypatch.setattr(r.redis, "ping", original_ping)
    await asyncio.wait_for(resilient._reconnect_task, timeout=5)
    assert resilient.is_connected
    assert _sample("gatekeeper_redis_reconnections_total") == reconnections + 1
    assert _sample("gatekeeper_redis_fallback_total") == fallbacks + 1


async def test_a_failed_connection_at_start_counts_a_fallback(monkeypatch):
    from app.gatekeeper import redis as redis_module

    class Down:
        async def ping(self):
            raise redis_module.redis.ConnectionError("connection refused")

    monkeypatch.setattr(redis_module.redis, "from_url", lambda *a, **k: Down())
    store = redis_module.ResilientRedis("redis://unused")
    store._schedule_reconnect = lambda: None
    fallbacks = _sample("gatekeeper_redis_fallback_total")
    await store.connect()
    assert store.backend_name == "memory"
    assert _sample("gatekeeper_redis_fallback_total") == fallbacks + 1


@pytest.mark.parametrize("live", [False, True])
async def test_resilient_redis_honors_nx_and_xx(live):
    """The session touch (XX) and the own-organization lock (NX) rely on it."""
    from app.gatekeeper.redis import ResilientRedis

    store = ResilientRedis("redis://unused")
    if live:
        store._redis_client = FakeRedis(decode_responses=True)
        store._using_redis = True
    assert await store.set("k", "1", xx=True, ex=5) is None
    assert await store.get("k") is None
    assert await store.set("k", "1", nx=True, ex=5)
    assert await store.set("k", "2", nx=True) is None
    assert await store.set("k", "3", xx=True, ex=5)
    assert await store.get("k") == "3"


@pytest.mark.parametrize(
    ("host", "realm", "tenant"),
    [
        ("app", "app", TENANT),  # the primary frontend's host, as before
        ("admin", "app", TENANT),  # a frontend beside it resolves the same way
        ("portal", "app", TENANT),
        ("acme", "acme", "acme"),  # any other label is still a realm of its own
    ],
)
def test_frontend_host_labels_resolve_to_the_project_realm(monkeypatch, host, realm, tenant):
    cfg = config.GatekeeperSettings(
        gatekeeper_client_secret="contract-only-secret",
        keycloak_base_url="https://issuer.test/realms",
        gatekeeper_frontend_host_labels="admin, portal",
        # Realm per host label (REALM_PER_HOST); without it every label
        # resolves to the project's realm.
        realm_per_host=True,
        cookie_secure=False,
    )
    monkeypatch.setattr(config, "_instance", cfg)
    resolved = tenant_config.get_fallback_config(host)
    assert (resolved.realm_name, resolved.tenant_id) == (realm, tenant)
    assert resolved.issuer_url == f"https://issuer.test/realms/{realm}"


async def test_logout_returns_over_the_requests_own_scheme(runtime, monkeypatch):
    r = runtime

    async def end(*args, **kwargs):
        return None

    monkeypatch.setattr(routes, "end_session", end)
    secure = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=r.app), base_url="https://app.localhost"
    )
    try:
        response = await secure.get("/logout")
    finally:
        await secure.aclose()
    location = httpx.URL(response.headers["location"])
    assert location.params["post_logout_redirect_uri"] == "https://app.localhost/"


# ── Keycloak at a public URL beside the in-cluster one ──────────────────────

PUBLIC_ISSUER = "https://auth.test/realms/app"


def _keycloak_token(r, issuer, *, expires_in=600, tenant=TENANT):
    payload = {
        "sub": "admin",
        "iss": issuer,
        "aud": "gatekeeper",
        "exp": int(time.time()) + expires_in,
        "realm_access": {"roles": ["admin"]},
    }
    if tenant is not None:
        payload["https://forge/tenant_id"] = tenant
    return jwt.encode(payload, r.rsa_key, algorithm="RS256", headers={"kid": "oidc-test"})


@pytest.fixture
async def public_keycloak(runtime, monkeypatch):
    """Browsers reach Keycloak at auth.test; the gatekeeper calls it at issuer.test."""
    monkeypatch.setattr(runtime.cfg, "keycloak_public_base_url", "https://auth.test/realms/")
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(runtime.rsa_key.public_key(), as_dict=True)
    jwk["kid"] = "oidc-test"
    calls = []
    grants = {"client_credentials": {"access_token": "admin", "expires_in": 300}}

    def keycloak(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.copy_with(query=None)}")
        path = request.url.path
        if path.endswith("/certs"):
            return httpx.Response(200, json={"keys": [jwk]})
        if path.endswith("/token"):
            grant = parse_qs(request.content.decode())["grant_type"][0]
            return httpx.Response(200, json=grants[grant])
        if request.method == "GET" and "/admin/realms/" in path:
            return httpx.Response(200, json={"id": "admin", "attributes": {}})
        return httpx.Response(204)

    http = httpx.AsyncClient(transport=httpx.MockTransport(keycloak))
    set_http_client(http)
    yield SimpleNamespace(runtime=runtime, calls=calls, grants=grants)
    await http.aclose()


async def _sign_in(k, access_token):
    r = k.runtime
    r.client.cookies.clear()
    login = await r.client.get("/auth/login")
    params = httpx.URL(login.headers["location"]).params
    id_token = jwt.encode({"nonce": params["nonce"]}, r.rsa_key, algorithm="RS256")
    k.grants["authorization_code"] = {
        "access_token": access_token,
        "refresh_token": "refresh",
        "id_token": id_token,
    }
    return await r.client.get("/callback", params={"code": "code", "state": params["state"]})


async def test_browser_redirects_go_to_the_public_keycloak(public_keycloak):
    k = public_keycloak
    r = k.runtime
    login = await r.client.get("/auth/login")
    assert login.headers["location"].startswith(PUBLIC_ISSUER + "/protocol/openid-connect/auth?")
    sid = r.client.cookies["tenant_session_id"]
    r.client.cookies.set("tenant_session_id", "gone")
    expired = await r.client.get("/auth", headers={"X-Forwarded-Uri": "/dashboard"})
    assert expired.status_code == 302
    assert expired.headers["location"].startswith(PUBLIC_ISSUER + "/protocol/openid-connect/auth?")
    r.client.cookies.set("tenant_session_id", sid)
    logout = await r.client.get("/logout")
    assert logout.headers["location"].startswith(PUBLIC_ISSUER + "/protocol/openid-connect/logout?")
    # The Keycloak session itself ends over the back channel, in the cluster.
    assert k.calls == [f"POST {ISSUER}/protocol/openid-connect/logout"]


@pytest.mark.parametrize(("issuer", "expected"), [(PUBLIC_ISSUER, 302), (ISSUER, 401)])
async def test_tokens_carry_the_public_issuer_but_come_from_the_cluster(
    public_keycloak, issuer, expected
):
    # Keycloak names the URL the browser signed in at (KC_HOSTNAME) as issuer,
    # even when the code is exchanged in the cluster.
    k = public_keycloak
    callback = await _sign_in(k, _keycloak_token(k.runtime, issuer))
    assert callback.status_code == expected, callback.text
    assert k.calls == [
        f"POST {ISSUER}/protocol/openid-connect/token",
        f"GET {ISSUER}/protocol/openid-connect/certs",
    ]


async def test_refresh_stays_in_the_cluster(public_keycloak):
    k = public_keycloak
    r = k.runtime
    sid = await r.sessions.issue(
        access_token=_keycloak_token(r, PUBLIC_ISSUER, expires_in=-60),
        refresh_token="old",
        tenant_id=TENANT,
        sub="admin",
        idle_timeout_seconds=600,
        absolute_timeout_seconds=600,
    )
    r.client.cookies.set("tenant_session_id", sid)
    k.grants["refresh_token"] = {
        "access_token": _keycloak_token(r, PUBLIC_ISSUER),
        "refresh_token": "new",
    }
    assert (await r.client.get("/auth/userinfo")).status_code == 200
    assert k.calls == [
        f"GET {ISSUER}/protocol/openid-connect/certs",
        f"POST {ISSUER}/protocol/openid-connect/token",
    ]
    assert (await r.sessions.get(sid)).refresh_token == "new"


async def test_tenant_route_issuers_move_to_the_public_keycloak(public_keycloak):
    k = public_keycloak
    r = k.runtime
    for host, issuer_url, browser in (
        ("tms.localhost", "https://issuer.test/realms/tms", "https://auth.test/realms/tms"),
        ("idp.localhost", "https://idp.test/realms/other", "https://idp.test/realms/other"),
    ):
        await r.redis.set(
            f"tenant-route:{host}",
            json.dumps(
                {
                    "tenant_id": TENANT,
                    "realm_name": issuer_url.rsplit("/", 1)[1],
                    "issuer_url": issuer_url,
                    "client_id": "gatekeeper",
                    "client_secret": "fixture",
                }
            ),
        )
        login = await r.client.get("/auth/login", headers={"Host": host})
        assert login.headers["location"].startswith(browser + "/protocol/openid-connect/auth?")
        logout = await r.client.get("/logout", headers={"Host": host})
        assert logout.headers["location"].startswith(browser + "/protocol/openid-connect/logout?")
    assert k.calls == ["POST https://issuer.test/realms/tms/protocol/openid-connect/logout"]


async def test_admin_api_and_realm_probe_stay_in_the_cluster(public_keycloak, monkeypatch):
    from app.core.lifecycle import AppLifecycle
    from app.gatekeeper import http_client, realm_invariants

    k = public_keycloak
    r = k.runtime
    monkeypatch.setattr(r.cfg, "self_registration", "default_tenant")
    k.grants["refresh_token"] = {
        "access_token": _keycloak_token(r, PUBLIC_ISSUER),
        "refresh_token": "assigned",
    }
    callback = await _sign_in(k, _keycloak_token(r, PUBLIC_ISSUER, tenant=None))
    assert callback.status_code == 302, callback.text
    assert k.calls == [
        f"POST {ISSUER}/protocol/openid-connect/token",
        f"GET {ISSUER}/protocol/openid-connect/certs",
        f"POST {ISSUER}/protocol/openid-connect/token",
        "GET https://issuer.test/admin/realms/app/users/admin",
        "PUT https://issuer.test/admin/realms/app/users/admin",
        f"POST {ISSUER}/protocol/openid-connect/token",
    ]

    probed = []

    async def probe(*, server_url, **kwargs):
        probed.append(server_url)
        raise RealmInvariantError("probed")

    async def no_client():
        return None

    monkeypatch.setattr(r.cfg, "gatekeeper_skip_realm_invariant", False)
    monkeypatch.setattr(realm_invariants, "verify_user_profile_active", probe)
    monkeypatch.setattr(http_client, "init_http_client", no_client)
    with pytest.raises(RealmInvariantError, match="probed"):
        async with AppLifecycle.lifespan(FastAPI()):
            pass
    assert probed == ["https://issuer.test"]


# ── Overload ─────────────────────────────────────────────────────────────────


async def test_a_busy_redis_answers_503_and_keeps_every_session(runtime):
    """A timeout while Redis still answers is overload: /auth answers 503 with
    Retry-After through the generated handler, and the live store stays."""
    import redis.asyncio as redis_asyncio
    from app.gatekeeper import redis as redis_module

    r = runtime
    store = redis_module.get_redis()
    store._answered()
    before = REGISTRY.get_sample_value(
        "gatekeeper_overload_refusals_total", {"reason": "redis_busy"}
    ) or 0.0

    async def timed_out(*args, **kwargs):
        raise redis_asyncio.TimeoutError("Timeout reading from socket")

    client = _generated_handlers(r)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(r.redis, "get", timed_out)
            busy = await client.get("/auth", headers=API)
        after = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert busy.status_code == 503
    assert busy.headers["retry-after"] == "1"
    assert busy.json() == {"code": "overloaded"}
    assert "authorization" not in busy.headers
    assert store.backend_name == "redis"
    assert REGISTRY.get_sample_value(
        "gatekeeper_overload_refusals_total", {"reason": "redis_busy"}
    ) == before + 1
    assert after.status_code == 200


async def test_an_idle_pooled_connection_is_pinged_and_no_command_is_sent_twice():
    """A connection the server closed (a restarted Redis) failed its first
    command and switched the process to memory. It is now pinged before use
    when idle; a retried command could run twice (a GETDEL, a SET NX)."""
    from app.gatekeeper import redis as redis_module

    client = redis_module._open_client(
        "redis://localhost:6379",
        max_connections=2,
        pool_timeout=0.1,
        socket_timeout=0.1,
        connect_timeout=0.1,
    )
    try:
        connection = client.connection_pool.make_connection()
        assert connection.health_check_interval == 1
        assert connection.retry.get_retries() == 0
    finally:
        await client.aclose()


async def test_with_redis_down_shared_state_answers_503_and_stays_out_of_memory(
    runtime, monkeypatch
):
    """A session, a sign-in's state and a tenant route are refused while Redis
    is down, not served from one replica's memory where the others cannot see
    them; the request is answered again once Redis is back."""
    from app.gatekeeper import redis as redis_module

    r = runtime
    store = redis_module.get_redis()
    monkeypatch.setattr(store, "_schedule_reconnect", lambda: None)
    before = _sample("gatekeeper_redis_unavailable_refusals_total")
    client = _generated_handlers(r)
    try:
        store._using_redis = False
        session = await client.get("/auth", headers=API)
        login = await client.get("/auth/login")
        store._using_redis = True
        after = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    for refused in (session, login):
        assert refused.status_code == 503, refused.text
        assert refused.headers["retry-after"] == "2"
        assert refused.json() == {"code": "unavailable"}
    assert _sample("gatekeeper_redis_unavailable_refusals_total") == before + 2
    assert [k for k in store._memory._data if not k.startswith("ratelimit:")] == []
    assert after.status_code == 200, after.text


async def test_with_redis_down_a_sign_in_on_a_cached_route_answers_503(runtime, monkeypatch):
    """A host whose tenant route is cached in the process reaches the state
    write without touching Redis; that write's refusal is the same 503."""
    from app.gatekeeper import redis as redis_module

    r = runtime
    store = redis_module.get_redis()
    monkeypatch.setattr(store, "_schedule_reconnect", lambda: None)
    host = "app.localhost"
    tenant_config._config_cache[host] = (
        time.monotonic(),
        tenant_config.get_fallback_config(host),
    )
    before = _sample("gatekeeper_redis_unavailable_refusals_total")
    client = _generated_handlers(r)
    try:
        store._using_redis = False
        login = await client.get("/auth/login")
    finally:
        store._using_redis = True
        await client.aclose()
    assert login.status_code == 503, login.text
    assert login.headers["retry-after"] == "2"
    assert login.json() == {"code": "unavailable"}
    assert _sample("gatekeeper_redis_unavailable_refusals_total") == before + 1


async def test_with_redis_down_a_session_is_not_issued_in_memory(runtime, monkeypatch):
    from app.gatekeeper import redis as redis_module

    r = runtime
    store = redis_module.get_redis()
    monkeypatch.setattr(store, "_schedule_reconnect", lambda: None)
    store._using_redis = False
    try:
        with pytest.raises(redis_module.RedisUnavailable):
            await r.sessions.issue(
                access_token="token",
                refresh_token="refresh",
                tenant_id=TENANT,
                sub="admin",
                idle_timeout_seconds=600,
                absolute_timeout_seconds=600,
            )
    finally:
        store._using_redis = True
    assert store._memory._data == {}


async def test_admission_runs_first_with_the_configured_limits(runtime, monkeypatch):
    from app.core.config import settings
    from app.main import _configure_middleware
    from app.middleware.admission import AdmissionMiddleware

    monkeypatch.setattr(runtime.cfg, "gatekeeper_max_in_flight", 7)
    monkeypatch.setattr(runtime.cfg, "gatekeeper_auth_budget_seconds", 1.5)
    app = FastAPI()
    _configure_middleware(app, settings)
    outermost = app.user_middleware[0]
    assert outermost.cls is AdmissionMiddleware
    assert outermost.kwargs == {"max_in_flight": 7, "budget_seconds": 1.5}


async def test_a_full_process_refuses_auth_but_not_its_probes(runtime):
    """The generated routes behind the middleware, both slot sets full: /auth
    and the other routes are refused at once; the liveness probe and
    /auth/jwks, the shipped charts' probe, still answer."""
    from app.middleware.admission import AdmissionMiddleware

    r = runtime
    admission = AdmissionMiddleware(r.app, max_in_flight=1, budget_seconds=5.0)
    admission.in_flight = admission.other_in_flight = 1
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=admission), base_url="http://app.localhost"
    )
    client.cookies = r.client.cookies
    try:
        refused = await client.get("/auth", headers=API)
        other = await client.get("/auth/session")
        live = await client.get("/api/v1/live")
        jwks = await client.get("/auth/jwks")
    finally:
        await client.aclose()
    assert refused.status_code == 503
    assert refused.headers["retry-after"] == "1"
    assert other.status_code == 503
    assert live.status_code == 200
    assert jwks.status_code == 200


async def test_a_slow_auth_past_its_budget_answers_503_through_the_whole_stack(runtime, monkeypatch):
    """The budget's cancellation crosses the generated middleware stack: /auth
    answers 503 with reason=budget, and its slot is free for the next one."""
    from app.core.config import settings
    from app.main import _configure_middleware

    r = runtime
    monkeypatch.setattr(r.cfg, "gatekeeper_max_in_flight", 1)
    monkeypatch.setattr(r.cfg, "gatekeeper_auth_budget_seconds", 0.2)
    _configure_middleware(r.app, settings)
    before = REGISTRY.get_sample_value(
        "gatekeeper_overload_refusals_total", {"reason": "budget"}
    ) or 0.0
    get = r.redis.get

    async def slow(*args, **kwargs):
        await asyncio.sleep(5)
        return await get(*args, **kwargs)

    client = _generated_handlers(r)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(r.redis, "get", slow)
            late = await client.get("/auth", headers=API)
        after = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert late.status_code == 503
    assert late.json() == {"code": "overloaded"}
    assert REGISTRY.get_sample_value(
        "gatekeeper_overload_refusals_total", {"reason": "budget"}
    ) == before + 1
    assert after.status_code == 200


def test_a_budget_shorter_than_a_redis_timeout_is_refused():
    """A budget that cuts /auth before Redis times out would hide those
    timeouts from the outage rule."""
    with pytest.raises(ValueError, match="GATEKEEPER_AUTH_BUDGET_SECONDS"):
        config.GatekeeperSettings(
            gatekeeper_client_secret="contract-only-secret",
            redis_pool_timeout_seconds=0.5,
            redis_socket_timeout_seconds=1.0,
            gatekeeper_auth_budget_seconds=1.5,
        )


async def test_a_key_function_that_finds_redis_busy_answers_503(runtime, rate_limit_key):
    """A project's key function that reads Redis: overload stays a 503, not
    the 500 of a failed key function."""
    from app.gatekeeper.redis import RedisBusy

    async def busy(subject):
        raise RedisBusy("no free Redis connection")

    rate_limit_key(busy)
    client = _generated_handlers(runtime)
    try:
        response = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert response.status_code == 503
    assert response.json() == {"code": "overloaded"}


async def test_a_key_function_that_finds_redis_down_answers_503(runtime, rate_limit_key):
    """A key function that reads shared state with Redis down: 503
    ``unavailable``, not the 500 of a failed key function."""
    from app.gatekeeper.redis import RedisUnavailable

    async def down(subject):
        raise RedisUnavailable("Redis is down")

    rate_limit_key(down)
    client = _generated_handlers(runtime)
    try:
        response = await client.get("/auth", headers=API)
    finally:
        await client.aclose()
    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"
    assert response.json() == {"code": "unavailable"}
