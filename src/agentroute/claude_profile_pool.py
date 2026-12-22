"""Select Claude accounts and preserve affinity across safe account transitions."""

import base64
import hashlib
import json
import os
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from yaml import YAMLError

from .claude_bridge import (
    MAX_GUARDIAN_RESPONSE_RECEIPTS,
    MAX_REASONING_ITEM_CHARS,
    REASONING_ITEM_PREFIX,
    CredentialError,
    ProfileIdentityChangedError,
    log,
    read_usage_state,
    usage_state_path,
)
from .claude_profiles import (
    ProfileCredential,
    profile_account_identity,
    profile_login_lock,
    profile_scope,
    profile_usage_path,
    split_profile_model,
)
from .config import ClaudeSubscriptionProfile, load_config
from .context_profile import request_identity

MAX_THREAD_AFFINITY = 7_000


@dataclass(frozen=True)
class _GuardianResponseReceipt:
    response_id: str
    thread_id: str
    profile_name: str
    account_identity: str
    auth_generation: str
    profile_scope: str


class _GuardianReviewCredential:
    """Keep the saved actor identity binding on the actual upstream request."""

    mode = "claude-code"

    def __init__(
        self,
        pool: "ClaudeProfilePool",
        receipt: _GuardianResponseReceipt,
        credential: ProfileCredential,
        profile: ClaudeSubscriptionProfile,
    ) -> None:
        self._pool = pool
        self._receipt = receipt
        self._credential = credential
        self._profile = profile
        self.profile_name = credential.profile_name
        self.profile_scope = credential.profile_scope
        self.usage_path = credential.usage_path

    def verify_current(self) -> None:
        self._pool._verify_guardian_receipt(self._receipt, self._profile)

    def token(self) -> str:
        self.verify_current()
        token = self._credential.token()
        self.verify_current()
        return token

    def invalidate(self) -> None:
        self._credential.invalidate()


class ClaudeProfilePool:
    """Keep each thread on its last accepted account until a switch or quota fallback."""

    mode = "claude-code"

    def __init__(self, *, affinity_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self._credentials: dict[str, tuple[str, ProfileCredential]] = {}
        self._affinity_path = (
            affinity_path or usage_state_path().parent / "claude-profile-affinity.json"
        )
        self._threads = self._load_threads()
        self._accepted_order: dict[str, int] = {}
        self._review_receipts: OrderedDict[str, _GuardianResponseReceipt] = OrderedDict()

    def record_guardian_response(
        self, response_id: str, thread_id: str, credential: ProfileCredential
    ) -> None:
        """Record the account accepted upstream before exposing any actor output."""
        identity = getattr(credential, "account_identity", None)
        generation = getattr(credential, "auth_generation", None)
        if not isinstance(identity, str) or not isinstance(generation, str):
            return
        receipt = _GuardianResponseReceipt(
            response_id, thread_id, credential.profile_name, identity, generation,
            credential.profile_scope,
        )
        with self._lock:
            self._review_receipts[response_id] = receipt
            if len(self._review_receipts) > MAX_GUARDIAN_RESPONSE_RECEIPTS:
                self._review_receipts.popitem(last=False)

    def forget_guardian_response(self, response_id: str) -> None:
        """Invalidate an accepted receipt when its actor response fails."""
        with self._lock:
            self._review_receipts.pop(response_id, None)

    def _verify_guardian_receipt(
        self, receipt: _GuardianResponseReceipt, profile: ClaudeSubscriptionProfile
    ) -> None:
        try:
            with profile_login_lock(profile):
                self._guardian_profile(receipt)
                with self._lock:
                    if self._review_receipts.get(receipt.response_id) is not receipt:
                        raise ProfileIdentityChangedError(
                            "Claude issuing response is unavailable for Guardian review"
                        )
        except (CredentialError, OSError) as exc:
            raise ProfileIdentityChangedError(
                "Claude issuing account is unavailable for Guardian review"
            ) from exc

    @staticmethod
    def _guardian_profile(receipt: _GuardianResponseReceipt) -> ClaudeSubscriptionProfile:
        try:
            profile = load_config().claude_subscriptions.profiles.get(receipt.profile_name)
        except (OSError, ValueError, YAMLError) as exc:
            raise ProfileIdentityChangedError(
                "Claude issuing account configuration is unavailable for Guardian review"
            ) from exc
        if (
            profile is not None
            and profile.enabled
            and profile.auth_generation == receipt.auth_generation
        ):
            identity = profile_account_identity(profile)
            if identity == receipt.account_identity and (
                profile_scope(receipt.profile_name, profile, identity) == receipt.profile_scope
            ):
                return profile
        raise ProfileIdentityChangedError("Claude issuing account changed before Guardian review")

    def _guardian_receipt(self, response_id: str, thread_id: str) -> _GuardianResponseReceipt:
        with self._lock:
            receipt = self._review_receipts.get(response_id)
        if receipt is None or receipt.thread_id != thread_id:
            raise ProfileIdentityChangedError(
                "Claude issuing response is unavailable for Guardian review"
            )
        return receipt

    def verify_guardian_response(self, response_id: str, thread_id: str) -> None:
        """Check the issuing account and receipt without loading or using a credential."""
        receipt = self._guardian_receipt(response_id, thread_id)
        self._verify_guardian_receipt(receipt, self._guardian_profile(receipt))

    def guardian_review_credential(
        self, response_id: str, thread_id: str, requested_profile: str | None
    ) -> _GuardianReviewCredential:
        receipt = self._guardian_receipt(response_id, thread_id)
        if requested_profile is not None and requested_profile != receipt.profile_name:
            raise ProfileIdentityChangedError(
                "Claude reviewer profile differs from the issuing profile"
            )
        profile = self._guardian_profile(receipt)
        with self._lock:
            credential = self._credential(receipt.profile_name, profile)
        if credential.profile_scope != receipt.profile_scope:
            raise ProfileIdentityChangedError(
                "Claude issuing account changed before Guardian review"
            )
        return _GuardianReviewCredential(self, receipt, credential, profile)

    def _load_threads(self) -> OrderedDict[str, tuple[str, str, bool]]:
        try:
            if self._affinity_path.is_symlink() or self._affinity_path.stat().st_size > 1_000_000:
                raise CredentialError("Claude account affinity state is unsafe or too large")
            payload = json.loads(self._affinity_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return OrderedDict()
        except (OSError, ValueError) as exc:
            raise CredentialError("Claude account affinity state cannot be read safely") from exc
        if not isinstance(payload, dict) or payload.get("version") not in {1, 2}:
            raise CredentialError("Claude account affinity state has an unknown format")
        records = payload.get("threads")
        if not isinstance(records, list) or len(records) > MAX_THREAD_AFFINITY:
            raise CredentialError("Claude account affinity state is malformed")
        version = payload["version"]
        threads: OrderedDict[str, tuple[str, str, bool]] = OrderedDict()
        for record in records:
            if (
                not isinstance(record, list)
                or len(record) != (3 if version == 1 else 4)
                or not all(isinstance(value, str) and value for value in record[:3])
                or (version == 2 and not isinstance(record[3], bool))
            ):
                raise CredentialError("Claude account affinity state is malformed")
            thread_key, name, identity = record[:3]
            started = record[3] if version == 2 else True
            if started:
                threads[thread_key] = (name, identity, started)
        return threads

    def _save_threads(self) -> None:
        self._affinity_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "version": 2,
            "threads": [
                [thread_key, name, identity, started]
                for thread_key, (name, identity, started) in self._threads.items()
            ],
        }
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(
                dir=self._affinity_path.parent, prefix=".claude-profile-affinity."
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"))
            os.replace(temporary, self._affinity_path)
            temporary = None
        except OSError as exc:
            raise CredentialError(
                "Claude account affinity state could not be saved safely"
            ) from exc
        finally:
            if temporary:
                Path(temporary).unlink(missing_ok=True)

    def _credential(self, name: str, profile: ClaudeSubscriptionProfile) -> ProfileCredential:
        identity = profile_account_identity(profile)
        key = (profile.config_dir or "", profile.auth_generation, identity)
        cached = self._credentials.get(name)
        if cached is None or cached[0] != repr(key):
            credential = ProfileCredential(name, profile)
            self._credentials[name] = (repr(key), credential)
        return self._credentials[name][1]

    @staticmethod
    def _recorded_percent(name: str, account_identity: str, auth_generation: str) -> float | None:
        state = read_usage_state(profile_usage_path(name, account_identity, auth_generation))
        snapshot = state.get("snapshot")
        if not isinstance(snapshot, dict):
            return None
        captured_at = snapshot.get("captured_at")
        if not isinstance(captured_at, (int, float)) or isinstance(captured_at, bool):
            return None
        try:
            captured = datetime.fromtimestamp(float(captured_at), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
        sample_age = (datetime.now(timezone.utc) - captured).total_seconds()
        if sample_age < 0 or sample_age > 3600:
            return None
        windows = snapshot.get("windows")
        if not isinstance(windows, dict):
            return None
        active: list[float] = []
        for window in windows.values():
            if not isinstance(window, dict):
                continue
            used = window.get("used_percent")
            reset = window.get("resets_at")
            if not isinstance(used, (int, float)) or isinstance(used, bool) or not 0 <= used <= 100:
                continue
            if isinstance(reset, (int, float)) and reset <= time.time():
                continue
            active.append(float(used))
        return max(active) if active else None

    def select(
        self, body: dict[str, Any], headers: Any, *, excluded: frozenset[str] = frozenset()
    ) -> ProfileCredential:
        config = load_config()
        profiles = config.claude_subscriptions.profiles
        eligible = [(name, profile) for name, profile in profiles.items() if profile.enabled]
        if not eligible:
            raise CredentialError("no enabled Claude subscription profiles are configured")

        _model, manual_profile = split_profile_model(str(body.get("model") or ""))
        if manual_profile is not None and manual_profile not in profiles:
            raise ProfileIdentityChangedError(
                f"Claude profile {manual_profile} is unavailable; check "
                "`agentroute account list --provider claude`"
            )
        if manual_profile is not None and not profiles[manual_profile].enabled:
            raise ProfileIdentityChangedError(
                f"Claude profile {manual_profile} is disabled; "
                "re-enable it or choose another profile"
            )

        identity = request_identity(headers, body)
        raw_thread = identity.get("thread_id") or identity.get("session_id")
        thread_key = hashlib.sha256(raw_thread.encode()).hexdigest() if raw_thread else None
        # Decoding reasoning envelopes can be slow on long transcripts, so it runs
        # before the pool lock and only when no usable thread affinity exists.
        with self._lock:
            peeked = self._threads.get(thread_key) if thread_key else None
        has_usable_affinity = (
            peeked is not None and peeked[0] in profiles and profiles[peeked[0]].enabled
        )
        reasoning_profile = None
        if manual_profile is None and not has_usable_affinity:
            reasoning_profile = self._reasoning_profile(body, eligible)
        with self._lock:
            sticky_state = self._threads.get(thread_key) if thread_key else None
            sticky = sticky_state[0] if sticky_state else None
            current = manual_profile or sticky
            if current not in profiles or not profiles[current].enabled:
                current = reasoning_profile
            current = current or config.claude_subscriptions.active_profile
            selected = next(
                ((name, profile) for name, profile in eligible if name == current), None
            )
            if selected is None:
                selected = next(
                    ((name, profile) for name, profile in eligible if name == "default"),
                    eligible[0],
                )
            name, profile = selected

            current_identity = profile_account_identity(profile)
            if current_identity is None:
                raise CredentialError(
                    f"Claude account identity is unverified for profile {name}; "
                    f"run `agentroute account login {name} --provider claude` before routing"
                )
            percent = self._recorded_percent(name, current_identity, profile.auth_generation)
            if (
                config.claude_subscriptions.auto_select
                and manual_profile is None
                and (name in excluded or (percent is not None and percent >= 100))
            ):
                alternatives = sorted(
                    (
                        (candidate, item) for candidate, item in eligible
                        if candidate != name and candidate not in excluded
                    ),
                    key=lambda item: (item[1].priority, item[0]),
                )
                signed_in = [item for item in alternatives if self._signed_in(*item)]
                availability = {
                    candidate: self._recorded_percent(
                        candidate,
                        profile_account_identity(candidate_profile),
                        candidate_profile.auth_generation,
                    )
                    for candidate, candidate_profile in signed_in
                }
                available = [
                    item
                    for item in signed_in
                    if availability[item[0]] is None or availability[item[0]] < 100
                ]
                if available:
                    name, profile = available[0]
                    log(
                        f"Claude subscription {current} exhausted; "
                        f"continuing request through {name} without foreign reasoning"
                    )
                    current_identity = profile_account_identity(profile)
                    if current_identity is None:
                        raise CredentialError(
                            f"Claude account identity is unverified for profile {name}; "
                            f"run `agentroute account login {name} --provider claude` "
                            "before routing"
                        )
            if name in excluded:
                raise CredentialError("no available Claude subscription profile remains")
            if thread_key and sticky_state is None and len(self._threads) >= MAX_THREAD_AFFINITY:
                raise CredentialError(
                    "Claude account affinity state is full; existing thread routing is "
                    "preserved, but an unrecorded thread cannot be assigned safely"
                )
            # Commit the new affinity only when upstream accepts the request.
            credential = self._credential(name, profile)
            if credential.account_identity != current_identity:
                raise ProfileIdentityChangedError(
                    f"Claude login changed while selecting profile {name}; retry the request"
                )
            return credential

    @staticmethod
    def _reasoning_profile(
        body: dict[str, Any], eligible: list[tuple[str, ClaudeSubscriptionProfile]]
    ) -> str | None:
        scopes = {}
        for name, profile in eligible:
            identity = profile_account_identity(profile)
            if identity is not None:
                scope = profile_scope(name, profile, identity)
                scopes[name] = hashlib.sha256(scope.encode()).hexdigest()[:16]
        for item in reversed(body.get("input") or []):
            if not isinstance(item, dict) or item.get("type") != "reasoning":
                continue
            encoded = item.get("encrypted_content")
            if (
                not isinstance(encoded, str)
                or len(encoded) > MAX_REASONING_ITEM_CHARS
                or not encoded.startswith(REASONING_ITEM_PREFIX)
            ):
                continue
            try:
                envelope = json.loads(
                    base64.urlsafe_b64decode(encoded.removeprefix(REASONING_ITEM_PREFIX))
                )
            except (ValueError, RecursionError):
                continue
            if isinstance(envelope, dict):
                name = envelope.get("profile_name")
                if isinstance(name, str) and name in scopes and (
                    envelope.get("profile") == scopes[name]
                ):
                    return name
        return None

    def failover(
        self, body: dict[str, Any], headers: Any, attempted: frozenset[str]
    ) -> ProfileCredential | None:
        """Try each available account once, only for automatic subscription routing."""
        _model, manual = split_profile_model(str(body.get("model") or ""))
        if manual is not None or not load_config().claude_subscriptions.auto_select:
            return None
        try:
            return self.select(body, headers, excluded=attempted)
        except CredentialError:
            return None

    def mark_started(
        self, body: dict[str, Any], headers: Any, credential: Any, *, order: int | None = None
    ) -> None:
        """Persist the account whose request upstream accepted, including transitions."""
        identity = getattr(credential, "account_identity", None)
        name = getattr(credential, "profile_name", None)
        request = request_identity(headers, body)
        raw_thread = request.get("thread_id") or request.get("session_id")
        if not isinstance(name, str) or not isinstance(identity, str) or not raw_thread:
            return
        thread_key = hashlib.sha256(raw_thread.encode()).hexdigest()
        with self._lock:
            state = self._threads.get(thread_key)
            if order is not None and order < self._accepted_order.get(thread_key, 0):
                return
            # A request already in flight for a previous login must not
            # overwrite the affinity of its replacement.
            cached = self._credentials.get(name)
            if cached is not None and cached[1] is not credential:
                return
            if state == (name, identity, True):
                if order is not None:
                    self._accepted_order[thread_key] = order
                return
            if state is None and len(self._threads) >= MAX_THREAD_AFFINITY:
                raise CredentialError(
                    "Claude account affinity state filled before the thread started"
                )
            self._threads[thread_key] = (name, identity, True)
            try:
                self._save_threads()
            except CredentialError:
                if state is None:
                    del self._threads[thread_key]
                else:
                    self._threads[thread_key] = state
                raise
            if order is not None:
                self._accepted_order[thread_key] = order

    def _signed_in(self, name: str, profile: ClaudeSubscriptionProfile) -> bool:
        """Check for saved Claude Code OAuth credentials without refreshing them."""
        if profile_account_identity(profile) is None:
            return False
        try:
            payload = self._credential(name, profile)._read_keychain()
        except (CredentialError, OSError, ValueError):
            return False
        oauth = payload.get("claudeAiOauth")
        if not isinstance(oauth, dict):
            return False
        now_ms = time.time() * 1000
        refresh_token = oauth.get("refreshToken")
        refresh_expires = oauth.get("refreshTokenExpiresAt")
        if isinstance(refresh_expires, (int, float)) and refresh_expires <= now_ms:
            refresh_token = None
        access_token = oauth.get("accessToken")
        access_expires = oauth.get("expiresAt")
        access_is_live = (
            isinstance(access_token, str)
            and bool(access_token)
            and isinstance(access_expires, (int, float))
            and access_expires > now_ms
        )
        return bool(refresh_token) or access_is_live
