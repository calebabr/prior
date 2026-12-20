"""Bot runner: an asyncio background task in the API process that runs maker_strategy passes.

Fail-safe: trades only after reading desired=running from the store. Stop never raises and never depends on
the store, Kalshi or the network for its first two steps. Trading logic lives in kalshi_bot/ and is untouched.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import io
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from collections import deque

from .db import schemas
from .services import arb as arbsvc
from .services import arbcontain
from .services import arbguard
from .services import botfiles
from .services import journalsync
from .services import closetime as ctsvc
from .services import exits as exitsvc
from .services import fillquality as fq
from .services import pnl as pnlsvc
from .services import queuepos as qp
from .services import riskgate
from .services import alerts as alertsvc
from .services import arming as armsvc
from .services import breaker as breakersvc
from .services import kalshi_recon as recon
from .services import strategies as strat
from .services import shadow as shadowsvc
from .services import shadow_model as shadow_model
from .services.alerts import Alerter
from .services.webpush import PushService
from .services.logbuffer import install as install_logbuffer
from . import version as ver
from . import cpuyield as cy
from .services import handover as hosvc
from .services.lease import LEADER, LeaseManager, hostname, new_instance_id

log = logging.getLogger("control_api.runner")

from .settings import LIVE_CONFIRM, live_gates_from  # noqa: E402,F401  (re-exported)
JOURNAL_REHYDRATE_DAYS = 35
MONITOR_EVERY = timedelta(days=7)
TIMER_SECONDS = 60
RUN_ONCE_MIN_GAP = timedelta(seconds=60)     # S-22: Run once can't stack passes on the 512 MB instance
FILL_QUALITY_BUDGET_S = 20                   # S-24: total time budget for one fill-quality evaluation
QUEUE_BUDGET_S = 20                          # same pattern for one queue-position evaluation
CLOSE_TIME_BUDGET_S = 20                     # same pattern for one close-time backfill
CLOSE_TIME_INSERT_TIMEOUT_S = 5              # close-time lookups for new episodes (inside the queue budget)
FILLS_SYNC_EVERY = timedelta(minutes=30)
FILLS_SYNC_ON_DEMAND_MIN = timedelta(minutes=2)   # B3: reads / idle loop start a sync at most this often (also after
                                                  # a failure); measured from the last attempt, not the last success
FILLS_SYNC_TIMEOUT_S = 60
FILLS_STUCK_AFTER_S = 600                       # security L-1: a fetch busy this long is reported (error + one alert)
FILLS_MAX_PAGES = 60                            # security L-1: pages per fills endpoint (1000 each) before giving up
FILLS_FIRST_DAYS = 35
# fill source attribution (UX item Y1; services/strategies.py)
MAKER_OID_MAX = 150_000             # journal maker order ids kept in memory (~35 days of quotes)
ORDER_LOOKUPS_PER_SYNC = 20         # GET /portfolio/orders/{id} for fills no local evidence explains
SOURCE_BACKFILL_MAX = 20_000        # fills relabelled by the startup backfill
SOURCE_BACKFILL_BUDGET_S = 60
RECON_DEFAULT_TIME = "06:00"         # item 14: local time the daily recon becomes due when no summary time is set
RECON_BUDGET_S = 180                # whole daily recon (its Kalshi reads have their own 120 s bound)
PNL_TODAY_TTL_S = 60                # /status today P&L cache
PNL_TODAY_CACHE_MAX = 16            # entries kept, one per (mode, validated time zone); oldest dropped first
# /status rolling P&L (pnl_pair): fresh for PNL_PAIR_TTL_S; an older value of the SAME mode is served while one
# shared refresh runs (stale-while-revalidate) up to PNL_PAIR_MAX_STALE_S; past that, or with no value for the mode,
# a poll waits for the shared refresh up to PNL_PAIR_WAIT_S (then null, as before). A fills sync or label backfill
# marks the value stale. The refresh's store reads stay on the loop; the windows() maths runs in a worker thread.
PNL_PAIR_TTL_S = 10.0
PNL_PAIR_MAX_STALE_S = 120.0
PNL_PAIR_WAIT_S = 5.0
PNL_PAIR_REFRESH_BUDGET_S = 30.0
RECENT_PASSES = 12
FILL_ALERT_MAX_LINES = 3
# release process (docs/RELEASE_PROCESS.md section 4): lease, fencing, graceful handover
FENCE_MARGIN_S = 5.0                # a pass starts only if the lease outlives PASS_BUDGET_S + this margin
SHUTDOWN_TAIL_S = 10.0              # after the order step: time for the pass's journal/heartbeat writes (capped below)
# Item 11 (option b, $0): the graceful shutdown must fit Render's DEFAULT window. Render sends SIGTERM and waits its
# shutdown delay, default 30 s, before SIGKILL (https://render.com/docs/deploys, cited in docs/RELEASE_PROCESS.md);
# the free plan rejects maxShutdownDelaySeconds, so 30 s is the real window. Settings.shutdown_delay_s defaults to
# it (env SHUTDOWN_DELAY_S only for a paid plan that really raised the delay).
RENDER_SHUTDOWN_WINDOW_S = 30.0
# uvicorn drains in-flight requests for up to --timeout-graceful-shutdown BEFORE the lifespan shutdown (this runner)
# starts, so that time comes out of the same window. Must match render.yaml's startCommand.
UVICORN_GRACEFUL_S = 5.0
SHUTDOWN_MARGIN_S = 3.0             # event loop, store.close() and process exit before SIGKILL
SHUTDOWN_STORE_TIMEOUT_S = 2.0      # each shutdown store call (journal flush, state read, handover read, release)
SHUTDOWN_RESERVE_S = 4 * SHUTDOWN_STORE_TIMEOUT_S   # kept free after the order step for those four calls
CANCEL_TIMEOUT_S = 25.0             # same bound as Stop's own cancel
STOP_OTHER_ENV_WAIT_S = 8.0         # P2-H1: Stop's reply waits at most this for the other env (it keeps going after)
# Stop's store write: bounded at STOP_STORE_WRITE_S, run as a task; the response waits for it at most
# STOP_STORE_WAIT_S (a healthy store lands well inside that, so the response reflects it as before). A slower write
# carries on in the background; until it lands, a Start or arbitrage enable is refused (Stop wins), and if it fails
# the existing desired=stopped retry takes over.
STOP_STORE_WRITE_S = 5.0
STOP_STORE_WAIT_S = 0.6
# CA-2: Stop's cancel runs on its own pool, never the default executor, so monitor runs, abandoned arb scans or
# anything else using asyncio.to_thread can never queue it behind them. 4 workers: a few Stop taps against a hung
# Kalshi can each hold one for up to CANCEL_TIMEOUT_S and a new tap still gets a thread.
STOP_WORKERS = 4
ARB_SCAN_TIMEOUT_S = 120.0          # an arb scan is abandoned after this (its thread stays on the 1-worker arb pool)
ARB_HELD_READ_MAX = 20000           # executed-opportunity rows read to rebuild the opposite-set gate (more: refuse)
ARB_SENT_PREFIXES = ("FILLED", "PARTIAL", "ERROR")   # executed values whose cost counts toward the day's arb spend
ARB_SKIP_PERSIST_EVERY = timedelta(hours=1)          # a repeated skip (same event + reason kind) is stored once/hour
ARB_SKIP_SEEN_MAX = 2000
ARB_EQUITY_SNAPSHOT_MAX_AGE = timedelta(hours=6)     # item 4: an older account snapshot is not used for equity
# grouped order-error alerts from the strategy's write_errors:/trading_paused lines (one per pass, throttled)
ORDER_ERROR_ALERT_EVERY = timedelta(minutes=30)
PAUSED_ALERT_EVERY = timedelta(hours=1)
SHADOW_RETRY_S = 60                 # a shadow cycle skipped for a transient reason retries after at most this
SHADOW_TRANSIENT = ("standby", "pass_running", "busy", "stop_running", "error")
SHADOW_VARIANT_TICK_S = 30           # 2A-3 wave 2: how often the variant loop checks which cadence is due
# S-25: queue-position, fill-quality and fills-sync Kalshi reads run on their own small pool with a short client,
# never on the default executor that Stop's cancel uses.
TELEMETRY_WORKERS = 2
TELEMETRY_CLIENT_TIMEOUT_S = 10.0
TELEMETRY_CLIENT_MAX_RETRIES = 1
# Owner-exit rebuy block (docs/API.md "Early exits"): markets where an owner fill closed contracts a BOT lot held
# (services/exits.bot_exit_markets) that have not settled get no new maker bid and no arbitrage set. Recomputed before
# each maker pass from the stored fills after a fresh fills sync; all of it on the telemetry pool, the store and the
# one-worker exit-block pool, never on anything Stop uses. Every step is bounded; a failure keeps the last known set.
EXIT_BLOCK_BUDGET_S = 8.0           # the whole refresh before a pass (fresh sync wait + store reads + matching)
EXIT_BLOCK_SYNC_WAIT_S = 5.0        # of which the fresh fills sync is waited for (it carries on in the background)
EXIT_BLOCK_DAYS = 35                # stored fills read (same lookback as the exit matching elsewhere)
EXIT_BLOCK_FILLS_MAX = 20000        # a read this long is treated as truncated: the last known set is kept as well
EXIT_BLOCK_SETTLEMENTS_MAX = 5000
EXIT_BLOCK_CANCEL_TIMEOUT_S = 10.0  # the runner's own cancel of blocked bids after a pass that failed or timed out
EXIT_BLOCK_ARB_REFRESH_S = 600.0    # an executing arb scan refreshes the set if no refresh ran for this long
EXIT_BLOCK_STATUS_MAX = 200         # tickers listed on GET /api/status
EXIT_BLOCK_MAX = 500                # blocked tickers kept per env (memory and store; schemas.EXIT_BLOCKS_MAX)
EXIT_BLOCK_STORE_TIMEOUT_S = 3.0    # each load / save of the persisted set (exit_blocks collection)
# Sale watcher (wave 3): while the maker or an executing arbitrage runs, the leader refreshes the set about every
# EXIT_WATCH_EVERY_S and cancels the bot's resting mm- bids on a newly blocked market at once (reads and cancels only),
# on its own one-worker pool. A market blocked while a pass runs is cancelled again once that pass has ended.
EXIT_WATCH_EVERY_S = 60.0
EXIT_WATCH_BUDGET_S = 25.0          # one whole watcher tick (refresh <= EXIT_BLOCK_BUDGET_S + cancel bound)
_ENV_KEYS = ("KALSHI_ENV", "MAKER_LIVE", "KALSHI_API_KEY_ID", "KALSHI_PRIVATE_KEY", "KALSHI_PRIVATE_KEY_PATH",
             "KALSHI_LIVE_CONFIRM", "KALSHI_BASE_URL", "ARB_LIVE")   # the runner never uses env ARB_LIVE
_ENV_LOCK = threading.Lock()      # os.environ is process-global: one pass/monitor/factory at a time


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _pnl_pair_done(task: asyncio.Task) -> None:
    """Retrieves a /status P&L refresh's error (logged by type only), so an unawaited refresh never warns."""
    if not task.cancelled() and task.exception() is not None:
        log.warning("pnl refresh failed: %s", type(task.exception()).__name__)


def _state_stamp(st: dict | None) -> tuple:
    """What identifies a stored state doc version. updated_utc alone can tie (ms precision, two writes in one
    millisecond), which would hide a Stop written by another instance; the control fields cannot."""
    st = st or {}
    return tuple(st.get(k) for k in ("updated_utc", "updated_by", "desired", "mode", "arb_desired", "arb_mode"))


def _where(e: BaseException) -> str:
    """Exception type plus the innermost file:line, never the message (messages can echo secrets)."""
    tb = e.__traceback__
    while tb is not None and tb.tb_next is not None:
        tb = tb.tb_next
    if tb is None:
        return type(e).__name__
    return f"{type(e).__name__} at {os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"


def _env(name: str) -> str | None:
    v = (os.environ.get(name) or "").strip()
    return v or None


def normalize_pem(text: str | None) -> str | None:
    """Rebuild a PEM private key whose line breaks were lost or turned into spaces or a literal backslash-n when it was
    pasted into a one-line dashboard field, and add the BEGIN/END lines when only the base64 body was pasted. Anything
    else is returned unchanged."""
    if not text:
        return text
    t = text.replace("\n", "\n").strip()
    m = re.fullmatch(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", t, re.S)
    if m:
        label, raw = m.group(1), m.group(2)
        body = re.sub(r"\s+", "", raw)
        return _wrap_pem(label, body)
    body = re.sub(r"\s+", "", t)
    if re.fullmatch(r"[A-Za-z0-9+/=]{200,}", body):          # a bare base64 body: find the label that loads
        from cryptography.hazmat.primitives import serialization
        for label in ("PRIVATE KEY", "RSA PRIVATE KEY"):
            pem = _wrap_pem(label, body)
            try:
                serialization.load_pem_private_key(pem.encode(), password=None)
                return pem
            except ValueError:
                continue
    return t


def _wrap_pem(label: str, body: str) -> str:
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "\n".join([f"-----BEGIN {label}-----", *lines, f"-----END {label}-----"]) + "\n"


def mode_keys(mode: str) -> tuple[str | None, str | None]:
    p = "KALSHI_PROD_" if mode == "live" else "KALSHI_DEMO_"
    return _env(p + "API_KEY_ID"), normalize_pem(_env(p + "PRIVATE_KEY"))


def env_has_keys(mode: str) -> bool:
    """P2-H1: whether the owner set API keys for this env (Stop cancels bot orders there even when it is not the
    current mode). Only presence is checked; values are never read out or logged here."""
    p = "KALSHI_PROD_" if mode == "live" else "KALSHI_DEMO_"
    return bool(_env(p + "API_KEY_ID")) and bool(_env(p + "PRIVATE_KEY"))


BOT_ORDER_PREFIXES = ("mm-", "arb-")   # Stop cancels only the bot's own orders (the owner's never)
_CANCEL_GONE_STATUSES = (404,)         # the order is already gone (filled or cancelled): not a failed cancel


_SAVED_ENV: dict | None = None    # the owner's real env while a pass temporarily overrides it


def live_block_reason(settings: Any) -> str | None:
    """Why LIVE (maker or arb) is refused, or None if allowed. Fail-closed:
    * "strategy_not_installed": kalshi_bot is the public stand-in (IS_STANDIN), i.e. the private strategy was not
      overlaid at build time. The stand-in can never trade real money, whatever the env says.
    * "live_not_allowed": env gates 2+3 (prod keys + KALSHI_LIVE_CONFIRM), from the startup snapshot in Settings."""
    if botfiles.is_standin():
        return "strategy_not_installed"
    if not (getattr(settings, "prod_keys_present", False) and getattr(settings, "live_confirm_ok", False)):
        return "live_not_allowed"
    return None


def live_allowed_settings(settings: Any) -> bool:
    """All live gates (strategy installed + env gates 2+3 from the startup snapshot). Fail-closed."""
    return live_block_reason(settings) is None


@contextlib.contextmanager
def kalshi_env(mode: str):
    """Set the bot's env for one pass (under the global env lock); restore afterwards."""
    global _SAVED_ENV
    kid, pk = mode_keys(mode)
    with _ENV_LOCK:
        saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        _SAVED_ENV = saved
        try:
            for k in _ENV_KEYS:
                os.environ.pop(k, None)
            os.environ["KALSHI_ENV"] = "prod" if mode == "live" else "demo"
            os.environ["MAKER_LIVE"] = "true"
            if kid:
                os.environ["KALSHI_API_KEY_ID"] = kid
            if pk:
                os.environ["KALSHI_PRIVATE_KEY"] = pk
            # demo = demo exchange, real orders with play money; live needs the owner's env confirmation
            confirm = LIVE_CONFIRM if mode == "demo" else ((saved.get("KALSHI_LIVE_CONFIRM") or "").strip())
            if confirm:
                os.environ["KALSHI_LIVE_CONFIRM"] = confirm
            yield
        finally:
            # S-19: restore the owner's env FIRST, then clear the marker (still inside the lock)
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            _SAVED_ENV = None


def default_kalshi_factory(mode: str):
    """Authenticated KalshiClient for the mode from env keys, or None if keys are missing."""
    kid, pk = mode_keys(mode)
    if not (kid and pk):
        return None
    botfiles.ensure_bot_path()
    from config import BASE_URLS
    from kalshi_client import KalshiClient
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(pk.replace("\\n", "\n").encode(), password=None)
    # built directly (no env lock), so Stop's cancel never waits for a running pass
    return KalshiClient(BASE_URLS["prod" if mode == "live" else "demo"], key_id=kid, private_key=key, max_retries=2)


def default_public_factory(env: str):
    """Unauthenticated KalshiClient for public market data (arb scans). env: "demo" | "live"."""
    botfiles.ensure_bot_path()
    from config import BASE_URLS
    from kalshi_client import KalshiClient
    return KalshiClient(BASE_URLS["prod" if env == "live" else "demo"], max_retries=2)


def closetime_public_factory(env: str):
    """S-31: unauthenticated client for close-time lookups only: no retries and a short timeout, so a hung GET frees
    its (dedicated) worker quickly. The trading and arb clients keep their own settings."""
    botfiles.ensure_bot_path()
    from config import BASE_URLS
    from kalshi_client import KalshiClient
    return KalshiClient(BASE_URLS["prod" if env == "live" else "demo"], max_retries=ctsvc.CLIENT_MAX_RETRIES,
                        timeout=ctsvc.CLIENT_TIMEOUT_S)


def telemetry_kalshi_factory(mode: str):
    """S-25: authenticated client for read-only telemetry (fills sync, order lookups, queue-position account
    reads): one retry and a short timeout, so an abandoned worker on the telemetry pool ends quickly."""
    kid, pk = mode_keys(mode)
    if not (kid and pk):
        return None
    botfiles.ensure_bot_path()
    from config import BASE_URLS
    from kalshi_client import KalshiClient
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key(pk.replace("\\n", "\n").encode(), password=None)
    return KalshiClient(BASE_URLS["prod" if mode == "live" else "demo"], key_id=kid, private_key=key,
                        max_retries=TELEMETRY_CLIENT_MAX_RETRIES, timeout=TELEMETRY_CLIENT_TIMEOUT_S)


def _bounded_fills(client: Any, min_ts: int) -> list[dict]:
    """Security L-1: the same reads as KalshiClient.get_fills (GET /portfolio/fills, then /historical/fills, newest
    first, deduplicated), but at most FILLS_MAX_PAGES pages per endpoint and stopping on a repeated cursor, so a bad
    cursor can never keep the fetch thread (and with it every later sync) busy for ever. Raises when the limit is hit
    (the sync is recorded as failed; nothing partial is stored). A test double without `request` keeps its own
    get_fills."""
    botfiles.ensure_bot_path()
    try:
        from kalshi_client import KalshiClient, KalshiError
    except Exception:  # noqa: BLE001
        KalshiClient = KalshiError = None   # noqa: N806
    if KalshiClient is None or not isinstance(client, KalshiClient):
        return list(client.get_fills(min_ts=min_ts) or [])
    out: list[dict] = []
    for path in ("/portfolio/fills", "/historical/fills"):
        cursor, seen = None, set()
        for _ in range(FILLS_MAX_PAGES):
            try:
                body = client.request("GET", path, params={"min_ts": min_ts, "limit": 1000, "cursor": cursor},
                                      auth=True)
            except KalshiError as e:
                if path == "/historical/fills" and e.status in (400, 404):
                    break                                   # no archive access/needed (as get_fills)
                raise
            body = body if isinstance(body, dict) else {}
            out.extend(f for f in (body.get("fills") or []) if isinstance(f, dict))
            cursor = body.get("cursor")
            if not cursor or not body.get("fills"):
                break
            if cursor in seen:
                raise RuntimeError("fills_cursor_repeated")
            seen.add(cursor)
        else:
            raise RuntimeError("fills_page_limit")
    uniq, ids = [], set()
    for f in out:
        fid = f.get("fill_id") or f.get("trade_id")
        if fid not in ids:
            ids.add(fid)
            uniq.append(f)
    return uniq


def telemetry_public_factory(env: str):
    """S-25: unauthenticated short client for fill-quality trades and queue-position books."""
    botfiles.ensure_bot_path()
    from config import BASE_URLS
    from kalshi_client import KalshiClient
    return KalshiClient(BASE_URLS["prod" if env == "live" else "demo"], max_retries=TELEMETRY_CLIENT_MAX_RETRIES,
                        timeout=TELEMETRY_CLIENT_TIMEOUT_S)


_WRITE_ERRORS_RE = re.compile(r"^write_errors:\s*cancel=(\d{1,6})\s+place=(\d{1,6})\s+paused=([01])\s*$", re.M)
_SHARD_SHORT_RE = re.compile(r"^shard_short:\s*\S{1,80}\s+shard=(\d{1,3})\s+need=(\d{1,9}\.\d{2})\s+have=(\d{1,9}\.\d{2})\s*$",
                             re.M)
SHARD_ALERT_EVERY = timedelta(hours=6)
_SERIES_CAPPED_RE = re.compile(r"^series_capped:\s*([A-Za-z0-9_.\-]{1,40})\s+exposure=(\S{1,20})\s+cap=(\S{1,20})\s*$",
                               re.M)
_PAUSED_RE = re.compile(r"^trading_paused\b", re.M)
_CAP_SKIPPED_RE = re.compile(r"^series_cap_skipped:", re.M)


def _float_or_none(s: str) -> float | None:
    try:
        f = float(s.lstrip("$"))
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def parse_write_report(out: str | None) -> dict:
    """The strategy's write-path summary from one pass's captured stdout: the LAST `write_errors:` line (cancel and
    place failure counts, paused flag), every `series_capped:` line, a `trading_paused` line and a
    `series_cap_skipped:` line. Missing lines mean zero / none. Pure; never raises."""
    rep = {"cancel": 0, "place": 0, "paused": False, "series_capped": [], "series_cap_skipped": False}
    if not isinstance(out, str) or not out:
        return rep
    m = None
    for m in _WRITE_ERRORS_RE.finditer(out):
        pass
    if m is not None:
        rep["cancel"], rep["place"] = int(m.group(1)), int(m.group(2))
        rep["paused"] = m.group(3) == "1"
    if _PAUSED_RE.search(out):
        rep["paused"] = True
    seen = set()
    for s in _SERIES_CAPPED_RE.finditer(out):
        if s.group(1) in seen or len(seen) >= 50:
            continue
        seen.add(s.group(1))
        rep["series_capped"].append({"series": s.group(1), "exposure": _float_or_none(s.group(2)),
                                     "cap": _float_or_none(s.group(3))})
    rep["series_cap_skipped"] = bool(_CAP_SKIPPED_RE.search(out))
    short = _SHARD_SHORT_RE.findall(out)[:50]
    if short:                                   # bids limited by the cash on their market's exchange shard
        shard, need, have = min(short, key=lambda x: float(x[2]))
        rep["shard_short"] = {"shard": int(shard), "need": float(need), "have": float(have), "count": len(short)}
    return rep


class FenceBlocked(RuntimeError):
    """The lease is not confirmed (standby, expired, lost or unknown): nothing may be sent to Kalshi."""


class StopInProgress(RuntimeError):
    """A Stop is running, or landed while a Start/arb-enable was in flight: Stop wins and the start is refused."""


class RunnerDisabled(RuntimeError):
    """RUNNER_ENABLED=false: nothing can start trading (S-10)."""


class NotArmed(RuntimeError):
    """Item 10: the strategy is not armed for LIVE; nothing is sent (not an error, no heartbeat)."""


class ConfigInvalid(RuntimeError):
    """Start refused: the stored config still fails validation (S-12). str() is the plain-English reason."""


INVALID_CONFIG_PREFIXES = ("stored config failed validation", "monitor wrote an invalid config")


class ArbCompletionGate:
    """H3-B: the runner's re-checks for arb_scanner.execute's ONE-shot completion of a partial DEMO-EXECUTE set.
    approve(extra_cost) -> None (go) | reason: once only; the demo-execute re-checks (stop generation, not stopping,
    not shutting down, leader + R1 fence, kill switch, maker and arb in demo, the setting still on), the demo
    exchange asserted on the client, then the account risk gate on the extra spend with fresh balance and positions,
    re-checked under the budget lock and reserved before any order (counted on top of the set's reservation).
    ok() -> bool: the same re-checks, called by the scanner right before each completion order. Never raises.
    Never built for live: the runner passes it only for kind "demo-execute"."""

    def __init__(self, runner: "Runner", client: Any, event: str, gen: int, budget: dict, frac: float) -> None:
        self.runner, self.client, self.event, self.gen = runner, client, event, gen
        self.budget, self.frac = budget, frac
        self.used = False

    def ok(self) -> bool:
        r = self.runner
        try:
            return bool(not (self.budget or {}).get("abandoned") and r._arb_demo_ok(self.gen)
                        and r._arb_complete_wanted() and r.mode == "demo" and arbsvc.demo_base_ok(self.client))
        except Exception:  # noqa: BLE001
            return False

    def approve(self, extra_cost: Any) -> str | None:
        if self.used:
            return "already attempted"
        self.used = True
        if not self.ok():
            return "stopped"
        try:
            extra = float(extra_cost)
        except (TypeError, ValueError):
            return "bad input"
        try:
            cash = float((self.client.get_balance() or {}).get("balance") or 0) / 100.0
        except Exception as e:  # noqa: BLE001
            return f"balance {type(e).__name__}"
        try:
            body = self.client.get_positions() if callable(getattr(self.client, "get_positions", None)) else None
            truncated = isinstance(body, dict) and body.get("truncated") is True
            positions = (body or {}).get("market_positions") if isinstance(body, dict) else None
            by_series = riskgate.exposure_by_series(positions)
            ev_exp = riskgate.exposure_of_event(positions, self.event)
        except Exception:  # noqa: BLE001
            return "gate positions unreadable"
        if truncated:
            return "gate positions truncated"
        r = self.runner
        day = (self.budget or {}).get("day")
        if day is None:
            return "gate day spend unknown"
        caps = arbsvc.effective_caps(r.arb_settings(),
                                     r._arb_equity_of("demo-execute", cash, sum(by_series.values())))
        with r._arb_budget_lock:
            ok, why = riskgate.check_arb(extra, riskgate.series_of(self.event), by_series, cash, self.frac,
                                         self.budget["scan"], day["amount"], caps, event_exposure=ev_exp)
            if not ok:
                return f"gate {why}"
            if not self.ok():
                return "stopped"
            self.budget["scan"] += extra
            day["amount"] = round(day["amount"] + extra, 6)
        return None


def _scanner_takes(scanner: Any, name: str) -> bool:
    """The installed arb_scanner.execute takes keyword `name` (an older overlay may not)."""
    try:
        return name in inspect.signature(scanner.execute).parameters
    except (TypeError, ValueError, AttributeError):
        return False


def _pass_deadline_hooks(ms: Any) -> tuple[Callable | None, Callable | None]:
    """(set_pass_deadline, clear_pass_deadline) of the installed strategy, or (None, None) when it has no whole-pass
    time limit (the stand-in or an older overlay): feature-detected, never required."""
    s, c = getattr(ms, "set_pass_deadline", None), getattr(ms, "clear_pass_deadline", None)
    return (s, c) if callable(s) and callable(c) else (None, None)


def _block_hooks(ms: Any) -> tuple[Callable | None, Callable | None]:
    """(set_blocked_markets, clear_blocked_markets) of the installed strategy, or (None, None) for an older overlay
    without the owner-exit rebuy block: feature-detected; the pass then runs as before and one alert says so."""
    s, c = getattr(ms, "set_blocked_markets", None), getattr(ms, "clear_blocked_markets", None)
    return (s, c) if callable(s) and callable(c) else (None, None)


def _env_name(mode: str | None) -> str:
    return "live" if mode == "live" else "demo"


def exit_block_compute(fills: list, settlements: list, env: str) -> tuple[set[str], set[str]]:
    """(tickers where an owner fill closed a BOT lot in `env`, tickers with a stored settlement). Pure; runs on the
    exit-block pool. A stored fill without a usable env counts as demo (the backfill rule, as for Activity)."""
    fl = [dict(f, env=f.get("env") if f.get("env") in ("demo", "live") else "demo")
          for f in fills or () if isinstance(f, dict)]
    return exitsvc.bot_exit_markets(fl, env), set(exitsvc.settlement_lookup(settlements or ()))


def _op_tickers(op: Any) -> frozenset | None:
    """The market tickers of an arbitrage opportunity's legs ([(ticker, book_side, price, count)] or dicts), or None
    when any leg is unreadable (the caller then skips the set while a block is active: never a partial set)."""
    try:
        out = set()
        for leg in op.legs:
            t = leg[0] if isinstance(leg, (list, tuple)) else (leg.get("ticker") if isinstance(leg, dict) else None)
            if not t:
                return None
            out.add(str(t))
        return frozenset(out) or None
    except Exception:  # noqa: BLE001
        return None


PASS_TIMEOUT_RC = 3                 # the order step's exit code when the strategy stopped at the pass time limit


def _is_pass_timeout(ms: Any, rc: Any = None, exc: BaseException | None = None) -> bool:
    """The order step stopped at the pass time limit: the strategy exited with PASS_TIMEOUT_RC, or its client's
    PassDeadlineExceeded escaping main(). Only a strategy that has the time-limit hooks can match: for any other
    strategy (the stand-in, an older overlay) the same exit code stays a plain failure."""
    if exc is not None:
        return getattr(exc, "pass_deadline", False) is True
    setter, _clear = _pass_deadline_hooks(ms)
    return setter is not None and isinstance(rc, int) and not isinstance(rc, bool) and rc == PASS_TIMEOUT_RC


class PassTimeout(RuntimeError):
    """The order step stopped at the whole-pass time limit (pass_budget_s): one failed pass, alerted only when two
    passes in a row time out."""


PASS_TIMEOUT_ALERT_AFTER = 2         # consecutive timed-out passes before a "Trading pass error" alert
_ORDER_STEP = threading.local()      # .deadline: the running order step's deadline, in its own worker thread only


def _scanner_can_complete(scanner: Any) -> bool:
    """The installed arb_scanner.execute takes `complete` (an older overlay without it never completes)."""
    return _scanner_takes(scanner, "complete")


class Runner:
    def __init__(self, settings: Any, store: Any, kalshi_factory: Callable[[str], Any] | None = None,
                 alerter: Alerter | None = None, public_factory: Callable[[str], Any] | None = None,
                 shadow_factory: Callable[[], Any] | None = None):
        self.settings = settings
        self.store = store
        self.kalshi_factory = kalshi_factory or default_kalshi_factory
        self.public_factory = public_factory or default_public_factory
        # shadow mode (services/shadow.py): its own read-only, credential-free market-data factory. It never gets the
        # trading factory above, the pass lock, the env lock, the fence or the Stop pool.
        self.shadow_factory = shadow_factory or shadowsvc.default_shadow_factory
        self.alerter = alerter or Alerter(settings)
        self.logs = install_logbuffer()
        self.desired = "stopped"
        self.mode = "demo"
        self.store_ok = False
        self.config: dict = {}
        self.cloud: dict = dict(schemas.DEFAULT_CLOUD_SETTINGS)
        self.running_pass = False
        self.last_pass_started_utc: datetime | None = None
        self.fill_quality_cache: dict | None = None   # S-23: {mode, overall, by_series}; served by /status, /markets
        self._fq_task: asyncio.Task | None = None
        self.post_pass_hook = None     # optional zero-argument callable run after a pass (read-only warm-ups); never raises
        # queue-position telemetry (read-only): journal quote/cancel rows waiting for the next evaluation,
        # order ids cancelled by Stop, and the cached aggregate (same S-23 pattern as fill quality)
        self.queue_stats_cache: dict | None = None
        self._qp_task: asyncio.Task | None = None
        self._qp_rows: deque = deque(maxlen=5000)          # (mode, row)
        self._stop_cancelled: deque = deque(maxlen=2000)   # order ids; appended from Stop's cancel thread
        self.last_stop_utc: datetime | None = None
        self._qp_day: str | None = None
        self._qp_day_count = 0
        # market close time (read-only; services/closetime.py): LRU+TTL cache and the single-flight backfill task
        self.close_times = ctsvc.CloseTimeCache()
        self._ct_task: asyncio.Task | None = None
        # S-31: close-time GETs run on their own small pool, never on the default executor (Stop's cancel uses that).
        # Threads start only on first use; shut down in shutdown().
        self._ct_executor = ThreadPoolExecutor(max_workers=ctsvc.EXECUTOR_WORKERS, thread_name_prefix="closetime")
        self.last_run_utc: datetime | None = None
        self._silence_ref: datetime | None = None   # when the watchdog first saw the bot running (grace for the first pass)
        self.last_error: str | None = None
        self.last_monitor_utc: datetime | None = None
        self.keepalive_state: dict = {"last_ping_utc": None, "ok": None, "error": None}
        self.last_inbound_utc: datetime | None = None
        self._pass_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._bg: set[asyncio.Task] = set()
        self._state_retry: asyncio.Task | None = None
        self._stop_pending = False        # S-3: a Stop whose desired=stopped is not yet in the store
        self._silent_alerted = False
        self._tail: botfiles.JournalTail | None = None
        self._live_downgraded: list[str] = []
        # Start/Stop race: Stop bumps _stop_gen synchronously as its very first statement and holds
        # _stopping > 0 while it runs. Start (and arb enable) refuse if either is set or changed across their awaits.
        self._stop_gen = 0
        self._stopping = 0
        self._stop_writes = 0             # Stop store writes still in flight after their Stop returned
        # fills / P&L sync
        self.last_fills_sync_utc: datetime | None = None
        self.fills_sync_error: str | None = None
        # B3: one sync at a time (after-pass and on-demand share this lock, so a fill is never alerted twice). The
        # lock is never awaited by a waiter: a sync that finds it held (or the previous fetch thread still running)
        # returns "in_flight". Stop never touches it, the telemetry pool or the store writes below.
        self._fills_lock = asyncio.Lock()
        self._fills_fetch: Any = None                # the fetch's concurrent future (busy while not done)
        self._fills_attempt_utc: datetime | None = None   # last on-demand start (success or failure)
        self.fills_on_demand = False                 # set by start() with the background loops; tests set it
        self.fills_sync_trigger: str | None = None   # what started the last sync: "pass", "read:<route>", "idle"
        # security M-1: per-env watermark and error (a mode switch never shortens the other env's window)
        self._fills_synced: dict[str, datetime] = {}
        self._fills_err: dict[str, str | None] = {}
        # security L-1: when the running fetch started (monotonic), its env, and the fetch already alerted as stuck
        self._fills_fetch_started: float | None = None
        self._fills_fetch_env: str | None = None
        self._fills_stuck_alerted: Any = None
        # bracket arbitrage (on/off + live live in the store's state doc; numeric settings in config["arb"])
        self.arb_desired = "stopped"
        self.arb_mode = "demo"           # demo = log-only; live = execute on prod (needs the env gates)
        self.arb_lock = asyncio.Lock()
        self.arb_running_scan = False
        self.arb_last_scan_utc: datetime | None = None
        self.arb_last_error: str | None = None
        self.arb_scans = 0
        self.arb_found = 0
        self.started_utc = utcnow()          # when the in-memory counters (arb_scans / arb_found) began counting
        self.arb_recent: deque = deque(maxlen=200)   # in-memory copy, used if the store is unreachable
        # risk gate: today's arb spend per kind ("live" / "demo-execute"): {date, amount, mark}; see _arb_day_state
        self._arb_day: dict[str, dict] = {}
        # opposite-set gate: per kind, {date, mark, events: {event: {"YES"/"NO"}}} of executed sets; see _arb_held_state
        self._arb_held: dict[str, dict] = {}
        self._arb_budget_lock = threading.Lock()
        self._arb_skip_seen: dict[tuple[str, str], datetime] = {}   # (event, reason kind) -> last stored skip
        # item 3 contain-and-degrade: per kind, {mark, records: [contained partials, last 48 h]}; rebuilt from the
        # stored arbitrage log after a restart or a leadership change (see _arb_contain_state, services/arbcontain)
        self._arb_contain: dict[str, dict] = {}
        # L-2: {kind, event} while arb_scanner.execute is sending a set (worker thread sets/clears it), else None
        self._arb_set_inflight: dict | None = None
        # item 4: latest account snapshot per env ("demo" / "live"): {equity, ts}, from the journal's account rows
        self._arb_equity: dict[str, dict] = {}
        # strategy write-path results of the last pass (write_errors: / series_capped: / trading_paused lines)
        self.last_write_report: dict | None = None
        self._order_alert_utc: datetime | None = None
        self._order_alert_suppressed = 0
        self._paused_alert_utc: datetime | None = None
        self._shard_alert_utc: datetime | None = None
        self._shard_short_passes = 0               # passes in a row with bids cut for shard cash
        # UX sprint: fill sources, today P&L cache, alert history + web push, daily summary
        self._maker_oids: dict[str, None] = {}       # journal maker order ids (insertion ordered, bounded)
        self.source_backfill: dict | None = None
        self._pnl_today: dict[tuple[str, str], tuple[float, dict, str]] = {}   # (env, tz) -> (monotonic t, value, since)
        # /status rolling P&L cache (pnl_pair): (monotonic t, env, generation, value); one shared refresh task
        self._pnl_pair_cache: tuple[float, str, int, tuple] | None = None
        self._pnl_pair_task: asyncio.Task | None = None
        self._pnl_pair_task_key: tuple[str, int] | None = None
        self._pnl_gen = 0                            # bumped when fills / settlements / labels are written
        self._pnl_clock: Callable[[], float] = time.monotonic
        self.push = PushService(settings, store)
        self._daily_sent: str | None = None          # local date of the last daily summary
        # S-25: telemetry Kalshi reads on their own pool (threads start on first use; shut down in shutdown())
        self._tel_executor = ThreadPoolExecutor(max_workers=TELEMETRY_WORKERS, thread_name_prefix="telemetry")
        # CA-2: dedicated pools (threads start on first use). Stop's cancel only on _stop_executor; the monitor and
        # the arb scan each get one worker, so neither can pile threads onto the default executor.
        self._stop_executor = ThreadPoolExecutor(max_workers=STOP_WORKERS, thread_name_prefix="stop")
        # P2-H1: Stop's cancel in the OTHER env (keys set, not the current mode) runs on its own small pool, single-
        # flight per env, so a hung other env never takes a worker the current-mode cancel needs.
        self._stop_other_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stop-other")
        self._other_cancel: dict[str, Any] = {}
        # P3-B: failed cancels per env (thread-safe counter); Stop reports the ones during its own cancel
        self._cancel_failures: dict[str, int] = {}
        self._cancel_fail_lock = threading.Lock()
        self._monitor_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="monitor")
        self._arb_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arb")
        self._shadow_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shadow")
        self._shadow_task: asyncio.Task | None = None
        self._shadow_cf: Any = None           # the worker's concurrent future (busy while not done)
        self._shadow_active = False           # a cycle ran since shadow was last turned on
        self._shadow_summary_utc: datetime | None = None   # last cached-summary refresh (SH-2)
        self.shadow_state: dict = {"last_cycle_utc": None, "last_reason": None, "last_error": None}
        # 2A-3 wave 2 interval variants (env SHADOW_VARIANTS): one shadow cycle at a time (never a trading lock),
        # a shared short read cache, the variant loop, and per-cadence state (last duration feeds the load guard)
        self._shadow_cycle_lock = asyncio.Lock()
        self._shadow_cache = shadowsvc.ReadCache()
        self._shadow_variant_task: asyncio.Task | None = None
        self._shadow_last_duration_s: float | None = None
        self.shadow_variant_state: dict = {}
        self._monitor_running = False     # CA-2: single-flight; a second run while one runs gets monitor_running
        # ---- release process: single-leader lease + fencing (R1), graceful handover (R2/R3), schema (R4)
        g = lambda n, d: getattr(settings, n, d)  # noqa: E731   (tests may pass a minimal settings object)
        self.instance_id = new_instance_id()
        self.pass_budget_s = float(g("pass_budget_s", 25.0))
        self.handover_max_age_s = float(g("handover_max_age_s", 300.0))
        self.lease = LeaseManager(store, instance_id=self.instance_id, version=ver.API_VERSION,
                                  ttl_s=float(g("lease_ttl_s", 60.0)), renew_s=float(g("lease_renew_s", 20.0)))
        self._leader_ready = False        # leader AND the leadership rules (S-3/S-21/handover) have been applied
        self._ready_mark: tuple | None = None   # (generation, transitions) the rules were applied for
        self._schema_ok: bool | None = None     # None unknown (re-checked), False: stored schema is newer
        self._schema_alerted = False
        self._shutting_down = False
        self._strategy_running = False    # the order step (maker_strategy.main in its thread) is executing
        self.pass_timeouts_in_row = 0     # whole-pass time limit: consecutive passes that stopped at pass_budget_s
        self._state_seen_utc: Any = None  # updated_utc of the stored state last applied (remote-Stop detection)
        self._start_epoch = 0             # bumped by every local Start (state sync ignores reads that raced it)
        self._stop_persisted = False      # a Stop in THIS process reached the store
        self._pre_acquire_lease: dict | None = None   # lease doc read just before acquiring (handover token)
        self.handover_result: dict | None = None      # {"kept_live": bool, "reason": str, "utc": str}
        self.fence_blocked = 0
        # item 10: per-strategy LIVE arming (services/arming.py). Not armed until loaded from the store; a disarm
        # whose store write failed stays in force here (re-applied over anything read back)
        self.arming: dict = armsvc.default()
        self._disarm_pending: set[str] = set()
        self._disarm_cancel: asyncio.Future | None = None
        self._disarm_gen: dict[str, int] = {x: 0 for x in armsvc.STRATEGIES}   # M-1: bumped by every disarm
        self._arming_lock = asyncio.Lock()                                       # M-1: serializes arming writes
        # item 14: daily Kalshi reconciliation (local date of the last run; also kept in alerts_state)
        self._recon_day: str | None = None
        self._recon_task: asyncio.Task | None = None
        # L1 loss/drawdown circuit breaker (services/breaker.py): the state mirrors cloud_settings.breaker_state.
        # Not readable until loaded from the store (then every check is skipped with a visible warning, never a trip).
        # Stop never reads or writes any of this.
        self.breaker_state: dict = breakersvc.empty_state()
        self._breaker_loaded = False
        self.breaker_warning: str | None = None
        self._breaker_saved_utc: datetime | None = None     # newest reading time in the stored copy
        self._breaker_unsaved = False                       # the memory copy holds a trip/mark the store lacks
        self._breaker_retry: asyncio.Task | None = None
        self._pass_equity: tuple[str, Any, Any] | None = None   # (env, equity, ts) of this pass's account row
        # owner-exit rebuy block (see EXIT_BLOCK_*): per env the last known blocked tickers (in memory; rebuilt from
        # the stored fills by the first refresh after a restart), refresh bookkeeping, and the pass's applied set.
        # Stop never reads or waits on any of it.
        self._exit_blocked: dict[str, frozenset] = {}
        self.exit_block_state: dict[str, dict] = {}         # env -> {utc, n, error}
        self._exit_block_lock = asyncio.Lock()              # one refresh at a time; never awaited by a waiter
        self._exit_block_mark: dict[str, tuple[int, float]] = {}   # env -> (fills generation, monotonic) of a clean read
        self._exit_block_tried: dict[str, float] = {}       # env -> monotonic start of the last refresh
        # W3-1: envs where a sync stored something that can change the set since the last computation started
        self._exit_block_dirty: set[str] = set()
        self._exit_block_clean: set[str] = set()           # envs with at least one clean computation (this process)
        self._exit_block_warned: set[str] = set()          # envs already alerted "block may be incomplete"
        self._exit_block_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exitblock")
        # persisted set (wave 3): envs whose stored set was read in this leadership, what the store holds, saves running
        self._exit_block_loaded: set[str] = set()
        self._exit_block_saved: dict[str, frozenset] = {}
        self._exit_block_saving: set[str] = set()
        # sale watcher (wave 3): one tick at a time (never awaited by a waiter), its own pool, the markets still to
        # be cleared per env (ticker -> pass count after which a successful cancel is final), and completed passes
        self._exit_watch_lock = asyncio.Lock()
        self._exit_watch_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="exitwatch")
        self._exit_watch_pending: dict[str, dict[str, int]] = {}
        self.exit_watch_state: dict = {"utc": None, "reason": None}
        self._pass_seq = 0
        self._pass_blocked: frozenset = frozenset()         # the set the running order step applies
        self._pass_block_applied = False                    # set by the order-step thread when the hook took it
        self._pass_block_error: str | None = None           # set by the order-step thread when the hook failed
        self._block_inactive_alerted = False
        if isinstance(self.alerter, Alerter):
            self.alerter.on_alert = self._on_alert
            if self.alerter.grouper is None:          # item 18: group repeats of the same alert (urgent never waits)
                self.alerter.grouper = alertsvc.AlertGrouper()

    # ---- paths (read from the bot module each time, so tests can monkeypatch them)
    @property
    def ms(self):
        return botfiles.strategy()

    @property
    def kill_path(self) -> Path:
        return Path(self.ms.KILL)

    @property
    def config_path(self) -> Path:
        return Path(self.ms.CONFIG_PATH)

    @property
    def journal_path(self) -> Path:
        return Path(self.ms.LOG)

    @property
    def arb_kill_path(self) -> Path:
        return Path(arbsvc.scanner().KILL_PATH)

    def arb_kill_switch(self) -> bool:
        try:
            return self.arb_kill_path.exists()
        except OSError:
            return True

    def arb_settings(self) -> dict:
        return arbsvc.current(self.config)

    def arb_state(self) -> str:
        if self.arb_desired != "running" or self.arb_kill_switch():
            return "stopped"
        return ("live" if self.arb_mode == "live" and self.live_allowed() and self.armed("arbitrage")
                else "log-only")

    def kill_switch(self) -> bool:
        try:
            return self.kill_path.exists()
        except OSError:
            return True

    def poll_minutes(self) -> int:
        try:
            p = int(self.config.get("poll_minutes") or self.ms.DEFAULTS["poll_minutes"])
        except (TypeError, ValueError):
            p = 10
        return max(2, min(p, int(self.settings.max_poll_minutes)))

    def next_due_utc(self) -> datetime | None:
        if self.last_run_utc is None:
            return utcnow() if self.desired == "running" else None
        return self.last_run_utc + timedelta(minutes=self.poll_minutes())

    def live_allowed(self) -> bool:
        """Live gates: real strategy installed + env gates from the startup snapshot (S-19), never os.environ."""
        return live_allowed_settings(self.settings)

    def live_block_reason(self) -> str | None:
        return live_block_reason(self.settings)

    # ---- release process: lease + fencing (R1)
    def _fence_ok(self, *, min_remaining_s: float = 0.0) -> bool:
        """May this instance send orders right now? Leader, leadership rules applied, schema not newer than ours,
        and the lease renewed within the TTL (local monotonic clock) with `min_remaining_s` to spare. Pure local
        reads: safe from worker threads. Stop and the persisted stop never call this."""
        return (self._leader_ready and self._schema_ok is True and self.lease.role == LEADER
                and self.lease.fence_ok(min_remaining_s=min_remaining_s))

    def role(self) -> str:
        return "leader" if self._leader_ready and self.lease.role == LEADER else "standby"

    def lease_status(self) -> dict:
        snap = self.lease.snapshot()
        snap["role"] = self.role()
        return snap

    async def _journal_fence_blocked(self, what: str) -> None:
        """Record a refused order step (journal row in the store; never the CSV the strategy writes). Never raises."""
        self.fence_blocked += 1
        log.warning("fence_blocked: %s (role=%s, generation=%s)", what, self.lease.role, self.lease.generation)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.store.add_journal_rows([{
                "utc": utcnow().isoformat(), "event": "fence_blocked", "ticker": "", "side": "", "price": "",
                "count": "", "cost": "", "cell": "", "note": f"{what}; instance {self.instance_id[:8]}"}]), 5)

    async def _check_schema(self) -> None:
        """R4: a stored schema version newer than ours -> standby forever (alert once); older/missing -> ours.
        A store error leaves it unknown (no trading) and it is re-checked on the next lease tick."""
        try:
            stored = await asyncio.wait_for(self.store.get_schema_version(), 5)
            if stored is not None and int(stored) > ver.SCHEMA_VERSION:
                self._schema_ok = False
                if not self._schema_alerted:
                    self._schema_alerted = True
                    msg = (f"Stored data schema {int(stored)} is newer than this release's {ver.SCHEMA_VERSION}: "
                           "this instance stays standby (no trading). Deploy the newer release.")
                    log.error(msg)
                    with contextlib.suppress(Exception):
                        await self.alerter.send("Bot standby: newer data schema", msg, priority="urgent")
                return
            if stored is None or int(stored) < ver.SCHEMA_VERSION:
                await asyncio.wait_for(self.store.set_schema_version(ver.SCHEMA_VERSION), 5)
            self._schema_ok = True
        except Exception as e:  # noqa: BLE001
            self._schema_ok = None if self._schema_ok is not False else False
            log.warning("schema version check failed: %s", type(e).__name__)

    async def _lease_tick(self, *, rehydrate_state: dict | None = None, config_ok: bool = True,
                          stop_gen: int | None = None, stop_persisted: bool | None = None) -> None:
        """One lease iteration: (re)check the schema, renew or acquire, apply the leadership rules on a new
        leadership, adopt remote Stops as leader, mirror the store as standby. Never raises."""
        try:
            if self._shutting_down or not self.settings.runner_enabled:
                return
            if self._schema_ok is not True:
                await self._check_schema()
                if self._schema_ok is not True:
                    self._leader_ready = False
                    return
            if self.lease.role != LEADER:
                try:
                    self._pre_acquire_lease = await self.lease.read()
                except Exception:  # noqa: BLE001
                    self._pre_acquire_lease = None
            was_ready = self._leader_ready
            leader = await self.lease.step()
            mark = (self.lease.generation, self.lease.transitions)
            if leader and (not self._leader_ready or self._ready_mark != mark):
                self._leader_ready = False
                await self._become_leader(st=rehydrate_state, config_ok=config_ok,
                                          reload_config=rehydrate_state is None, stop_gen=stop_gen,
                                          stop_persisted=stop_persisted)
            elif not leader and was_ready:
                self._leader_ready = False
                log.warning("now standby: maker passes, arbitrage and non-Stop cancels are fenced off")
                with contextlib.suppress(Exception):
                    self._spawn(self.alerter.send("Bot is standby", "This instance lost the trading lease; "
                                                  "another instance (or nobody) trades now.", priority="high"))
            if self._leader_ready:
                if rehydrate_state is None:
                    await self._sync_state_from_store()
                    await self._sync_arming_from_store()
            elif rehydrate_state is None:
                await self._mirror_state()
        except Exception as e:  # noqa: BLE001
            log.error("lease tick failed: %s", type(e).__name__)

    async def _lease_loop(self) -> None:
        while True:
            await asyncio.sleep(self.lease.renew_s)
            await self._lease_tick()

    def _apply_local_stop_rules(self, desired: str, arb_desired: str, *, gen: int,
                                persisted_before: bool) -> tuple[str, str]:
        """Stop beats the lease: a Stop in this process (now or during our awaits), a pending Stop write, or a kill
        switch on disk keeps the bot stopped (S-3). Exception: our OWN Stop reached the store and the store now
        says running, so a later Start (2FA, on any instance) superseded it; the stale local file is removed. That
        exception needs the Stop to have been persisted BEFORE the state was read (`persisted_before`), else the
        read may simply predate the Stop's write."""
        if gen != self._stop_gen or self._stopping or self._stop_pending:
            return "stopped", "stopped"
        if desired == "running" and self.kill_switch():
            if persisted_before and self._stop_persisted:
                with contextlib.suppress(OSError):
                    self.kill_path.unlink()
            else:
                log.warning("store says running but the kill switch is present: staying stopped")
                self._stop_pending = True
                self._ensure_stop_retry("rehydrate")
                desired = "stopped"
        if arb_desired == "running" and self.arb_kill_switch():
            arb_desired = "stopped"
        return desired, arb_desired

    async def _become_leader(self, *, st: dict | None = None, config_ok: bool = True,
                             reload_config: bool = True, stop_gen: int | None = None,
                             stop_persisted: bool | None = None) -> None:
        """Apply the restart rules once per new leadership, then open the fence. Re-reads the store (the state may
        have changed while we were standby), reloads the config, keeps LIVE only with a valid signed handover (A2),
        otherwise drops LIVE to demo (S-21). On a store error the fence stays shut and the next tick retries."""
        # the Stop generation from BEFORE the state was read: a Stop after that read always wins below
        gen = self._stop_gen if st is None or stop_gen is None else stop_gen
        persisted_before = self._stop_persisted if st is None or stop_persisted is None else stop_persisted
        lease_mark = (self.lease.generation, self.lease.transitions)
        try:
            if st is None:
                st = await asyncio.wait_for(self.store.get_state(), 5)
            try:
                post = await self.lease.read()
            except Exception:  # noqa: BLE001
                post = None
        except Exception as e:  # noqa: BLE001
            log.error("leadership: state read failed: %s (fence stays shut)", type(e).__name__)
            return
        st = dict(st or schemas.DEFAULT_STATE)
        if reload_config:
            config_ok = await self._load_config()
        await self._sync_arb_guard(why="leadership")   # best effort here; the contain rebuild fails closed on it
        desired = st.get("desired", "stopped") if config_ok else "stopped"
        arb_desired = st.get("arb_desired", "stopped") if config_ok else "stopped"
        desired, arb_desired = self._apply_local_stop_rules(desired, arb_desired, gen=gen,
                                                            persisted_before=persisted_before)
        if self.breaker_tripped():
            # L1: a persisted circuit-breaker trip keeps both stopped until an acknowledged Start (fresh 2FA)
            desired, arb_desired = "stopped", "stopped"
        mode, arb_mode = st.get("mode", "demo"), st.get("arb_mode", "demo")
        reason = None
        kept_live = False
        prev_holder = (self._pre_acquire_lease or {}).get("holder")
        took_over = bool(prev_holder) and prev_holder != self.instance_id    # another process held it before
        if mode == "live":
            token = ((self._pre_acquire_lease or {}).get("handover") or (post or {}).get("handover"))
            reason = await self._check_handover(token, st, desired)
            kept_live = reason is None
            self.handover_result = {"kept_live": kept_live, "reason": reason or "valid", "utc": iso(utcnow())}
            log.warning("signed handover: %s", "LIVE kept" if kept_live else f"refused ({reason}): demo")
        self._pre_acquire_lease = None
        self._live_downgraded = [n for n, m in (("maker", "demo" if kept_live else mode), ("arbitrage", arb_mode))
                                 if m == "live"]
        # S-54: `seen` stays the updated_utc of OUR READ. Our own writes below change the doc, so the next sync
        # (lease tick, or _pre_order_fence before the first pass) re-reads it and adopts a Stop that another instance
        # wrote between our read and our write.
        seen = _state_stamp(st)
        if self._live_downgraded:
            log.warning("live state in store not restored after restart: %s now demo", self._live_downgraded)
            kw = {"mode": "demo"} if "maker" in self._live_downgraded else {}
            if "arbitrage" in self._live_downgraded:
                kw["arb_mode"] = "demo"
            try:
                await asyncio.wait_for(self.store.set_state(by="rehydrate", **kw), timeout=5)
            except Exception as e:  # noqa: BLE001   (memory says demo below; fail-safe either way)
                log.error("demo mode not persisted at startup: %s", type(e).__name__)
        if st.get("arb_desired") == "running" and arb_desired == "stopped" and config_ok:
            try:
                await asyncio.wait_for(self.store.set_state(by="rehydrate", arb_desired="stopped"), timeout=5)
            except Exception as e:  # noqa: BLE001
                log.error("arb stopped not persisted at startup: %s", type(e).__name__)
        # a Stop that landed during the awaits above wins; no await from here to the fence opening
        desired, arb_desired = self._apply_local_stop_rules(desired, arb_desired, gen=gen,
                                                            persisted_before=persisted_before)
        if (self.lease.generation, self.lease.transitions) != lease_mark or self.lease.role != LEADER:
            return                                    # lost the lease meanwhile: next tick starts again
        self.desired, self.arb_desired = desired, arb_desired
        self.mode = "live" if kept_live else "demo"
        self.arb_mode = "demo"
        self._state_seen_utc = seen
        # rebuy block: a new leadership re-reads the persisted set before its first order step or arbitrage set
        self._exit_block_loaded.clear()
        self._exit_block_mark.clear()
        self._leader_ready = True
        self._ready_mark = lease_mark
        if self.fills_on_demand:                          # with the background loops: warm it now (bounded)
            self._spawn(self.refresh_exit_block(self.mode, why="leader"))
        log.warning("leader (generation %s): desired=%s mode=%s", self.lease.generation, self.desired, self.mode)
        if self.desired == "stopped" and took_over:
            # S-53 (b): the previous holder may have left orders resting after a Stop it never saw (SIGKILL, an
            # overrun, or a Stop that landed elsewhere mid-pass). Best effort, in the background, stored mode.
            # Only on a takeover from another process: a first-ever lease has no predecessor to clean up after.
            stored_mode = st.get("mode") if st.get("mode") in ("demo", "live") else self.mode
            self._spawn(self._best_effort_cancel(stored_mode, "leader started stopped"))
            # P2-H1 / P4-L1: and every other env with keys (orders left after a switch), on Stop's other-env pool,
            # one per env at a time, so a hanging exchange never holds a worker the current-mode Stop needs
            others = self._start_other_cancels(stored_mode)
            if others:
                self._spawn(self._log_other_cancels(others, "leader started stopped"))
        await self._alert_resumed_state(st, kept_live=kept_live)

    async def _log_other_cancels(self, others: dict, why: str) -> None:
        """Background wait for other-env cancels started outside Stop (takeover). Logs only; never raises."""
        try:
            n, errs = await self._finish_other_cancels(others, asyncio.get_running_loop().time() + CANCEL_TIMEOUT_S)
            if n or errs:
                log.warning("%s: other env cancelled=%s errors=%s", why, n, errs)
        except Exception as e:  # noqa: BLE001
            log.error("%s: other env cancel failed: %s", why, type(e).__name__)

    async def _best_effort_cancel(self, mode: str, why: str, timeout: float | None = None) -> int:
        """Cancel resting mm- orders (the same call Stop makes; no fence: it only removes risk). Never raises."""
        try:
            n = await asyncio.wait_for(self._cancel_in_stop_pool(mode),
                                       timeout=CANCEL_TIMEOUT_S if timeout is None else timeout)
            if n:
                log.warning("%s: cancelled %s resting mm- orders (%s)", why, n, mode)
            return n
        except Exception as e:  # noqa: BLE001
            log.error("%s: cancel failed: %s", why, type(e).__name__)
            return 0

    async def _check_handover(self, token: Any, st: dict, desired: str) -> str | None:
        """None if the signed handover lets us keep LIVE (consumes its nonce), else the refusal reason."""
        if not token:
            return "no_token"
        reason = hosvc.verify(hosvc.key_bytes(self.settings), token,
                              config_hash=hosvc.config_hash(botfiles.public_config(self.config)),
                              stop_seq=hosvc.state_fingerprint(st), now=utcnow(), max_age_s=self.handover_max_age_s)
        if reason:
            return reason
        if desired != "running" or self._stop_gen != 0 or self._stop_pending or self.kill_switch():
            return "stop_since"
        if not self.live_allowed():
            return self.live_block_reason() or "live_not_allowed"
        if not all(mode_keys("live")):
            return "no_prod_keys"
        try:
            fresh = await asyncio.wait_for(self.store.consume_handover(str(token.get("nonce"))), 5)
        except Exception as e:  # noqa: BLE001
            return f"consume_failed:{type(e).__name__}"
        return None if fresh is True else "replayed"

    async def _sync_state_from_store(self) -> None:
        """Leader: adopt a Stop written to the store by another instance (a standby got the Stop request). Only a
        state doc that CHANGED since we last applied it counts. Never raises."""
        gen, ep = self._stop_gen, self._start_epoch
        try:
            st = await asyncio.wait_for(self.store.get_state(), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("state sync failed: %s", type(e).__name__)
            return
        if not st or gen != self._stop_gen or ep != self._start_epoch or self._stopping:
            return
        u = _state_stamp(st)
        if u == self._state_seen_utc:
            return
        self._state_seen_utc = u
        if st.get("desired") == "stopped" and self.desired == "running":
            log.warning("persisted Stop found in the store (by %s): stopping here too",
                        str(st.get("updated_by") or "?")[:64])
            await self.stop(by="persisted-stop")
        elif st.get("arb_desired") == "stopped" and self.arb_desired == "running":
            self.arb_desired, self.arb_mode = "stopped", "demo"

    async def _mirror_state(self) -> None:
        """Standby: show what the store says (never trades). Local Stops still win. Never raises."""
        gen, ep, persisted = self._stop_gen, self._start_epoch, self._stop_persisted
        try:
            st = await asyncio.wait_for(self.store.get_state(), 5)
        except Exception:  # noqa: BLE001
            return
        if not st or gen != self._stop_gen or ep != self._start_epoch or self._stopping:
            return
        desired, arb_desired = st.get("desired", "stopped"), st.get("arb_desired", "stopped")
        if self._stop_pending or (self.kill_switch() and not (persisted and self._stop_persisted)):
            desired = "stopped"
        self.desired, self.arb_desired = desired, arb_desired
        self.mode, self.arb_mode = st.get("mode", "demo"), st.get("arb_mode", "demo")
        self._state_seen_utc = _state_stamp(st)

    # ---- lifecycle
    async def start(self) -> None:
        await self.rehydrate()
        if not self.settings.runner_enabled:
            # S-10: RUNNER_ENABLED=false is the out-of-band emergency stop. Run Stop once (kill switches, cancel
            # resting mm- orders, persist stopped; never raises), then nothing trades until the env is changed.
            res = await self.stop(by="env:RUNNER_ENABLED=false")
            log.warning("runner disabled by env: stop ran at startup (errors=%s)", res.get("errors"))
        if self.settings.runner_enabled:
            from .services.keepalive import keepalive_loop
            self.fills_on_demand = True                  # B3: on-demand / idle fills sync runs with the loops
            self._tasks = [asyncio.create_task(self._timer_loop(), name="runner-timer"),
                           asyncio.create_task(self._watchdog_loop(), name="runner-watchdog"),
                           asyncio.create_task(keepalive_loop(self), name="runner-keepalive"),
                           asyncio.create_task(self._arb_loop(), name="runner-arb"),
                           asyncio.create_task(self._lease_loop(), name="runner-lease"),
                           asyncio.create_task(self._exit_watch_loop(), name="runner-exit-watch")]
            if getattr(self.settings, "shadow_enabled", False):
                # kept out of self._tasks: shutdown cancels it without waiting. It idles while the cloud setting
                # shadow_enabled is false, so the app can turn it on and off without a restart.
                self._shadow_task = asyncio.create_task(self._shadow_loop(), name="runner-shadow")
                if shadowsvc.variants_enabled():         # 2A-3 wave 2: off by default (env SHADOW_VARIANTS)
                    self._shadow_variant_task = asyncio.create_task(self._shadow_variant_loop(),
                                                                    name="runner-shadow-variants")
            self._spawn(self.run_source_backfill())     # read-only relabel of older fills; budgeted, never raises
        log.info("runner started: instance %s on %s, role %s", self.instance_id[:8], hostname(), self.role())

    def shutdown_window_s(self) -> float:
        """Render's SIGTERM-to-SIGKILL window (default RENDER_SHUTDOWN_WINDOW_S; the free plan cannot raise it)."""
        try:
            w = float(getattr(self.settings, "shutdown_delay_s", RENDER_SHUTDOWN_WINDOW_S))
        except (TypeError, ValueError):
            w = RENDER_SHUTDOWN_WINDOW_S
        return w if math.isfinite(w) and w > 0 else RENDER_SHUTDOWN_WINDOW_S

    def shutdown_budget_s(self) -> float:
        """The runner's whole graceful shutdown: the window minus uvicorn's request drain (it runs first) and a
        margin for process exit. 22 s with Render's default 30 s window."""
        return max(3.0, self.shutdown_window_s() - UVICORN_GRACEFUL_S - SHUTDOWN_MARGIN_S)

    def shutdown_order_wait_s(self) -> float:
        """How long shutdown waits for a running order step / arbitrage set: the pass budget, capped so the journal
        flush, the Stop check, the handover read and the lease release (SHUTDOWN_RESERVE_S) still fit the budget.
        12 s with the default window (22 s budget - 2 s fallback release - 8 s reserve). A step still running after
        that keeps the lease (it expires after the TTL), so no other instance trades beside it; the successor's
        takeover cancel covers a stopped bot."""
        return max(0.0, min(self.pass_budget_s,
                            self.shutdown_budget_s() - SHUTDOWN_STORE_TIMEOUT_S - SHUTDOWN_RESERVE_S))

    async def shutdown(self) -> None:
        """R2 graceful shutdown (SIGTERM -> lifespan), bounded by shutdown_budget_s() so it ends inside Render's
        default window: stop scheduling, let a running order step finish (up to shutdown_order_wait_s), flush the
        journal, then hand over and release the lease if still leader. Never raises. A pass that overran keeps the
        lease (it expires after the TTL), so no other instance trades beside it. Stop never waits on any of this."""
        self._shutting_down = True
        loop = asyncio.get_running_loop()
        hard_end = loop.time() + self.shutdown_budget_s()
        if self._shadow_task is not None:
            self._shadow_task.cancel()                 # shadow never delays shutdown: cancel, never await
        if self._shadow_variant_task is not None:
            self._shadow_variant_task.cancel()
        deadline = hard_end - SHUTDOWN_STORE_TIMEOUT_S   # room for the fallback release below
        try:
            await asyncio.wait_for(self._graceful_handover(deadline), timeout=max(0.05, deadline - loop.time()))
        except BaseException as e:  # noqa: BLE001   (incl. the budget timeout and cancellation)
            log.error("graceful shutdown incomplete: %s", type(e).__name__)
            left = hard_end - loop.time()
            if self.lease.role == LEADER and not self._strategy_running and not self.arb_running_scan and left > 0:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(self.lease.release(handover=None), min(SHUTDOWN_STORE_TIMEOUT_S, left))
        self._leader_ready = False
        for ex in (self._ct_executor, self._tel_executor, self._monitor_executor, self._arb_executor,
                   self._shadow_executor, self._exit_block_executor, self._exit_watch_executor):
            with contextlib.suppress(Exception):
                ex.shutdown(wait=False, cancel_futures=True)
        with contextlib.suppress(Exception):       # last, and without cancelling a queued Stop cancel
            self._stop_executor.shutdown(wait=False)
        with contextlib.suppress(Exception):
            self._stop_other_executor.shutdown(wait=False)
        for t in self._tasks + list(self._bg) + ([self._state_retry] if self._state_retry else []):
            t.cancel()
        if self._pnl_pair_task is not None:
            self._pnl_pair_task.cancel()               # a /status P&L refresh never delays shutdown
        if self._tasks:
            with contextlib.suppress(BaseException):
                await asyncio.wait(self._tasks, timeout=0.5)
        self._tasks = []

    def _shutdown_timeout(self, deadline: float, reserve: float = 0.0) -> float:
        """A store-call timeout that keeps `reserve` seconds before `deadline` free (at least 50 ms)."""
        left = deadline - reserve - asyncio.get_running_loop().time()
        return max(0.05, min(SHUTDOWN_STORE_TIMEOUT_S, left))

    async def _graceful_handover(self, deadline: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + self.shutdown_budget_s() - SHUTDOWN_STORE_TIMEOUT_S
        for t in self._tasks:                            # 1) no new passes, scans, renews or pings
            t.cancel()
        if self._tasks:
            with contextlib.suppress(BaseException):
                await asyncio.wait(self._tasks, timeout=1.0)
        self._tasks = []
        # 2) the order step / arb set finishes (never cut by us); the reserve after it stays free
        wait_until = min(loop.time() + self.shutdown_order_wait_s(), deadline - SHUTDOWN_RESERVE_S)
        while (self._strategy_running or self.arb_running_scan) and loop.time() < wait_until:
            await asyncio.sleep(0.05)
        overran = self._strategy_running or self.arb_running_scan
        maker_step, arb_set = self._strategy_running, self._arb_set_inflight   # L-2: what was still running
        tail = min(loop.time() + SHUTDOWN_TAIL_S, deadline - SHUTDOWN_RESERVE_S)   # 3) the pass's own writes
        while self._pass_lock.locked() and not overran and loop.time() < tail:
            await asyncio.sleep(0.05)
        with contextlib.suppress(BaseException):          # 4) persist what the journal tail has not sent yet
            await asyncio.wait_for(self._sync_journal(), self._shutdown_timeout(deadline, 3 * SHUTDOWN_STORE_TIMEOUT_S))
        await self._shutdown_stop_checks(deadline)
        if self.lease.role != LEADER:
            return
        if overran:
            await self._shutdown_overran(deadline, maker_step=maker_step, arb_set=arb_set)
            return
        handover = await self._make_handover(deadline) if self._leader_ready else None
        try:                                              # 5) hand over, inside what is left of the budget
            ok = await asyncio.wait_for(self.lease.release(handover=handover),
                                        max(0.05, deadline - loop.time()))
        except BaseException as e:  # noqa: BLE001
            log.error("lease release at shutdown did not finish: %s (it expires after the TTL)", type(e).__name__)
            return
        log.warning("lease released at shutdown (ok=%s, signed handover=%s)", ok, handover is not None)

    async def _shutdown_overran(self, deadline: float, *, maker_step: bool, arb_set: dict | None) -> None:
        """L-2: a step was still running when the shutdown wait ended. It is never cut by us (a worker thread
        cannot be stopped safely) and SIGKILL may end it part-way. Fail safe: the lease is kept (no second leader
        trades beside it), an URGENT alert goes out ("check positions" when an arbitrage set was being sent), and a
        marker is saved so the next leader trips the arbitrage legging kill switch (services/arbguard). Both use the
        two store-call slots that the skipped handover read and lease release leave free. Never raises."""
        what = ("an arbitrage set" if arb_set else "a maker order step" if maker_step
                else "an arbitrage scan (no set being sent)" if self.arb_running_scan else "a pass")
        msg = (f"{what} was still running {self.shutdown_order_wait_s():.0f} s into shutdown: the lease is NOT "
               f"released (it expires in {self.lease.ttl_s:.0f} s), so no other instance trades beside it.")
        if arb_set:
            ev = str(arb_set.get("event") or "?")[:80]
            msg += (f" Check positions on {ev}: the set may be part-filled with no containment. Arbitrage stays "
                    "off until you acknowledge it.")
        log.error(msg)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(self.alerter.send("Shutdown: pass overran", msg, priority="urgent"),
                                   self._shutdown_timeout(deadline))
        doc = arbguard.overrun_doc(self.instance_id, utcnow(), maker_step=maker_step, arb_set=arb_set)
        try:
            await asyncio.wait_for(self.store.save_cloud_settings({arbguard.CLOUD_OVERRUN: doc}, by="shutdown"),
                                   self._shutdown_timeout(deadline))
        except BaseException as e:  # noqa: BLE001
            log.error("shutdown overrun marker not saved: %s", type(e).__name__)

    async def _shutdown_stop_checks(self, deadline: float | None = None) -> None:
        """S-53 (a): a Stop written to the store by ANOTHER instance (the new standby got the request) while this
        one was shutting down mid-pass: the pass may have placed orders after that instance's cancel. Adopt it
        (no token is then written) and cancel resting mm- orders once more. S-59: a Stop of ours whose store write
        is still pending gets one last write before the lease goes; if that fails, alert. Never raises."""
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + 4 * SHUTDOWN_STORE_TIMEOUT_S + CANCEL_TIMEOUT_S
        if self._stop_pending:
            try:
                await asyncio.wait_for(self._write_stopped("stop-retry-at-shutdown"),
                                       self._shutdown_timeout(deadline, SHUTDOWN_STORE_TIMEOUT_S))
                self._stop_pending, self._stop_persisted = False, True
            except Exception as e:  # noqa: BLE001
                log.error("Stop not persisted before shutdown: %s", type(e).__name__)
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(self.alerter.send(
                        "Stop not persisted across deploy", "A Stop on the old instance never reached the store. "
                        "Press Stop again on the new instance.", priority="urgent"), self._shutdown_timeout(deadline))
        if self.desired != "running":
            return                                       # a local Stop already cancelled (and S-4 re-cancelled)
        try:
            st = await asyncio.wait_for(self.store.get_state(),
                                        self._shutdown_timeout(deadline, 2 * SHUTDOWN_STORE_TIMEOUT_S))
        except Exception as e:  # noqa: BLE001
            log.warning("shutdown state check failed: %s", type(e).__name__)
            return
        if not st or st.get("desired") != "stopped":
            return
        log.warning("shutdown: the store says stopped (by %s): cancelling resting mm- orders",
                    str(st.get("updated_by") or "?")[:64])
        self.desired = "stopped"                         # also means no handover token below
        self.arb_desired, self.arb_mode = "stopped", "demo"
        # bounded by what is left before the lease release; orders a cut-short cancel leaves resting are cancelled
        # by the successor (it takes over a stopped bot from another process: S-53 (b) takeover cancel)
        await self._best_effort_cancel(self.mode, "shutdown after a remote Stop",
                                       timeout=min(CANCEL_TIMEOUT_S,
                                                   max(0.05, deadline - SHUTDOWN_STORE_TIMEOUT_S - loop.time())))

    async def _make_handover(self, deadline: float | None = None) -> dict | None:
        """A2: a signed token only for a planned shutdown while the maker runs LIVE with no Stop pending. Never
        logged. None (the new leader drops to demo) in every other case."""
        try:
            key = hosvc.key_bytes(self.settings)
            if key is None or self.mode != "live" or self.desired != "running":
                return None
            if self.kill_switch() or self._stop_pending or self._stopping:
                return None
            gen = self._stop_gen
            to = (SHUTDOWN_STORE_TIMEOUT_S if deadline is None
                  else self._shutdown_timeout(deadline, SHUTDOWN_STORE_TIMEOUT_S))
            st = await asyncio.wait_for(self.store.get_state(), to)
            if not st or st.get("desired") != "running" or st.get("mode") != "live":
                return None
            fp = hosvc.state_fingerprint(st)
            if fp is None:
                return None
            token = hosvc.make_token(key, from_instance=self.instance_id, mode="live", desired="running",
                                     config_hash=hosvc.config_hash(botfiles.public_config(self.config)),
                                     stop_seq=fp, now=utcnow())
            if gen != self._stop_gen or self._stopping or self.desired != "running":
                return None                              # a Stop landed meanwhile: Stop wins
            return token
        except Exception as e:  # noqa: BLE001
            log.error("handover token not written: %s", type(e).__name__)
            return None

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return t

    async def rehydrate(self) -> None:
        """State, config, journal and cloud settings from the store. On failure: stay stopped and alert."""
        self._leader_ready = False          # fence shut until the leadership rules run again on the fresh state
        gen0, persisted0 = self._stop_gen, self._stop_persisted
        try:
            await self.store.ensure_indexes()
            st = await self.store.get_state()
            st = st or dict(schemas.DEFAULT_STATE)
            self.desired = st.get("desired", "stopped")
            self.mode = st.get("mode", "demo")
            self.arb_desired = st.get("arb_desired", "stopped")
            self.arb_mode = st.get("arb_mode", "demo")
            self.store_ok = True
        except Exception as e:  # noqa: BLE001
            self.desired, self.store_ok = "stopped", False
            self.arb_desired, self.arb_mode = "stopped", "demo"
            self.last_error = f"store unreachable at startup: {type(e).__name__}"
            log.error(self.last_error)
            await self.alerter.send("Bot stopped: store unreachable", self.last_error, priority="high")
            self.config = self._safe_local_config()
            return
        # S-3 fail-safe: the kill switch file is written by Stop before the store. If it is still present while
        # the store says running, a Stop never reached the store (e.g. Atlas was down, then a restart): stay
        # stopped and keep retrying the store write. Start removes the file only after the store says running.
        # Remaining window: on a host whose disk is ephemeral (the file is lost on restart) AND Atlas was down at
        # Stop AND the process restarted before the background retry succeeded, rehydrate still reads running.
        # The Stop alert (ntfy) and the returned `errors` are the owner's signal in that case.
        if self.desired == "running" and self.kill_switch():
            log.warning("store says running but the kill switch is present: staying stopped")
            self.desired = "stopped"
            self._stop_pending = True
            self._ensure_stop_retry("rehydrate")
        # S-21 (owner decision): LIVE is never restored from the store, and the arb kill-switch rule: both are applied
        # (and persisted) only when this instance becomes LEADER (_become_leader), because a standby must not write
        # the state the running leader trades on. Until then a standby mirrors the store and never trades.
        self._state_seen_utc = _state_stamp(st)
        await self._check_schema()                   # R4: newer stored schema -> standby (alerted)
        config_ok = await self._load_config()
        try:
            await journalsync.replay_local(self.journal_path, self.store)   # rows written locally but never synced (idempotent)
            rows = await self.store.list_journal(since=utcnow() - timedelta(days=JOURNAL_REHYDRATE_DAYS),
                                                 limit=200000)
            if rows:
                rows = list(reversed(rows))
                botfiles.write_journal_rows(self.journal_path, rows, schemas.JOURNAL_FIELDS)
                self._index_journal(rows)            # maker order ids for fill attribution (no extra read)
        except Exception as e:  # noqa: BLE001
            log.error("journal rehydrate failed: %s", e)
        self._tail = botfiles.JournalTail(self.journal_path)
        self._tail.skip_to_end()
        await self.load_cloud()
        self._apply_arming(self.cloud.get(armsvc.CLOUD_KEY))
        self._restore_arb_kill(self.cloud)          # a legging kill survives the ephemeral disk
        st_alerts = self.cloud.get("alerts_state")
        if isinstance(st_alerts, dict) and isinstance(st_alerts.get("daily_sent"), str):
            self._daily_sent = st_alerts["daily_sent"][:10]
        if isinstance(st_alerts, dict) and isinstance(st_alerts.get("recon_day"), str):
            self._recon_day = st_alerts["recon_day"][:10]
        try:
            hb = await self.store.last_heartbeat()
            if hb and hb.get("ts"):
                self.last_run_utc = hb["ts"]
            ms = await self.store.last_monitor_summary()
            if ms and ms.get("ts"):
                self.last_monitor_utc = ms["ts"]
        except Exception:  # noqa: BLE001
            pass
        # S-27: the two cache refreshes run in the background, so the API and Stop come up without waiting on them
        self._spawn(self._refresh_caches())
        # R1: every instance starts as standby; try for the lease now (and every LEASE_RENEW_S in the lease loop)
        await self._lease_tick(rehydrate_state=st, config_ok=config_ok, stop_gen=gen0, stop_persisted=persisted0)
        if self.role() != "leader":
            log.warning("standby: not trading (lease held elsewhere, store unconfirmed or schema newer)")

    async def _refresh_caches(self) -> None:
        """S-27: fill-quality and queue-stats aggregates after startup (each bounded, never raises)."""
        with contextlib.suppress(Exception):
            await self.refresh_fill_quality()
        with contextlib.suppress(Exception):
            await self.refresh_queue_stats()

    async def _load_config(self) -> bool:
        """Config from the store (seeded from the file if empty), validated (S-12) and written to the bot file.
        False only when the stored config failed validation (the bot then stays stopped)."""
        ok = True
        try:
            cfg = await self.store.get_config()
            if cfg is None:
                cfg = self._safe_local_config()
                await self.store.save_config(cfg, before=None, by="seed")
            else:
                try:
                    # S-12: store contents are not trusted; same checks as PUT /api/config + API ceilings
                    cfg = botfiles.validate_stored(cfg, self.settings)
                except ValueError as ve:
                    msgs = ve.args[0] if ve.args and isinstance(ve.args[0], list) else [str(ve)]
                    await self._invalid_config_stop("stored config failed validation", msgs)
                    cfg = self._safe_local_config()
                    ok = False
                else:
                    botfiles.write_config_file(self.config_path, cfg)
            self.config = botfiles.public_config(cfg)
        except Exception as e:  # noqa: BLE001
            log.error("config rehydrate failed: %s", type(e).__name__)
            self.config = self._safe_local_config()
        return ok

    async def _alert_resumed_state(self, st: dict, *, kept_live: bool = False) -> None:
        """S-21: anything that resumes trading or live from the store (no 2FA at restart) is announced loudly."""
        parts = []
        if kept_live and self.desired == "running":
            msg = ("LIVE kept across a planned deploy: the signed handover from the previous instance was valid "
                   "(same config, no Stop since, under 5 minutes old). Stop works as always.")
            log.warning(msg)
            with contextlib.suppress(Exception):
                await self.alerter.send("LIVE continued after deploy", msg, priority="urgent")
            return
        if self.desired == "running":
            parts.append(f"maker running ({self.mode})")
        if self.arb_desired == "running":
            parts.append("arbitrage on (log-only)")
        downgraded = list(getattr(self, "_live_downgraded", []) or [])
        if not parts and not downgraded:
            return
        by = str((st or {}).get("updated_by") or "unknown")[:64]
        msg = f"Restored from the store after a restart: {', '.join(parts) or 'nothing running'}. "               f"Last state change by: {by}."
        if downgraded:
            msg += (f" LIVE was NOT restored for {' and '.join(downgraded)}: now DEMO. Re-arm LIVE from the phone "
                    "(2FA + type LIVE) if you want real money again.")
        log.warning(msg)
        with contextlib.suppress(Exception):
            await self.alerter.send("LIVE not restored: re-arm from the phone" if downgraded
                                    else "Trading resumed after restart", msg, priority="urgent")

    def _safe_local_config(self) -> dict:
        """maker_config.json if it passes validate_stored, else DEFAULTS (always valid)."""
        try:
            return botfiles.validate_stored(botfiles.read_config_file(self.config_path), self.settings)
        except ValueError:
            log.error("local maker_config.json failed validation: using DEFAULTS")
            cfg = botfiles.public_config(self.ms.DEFAULTS)
            with contextlib.suppress(Exception):
                botfiles.write_config_file(self.config_path, cfg)
            return cfg

    async def _invalid_config_stop(self, what: str, msgs: list[str]) -> None:
        """S-12: never trade on a config that fails validation; stay stopped (maker and arb) and alert."""
        self.desired = "stopped"
        self.arb_desired = "stopped"
        self.last_error = f"{what}: {'; '.join(msgs)[:300]}"
        log.error(self.last_error)
        await self.alerter.send("Bot stopped: invalid config", self.last_error, priority="high")

    async def load_cloud(self) -> dict:
        merged = dict(schemas.DEFAULT_CLOUD_SETTINGS)
        ok = True
        try:
            merged.update(await self.store.get_cloud_settings() or {})
        except Exception as e:  # noqa: BLE001
            ok = False
            log.warning("cloud settings load failed: %s", type(e).__name__)
        self.cloud = merged
        self._breaker_apply_cloud(merged if ok else None)
        return merged

    # ---- scheduling
    def _skip_reason(self) -> str | None:
        if not self.settings.runner_enabled:
            return "runner_disabled"             # S-10: RUNNER_ENABLED=false is a hard stop for every entry point
        if self.desired != "running":
            return "stopped"
        if self._stop_pending:
            return "stop_pending"
        if self.kill_switch():
            return "kill_switch"
        if self.running_pass or self._pass_lock.locked():
            return "pass_running"
        if self.mode == "live" and not self.live_allowed():
            return "live_not_allowed"
        if self.mode == "live" and not self.armed("maker"):
            return "not_armed"                   # item 10: LIVE needs the maker armed (demo is unaffected)
        if self._shutting_down:
            return "shutting_down"
        if not self._fence_ok(min_remaining_s=self.pass_budget_s + FENCE_MARGIN_S):
            return "standby"                     # R1: only the lease holder trades
        return None

    async def tick(self, reason: str = "tick") -> dict:
        """Starts a pass in the background if one is due; returns immediately."""
        why = self._skip_reason()
        if why:
            return {"ran": False, "reason": why}
        due = self.next_due_utc()
        if due and utcnow() < due:
            return {"ran": False, "reason": "not_due"}
        self.running_pass = True           # claim immediately so concurrent ticks skip
        self._spawn(self._pass(reason))
        return {"ran": True, "reason": f"started ({reason})"}

    async def run_once(self, by: str) -> dict:
        why = self._skip_reason()
        if why:
            return {"ran": False, "reason": why}
        last = self.last_pass_started_utc
        if last is not None and utcnow() - last < RUN_ONCE_MIN_GAP:
            return {"ran": False, "reason": "too_soon"}                 # S-22 (route -> 409 too_soon)
        self.running_pass = True
        self._spawn(self._pass(f"run-once by {by}"))
        return {"ran": True, "reason": "started"}

    async def _timer_loop(self) -> None:
        while True:
            try:
                await self.tick("timer")
            except Exception as e:  # noqa: BLE001
                log.error("timer tick failed: %s", e)
            if self.desired != "running":
                self.request_fills_sync("idle")       # B3: manual trades still sync while the bot is stopped
            await asyncio.sleep(TIMER_SECONDS)

    async def _watchdog_loop(self) -> None:
        while True:
            await asyncio.sleep(TIMER_SECONDS)
            try:
                await self.check_silence()
            except Exception as e:  # noqa: BLE001
                log.error("watchdog failed: %s", e)
            try:
                await self.check_alert_schedules()
            except Exception as e:  # noqa: BLE001
                log.error("alert schedules failed: %s", type(e).__name__)

    async def check_silence(self) -> None:
        if self.desired != "running":
            self._silent_alerted = False
            self._silence_ref = None
            return
        limit = int(self.cloud.get("silent_alert_minutes") or 30)
        # A fresh Start (or restart) must get the full window before the first pass, so measure from the later of
        # the last pass and the moment the watchdog first saw the bot running.
        if self._silence_ref is None:
            self._silence_ref = utcnow()
        last = max(filter(None, (self.last_run_utc, self._silence_ref)))
        if utcnow() - last > timedelta(minutes=limit):
            if not self._silent_alerted:
                self._silent_alerted = True
                await self.alerter.send("No heartbeat", f"No trading pass for over {limit} min", priority="high")
        else:
            self._silent_alerted = False

    # ---- a pass
    def _run_strategy_sync(self, mode: str) -> tuple[int, str]:
        buf = io.StringIO()
        ms = self.ms
        deadline = getattr(_ORDER_STEP, "deadline", None)   # set by _run_order_step in this same thread
        with kalshi_env(mode), contextlib.redirect_stdout(buf):
            # R1 fence, re-checked in the worker thread right before the strategy can send anything (the env lock
            # above may have been waited on): the lease must outlive the whole pass budget
            if not self._fence_ok(min_remaining_s=self.pass_budget_s):
                raise FenceBlocked("lease not confirmed before the order step")
            # whole-pass time limit: a thread-local deadline in THIS worker thread only (Stop's pool, the arb and
            # telemetry threads never see it). A strategy without set_pass_deadline (the stand-in, an older overlay)
            # runs exactly as before.
            set_dl, clear_dl = _pass_deadline_hooks(ms) if deadline is not None else (None, None)
            if set_dl is not None:
                set_dl(deadline)
            # owner-exit rebuy block: the set goes to the strategy in THIS thread only (thread-local there). With an
            # empty set set_blocked_markets is not called (clear always is); without the hook (older overlay) the pass runs as before and
            # the runner alerts. A failing hook never stops the pass (it is reported the same way).
            blocked = self._pass_blocked
            set_b, clear_b = _block_hooks(ms)
            if blocked and set_b is not None:
                try:
                    set_b(sorted(blocked))
                    self._pass_block_applied = True
                except Exception as e:  # noqa: BLE001
                    self._pass_block_error = f"hook failed ({type(e).__name__})"
                    log.error("rebuy block hook failed: %s", type(e).__name__)
            try:
                rc = ms.main()
            finally:
                if clear_dl is not None:
                    try:
                        clear_dl()                         # the pool thread is reused: never leak the deadline
                    except Exception as e:  # noqa: BLE001
                        log.error("pass deadline clear failed: %s", type(e).__name__)
                if clear_b is not None:
                    try:
                        clear_b()                          # same: never leak the blocked set into a later pass
                    except Exception as e:  # noqa: BLE001
                        log.error("rebuy block clear failed: %s", type(e).__name__)
        return rc, buf.getvalue()

    def _run_order_step(self, mode: str) -> tuple[int, str]:
        """The order step in its worker thread, with the R1 fence checked first. The pass deadline is the step's
        start + pass_budget_s (the budget the lease fence assumes)."""
        deadline = time.monotonic() + self.pass_budget_s
        if not self._fence_ok(min_remaining_s=self.pass_budget_s):
            raise FenceBlocked("lease not confirmed before the order step")
        if mode == "live" and not self.armed("maker"):
            raise NotArmed("maker not armed for live")     # item 10: a disarm that landed during the pass setup
        _ORDER_STEP.deadline = deadline
        try:
            return self._run_strategy_sync(mode)
        finally:
            _ORDER_STEP.deadline = None

    async def _pre_order_fence(self) -> bool:
        """Before a pass: renew the lease (fresh TTL for the whole pass), adopt a Stop persisted by another
        instance, then check the fence with the pass budget to spare. False = send nothing."""
        if not self._leader_ready:
            return False
        if not await self.lease.renew():           # fail safe: an unconfirmed lease (store error too) = no orders
            return False
        if self._leader_ready:
            await self._sync_state_from_store()
            await self._sync_arming_from_store()
        return self._fence_ok(min_remaining_s=self.pass_budget_s + FENCE_MARGIN_S)

    async def _pass(self, reason: str) -> None:
        try:
            await self._pass_body(reason)
        finally:
            self._pass_seq += 1
            if any(self._exit_watch_pending.values()) and not self._shutting_down:
                # a market blocked while this pass ran: clear its resting bids now that the pass is over (in the
                # background; the pass and shutdown never wait for it)
                with contextlib.suppress(Exception):
                    self._spawn(self.exit_watch_tick(why="after_pass"))

    async def _pass_body(self, reason: str) -> None:
        async with self._pass_lock:
            self.running_pass = True
            started = utcnow()
            self.last_pass_started_utc = started
            ok, err = True, None
            strategy_ran = False
            timed_out = False
            mode = self.mode
            try:
                kid, pk = mode_keys(mode)
                if not (kid and pk):
                    raise RuntimeError(f"no Kalshi {mode} keys in the environment")
                if mode == "live" and not self.live_allowed():
                    raise RuntimeError("live not allowed by env")
                if not self.settings.runner_enabled:
                    raise RuntimeError("runner disabled (RUNNER_ENABLED=false)")
                if self.kill_switch() or self.desired != "running" or self._stop_pending:
                    raise RuntimeError("stopped before pass")
                if self.breaker_tripped():
                    raise RuntimeError("circuit breaker tripped")    # L1 belt and braces (the trip ran Stop)
                # owner-exit rebuy block: bounded refresh (never raises; a failure keeps the last known set). Before
                # the fence below, so the lease is renewed with the whole pass budget still ahead.
                blocked = self._exit_blocked.get(_env_name(mode), frozenset())
                if self._leader_ready and not self._shutting_down:
                    blocked = await self.refresh_exit_block(mode)
                if self._shutting_down or not await self._pre_order_fence():
                    raise FenceBlocked("lease not confirmed")
                if self.kill_switch() or self.desired != "running" or self._stop_pending:
                    raise RuntimeError("stopped before pass")      # a persisted Stop adopted just above
                if mode == "live" and not self.armed("maker"):
                    raise NotArmed("maker not armed for live")      # item 10 (a disarm adopted just above too)
                strategy_ran = True
                self._strategy_running = True
                self._pass_blocked, self._pass_block_applied, self._pass_block_error = blocked, False, None
                if blocked and _block_hooks(self.ms)[0] is None:
                    self._pass_block_error = "the installed strategy has no rebuy-block hook"
                t0 = time.monotonic()
                try:
                    rc, out = await asyncio.to_thread(self._run_order_step, mode)
                except Exception as e:  # noqa: BLE001
                    if _is_pass_timeout(None, exc=e):          # the client's deadline error escaped main()
                        raise PassTimeout(f"order step stopped at the {self.pass_budget_s:.0f} s pass time limit "
                                          f"after {time.monotonic() - t0:.1f} s") from e
                    raise
                finally:
                    self._strategy_running = False
                    self._pass_blocked = frozenset()
                    await self._exit_block_after_step(mode, blocked)    # inactive-hook alert; never raises
                took = time.monotonic() - t0
                if took > self.pass_budget_s:
                    log.warning("order step took %.1f s (budget %.0f s)", took, self.pass_budget_s)
                self.logs.add(out)
                await self._handle_write_report(out, mode)     # grouped order-error alerts; the pass stays ok
                if rc and _is_pass_timeout(self.ms, rc):
                    raise PassTimeout(f"order step stopped at the {self.pass_budget_s:.0f} s pass time limit "
                                      f"after {took:.1f} s")
                if rc:
                    raise RuntimeError(f"maker_strategy exited {rc}")
            except FenceBlocked as e:
                strategy_ran = False
                await self._journal_fence_blocked(str(e))
                self.running_pass = False
                return                                   # standby: no heartbeat, no pass error alert
            except NotArmed as e:
                log.warning("pass skipped: %s", e)
                self.running_pass = False
                return                                   # item 10: nothing sent; not an error
            except PassTimeout as e:
                ok, err, timed_out = False, f"pass_timeout: {e}", True
                log.error("pass failed: %s", err)
            except Exception as e:  # noqa: BLE001
                ok, err = False, f"{type(e).__name__}: {e}"
                log.error("pass failed: %s", err)
            if strategy_ran:                             # whole-pass time limit: consecutive timed-out passes
                self.pass_timeouts_in_row = self.pass_timeouts_in_row + 1 if timed_out else 0
            if strategy_ran and (self.desired != "running" or self.kill_switch()
                                 or (mode == "live" and not self.armed("maker"))):
                # S-4: a Stop (or item 10: a maker disarm) landed during the pass; an order POST in flight at that
                # time may have rested after its cancel. Cancel resting mm- orders once more.
                try:
                    n = await asyncio.wait_for(self._cancel_in_stop_pool(mode), timeout=CANCEL_TIMEOUT_S)
                    log.warning("post-pass cancel after Stop: cancelled=%s", n)
                except Exception as e:  # noqa: BLE001
                    log.error("post-pass cancel failed: %s", type(e).__name__)
            elif strategy_ran and not ok and self._pass_block_applied:
                # owner-exit rebuy block: the pass failed or stopped at its time limit, maybe before it reached a
                # blocked market. Cancel the bot's resting mm- bids on the blocked markets only (bounded, own pool).
                await self._cancel_blocked_bids(mode, self._exit_blocked.get(_env_name(mode), frozenset()))
            self.last_run_utc = utcnow()
            self.last_error = err
            self._pass_equity = None
            await self._sync_journal(mode)
            if strategy_ran:
                await self.sync_fills(mode)
            try:
                await self.store.add_heartbeat({"ts": self.last_run_utc, "ok": ok, "error": err, "mode": mode,
                                                "reason": reason,
                                                "duration_s": round((self.last_run_utc - started).total_seconds(), 1)})
            except Exception as e:  # noqa: BLE001
                log.error("heartbeat write failed: %s", type(e).__name__)
            if not ok and timed_out and self.pass_timeouts_in_row < PASS_TIMEOUT_ALERT_AFTER:
                log.warning("pass timed out (%d in a row); no alert below %d", self.pass_timeouts_in_row,
                            PASS_TIMEOUT_ALERT_AFTER)        # a lone timeout: the next timer pass carries on
            elif not ok:
                if timed_out:
                    err_alert = f"{err} ({self.pass_timeouts_in_row} passes in a row)"
                else:
                    err_alert = err or "unknown"
                await self.alerter.send("Trading pass error", err_alert, priority="high")
            self.running_pass = False
            pass_equity, self._pass_equity = self._pass_equity, None
        if strategy_ran:
            # L1: the loss/drawdown breaker on this pass's account equity (outside the pass lock; Stop never waits)
            await self._breaker_after_pass(mode, pass_equity)
        await self._flush_alert_groups()        # item 18: once per pass, a quiet tail of held repeats
        if strategy_ran and ok:
            self._start_recon(mode)             # item 14: once a day, in the background, telemetry pool only
        if strategy_ran:
            self._start_fill_quality()          # S-24: outside the pass lock, own time budget, never blocks Stop
            self._start_queue_position(mode)    # same pattern: read-only, budgeted, Stop never waits on it
            self._start_close_time(mode)        # same pattern; runs after the queue evaluation above
            self._fire_post_pass_hook()         # read-only analytics warm-up; wrapped, never blocks or raises
        if ok and (self.last_monitor_utc is None or utcnow() - self.last_monitor_utc > MONITOR_EVERY):
            await self.run_monitor("weekly")

    def _fire_post_pass_hook(self) -> None:
        """Call the optional post-pass hook (it only schedules a background task). Any failure is logged, never raised
        into the trading loop."""
        hook = self.post_pass_hook
        if hook is None:
            return
        try:
            hook()
        except Exception as e:  # noqa: BLE001
            log.warning("post-pass hook failed: %s", type(e).__name__)

    # ---- owner-exit rebuy block (docs/API.md "Early exits"; EXIT_BLOCK_* above)
    def exit_blocked(self, mode: str | None = None) -> list[str]:
        """The tickers the bot will not rebuy in `mode` (default: the current mode), sorted, at most
        EXIT_BLOCK_STATUS_MAX. Memory only."""
        return sorted(self._exit_blocked.get(_env_name(mode or self.mode), frozenset()))[:EXIT_BLOCK_STATUS_MAX]

    async def refresh_exit_block(self, mode: str, *, why: str = "pass") -> frozenset:
        """Recompute the blocked set of `mode`'s env and return it. Bounded by EXIT_BLOCK_BUDGET_S; never raises. A
        refresh already running is not waited for (the last known set is returned); any failure keeps the last known
        set (logged, type names only)."""
        env = _env_name(mode)
        known = self._exit_blocked.get(env, frozenset())
        if self._exit_block_lock.locked():
            if env in self._exit_block_loaded:
                return known
            # the stored set is not loaded yet in this leadership: wait (bounded) for the running refresh, which
            # loads it, rather than trade on a set that may be short. Polled: no lock waiter can leak on a timeout.
            loop = asyncio.get_running_loop()
            end = loop.time() + EXIT_BLOCK_BUDGET_S
            while self._exit_block_lock.locked() and loop.time() < end:
                await asyncio.sleep(0.02)
            if self._exit_block_lock.locked() or env in self._exit_block_loaded:
                # W3-2: the refresh we waited for loaded and computed it: use its result (no second refresh)
                return self._exit_blocked.get(env, frozenset())
            known = self._exit_blocked.get(env, frozenset())
        self._exit_block_tried[env] = time.monotonic()
        try:
            async with self._exit_block_lock:
                known = self._exit_blocked.get(env, frozenset())
                return await asyncio.wait_for(self._refresh_exit_block_locked(mode, env, known, why),
                                              timeout=EXIT_BLOCK_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout)
            self.exit_block_state[env] = {"utc": iso(utcnow()), "n": len(known), "error": type(e).__name__}
            log.warning("rebuy block refresh failed (%s): %s; keeping the last known set (%d)", env,
                        type(e).__name__, len(known))
            self._exit_block_uncertain(env)
            return known

    async def _refresh_exit_block_locked(self, mode: str, env: str, known: frozenset, why: str) -> frozenset:
        loop = asyncio.get_running_loop()
        end = loop.time() + EXIT_BLOCK_BUDGET_S
        problems: list[str] = []
        # 0) the persisted set (once per leadership; a failed load is retried by the next refresh)
        loaded_now = False
        if env not in self._exit_block_loaded:
            stored = await self._load_exit_blocks(env)
            if stored is not None:
                loaded_now = True
                known = frozenset(known | stored)
                self._exit_blocked[env] = known
            else:
                problems.append("stored set unreadable")
        # 1) fresh read: the normal fills sync (single-flight, telemetry pool, labels owner fills). Waited for only
        # EXIT_BLOCK_SYNC_WAIT_S; a slower one carries on in the background and the stored fills are used now.
        if self.fills_on_demand and self.role() == "leader" and not self._shutting_down:
            if self.fills_sync_busy():
                problems.append("fresh read in flight")
            else:
                task = self._spawn(self.sync_fills(mode, force=True, trigger=f"exit_block:{why}"))
                done, _ = await asyncio.wait({task}, timeout=EXIT_BLOCK_SYNC_WAIT_S)
                if not done:
                    problems.append("fresh read slow")
                elif task.cancelled() or not (task.result() or {}).get("synced"):
                    problems.append("fresh read failed")
        gen = self._pnl_gen
        mark = self._exit_block_mark.get(env)
        if not problems and not loaded_now and mark is not None and mark[0] == gen:
            return known                       # nothing written since the last clean computation: same inputs
        if (why == "watch" and not loaded_now and mark is not None and env in self._exit_block_loaded
                and env not in self._exit_block_dirty):
            # W3-1: the sale watcher re-reads the stored fills only when some sync (its own, a pass's, an on-demand
            # one, even one that finished after an earlier tick gave up on it) stored a new owner fill or a
            # settlement of a blocked market since the last clean computation. A failed sync is retried next tick.
            if problems:
                self.exit_block_state[env] = {**self.exit_block_state.get(env, {}), "utc": iso(utcnow()),
                                              "error": "; ".join(problems)}
            return known                       # nothing written since the last clean computation: same inputs
        # 2) the stored fills and settlements (bounded, projected). Anything a sync stores from here on marks the
        # env dirty again, so the watcher's next tick sees it.
        self._exit_block_dirty.discard(env)
        now = utcnow()
        since = now - timedelta(days=EXIT_BLOCK_DAYS)
        fills = settlements = None
        try:
            fills = await asyncio.wait_for(self.store.list_fills(since=since, limit=EXIT_BLOCK_FILLS_MAX,
                                                                 fields=pnlsvc.PAIR_FILL_FIELDS),
                                           timeout=max(0.05, end - loop.time()))
            if len(fills) >= EXIT_BLOCK_FILLS_MAX:
                problems.append("fills read truncated")
        except Exception as e:  # noqa: BLE001
            fills = None
            problems.append(f"fills read {type(e).__name__}")
        try:
            settlements = await asyncio.wait_for(
                self.store.list_settlements(since=since, limit=EXIT_BLOCK_SETTLEMENTS_MAX,
                                            fields=("ticker", "market_result", "result", "ts", "settled_time")),
                timeout=max(0.05, end - loop.time()))
        except Exception as e:  # noqa: BLE001
            settlements = None                 # fewer unblocks, never fewer blocks
            problems.append(f"settlements read {type(e).__name__}")
        computed: set[str] = set()
        settled: set[str] = set()
        if fills is not None or settlements is not None:
            cf = self._exit_block_executor.submit(cy.cooperative, exit_block_compute, fills or [], settlements or [],
                                                  env)
            computed, settled = await asyncio.wait_for(asyncio.wrap_future(cf), timeout=max(0.05, end - loop.time()))
        # 3) the union of the known (persisted and earlier) and the computed set; only a settlement unblocks.
        new = frozenset(t for t in set(computed) | set(known) if t not in settled)
        if len(new) > EXIT_BLOCK_MAX:              # bounded: the markets the fills still show are kept first
            keep = sorted(new & set(computed))[:EXIT_BLOCK_MAX]
            keep += sorted(new - set(keep))[:EXIT_BLOCK_MAX - len(keep)]
            log.warning("rebuy block (%s): %d blocked markets, keeping %d", env, len(new), EXIT_BLOCK_MAX)
            new = frozenset(keep)
        added = sorted(new - known)
        self._exit_blocked[env] = new
        self._exit_block_persist(env)
        if added and why != "pass":
            # found outside a pass (watcher, arbitrage, leadership): the sale watcher clears the bot's resting bids
            # there. A pass running now holds the old set and may still bid: final only after that pass ended.
            busy = self.running_pass or self._pass_lock.locked()
            pending = self._exit_watch_pending.setdefault(env, {})
            for t in added:
                pending.setdefault(t, self._pass_seq + (1 if busy else 0))
        self.exit_block_state[env] = {"utc": iso(now), "n": len(new), "error": "; ".join(problems) or None}
        if problems:
            self._exit_block_mark.pop(env, None)
            self._exit_block_dirty.add(env)            # retried by the next refresh, the watcher's included
            log.warning("rebuy block (%s): %s; using the stored fills and the last known set (%d blocked)", env,
                        "; ".join(problems), len(new))
            if fills is None or len(fills) >= EXIT_BLOCK_FILLS_MAX or env not in self._exit_block_loaded:
                self._exit_block_uncertain(env)            # the stored fills are missing or cut: the set may be short
        else:
            self._exit_block_mark[env] = (gen, time.monotonic())
            self._exit_block_clean.add(env)
        if added:
            log.warning("rebuy block (%s): %d new market(s) blocked after an owner sale", env, len(added))
            self._spawn(self._alert_exit_blocked(env, added))
        return new

    async def _load_exit_blocks(self, env: str) -> frozenset | None:
        """The persisted set of `env` (bounded read), or None when it could not be read (retried by the next
        refresh). Marks the env loaded on success. Never raises."""
        try:
            got = await asyncio.wait_for(self.store.get_exit_blocks(env), timeout=EXIT_BLOCK_STORE_TIMEOUT_S)
            stored = frozenset(schemas.exit_block_tickers(got))
        except Exception as e:  # noqa: BLE001
            log.warning("rebuy block (%s): stored set not read: %s", env, type(e).__name__)
            return None
        self._exit_block_saved[env] = stored
        self._exit_block_loaded.add(env)
        return stored

    def _exit_block_persist(self, env: str) -> None:
        """Start a background save of `env`'s set when it differs from the stored one. Only after the stored set was
        read in this leadership (never overwrite what could not be read), only as leader, one save per env at a
        time. Never raises; never awaited by a pass or Stop."""
        try:
            if (env in self._exit_block_saving or env not in self._exit_block_loaded or not self._leader_ready
                    or self._exit_blocked.get(env, frozenset()) == self._exit_block_saved.get(env)):
                return
            self._exit_block_saving.add(env)
            self._spawn(self._save_exit_blocks(env))
        except Exception as e:  # noqa: BLE001
            self._exit_block_saving.discard(env)
            log.error("rebuy block save not started: %s", type(e).__name__)

    async def _save_exit_blocks(self, env: str) -> bool:
        """Write `env`'s set (bounded). A failure is logged and retried by the next refresh or watcher tick."""
        try:
            cur = self._exit_blocked.get(env, frozenset())
            if not (self._leader_ready and self.role() == "leader" and self._fence_ok()):
                return False                       # a standby or a lost lease never writes
            await asyncio.wait_for(self.store.save_exit_blocks(env, sorted(cur)), timeout=EXIT_BLOCK_STORE_TIMEOUT_S)
            self._exit_block_saved[env] = cur
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("rebuy block (%s): set not saved yet: %s (retried)", env, type(e).__name__)
            return False
        finally:
            self._exit_block_saving.discard(env)

    def _exit_block_uncertain(self, env: str) -> None:
        """EE-3: no clean block computation yet in this process (after a start, restart or takeover) and this one
        could not read the stored fills: the blocked set may be empty and wrong. One alert per env until a clean
        computation exists (then never again). Placements are NOT held. Never raises."""
        try:
            if env in self._exit_block_clean or env in self._exit_block_warned:
                return
            self._exit_block_warned.add(env)
            where = " (demo)" if env == "demo" else ""
            self._spawn(self._send_throttled(
                "Rebuy block may be incomplete",
                f"The bot could not read its stored fills to find markets you sold{where}, so it may bid again in a "
                "market you sold out of until the next good read. Trading continues; Stop works as always.",
                priority="default", key=f"exit-block-uncertain@{env}"))
        except Exception as e:  # noqa: BLE001
            log.error("rebuy block warning failed: %s", type(e).__name__)

    async def _alert_exit_blocked(self, env: str, added: list[str]) -> None:
        """One notification for markets blocked for the first time (this process). Never raises."""
        try:
            names = ", ".join(added[:5]) + (f" and {len(added) - 5} more" if len(added) > 5 else "")
            where = " (demo)" if env == "demo" else ""
            await self._send_throttled(
                "Not rebuying a market you sold",
                f"You sold contracts the bot bought in {names}{where}. The bot places no new bids there and cancels "
                "its resting bids there until the market settles. A bid that was resting when you sold can still "
                "fill before the next pass.", priority="default", key=f"exit-block@{env}:{added[0]}")
        except Exception as e:  # noqa: BLE001
            log.error("rebuy block alert failed: %s", type(e).__name__)

    async def _exit_block_after_step(self, mode: str, blocked: frozenset) -> None:
        """After the order step: one alert while a non-empty block could not be applied (older overlay without the
        hook, or the hook failed); reset once it applies again. Never raises."""
        try:
            err = self._pass_block_error
            if blocked and err:
                log.error("rebuy block NOT active this pass (%d market(s)): %s", len(blocked), err)
                if not self._block_inactive_alerted:
                    self._block_inactive_alerted = True
                    await self._send_throttled(
                        "Rebuy block not active",
                        f"{len(blocked)} market(s) you sold should not be rebought ({_env_name(mode)}), but {err}. "
                        "Trading continues as before; the bot may bid on those markets again.",
                        priority="high", key="exit-block-inactive")
            elif blocked and self._pass_block_applied:
                self._block_inactive_alerted = False
        except Exception as e:  # noqa: BLE001
            log.error("rebuy block check failed: %s", type(e).__name__)

    async def _cancel_blocked_bids(self, mode: str, tickers: frozenset) -> int:
        """Cancel the bot's resting maker (mm-) bids on the blocked markets, on the exit-block pool, bounded by
        EXIT_BLOCK_CANCEL_TIMEOUT_S. Used only after a pass that failed or hit its time limit with the block applied.
        Never raises; never places anything."""
        if not tickers:
            return 0
        try:
            cf = self._exit_block_executor.submit(self._cancel_blocked_sync, mode, frozenset(tickers))
            n = await asyncio.wait_for(asyncio.wrap_future(cf), timeout=EXIT_BLOCK_CANCEL_TIMEOUT_S)
            if n:
                log.warning("rebuy block: cancelled %d resting bid(s) on blocked markets after the pass", n)
            return n
        except Exception as e:  # noqa: BLE001
            log.error("rebuy block cancel failed: %s", type(e).__name__)
            return 0

    def _cancel_blocked_sync(self, mode: str, tickers: frozenset) -> int:
        if not self._fence_ok():
            return 0                                       # R1: only the lease holder sends anything
        client = self.kalshi_factory(mode)
        if client is None:
            return 0
        n = 0
        for o in client.get_orders(status="resting"):
            if not (str(o.get("client_order_id", "")).startswith("mm-") and str(o.get("ticker")) in tickers):
                continue
            try:
                client.cancel_order(o["order_id"], market_ticker=o.get("ticker"))
                n += 1
            except Exception as e:  # noqa: BLE001
                if getattr(e, "status", None) not in _CANCEL_GONE_STATUSES:
                    log.warning("rebuy block cancel failed for an order: %s", type(e).__name__)
        return n

    # ---- sale watcher (wave 3; EXIT_WATCH_* above). Reads and cancels only; never places or amends.
    async def _exit_watch_loop(self) -> None:
        while True:
            await asyncio.sleep(EXIT_WATCH_EVERY_S)
            try:
                await self.exit_watch_tick()
            except Exception as e:  # noqa: BLE001
                log.error("sale watcher failed: %s", type(e).__name__)

    def _exit_watch_envs(self) -> list[str]:
        """The envs trading now: the maker's while it runs, an executing arbitrage's while it runs."""
        envs = []
        if self.desired == "running":
            envs.append(_env_name(self.mode))
        if self.arb_desired == "running":
            kind = self.arb_exec_kind()
            if kind is not None and _env_name(kind) not in envs:
                envs.append(_env_name(kind))
        return envs

    def _exit_watch_skip(self) -> str | None:
        if not self.settings.runner_enabled:
            return "runner_disabled"
        if self._shutting_down:
            return "shutting_down"
        if self._stopping or self._stop_pending:
            return "stopping"
        if not self._leader_ready:
            return "standby"
        if not self._exit_watch_envs():
            self._exit_watch_pending.clear()     # nothing trades: Stop cancelled our bids; the next pass applies the set
            return "not_running"
        return None

    async def exit_watch_tick(self, *, why: str = "watch") -> dict:
        """One watcher tick: refresh the blocked set of each trading env (why="watch"), then cancel the bot's
        resting mm- bids on newly blocked markets. A tick already running is skipped, never waited for; the whole
        tick is bounded by EXIT_WATCH_BUDGET_S. Never raises."""
        if self._exit_watch_lock.locked():
            return {"ran": False, "reason": "busy"}
        async with self._exit_watch_lock:
            try:
                res = await asyncio.wait_for(self._exit_watch_locked(why), timeout=EXIT_WATCH_BUDGET_S)
            except Exception as e:  # noqa: BLE001   (incl. the budget timeout)
                log.warning("sale watcher tick failed: %s", type(e).__name__)
                res = {"ran": False, "reason": type(e).__name__}
            self.exit_watch_state = {"utc": iso(utcnow()), "reason": res.get("reason")}
            return res

    async def _exit_watch_locked(self, why: str) -> dict:
        skip = self._exit_watch_skip()
        if skip:
            return {"ran": False, "reason": skip}
        envs = self._exit_watch_envs()
        cancelled = 0
        for env in [e for e in self._exit_watch_pending if e not in envs]:
            self._exit_watch_pending.pop(env, None)                # that env no longer trades (mode switch)
        for env in envs:
            pending = self._exit_watch_pending.setdefault(env, {})
            if why == "watch" and env in envs:
                await self.refresh_exit_block(env, why="watch")    # adds newly blocked markets to `pending`
                self._exit_block_persist(env)                      # retry a failed save
            blocked = self._exit_blocked.get(env, frozenset())
            for t in [t for t in pending if t not in blocked]:
                del pending[t]                                     # settled meanwhile: nothing to clear
            if not pending or self._stopping or self._stop_pending or self._shutting_down:
                continue                                           # Stop cancels everything itself
            failed = await self._watch_cancel(env, frozenset(pending))
            busy = self.running_pass or self._pass_lock.locked()
            for t in list(pending):
                if t not in failed and not busy and self._pass_seq >= pending[t]:
                    del pending[t]                                 # cleared after every pass that held the old set
            cancelled += 1
        return {"ran": True, "reason": None, "envs": envs, "cancel_rounds": cancelled}

    async def _watch_cancel(self, env: str, tickers: frozenset) -> set[str]:
        """Cancel the bot's resting mm- bids on `tickers` on the watcher's own pool (bounded). Returns the tickers to
        retry on a later tick (all of them on a timeout, a listing failure or a closed fence). Never raises."""
        try:
            cf = self._exit_watch_executor.submit(self._watch_cancel_sync, env, tickers)
            failed, n = await asyncio.wait_for(asyncio.wrap_future(cf), timeout=EXIT_BLOCK_CANCEL_TIMEOUT_S)
            if n:
                log.warning("sale watcher (%s): cancelled %d resting bid(s) on blocked markets", env, n)
            return failed
        except Exception as e:  # noqa: BLE001
            log.warning("sale watcher (%s): cancel not done: %s (retried)", env, type(e).__name__)
            return set(tickers)

    def _watch_cancel_sync(self, env: str, tickers: frozenset) -> tuple[set[str], int]:
        if not self._fence_ok():
            return set(tickers), 0                         # R1: only the lease holder sends anything; retried
        client = self.kalshi_factory(env)
        if client is None:
            return set(), 0                                # no keys for this env: nothing of ours can rest there
        try:
            orders = list(client.get_orders(status="resting") or [])
        except Exception as e:  # noqa: BLE001
            log.warning("sale watcher (%s): orders not read: %s", env, type(e).__name__)
            return set(tickers), 0
        failed: set[str] = set()
        n = 0
        for o in orders:
            t = str(o.get("ticker"))
            if not (str(o.get("client_order_id", "")).startswith("mm-") and t in tickers):
                continue
            if not self._fence_ok() or self._stopping:
                failed.add(t)
                continue
            try:
                client.cancel_order(o["order_id"], market_ticker=o.get("ticker"))
                n += 1
            except Exception as e:  # noqa: BLE001
                if getattr(e, "status", None) not in _CANCEL_GONE_STATUSES:
                    failed.add(t)
                    log.warning("sale watcher (%s): cancel failed for an order: %s", env, type(e).__name__)
        return failed, n

    async def _send_throttled(self, title: str, body: str, *, priority: str, key: str) -> Any:
        """An alert the runner already throttles itself: a per-send group key so the item-18 grouper never holds it
        back a second time. Falls back to a plain send for an alerter without grouping."""
        try:
            return await self.alerter.send(title, body, priority=priority, group_key=key)
        except TypeError:
            return await self.alerter.send(title, body, priority=priority)

    async def _handle_write_report(self, out: str | None, mode: str, now: datetime | None = None) -> dict:
        """After a pass: record the strategy's write-path summary and send at most ONE grouped order-error alert
        (throttled to one per ORDER_ERROR_ALERT_EVERY; suppressed passes are counted into the next alert) and a
        separate 'trading paused' alert at most once per PAUSED_ALERT_EVERY. Plain text, no order ids or secrets.
        A pass with order errors is still an ok pass. Never raises."""
        now = now or utcnow()
        rep = parse_write_report(out)
        try:
            self.last_write_report = {**rep, "utc": iso(now), "mode": mode}
            if rep["series_capped"]:
                log.warning("series capped this pass: %s", ", ".join(s["series"] for s in rep["series_capped"]))
            n_err = rep["cancel"] + rep["place"]
            if n_err > 0:
                last = self._order_alert_utc
                if last is None or now - last >= ORDER_ERROR_ALERT_EVERY:
                    body = (f"The last trading pass ({mode}) could not cancel {rep['cancel']} and could not place "
                            f"{rep['place']} order(s). The pass kept going; a market whose cancel failed got no "
                            "replacement order.")
                    if self._order_alert_suppressed:
                        body += (f" {self._order_alert_suppressed} more pass(es) had order errors since the last "
                                 "alert.")
                    self._order_alert_utc, self._order_alert_suppressed = now, 0
                    with contextlib.suppress(Exception):
                        # already throttled here (the body counts suppressed passes): a per-send key keeps the
                        # item-18 grouper from holding it back a second time
                        await self._send_throttled(f"Order errors: {rep['cancel']} cancel, {rep['place']} place",
                                                   body, priority="high", key=f"order-errors@{iso(now)}")
                else:
                    self._order_alert_suppressed += 1
            short = rep.get("shard_short")
            self._shard_short_passes = self._shard_short_passes + 1 if short else 0
            # two passes in a row: a single replaced bid can come up short once without anything being wrong
            if self._shard_short_passes >= 2 and (self._shard_alert_utc is None or now - self._shard_alert_utc >= SHARD_ALERT_EVERY):
                self._shard_alert_utc = now
                with contextlib.suppress(Exception):
                    await self._send_throttled(
                        "Order errors: not enough cash for this market",
                        f"The last trading pass ({mode}) reduced or skipped bids: one needed ${short['need']:.2f} and "
                        f"its Kalshi market group had ${short['have']:.2f}. Kalshi keeps cash for each group of "
                        "markets separately, so money held for other markets cannot be used until it is moved.",
                        priority="high", key=f"shard-short@{iso(now)}")
            if rep["paused"]:
                last = self._paused_alert_utc
                if last is None or now - last >= PAUSED_ALERT_EVERY:
                    self._paused_alert_utc = now
                    with contextlib.suppress(Exception):
                        await self._send_throttled("Trading paused by Kalshi",
                                                   f"Kalshi reported trading is paused ({mode}). The last pass "
                                                   "stopped placing new orders; cancels were still tried.",
                                                   priority="high", key=f"trading-paused@{iso(now)}")
        except Exception as e:  # noqa: BLE001
            log.warning("write report handling failed: %s", type(e).__name__)
        return rep

    def _note_equity(self, snap: dict) -> None:
        """Item 4: keep the latest account snapshot's equity (cash + exposure) per env in memory. Never raises."""
        try:
            eq = float(snap.get("cash")) + float(snap.get("exposure") or 0)
            ts = snap.get("ts")
            if not math.isfinite(eq) or eq <= 0 or not isinstance(ts, datetime):
                return
            ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            env = str(snap.get("env"))
            cur = self._arb_equity.get(env)
            if cur is None or ts >= cur["ts"]:
                self._arb_equity[env] = {"equity": eq, "ts": ts}
        except (TypeError, ValueError, AttributeError):
            return

    def _arb_equity_of(self, kind: str, cash: Any, total_exposure: Any) -> float | None:
        """Equity for the item-3/4 shares: the latest account snapshot of the exchange the set goes to (recent ones
        only), capped by the gate's own fresh read (cash + open exposure): the smaller of the two, so a stale or
        other-exchange figure can never raise a cap. None if neither is usable (the dollar caps then apply)."""
        vals = []
        try:
            fresh = float(cash) + float(total_exposure)
            if math.isfinite(fresh) and fresh > 0:
                vals.append(fresh)
        except (TypeError, ValueError):
            pass
        snap = self._arb_equity.get("live" if kind == "live" else "demo")
        if snap is not None and utcnow() - snap["ts"] <= ARB_EQUITY_SNAPSHOT_MAX_AGE:
            vals.append(float(snap["equity"]))
        return min(vals) if vals else None

    async def _sync_journal(self, mode: str | None = None) -> int:
        if self._tail is None:
            self._tail = botfiles.JournalTail(self.journal_path)
        before, stored = self._tail.offset, False
        try:
            rows = self._tail.read_new()
            if not rows:
                return 0
            self._capture_queue_rows(rows, mode or self.mode)
            self._index_journal(rows)
            n = await self.store.add_journal_rows(rows)
            stored = True
            for r in rows:
                if r.get("event") == "account":
                    try:
                        info = json.loads(r.get("note") or "{}")
                    except ValueError:
                        info = {}
                    snap = {
                        "ts": datetime.fromisoformat(r["utc"]) if r.get("utc") else utcnow(),
                        "cash": info.get("cash"), "exposure": info.get("exposure"),
                        "headroom": info.get("headroom", 0.0),
                        "env": "live" if (mode or self.mode) == "live" else "demo"}
                    self._note_equity(snap)
                    # L1: the breaker reads this pass's equity from here (no extra read); None = unusable
                    self._pass_equity = (snap["env"], breakersvc.snapshot_equity(snap), snap["ts"])
                    await self.store.add_account_snapshot(snap)
            return n
        except BaseException as e:  # noqa: BLE001   (a cancelled write must not lose rows either)
            if not stored:
                self._tail.offset = before           # the store has no copy yet: read the same rows again next time
            if not isinstance(e, Exception):
                raise
            log.error("journal sync failed: %s", type(e).__name__)
            return 0

    # ---- fills + P&L (read-only Kalshi calls)
    def _fetch_fills_sync(self, mode: str, since: datetime) -> tuple[list[dict], list[dict]]:
        """Fills and settlements since `since`. The client is built directly (no env lock); S-25 short client."""
        client = self._tel_kalshi(mode)
        if client is None:
            return [], []
        min_ts = int(since.timestamp())
        fills = _bounded_fills(client, min_ts)
        settlements: list[dict] = []
        getter = getattr(client, "get_settlements", None)
        if callable(getter):
            settlements = list(getter(min_ts=min_ts) or [])
        elif callable(getattr(client, "request", None)):
            cursor = None
            for _ in range(50):                          # bounded pagination
                body = client.request("GET", "/portfolio/settlements",
                                      params={"min_ts": min_ts, "limit": 200, "cursor": cursor}, auth=True)
                settlements.extend(body.get("settlements") or [])
                cursor = body.get("cursor")
                if not cursor or not body.get("settlements"):
                    break
        return fills, settlements

    async def _upsert_counted(self, name: str, rows: list[dict]) -> tuple[int, int | None]:
        """(new, changed) from the store's counted upsert, or (new, None) for a store without one."""
        counted = getattr(self.store, f"{name}_counted", None)
        if callable(counted):
            try:
                n, c = await counted(rows)
                return int(n or 0), (None if c is None else int(c))
            except NotImplementedError:
                pass
        return int(await getattr(self.store, name)(rows) or 0), None

    def fills_sync_busy(self) -> bool:
        return self._fills_lock.locked() or (self._fills_fetch is not None and not self._fills_fetch.done())

    def request_fills_sync(self, trigger: str = "read") -> bool:
        """B3: start a background fills sync for the current mode if none is running and none started in the last
        FILLS_SYNC_ON_DEMAND_MIN. Synchronous and non-blocking: the caller (a read route or the idle loop) never
        waits for it. Never raises. Returns True when a sync was started."""
        try:
            if self.fills_sync_busy():
                self._check_fills_stuck()
                return False
            if not self.fills_on_demand or self._shutting_down:
                return False
            if self.role() != "leader":
                return False                          # one syncing instance during a handover (alerts sent once)
            now = utcnow()
            last = self._fills_attempt_utc
            if last is not None and timedelta(0) <= now - last < FILLS_SYNC_ON_DEMAND_MIN:
                return False
            self._fills_attempt_utc = now             # claimed before any await: concurrent reads see it
            self._spawn(self._on_demand_fills_sync(self.mode, trigger))
            return True
        except Exception as e:  # noqa: BLE001
            log.error("fills sync request failed: %s", type(e).__name__)
            return False

    async def _on_demand_fills_sync(self, mode: str, trigger: str) -> None:
        try:
            await self.sync_fills(mode, force=True, trigger=trigger)
        except Exception as e:  # noqa: BLE001   (sync_fills never raises; belt and braces for a background task)
            log.error("on-demand fills sync failed: %s", type(e).__name__)

    async def sync_fills(self, mode: str, *, force: bool = False, trigger: str = "pass") -> dict:
        """Copies Kalshi fills + settlements to the store, at most every FILLS_SYNC_EVERY. Never raises.

        B3: single-flight. If another sync holds the lock, or an earlier fetch thread is still running after its
        timeout, this returns {"synced": False, "reason": "in_flight"} at once (the running one covers the same
        window, and its alerts are the only ones sent)."""
        now = utcnow()
        last = self.fills_synced_utc(mode)
        if not force and last and now - last < FILLS_SYNC_EVERY:
            return {"synced": False, "reason": "not_due"}
        if self.fills_sync_busy():
            self._check_fills_stuck()
            return {"synced": False, "reason": "in_flight"}
        async with self._fills_lock:
            self.fills_sync_trigger = trigger
            return await self._sync_fills_locked(mode, now)

    def fills_synced_utc(self, mode: str) -> datetime | None:
        """Security M-1: the start of the last successful sync OF THIS ENV (demo and live are watermarked apart)."""
        return self._fills_synced.get("live" if mode == "live" else "demo")

    def _check_fills_stuck(self) -> None:
        """Security L-1: a fetch thread busy for FILLS_STUCK_AFTER is reported (visible error + one alert per stuck
        fetch). Never raises."""
        try:
            cf, started = self._fills_fetch, self._fills_fetch_started
            if cf is None or cf.done() or started is None or self._fills_stuck_alerted is cf:
                return
            if time.monotonic() - started < FILLS_STUCK_AFTER_S:
                return
            self._fills_stuck_alerted = cf
            self.fills_sync_error = "stuck"
            self._fills_err[self._fills_fetch_env or "demo"] = "stuck"
            log.error("fills sync stuck: fetch running for over %d s", FILLS_STUCK_AFTER_S)
            self._spawn(self.alerter.send("Fills sync stuck",
                                          "Reading fills from Kalshi has not finished for over 10 minutes; new fills "
                                          "and settlements are not being copied. Trading is not affected.",
                                          priority="high"))
        except Exception as e:  # noqa: BLE001
            log.error("fills stuck check failed: %s", type(e).__name__)

    async def _sync_fills_locked(self, mode: str, now: datetime) -> dict:
        env = "live" if mode == "live" else "demo"
        last = self._fills_synced.get(env)
        since = (last - timedelta(days=2)) if last else now - timedelta(days=FILLS_FIRST_DAYS)
        try:
            cf = self._tel_executor.submit(self._fetch_fills_sync, mode, since)   # telemetry pool, never Stop's
            self._fills_fetch, self._fills_fetch_started, self._fills_fetch_env = cf, time.monotonic(), env
            fills, settlements = await asyncio.wait_for(asyncio.wrap_future(cf), timeout=FILLS_SYNC_TIMEOUT_S)
            for f in fills:
                f.setdefault("env", mode)                 # demo and live P&L never mix
            fills = [f for f in fills if isinstance(f, dict) and (f.get("fill_id") or f.get("trade_id"))]
            settlements = [x for x in settlements if isinstance(x, dict) and x.get("ticker")]
            known = await self._label_fills(fills, mode, since)        # Y1 source/strategy; never raises
            known_settled = await self._known_settlements(settlements, since)
            self._stamp_cached_close_times(fills, mode)
            self._stamp_cached_close_times(settlements, mode)
            # W3-1: the stored data changed only when a fill or settlement was new or changed. Only then are the
            # caches keyed on _pnl_gen (/status P&L, breaker labels, rebuy block) marked stale. A store that cannot
            # tell (no counted upsert), or a write that failed part way, counts as changed.
            wrote, completed = True, False
            try:
                nf, cf = await self._upsert_counted("upsert_fills", fills)
                ns, cs = await self._upsert_counted("upsert_settlements", settlements)
                wrote = bool(nf or ns or cf is None or cs is None or cf or cs)
                completed = True
            finally:
                if wrote:
                    self._pnl_gen += 1                 # /status P&L: the cached value is stale now
                if not completed:
                    # W3-4: a part-way write may hold an owner sale that the next sync will see as already known
                    self._exit_block_dirty.add(env)
            self.last_fills_sync_utc, self.fills_sync_error = now, None
            self._fills_synced[env], self._fills_err[env] = now, None
            if known is not None:
                self._alert_new_fills([f for f in fills if str(f.get("fill_id") or f.get("trade_id")) not in known])
            if known_settled is not None:
                self._alert_settled([x for x in settlements if str(x["ticker"]) not in known_settled], fills)
            # rebuy block (W3-1): could this sync change the blocked set? A new (or possibly changed) owner fill can
            # block a market; a settlement can unblock one. Unknown evidence counts as yes.
            mine = [f for f in fills if f.get("source") == strat.YOU]
            owner_fill = bool(mine) and (known is None or cf is None or bool(cf)
                                         or any(str(f.get("fill_id") or f.get("trade_id")) not in known for f in mine))
            settled_blocked = {str(x["ticker"]) for x in settlements} & set(self._exit_blocked.get(env, ()))
            if owner_fill or settled_blocked:
                self._exit_block_dirty.add(env)
            return {"synced": True, "fills": nf, "settlements": ns, "wrote": wrote, "owner_fill": owner_fill}
        except Exception as e:  # noqa: BLE001
            self.fills_sync_error = type(e).__name__
            self._fills_err[env] = type(e).__name__
            log.error("fills sync failed: %s", _where(e))
            return {"synced": False, "reason": type(e).__name__}

    # ---- fill sources (UX item Y1; services/strategies.py). Read-only: labels only, never orders.
    def _index_journal(self, rows: list[dict]) -> None:
        """Remember maker order ids from journal quote rows (bounded; oldest dropped first). Never raises."""
        try:
            for oid in strat.journal_order_ids(rows):
                self._maker_oids.pop(oid, None)
                self._maker_oids[oid] = None
            while len(self._maker_oids) > MAKER_OID_MAX:
                self._maker_oids.pop(next(iter(self._maker_oids)))
        except Exception:  # noqa: BLE001
            pass

    async def _order_index(self, since: datetime) -> strat.OrderIndex:
        idx = strat.OrderIndex(self._maker_oids)
        try:
            arbs = await asyncio.wait_for(self.store.list_arb_opportunities(
                since=since - timedelta(hours=1), limit=5000, executed_only=True), 5)
            idx.add_arb_docs(arbs)
        except Exception as e:  # noqa: BLE001
            log.warning("fill sources: arb log read failed: %s", type(e).__name__)
        return idx

    def _lookup_orders_sync(self, mode: str, oids: list[str]) -> list[dict]:
        """GET /portfolio/orders/{id} (read-only) for order ids no local evidence explains: their client_order_id
        prefix settles bot vs manual. Ids are validated before they go into the path."""
        client = self._tel_kalshi(mode)
        req = getattr(client, "request", None)
        if client is None or not callable(req):
            return []
        out = []
        for oid in oids:
            if not strat.ORDER_ID_RE.match(str(oid)):
                continue
            try:
                body = req("GET", f"/portfolio/orders/{oid}", auth=True)
            except Exception as e:  # noqa: BLE001
                log.warning("order lookup failed: %s", type(e).__name__)
                continue
            # Security P2-L1: a lookup counts only with Kalshi's documented shape (an `order` object with this
            # order_id and a string client_order_id). Anything else stays unresolved, so the fill is never "proven
            # manual" by a malformed reply (it keeps its weaker label and counts in full for the breaker).
            o = body.get("order") if isinstance(body, dict) else None
            if not (isinstance(o, dict) and str(o.get("order_id") or "") == oid
                    and isinstance(o.get("client_order_id"), str)):
                log.warning("order lookup: unexpected reply shape; left unresolved")
                continue
            out.append({"order_id": oid, "client_order_id": o["client_order_id"]})
        return out

    async def _label_fills(self, fills: list[dict], mode: str, since: datetime) -> set[str] | None:
        """Stamp source/strategy/source_by on fills about to be upserted, never weakening a stored label.
        Returns the fill ids already in the store, or None (and labels nothing) if that read failed."""
        try:
            ids = [str(f.get("fill_id") or f.get("trade_id")) for f in fills]
            if not ids:
                return set()
            docs = await asyncio.wait_for(self.store.list_fills(
                fill_ids=ids, limit=len(ids) + 1, fields=("fill_id",) + strat.LABEL_FIELDS), 10)
            stored = {str(d.get("fill_id")): d for d in docs}
        except Exception as e:  # noqa: BLE001
            log.warning("fill sources: stored labels read failed: %s", type(e).__name__)
            return None
        try:
            idx = await self._order_index(since)
            weak = [f for f, fid in zip(fills, ids)
                    if strat.EVIDENCE_RANK.get(str((stored.get(fid) or {}).get("source_by")), 0) == 0]
            oids = strat.unresolved(weak, idx, ORDER_LOOKUPS_PER_SYNC)
            if oids:
                try:
                    idx.add_orders(await asyncio.wait_for(self._run_tel(self._lookup_orders_sync, mode, oids),
                                                          20))
                except Exception as e:  # noqa: BLE001
                    log.warning("fill sources: order lookups failed: %s", type(e).__name__)
            for f, fid in zip(fills, ids):
                old = stored.get(fid) or {}
                m = strat.merge_label(old, idx.classify(f))
                f.update(m if m is not None else {k: old.get(k) for k in strat.LABEL_FIELDS})
        except Exception as e:  # noqa: BLE001
            log.warning("fill source labelling failed: %s", type(e).__name__)
        return set(stored)

    async def _known_settlements(self, settlements: list[dict], since: datetime) -> set[str] | None:
        if not settlements:
            return set()
        try:
            docs = await asyncio.wait_for(self.store.list_settlements(
                since=since - timedelta(days=3), limit=20000, fields=("ticker",)), 10)
            return {str(d.get("ticker")) for d in docs}
        except Exception as e:  # noqa: BLE001
            log.warning("settlement alert check failed: %s", type(e).__name__)
            return None

    async def backfill_sources(self, *, days: int = schemas.RETENTION_DAYS) -> dict:
        """Label stored fills that have no source yet (or only the 'default' guess) from the journal (incl. rows older
        than the in-memory index), the arb log and, bounded, order lookups. Read-only toward Kalshi. Never raises."""
        res: dict = {"checked": 0, "labelled": 0, "you": 0, "lookups": 0}
        try:
            now = utcnow()
            since = now - timedelta(days=days)
            fields = ("fill_id", "ts", "ticker", "market_ticker", "order_id", "is_taker", "env",
                      "client_order_id") + strat.LABEL_FIELDS
            fills = await asyncio.wait_for(self.store.list_fills(since=since, limit=SOURCE_BACKFILL_MAX * 3,
                                                                 fields=fields), 20)
            todo = [f for f in fills if f.get("source") not in strat.SOURCES
                    or strat.EVIDENCE_RANK.get(str(f.get("source_by")), 0) == 0][:SOURCE_BACKFILL_MAX]
            res["checked"] = len(todo)
            if not todo:
                return res
            oldest = min((f["ts"] for f in todo if isinstance(f.get("ts"), datetime)), default=since)
            idx = await self._order_index(oldest)
            if len(self._maker_oids) == 0 or oldest < now - timedelta(days=JOURNAL_REHYDRATE_DAYS):
                rows = await asyncio.wait_for(self.store.list_journal(
                    since=oldest - timedelta(days=1), limit=300000, events=["quote"], fields=("event", "note")), 20)
                idx.add_journal(rows)
                del rows
            by_env: dict[str, list[dict]] = {}
            for f in todo:
                by_env.setdefault(str(f.get("env") or self.mode), []).append(f)
            for env, group in by_env.items():
                oids = strat.unresolved(group, idx, ORDER_LOOKUPS_PER_SYNC)
                if oids and env in ("demo", "live"):
                    try:
                        found = await asyncio.wait_for(self._run_tel(self._lookup_orders_sync, env, oids), 20)
                        idx.add_orders(found)
                        res["lookups"] += len(oids)
                    except Exception as e:  # noqa: BLE001
                        log.warning("source backfill: order lookups failed: %s", type(e).__name__)
            updates = {}
            you_envs: set[str] = set()
            for f in todo:
                m = strat.merge_label(f, idx.classify(f))
                if m is not None:
                    updates[str(f["fill_id"])] = m
                    res["you"] += m["source"] == strat.YOU
                    if m["source"] == strat.YOU:
                        you_envs.add("live" if f.get("env") == "live" else "demo")
            if updates:
                try:
                    res["labelled"] = await asyncio.wait_for(self.store.set_fills_fields(updates), 30)
                finally:
                    self._pnl_gen += 1                 # labels move fills between maker / arb / you
                    self._exit_block_dirty.update(you_envs)    # W3-4: a relabel to `you` can block a market
            return res
        except Exception as e:  # noqa: BLE001
            log.warning("source backfill failed: %s", type(e).__name__)
            return {**res, "error": type(e).__name__}

    async def run_source_backfill(self) -> dict:
        try:
            res = await asyncio.wait_for(self.backfill_sources(), timeout=SOURCE_BACKFILL_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout)
            res = {"error": type(e).__name__}
        self.source_backfill = {**res, "ts": iso(utcnow())}
        log.info("fill source backfill: %s", {k: v for k, v in res.items() if k != "error"} or res)
        return res

    # ---- today P&L + recent passes (/status, UX item 25)
    async def pnl_today_view(self, tz: str | None = None) -> dict:
        """Today's realised P&L from the viewer's LOCAL midnight: {value: {maker, arb, you, bot, total} | None, tz,
        since}. `tz` is an IANA name from the client; unknown or malformed means UTC (pnl.resolve_tz). Settlements and
        storage stay UTC; only the boundary moves. Cached PNL_TODAY_TTL_S per (mode, validated zone), at most
        PNL_TODAY_CACHE_MAX entries. value is None if the store read fails (not cached)."""
        zone, tzname = pnlsvc.resolve_tz(tz)
        t, env = time.monotonic(), self.mode
        key = (env, tzname)
        c = self._pnl_today.get(key)
        if c and 0 <= t - c[0] < PNL_TODAY_TTL_S:
            return {"value": c[1], "tz": tzname, "since": c[2]}
        since = pnlsvc.local_midnight_utc(utcnow(), zone)
        try:
            res, _, _ = await asyncio.wait_for(pnlsvc.by_source_since(self.store, since, env=env), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("today pnl failed: %s", type(e).__name__)
            return {"value": None, "tz": tzname, "since": iso(since)}
        val = {k: res.get(k) for k in strat.bucket_ids()}
        val.update({"bot": res.get("bot"), "total": res.get("total")})
        for k in [k for k, v in self._pnl_today.items() if not 0 <= t - v[0] < PNL_TODAY_TTL_S]:
            del self._pnl_today[k]                                     # drop expired entries first
        while len(self._pnl_today) >= PNL_TODAY_CACHE_MAX:
            del self._pnl_today[min(self._pnl_today, key=lambda k: self._pnl_today[k][0])]
        self._pnl_today[key] = (t, val, iso(since))
        return {"value": val, "tz": tzname, "since": iso(since)}

    async def pnl_today(self, tz: str | None = None) -> dict | None:
        """Just the figures of pnl_today_view(); None if the store read fails."""
        return (await self.pnl_today_view(tz))["value"]

    async def recent_passes(self, n: int = RECENT_PASSES) -> list[dict]:
        """Last n passes, newest last: {ts, ok, late, errors}. late = the gap since the previous pass was more than
        poll_minutes + max(2, poll/2) minutes. [] if none or the store is unreachable."""
        try:
            hbs = await asyncio.wait_for(self.store.list_heartbeats(limit=n + 1), 5)
        except Exception:  # noqa: BLE001
            return []
        hbs = [h for h in reversed(hbs or []) if isinstance(h.get("ts"), datetime)]
        poll = self.poll_minutes()
        late_after = timedelta(minutes=poll + max(2.0, poll / 2))
        out = []
        for i, h in enumerate(hbs):
            prev = hbs[i - 1]["ts"] if i > 0 else None
            out.append({"ts": iso(h["ts"]), "ok": bool(h.get("ok")),
                        "late": bool(prev is not None and h["ts"] - prev > late_after),
                        "errors": 0 if h.get("ok") else 1})
        return out[-n:]

    # ---- alert history, web push, everyday alerts (UX items 37, 38, 45)
    def alert_settings(self) -> dict:
        return alertsvc.merged_settings(self.cloud.get("alerts"))

    def _on_alert(self, kind: str, title: str, body: str, priority: str, channels: list[str]) -> None:
        """Alerter hook: history + push in the background, so no alert (Stop's included) waits on it."""
        try:
            self._spawn(self._deliver_alert(kind, title, body, priority, list(channels)))
        except Exception as e:  # noqa: BLE001   (no running loop)
            log.warning("alert delivery not scheduled: %s", type(e).__name__)

    ALERT_URLS = {"fill": "/activity", "settled": "/activity", "daily": "/", "error": "/health", "stop": "/",
                  "breaker": "/", "test": "/alerts", "system": "/", "weekly": "/analytics", "arb_legging": "/"}

    async def _deliver_alert(self, kind: str, title: str, body: str, priority: str, channels: list[str]) -> None:
        try:
            if self.push.enabled and alertsvc.should_push(self.alert_settings(), kind, priority):
                critical = alertsvc.is_critical(kind, priority)
                payload = {"title": title[:schemas.ALERT_TITLE_MAX], "body": body[:schemas.ALERT_BODY_MAX],
                           "type": kind, "url": self.ALERT_URLS.get(kind, "/"), "ts": iso(utcnow())}
                res = await asyncio.wait_for(self.push.send_all(payload, urgency="high" if critical else "normal",
                                                                ttl=86400 if critical else 3600), 30)
                if res.get("sent"):
                    channels.append("push")
        except Exception as e:  # noqa: BLE001
            log.warning("push delivery failed: %s", type(e).__name__)
        try:
            await asyncio.wait_for(self.store.add_alert({"type": kind, "title": title, "body": body,
                                                         "priority": priority, "channels": channels}), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("alert history write failed: %s", type(e).__name__)

    def _notify(self, kind: str, title: str, body: str) -> None:
        fn = getattr(self.alerter, "notify", None)
        if callable(fn):
            fn(kind, title, body)

    @staticmethod
    def _money(v: float | None) -> str:
        if v is None:
            return "$0.00"
        return f"{'+' if v >= 0 else '−'}${abs(v):.2f}"

    def _alert_new_fills(self, new: list[dict]) -> None:
        """'every_fill' mode: one alert per sync listing the new fills. Skipped for a first bulk import."""
        try:
            if not new or self.alert_settings().get("mode") != "every_fill" or len(new) > 50:
                return
            names = {s["id"]: s["name"] for s in strat.registry()}
            lines = []
            for f in new[:FILL_ALERT_MAX_LINES]:
                src, sid = strat.fill_label(f)
                side = pnlsvc.fill_side(f) or "?"
                price = pnlsvc.fill_price(f, side) if side in ("yes", "no") else None
                lines.append(f"{names.get(sid or src, 'You')}: {f.get('ticker') or f.get('market_ticker')} "
                             f"{side.upper()} {pnlsvc.fill_count(f):g}" + (f" @ ${price:.2f}" if price else ""))
            if len(new) > FILL_ALERT_MAX_LINES:
                lines.append(f"+{len(new) - FILL_ALERT_MAX_LINES} more")
            self._notify("fill", "New Fill" if len(new) == 1 else f"{len(new)} New Fills", "\n".join(lines))
        except Exception as e:  # noqa: BLE001
            log.warning("fill alert failed: %s", type(e).__name__)

    def _alert_settled(self, new: list[dict], fills: list[dict]) -> None:
        try:
            if not new or self.alert_settings().get("mode") != "every_fill" or len(new) > 50:
                return
            # EE-1: only the newly settled markets' fills, so an early exit in another market never shows here
            tickers = {str(s.get("ticker")) for s in new}
            fills = [f for f in fills if str(f.get("ticker") or f.get("market_ticker") or "") in tickers]
            pnl = pnlsvc.realised_by_source(fills, [dict(s, ts=schemas._safe_to_utc(s.get("ts") or s.get(
                "settled_time")) or utcnow()) for s in new], since=utcnow() - timedelta(days=400))
            lines = [f"{s['ticker']}: {str(s.get('market_result') or s.get('result') or '?').upper()}"
                     for s in new[:FILL_ALERT_MAX_LINES]]
            if len(new) > FILL_ALERT_MAX_LINES:
                lines.append(f"+{len(new) - FILL_ALERT_MAX_LINES} more")
            if pnl.get("total") is not None:
                lines.append(f"P&L {self._money(pnl['total'])}")
            title = "Market Settled" if len(new) == 1 else f"{len(new)} Markets Settled"
            self._notify("settled", title, "\n".join(lines))
        except Exception as e:  # noqa: BLE001
            log.warning("settled alert failed: %s", type(e).__name__)

    async def daily_summary_text(self, now: datetime | None = None) -> str:
        now = now or utcnow()
        since = now - timedelta(days=1)
        parts = []
        try:
            res, _, _ = await asyncio.wait_for(pnlsvc.by_source_since(self.store, since, env=self.mode), 10)
            parts.append(f"Bot {self._money(res.get('bot'))}")
            if res.get("you") is not None:
                parts.append(f"You {self._money(res['you'])}")
        except Exception as e:  # noqa: BLE001
            log.warning("daily summary P&L failed: %s", type(e).__name__)
        try:
            n = len(await asyncio.wait_for(self.store.list_fills(since=since, limit=5000, fields=("fill_id",)), 10))
            parts.append(f"{n} fill{'s' if n != 1 else ''}")
        except Exception:  # noqa: BLE001
            pass
        state = "running" if self.desired == "running" and not self.kill_switch() else "stopped"
        parts.append(f"Maker {state} ({self.mode})")
        return "Last 24 h: " + " · ".join(parts)

    def _alerts_state(self) -> dict:
        cur = self.cloud.get("alerts_state") if isinstance(self.cloud, dict) else None
        return dict(cur) if isinstance(cur, dict) else {}

    async def _flush_alert_groups(self, now: datetime | None = None) -> None:
        with contextlib.suppress(Exception):
            fl = getattr(self.alerter, "flush_groups", None)
            if callable(fl):
                await asyncio.wait_for(fl(now), 15)

    async def check_alert_schedules(self, now: datetime | None = None) -> None:
        """Item 18, once a minute (watchdog): flush held alert groups, the daily summary and the weekly summary
        (Sunday evening, once per ISO week). Each step is bounded and never raises."""
        await self._flush_alert_groups(now)
        with contextlib.suppress(Exception):
            await self.check_daily_summary(now)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(alertsvc.maybe_send_weekly(self.alerter, self.store, now or utcnow(), self.cloud),
                                   60)

    async def check_daily_summary(self, now: datetime | None = None) -> bool:
        """Once per local day at/after daily_summary_time: one 'daily' alert (history + push). Never raises."""
        try:
            s = self.alert_settings()
            hhmm = s.get("daily_summary_time")
            if not hhmm:
                return False
            loc = alertsvc.local_now(s, now)
            today = loc.date().isoformat()
            if self._daily_sent == today or loc.strftime("%H:%M") < str(hhmm):
                return False
            self._daily_sent = today                     # set first: a slow store never causes a repeat
            self._notify("daily", "Daily Summary", await self.daily_summary_text(now))
            # MERGE: alerts_state also holds weekly_sent and recon_day, which must survive the daily write
            state = {**self._alerts_state(), "daily_sent": today}
            self.cloud["alerts_state"] = state
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.store.save_cloud_settings({"alerts_state": dict(state)},
                                                                      by="daily-summary"), 5)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("daily summary failed: %s", type(e).__name__)
            return False

    async def evaluate_fill_quality(self) -> dict:
        """Read-only telemetry: for up to MAX_FILLS_PER_PASS maker fills whose 60-min window has closed, record
        trade-through and the 60-min maker-side move on the fill doc (public trades only). Never raises."""
        now = utcnow()
        done = 0
        try:
            fills = await asyncio.wait_for(
                self.store.list_fills(since=now - fq.MAX_AGE, until=now - fq.SETTLE_DELAY, limit=2000), timeout=10)
            todo = [f for f in fills if not f.get("is_taker") and strat.is_bot(f)
                    and not isinstance(f.get(fq.FIELD), dict)
                    and f.get("fill_id") and (f.get("ticker") or f.get("market_ticker"))]
            for f in todo[:fq.MAX_FILLS_PER_PASS]:
                ticker = f.get("ticker") or f.get("market_ticker")
                ts = fq._ts(f.get("ts"))
                if ts is None:
                    continue
                env = f.get("env") or self.mode

                def _get(env=env, ticker=ticker, ts=ts):
                    return fq.fetch_trades(self._tel_public(env), ticker, ts, ts + fq.WINDOW)
                try:
                    trades = await asyncio.wait_for(self._run_tel(_get), timeout=30)
                except Exception as e:  # noqa: BLE001
                    log.warning("fill-quality trades fetch failed: %s", type(e).__name__)
                    continue
                res = fq.evaluate(f, trades) or {"unreadable": True, "evaluated_utc": utcnow()}
                await self.store.set_fill_fields(f["fill_id"], {fq.FIELD: res})
                done += 1
            return {"evaluated": done, "pending": max(0, len(todo) - done)}
        except Exception as e:  # noqa: BLE001
            log.error("fill-quality evaluation failed: %s", type(e).__name__)
            return {"evaluated": done, "error": type(e).__name__}

    def _start_fill_quality(self) -> asyncio.Task | None:
        """One background evaluation at a time (skipped if one is still running)."""
        if self._fq_task is not None and not self._fq_task.done():
            return None
        self._fq_task = self._spawn(self.run_fill_quality())
        return self._fq_task

    async def run_fill_quality(self) -> dict:
        """Evaluate (bounded by FILL_QUALITY_BUDGET_S in total), then refresh the cached aggregate. Never raises."""
        try:
            res = await asyncio.wait_for(self.evaluate_fill_quality(), timeout=FILL_QUALITY_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout: the rest is scored next pass)
            log.warning("fill-quality evaluation stopped: %s", type(e).__name__)
            res = {"error": type(e).__name__}
        await self.refresh_fill_quality()
        return res

    async def refresh_fill_quality(self, *, days: int = 30) -> dict | None:
        """S-23: compute the aggregate once and cache it (overall + per series). None if the store read fails."""
        try:
            fills = await asyncio.wait_for(
                self.store.list_fills(since=utcnow() - timedelta(days=days), limit=100000,
                                      fields=("fill_id", "ticker", "market_ticker", "is_taker", "env", "source",
                                              "strategy", fq.FIELD)), timeout=5)     # S-26 projection
        except Exception as e:  # noqa: BLE001
            log.warning("fill-quality aggregate failed: %s", type(e).__name__)
            self.fill_quality_cache = None          # store down: serve null rather than a silently stale value
            return None
        fills = [f for f in fills if strat.is_bot(f)]     # Y1: manual trades are never a bot statistic
        mode = self.mode
        by_series = {}
        for ser in self.ms.DEFAULTS["series"]:
            pre = ser + "-"
            by_series[ser] = fq.aggregate([f for f in fills if str(f.get("ticker") or f.get("market_ticker") or "")
                                           .startswith(pre)], env=mode)
        self.fill_quality_cache = {"mode": mode, "overall": fq.aggregate(fills, env=mode), "by_series": by_series,
                                   "ts": utcnow()}
        return self.fill_quality_cache

    def fill_quality(self, series: str | None = None) -> dict | None:
        """Cached aggregate for the current mode ({n, trade_through_share, avg_move_60m_c, baseline}), or None
        if never computed or the mode changed since. Serving it costs no store read."""
        c = self.fill_quality_cache
        if not c or c.get("mode") != self.mode:
            return None
        return c["by_series"].get(series) if series else c["overall"]

    # ---- queue-position telemetry (read-only; services/queuepos.py)
    def _capture_queue_rows(self, rows: list[dict], mode: str) -> None:
        try:
            for r in rows:
                if r.get("event") in ("quote", "cancel"):
                    self._qp_rows.append((mode, r))
        except Exception:  # noqa: BLE001
            pass

    def _start_queue_position(self, mode: str | None = None) -> asyncio.Task | None:
        """One background evaluation at a time (skipped if one is still running; its rows wait for the next)."""
        if self._qp_task is not None and not self._qp_task.done():
            return None
        self._qp_task = self._spawn(self.run_queue_position(mode or self.mode))
        return self._qp_task

    async def run_queue_position(self, mode: str | None = None) -> dict:
        """Evaluate (bounded by QUEUE_BUDGET_S in total), then refresh the cached aggregate. Never raises."""
        try:
            res = await asyncio.wait_for(self.evaluate_queue_position(mode or self.mode), timeout=QUEUE_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout: open episodes are observed next pass)
            log.warning("queue-position evaluation stopped: %s", type(e).__name__)
            res = {"error": type(e).__name__}
        await self.refresh_queue_stats()
        return res

    def _qp_allowance(self, now: datetime) -> int:
        day = now.strftime("%Y-%m-%d")
        if day != self._qp_day:
            self._qp_day, self._qp_day_count = day, 0
        return max(0, qp.DAILY_NEW_CAP - self._qp_day_count)

    async def evaluate_queue_position(self, mode: str) -> dict:
        """Journal rows -> new/ended episodes; then (capped) read-only Kalshi reads -> join size, observations,
        fills and outcomes for the open episodes of `mode`. Never raises."""
        now = utcnow()
        rows_by_env: dict[str, list[dict]] = {}
        while self._qp_rows:
            env, row = self._qp_rows.popleft()
            rows_by_env.setdefault(env, []).append(row)
        res: dict = {"new": 0, "closed": 0, "observed": 0, "dropped": 0, "calls": 0}
        try:
            open_list = await asyncio.wait_for(self.store.list_quote_episodes(status="open", limit=qp.MAX_OPEN),
                                               timeout=10)
        except Exception as e:  # noqa: BLE001
            for env, rows in rows_by_env.items():          # keep the rows for the next run (bounded deque)
                for r in rows:
                    self._qp_rows.append((env, r))
            log.warning("queue-position: store read failed: %s", type(e).__name__)
            return {**res, "error": type(e).__name__}
        open_eps = {e["order_id"]: e for e in open_list}
        new_ids: set[str] = set()
        try:
            series = list(self.ms.DEFAULTS["series"])
            for env, rows in rows_by_env.items():
                new, closed, dropped = qp.apply_journal(rows, open_eps, env=env, series_list=series,
                                                        allowance=self._qp_allowance(now), now=now)
                self._qp_day_count += len(new)
                new_ids.update(e["order_id"] for e in new)
                if new:
                    await self._close_times_for_new_episodes(new)
                res["new"] += len(new)
                res["closed"] += len(closed)
                res["dropped"] += dropped
                if new or closed:
                    await asyncio.wait_for(self.store.upsert_quote_episodes(
                        [qp.strip_private(e) for e in new + closed]), timeout=10)
            if res["dropped"]:
                log.warning("queue-position: daily cap reached, %s episodes not tracked", res["dropped"])
            eps = [e for e in open_eps.values() if e.get("env") == mode]
            if not eps:
                return res
            before = {e["order_id"]: repr(qp.strip_private(e)) for e in eps}
            tickers = sorted({e["ticker"] for e in eps})
            fills_since = max(min(e["ts"] for e in eps), now - timedelta(days=qp.FILLS_MAX_DAYS))

            def _account():
                return qp.collect_account(self._tel_kalshi(mode), tickers, fills_since)
            acct = await asyncio.wait_for(self._run_tel(_account), timeout=30)
            res["calls"] += acct["calls"]
            store_fills = None
            if acct["fills"] is None:
                with contextlib.suppress(Exception):
                    store_fills = await asyncio.wait_for(self.store.list_fills(since=fills_since, limit=5000), 5)
            qp.apply_account(eps, acct, now=now, new_ids=new_ids, stop_ids=set(self._stop_cancelled),
                             last_stop_utc=self.last_stop_utc, store_fills=store_fills)
            books, trade_specs = qp.plan_public(eps, new_ids)

            def _public():
                return qp.collect_public(self._tel_public(mode), books, trade_specs)
            if books or trade_specs:
                pub = await asyncio.wait_for(self._run_tel(_public), timeout=60)
            else:
                pub = {"books": {}, "trades": {}, "calls": 0, "errors": []}
            res["calls"] += pub["calls"]
            qp.apply_public(eps, pub, now=now, new_ids=new_ids)
            res["observed"] = sum(1 for e in eps if e.get("status") == "open" and e.get("updated_utc") == now)
            res["closed"] += sum(1 for e in eps if e.get("status") == "closed" and e.get("closed_utc") == now)
            changed = [qp.strip_private(e) for e in eps
                       if e["order_id"] in new_ids or repr(qp.strip_private(e)) != before.get(e["order_id"])]
            if changed:
                await asyncio.wait_for(self.store.upsert_quote_episodes(changed), timeout=10)
            res["written"] = len(changed)
            errs = acct["errors"] + pub["errors"]
            if errs:
                res["errors"] = errs[:10]
            return res
        except Exception as e:  # noqa: BLE001
            log.warning("queue-position evaluation failed: %s", type(e).__name__)
            return {**res, "error": type(e).__name__}

    async def refresh_queue_stats(self, *, days: int = 30) -> dict | None:
        """Compute queue_stats once (overall + per series) and cache it. None if the store read fails.
        Loads only the aggregate's fields (projection) and keeps only the fills it links to (512 MB instance)."""
        now = utcnow()
        mode = self.mode
        try:
            eps = await asyncio.wait_for(self.store.list_quote_episodes(
                since=now - timedelta(days=days), env=mode, limit=60000, fields=qp.AGG_FIELDS), timeout=5)
            fills_by_id: dict = {}
            wanted = {str(e["fill_ids"][0]) for e in eps if e.get("fill_ids")}
            if wanted:
                fills = await asyncio.wait_for(self.store.list_fills(       # S-26: projection + only linked fills
                    since=now - timedelta(days=days + 1), limit=100000, fields=("fill_id", fq.FIELD),
                    fill_ids=sorted(wanted)), timeout=5)
                fills_by_id = {str(f.get("fill_id")): {fq.FIELD: f.get(fq.FIELD)} for f in fills
                               if str(f.get("fill_id")) in wanted}
                del fills
        except Exception as e:  # noqa: BLE001
            log.warning("queue stats aggregate failed: %s", type(e).__name__)
            self.queue_stats_cache = None
            return None
        mine = [e for e in eps if e.get("env") == mode]
        by_series = {ser: qp.aggregate([e for e in mine if e.get("series") == ser], fills_by_id, now=now)
                     for ser in self.ms.DEFAULTS["series"]}
        self.queue_stats_cache = {"mode": mode, "overall": qp.aggregate(mine, fills_by_id, now=now),
                                  "by_series": by_series, "ts": now}
        return self.queue_stats_cache

    def queue_stats(self, series: str | None = None) -> dict | None:
        """Cached queue_stats for the current mode, or None if never computed, the store was down at the last
        refresh, or the mode changed since. Serving it costs no store read."""
        c = self.queue_stats_cache
        if not c or c.get("mode") != self.mode:
            return None
        return c["by_series"].get(series) if series else c["overall"]

    # ---- market close time (read-only; services/closetime.py)
    def _stamp_cached_close_times(self, docs: list[dict], env: str) -> int:
        """close_time from the doc itself or the cache (no Kalshi call) on docs about to be written."""
        n = 0
        try:
            for d in docs:
                if not isinstance(d, dict):
                    continue
                t = ctsvc.doc_ticker(d)
                e = str(d.get("env") or env)
                have = ctsvc.to_utc(d.get(ctsvc.FIELD))
                if have is not None:
                    self.close_times.seed(e, t, have)
                    continue
                d.pop(ctsvc.FIELD, None)
                c = self.close_times.get(e, t) if ctsvc.valid_ticker(t) else None
                if c is not None:
                    d[ctsvc.FIELD] = c
                    n += 1
        except Exception as e:  # noqa: BLE001
            log.warning("close-time stamp failed: %s", type(e).__name__)
        return n

    async def _close_times_for_new_episodes(self, eps: list[dict]) -> None:
        """Set close_time on new episodes before their insert (cache, else at most MAX_FETCH_EPISODES GETs, short
        timeout). Unresolved ones are filled in later by the backfill. Never raises."""
        try:
            wanted = [(e["env"], e["ticker"]) for e in eps if ctsvc.to_utc(e.get(ctsvc.FIELD)) is None]
            if not wanted:
                return
            deadline = time.monotonic() + CLOSE_TIME_INSERT_TIMEOUT_S - 0.5
            found = await asyncio.wait_for(self._ct_resolve(wanted, ctsvc.MAX_FETCH_EPISODES, deadline),
                                           timeout=CLOSE_TIME_INSERT_TIMEOUT_S)
            for e in eps:
                c = found.get((e["env"], e["ticker"]))
                if c is not None and ctsvc.to_utc(e.get(ctsvc.FIELD)) is None:
                    e[ctsvc.FIELD] = c
        except Exception as e:  # noqa: BLE001
            log.warning("close-time lookup for new episodes failed: %s", type(e).__name__)

    # ---- item 14: daily Kalshi reconciliation (services/kalshi_recon.py), read only
    def _recon_due(self, now: datetime) -> str | None:
        """The local date to record if the daily recon is due now, else None. Due once per local day, at or after
        the daily summary time (RECON_DEFAULT_TIME when none is set), right after an ok pass (fresh snapshot)."""
        s = self.alert_settings()
        loc = alertsvc.local_now(s, now)
        today = loc.date().isoformat()
        at = str(s.get("daily_summary_time") or RECON_DEFAULT_TIME)
        if self._recon_day == today or loc.strftime("%H:%M") < at:
            return None
        return today

    def _start_recon(self, mode: str | None = None, now: datetime | None = None) -> asyncio.Task | None:
        """Schedule the daily recon in the background if due. Never raises, never blocks the pass or Stop."""
        try:
            if self._recon_task is not None and not self._recon_task.done():
                return None
            today = self._recon_due(now or utcnow())
            if today is None:
                return None
            self._recon_day = today                      # set first: a slow or failing run never repeats today
            self._recon_task = self._spawn(self.run_recon(mode or self.mode, today, now))
            return self._recon_task
        except Exception as e:  # noqa: BLE001
            log.warning("recon not scheduled: %s", type(e).__name__)
            return None

    async def run_recon(self, mode: str, today: str | None = None, now: datetime | None = None) -> dict | None:
        """One daily recon (the previous local day plus open items), its alert through the alerter, and the
        alerts_state guard (merged). Bounded by RECON_BUDGET_S; Kalshi reads on the telemetry pool (never Stop's).
        Never raises; a store or Kalshi failure only shows in the report or the log."""
        now = now or utcnow()
        report = None
        try:
            tz = self.alert_settings().get("tz") or "UTC"
            report = await asyncio.wait_for(recon.run_daily_recon(
                self.store, self._tel_kalshi, mode, now, tz=tz, run_blocking=self._run_tel), RECON_BUDGET_S)
            alert = recon.recon_alert(report)
            if alert:
                await self.alerter.send(alert["title"], alert["message"], priority=alert.get("priority", "default"))
        except Exception as e:  # noqa: BLE001
            log.warning("daily recon failed: %s", type(e).__name__)
        if today:
            state = {**self._alerts_state(), "recon_day": today}
            self.cloud["alerts_state"] = state
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.store.save_cloud_settings({"alerts_state": dict(state)},
                                                                      by="daily-recon"), 5)
        return report

    def _tel_kalshi(self, mode: str):
        """S-25: telemetry client: the injected factory if one was given (tests), else the short one."""
        f = self.kalshi_factory
        return telemetry_kalshi_factory(mode) if f is default_kalshi_factory else f(mode)

    def _tel_public(self, env: str):
        f = self.public_factory
        return telemetry_public_factory(env) if f is default_public_factory else f(env)

    def _run_tel(self, fn, *args):
        """S-25: run a blocking telemetry read on the dedicated pool (never the default executor Stop uses)."""
        return asyncio.get_running_loop().run_in_executor(self._tel_executor, functools.partial(fn, *args))

    def _ct_factory(self, env: str):
        """Close-time client: the injected public factory if one was given (tests), else the no-retry, 5 s client."""
        f = self.public_factory
        return closetime_public_factory(env) if f is default_public_factory else f(env)

    def _ct_resolve(self, wanted: list, max_fetch: int, deadline: float):
        """closetime.resolve on the dedicated executor (S-31). A timeout cancels it if it hasn't started yet."""
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(self._ct_executor, functools.partial(
            self.close_times.resolve, self._ct_factory, wanted, max_fetch=max_fetch, deadline=deadline))

    def _start_close_time(self, mode: str | None = None) -> asyncio.Task | None:
        """One background backfill at a time (skipped if one is still running)."""
        if self._ct_task is not None and not self._ct_task.done():
            return None
        self._ct_task = self._spawn(self.run_close_time(mode or self.mode))
        return self._ct_task

    async def run_close_time(self, mode: str | None = None) -> dict:
        """Wait (bounded) for the queue evaluation so both share one cache, then backfill within
        CLOSE_TIME_BUDGET_S. Never raises."""
        qt = self._qp_task
        if qt is not None and not qt.done():
            with contextlib.suppress(Exception):
                await asyncio.wait({qt}, timeout=QUEUE_BUDGET_S + 5)
        try:
            return await asyncio.wait_for(self.backfill_close_times(mode or self.mode), timeout=CLOSE_TIME_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout: the rest is filled next pass)
            log.warning("close-time backfill stopped: %s", type(e).__name__)
            return {"error": type(e).__name__}

    async def backfill_close_times(self, mode: str) -> dict:
        """Bounded best-effort backfill of close_time on open episodes, recent fills (maker and taker) and recent
        settlements that lack it. Values already in the store seed the cache first; then at most
        MAX_FETCH_BACKFILL GET /markets/{t} and MAX_BACKFILL_WRITES writes. Never raises."""
        res: dict = {"episodes": 0, "fills": 0, "settlements": 0, "fetches": 0}
        try:
            since = utcnow() - timedelta(days=ctsvc.BACKFILL_DAYS)
            eps = await asyncio.wait_for(self.store.list_quote_episodes(status="open", limit=qp.MAX_OPEN), 10)
            fills = await asyncio.wait_for(self.store.list_fills(
                since=since, limit=2000, fields=("fill_id", "ticker", "market_ticker", "env", "close_time", "ts")), 10)
            try:
                setts = await asyncio.wait_for(self.store.list_settlements(
                    since=since, limit=500, fields=("ticker", "env", "close_time", "ts")), 10)
            except Exception as e:  # noqa: BLE001
                log.warning("close-time: settlements read failed: %s", type(e).__name__)
                setts = []
            groups = (("episodes", eps), ("fills", fills), ("settlements", setts))
            for _, docs in groups:                    # values already in the store cost nothing
                for d in docs:
                    c = ctsvc.to_utc(d.get(ctsvc.FIELD))
                    if c is not None:
                        self.close_times.seed(str(d.get("env") or mode), ctsvc.doc_ticker(d), c)
            todo = [(name, d) for name, docs in groups for d in ctsvc.missing(docs)
                    if ctsvc.valid_ticker(ctsvc.doc_ticker(d))]
            if not todo:
                return res
            wanted = [(str(d.get("env") or mode), ctsvc.doc_ticker(d)) for _, d in todo]
            before = self.close_times.fetches
            deadline = time.monotonic() + max(0.1, CLOSE_TIME_BUDGET_S - 5)
            found = await asyncio.wait_for(self._ct_resolve(wanted, ctsvc.MAX_FETCH_BACKFILL, deadline),
                                           timeout=max(0.2, CLOSE_TIME_BUDGET_S - 3))
            res["fetches"] = self.close_times.fetches - before
            writes = 0
            for name, d in todo:
                if writes >= ctsvc.MAX_BACKFILL_WRITES:
                    break
                c = found.get((str(d.get("env") or mode), ctsvc.doc_ticker(d)))
                if c is None:
                    continue
                try:
                    if name == "episodes":
                        ok = await asyncio.wait_for(self.store.set_quote_episode_close_time(d["order_id"], c), 5)
                    elif name == "fills":
                        ok = await asyncio.wait_for(self.store.set_fill_fields(d["fill_id"], {ctsvc.FIELD: c}), 5)
                    else:
                        ok = await asyncio.wait_for(
                            self.store.set_settlement_fields(d["ticker"], {ctsvc.FIELD: c}), 5)
                except Exception as e:  # noqa: BLE001
                    log.warning("close-time write failed (%s): %s", name, type(e).__name__)
                    continue
                writes += 1
                if ok:
                    res[name] += 1
            res["pending"] = max(0, len(todo) - res["episodes"] - res["fills"] - res["settlements"])
            return res
        except Exception as e:  # noqa: BLE001
            log.warning("close-time backfill failed: %s", type(e).__name__)
            return {**res, "error": type(e).__name__}

    async def pnl(self, *, taker: bool = False) -> dict | None:
        """d7/d30 realised P&L in the current maker mode (taker=True: arbitrage legs). None if no data or error."""
        try:
            return await asyncio.wait_for(pnlsvc.compute(self.store, utcnow(), taker=taker, env=self.mode), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("pnl compute failed: %s", type(e).__name__)
            return None

    async def pnl_pair(self) -> tuple[dict | None, dict | None]:
        """(maker, arbitrage) d7/d30 realised P&L by settlement time in the current mode, from one pair of store
        reads. (None, None) if no data or error. Cached (see PNL_PAIR_*): a fresh value costs nothing; a stale value of
        the same mode is returned at once while ONE shared refresh runs; a value of another mode is never served."""
        env, gen, t = self.mode, self._pnl_gen, self._pnl_clock()
        c = self._pnl_pair_cache
        if c is not None and c[1] == env:
            age = t - c[0]
            if c[2] == gen and 0 <= age < PNL_PAIR_TTL_S:
                return c[3]
            if 0 <= age < PNL_PAIR_MAX_STALE_S:
                self._pnl_pair_refresh(env, gen)      # stale-while-revalidate: this poll does not wait
                return c[3]
        task = self._pnl_pair_refresh(env, gen)
        try:
            return await asyncio.wait_for(asyncio.shield(task), PNL_PAIR_WAIT_S)
        except Exception as e:  # noqa: BLE001   (incl. the wait timeout; the refresh itself keeps running)
            log.warning("pnl compute failed: %s", type(e).__name__)
            return None, None

    def _pnl_pair_refresh(self, env: str, gen: int) -> asyncio.Task:
        """The running refresh for (env, gen), or a new one. Concurrent polls share it (single flight)."""
        task = self._pnl_pair_task
        if task is not None and not task.done() and self._pnl_pair_task_key == (env, gen):
            return task
        task = asyncio.create_task(self._pnl_pair_compute(env, gen))
        task.add_done_callback(_pnl_pair_done)
        self._pnl_pair_task, self._pnl_pair_task_key = task, (env, gen)
        return task

    async def _pnl_pair_compute(self, env: str, gen: int) -> tuple[dict | None, dict | None]:
        """One refresh: the store reads (on the loop, as before), then the windows() maths in a worker thread. The
        result is cached only if the mode is unchanged and no newer value is cached; a failure drops this mode's cached
        value, so the next poll waits for a fresh read and shows null on error exactly as before."""
        t0, now = self._pnl_clock(), utcnow()

        async def run():
            fills, settlements = await pnlsvc.pair_rows(self.store, now)
            if not settlements:
                return None, None
            return await asyncio.to_thread(pnlsvc.pair_from_rows, fills, settlements, now, env=env)
        try:
            value = await asyncio.wait_for(run(), PNL_PAIR_REFRESH_BUDGET_S)
        except BaseException:
            c = self._pnl_pair_cache
            if c is not None and c[1] == env and c[2] <= gen:
                self._pnl_pair_cache = None
            raise
        c = self._pnl_pair_cache
        if env == self.mode and (c is None or c[1] != env or (gen, t0) >= (c[2], c[0])):
            self._pnl_pair_cache = (t0, env, gen, value)
        return value

    # ---- bracket arbitrage
    def _arb_skip_reason(self) -> str | None:
        if not self.settings.runner_enabled:
            return "runner_disabled"
        if self.arb_desired != "running":
            return "stopped"
        if self.arb_kill_switch():
            return "kill_switch"
        if self.arb_lock.locked():
            return "scan_running"
        if self._shutting_down:
            return "shutting_down"
        if not self._fence_ok():
            return "standby"                     # R1: only the lease holder scans (and executes)
        return None

    # ---- shadow mode (read only; docs/SHADOW_CONTRACT.md)
    def shadow_enabled(self) -> bool:
        """Env SHADOW_ENABLED (startup snapshot) AND the cloud setting shadow_enabled."""
        return bool(getattr(self.settings, "shadow_enabled", False)) and self.cloud.get("shadow_enabled") is True

    def _shadow_skip_reason(self) -> str | None:
        """Pure local reads; never takes a lock."""
        if not self.settings.runner_enabled:
            return "runner_disabled"
        if self._shutting_down:
            return "shutting_down"
        if self.role() != "leader":
            return "standby"
        if self._stopping:
            return "stop_running"
        if self._strategy_running or self.running_pass or self._pass_lock.locked():
            return "pass_running"
        if self._shadow_cf is not None and not self._shadow_cf.done():
            return "busy"                       # an abandoned worker is still finishing: never queue behind it
        return None

    async def _shadow_loop(self) -> None:
        await asyncio.sleep(self.poll_minutes() * 30)        # offset by half an interval from the passes
        while True:
            res: dict | None = None
            try:
                res = await self.shadow_cycle()
            except Exception as e:  # noqa: BLE001
                log.error("shadow cycle failed: %s", type(e).__name__)
            await asyncio.sleep(self._shadow_next_sleep_s(res))

    def _shadow_next_sleep_s(self, res: dict | None) -> float:
        """Seconds until the next shadow cycle: the full poll interval after a completed cycle (or a skip that will
        not clear soon, such as disabled), at most SHADOW_RETRY_S after a transient skip (not leader yet, a pass or
        an earlier worker busy, Stop running, an upstream read error) or an exception."""
        full = float(self.poll_minutes() * 60)
        if res is None or (not res.get("ran") and res.get("reason") in SHADOW_TRANSIENT):
            return min(full, float(SHADOW_RETRY_S))
        return full

    def _shadow_sync(self, inp: Any, strategy: Any, deadline: float, cached: bool = False) -> Any:
        md = self.shadow_factory()
        if cached:                                       # variants on: overlapping cadences share public reads
            md = self._shadow_cache.view(md)
        return shadowsvc.run_cycle(md, strategy, inp, deadline=deadline)

    async def _shadow_store(self, coro, timeout: float = shadowsvc.SHADOW_STORE_TIMEOUT_S):
        return await asyncio.wait_for(coro, timeout)

    async def _shadow_compute(self, now: datetime, standin: bool, interval: int = shadowsvc.BASELINE_INTERVAL) -> Any:
        st = self.store
        variants = shadowsvc.variant_intervals(self.cloud)
        k = 1 + len(variants)                            # wave 2: more cadences share the stored episodes
        mine = (lambda eps: [e for e in (eps or []) if shadowsvc.interval_of(e) == interval])
        all_open = list(await self._shadow_store(st.shadow_open_episodes()) or [])
        open_eps = mine(all_open)
        retire = ([e for e in all_open if shadowsvc.interval_of(e) not in (interval, *variants)]
                  if interval == shadowsvc.BASELINE_INTERVAL else [])   # a variant turned off: end its open bids
        # trade reads and settlement do not depend on the cadence: whichever cycle runs drains the shared queues
        unread = await self._shadow_store(st.shadow_ended_unread(shadowsvc.SHADOW_MAX_TRADE_READS + 1))
        unsettled = await self._shadow_store(st.shadow_unsettled(now, shadowsvc.SHADOW_MAX_SETTLE_READS * 10))
        new_today = await self._shadow_store(st.shadow_count_new_since(shadowsvc.day_start(now)))
        held = mine(await self._shadow_store(st.shadow_recent(shadowsvc.SHADOW_HELD_SCAN * k, "ended")))  # F1
        ms = self.ms
        cfg = {**ms.DEFAULTS, **botfiles.public_config(self.config)}
        inp = shadowsvc.CycleInput(series=list(cfg.get("series") or []), run_budget=float(cfg["run_budget"]),
                                   max_order=float(cfg["max_order"]), open_eps=list(open_eps or []),
                                   ended_unread=list(unread or []), unsettled=list(unsettled or []),
                                   new_today=int(new_today or 0), now=now, standin=standin,
                                   held=list(held or []), capital=shadowsvc.capital_of(self.cloud),
                                   max_open_frac=shadowsvc.open_frac_of(
                                       cfg, getattr(self.settings, "max_open_frac", None)),
                                   interval=interval, retire=retire)
        if interval != shadowsvc.BASELINE_INTERVAL:
            inp.new_cap = int(shadowsvc.SHADOW_DAILY_NEW_CAP * shadowsvc.SHADOW_VARIANT_NEW_SHARE)
        elif shadowsvc.arb_enabled() and not standin:    # S3 (env SHADOW_ARB, default off): read-only, own budgets
            inp.arb = shadowsvc.arb_input(arbsvc.current(self.config))
        deadline = time.monotonic() + shadowsvc.SHADOW_BUDGET_S - shadowsvc.DEADLINE_MARGIN_S
        self._shadow_cf = self._shadow_executor.submit(self._shadow_sync, inp, ms, deadline, bool(variants))
        return await asyncio.wrap_future(self._shadow_cf)

    async def _shadow_refresh_summary(self, now: datetime, standin: bool) -> None:
        """SH-2: only the fields summarize() reads, only scored episodes (yes/no result with a fill), capped."""
        st = self.store
        fields = shadowsvc.SUMMARY_FIELDS
        cap, cap_open = shadowsvc.SHADOW_SUMMARY_MAX_ROWS, shadowsvc.SHADOW_SUMMARY_MAX_OPEN
        settled = list(await self._shadow_store(st.shadow_settled(
            now - timedelta(days=shadowsvc.SHADOW_SUMMARY_DAYS), fields=fields, limit=cap, scored_only=True)) or [])
        open_eps = list(await self._shadow_store(st.shadow_open_episodes(fields=fields, limit=cap_open)) or [])
        intervals = shadowsvc.summary_intervals(self.cloud)
        passes = await self._shadow_store(st.shadow_recent_passes(300 * (1 + len(intervals or []))))
        fut = asyncio.get_running_loop().run_in_executor(
            self._shadow_executor, functools.partial(shadowsvc.build_summary, settled + open_eps, list(passes or []),
                                                     now, enabled=True, standin=standin, intervals=intervals))
        summary = await asyncio.wait_for(fut, shadowsvc.SHADOW_BUDGET_S / 3)
        if len(settled) >= cap or len(open_eps) >= cap_open:
            summary["status"]["truncated"] = True
        await shadowsvc.carry_arb(st, summary, now)      # S3: keep the stored arbitrage buckets
        if not self._shadow_leader_ok():
            return                                       # SH-4: lost the lease meanwhile: write nothing
        await self._shadow_store(st.set_shadow_summary(summary))
        self._shadow_summary_utc = now

    def _shadow_leader_ok(self) -> bool:
        """SH-4: still the leader and not shutting down, re-checked right before every shadow write."""
        return self.role() == "leader" and not self._shutting_down

    def _shadow_summary_due(self, now: datetime, pass_doc: dict) -> bool:
        """SH-2: refresh the cached summary when something settled, else at most every SHADOW_SUMMARY_EVERY."""
        last = self._shadow_summary_utc
        return (last is None or bool(pass_doc.get("settled")) or bool(pass_doc.get("voided"))
                or now - last >= shadowsvc.SHADOW_SUMMARY_EVERY)

    async def _shadow_off(self) -> None:
        """Shadow was turned off: end the open episodes (shadow_off, at their last observation). Store only."""
        try:
            open_eps = await self._shadow_store(self.store.shadow_open_episodes())
            docs = shadowsvc.end_all(open_eps or [], "shadow_off", utcnow())
            if docs:
                await self._shadow_store(self.store.shadow_upsert_episodes(docs))
            self._shadow_active = False
        except Exception as e:  # noqa: BLE001
            log.warning("shadow close-out failed: %s", type(e).__name__)

    def _shadow_variant_skip(self, interval: int) -> str | None:
        """2A-3 wave 2 load guard for a variant cadence (pure local reads, never a lock)."""
        if interval not in shadowsvc.variant_intervals(self.cloud):
            return "variant_off"                         # env SHADOW_VARIANTS off or not in shadow_intervals
        if botfiles.is_standin():
            return "standin"
        last = self._shadow_last_duration_s
        if last is not None and last > shadowsvc.SHADOW_VARIANT_LOAD_S:
            return "load"                                # the last shadow pass ran long: let the baseline recover
        return None

    async def shadow_cycle(self, interval: int = shadowsvc.BASELINE_INTERVAL) -> dict:
        """One shadow cycle if allowed. Reads and computes inside SHADOW_BUDGET_S (a timeout or error writes no
        episodes), then writes the episodes in one upsert, the pass doc and the cached summary. Never raises.
        `interval` other than the baseline (10) runs a variant cadence (wave 2): its own episodes and pass doc,
        tagged `interval`; no arbitrage scan and no summary refresh."""
        variant = interval != shadowsvc.BASELINE_INTERVAL
        why = self._shadow_skip_reason()
        if why is None and not self.shadow_enabled():
            why = "disabled"
            if self._shadow_active and not variant:
                await self._shadow_off()
        if why is None and variant:
            why = self._shadow_variant_skip(interval)
        if why is None and self._shadow_cycle_lock.locked():
            why = "busy"                                 # another cadence's cycle is writing: never queue behind it
        if variant:
            self.shadow_variant_state[interval] = {**self.shadow_variant_state.get(interval, {}), "last_reason": why}
        else:
            self.shadow_state["last_reason"] = why
        if why:
            return {"ran": False, "reason": why}
        async with self._shadow_cycle_lock:
            return await self._shadow_cycle_locked(interval)

    async def _shadow_cycle_locked(self, interval: int) -> dict:
        variant = interval != shadowsvc.BASELINE_INTERVAL
        state = (self.shadow_variant_state.setdefault(interval, {"last_cycle_utc": None, "last_error": None})
                 if variant else self.shadow_state)
        now = utcnow()
        t0 = time.monotonic()
        standin = botfiles.is_standin()
        try:
            res = await asyncio.wait_for(self._shadow_compute(now, standin, interval), shadowsvc.SHADOW_BUDGET_S)
        except Exception as e:  # noqa: BLE001   (incl. the budget timeout): nothing half-done is written
            name = type(e).__name__
            state.update(last_cycle_utc=now, last_error=name)
            self._shadow_last_duration_s = round(time.monotonic() - t0, 3)
            log.warning("shadow cycle discarded: %s", name)
            if not self._shadow_leader_ok():
                return {"ran": False, "reason": "standby"}
            fail = {"ts": now, "ok": False, "duration_s": round(time.monotonic() - t0, 3), "markets": 0,
                    "books": 0, "quotes": 0, "new_eps": 0, "ended_eps": 0, "trade_reads": 0, "settled": 0,
                    "truncated": False, "errors": [name]}
            if variant:
                fail["interval"] = interval
            with contextlib.suppress(Exception):
                await self._shadow_store(self.store.add_shadow_pass(fail), 5)
            return {"ran": False, "reason": "error", "error": name}
        if self._shutting_down:
            return {"ran": False, "reason": "shutting_down"}
        if not self._shadow_leader_ok():                 # SH-4: lease lost mid-cycle: no episode or pass writes
            state.update(last_cycle_utc=now, last_error="standby")
            return {"ran": False, "reason": "standby"}
        self._shadow_active = True
        pass_doc = dict(res.pass_doc)
        if variant:
            pass_doc["interval"] = interval
        try:
            if res.upserts:
                await self._shadow_store(self.store.shadow_upsert_episodes(res.upserts))
        except Exception as e:  # noqa: BLE001
            pass_doc["ok"] = False
            pass_doc["errors"] = list(pass_doc.get("errors") or []) + [f"store:{type(e).__name__}"]
        pass_doc["duration_s"] = round(time.monotonic() - t0, 3)
        self._shadow_last_duration_s = pass_doc["duration_s"]
        if self._shadow_leader_ok():
            with contextlib.suppress(Exception):
                await self._shadow_store(self.store.add_shadow_pass(pass_doc), 5)
        if variant:
            state.update(last_cycle_utc=now, last_error=None if pass_doc["ok"] else "partial")
            return {"ran": True, "pass": pass_doc}
        if getattr(res, "arb", None) is not None and self._shadow_leader_ok():
            try:
                await shadowsvc.persist_arb(self.store, res.arb, now)       # S3: daily buckets in the summary doc
            except Exception as e:  # noqa: BLE001
                log.warning("shadow arb persist failed: %s", type(e).__name__)
        if self._shadow_summary_due(now, pass_doc):
            try:
                await self._shadow_refresh_summary(now, standin)
            except Exception as e:  # noqa: BLE001
                log.warning("shadow summary refresh failed: %s", type(e).__name__)
        self.shadow_state.update(last_cycle_utc=now, last_error=None if pass_doc["ok"] else "partial")
        return {"ran": True, "pass": pass_doc}

    async def _shadow_variant_loop(self) -> None:
        """2A-3 wave 2: each variant cadence in cloud shadow_intervals (minus the baseline) runs on its own clock.
        A transient skip (busy, a pass or Stop running, the load guard) retries at the next tick."""
        last: dict[int, float] = {}
        while True:
            await asyncio.sleep(SHADOW_VARIANT_TICK_S)
            try:
                for iv in shadowsvc.variant_intervals(self.cloud):
                    if time.monotonic() - last.get(iv, float("-inf")) < iv * 60:
                        continue
                    res = await self.shadow_cycle(interval=iv)
                    if res.get("ran") or res.get("reason") not in SHADOW_TRANSIENT + ("load",):
                        last[iv] = time.monotonic()
            except Exception as e:  # noqa: BLE001
                log.error("shadow variant cycle failed: %s", type(e).__name__)

    async def _arb_loop(self) -> None:
        while True:
            try:
                await self.arb_scan()
            except Exception as e:  # noqa: BLE001
                log.error("arb loop failed: %s", type(e).__name__)
            try:
                secs = int(self.arb_settings()["arb_poll_seconds"])
            except (TypeError, ValueError, KeyError):
                secs = arbsvc.DEFAULT_POLL_SECONDS
            await asyncio.sleep(max(arbsvc.POLL_MIN, min(arbsvc.POLL_MAX, secs)))

    def _arb_live_ok(self, gen: int) -> bool:
        """Re-checked right before every arb execution (a Stop may land mid-scan)."""
        return (self.settings.runner_enabled and self.arb_desired == "running" and self.arb_mode == "live"
                and gen == self._stop_gen
                and not self._stopping and self.live_allowed() and self.armed("arbitrage")    # item 10
                and not self.arb_kill_switch() and not self.breaker_tripped()
                and not self._shutting_down and self._fence_ok(min_remaining_s=FENCE_MARGIN_S))   # R1 fence

    def _arb_demo_wanted(self) -> bool:
        """Demo-execute is asked for: arb in demo, the maker in demo, and the arb_demo_execute setting on."""
        return (self.arb_mode == "demo" and self.mode == "demo"
                and self.arb_settings().get("arb_demo_execute") is True)

    def _arb_complete_wanted(self) -> bool:
        """H3-B: the arb_complete_legs setting is on (demo-execute only; never consulted for live)."""
        return self.arb_settings().get("arb_complete_legs") is True

    def _arb_demo_ok(self, gen: int) -> bool:
        """Same re-checks as _arb_live_ok, for demo-execute. Never true while the maker or arb is LIVE."""
        return (self.settings.runner_enabled and self.arb_desired == "running" and self._arb_demo_wanted()
                and gen == self._stop_gen and not self._stopping and not self.arb_kill_switch()
                and not self.breaker_tripped()
                and not self._shutting_down and self._fence_ok(min_remaining_s=FENCE_MARGIN_S))   # R1 fence

    @staticmethod
    def _demo_keys_ok() -> bool:
        """Demo keys are set, and they are not the production key id (a key pasted into both fields)."""
        kid, pk = mode_keys("demo")
        prod_kid, _ = mode_keys("live")
        return bool(kid and pk) and kid != prod_kid

    def arb_exec_kind(self) -> str | None:
        """How this scan's opportunities would be handled: "live", "demo-execute", or None (log-only)."""
        if self.arb_mode == "live" and self.live_allowed():
            return "live" if self.armed("arbitrage") else None    # item 10: not armed = log-only
        if self._arb_demo_wanted():
            return "demo-execute"
        return None

    def _arb_execute_sync(self, scanner: Any, op: Any, gen: int, kind: str = "live",
                          budget: dict | None = None) -> str:
        """One opportunity through the gates, then arb_scanner.execute. kind: "live" (prod) or "demo-execute"
        (demo exchange only). `budget` holds this scan's spend and today's spend state (risk gate)."""
        demo = kind == "demo-execute"
        ok_now = self._arb_demo_ok if demo else self._arb_live_ok
        if kind not in ("live", "demo-execute") or not ok_now(gen):
            return "skipped: stopped"
        if (budget or {}).get("abandoned"):
            return "skipped: scan abandoned"            # H3S-2: its results would never be stored or alerted
        owner_blocked = self._exit_blocked.get("demo" if demo else "live")
        if owner_blocked:                               # owner-exit rebuy block: the whole set, never a partial one
            legs = _op_tickers(op)
            if legs is None:
                return "skipped: owner exit block, legs unreadable"
            if legs & owner_blocked:
                return "skipped: owner exit, a market you sold"
        if demo:
            if not self._demo_keys_ok():
                return "skipped: no demo keys"
            client = self.kalshi_factory("demo")
            if client is None:
                return "skipped: no demo keys"
            if not arbsvc.demo_base_ok(client):
                return "skipped: not the demo exchange"       # asserted on the client, not on the mode name
        else:
            client = self.kalshi_factory("live")
            if client is None:
                return "skipped: no prod keys"
        try:
            balance = client.get_balance() or {}
            cash = float(balance.get("balance") or 0) / 100.0
        except Exception as e:  # noqa: BLE001
            return f"skipped: balance {type(e).__name__}"
        try:
            frac = float(self.config.get("max_open_frac") or 0.5)
        except (TypeError, ValueError):
            frac = 0.5
        frac = min(frac, float(self.settings.max_open_frac))
        why = riskgate.shard_block(client, balance, op.cost, _op_tickers(op))
        if why:
            return f"skipped: {why}"
        cap = cash * frac
        if op.cost > cap:
            return f"skipped: cost {op.cost:.2f} > cap {cap:.2f}"
        # account risk gate (services/riskgate.py): ceiling, series cap, scan cap, day cap. Fails closed.
        try:
            body = client.get_positions() if callable(getattr(client, "get_positions", None)) else None
            truncated = isinstance(body, dict) and body.get("truncated") is True
            positions = (body or {}).get("market_positions") if isinstance(body, dict) else None
            by_series = riskgate.exposure_by_series(positions)
            ev_exp = riskgate.exposure_of_event(positions, op.event)
        except Exception:  # noqa: BLE001
            return "skipped: gate positions unreadable"
        if truncated:
            return "skipped: gate positions truncated"     # S2: a partial read understates exposure (fail closed)
        if budget is None or budget.get("day") is None:
            return "skipped: gate day spend unknown"
        cfg = self.arb_settings()
        equity = self._arb_equity_of(kind, cash, sum(by_series.values()))
        caps = arbsvc.effective_caps(cfg, equity)          # item 4 shares (OFF: exactly the dollar caps)
        loss_cap = arbsvc.set_loss_cap(cfg, equity) if _scanner_takes(scanner, "loss_cap") else None
        series = riskgate.series_of(op.event)
        with self._arb_budget_lock:
            day = budget["day"]
            held = budget.get("held")
            if held is None:
                return "skipped: gate held sets unknown"
            contain = budget.get("contain")
            if contain is None:
                return "skipped: gate partial history unknown"
            pz = arbcontain.paused(contain["records"], utcnow()).get(series)
            if pz is not None:
                return f"skipped: series paused until {pz['until_date']} after a contained partial"
            if riskgate.opposite_set_held(op.event, op.kind, held):
                return "skipped: gate opposite set held on event"
            ok, why = riskgate.check_arb(op.cost, series, by_series, cash, frac,
                                         budget["scan"], day["amount"], caps, event_exposure=ev_exp)
            if not ok:
                return f"skipped: gate {why}"
            if not ok_now(gen):
                return "skipped: stopped"
            if budget.get("abandoned"):
                return "skipped: scan abandoned"
            if demo:
                if not (self.mode == "demo" and arbsvc.demo_base_ok(client)):
                    return "skipped: not the demo exchange"
            elif not (live_allowed_settings(self.settings) and all(mode_keys("live"))):
                return "skipped: live not allowed"       # S-19: second live check right before execution
            budget["scan"] += float(op.cost)             # reserved before sending (a partial set still counts)
            day["amount"] = round(day["amount"] + float(op.cost), 6)
        kw: dict = {}
        if demo and self._arb_complete_wanted() and _scanner_can_complete(scanner):
            kw["complete"] = ArbCompletionGate(self, client, op.event, gen, budget, frac)   # H3-B, demo only
        if loss_cap is not None:
            kw["loss_cap"] = loss_cap                    # item 3: None (OFF) is never passed: today's behaviour
        self._arb_set_inflight = {"kind": kind, "event": str(op.event)[:120]}   # L-2: read by the shutdown
        try:
            # arb_scanner trips its own kill switch on an uncontained partial set (not on a contained one)
            out = str(scanner.execute(client, op, **kw))
        except Exception as e:  # noqa: BLE001
            # an order error mid-set may leave a leg filled: legging risk, so trip the arb kill switch
            self._arb_write_kill("legging risk: order error mid-set", op.event, error=type(e).__name__)
            with self._arb_budget_lock:                  # H3S-1: an errored set may hold legs
                budget["held"].setdefault(str(op.event), set()).add(str(op.kind))
            return f"ERROR {type(e).__name__}"
        finally:
            self._arb_set_inflight = None
        try:
            self._arb_after_execute(scanner, op, out, budget, loss_cap)
        except Exception as e:  # noqa: BLE001   (bookkeeping must never hide a result: fail toward the kill switch)
            log.error("arb result handling failed: %s", type(e).__name__)
            if not out.startswith(("FILLED", "skipped")):
                self._arb_write_kill("legging risk: partial result not handled", op.event, error=type(e).__name__)
        self._arb_breaker_note(budget, kind, out, op, cash, by_series)
        return out

    def _arb_breaker_note(self, budget: dict, kind: str, out: str, op: Any, cash: float,
                          by_series: dict) -> None:
        """L1: after a set was sent, queue an equity reading for the breaker from the gate's own read just before the
        set (cash + open exposure; a filled set swaps cash for position value at cost, so equity is unchanged) minus
        a contained partial's realised loss. Uncontained partials and errors are left to the legging kill switch.
        Worker thread; no I/O; never raises."""
        try:
            if not out.startswith("FILLED"):
                note = ((budget.get("notes") or {}).get(id(op)) or {})
                if note.get("type") != "contained":
                    return
                loss = breakersvc._num((note.get("contain") or {}).get("loss"))
                if loss is None or loss < 0:
                    return                                   # unusable loss: never a reading built on bad data
            else:
                loss = 0.0
            eq = float(cash) + float(sum(by_series.values())) - loss
            with self._arb_budget_lock:
                budget.setdefault("breaker", []).append(("live" if kind == "live" else "demo", eq, utcnow()))
        except Exception as e:  # noqa: BLE001
            log.warning("breaker reading after an arbitrage set skipped: %s", type(e).__name__)

    def _arb_write_kill(self, reason: str, event: Any, **extra: Any) -> None:
        """Writes the arb kill switch (legging kind: restart needs the owner's acknowledgement). Never raises."""
        try:
            self.arb_kill_path.parent.mkdir(parents=True, exist_ok=True)
            self.arb_kill_path.write_text(json.dumps({"reason": reason, "event": str(event), **extra,
                                                      "utc": utcnow().isoformat()}), encoding="utf-8")
        except (OSError, TypeError, ValueError):
            pass

    def _arb_after_execute(self, scanner: Any, op: Any, out: str, budget: dict, loss_cap: float | None) -> None:
        """Item 3 and the part-1 follow-ups, after arb_scanner.execute returned `out` (worker thread).
        * skipped: nothing was bought, so this set's scan and day reservation is given back; an "order state
          unconfirmed" skip keeps it, counts the set as held and is alerted (a first leg may have filled unseen).
        * contained partial: pause only its series until the next market day, or trip the global kill switch when
          the rules in services/arbcontain say so. Recorded in the arbitrage log (budget["notes"]).
        * uncontained partial: the scanner wrote the kill switch; it is written here too if missing."""
        res = arbcontain.parse(out, scanner)
        notes = budget.setdefault("notes", {})
        cost = float(op.cost)
        if res["kind"] == "skipped":
            if arbcontain.is_unconfirmed_skip(out):
                with self._arb_budget_lock:
                    budget["held"].setdefault(str(op.event), set()).add(str(op.kind))
                notes[id(op)] = {"type": "unconfirmed"}
                return
            with self._arb_budget_lock:                  # follow-up (a): nothing bought, give the reservation back
                budget["scan"] = max(0.0, budget["scan"] - cost)
                budget["day"]["amount"] = round(max(0.0, budget["day"]["amount"] - cost), 6)
            return
        if out.startswith(riskgate.HELD_PREFIXES):
            with self._arb_budget_lock:
                budget["held"].setdefault(str(op.event), set()).add(str(op.kind))
        if res["kind"] == "contained":
            now = utcnow()
            loss = res["loss"]
            with self._arb_budget_lock:
                contain = budget["contain"]
                why = arbcontain.must_trip(contain["records"], loss, loss_cap, now)
                rec = arbcontain.record(op.event, max(0.0, loss) if isinstance(loss, float) else 0.0, now,
                                        uuid.uuid4().hex, res["how"])
                contain["records"] = arbcontain.prune(arbcontain.merge(contain["records"], [rec]), now)
            if why:
                self._arb_write_kill(f"legging risk: {why}", op.event, loss=loss)
            until = arbcontain.pause_until(now)
            notes[id(op)] = {"type": "contained", "trip": why, "contain": {
                "id": rec["id"], "ts": now, "how": res["how"], "loss": loss, "loss_cap": loss_cap,
                # [ticker, filled] pairs, not a dict: tickers can contain dots, awkward as MongoDB keys
                "series": rec["series"], "fills": [[str(k), v] for k, v in dict(res["fills"] or {}).items()],
                "paused_until": until.isoformat(),
                "paused_until_date": until.astimezone(arbcontain.MARKET_TZ).date().isoformat(),
                "global_kill": why}}
            return
        if res["kind"] in ("partial", "error") and not self.arb_kill_switch():
            self._arb_write_kill("legging risk: partial set (kill file missing)", op.event)

    def _arb_scan_sync(self, cfg: dict, live: Any, gen: int, data_env: str,
                       budget: dict | None = None) -> list[tuple[Any, str]]:
        """live: True/"live" (prod), "demo-execute" (demo exchange), or False/None (log-only)."""
        kind = "live" if live is True else (live if live in ("live", "demo-execute") else None)
        scanner = arbsvc.scanner()
        pub = self.public_factory(data_env)
        if pub is not None:
            pub = ctsvc.RecordingPublic(pub, self.close_times, data_env)   # market close times at no extra call
        # client=None: scan_once itself never executes; execution goes through the gated path above
        ops = scanner.scan_once(pub, None, list(cfg["arb_series"]), float(cfg["arb_max_contracts"]),
                                float(cfg["arb_min_profit"]))
        if kind is not None and budget is None:
            budget = {"scan": 0.0, "day": None}          # no day state: the gate refuses (fail closed)
        return [(op, self._arb_execute_sync(scanner, op, gen, kind, budget) if kind else "log-only") for op in ops]

    async def _arb_day_state(self, kind: str) -> dict | None:
        """Today's (UTC) arb spend for `kind`, in memory. Rebuilt from the store's executed opportunities the first
        time it is needed after a restart or a leadership change (so a deploy never resets it); a rebuild never goes
        below the in-memory amount. None if the store cannot be read (the gate then refuses)."""
        now = utcnow()
        today = now.date().isoformat()
        mark = (self.lease.generation, self.lease.transitions)
        cur = self._arb_day.get(kind)
        if cur is not None and cur["date"] == today and cur["mark"] == mark:
            return cur
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            # S2A1-1: a server-side sum with no row limit (sent sets only), so skip docs can never push them out
            spent = float(await asyncio.wait_for(self.store.arb_spend_since(midnight, kind), 5))
        except Exception as e:  # noqa: BLE001
            log.warning("arb day spend rebuild failed: %s", type(e).__name__)
            return None
        if not math.isfinite(spent) or spent < 0:
            log.warning("arb day spend rebuild returned an unusable value")
            return None
        if cur is not None and cur["date"] == today:
            spent = max(spent, float(cur["amount"]))
        state = {"date": today, "amount": round(spent, 6), "mark": mark}
        self._arb_day[kind] = state
        return state

    async def _arb_held_state(self, kind: str) -> dict | None:
        """{event: {"YES"/"NO"}} of executed (FILLED / PARTIAL) sets of `kind` since 00:00 UTC YESTERDAY (an event
        can span a UTC midnight), in memory. Rebuilt from the store's executed opportunities the first time it is
        needed after a restart, a leadership change or a new UTC day; a same-day rebuild is merged with memory. None if the
        store cannot be read or the read hits its row limit (the opposite-set gate then refuses: fail closed)."""
        now = utcnow()
        today = now.date().isoformat()
        mark = (self.lease.generation, self.lease.transitions)
        cur = self._arb_held.get(kind)
        if cur is not None and cur["date"] == today and cur["mark"] == mark:
            return cur["events"]
        since = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        try:
            docs = await asyncio.wait_for(self.store.list_arb_opportunities(
                since=since, limit=ARB_HELD_READ_MAX, executed_only=True), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("arb held sets rebuild failed: %s", type(e).__name__)
            return None
        if not isinstance(docs, list) or len(docs) >= ARB_HELD_READ_MAX:
            log.warning("arb held sets rebuild unusable (truncated or bad)")
            return None
        events = riskgate.held_sets(docs, kind)
        if cur is not None and cur["date"] == today:        # same day (leadership change): never forget a set
            for ev, kinds in cur["events"].items():
                events.setdefault(ev, set()).update(kinds)
        self._arb_held[kind] = {"date": today, "mark": mark, "events": events}
        return events

    async def _arb_contain_state(self, kind: str) -> dict | None:
        """Item 3: {mark, records} of contained partials of `kind` over the last 48 h, in memory. Rebuilt from the
        stored arbitrage log (docs with a `contain` block) the first time it is needed after a restart or a
        leadership change and merged with memory, so a series pause and the 24 h counts survive a restart. None if
        the store cannot be read or the read hits its row limit (every set is then refused: fail closed)."""
        now = utcnow()
        mark = (self.lease.generation, self.lease.transitions)
        cur = self._arb_contain.get(kind)
        if cur is not None and cur["mark"] == mark:
            with self._arb_budget_lock:
                cur["records"] = arbcontain.prune(cur["records"], now)
            return cur
        try:
            docs = await asyncio.wait_for(self.store.list_arb_opportunities(
                since=now - arbcontain.REBUILD_LOOKBACK, limit=ARB_HELD_READ_MAX, executed_only=True), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("arb partial history rebuild failed: %s", type(e).__name__)
            return None
        if not isinstance(docs, list) or len(docs) >= ARB_HELD_READ_MAX:
            log.warning("arb partial history rebuild unusable (truncated or bad)")
            return None
        recs = arbcontain.records_from_docs(docs, kind)
        cloud = await self._sync_arb_guard(why="contain rebuild")
        if cloud is None:
            return None                                       # pause / kill state unknown: refuse every set
        recs = arbcontain.merge(recs, arbguard.decode_records(cloud.get(arbguard.CLOUD_CONTAIN), kind, now))
        if cur is not None:
            recs = arbcontain.merge(cur["records"], recs)      # never forget a partial seen by this process
        state = {"mark": mark, "records": arbcontain.prune(recs, now)}
        self._arb_contain[kind] = state
        return state

    def arb_contain_status(self) -> dict:
        """Status fields (additive): series paused after a contained partial and the 24 h counts, per kind known to
        this process. Memory only (rebuilt from the store on the first executing scan after a restart). Never
        raises."""
        now = utcnow()
        paused: list[dict] = []
        window: dict[str, dict] = {}
        try:
            for kind, st in list(self._arb_contain.items()):
                recs = list(st.get("records") or [])
                for ser, pz in sorted(arbcontain.paused(recs, now).items()):
                    paused.append({"series": ser, "kind": kind, "until_utc": iso(pz["until_utc"]),
                                   "until_date": pz["until_date"], "event": pz["event"], "loss": pz["loss"]})
                n, loss = arbcontain.window(recs, now)
                window[kind] = {"count": n, "loss": loss}
        except Exception as e:  # noqa: BLE001
            log.warning("arb contain status failed: %s", type(e).__name__)
        return {"paused_series": paused, "contained_24h": window,
                "pause_rule": "a contained partial pauses its series until 00:00 America/New_York"}

    def _arb_skip_persist_ok(self, event: Any, executed: str, now: datetime) -> bool:
        """S2A1-1: a `skipped: ...` result is stored at most once per (event, reason kind) per ARB_SKIP_PERSIST_EVERY,
        so a stale book seen on every scan cannot flood the store (or push real sets out of a rebuild). Everything
        else (log-only, FILLED, PARTIAL, ERROR) is always handed to the store. In memory only, bounded."""
        if not str(executed).startswith("skipped:"):
            return True
        kind = re.sub(r"[-+]?\$?\d[\d.,]*", "#", str(executed))[:120]     # numbers out: one key per reason kind
        key = (str(event)[:80], kind)
        seen = self._arb_skip_seen
        last = seen.get(key)
        if last is not None and now - last < ARB_SKIP_PERSIST_EVERY:
            return False
        if len(seen) >= ARB_SKIP_SEEN_MAX:
            cutoff = now - ARB_SKIP_PERSIST_EVERY
            for k in [k for k, t in seen.items() if t < cutoff]:
                del seen[k]
            while len(seen) >= ARB_SKIP_SEEN_MAX:
                del seen[next(iter(seen))]                   # oldest inserted first
        seen.pop(key, None)
        seen[key] = now
        return True

    async def arb_scan(self) -> dict:
        """One arbitrage scan if arb is on. Log-only unless arb_mode=live AND the env allows live, or demo-execute
        is on in demo (demo exchange only). Every execution passes the account risk gate first."""
        if self.arb_desired == "running" and self.arb_kill_switch():
            await self._arb_tripped()
        why = self._arb_skip_reason()
        if why:
            return {"scanned": False, "reason": why}
        async with self.arb_lock:
            gen = self._stop_gen
            kind = self.arb_exec_kind()
            live = kind == "live"
            data_env = "live" if live else self.mode
            budget = None
            if kind is not None:
                # owner-exit rebuy block: an executing scan refreshes its env's set if no refresh ran lately (the
                # maker may be stopped while arbitrage runs). Bounded; a failure keeps the last known set.
                benv = _env_name(kind)
                tried = self._exit_block_tried.get(benv)
                if self._leader_ready and (tried is None or benv not in self._exit_block_loaded
                                           or time.monotonic() - tried > EXIT_BLOCK_ARB_REFRESH_S):
                    await self.refresh_exit_block(benv, why="arb")
                budget = {"scan": 0.0, "day": await self._arb_day_state(kind),
                          "held": await self._arb_held_state(kind),
                          "contain": await self._arb_contain_state(kind), "notes": {}}
            self.arb_running_scan = True
            try:
                # CA-2: own 1-worker pool. A scan abandoned at the timeout keeps that worker until it ends, so the
                # next scan queues behind it (and times out) instead of taking another thread from the default pool.
                fut = asyncio.get_running_loop().run_in_executor(
                    self._arb_executor, self._arb_scan_sync, self.arb_settings(), kind, gen, data_env, budget)
                results = await asyncio.wait_for(fut, timeout=ARB_SCAN_TIMEOUT_S)
                self.arb_last_error = None
            except BaseException as e:  # noqa: BLE001
                if budget is not None:
                    # H3S-2: the worker thread may keep running; it must start no new set and no completion
                    budget["abandoned"] = True
                if not isinstance(e, Exception):
                    raise
                self.arb_last_error = type(e).__name__
                log.error("arb scan failed: %s", type(e).__name__)
                return {"scanned": False, "reason": "error", "error": type(e).__name__}
            finally:
                self.arb_running_scan = False
                self.arb_last_scan_utc = utcnow()
            self.arb_scans += 1
            self.arb_found += len(results)
            notes = (budget or {}).get("notes") or {}
            if any((n or {}).get("type") == "contained" for n in notes.values()):
                await self._save_arb_contain()
            for op, executed in results:
                doc = arbsvc.opportunity_doc(op, executed, kind or "log-only")
                doc["ts"] = utcnow()
                note = notes.get(id(op)) or {}
                if note.get("type") == "contained":
                    doc["contain"] = dict(note["contain"])        # item 3: legs (doc), loss, pause, kill decision
                self.arb_recent.appendleft(doc)
                stored = self._arb_skip_persist_ok(op.event, executed, doc["ts"])
                if stored:
                    try:
                        await asyncio.wait_for(self.store.add_arb_opportunity(dict(doc)), timeout=5)
                    except Exception as e:  # noqa: BLE001
                        log.error("arb log write failed: %s", type(e).__name__)
                if note.get("type") == "contained":
                    await self._send_legging_alert(op, executed, note)
                elif note.get("type") == "unconfirmed":
                    if stored:                       # at most once per event and reason per hour, like its log row
                        # L-3: keyed per event, so another event's alert is never held back by the grouper
                        await self._send_throttled("Arbitrage order state unconfirmed",
                                                   f"{op.event}: {executed}. A first leg may have filled; check "
                                                   "positions.", priority="default",
                                                   key=f"unconfirmed@{str(op.event)[:80]}")
                elif executed.startswith(("PARTIAL", "ERROR")):
                    await self._send_legging_alert(op, executed, None)
                elif executed.startswith("FILLED"):
                    where = " (demo exchange)" if kind == "demo-execute" else ""
                    done = " (missing legs completed)" if executed.startswith("FILLED (completed)") else ""
                    await self.alerter.send("Arbitrage executed",
                                            f"{op.event} {op.kind} profit ${op.profit}{where}{done}")
            if self.arb_kill_switch() and self.arb_desired == "running":
                await self._arb_tripped()
            for env_name, eq, ts in list((budget or {}).get("breaker") or []):
                # L1: one breaker check per set sent (the first trip stops everything; later ones are no-ops)
                await self._breaker_observe(env_name, eq, ts, source="arbitrage")
            return {"scanned": True, "found": len(results)}

    async def _send_legging_alert(self, op: Any, executed: str, note: dict | None) -> None:
        """Items 5/3: the urgent legging alert (services/alerts.legging_alert) for a contained or an uncontained
        partial set. A contained set whose rules still tripped the global kill switch (e.g. a second partial in 24 h)
        is sent with no loss cap, so the text says the kill switch tripped, plus the reason. Never raises; on any
        failure a plain urgent alert still goes out."""
        try:
            if note is not None:
                c = note.get("contain") or {}
                parsed = {"kind": "contained", "fills": c.get("fills"), "loss": c.get("loss"), "event": op.event}
                trip = note.get("trip")
                alert = alertsvc.legging_alert(parsed, c.get("paused_until_date"), None if trip else c.get("loss_cap"))
                if trip:
                    alert["body"] = f"{alert['body']} Reason: {str(trip)[:120]}."
            else:
                parsed = {**arbcontain.parse(executed), "event": op.event}
                if parsed.get("kind") not in ("partial", "error"):
                    parsed["kind"] = "error" if str(executed).startswith("ERROR") else "partial"
                alert = alertsvc.legging_alert(parsed, None, None)
            await self.alerter.send_alert(alert)
        except Exception as e:  # noqa: BLE001
            log.error("legging alert failed: %s", type(e).__name__)
            with contextlib.suppress(Exception):
                await self.alerter.send("Arbitrage legging risk: arb kill switch tripped",
                                        f"{op.event}: {executed}", priority="urgent")

    def _restore_arb_kill(self, cloud: dict | None) -> bool:
        """Write the local arb kill file back from the persisted legging kill (or from a predecessor's shutdown
        overrun mid-set) when it is missing. True if such a kill is in force. Never raises."""
        cloud = cloud if isinstance(cloud, dict) else {}
        doc = arbguard.normalize_kill(cloud.get(arbguard.CLOUD_KILL))
        if doc is None:
            doc = arbguard.overrun_kill(cloud.get(arbguard.CLOUD_OVERRUN), self.instance_id)
        if doc is None:
            return False
        if arbsvc.kill_reason(self.arb_kill_path) not in ("legging", "unknown"):
            try:
                self.arb_kill_path.parent.mkdir(parents=True, exist_ok=True)
                self.arb_kill_path.write_text(arbguard.kill_file_text(doc), encoding="utf-8")
                log.warning("arb legging kill switch restored from the store")
            except OSError as e:
                log.error("arb kill switch not restored: %s", type(e).__name__)
        return True

    async def _sync_arb_guard(self, *, why: str) -> dict | None:
        """Re-read the persisted arbitrage guard (services/arbguard): restore the legging kill switch, and, as the
        leader, turn a predecessor's shutdown overrun mid-set into a persisted legging kill (urgent alert, marker
        cleared). Returns the cloud doc, or None if it could not be read. Never raises."""
        try:
            cloud = await asyncio.wait_for(self.store.get_cloud_settings(), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("arb guard read failed (%s): %s", why, type(e).__name__)
            return None
        cloud = dict(cloud or {})
        if isinstance(self.cloud, dict):
            for k in (arbguard.CLOUD_CONTAIN, arbguard.CLOUD_KILL, arbguard.CLOUD_OVERRUN):
                self.cloud[k] = cloud.get(k)
        self._breaker_apply_cloud(cloud)                 # L1: a trip (and the marks) survive a leader change
        self._restore_arb_kill(cloud)
        overrun = arbguard.overrun_kill(cloud.get(arbguard.CLOUD_OVERRUN), self.instance_id)
        if overrun is not None and self.lease.role == LEADER:
            upd = {arbguard.CLOUD_OVERRUN: None}
            if arbguard.normalize_kill(cloud.get(arbguard.CLOUD_KILL)) is None:
                upd[arbguard.CLOUD_KILL] = overrun
            try:
                await asyncio.wait_for(self.store.save_cloud_settings(upd, by="overrun-takeover"), 5)
                cloud.update(upd)
                if isinstance(self.cloud, dict):
                    self.cloud.update(upd)
            except Exception as e:  # noqa: BLE001   (the local kill file is already in force)
                log.error("overrun kill not persisted: %s", type(e).__name__)
            with contextlib.suppress(Exception):
                await self.alerter.send(
                    "Arbitrage stopped: kill switch",
                    f"The previous instance shut down while an arbitrage set on {overrun['event'] or '?'} was being "
                    "sent. Check positions; arbitrage stays off until you acknowledge it.", priority="urgent")
        return cloud

    async def _save_arb_kill(self) -> None:
        """Persist the legging kill switch now on disk (Stop's kill persists through the state doc). Never raises."""
        try:
            text = self.arb_kill_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        doc = arbguard.kill_from_file(text)
        if doc is None:
            return
        try:
            await asyncio.wait_for(self.store.save_cloud_settings({arbguard.CLOUD_KILL: doc}, by="arb-kill-switch"), 5)
            if isinstance(self.cloud, dict):
                self.cloud[arbguard.CLOUD_KILL] = doc
        except Exception as e:  # noqa: BLE001
            log.error("arb kill switch not persisted: %s", type(e).__name__)

    async def _save_arb_contain(self) -> None:
        """Persist the contained-partial records (the series pauses) of every kind in memory. Never raises: the
        arbitrage log row is the second copy."""
        now = utcnow()
        with self._arb_budget_lock:
            mem = {k: list(v.get("records") or []) for k, v in self._arb_contain.items()}
        stored = self.cloud.get(arbguard.CLOUD_CONTAIN) if isinstance(self.cloud, dict) else None
        doc = arbguard.contain_doc(mem, stored, now)
        try:
            await asyncio.wait_for(self.store.save_cloud_settings({arbguard.CLOUD_CONTAIN: doc}, by="arb-contain"), 5)
            if isinstance(self.cloud, dict):
                self.cloud[arbguard.CLOUD_CONTAIN] = doc
        except Exception as e:  # noqa: BLE001
            log.error("arb pause not persisted: %s", type(e).__name__)

    async def _arb_tripped(self) -> None:
        """The arb kill switch is on disk (legging) while arb is on: turn arb off and persist it, because Render's
        disk is ephemeral and the file alone would not survive a restart. Never raises."""
        self.arb_desired = "stopped"
        self.arb_mode = "demo"
        reason = arbsvc.kill_reason(self.arb_kill_path)
        await self._save_arb_kill()
        try:
            await asyncio.wait_for(self.store.set_state(by="arb-kill-switch", arb_desired="stopped",
                                                        arb_mode="demo"), timeout=5)
        except Exception as e:  # noqa: BLE001
            log.error("arb stopped not persisted: %s", type(e).__name__)
        with contextlib.suppress(Exception):
            await self.alerter.send("Arbitrage stopped: kill switch", f"reason: {reason}", priority="urgent")

    async def set_arb(self, *, enabled: bool | None, live: bool | None, by: str, ack_legging: bool = False,
                      ack_breaker: bool = False, stop_gen: int | None = None,
                      requested_utc: datetime | None = None) -> dict:
        """Arb on/off and the arb-live switch (the route enforces fresh 2FA and typed LIVE). Store first (fail-safe).
        Raises PermissionError("live_not_allowed" | "arb_legging_kill"), StopInProgress, or the store's error.
        P3-A: `stop_gen` / `requested_utc` are the route's values from before its preflight."""
        gen = self._stop_gen if stop_gen is None else int(stop_gen)
        desired = None if enabled is None else ("running" if enabled else "stopped")
        mode = None if live is None else ("live" if live else "demo")
        if desired == "stopped" and mode is None:
            mode = "demo"            # turning arb off also drops live: re-enabling live needs LIVE + 2FA again
        turning_on =desired == "running" or mode == "live"
        if turning_on and not self.settings.runner_enabled:
            raise RunnerDisabled("runner_disabled")
        if turning_on and (self._stopping or self._stop_writes):
            raise StopInProgress("stop_in_progress")
        if turning_on and gen != self._stop_gen:
            raise StopInProgress("stopped_during_start")
        if mode == "live" and not self.live_allowed():
            raise PermissionError(self.live_block_reason() or "live_not_allowed")
        if mode == "live" and not self.armed("arbitrage"):
            raise PermissionError("arbitrage_not_armed")   # item 10
        stored_kill = arbguard.normalize_kill((self.cloud or {}).get(arbguard.CLOUD_KILL))
        if desired == "running" and (arbsvc.kill_reason(self.arb_kill_path) in ("legging", "unknown")
                                     or stored_kill) and not ack_legging:
            raise PermissionError("arb_legging_kill")    # also when only the persisted copy is left
        if desired is None and mode is None:
            return {"arb_desired": self.arb_desired, "arb_mode": self.arb_mode}
        cleared = False
        if turning_on:
            # L1: refused while the circuit breaker is tripped unless acknowledged (the ack clears it, store first)
            cleared = await self._breaker_gate(ack=ack_breaker, by=by)
            if gen != self._stop_gen or self._stopping or self._stop_writes:
                raise StopInProgress("stopped_during_start")
            await self._no_remote_stop_since(requested_utc, "arb_desired")
            if gen != self._stop_gen or self._stopping or self._stop_writes:
                raise StopInProgress("stopped_during_start")
        if desired == "running" and stored_kill:
            # the acknowledged restart clears the persisted legging kill first (a failure raises: nothing changes)
            await asyncio.wait_for(self.store.save_cloud_settings({arbguard.CLOUD_KILL: None}, by=by), timeout=5)
            self.cloud[arbguard.CLOUD_KILL] = None
        await self.store.set_state(by=by, arb_desired=desired, arb_mode=mode)
        if turning_on and (gen != self._stop_gen or self._stopping):
            # a Stop landed during our write, which may have reached the store after Stop's: re-assert stopped
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.store.set_state(by="stop-wins", arb_desired="stopped",
                                                            arb_mode="demo"), timeout=5)
            raise StopInProgress("stopped_during_start")
        # no await between the check above and these assignments, so a Stop can't interleave
        if mode is not None:
            self.arb_mode = mode
        if desired is not None:
            if desired == "running":
                with contextlib.suppress(FileNotFoundError):
                    self.arb_kill_path.unlink()
            self.arb_desired = desired
        if mode == "live":
            self._spawn(self.alerter.send("Arbitrage LIVE enabled", f"arb_mode=live set by {by}", priority="urgent"))
        return {"arb_desired": self.arb_desired, "arb_mode": self.arb_mode,
                **({"breaker_cleared": True} if cleared else {})}

    def arb_status(self) -> dict:
        return {"state": self.arb_state(), "running": self.arb_running_scan, "kill_switch": self.arb_kill_switch(),
                "kill_reason": arbsvc.kill_reason(self.arb_kill_path), "last_scan_utc": iso(self.arb_last_scan_utc),
                "last_error": self.arb_last_error, "live_allowed": self.live_allowed(), "scans": self.arb_scans,
                "found": self.arb_found, "since_restart_utc": iso(self.started_utc),
                # demo-execute (additive): true while sets would be placed on the DEMO exchange
                "demo_execute": self.arb_state() != "stopped" and self.arb_exec_kind() == "demo-execute",
                # item 3 (additive): series paused after a contained partial, and the 24 h contained counts
                **self.arb_contain_status()}

    # ---- L1 loss/drawdown circuit breaker (services/breaker.py). Nothing here is ever on the Stop path: Stop reads and
    # writes none of it; the breaker only CALLS Stop.
    BREAKER_STORE_TIMEOUT_S = 5.0
    BREAKER_RETRY_FIRST_S = 5.0

    def breaker_settings(self) -> dict:
        return breakersvc.settings_of((self.cloud or {}).get(breakersvc.CLOUD_SETTINGS))

    def breaker_tripped(self) -> bool:
        return bool((self.breaker_state or {}).get("tripped"))

    def breaker_status(self, *, full: bool = False) -> dict:
        fn = breakersvc.status_view if full else breakersvc.short_status
        return fn(self.breaker_settings(), self.breaker_state, readable=self._breaker_loaded,
                  warning=self.breaker_warning, mode=self.mode)

    def _breaker_apply_cloud(self, cloud: dict | None) -> None:
        """Adopt the stored breaker settings and state from a cloud doc that was read successfully (None = the read
        failed: a state never loaded stays unreadable, a loaded one is kept). A trip or mark held only in memory
        (its store write still pending) is kept over the stored copy. Never raises."""
        try:
            if cloud is None:
                if not self._breaker_loaded:
                    self.breaker_warning = "breaker state unreadable (database): checks skipped"
                return
            if isinstance(self.cloud, dict) and cloud is not self.cloud:
                for k in (breakersvc.CLOUD_SETTINGS, breakersvc.CLOUD_STATE):
                    self.cloud[k] = cloud.get(k)
            stored, warns = breakersvc.normalize_state(cloud.get(breakersvc.CLOUD_STATE))
            mem = self.breaker_state or breakersvc.empty_state()
            if self._breaker_loaded and self._breaker_unsaved:
                stored = {"tripped": mem.get("tripped") or stored.get("tripped"),
                          "envs": mem.get("envs") or stored.get("envs") or {}}
            elif mem.get("tripped") and not stored.get("tripped") and self._breaker_unsaved:
                stored = {**stored, "tripped": mem["tripped"]}
            self.breaker_state = stored
            self._breaker_loaded = True
            self.breaker_warning = "; ".join(warns)[:300] or None
        except Exception as e:  # noqa: BLE001
            log.error("breaker state not applied: %s", type(e).__name__)

    async def _breaker_save(self, by: str = "breaker") -> bool:
        """Write the breaker state to the cloud doc. False (logged, memory kept, marked unsaved) on failure."""
        doc = breakersvc.encode_state(self.breaker_state)
        try:
            await asyncio.wait_for(self.store.save_cloud_settings({breakersvc.CLOUD_STATE: doc}, by=by),
                                   self.BREAKER_STORE_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001
            self._breaker_unsaved = True
            log.error("breaker state not persisted: %s", type(e).__name__)
            return False
        if isinstance(self.cloud, dict):
            self.cloud[breakersvc.CLOUD_STATE] = doc
        if breakersvc.encode_state(self.breaker_state) == doc:      # nothing changed during the write
            self._breaker_unsaved = False
        lasts = [breakersvc._parse_ts(d.get("last_utc")) for d in (doc.get("envs") or {}).values()]
        lasts = [t for t in lasts if t is not None]
        self._breaker_saved_utc = max(lasts) if lasts else None
        return True

    def _breaker_ensure_retry(self) -> None:
        try:
            if self._breaker_retry is None or self._breaker_retry.done():
                self._breaker_retry = asyncio.create_task(self._breaker_retry_save())
        except Exception:  # noqa: BLE001
            pass

    async def _breaker_retry_save(self) -> None:
        """A trip whose store write failed is retried (backoff to 300 s) until it lands or is acknowledged, so a
        restart or a new leader still sees it."""
        delay = self.BREAKER_RETRY_FIRST_S
        while self.breaker_tripped() and self._breaker_unsaved:
            await asyncio.sleep(delay)
            if not (self.breaker_tripped() and self._breaker_unsaved):
                return
            if await self._breaker_save():
                log.warning("breaker trip persisted after retry")
                return
            delay = min(delay * 2, 300)

    async def _audit_system(self, action: str, *, ok: bool = True, details: Any = None, user: str = "breaker") -> bool:
        """An audit row written by the runner itself (no request). Bounded; never raises."""
        try:
            doc = {"ts": datetime.now(timezone.utc), "user": user, "action": action, "ok": bool(ok),
                   "details": details, "ip": None, "ua": "runner"}
            await asyncio.wait_for(self.store.add_audit(doc), self.BREAKER_STORE_TIMEOUT_S)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("audit write failed for action=%s: %s", action, type(e).__name__)
            return False

    async def _breaker_after_pass(self, mode: str, pass_equity: tuple | None) -> None:
        """After a maker pass: check the breaker on the pass's own account equity. Never raises."""
        try:
            env = breakersvc.env_of(mode)
            if pass_equity is None or pass_equity[0] != env:
                if self.breaker_settings().get(f"{env}_enabled") is True and not self.breaker_tripped():
                    self.breaker_warning = f"{env}: no account equity in the last pass; check skipped"
                return
            await self._breaker_observe(env, pass_equity[1], pass_equity[2], source="maker")
        except Exception as e:  # noqa: BLE001
            log.error("breaker check after pass failed: %s", type(e).__name__)

    async def _breaker_observe(self, env: str, equity: Any, ts: Any, *, source: str) -> dict | None:
        """One equity reading through the breaker. Returns the trip doc when this reading tripped it. Never raises;
        bad data or an unreadable state skips the check with a warning (never a trip)."""
        try:
            if self.breaker_tripped():
                return None                              # already tripped: no second Stop, alert or audit row
            if not self._breaker_loaded:
                try:
                    cloud = await asyncio.wait_for(self.store.get_cloud_settings(), self.BREAKER_STORE_TIMEOUT_S)
                except Exception as e:  # noqa: BLE001
                    self.breaker_warning = f"breaker state unreadable ({type(e).__name__}): check skipped"
                    return None
                self._breaker_apply_cloud(dict(cloud or {}))
                if self.breaker_tripped():
                    return None
            # B5: the owner's own trades (bounded read-only evidence, telemetry pool; never Stop's pool or lock)
            read = await self._breaker_evidence(env, ts)
            if self.breaker_tripped():
                return None
            res = self._breaker_eval(env, equity, ts, (read or {}).get("evidence"), source)
            confirm: dict | None = None
            if res["trip"]:
                res, confirm = await self._breaker_confirm(env, equity, ts, source, res, (read or {}).get("evidence"))
                if confirm is None:
                    return None                          # tripped by a concurrent reading meanwhile
            # no await since the last tripped check: a concurrent reading (pass vs arbitrage) sees this trip
            self.breaker_state = res["state"]
            self.breaker_warning = res["warning"]
            if res["warning"]:
                log.warning("breaker: %s", res["warning"])
            if res["trip"]:
                self._breaker_unsaved = True
                await self._breaker_trip(res["trip"], confirm=confirm)
            elif res["persist"]:
                await self._breaker_save()
            return res["trip"]
        except Exception as e:  # noqa: BLE001
            log.error("breaker check failed: %s", type(e).__name__)
            return None

    # ---- B5: the breaker ignores the owner's own trades (pure rules in services/breaker.py)
    BREAKER_EVIDENCE_TIMEOUT_S = 8.0
    BREAKER_POSITION_PAGES = 5            # x 1000 positions (settlement_status=all, count_filter=total_traded)
    BREAKER_FILLS_MAX = 100_000
    BREAKER_FILL_FIELDS = ("ticker", "market_ticker", "env", "source", "source_by")

    def _breaker_eval(self, env: str, equity: Any, ts: Any, evidence: dict | None, source: str) -> dict:
        """Pure: ledger update + evaluate on the CURRENT state (no await, so nothing changes in between)."""
        prev = ((self.breaker_state or {}).get("envs") or {}).get(env) or {}
        upd = breakersvc.manual_update(prev.get("manual"), evidence, ts, carry=breakersvc._num(prev.get("last_m")))
        return breakersvc.evaluate(self.breaker_settings(), self.breaker_state, env, equity, ts,
                                   saved_utc=self._breaker_saved_utc, source=source, manual=upd)

    def _read_breaker_kalshi(self, env: str, with_balance: bool) -> dict:
        """Blocking, GET only: (balance and then) every positions page. Raises on a failed read."""
        client = self._tel_kalshi(env)
        if client is None or not callable(getattr(client, "get_positions", None)):
            raise LookupError("not_configured")
        t = utcnow()                                   # before the balance request: later updates count as late
        cash = None
        if with_balance:
            cash = breakersvc._dollars(client.get_balance() or {}, "balance")
        positions: list = []
        cursor, complete = None, False
        for _ in range(self.BREAKER_POSITION_PAGES):
            body = client.get_positions(settlement_status="all", count_filter="total_traded", limit=1000,
                                        cursor=cursor)
            body = body if isinstance(body, dict) else {}
            page = body.get("market_positions") or []
            positions.extend(page)
            if body.get("truncated") is True:
                break
            cursor = body.get("cursor")
            if not cursor or not page:
                complete = True
                break
        account = None
        if with_balance and cash is not None:
            # Security P2-M1: the open cost comes from its OWN open-positions read (count_filter=position, every page),
            # the account snapshot's rule; never from the ledger read above, which also lists exited and settled
            # markets. Truncated or unusable -> no fresh account (the trip is evaluated as before and kept).
            from .services import kalshi_recon as recon
            open_pos, truncated = recon._read_positions(client)
            if not truncated:
                exps = [breakersvc._dollars(p, "market_exposure") if isinstance(p, dict) else None for p in open_pos]
                if all(x is not None for x in exps):
                    account = cash + sum(abs(x) for x in exps)
        return {"t": t, "positions": positions, "complete": complete, "account": account}

    async def _breaker_fills(self, env: str, *, timeout: float = 5.0) -> tuple[list | None, bool]:
        """Stored fills (labels only), cached until the next fills write. (fills, complete)."""
        key = (env, self._pnl_gen)
        hit = getattr(self, "_b5_fills", None)
        if hit and hit[0] == key:
            return hit[1], hit[2]
        rows = await asyncio.wait_for(self.store.list_fills(limit=self.BREAKER_FILLS_MAX,
                                                            fields=self.BREAKER_FILL_FIELDS), timeout)
        complete = len(rows) < self.BREAKER_FILLS_MAX
        self._b5_fills = (key, rows, complete)
        return rows, complete

    async def _breaker_evidence(self, env: str, ts: Any, *, with_balance: bool = False,
                                timeout: float | None = None) -> dict | None:
        """{evidence, account, t} for one reading, or None when Kalshi could not be read. Bounded, read-only, on the
        telemetry pool (never Stop's), outside the pass lock. Never raises. `timeout` (the confirm's second read) bounds
        the Kalshi read and the stored-fills read together."""
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + timeout
        try:
            cf = self._tel_executor.submit(self._read_breaker_kalshi, env, with_balance)
            k = await asyncio.wait_for(asyncio.wrap_future(cf),
                                       self.BREAKER_EVIDENCE_TIMEOUT_S if timeout is None else timeout)
        except Exception as e:  # noqa: BLE001
            log.warning("breaker: own-trade evidence unreadable (%s)", type(e).__name__)
            return None
        try:
            left = 5.0 if end is None else min(5.0, max(0.05, end - loop.time()))    # BC-1
            fills, fills_ok = await self._breaker_fills(env, timeout=left)
        except Exception as e:  # noqa: BLE001
            log.warning("breaker: stored fills unreadable (%s)", type(e).__name__)
            return {"evidence": None, "account": k["account"], "t": k["t"]}
        ev = breakersvc.manual_evidence(k["positions"], fills, env=env,
                                        reading_utc=k["t"] if with_balance else ts,
                                        synced_utc=self.fills_synced_utc(env), complete=k["complete"] and fills_ok)
        return {"evidence": ev, "account": k["account"], "t": k["t"]}

    # ---- the trip confirm (2026-11-28): an own-trade market Kalshi changed after the last fills sync is pending and
    # counts in full, so a reading taken soon after the owner's market settled could trip on the owner's own loss.
    BREAKER_CONFIRM_BUDGET_S = 15.0     # every confirm sync, slack wait and second read: the bound on the added delay
    BREAKER_CONFIRM_SYNC_S = 8.0        # one forced sync waited for (a slower one carries on in the background)
    BREAKER_CONFIRM_POLL_S = 0.05

    async def _breaker_confirm(self, env: str, equity: Any, ts: Any, source: str, res: dict,
                               ev: dict | None) -> tuple[dict, dict | None]:
        """A reading would trip. B5 rule 3 (one fresh, bounded read, then recompute) with a fills sync before it: when
        a non-bot market changed after (or within CLOCK_SLACK before) the last fills sync, one forced, bounded,
        single-flight sync whose start covers that change, then the fresh read. If the fresh read shows such a change
        again, at most one more sync + read inside BREAKER_CONFIRM_BUDGET_S. Anything failing, slow or unreadable
        keeps the trip (the arithmetic is services/breaker.py's, unchanged). Returns (res, confirm info), or
        (res, None) when a concurrent reading tripped the breaker meanwhile. Stop and shutdown never wait on this."""
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        end = t0 + self.BREAKER_CONFIRM_BUDGET_S
        maker = source == "maker"
        info: dict = {"result": "still_over", "syncs": 0, "sync": None, "read": None}

        async def sync_for(evidence: dict | None) -> bool | None:
            need = breakersvc.confirm_need(evidence)
            if need is None:
                return None                              # no sync could change this evidence
            ok, why = await self._breaker_confirm_sync(env, need, end)
            info["syncs"] += 1
            info["sync"] = why
            return ok

        def recompute(fresh: dict | None) -> dict:
            info["read"] = "failed" if fresh is None else "ok"
            if fresh is not None and maker and fresh.get("account") is not None:
                return self._breaker_eval(env, fresh["account"], fresh["t"], fresh.get("evidence"), source)
            if fresh is not None and not maker:
                # the arbitrage reading carries a contained partial's loss the balance may not show yet: only the
                # evidence is refreshed and the reading itself is kept
                return self._breaker_eval(env, equity, ts, fresh.get("evidence"), source)
            return res                                   # a failed read keeps the trip

        synced = await sync_for(ev)
        if self.breaker_tripped():
            return res, None
        fresh = await self._breaker_evidence(env, None if maker else ts, with_balance=maker)
        if self.breaker_tripped():
            return res, None
        res = recompute(fresh)
        if res["trip"] and synced is not False and fresh is not None and fresh.get("evidence") is not None:
            # a change that landed during or just before the first sync (or a first read that was unusable)
            synced2 = await sync_for(fresh.get("evidence"))
            if self.breaker_tripped():
                return res, None
            left = end - loop.time()
            if synced2 and left > self.BREAKER_CONFIRM_POLL_S:
                fresh = await self._breaker_evidence(env, None if maker else ts, with_balance=maker,
                                                     timeout=min(self.BREAKER_EVIDENCE_TIMEOUT_S, left))
                if self.breaker_tripped():
                    return res, None
                res = recompute(fresh)
            elif synced2:
                info["sync"] = "slow"
        if not res["trip"]:
            info["result"] = "cleared"
            log.warning("breaker: a reading over the limit was cleared after a fills sync (own trades confirmed)")
        elif info["sync"] not in (None, "synced"):
            info["result"] = f"sync_{info['sync']}"
        elif info["read"] == "failed" or (maker and fresh is not None and fresh.get("account") is None):
            info["result"] = "read_failed"
        info["ms"] = int((loop.time() - t0) * 1000)
        return res, info

    async def _breaker_confirm_sync(self, env: str, need: datetime, end: float) -> tuple[bool, str]:
        """One forced fills sync of `env` that STARTS at or after `need` (sync_fills stamps its start), finished by
        the monotonic `end`. Waits out the remaining clock slack first (bounded). A sync already in flight may have
        begun too early: it is waited for (polled, no lock waiter can leak) and then our own runs. (ok, why); why is
        synced / slow / in_flight / failed / clock / shutting_down. Never raises."""
        loop = asyncio.get_running_loop()
        busy_seen = False
        try:
            while True:
                if self._shutting_down:
                    return False, "shutting_down"
                left = end - loop.time()
                if left <= 0:
                    return False, "in_flight" if busy_seen else "slow"
                wait = (need - utcnow()).total_seconds() + self.BREAKER_CONFIRM_POLL_S
                if wait > breakersvc.CLOCK_SLACK.total_seconds() + 1.0:
                    return False, "clock"                # Kalshi's time is ahead of ours: cannot confirm in time
                if wait > 0:
                    if wait >= left:
                        return False, "slow"
                    await asyncio.sleep(min(wait, 0.25))     # in steps: a shutdown ends the wait promptly
                    continue
                if self.fills_sync_busy():
                    busy_seen = True
                    await asyncio.sleep(min(self.BREAKER_CONFIRM_POLL_S, left))
                    continue
                task = self._spawn(self.sync_fills(env, force=True, trigger="breaker"))
                done, _ = await asyncio.wait({task}, timeout=min(left, self.BREAKER_CONFIRM_SYNC_S))
                if not done:
                    return False, "slow"
                r = task.result() if not task.cancelled() and task.exception() is None else None
                if (r or {}).get("reason") == "in_flight":
                    busy_seen = True
                    continue                             # another sync started in between: wait for it, then ours
                last = self.fills_synced_utc(env)
                if (r or {}).get("synced") and last is not None and last >= need:
                    return True, "synced"
                return False, "failed"
        except Exception as e:  # noqa: BLE001
            log.warning("breaker: confirm sync failed (%s)", type(e).__name__)
            return False, "failed"

    async def _breaker_trip(self, trip: dict, *, confirm: dict | None = None) -> None:
        """A limit was reached: the full Stop (maker + arbitrage: flags, kill switches, cancel resting bot orders,
        persisted stop), then persist the trip, one urgent `breaker` alert and one `breaker.trip` audit row."""
        log.error("circuit breaker tripped: %s (%s, from %s)", trip.get("reason"), trip.get("env"), trip.get("source"))
        res: dict = {}
        try:
            res = await self.stop(by="breaker")
        except Exception as e:  # noqa: BLE001   (Stop never raises; belt and braces)
            res = {"errors": [f"stop: {type(e).__name__}"]}
        if not await self._breaker_save():
            self._breaker_ensure_retry()
        try:
            await self.alerter.send_alert(breakersvc.alert(trip))
        except Exception as e:  # noqa: BLE001
            log.error("breaker alert failed: %s", type(e).__name__)
            with contextlib.suppress(Exception):
                await self.alerter.send(f"{breakersvc.ALERT_TITLE}: {trip.get('reason')}",
                                        "Trading stopped. Start needs fresh 2FA and the breaker acknowledgement.",
                                        priority="urgent")
        await self._audit_system("breaker.trip", details={
            **breakersvc.audit_details(trip), "confirm": confirm, "cancelled": res.get("cancelled"),
            "stop_errors": [str(x)[:80] for x in (res.get("errors") or [])][:5]})

    async def _breaker_gate(self, *, ack: bool, by: str) -> bool:
        """Start / arbitrage enable: re-read the stored breaker state (another instance may have tripped it). While
        tripped: PermissionError("breaker_tripped") unless `ack`; with it the trip is cleared in the store FIRST and
        the marks re-based (services/breaker.acknowledge). True when a trip was cleared. A store error raises (the
        caller refuses: fail-safe)."""
        cloud = await asyncio.wait_for(self.store.get_cloud_settings(), self.BREAKER_STORE_TIMEOUT_S)
        self._breaker_apply_cloud(dict(cloud or {}))
        if not self.breaker_tripped():
            return False
        if not ack:
            raise PermissionError("breaker_tripped")
        new = breakersvc.acknowledge(self.breaker_state)
        doc = breakersvc.encode_state(new)
        await asyncio.wait_for(self.store.save_cloud_settings({breakersvc.CLOUD_STATE: doc}, by=by),
                               self.BREAKER_STORE_TIMEOUT_S)
        if isinstance(self.cloud, dict):
            self.cloud[breakersvc.CLOUD_STATE] = doc
        self.breaker_state, self._breaker_unsaved = new, False
        self.breaker_warning, self._breaker_saved_utc = None, None
        return True

    # ---- controls
    async def stop(self, by: str) -> dict:
        """Never raises. Stops the maker AND arbitrage.
        1) in-memory flags + stop generation 2) kill switches 3) cancel mm- orders 4) store (retried in the
        background). Nothing before step 3 awaits, touches the store, Kalshi or the network."""
        self._stop_gen += 1          # first statement: an in-flight Start / arb enable sees this and backs off
        self._stopping += 1
        errors: list[str] = []
        cancelled = 0
        try:
            self.desired = "stopped"
            self.arb_desired = "stopped"
            self.arb_mode = "demo"
            self.last_stop_utc = utcnow()          # queue telemetry: orders gone after this were stopped
            stamp = f"stopped by {by} at {utcnow().isoformat()}\n"
            try:
                self.kill_path.parent.mkdir(parents=True, exist_ok=True)
                self.kill_path.write_text(stamp, encoding="utf-8")
            except Exception as e:  # noqa: BLE001
                errors.append(f"kill_switch: {type(e).__name__}")
            try:
                if arbsvc.kill_reason(self.arb_kill_path) is None:     # keep a legging record if one is there
                    self.arb_kill_path.parent.mkdir(parents=True, exist_ok=True)
                    self.arb_kill_path.write_text(stamp, encoding="utf-8")
            except Exception as e:  # noqa: BLE001
                errors.append(f"arb_kill_switch: {type(e).__name__}")
            # P2-H1: the other env (keys set) is cancelled at the same time on its own pool; never awaited here
            cancel_deadline = asyncio.get_running_loop().time() + CANCEL_TIMEOUT_S
            stop_mode = self.mode                 # P4-I2: one mode for this Stop (a switch mid-Stop hides nothing)
            fails_before = self.cancel_failures(stop_mode)
            others = self._start_other_cancels(stop_mode)
            try:
                cancelled = await asyncio.wait_for(self._cancel_in_stop_pool(stop_mode), timeout=CANCEL_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001
                errors.append(f"cancel: {type(e).__name__}")
            failed = self.cancel_failures(stop_mode) - fails_before
            if failed > 0:
                errors.append(f"cancel: {failed} order(s) not cancelled")          # P3-B
            self._stop_pending = True
            # the store write runs as its own task: the response waits for it only briefly (a healthy store lands
            # inside STOP_STORE_WAIT_S, so nothing changes then); a slow one finishes, or hands over to the retry,
            # in the background, and blocks Start until it does
            write = self._spawn(self._persist_stop(by, self._write_stopped))
            with contextlib.suppress(Exception):
                await asyncio.wait({write}, timeout=STOP_STORE_WAIT_S)
            if not write.done():
                errors.append("store: slow (still writing in background)")
            elif not write.cancelled() and write.result():
                errors.append(f"store: {write.result()} (retrying in background)")
            if others:                       # P2-H1: within the same cancel bound, after the store write started
                n_other, other_errors = await self._finish_other_cancels(
                    others, min(cancel_deadline, asyncio.get_running_loop().time() + STOP_OTHER_ENV_WAIT_S))
                cancelled += n_other
                errors.extend(other_errors)
            try:
                log.warning("STOP by %s: cancelled=%s errors=%s", by, cancelled, errors)
                self._spawn(self.alerter.send("Bot stopped", f"by {by}; cancelled {cancelled}; errors {errors}"))
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001   (belt and braces: Stop never raises)
            errors.append(f"stop: {type(e).__name__}")
        finally:
            self._stopping -= 1
        return {"desired": "stopped", "kill_switch": self.kill_switch(), "arb_kill_switch": self.arb_kill_switch(),
                "cancelled": cancelled, "errors": errors,
                # toast fields (UX item 39); same values as above, new names, nothing removed
                "stopped_at": iso(self.last_stop_utc), "orders_cancelled": cancelled}

    async def _persist_stop(self, by: str, write) -> str | None:
        """Stop's own desired=stopped store write, run as a task (see STOP_STORE_WAIT_S). Returns None when it landed,
        else the error type, after logging it (type only, never details) and handing over to the background retry,
        so a failed write is never lost silently. While it is in flight, Start and arbitrage enable are refused."""
        self._stop_writes += 1
        try:
            await asyncio.wait_for(write(by), timeout=STOP_STORE_WRITE_S)
        except asyncio.CancelledError:
            raise                            # shutdown: its own last-chance write (S-59) covers a pending Stop
        except Exception as e:  # noqa: BLE001
            log.error("Stop not persisted yet: %s (retrying in background)", type(e).__name__)
            self._ensure_stop_retry(by)
            return type(e).__name__
        finally:
            self._stop_writes -= 1
        if self.desired == "stopped":          # no await since the write landed
            self._stop_pending = False
            self._stop_persisted = True
        return None

    async def _write_stopped(self, by: str) -> None:
        """One store write that stops both strategies (maker-only on a store without the arb fields)."""
        try:
            doc = await self.store.set_state(by=by, desired="stopped", arb_desired="stopped", arb_mode="demo")
        except TypeError:
            doc = await self.store.set_state(by=by, desired="stopped")
        with contextlib.suppress(Exception):     # P3-A: our own stopped write (a retry of it never blocks a Start)
            self._own_stop_ts = schemas._safe_to_utc((doc or {}).get("updated_utc"))

    def _cancel_in_stop_pool(self, mode: str) -> asyncio.Future:
        """CA-2: _cancel_resting on Stop's dedicated pool (never the default executor). If that pool was already shut
        down (a Stop racing the very end of shutdown), fall back to a one-off thread so the cancel still runs."""
        loop = asyncio.get_running_loop()
        try:
            return loop.run_in_executor(self._stop_executor, self._cancel_resting, mode)
        except RuntimeError:
            fut = loop.create_future()

            def _run() -> None:
                try:
                    n = self._cancel_resting(mode)
                    loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(n))
                except BaseException as e:  # noqa: BLE001
                    loop.call_soon_threadsafe(lambda: fut.done() or fut.set_exception(e))
            threading.Thread(target=_run, name="stop-fallback", daemon=True).start()
            return fut

    def _cancel_resting(self, mode: str) -> int:
        """Cancel every resting BOT order (client id `mm-` or `arb-`) in `mode`; the owner's orders are never touched.
        GET + DELETE only. Returns the number cancelled; a listing failure raises. P3-B: a cancel that fails is
        counted per env (`cancel_failures`); an order Kalshi says is already gone (404) is not a failure."""
        client = self.kalshi_factory(mode)
        if client is None:
            return 0
        n = failed = 0
        for o in client.get_orders(status="resting"):
            if str(o.get("client_order_id", "")).startswith(BOT_ORDER_PREFIXES):
                try:
                    client.cancel_order(o["order_id"], market_ticker=o.get("ticker"))
                    n += 1
                    q = getattr(self, "_stop_cancelled", None)
                    if q is not None:
                        q.append(str(o["order_id"]))      # queue telemetry: outcome "stopped" (in-memory only)
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "status", None) in _CANCEL_GONE_STATUSES:
                        continue                          # filled or cancelled meanwhile: nothing left resting
                    failed += 1
                    log.warning("cancel failed for an order: %s", type(e).__name__)
        if failed:
            with self._cancel_fail_lock:
                self._cancel_failures[mode] = self._cancel_failures.get(mode, 0) + failed
        return n

    def cancel_failures(self, mode: str) -> int:
        with self._cancel_fail_lock:
            return self._cancel_failures.get(mode, 0)

    def _start_other_cancels(self, mode: str) -> dict:
        """P2-H1: start Stop's cancel in every OTHER env that has keys, on its own pool, without waiting. Returns
        {env: (future, failures before) | "error text"}. Never raises; nothing here awaits."""
        out: dict = {}
        try:
            for env in ("demo", "live"):
                if env == mode or not env_has_keys(env):
                    continue                              # no keys: skipped silently
                prev = self._other_cancel.get(env)
                if prev is not None and not prev.done():
                    out[env] = "previous cancel still running"
                    continue
                before = self.cancel_failures(env)
                try:
                    fut = asyncio.get_running_loop().run_in_executor(self._stop_other_executor,
                                                                     self._cancel_resting, env)
                except RuntimeError:                      # pool shut down (end of shutdown): skip, say so
                    out[env] = "not started (shutting down)"
                    continue
                self._other_cancel[env] = fut
                out[env] = (fut, before)
        except Exception as e:  # noqa: BLE001
            out["?"] = type(e).__name__
        return out

    def _late_other_cancel(self, env: str, fut: Any, before: int) -> None:
        """An other-env cancel that outlived Stop's reply: log the outcome, alert if it did not fully succeed."""
        try:
            exc = None if fut.cancelled() else fut.exception()
            nf = self.cancel_failures(env) - before
            if exc is None and nf <= 0 and not fut.cancelled():
                log.warning("Stop: %s cancel finished late: cancelled=%s", env, fut.result())
                return
            why = type(exc).__name__ if exc is not None else (f"{nf} order(s) not cancelled" if nf > 0 else "cancelled")
            log.error("Stop: %s cancel did not complete: %s", env, why)
            self._spawn(self.alerter.send(f"Stop: {env} orders may still rest",
                                          f"Cancelling bot orders in {env} did not complete ({why}). Check Kalshi "
                                          "for resting orders.", priority="urgent"))
        except Exception:  # noqa: BLE001
            pass

    async def _finish_other_cancels(self, started: dict, deadline: float) -> tuple[int, list[str]]:
        """Wait for the other-env cancels until `deadline` (loop time). (cancelled, errors naming the env). A cancel
        still running at the deadline keeps running in the background and is reported. Never raises."""
        n, errors = 0, []
        try:
            futs = {env: v for env, v in started.items() if isinstance(v, tuple)}
            for env, v in started.items():
                if not isinstance(v, tuple):
                    errors.append(f"cancel ({env}): {v}")
            if futs:
                loop = asyncio.get_running_loop()
                await asyncio.wait([f for f, _ in futs.values()], timeout=max(0.05, deadline - loop.time()))
            for env, (fut, before) in futs.items():
                if not fut.done():
                    errors.append(f"cancel ({env}): timed out (still trying)")
                    fut.add_done_callback(lambda f, e=env, b=before: self._late_other_cancel(e, f, b))
                    continue
                if fut.exception() is not None:
                    errors.append(f"cancel ({env}): {type(fut.exception()).__name__}")
                    continue
                n += int(fut.result() or 0)
                nf = self.cancel_failures(env) - before
                if nf > 0:
                    errors.append(f"cancel ({env}): {nf} order(s) not cancelled")
        except Exception as e:  # noqa: BLE001
            errors.append(f"cancel (other env): {type(e).__name__}")
        return n, errors

    def _ensure_stop_retry(self, by: str) -> None:
        try:
            if self._state_retry is None or self._state_retry.done():
                self._state_retry = asyncio.create_task(self._retry_stopped(by))
        except Exception:  # noqa: BLE001
            pass

    RETRY_FIRST_DELAY = 5

    async def _retry_stopped(self, by: str) -> None:
        """Retries the desired=stopped store write forever (backoff to 300 s) until it lands or Start wins."""
        delay = self.RETRY_FIRST_DELAY
        while self.desired == "stopped":
            await asyncio.sleep(delay)
            if self.desired != "stopped":
                return
            try:
                await asyncio.wait_for(self._write_stopped(by), timeout=10)
                self._stop_pending = False
                self._stop_persisted = True
                log.warning("Stop persisted to store after retry")
                return
            except Exception:  # noqa: BLE001
                delay = min(delay * 2, 300)

    def stop_generation(self) -> int:
        """P3-A: read by a route BEFORE any await (preflight) and passed back in, so a Stop at any point after that,
        even one that has already finished, refuses the Start / arbitrage enable / switch to live."""
        return int(self._stop_gen)

    async def _no_remote_stop_since(self, since: datetime | None, field: str = "desired") -> None:
        """P3-A (another instance): refuse when the store says stopped by a write newer than `since` (a Stop the
        other instance took while this request was in flight). A store error raises (the caller refuses)."""
        if since is None:
            return
        st = await asyncio.wait_for(self.store.get_state(), 5)
        ts = schemas._safe_to_utc((st or {}).get("updated_utc"))
        since_ms = since.replace(microsecond=since.microsecond // 1000 * 1000)     # the store keeps milliseconds
        if ts is not None and ts == getattr(self, "_own_stop_ts", None):
            return                       # this process's own Stop (e.g. its delayed retry): this instance saw it
        if (st or {}).get(field) == "stopped" and ts is not None and ts >= since_ms:
            raise StopInProgress("stopped_during_start")

    async def start_trading(self, by: str, *, ack_breaker: bool = False, stop_gen: int | None = None,
                            requested_utc: datetime | None = None) -> dict:
        """Removes the kill switch and sets desired=running (store first: fail-safe).
        Stop always wins a race: if a Stop is running, or one ran while the store write was in flight, the start is
        refused (StopInProgress) and stopped is re-asserted in the store. Arbitrage is not started by this.
        L1: while the circuit breaker is tripped, PermissionError("breaker_tripped") unless `ack_breaker` (then the
        trip is cleared first); the result says `breaker_cleared`."""
        if not self.settings.runner_enabled:
            raise RunnerDisabled("runner_disabled")
        if self.mode == "live" and botfiles.is_standin():
            # never start real-money trading on the public stand-in (mode is normally demo here: LIVE is refused
            # by set_mode and never restored after a restart; this is the belt-and-braces check)
            raise PermissionError("strategy_not_installed")
        if self.mode == "live" and not self.armed("maker"):
            raise PermissionError("maker_not_armed")       # item 10: arm the maker first (Arming page, fresh 2FA)
        gen = self._stop_gen if stop_gen is None else int(stop_gen)   # P3-A: the route's value from before preflight
        if gen != self._stop_gen:
            raise StopInProgress("stopped_during_start")
        if self._stopping or self._stop_writes:      # a Stop, or its store write, is still in flight: Stop wins
            raise StopInProgress("stop_in_progress")
        # reload the config from the store (the owner may have fixed it since the last load). A config that still
        # fails validation keeps the bot stopped with the reason; a good one clears a stale "invalid config" error.
        # Stop never goes through here.
        if not await self._load_config():
            raise ConfigInvalid(f"invalid_config: {self.last_error or 'stored config failed validation'}"[:400])
        if isinstance(self.last_error, str) and self.last_error.startswith(INVALID_CONFIG_PREFIXES):
            self.last_error = None
        if gen != self._stop_gen or self._stopping or self._stop_writes:
            raise StopInProgress("stopped_during_start")
        cleared = await self._breaker_gate(ack=ack_breaker, by=by)     # L1; refuses while tripped without the ack
        if gen != self._stop_gen or self._stopping or self._stop_writes:
            raise StopInProgress("stopped_during_start")
        await self._no_remote_stop_since(requested_utc)                 # P3-A: a Stop taken by another instance
        if gen != self._stop_gen or self._stopping or self._stop_writes:
            raise StopInProgress("stopped_during_start")
        kw ={"arb_desired": "stopped"} if self.arb_desired == "stopped" else {}   # keep the store's arb state honest
        try:
            await self.store.set_state(by=by, desired="running", **kw)
        except TypeError:
            await self.store.set_state(by=by, desired="running")
        if gen != self._stop_gen or self._stopping:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._write_stopped("stop-wins"), timeout=5)
            raise StopInProgress("stopped_during_start")
        # from here to the return there is no await, so a Stop cannot interleave
        self._start_epoch += 1
        self._stop_persisted = False       # the store now says running: a later kill file is a real Stop again
        if self._state_retry is not None and not self._state_retry.done():
            self._state_retry.cancel()     # the store now says running; a late stopped-retry must not override
        self._stop_pending = False
        with contextlib.suppress(FileNotFoundError):
            self.kill_path.unlink()
        self.desired = "running"
        self.store_ok = True
        return {"desired": "running", **({"breaker_cleared": True} if cleared else {})}

    async def set_mode(self, mode: str, by: str, *, stop_gen: int | None = None) -> dict:
        if mode not in ("demo", "live"):
            raise ValueError("mode must be demo or live")
        if mode == "live" and not self.live_allowed():
            raise PermissionError(self.live_block_reason() or "live_not_allowed")
        if mode == "live" and stop_gen is not None and int(stop_gen) != self._stop_gen:
            raise StopInProgress("stopped_during_start")   # P3-A: a Stop during the live recheck
        await self.store.set_state(by=by, mode=mode)
        self.mode = mode
        if mode == "live":
            await self.alerter.send("LIVE trading enabled", f"mode=live set by {by}", priority="urgent")
        return {"mode": mode}

    async def apply_config(self, cfg: dict) -> None:
        """Writes a config the API already validated. Re-validated here too (S-12); raises ValueError([msgs])."""
        cfg = botfiles.validate_stored(cfg, self.settings)
        botfiles.write_config_file(self.config_path, cfg)
        self.config = botfiles.public_config(cfg)

    async def run_monitor(self, by: str) -> dict:
        """CA-2: single-flight. A run while another is in progress returns {"error": "monitor_running"} at once
        (the route answers 409) instead of parking another thread behind it."""
        if self._monitor_running:
            return {"summary": None, "error": "monitor_running"}
        self._monitor_running = True      # set before the first await: no second run can slip in
        try:
            return await self._run_monitor(by)
        finally:
            self._monitor_running = False

    async def _run_monitor(self, by: str) -> dict:
        mon = botfiles.monitor()
        before = botfiles.read_config_file(self.config_path)
        summary: dict = {}
        try:
            def _go():
                buf = io.StringIO()
                with kalshi_env(self.mode), contextlib.redirect_stdout(buf):
                    mon.main(["--apply"])
                return buf.getvalue()
            self.logs.add(await asyncio.get_running_loop().run_in_executor(self._monitor_executor, _go))
            logs_dir = Path(mon.LOGS)
            with contextlib.suppress(OSError, ValueError):
                summary = json.loads((logs_dir / "monitor_summary.json").read_text(encoding="utf-8"))
            report = None
            with contextlib.suppress(OSError):
                report = (logs_dir / "monitor_report.txt").read_text(encoding="utf-8")
            if self.kill_switch() and self.desired == "running":
                # maker_monitor --apply created MAKER_KILL_SWITCH (every market confidently losing). Make it a
                # real Stop (persisted, orders cancelled), since the file alone is lost on Render restarts.
                await self.stop(by="monitor")
            doc = {"ts": utcnow(), "by": by, "summary": summary, "report_text": report}
            await self.store.add_monitor_summary(doc)
            self.last_monitor_utc = doc["ts"]
            after = botfiles.read_config_file(self.config_path)
            if after and after != before:
                try:
                    after = botfiles.validate_stored(after, self.settings)          # S-12
                except ValueError as ve:
                    if before:
                        botfiles.write_config_file(self.config_path, before)
                    msgs = ve.args[0] if ve.args and isinstance(ve.args[0], list) else [str(ve)]
                    await self._invalid_config_stop("monitor wrote an invalid config (reverted)", msgs)
                    return {"summary": summary, "error": "invalid_config"}
                await self.store.save_config(after, before=before, by="monitor")
                self.config = after
                await self.alerter.send("Monitor changed config", str(summary.get("applied", "")))
            return {"summary": summary}
        except Exception as e:  # noqa: BLE001
            log.error("monitor failed: %s", e)
            await self.alerter.send("Monitor failed", f"{type(e).__name__}: {e}")
            self.last_monitor_utc = utcnow()      # don't retry every pass
            return {"summary": summary or None, "error": f"{type(e).__name__}"}

    # ---- item 10: per-strategy LIVE arming (services/arming.py). Stop never reads or writes any of this.
    def armed(self, strategy: str) -> bool:
        return isinstance(self.arming, dict) and self.arming.get(strategy) is True

    def _apply_arming(self, raw: Any) -> None:
        a = armsvc.normalize(raw)
        for s in self._disarm_pending:
            a[s] = False
        self.arming = a

    def _arming_doc(self) -> dict:
        doc = {s: self.armed(s) for s in armsvc.STRATEGIES}
        doc.update({"updated": self.arming.get("updated"), "by": self.arming.get("by")})
        return doc

    async def _sync_arming_from_store(self) -> None:
        """Leader: adopt a disarm another instance wrote to the store (never an arm: that is only read at startup).
        One bounded read, only while something is armed. Never raises."""
        if not any(self.armed(s) for s in armsvc.STRATEGIES):
            return
        try:
            cs = await asyncio.wait_for(self.store.get_cloud_settings(), 5)
        except Exception as e:  # noqa: BLE001
            log.warning("arming sync failed: %s", type(e).__name__)
            return
        stored = armsvc.normalize((cs or {}).get(armsvc.CLOUD_KEY))
        for s in armsvc.STRATEGIES:
            if self.armed(s) and not stored[s]:
                self.arming = {**self.arming, s: False, "updated": stored["updated"], "by": stored["by"]}
                log.warning("%s disarmed in the store (by %s): adopted", s, (stored["by"] or "?")[:64])

    def disarm_generation(self, strategy: str) -> int:
        """M-1: bumped by every disarm of `strategy`. The arming route reads it BEFORE its preflight and passes it to
        set_armed, so a disarm at any point after that refuses the arm."""
        return int(self._disarm_gen.get(armsvc.check_strategy(strategy), 0))

    async def _stored_arming(self) -> dict:
        cs = await asyncio.wait_for(self.store.get_cloud_settings(), 5)
        return armsvc.normalize((cs or {}).get(armsvc.CLOUD_KEY))

    def _arming_alert(self, title: str, body: str, priority: str, key: str) -> None:
        """L-3: arming alerts carry a per-send group key, so a repeat (a second disarm) is never held back."""
        with contextlib.suppress(Exception):
            self._spawn(self._send_throttled(title, body, priority=priority, key=key))

    async def set_armed(self, strategy: str, armed: bool, *, by: str, disarm_gen: int | None = None) -> dict:
        """Arm or disarm one strategy for LIVE (the route has already checked fresh 2FA and the preflight).

        M-1 (security review 2B): every store write of the arming doc is serialized by `_arming_lock` and is a
        read-modify-write of the LATEST stored doc that changes only this strategy's flag.
        * Arm: refused (PermissionError "disarmed_meanwhile") when this strategy was disarmed since `disarm_gen`
          (the route's value from before its preflight), checked under the lock before the write and again after
          it; a disarm that landed during the write gets a compensating "not armed" write. Memory changes only for
          this strategy and only after the write. A store error raises: nothing is armed.
        * Disarm: in force in memory at once (before any lock or await), the maker's resting LIVE mm- orders are
          cancelled on Stop's pool (single-flight) while the store write waits for the lock. A failed write leaves
          the flag disarmed here (re-applied over later reads). Never raises (ValueError for a bad name)."""
        s = armsvc.check_strategy(strategy)
        who = str(by or "user")[:armsvc.BY_MAX]
        now = iso(utcnow())
        if armed:
            gen0 = self.disarm_generation(s) if disarm_gen is None else int(disarm_gen)
            if not self.settings.runner_enabled:
                raise RunnerDisabled("runner_disabled")
            if not self.live_allowed():
                raise PermissionError(self.live_block_reason() or "live_not_allowed")
            async with self._arming_lock:
                if self.disarm_generation(s) != gen0:
                    raise PermissionError("disarmed_meanwhile")
                stored = await self._stored_arming()            # raises: not armed (fail safe)
                doc = {x: (stored[x] and x not in self._disarm_pending) for x in armsvc.STRATEGIES}
                doc.update({s: True, "updated": now, "by": who})
                await asyncio.wait_for(self.store.save_cloud_settings({armsvc.CLOUD_KEY: doc}, by=who), 5)
                if self.disarm_generation(s) != gen0:           # a disarm landed during our write: undo ours
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(self.store.save_cloud_settings(
                            {armsvc.CLOUD_KEY: {**doc, s: False, "by": "disarm-wins"}}, by="disarm-wins"), 5)
                    raise PermissionError("disarmed_meanwhile")
                self._disarm_pending.discard(s)
                self.arming = {**self.arming, s: True, "updated": now, "by": who}
            self._arming_alert(f"{s.capitalize()} armed for LIVE", f"{s} may trade in live mode; armed by {who}",
                               "urgent", f"arming@{s}@{now}")
            return {"strategy": s, "armed": self.armed(s), "persisted": True, "cancelled": 0, "errors": []}
        # ---- disarm: memory first, no await before this point
        self._disarm_gen[s] = self.disarm_generation(s) + 1
        gen = self._disarm_gen[s]
        self._disarm_pending.add(s)
        self.arming = {**self.arming, s: False, "updated": now, "by": who}
        errors: list[str] = []
        cancel = None
        if s == "maker" and (self.mode == "live" or env_has_keys("live")):
            # P2-H1: also after a switch to demo, live maker orders may still rest; disarm removes them
            # the same cancel Stop makes (Stop's own pool, bounded); arbitrage sets are immediate-or-cancel.
            # Single-flight: repeated disarms never hold more than one of Stop's workers, so Stop is never slowed.
            if self._disarm_cancel is None or self._disarm_cancel.done():
                self._disarm_cancel = asyncio.ensure_future(
                    self._best_effort_cancel("live", f"maker disarmed by {who}"))
                cancel = self._disarm_cancel
            else:
                errors.append("cancel: already running")
        persisted = False
        try:
            async with self._arming_lock:                       # behind an in-flight arm (bounded); memory is set
                try:
                    stored = await self._stored_arming()
                except Exception:  # noqa: BLE001   (write what this process knows; this flag is False either way)
                    stored = armsvc.normalize(self._arming_doc())
                doc = {x: (stored[x] and x not in self._disarm_pending) for x in armsvc.STRATEGIES}
                doc.update({s: False, "updated": now, "by": who})
                await asyncio.wait_for(self.store.save_cloud_settings({armsvc.CLOUD_KEY: doc}, by=who), 5)
                if self.disarm_generation(s) == gen:
                    self._disarm_pending.discard(s)
                persisted = True
        except Exception as e:  # noqa: BLE001
            errors.append(f"store: {type(e).__name__} (disarmed in this process)")
            log.error("disarm not persisted: %s", type(e).__name__)
        cancelled = 0
        if cancel is not None:
            with contextlib.suppress(Exception):
                cancelled = await asyncio.shield(cancel)
        self._arming_alert(f"{s.capitalize()} disarmed",
                           f"{s} will not trade in live mode; disarmed by {who}; cancelled {cancelled}"
                           + (f"; errors {errors}" if errors else ""), "high", f"arming@{s}@{now}@{gen}")
        return {"strategy": s, "armed": False, "persisted": persisted, "cancelled": cancelled, "errors": errors}

    def status(self) -> dict:
        if self.fills_sync_busy():
            self._check_fills_stuck()                # L-1: a stuck fetch shows as fills_sync.error = "stuck"
        return {"running_pass": self.running_pass, "last_run_utc": iso(self.last_run_utc),
                "last_error": self.last_error, "next_due_utc": iso(self.next_due_utc()),
                "kill_switch": self.kill_switch(), "desired": self.desired, "mode": self.mode,
                "live_allowed": self.live_allowed(), "live_block_reason": self.live_block_reason(),
                "arb": {"state": self.arb_state(), "last_scan_utc": iso(self.arb_last_scan_utc)},
                "fills_sync": {"last_utc": iso(self.fills_synced_utc(self.mode)),
                               "error": self._fills_err.get("live" if self.mode == "live" else "demo"),
                               # B3 (additive): a sync running now, and what started the last one
                               "in_flight": self.fills_sync_busy(), "trigger": self.fills_sync_trigger},
                # last pass's write-path summary (additive): cancel/place failures, paused, capped series
                "write_report": self.last_write_report,
                # item 10 (additive): per-strategy LIVE arming
                "arming": {"maker": self.armed("maker"), "arbitrage": self.armed("arbitrage")},
                # L1 (additive): circuit breaker summary; the full view is GET /api/breaker
                "breaker": self.breaker_status(),
                # early exits (additive): markets the bot will not rebuy in the current mode (owner sold its contracts)
                "exit_blocked": self.exit_blocked(),
                # R4 version handshake + R1 lease (additive fields)
                **ver.handshake(), **self.lease_status(), "instance_id": self.instance_id}
