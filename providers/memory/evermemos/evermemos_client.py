"""
EverMemOS Client — 长期记忆适配器 (Async v5 — EverOS Cloud API v2)

v5 改进：
  P0 — 从旧版 EverMemOS REST API (localhost:1995/api/v1, GET /memories) 迁移到
       EverOS 统一 Memory API v2 (POST /api/v2/memory/*)，Cloud 与 OSS 共用同一套
       schema，参见 https://docs.evermind.ai/api-reference/introduction
  沿用 v4 全部功能：config 集中管理、超时可配、失败熔断、命中率指标

API 变化 (旧 EverMemOS → EverOS v2):
  - Base URL:    自带 /api/v1 或 /api/v0 路径后缀 → 纯 host，如 "https://api.evermind.ai"
                 （版本号现在是每个 endpoint 路径的一部分：/api/v2/memory/...）
  - Endpoints:   GET /memories, GET /memories/search → POST /api/v2/memory/get,
                 POST /api/v2/memory/search, POST /api/v2/memory/add, POST /api/v2/memory/flush
  - 响应包裹:     {"result": {...}} → {"request_id": ..., "data": {...}}
  - Scoping:     group_id (自定义) → session_id (write 时) + user_id/agent_id (read 时)
  - Memory 类型:  profile / event_log / episodic_memory / foresight
                 → 只剩 episode（内嵌 atomic_facts）/ profile / agent_case / agent_skill
                 （event_log 并入 episode.atomic_facts；foresight 暂无对应类型，故本客户端
                 的 foresight_text 始终为空，功能优雅降级）
  - 鉴权:        Bearer token，用法不变
"""

from __future__ import annotations

import asyncio
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

try:
    import yaml
    _YAML = True
except ImportError:
    _YAML = False

try:
    import httpx
except ImportError:
    httpx = None


# ─────────────────────────────────────────────────────────────
# Config Loader
# ─────────────────────────────────────────────────────────────

def _load_memory_config() -> dict:
    """Load config/memory_config.yaml; fall back to safe defaults.
    ENV override: OPENHER_MEMORY__<KEY>=value overrides any key.
    Example: OPENHER_MEMORY__RETRIEVE_METHOD=agentic
    """
    defaults = {
        "enabled": True,
        "base_url": "https://api.evermind.ai",
        "app_id": "openher",
        "project_id": "default",
        "retrieve_method": "hybrid",   # keyword | vector | hybrid | agentic (legacy "rrf" mapped to hybrid)
        "agentic_rollout_pct": 0,
        "search_timeout_sec": 3.0,
        "load_timeout_sec": 5.0,
        "search_top_k": 10,
        "foresight_max_items": 3,
        "foresight_max_chars": 200,   # P2b: per-item char budget
        "profile_max_items": 5,
        "facts_max_items": 5,
        "episodes_max_items": 3,
        "circuit_breaker_enabled": True,
        "failure_threshold": 5,
        "recovery_timeout_sec": 60,
        "log_hit_rates": True,
        "log_latency": True,
    }
    config_path = Path(__file__).parent / "memory_config.yaml"
    if _YAML and config_path.exists():
        try:
            data = yaml.safe_load(config_path.read_text()) or {}
            cfg = data.get("evermemos", data)
            merged = {**defaults, **cfg}
        except Exception as e:
            print(f"  [evermemos] config load error: {e} — using defaults")
            merged = dict(defaults)
    else:
        merged = dict(defaults)

    # P2a: OPENHER_MEMORY__<KEY> env overrides (case-insensitive key)
    prefix = "OPENHER_MEMORY__"
    for env_key, env_val in os.environ.items():
        if env_key.upper().startswith(prefix):
            cfg_key = env_key[len(prefix):].lower()
            if cfg_key in merged:
                # Coerce type from existing default
                orig = merged[cfg_key]
                try:
                    if isinstance(orig, bool):
                        merged[cfg_key] = env_val.lower() in ("1", "true", "yes")
                    elif isinstance(orig, int):
                        merged[cfg_key] = int(env_val)
                    elif isinstance(orig, float):
                        merged[cfg_key] = float(env_val)
                    else:
                        merged[cfg_key] = env_val
                except ValueError:
                    pass  # Keep original on parse error

    return merged

_CFG = _load_memory_config()

# Legacy retrieve_method aliases → v2 SearchInput.method enum
_METHOD_ALIASES = {"rrf": "hybrid"}
_VALID_METHODS = {"keyword", "vector", "hybrid", "agentic"}


def _normalize_method(method: str) -> str:
    method = _METHOD_ALIASES.get(method, method)
    return method if method in _VALID_METHODS else "hybrid"


# ─────────────────────────────────────────────────────────────
# Data Classes
# ─────────────────────────────────────────────────────────────

@dataclass
class SessionContext:
    """
    Per-session context pulled from EverOS at session start.
    Cached locally to avoid repeated API calls within the same session.
    """
    user_profile: str          # Human-readable profile text for Critic/Actor injection
    episode_summary: str       # Narrative episodes for "history recall" injection
    foresight_text: str        # Foresight text — always empty (no v2 endpoint yet)
    interaction_count: int     # Total past episodes with this user (proxy for interaction count)
    has_history: bool          # True if user has any stored memories
    relationship_depth: float  # 0~1, semantic richness-based (not pure count)
    pending_foresight: float   # 0~1, whether there are active foresight memories
    # Metrics
    _fact_count: int = field(default=0, repr=False)
    _profile_count: int = field(default=0, repr=False)
    _episode_count: int = field(default=0, repr=False)
    _foresight_count: int = field(default=0, repr=False)


# ─────────────────────────────────────────────────────────────
# Circuit Breaker
# ─────────────────────────────────────────────────────────────

class _CircuitBreaker:
    """Simple consecutive-failure circuit breaker."""

    def __init__(self, threshold: int = 5, recovery_sec: float = 60.0):
        self._threshold = threshold
        self._recovery_sec = recovery_sec
        self._failures = 0
        self._open_at: Optional[float] = None

    @property
    def is_open(self) -> bool:
        if self._open_at is None:
            return False
        if time.monotonic() - self._open_at > self._recovery_sec:
            self._open_at = None
            self._failures = 0
            print("  [evermemos] 🔄 circuit breaker reset (recovery timeout)")
            return False
        return True

    def record_success(self):
        self._failures = 0

    def record_failure(self):
        self._failures += 1
        if self._failures >= self._threshold and self._open_at is None:
            self._open_at = time.monotonic()
            print(f"  [evermemos] ⚡ circuit OPEN after {self._failures} failures")


class _NoOpBreaker:
    """No-op breaker for when circuit_breaker_enabled=false."""
    is_open = False
    def record_success(self): pass
    def record_failure(self): pass


def _fmt_latency(elapsed_ms: float) -> str:
    """Format latency string, respecting log_latency config flag."""
    if _CFG.get("log_latency", True):
        return f" ({elapsed_ms:.0f}ms)"
    return ""


# ─────────────────────────────────────────────────────────────
# Main Client
# ─────────────────────────────────────────────────────────────

class EverMemOSClient:
    """
    Async EverOS adapter for OpenHer (Cloud + Self-Hosted — unified v2 API).

    All public methods are async. Use asyncio.create_task() for fire-and-forget
    storage operations to avoid blocking the main conversation flow.

    v5: Speaks the EverOS Memory API v2 (POST /api/v2/memory/*), shared between
    EverOS Cloud (https://api.evermind.ai) and self-hosted OSS deployments.
    """

    def __init__(self, base_url: Optional[str] = None, api_key: Optional[str] = None):
        self._base_url = (
            base_url
            or os.environ.get("EVERMEMOS_BASE_URL")
            or _CFG.get("base_url")
            or "https://api.evermind.ai"
        )
        # v2: base_url is just the host — no path suffix needed, every
        # endpoint path already carries its own "/api/v2/..." prefix.
        self._base_url = self._base_url.rstrip("/")

        self._app_id = _CFG.get("app_id", "openher")
        self._project_id = _CFG.get("project_id", "default")

        # Optional API key (required for Cloud, optional for local OSS)
        self._api_key = api_key or os.environ.get("EVERMEMOS_API_KEY")

        self._client: Optional[httpx.AsyncClient] = None
        self._initialized = False

        # Circuit breaker
        cb_enabled = _CFG.get("circuit_breaker_enabled", True)
        if cb_enabled:
            self._cb = _CircuitBreaker(
                threshold=_CFG["failure_threshold"],
                recovery_sec=_CFG["recovery_timeout_sec"],
            )
        else:
            self._cb = _NoOpBreaker()

        if not _CFG.get("enabled", True):
            print("⚠ EverMemOS disabled via config")
            return

        if httpx is None:
            print("⚠ httpx not installed (pip install httpx)")
            return

        try:
            headers = {"Content-Type": "application/json"}
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"

            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers=headers,
                timeout=10.0,
                trust_env=False,  # Bypass system/mac proxy for localhost
            )
            self._initialized = True
            print(f"✓ EverMemOS client initialized (base_url={self._base_url}, retrieve_method={_CFG['retrieve_method']})")
        except Exception as e:
            print(f"⚠ EverMemOS init failed: {e}")

    def _scope(self) -> dict:
        return {"app_id": self._app_id, "project_id": self._project_id}

    async def verify_connection(self) -> bool:
        """Validate API key by making a lightweight request.
        Call at server startup to fail fast on auth errors.
        Returns True if connection is valid, False otherwise.
        """
        if not self._initialized or not self._client:
            return False
        try:
            resp = await self._client.post(
                "/api/v2/memory/get",
                json={**self._scope(), "user_id": "__healthcheck__", "memory_type": "profile", "page_size": 1},
                timeout=8.0,
            )
            if resp.status_code == 401:
                print(f"✗ EverMemOS API key 无效 (HTTP 401) — 请检查 .env 中的 EVERMEMOS_API_KEY")
                self._initialized = False
                return False
            if resp.status_code == 403:
                print(f"✗ EverMemOS 权限不足 (HTTP 403) — 可能是 v1 账号访问了 /api/v2 路由，请检查账号版本")
                return True  # Don't disable — could be transient/config issue
            if resp.status_code == 200:
                print(f"  ↳ EverMemOS API key 验证通过 ✓")
                return True
            # Other status codes (e.g. 500) — warn but don't disable
            print(f"  ↳ EverMemOS health check: HTTP {resp.status_code} (non-fatal)")
            return True
        except Exception as e:
            print(f"  ↳ EverMemOS health check failed: {e} (non-fatal)")
            return True  # Network issue, don't disable — might be transient

    @property
    def available(self) -> bool:
        return self._initialized and self._client is not None and not self._cb.is_open

    # ─────────────────────────────────────────────────────────────
    # Session Lifecycle
    # ─────────────────────────────────────────────────────────────

    async def load_session_context(
        self,
        user_id: str,
        persona_id: str,
        group_id: str = "",
    ) -> SessionContext:
        """
        Called once at session start. Pulls user profile + episodes (with
        nested atomic facts) from EverOS and builds a SessionContext for use
        throughout the session.

        Returns a zero-context SessionContext if unavailable or error.
        """
        empty = SessionContext(
            user_profile="",
            episode_summary="",
            foresight_text="",
            interaction_count=0,
            has_history=False,
            relationship_depth=0.0,
            pending_foresight=0.0,
        )

        if not self.available:
            return empty

        t0 = time.monotonic()
        try:
            timeout = _CFG["load_timeout_sec"]
            max_eps = _CFG["episodes_max_items"]

            async def _get(mtype: str, page_size: int):
                try:
                    resp = await self._client.post(
                        "/api/v2/memory/get",
                        json={
                            **self._scope(),
                            "user_id": user_id,
                            "memory_type": mtype,
                            "page_size": page_size,
                            "sort_order": "desc",
                        },
                        timeout=timeout,
                    )
                    if resp.status_code == 200:
                        return resp.json().get("data", {})
                    return None
                except Exception:
                    return None

            profile_data, episode_data = await asyncio.gather(
                _get("profile", 1),
                _get("episode", max(max_eps, 10)),
            )

            profiles = (profile_data or {}).get("profiles", [])
            episodes = (episode_data or {}).get("episodes", [])
            interaction_count = (episode_data or {}).get("total_count", 0) or 0

            if not profiles and not episodes:
                self._cb.record_success()
                return empty

            profile_lines = []
            fact_lines = []
            episode_lines = []

            if profiles:
                pdata = profiles[0].get("profile_data") or {}
                for k, v in pdata.items():
                    if v and k not in ("id", "memory_type", "user_id", "user_name"):
                        profile_lines.append(f"{k}: {v}")

            max_facts = _CFG["facts_max_items"]
            for ep in episodes:
                summary = ep.get("summary") or ""
                if summary.strip() and len(episode_lines) < max_eps:
                    episode_lines.append(summary.strip())
                for fact in ep.get("atomic_facts") or []:
                    content = fact.get("content", "")
                    if content.strip() and len(fact_lines) < max_facts:
                        fact_lines.append(content.strip())

            # Build readable profile text
            max_profile = _CFG["profile_max_items"]
            parts = []
            if profile_lines:
                parts.append("【用户画像】" + "；".join(profile_lines[:max_profile]))
            if fact_lines:
                parts.append("【已知偏好/事实】" + "；".join(fact_lines[:max_facts]))
            user_profile = "\n".join(parts) if parts else ""

            episode_summary = "；".join(episode_lines) if episode_lines else ""

            # No v2 endpoint for foresight yet — always empty (graceful degradation)
            foresight_text = ""

            # Semantic relationship depth (data richness based)
            data_richness = (
                len(fact_lines) * 2
                + len(profile_lines) * 3
                + len(episode_lines) * 5
            )
            depth = 1.0 - math.exp(-data_richness / 30.0) if data_richness > 0 else 0.0
            if data_richness == 0 and interaction_count > 0:
                depth = 1.0 - math.exp(-interaction_count / 40.0)

            self._cb.record_success()
            elapsed_ms = (time.monotonic() - t0) * 1000

            ctx = SessionContext(
                user_profile=user_profile,
                episode_summary=episode_summary,
                foresight_text=foresight_text,
                interaction_count=interaction_count,
                has_history=bool(profiles or episodes),
                relationship_depth=round(depth, 3),
                pending_foresight=0.0,
                _fact_count=len(fact_lines),
                _profile_count=len(profile_lines),
                _episode_count=len(episode_lines),
                _foresight_count=0,
            )

            if ctx.has_history and _CFG["log_hit_rates"]:
                print(
                    f"  [evermemos] 📚 loaded{_fmt_latency(elapsed_ms)}: "
                    f"{interaction_count} interactions, depth={depth:.2f}, "
                    f"facts={len(fact_lines)}, profile={len(profile_lines)}, "
                    f"episodes={len(episode_lines)}"
                )

            return ctx

        except Exception as e:
            self._cb.record_failure()
            elapsed_ms = (time.monotonic() - t0) * 1000
            print(f"  [evermemos] load_session_context error{_fmt_latency(elapsed_ms)}: {e}")
            return empty

    async def store_turn(
        self,
        user_id: str,
        persona_id: str,
        persona_name: str,
        user_name: str,
        group_id: str,
        user_message: str,
        agent_reply: str,
    ) -> None:
        """
        Store one conversation turn (user + agent messages) to EverOS.
        Called as asyncio.create_task — fire and forget, never blocks.

        session_id = group_id (stable per user↔persona conversation thread).
        Flushes immediately after add to trigger near-real-time extraction
        (v2 splits this into a separate /flush call instead of a per-message
        flush flag).
        """
        if not self.available:
            return

        now_ms = int(time.time() * 1000)
        session_id = group_id or f"{persona_id}__{user_id}"

        try:
            resp = await self._client.post("/api/v2/memory/add", json={
                **self._scope(),
                "session_id": session_id,
                "messages": [
                    {
                        "sender_id": user_id,
                        "sender_name": user_name,
                        "role": "user",
                        "timestamp": now_ms,
                        "content": user_message,
                    },
                    {
                        "sender_id": persona_id,
                        "sender_name": persona_name,
                        "role": "assistant",
                        "timestamp": now_ms + 1,
                        "content": agent_reply,
                    },
                ],
            })
            print(f"  [evermemos] POST add: HTTP {resp.status_code} session={session_id}")
            if resp.status_code not in (200, 202):
                print(f"  [evermemos] store turn failed: {resp.text[:200]}")
                self._cb.record_failure()
                return

            flush_resp = await self._client.post("/api/v2/memory/flush", json={
                **self._scope(),
                "session_id": session_id,
            })
            if flush_resp.status_code not in (200, 202):
                print(f"  [evermemos] flush failed: {flush_resp.text[:200]}")

            self._cb.record_success()

        except Exception as e:
            self._cb.record_failure()
            print(f"  [evermemos] store_turn error: {e}")

    async def store_proactive_turn(
        self,
        persona_id: str,
        persona_name: str,
        group_id: str,
        reply: str,
        tick_id: str,
    ) -> None:
        """
        Store a proactive message (AI-initiated, no user_message).

        Note: v2's MessageItem has no message_id field, so unlike the old
        API this call has no built-in idempotent-retry key — duplicate
        delivery is guarded upstream by the outbox state machine instead.
        """
        if not self.available:
            return

        now_ms = int(time.time() * 1000)
        session_id = group_id or f"{persona_id}__proactive"

        try:
            await self._client.post("/api/v2/memory/add", json={
                **self._scope(),
                "session_id": session_id,
                "messages": [{
                    "sender_id": persona_id,
                    "sender_name": persona_name,
                    "role": "assistant",
                    "timestamp": now_ms,
                    "content": reply,
                }],
            })
            self._cb.record_success()
            print(f"  [evermemos] stored proactive turn (tick={tick_id[:8]})")
        except Exception as e:
            self._cb.record_failure()
            print(f"  [evermemos] store_proactive error: {e}")

    async def close_session(
        self,
        user_id: str,
        persona_id: str,
        group_id: str,
    ) -> None:
        """
        Signal session end to EverOS — forces memory extraction from
        buffered messages via the dedicated /flush endpoint.
        """
        if not self.available:
            return

        session_id = group_id or f"{persona_id}__{user_id}"
        try:
            await self._client.post("/api/v2/memory/flush", json={
                **self._scope(),
                "session_id": session_id,
            })
            print(f"  [evermemos] 🔚 session flushed for {user_id}")
        except Exception as e:
            print(f"  [evermemos] close_session error: {e}")

    # ─────────────────────────────────────────────────────────────
    # Relationship Vector (for GenomeEngine 4D context)
    # ─────────────────────────────────────────────────────────────

    def relationship_vector(self, ctx: SessionContext) -> dict:
        """
        Build the 4D relationship PRIOR vector from SessionContext.
        These are deterministic priors; Critic provides deltas each turn.
        """
        depth = ctx.relationship_depth
        trust = 1.0 - math.exp(-ctx.interaction_count / 40.0) if ctx.interaction_count > 0 else 0.0

        return {
            'relationship_depth': round(depth, 3),
            'emotional_valence': 0.0,
            'trust_level': round(trust, 3),
            'pending_foresight': round(ctx.pending_foresight, 3),
        }

    # ─────────────────────────────────────────────────────────────
    # Query-Based Relevance Retrieval (Phase 3) — P1 enhanced
    # ─────────────────────────────────────────────────────────────

    async def search_relevant_memories(
        self,
        query: str,
        user_id: str,
        group_id: str = "",
    ) -> tuple[str, str, str]:
        """
        Search for memories most relevant to the current user message.

        Uses retrieve_method from config (keyword / vector / hybrid / agentic;
        legacy "rrf" is mapped to "hybrid").

        Returns: (relevant_facts, relevant_episodes, relevant_profile)
                 Empty strings on error or no results.
        """
        if not self.available or not query.strip():
            return "", "", ""

        t0 = time.monotonic()
        retrieve_method = _normalize_method(_CFG.get("retrieve_method", "hybrid"))

        # P2: Agentic rollout percentage
        agentic_pct = _CFG.get("agentic_rollout_pct", 0)
        if agentic_pct > 0:
            import random
            if random.randint(1, 100) <= agentic_pct:
                retrieve_method = "agentic"

        try:
            resp = await self._client.post(
                "/api/v2/memory/search",
                json={
                    **self._scope(),
                    "query": query,
                    "method": retrieve_method,
                    "user_id": user_id,
                    "top_k": _CFG.get("search_top_k", 10),
                    "include_profile": True,
                },
                timeout=_CFG["search_timeout_sec"],
            )

            elapsed_ms = (time.monotonic() - t0) * 1000

            if resp.status_code != 200:
                print(f"  [evermemos] 🔍 search: HTTP {resp.status_code}{_fmt_latency(elapsed_ms)}")
                self._cb.record_success()
                return "", "", ""

            data = resp.json().get("data", {})
            episodes_resp = data.get("episodes", [])
            profiles_resp = data.get("profiles", [])

            if not episodes_resp and not profiles_resp:
                print(f"  [evermemos] 🔍 search: 0 results{_fmt_latency(elapsed_ms)} [{retrieve_method}]")
                self._cb.record_success()
                return "", "", ""

            facts = []
            episodes = []
            profile_attrs = []

            max_facts = _CFG["facts_max_items"]
            max_eps = _CFG["episodes_max_items"]
            max_profile = _CFG["profile_max_items"]

            for ep in episodes_resp:
                summary = ep.get("summary") or ""
                if summary.strip() and len(episodes) < max_eps:
                    episodes.append(summary.strip())
                for fact in ep.get("atomic_facts") or []:
                    content = fact.get("content", "")
                    if content.strip() and len(facts) < max_facts:
                        facts.append(content.strip())

            if profiles_resp:
                pdata = profiles_resp[0].get("profile_data") or {}
                for k, v in pdata.items():
                    if v and len(profile_attrs) < max_profile:
                        if k not in ("id", "memory_type", "user_id", "user_name"):
                            profile_attrs.append(f"{k}: {v}")

            relevant_facts = "；".join(facts) if facts else ""
            relevant_episodes = "；".join(episodes) if episodes else ""
            relevant_profile = "；".join(profile_attrs) if profile_attrs else ""

            self._cb.record_success()

            if _CFG["log_hit_rates"]:
                print(
                    f"  [evermemos] 🔍 search{_fmt_latency(elapsed_ms)} [{retrieve_method}]: "
                    f"facts={len(facts)}, episodes={len(episodes)}, profile={len(profile_attrs)}"
                )

            return relevant_facts, relevant_episodes, relevant_profile

        except Exception as e:
            self._cb.record_failure()
            elapsed_ms = (time.monotonic() - t0) * 1000
            print(f"  [evermemos] 🔍 search error{_fmt_latency(elapsed_ms)}: {e}")
            return "", "", ""
