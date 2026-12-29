"""Codex OAuth refresh writes back to the store the grant was resolved FROM (#87503).

Codex refresh tokens are single-use with rotation-family reuse detection: a profile that refreshed
a root-borrowed grant must land the rotated chain in root — singleton AND ``credential_pool`` —
or root keeps the consumed refresh token and the next reader gets the whole family revoked.
Token values are synthetic placeholders.
"""

import json
import threading
from pathlib import Path

import httpx
import pytest

from hermes_cli import auth, auth_codex


def _pair(prefix: str) -> dict:
    return {"access_token": f"{prefix}-at", "refresh_token": f"{prefix}-rt"}


def _write(path: Path, store: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store), encoding="utf-8")


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def profile_env(tmp_path, monkeypatch):
    """Global root at tmp/.hermes, active profile at tmp/.hermes/profiles/work (real on-disk layout)."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))  # Windows resolves the native root from here
    root = tmp_path / ".hermes"
    profile = root / "profiles" / "work"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    return profile / "auth.json", root / "auth.json"


def test_profile_refresh_of_root_grant_writes_through_to_root(profile_env):
    profile_path, root_path = profile_env
    _write(root_path, {
        "version": 1,
        "providers": {"openai-codex": {
            "auth_mode": "chatgpt", "tokens": _pair("old"),
            "last_auth_error": {"relogin_required": True, "code": "refresh_token_reused"},
        }},
        "credential_pool": {"openai-codex": [
            {"provider": "openai-codex", "source": "device_code", **_pair("old")}]},
    })
    _write(profile_path, {"version": 1, "providers": {}})

    rotated = _pair("new")
    auth._save_codex_tokens(rotated, last_refresh="2026-08-16T00:00:00Z", write_through=True)

    root = _read(root_path)
    assert root["providers"]["openai-codex"]["tokens"] == rotated
    assert "last_auth_error" not in root["providers"]["openai-codex"]
    assert root["credential_pool"]["openai-codex"][0]["refresh_token"] == rotated["refresh_token"]
    assert root["credential_pool"]["openai-codex"][0]["access_token"] == rotated["access_token"]
    # A profile copy would shadow root and disable the write-through on the next refresh (#74339).
    assert "openai-codex" not in _read(profile_path).get("providers", {})


def test_profile_owned_grant_stays_local(profile_env):
    profile_path, root_path = profile_env
    _write(profile_path, {
        "version": 1,
        "providers": {"openai-codex": {"auth_mode": "chatgpt", "tokens": _pair("prof")}},
    })
    _write(root_path, {"version": 1, "providers": {}})

    rotated = _pair("next")
    auth._save_codex_tokens(rotated, last_refresh="2026-08-16T00:00:00Z", write_through=True)

    assert _read(profile_path)["providers"]["openai-codex"]["tokens"] == rotated
    assert "openai-codex" not in _read(root_path).get("providers", {})

    # A fresh login under a profile that was borrowing root's grant is the profile's own account,
    # never a rewrite of root's.
    _write(profile_path, {"version": 1, "providers": {}})
    _write(root_path, {"version": 1, "providers": {"openai-codex": {"auth_mode": "chatgpt", "tokens": _pair("root")}}})
    auth._save_codex_tokens(_pair("login"))
    assert _read(profile_path)["providers"]["openai-codex"]["tokens"] == _pair("login")
    assert _read(root_path)["providers"]["openai-codex"]["tokens"] == _pair("root")


@pytest.mark.parametrize(("source", "token"), [
    ("device_code", "root"), ("manual:device_code", "root"), ("manual:device_code", "independent"),
])
def test_first_pool_load_after_private_login_leaves_root_alone(profile_env, source, token):
    from agent.credential_pool import load_pool

    profile_path, root_path = profile_env
    provider = "openai-codex"
    row = {"id": "shared", "label": "root", "auth_type": "oauth", "source": source,
           "priority": 0, "last_status": "exhausted", **_pair(token)}
    _write(profile_path, {"version": 1, "providers": {}})
    _write(root_path, {"version": 1, "providers": {provider: {"tokens": _pair("root")}},
                       "credential_pool": {provider: [row]}})
    assert auth.read_credential_pool(provider) == [row]
    before = root_path.read_bytes()

    auth._save_codex_tokens(_pair("login"))
    assert not auth.read_credential_pool().get(provider)
    pool = load_pool(provider)

    assert _read(root_path)["credential_pool"][provider][0]["refresh_token"] == _pair(token)["refresh_token"]
    assert [entry.refresh_token for entry in pool.entries()] == ["login-rt"]
    assert pool.select().access_token == "login-at"
    assert _read(profile_path)["credential_pool"][provider][0]["refresh_token"] == "login-rt"
    assert root_path.read_bytes() == before


@pytest.mark.parametrize("mirrored", [True, False], ids=["root-row", "root-singleton"])
def test_late_failure_cannot_copy_a_borrowed_row_into_a_private_login(profile_env, monkeypatch, mirrored):
    from agent.credential_pool import PooledCredential, load_pool

    profile_path, root_path = profile_env
    provider = "openai-codex"
    root = {"providers": {provider: {"tokens": _pair("root")}}}
    if mirrored:
        root["credential_pool"] = {provider: [
            {"id": "shared", "auth_type": "oauth", "source": "device_code", **_pair("root")}]}
    _write(root_path, root)
    borrowed = load_pool(provider)
    issued = borrowed.select()
    before = root_path.read_bytes()
    if mirrored:
        auth._save_codex_tokens(_pair("login"))
    else:
        load_pool(provider).add_entry(PooledCredential.from_dict(provider, {
            "id": "mine", "auth_type": "oauth", "source": "manual:device_code", **_pair("login")}))

    # A chat that still holds the old pool receives a late response after sign-in.
    endpoint = _RotatingEndpoint(hold_seconds=0)
    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **kw: endpoint)
    borrowed.try_refresh_matching(credential_id=issued.id, api_key_hint=issued.access_token)
    borrowed.mark_exhausted_and_rotate(status_code=401, credential_id=issued.id)
    selected = load_pool(provider).select()

    assert endpoint.seen == []
    assert selected.access_token == "login-at"
    assert selected.id != issued.id
    assert len(_read(profile_path)["credential_pool"][provider]) == 1
    assert root_path.read_bytes() == before


@pytest.mark.parametrize("tokens", [{"access_token": "private-at"}, {"refresh_token": "private-rt"}, {}])
@pytest.mark.parametrize("rejected", [False, True], ids=["rotated", "rejected"])
def test_incomplete_profile_never_mixes_tokens_with_a_borrowed_row(profile_env, monkeypatch, tokens, rejected):
    from agent.credential_pool import load_pool

    profile_path, root_path = profile_env
    provider = "openai-codex"
    _write(profile_path, {"providers": {provider: {"tokens": tokens}}})
    # Without a pool to borrow, a standalone bearer can still serve a request.
    lone = load_pool(provider).select()
    assert (lone.access_token if lone else None) == tokens.get("access_token")

    _write(root_path, {"providers": {provider: {"tokens": _pair("old")}},
                       "credential_pool": {provider: [
                           {"id": "shared", "auth_type": "oauth", "source": "device_code", **_pair("old")}]}})
    endpoint = _RotatingEndpoint(hold_seconds=0)
    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **kw: endpoint)

    assert auth.resolve_codex_runtime_credentials(read_only=True)["api_key"] == "old-at"
    pool = load_pool(provider)
    assert pool.select().access_token == "old-at"
    if rejected:
        def reject(access_token, refresh_token):
            assert (access_token, refresh_token) == ("old-at", "old-rt")
            raise auth.AuthError("Expired", provider=provider, code="invalid_grant", relogin_required=True)

        monkeypatch.setattr(auth, "refresh_codex_oauth_pure", reject)
        assert pool.try_refresh_matching(credential_id="shared", api_key_hint="old-at") is None
        state = _read(root_path)["providers"][provider]
        assert state["tokens"] == {}
        assert state["last_auth_error"]["relogin_required"] is True
        assert _read(profile_path)["providers"][provider] == {"tokens": tokens}
        assert load_pool(provider).select() is None
        return

    pool.try_refresh_matching(credential_id="shared", api_key_hint="old-at")
    assert endpoint.seen == ["old-rt"]
    assert _read(root_path)["providers"][provider]["tokens"] == _pair("new")
    assert _read(root_path)["credential_pool"][provider][0]["refresh_token"] == "new-rt"
    assert _read(profile_path)["providers"][provider]["tokens"] == tokens


class _RotatingEndpoint:
    """Token endpoint that rotates ``old-rt`` once and rejects any replay of a consumed token."""

    def __init__(self, hold_seconds: float):
        self.hold_seconds = hold_seconds
        self.seen: list = []
        self._guard = threading.Lock()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, *, headers=None, data=None):
        import time
        with self._guard:
            replay = data["refresh_token"] in self.seen
            self.seen.append(data["refresh_token"])
        time.sleep(self.hold_seconds)  # a concurrent refresher must wait on the lock, not overlap
        if replay:
            return httpx.Response(400, json={"error": "refresh_token_reused"})
        return httpx.Response(200, json={"access_token": "new-at", "refresh_token": "new-rt"})


def test_profile_rejection_follows_new_root_sign_in_before_pool_seeding(profile_env, monkeypatch):
    """Older Hermes wrote a failed borrowed login back to the profile (#175640)."""
    profile, root = profile_env
    provider = "openai-codex"
    rejected = {"tokens": {}, "last_auth_error": {"code": "refresh_token_reused", "relogin_required": True}}
    _write(profile, {"providers": {provider: rejected}})
    before = profile.read_bytes()
    _write(root, {"providers": {provider: {"tokens": {"access_token": "partial"}}}})
    assert auth.get_provider_auth_state(provider) == rejected
    _write(root, {"providers": {provider: {"tokens": _pair("old")}}})
    monkeypatch.setenv("CODEX_HOME", str(profile.parent / "no-cli"))
    endpoint = _RotatingEndpoint(hold_seconds=0)
    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **kw: endpoint)

    assert auth.resolve_codex_runtime_credentials(force_refresh=True)["api_key"] == "new-at"
    assert endpoint.seen == ["old-rt"]
    assert _read(root)["providers"][provider]["tokens"] == _pair("new")
    assert profile.read_bytes() == before


def test_concurrent_refreshes_of_shared_root_grant_submit_old_token_once(profile_env, monkeypatch):
    """Two refreshers holding the same stale pre-read pair: the second re-reads ROOT under its lock,
    sees the peer's rotated pair and adopts it instead of replaying the single-use token."""
    profile_path, root_path = profile_env
    _write(root_path, {
        "version": 1,
        "providers": {"openai-codex": {"auth_mode": "chatgpt", "tokens": _pair("old")}},
    })
    _write(profile_path, {"version": 1, "providers": {}})
    endpoint = _RotatingEndpoint(hold_seconds=1.5)  # longer than the lock floor (1 s)
    monkeypatch.setattr(auth_codex, "_codex_http_client", lambda **kw: endpoint)
    # The waiter must outlive the peer's endpoint call on BOTH locks: with the default lock
    # timeout shorter than the POST, the second profile would raise TimeoutError instead of adopt.
    monkeypatch.setattr(auth._auth_store_lock.__wrapped__, "__defaults__", (1.0,))
    monkeypatch.setattr(auth_codex, "AUTH_LOCK_TIMEOUT_SECONDS", 1.0)

    results, errors = {}, {}

    def _refresh(name):
        try:
            results[name] = auth._refresh_codex_auth_tokens(_pair("old"), timeout_seconds=1.0)
        except Exception as exc:  # pragma: no cover - surfaced via the assertion below
            errors[name] = exc

    workers = [threading.Thread(target=_refresh, args=(n,)) for n in ("a", "b")]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=10)

    assert errors == {}
    assert endpoint.seen == ["old-rt"]
    assert results == {"a": _pair("new"), "b": _pair("new")}
    assert _read(root_path)["providers"]["openai-codex"]["tokens"] == _pair("new")
    assert "openai-codex" not in _read(profile_path).get("providers", {})
