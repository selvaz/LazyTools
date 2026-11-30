"""Default provider menu for the LazyTools MCP server.

The mapping below is the server's "menu": a stable id → factory for each
provider `lazytools-mcp` can serve. Each factory takes a single
``allow_write`` flag:

* ``allow_write=False`` (the default) constructs the provider in its
  **read-only** shape — ``DataHubTools()`` without ``allow_refresh``,
  ``RegimeTools(allow_write=False)`` — which never even *emit* their write
  tools.
* ``allow_write=True`` constructs the **write-enabled** shape, so the
  mutating tools (datahub refresh/register, regime fit/persist/delete) are
  emitted. This is the CLI's ``--allow-unsafe`` path; there is no MCP
  confirmation gating, so it is strictly opt-in.

Providers whose optional extra is missing still construct here — expansion
in :func:`.server.expand_tools` is what skips them, so the menu stays
declarative and import-light.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable
from typing import Any

from lazytools.connectors.web.cache import WebCachePathError


def _data_home() -> str:
    """Per-user directory for LazyTools-owned SQLite stores / artifacts.

    Overridable with ``LAZYTOOLS_DATA_DIR``; defaults to ``~/.lazytools``.
    This only computes the path — it never creates the directory, so merely
    listing the (read-only) provider menu never touches the filesystem. Callers
    that actually write create it under an ``allow_write`` branch.
    """
    return os.environ.get("LAZYTOOLS_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".lazytools")


#: id → factory(allow_write, *, data_source=None) returning a ToolProvider.
#: Order here is the order tools are listed to the client. Read-only by
#: default; a factory only emits write tools when called with
#: ``allow_write=True``.
PROVIDER_FACTORIES: dict[str, Callable[..., Any]] = {}


#: The only providers ``lazytools-orchestration-mcp`` mounts, in listing order.
ORCHESTRATION_PROVIDERS: tuple[str, ...] = (
    "code_bridge",
    "code_review",
    "claude_review",
    "code_sessions",
    "codemap",
    "projects",
    "fleet",
    "dispatch",
    "knowledge",
    "pr",
)


def _register(provider_id: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def deco(factory: Callable[..., Any]) -> Callable[..., Any]:
        PROVIDER_FACTORIES[provider_id] = factory
        return factory

    return deco


@_register("codemap")
def _codemap(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Read-only issue-text search and repository maps from RepoMap."""
    from lazytools.codemap import RepoMapTools

    source = data_source or {}
    return RepoMapTools(root=source.get("code_root"), cache_dir=source.get("codemap_cache_dir"))


@_register("studio")
def _studio(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Published LazyStudio agents (execution requires ``--allow-unsafe``)."""
    from lazytools.mcp_server.studio import StudioTools

    return StudioTools(allow_run=allow_write)


@_register("datahub")
def _datahub(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """market-data-hub discovery / resolution / financial facts.

    ``allow_write`` enables ``allow_refresh`` (the on-demand ingestion
    writers ``datahub_ensure_*`` and ``datahub_register_listing``).
    """
    from lazytools.connectors.datahub import DataHubTools
    from lazytools.connectors.datahub.backend import MarketDataHubBackend

    db_path = (data_source or {}).get("path")
    if db_path:
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    backend = MarketDataHubBackend(db_path=db_path) if db_path else None
    return DataHubTools(backend=backend, allow_refresh=allow_write)


@_register("statistical")
def _statistical(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Volatility, correlation, outliers and regression over hub series (read-only)."""
    from lazytools.statistical_analysis import StatisticalAnalysisTools

    return StatisticalAnalysisTools(db_path=(data_source or {}).get("path"))  # no write surface


@_register("econ_calendar")
def _econ_calendar(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """The economic release calendar in market-data-hub (read-only).

    No write surface at all, so ``allow_write`` is accepted and ignored: the
    calendar is written by the ingestion job, and a tool that let an agent
    edit a published figure would defeat the point of recording who published
    it.
    """
    from lazytools.connectors.econ_calendar import EconCalendarTools

    return EconCalendarTools(db_path=(data_source or {}).get("path"))


@_register("earnings_calendar")
def _earnings_calendar(allow_write: bool = False, *,
                       data_source: dict[str, Any] | None = None) -> Any:
    """The corporate earnings calendar in market-data-hub (read-only).

    Written by its ingestion job, like the economic calendar, so there is no
    write surface and ``allow_write`` is accepted and ignored.
    """
    from lazytools.connectors.earnings_calendar import EarningsCalendarTools

    return EarningsCalendarTools(db_path=(data_source or {}).get("path"))


@_register("cftc_cot")
def _cftc_cot(allow_write: bool = False, *,
             data_source: dict[str, Any] | None = None) -> Any:
    """CFTC Commitments of Traders positioning (TFF + Legacy) in market-data-hub.

    Written by the hub's ingestion job, like the economic/earnings calendars,
    so there is no write surface and ``allow_write`` is accepted and ignored.
    """
    from lazytools.connectors.cftc_cot import CFTCPositioningTools

    return CFTCPositioningTools(db_path=(data_source or {}).get("path"))


@_register("treasury_fiscal")
def _treasury_fiscal(allow_write: bool = False, *,
                     data_source: dict[str, Any] | None = None) -> Any:
    """U.S. Treasury Fiscal Data (cash balance, debt, auctions) in market-data-hub.

    Written by the hub's ingestion job, like the economic/earnings calendars,
    so there is no write surface and ``allow_write`` is accepted and ignored.
    """
    from lazytools.connectors.treasury_fiscal import TreasuryFiscalTools

    return TreasuryFiscalTools(db_path=(data_source or {}).get("path"))


@_register("alfred")
def _alfred(allow_write: bool = False, *,
           data_source: dict[str, Any] | None = None) -> Any:
    """ALFRED, FRED's point-in-time view: what a series said on a past date.

    Reads FRED live rather than a warehoused copy. Vintage data is asked for
    one series and one date at a time, when a backtest reaches a decision
    point -- it is not a series anyone sweeps daily, so ingesting it would
    mean choosing in advance which series and which vintages might be wanted.
    Asking at call time has no such guess in it.

    No write surface at all, so ``allow_write`` is accepted and ignored.
    Needs ``FRED_API_KEY``, resolved lazily: the provider constructs without
    it and only a call fails. One environment knob, same convention as the
    other live connectors: ``LAZYTOOLS_ALFRED_MAX_CALLS`` (default 200,
    ``0`` to remove the guard).
    """
    from lazytools.connectors.alfred import ALFREDTools

    raw = os.environ.get("LAZYTOOLS_ALFRED_MAX_CALLS", "200")
    try:
        budget: int | None = int(raw)
    except ValueError:
        budget = 200
    if budget is not None and budget <= 0:
        budget = None
    return ALFREDTools(max_calls=budget)


@_register("tradingview")
def _tradingview(allow_write: bool = False, *,
                 data_source: dict[str, Any] | None = None) -> Any:
    """The live TradingView screener: breadth, ranked screens, fund snapshots.

    The only provider on this menu that reads a third-party service in real
    time instead of a database this project owns. It has no write surface —
    the endpoint has none, and nothing here persists — so ``allow_write`` is
    accepted and ignored.

    Two environment knobs, because the sensible budget for a long-lived MCP
    server is not the sensible budget for one agent: ``LAZYTOOLS_TV_MARKET``
    (default ``america``) and ``LAZYTOOLS_TV_MAX_CALLS`` (default 500 here,
    ``0`` to remove the guard).
    """
    from lazytools.connectors.tradingview import TradingViewTools

    raw = os.environ.get("LAZYTOOLS_TV_MAX_CALLS", "500")
    try:
        budget: int | None = int(raw)
    except ValueError:
        budget = 500
    if budget is not None and budget <= 0:
        budget = None
    return TradingViewTools(
        market=os.environ.get("LAZYTOOLS_TV_MARKET", "america"), max_calls=budget
    )


@_register("polymarket")
def _polymarket(allow_write: bool = False, *,
                data_source: dict[str, Any] | None = None) -> Any:
    """Polymarket's public Gamma (catalog) + CLOB (order book) read endpoints.

    Public and keyless, like ``tradingview``: no write surface at all (order
    placement needs a wallet signature this connector does not carry), so
    ``allow_write`` is accepted and ignored.

    One environment knob, same convention as ``tradingview``:
    ``LAZYTOOLS_POLYMARKET_MAX_CALLS`` (default 200 here, ``0`` to remove the
    guard).
    """
    from lazytools.connectors.polymarket import PolymarketTools

    raw = os.environ.get("LAZYTOOLS_POLYMARKET_MAX_CALLS", "200")
    try:
        budget: int | None = int(raw)
    except ValueError:
        budget = 200
    if budget is not None and budget <= 0:
        budget = None
    return PolymarketTools(max_calls=budget)


@_register("gleif")
def _gleif(allow_write: bool = False, *,
           data_source: dict[str, Any] | None = None) -> Any:
    """GLEIF's public, keyless LEI (legal-entity identifier) lookup API.

    Public and keyless, like ``polymarket``/``tradingview``: no write
    surface at all (this is a read-only reference lookup, not something an
    agent could meaningfully write to), so ``allow_write`` is accepted and
    ignored.

    One environment knob, same convention as ``polymarket``:
    ``LAZYTOOLS_GLEIF_MAX_CALLS`` (default 200 here, ``0`` to remove the
    guard).
    """
    from lazytools.connectors.gleif import GLEIFTools

    raw = os.environ.get("LAZYTOOLS_GLEIF_MAX_CALLS", "200")
    try:
        budget: int | None = int(raw)
    except ValueError:
        budget = 200
    if budget is not None and budget <= 0:
        budget = None
    return GLEIFTools(max_calls=budget)


@_register("manifold")
def _manifold(allow_write: bool = False, *,
              data_source: dict[str, Any] | None = None) -> Any:
    """Manifold Markets' public, keyless prediction-market read endpoints.

    A second prediction-market connector alongside ``polymarket``: mostly
    play-money, so its probabilities are a crowd-forecast signal rather than
    Polymarket's real-money price. No write surface at all (placing a bet
    needs an API key and account this connector does not carry), so
    ``allow_write`` is accepted and ignored.

    One environment knob, same convention as ``polymarket``:
    ``LAZYTOOLS_MANIFOLD_MAX_CALLS`` (default 200 here, ``0`` to remove the
    guard).
    """
    from lazytools.connectors.manifold import ManifoldTools

    raw = os.environ.get("LAZYTOOLS_MANIFOLD_MAX_CALLS", "200")
    try:
        budget: int | None = int(raw)
    except ValueError:
        budget = 200
    if budget is not None and budget <= 0:
        budget = None
    return ManifoldTools(max_calls=budget)


@_register("regimes")
def _regimes(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """HMM / Markov-switching regimes (needs lazystats[regimes]).

    ``allow_write`` enables the fitting / persistence / deletion tools.
    """
    from lazytools.connectors.regimes import RegimeTools

    return RegimeTools(
        allow_write=allow_write,
        db_path=_regime_db_path(data_source),
        market_data_path=(data_source or {}).get("path"),
    )


def _regime_db_path(data_source: dict[str, Any] | None) -> str:
    """The one depot path used by BOTH the ``regimes`` provider and the
    ``report`` provider's ``regimes:`` figure resolver -- previously each
    computed its own default independently (this function had its own
    explicit/env/default chain, ``_regimes`` above had none at all and just
    let ``RegimeTools`` fall through to ITS OWN chain), a dormant version of
    the exact bug that made a freshly-generated regime plot resolve as "not
    found" elsewhere in this codebase. Delegates to lazystats' canonical
    resolver so there is exactly one such chain in the whole ecosystem.

    ``report`` must keep working even when lazystats isn't installed (it only
    needs a path string for figure resolution, not the regimes package itself)
    -- falls back to the same env/default chain lazystats' resolver uses when
    the import is unavailable.
    """
    explicit = (data_source or {}).get("regime_db_path")
    try:
        from lazystats.regimes import resolve_depot_path
    except ImportError:
        if explicit:
            return explicit
        env = os.environ.get("LAZYTOOLS_REGIME_DB")
        if env:
            return env
        return os.path.join(_data_home(), "regime_depot.db")
    return resolve_depot_path(explicit)


@_register("report")
def _report(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """LazyReport — deterministic memo rendering ("LazyReport").

    Always emits the pure renderers (``render_memo``, ``render_memo_html``);
    figures resolve from the regime depot (``regimes:``), on-demand
    market-data-hub charts (``chart:``), or a local file (``file:``).
    ``allow_write`` additionally sandboxes a ``reports/`` directory under the
    data home and emits the persisting tools (``save_memo_html``,
    ``save_memo_markdown`` from ``ReportTools``, ``save_report`` from
    ``ReportFiles``) so a rendered report can be written to disk and then
    handed to an outbound tool (e.g. ``telegram_send_document``); dropped in
    read-only server mode by the name guard, same as the other writers.

    Returns a *list* of two providers in write mode — the same
    ``[ReportTools(artifacts=..., files=files), files]`` shape
    ``lazytools.skills`` already uses to wire an agent's report tools, so
    ``save_report`` (a distinct tool on ``ReportFiles`` itself, not merged
    into ``ReportTools``) is reachable without a name collision. See
    :func:`default_providers`, which flattens a list-returning factory.
    """
    from lazytools.report import ReportFiles, ReportTools, ecosystem_resolvers

    reports_dir = os.path.join(_data_home(), "reports")
    resolvers = ecosystem_resolvers(
        regimes_db=_regime_db_path(data_source),
        datahub_db_path=(data_source or {}).get("path"),
        file_base_dir=reports_dir,
    )
    if not allow_write:
        return ReportTools(artifacts=resolvers)
    os.makedirs(reports_dir, exist_ok=True)
    files = ReportFiles(base_dir=reports_dir)
    return [ReportTools(artifacts=resolvers, files=files), files]


@_register("web")
def _web(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """LazyCrawler search / crawl / get-page as tools (needs the [web] extra).

    Smart-mode (content="smart") extraction runs an LLM via LazyBridge. The
    provider is inferred from the model string; on this deployment DeepSeek is
    the configured provider, so the crawler's default OpenAI ``gpt-4o-mini`` is
    overridden here. Override the model with ``LAZYTOOLS_WEB_MODEL``. The
    matching provider key (e.g. ``DEEPSEEK_API_KEY``) must be present in the
    server's environment or every smart-mode page fails with ``llm_error``;
    the zero-token ``*_ml`` presets need no key.

    **Interactive isolation (opt-in).** With ``LAZYTOOLS_WEB_CACHE_DB`` unset
    (or no ``web_cache_db`` key in ``--config``) nothing changes: the crawler
    reads *and writes* ``LAZYCRAWLER_NEWS_DB``, which is what production
    agents rely on. When it is set, the fetch tools write to a separate
    disposable cache (``none`` = keep nothing; empty/``default`` =
    ``~/.lazytools/web_cache.sqlite``) and the production store is opened
    read-only; see :mod:`lazytools.connectors.web.cache`. A cache path that
    aliases the production store raises ``WebCachePathError`` (not skipped).
    """
    from lazycrawler import CrawlerDB, CrawlerTools, DBConfig, LLMConfig
    from lazycrawler.config import resolve_news_db_path

    from lazytools.connectors.web import WebTools
    from lazytools.connectors.web.cache import build_interactive_crawler_tools, web_cache_requested

    model = os.environ.get("LAZYTOOLS_WEB_MODEL", "deepseek-v4-flash")
    cache_override = (data_source or {}).get("web_cache_db")
    if web_cache_requested(cache_override):
        return WebTools(
            provider=build_interactive_crawler_tools(
                web_cache_db=cache_override,
                news_db=(data_source or {}).get("news_db_path"),
                llm_cfg=LLMConfig(model=model),
            )
        )
    # A dedicated ``news_db_path`` key -- NOT the shared ``path`` key every
    # other provider here uses for the market-data-hub db, which this is
    # unrelated to. Reusing "path" would mean a single --config JSON setting
    # it for the datahub/statistical/regimes/fin providers silently redirects
    # the crawler's cache at the wrong file too.
    # Explicit data_source override, else LazyCrawler's own canonical resolver
    # (LAZYCRAWLER_NEWS_DB env, the same one its setup_first_run.ps1 persists)
    # -- not a second, independent env-var chain. CrawlerTools itself now
    # warns (never silently) if this still resolves to nothing and it falls
    # back to ":memory:".
    db_path = (data_source or {}).get("news_db_path") or resolve_news_db_path()
    if db_path:
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    db = CrawlerDB(DBConfig(db_path=db_path)) if db_path else None
    provider = CrawlerTools(db=db, llm_cfg=LLMConfig(model=model))
    return WebTools(provider=provider)


@_register("fin")
def _fin(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """LazyPortfolio hierarchical (V2) optimizer + walk-forward backtest.

    Two providers share one data backend:

    * ``PortfolioOptimizationTools`` — ``portfolio_optimizer_*``, a single flat
      node over market-data-hub returns. Stateless: no persisted store, unlike
      the removed Skfolio-direct engine this replaced. Emits all its tools
      regardless of ``allow_write``. Run / backtest are pure computations and
      persist nothing; the server's conservative name guard still keeps these
      potentially expensive calls off its default surface.
    * ``PortfolioTreeTools`` — ``portfolio_tree_*``, the full node-tree
      (parent/child hierarchies, per-node proxies, flat/forward/
      forward_backward modes), persisted through the same shared store Tree
      Studio (LazyPortfolio's local visual editor) reads and writes — a tree
      built via one is immediately visible in the other. Gates its own
      mutating tools (save/delete/estimate/backtest) at construction via
      ``allow_write``, on top of the name guard.

    Needs the ``lazyportfolio`` package; if that is missing the server skips
    this provider (each ``as_tools()`` raises and expansion is per-provider).
    """
    from lazyportfolio import MarketDataHubOptimizationBackend

    from lazytools.connectors.fin.tools import PortfolioOptimizationTools
    from lazytools.connectors.fin.tree_tools import PortfolioTreeTools

    backend = MarketDataHubOptimizationBackend(db_path=(data_source or {}).get("path"))
    return [
        PortfolioOptimizationTools(backend=backend),
        PortfolioTreeTools(
            backend=backend,
            # This provider's own single allow_write switch still maps onto
            # all three of PortfolioTreeTools' privileges together -- the
            # split (docs/node-advisor-operational-plan.md §7.2) exists so a
            # *different* caller (NodeAdvisorReadTools) can grant none of
            # them, not to change this general-purpose provider's behavior.
            allow_compute=allow_write,
            allow_persist=allow_write,
            allow_delete=allow_write,
            store_path=(data_source or {}).get("tree_store_db"),
        ),
    ]


@_register("optimizer_agent")
def _optimizer_agent(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """LLM specialist agent over the ``fin`` tool surface, exposed as ONE MCP tool.

    Unlike every other provider here, this constructs a ``lazybridge.Agent`` —
    ``expand_tools`` wraps any ``_is_lazy_agent`` object into a single tool
    (``portfolio-optimizer-specialist``) taking one ``task: str`` argument;
    calling it runs the agent's own internal tool loop and returns only its
    final text. That is a real LLM call (cost, non-determinism, its own
    multi-step tool sequencing a per-name safety net can't inspect from
    outside) — qualitatively different from this server's other, deterministic
    tools. So unlike ``fin`` itself, this provider is **opt-in only**: it
    raises (skipped by :func:`default_providers`'s existing broad except,
    same as a missing optional dependency) unless ``allow_write=True``, and
    again if the configured model's API key isn't set.

    Model: ``LAZYTOOLS_OPTIMIZER_AGENT_MODEL``, default ``deepseek-v4-flash``
    (needs ``DEEPSEEK_API_KEY`` — same convention as the ``web`` provider).
    """
    if not allow_write:
        raise RuntimeError("optimizer_agent is opt-in only: pass allow_write=True (--allow-unsafe).")
    model = os.environ.get("LAZYTOOLS_OPTIMIZER_AGENT_MODEL", "deepseek-v4-flash")
    if model.startswith("deepseek") and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError("optimizer_agent needs DEEPSEEK_API_KEY for its default model; skipped.")

    from lazybridge import LLMEngine
    from lazyportfolio import MarketDataHubOptimizationBackend

    from lazytools.connectors.datahub import DataHubTools
    from lazytools.connectors.fin.optimizer_agent import (
        OPTIMIZER_SPECIALIST_SYSTEM,
        optimizer_specialist,
    )
    from lazytools.connectors.fin.tools import PortfolioOptimizationTools
    from lazytools.connectors.fin.tree_tools import PortfolioTreeTools

    backend = MarketDataHubOptimizationBackend(db_path=(data_source or {}).get("path"))
    tools: list[Any] = [
        DataHubTools(),
        PortfolioOptimizationTools(backend=backend),
        PortfolioTreeTools(
            backend=backend,
            allow_compute=True,
            allow_persist=True,
            allow_delete=True,
            store_path=(data_source or {}).get("tree_store_db"),
        ),
    ]
    engine = LLMEngine(model, system=OPTIMIZER_SPECIALIST_SYSTEM, max_tool_calls_per_turn=16)
    return optimizer_specialist(engine, tools=tools)


@_register("report_agent")
def _report_agent(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """LLM specialist agent over the ``report`` tool surface, one MCP tool.

    Same opt-in gating and rationale as ``optimizer_agent``. Deliberately
    narrow tool list — render/save only (``ReportTools``/``ReportFiles``,
    same ``ecosystem_resolvers``/shared ``reports/`` directory as the
    ``report`` provider) — no direct ``datahub_*``/``statistical_*``/
    ``regime_*`` access; the caller supplies the content to structure.

    Model: ``LAZYTOOLS_REPORT_AGENT_MODEL``, default ``deepseek-v4-flash``
    (needs ``DEEPSEEK_API_KEY``).
    """
    if not allow_write:
        raise RuntimeError("report_agent is opt-in only: pass allow_write=True (--allow-unsafe).")
    model = os.environ.get("LAZYTOOLS_REPORT_AGENT_MODEL", "deepseek-v4-flash")
    if model.startswith("deepseek") and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError("report_agent needs DEEPSEEK_API_KEY for its default model; skipped.")

    from lazybridge import LLMEngine

    from lazytools.report import (
        REPORT_SPECIALIST_SYSTEM,
        ReportFiles,
        ReportTools,
        ecosystem_resolvers,
        report_specialist,
    )

    reports_dir = os.path.join(_data_home(), "reports")
    os.makedirs(reports_dir, exist_ok=True)
    resolvers = ecosystem_resolvers(
        regimes_db=_regime_db_path(data_source),
        datahub_db_path=(data_source or {}).get("path"),
        file_base_dir=reports_dir,
    )
    tools: list[Any] = [ReportTools(artifacts=resolvers, files=ReportFiles(base_dir=reports_dir))]
    engine = LLMEngine(model, system=REPORT_SPECIALIST_SYSTEM, max_tool_calls_per_turn=16)
    return report_specialist(engine, tools=tools)


@_register("stats_agents")
def _stats_agents(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Expose the statistical specialists and supervisor as MCP tools.

    Same opt-in gating and rationale as ``optimizer_agent``/``report_agent``:
    these construct real ``lazybridge.Agent`` instances (LLM calls, cost,
    non-determinism), so they must be entirely absent unless BOTH
    ``allow_write=True`` AND the configured model's API key are present —
    never just present-but-limited.

    Model: ``LAZYTOOLS_STATS_AGENT_MODEL``, default ``deepseek-v4-flash``
    (needs ``DEEPSEEK_API_KEY``).
    """
    if not allow_write:
        raise RuntimeError("stats_agents is opt-in only: pass allow_write=True (--allow-unsafe).")
    model = os.environ.get("LAZYTOOLS_STATS_AGENT_MODEL", "deepseek-v4-flash")
    if model.startswith("deepseek") and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError("stats_agents needs DEEPSEEK_API_KEY for its default model; skipped.")

    from lazytools.skills.stats_agents import (
        regime_analyst,
        regression_analyst,
        stats_supervisor,
        volatility_correlation_analyst,
    )

    specialists = [
        volatility_correlation_analyst(model=model),
        regime_analyst(model=model, allow_write=allow_write),
        regression_analyst(model=model),
    ]
    return [
        *specialists,
        stats_supervisor(
            model=model,
            specialists=specialists,
            regime_allow_write=allow_write,
        ),
    ]


@_register("calendar_agent")
def _calendar_agent(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Expose the macro calendar specialist as an MCP tool.

    Same opt-in gating as the other agent providers: this constructs a real
    ``lazybridge.Agent`` -- LLM calls, cost, non-determinism -- so it is
    entirely absent unless BOTH ``allow_write=True`` AND the model's API key
    are present, never present-but-limited.

    The agent itself only reads. ``allow_write`` gates it because running an
    LLM is the side effect, not because the calendar could be changed.

    Model: ``LAZYTOOLS_CALENDAR_AGENT_MODEL``, default ``deepseek-v4-flash``
    with medium thinking (needs ``DEEPSEEK_API_KEY``).
    """
    if not allow_write:
        raise RuntimeError(
            "calendar_agent is opt-in only: pass allow_write=True (--allow-unsafe).")
    model = os.environ.get("LAZYTOOLS_CALENDAR_AGENT_MODEL", "deepseek-v4-flash")
    if model.startswith("deepseek") and not os.environ.get("DEEPSEEK_API_KEY"):
        raise RuntimeError(
            "calendar_agent needs DEEPSEEK_API_KEY for its default model; skipped.")

    from lazytools.skills.calendar_agent import macro_calendar_analyst

    return macro_calendar_analyst(model=model, db_path=(data_source or {}).get("path"))


#: Provider ids whose tools the two ``*_ask`` consultants receive as their
#: own toolset — the read-only compute/discovery surface of this server.
#: Deliberately excluded: ``regimes`` (its import alone costs ~8 s at server
#: start, and the consultants are built at startup), the agent providers and
#: messaging/report (each call is a side effect), and the two code_review
#: providers themselves (recursion).
_CONSULTANT_PROVIDER_IDS = ("web", "datahub", "statistical", "fin", "econ_calendar")

#: Compute tools are on ``UNSAFE_TOOL_PATTERNS`` because they spend real
#: resources on the *default deterministic* MCP surface — but a consultant is
#: an LLM turn already, and running the optimizer is precisely what it is
#: consulted for. So its filter keeps the writers/senders barred and lets
#: the compute names through.
_CONSULTANT_COMPUTE_ALLOWED = ("optimizer_run", "optimizer_backtest", "tree_estimate", "tree_backtest")


def _consultant_toolset(data_source: dict[str, Any] | None = None) -> list[Any]:
    """The read-only-plus-compute LazyTools toolset for the ``*_ask`` consultants.

    Built from the same provider factories the MCP server itself serves
    (same env-var configuration, same ``data_source`` threading), so a
    consultant that searches the web or runs the optimizer hits the same
    databases and caches as the equivalent MCP tools. Providers are built
    write-enabled — that is the only shape that carries the compute tools
    (``portfolio_tree_estimate``/``_backtest``) — and the writers/senders
    they gain are then stripped by name, so the served surface is: every
    reader, plus compute, minus anything that mutates or sends.

    Handed to the engines as *dynamic tools*: for Codex they ride the
    app-server ``dynamicTools`` channel (pre-approved by the default
    ``CodexPolicy``), for Claude Code they become the in-process MCP server —
    neither path depends on the participant runtime's own MCP configuration
    or approval policy, which is exactly what broke when Codex tried to
    reach this server through its own ``config.toml`` registration
    (``approval_policy="never"`` rejects MCP calls before execution;
    observed live 2026-08-18).

    Every provider expands defensively (missing extras skip, they don't
    sink the consultant), mirroring the server's own startup behavior.
    """
    from lazytools.mcp_server.server import UNSAFE_TOOL_PATTERNS, expand_tools

    # Only ``fin`` is built write-enabled — that is the one shape carrying
    # the tree compute tools. Everything else is built read-only: a
    # write-enabled ``DataHubTools`` decorates its READ tools' descriptions
    # with a recovery path through ``datahub_register_listing`` /
    # ``datahub_ensure_*``, which the filter below then strips — leaving the
    # consultant advertised tools it cannot call. Found by Codex reviewing
    # PR #122.
    providers = default_providers(
        [i for i in _CONSULTANT_PROVIDER_IDS if i != "fin"], allow_write=False, data_source=data_source
    )
    providers += default_providers(["fin"], allow_write=True, data_source=data_source)
    patterns = tuple(p for p in UNSAFE_TOOL_PATTERNS if p not in _CONSULTANT_COMPUTE_ALLOWED)
    return list(expand_tools(providers, read_only=True, unsafe_patterns=patterns).values())


@_register("code_review")
def _code_review(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Codex-backed reviewer + design partner (``codex_code_review``, ``codex_ask``).

    A ``lazybridge.Agent`` whose engine is ``CodexEngine`` (JSON-RPC to the
    locally authenticated ``codex app-server`` — no API key, the CLI's own
    login), pinned to a reviewer system prompt. Same opt-in gating and
    rationale as ``optimizer_agent``/``report_agent``/``stats_agents``: calling
    it runs a real model loop (cost, latency, non-determinism), so it is
    entirely absent unless ``allow_write=True`` (``--allow-unsafe``). It is
    also skipped when the ``codex`` CLI can't be located, the same way a
    provider whose optional extra is missing is skipped.

    Despite the ``allow_write`` gate the reviewer itself **cannot write**: the
    engine keeps ``CodexPolicy``'s ``sandbox="read-only"`` /
    ``approval_policy="never"`` defaults. The gate is there because running an
    LLM is the side effect, exactly as for ``calendar_agent``.

    Configuration:

    * ``code_root`` in ``--config`` (else ``LAZYTOOLS_CODE_ROOT``, else the
      server process' cwd) — the directory every call's ``repo_path`` is
      confined to;
    * ``LAZYTOOLS_CODE_REVIEW_MODEL`` / ``LAZYTOOLS_CODE_REVIEW_EFFORT`` —
      the *defaults*; left unset, the local Codex config
      (``~/.codex/config.toml``) decides. Every call may override both with its
      own ``model`` / ``effort`` and may name its thread with ``session_name``;
    * ``LAZYTOOLS_CODE_REVIEW_TIMEOUT`` — seconds per review (default:
      ``DEFAULT_REVIEW_TIMEOUT``, 3600).
      A host-side MCP tool timeout shorter than this cancels the call first.
    """
    if not allow_write:
        raise RuntimeError("code_review is opt-in only: pass allow_write=True (--allow-unsafe).")

    from lazytools.connectors.code_support import (
        DEFAULT_REVIEW_TIMEOUT,
        codex_consultant,
        codex_native_reviewer,
        codex_reviewer,
    )

    raw_timeout = os.environ.get("LAZYTOOLS_CODE_REVIEW_TIMEOUT")
    try:
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_REVIEW_TIMEOUT
    except ValueError as exc:
        raise RuntimeError(f"LAZYTOOLS_CODE_REVIEW_TIMEOUT is not a number: {raw_timeout!r}") from exc
    # Reject here, at construction, rather than let it through: a negative
    # value would build a provider whose every call dies inside CodexEngine,
    # and `inf` would quietly remove the deadline this setting advertises.
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError(f"LAZYTOOLS_CODE_REVIEW_TIMEOUT must be a positive finite number: {raw_timeout!r}")

    settings: dict[str, Any] = {
        "root": (data_source or {}).get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        "model": os.environ.get("LAZYTOOLS_CODE_REVIEW_MODEL") or None,
        "effort": os.environ.get("LAZYTOOLS_CODE_REVIEW_EFFORT") or None,
        "timeout": timeout,
    }
    # Two tools, one engine: `codex_code_review` finds defects in code you
    # point it at, `codex_ask` answers a design question about it. Splitting
    # them is not cosmetic — the reviewer's instructions turn every question
    # into a findings list, which is the wrong shape for "should I do X".
    return [
        codex_reviewer(**settings),
        codex_consultant(**settings, tools=_consultant_toolset(data_source)),
        codex_native_reviewer(**settings),
    ]


@_register("claude_review")
def _claude_review(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Claude Code as reviewer + design partner (``claude_code_review``, ``claude_ask``).

    The twin of ``code_review``, on the other model family, with the same
    arguments and the same durable-handle protocol — so one diff can be given
    to both and the answers compared. Registered separately rather than merged
    into that provider so a missing ``codex`` CLI cannot take these down with
    it (a factory that raises loses everything it would have returned).

    Same opt-in gating: absent unless ``allow_write=True`` (``--allow-unsafe``),
    because each call runs a real model loop. Read-only regardless — the engine
    grants ``Read``/``Glob``/``Grep`` scoped to the reviewed repository and no
    shell, with ``git_diff``/``git_status`` supplied as ordinary tools.

    Configuration: ``code_root`` / ``LAZYTOOLS_CODE_ROOT`` (the confinement
    root, shared with ``code_review``), ``LAZYTOOLS_CLAUDE_REVIEW_MODEL``
    (default ``sonnet``), ``LAZYTOOLS_CLAUDE_REVIEW_EFFORT`` (default: the
    engine's), ``LAZYTOOLS_CLAUDE_REVIEW_THINKING``, and
    ``LAZYTOOLS_CODE_REVIEW_TIMEOUT`` (shared, seconds per call). These are
    defaults: each call may pass its own ``model`` / ``effort`` and a
    ``session_name``.
    """
    if not allow_write:
        raise RuntimeError("claude_review is opt-in only: pass allow_write=True (--allow-unsafe).")

    import shutil

    from lazytools.connectors.code_support import (
        DEFAULT_REVIEW_TIMEOUT,
        claude_consultant,
        claude_reviewer,
    )

    if not shutil.which("claude"):
        raise RuntimeError("claude CLI not found on PATH; claude_review skipped.")

    raw_timeout = os.environ.get("LAZYTOOLS_CODE_REVIEW_TIMEOUT")
    try:
        timeout = float(raw_timeout) if raw_timeout else DEFAULT_REVIEW_TIMEOUT
    except ValueError as exc:
        raise RuntimeError(f"LAZYTOOLS_CODE_REVIEW_TIMEOUT is not a number: {raw_timeout!r}") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError(f"LAZYTOOLS_CODE_REVIEW_TIMEOUT must be a positive finite number: {raw_timeout!r}")

    settings: dict[str, Any] = {
        "root": (data_source or {}).get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        "model": os.environ.get("LAZYTOOLS_CLAUDE_REVIEW_MODEL") or "sonnet",
        "effort": os.environ.get("LAZYTOOLS_CLAUDE_REVIEW_EFFORT") or None,
        "thinking": os.environ.get("LAZYTOOLS_CLAUDE_REVIEW_THINKING") or None,
        "timeout": timeout,
    }
    return [claude_reviewer(**settings), claude_consultant(**settings, tools=_consultant_toolset(data_source))]


@_register("code_write")
def _code_write(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Claude Code and/or Codex with write access, sandboxed to the code root.

    A thin ``CodeWriteTools`` wrapper exposing ``claude_code_write`` and
    ``codex_write`` side by side — the same engine pairing as
    ``claude_review``/``code_review`` (Claude Code's ``acceptEdits`` with
    file edits confined to the call's directory, and Codex's
    ``workspace-write`` sandbox, with ``approval_policy=never`` pinned so
    Codex never blocks waiting on stdin), confined to the configured code
    root — the same root ``code_review`` confines its ``repo_path`` argument
    to. Both take per-call ``model``, ``effort`` and ``session_name``; Claude
    Code's shell (``Bash``) is granted, as it always was, and cannot be
    confined to the directory.

    Each engine is included only if its CLI is actually found; the whole
    provider is skipped only when *neither* is available. A single missing
    CLI does not take the other one down with it.

    Same opt-in gating as ``code_review``/``claude_review``: absent unless
    ``allow_write=True`` (``--allow-unsafe``).

    In ungoverned legacy mode, ``--allow-unsafe`` retains the host's opt-in
    and the Python-only ``confirm_write()`` gate is disabled. A governed task
    receives a typed approval request in the projects registry and must retry
    with the operator-approved ID.

    Configuration: ``code_root`` in ``--config`` (else ``LAZYTOOLS_CODE_ROOT``,
    else the server process' cwd) — same fallback chain ``code_review`` uses
    for its confinement root. Unlike a review call, a write has no per-call
    ``repo_path``, so this is resolved once, at provider construction.
    ``LAZYTOOLS_CODE_WRITE_TIMEOUT`` — seconds per call (default: 3600).
    ``LAZYTOOLS_CODE_WRITE_DEFAULT_CWD`` — subdirectory (relative to the code
    root) a call runs in when it omits ``cwd`` (default: the code root
    itself). Set this to whichever project the calling agent is actually
    working in, so a call that forgets ``cwd`` still lands there instead of
    at the root of every repo under the sandbox.
    """
    if not allow_write:
        raise RuntimeError("code_write is opt-in only: pass allow_write=True (--allow-unsafe).")

    import shutil
    from pathlib import Path

    from lazytools.connectors.code_support import CodeWriteTools, resolve_codex_bin

    have_claude = shutil.which("claude") is not None
    have_codex = resolve_codex_bin() is not None
    if not have_claude and not have_codex:
        raise RuntimeError(
            "neither claude nor codex CLI was found on PATH (or, for codex, the Codex app "
            "install directory); code_write skipped."
        )

    root = (data_source or {}).get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT")
    base_dir = str(Path(root or Path.cwd()).expanduser().resolve())

    raw_timeout = os.environ.get("LAZYTOOLS_CODE_WRITE_TIMEOUT")
    try:
        timeout = float(raw_timeout) if raw_timeout else 3600.0
    except ValueError as exc:
        raise RuntimeError(f"LAZYTOOLS_CODE_WRITE_TIMEOUT is not a number: {raw_timeout!r}") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise RuntimeError(f"LAZYTOOLS_CODE_WRITE_TIMEOUT must be a positive finite number: {raw_timeout!r}")

    writer = CodeWriteTools(
        base_dir=base_dir,
        default_cwd=os.environ.get("LAZYTOOLS_CODE_WRITE_DEFAULT_CWD") or None,
        claude=have_claude,
        codex=have_codex,
        require_confirmation=False,
        timeout=timeout,
    )
    return writer.as_tools()


@_register("code_sessions")
def _code_sessions(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Named-session management for the code tools (``code_sessions_*``).

    ``code_sessions_list`` shows the ``session_name`` aliases the review, ask
    and write tools keep (LazyBridge's session registry) and what native
    thread/session each points at; ``code_sessions_bind`` / ``_rename`` /
    ``_forget`` curate them. Present exactly when the review tools are —
    absent unless ``allow_write=True`` (``--allow-unsafe``) — and the three
    mutators are exposed only then too. Every ``repo_path`` is confined to
    ``code_root`` / ``LAZYTOOLS_CODE_ROOT`` (else the process' cwd), and a list
    without one shows only scopes under that root. Forgetting a name never
    touches the native session.
    """
    if not allow_write:
        raise RuntimeError("code_sessions is opt-in only: pass allow_write=True (--allow-unsafe).")

    from lazytools.connectors.code_support import CodeSessionTools

    return CodeSessionTools(
        root=(data_source or {}).get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        allow_mutate=allow_write,
    )


@_register("code_bridge")
def _code_bridge(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Local and cloud coding jobs through lazytools-code-bridge (``code_bridge_submit|status|result``).

    Lets one agent hand work to another the way a person uses the bridge CLI:
    ``code_bridge_submit`` starts a local (detached) or cloud job and returns its
    id; ``code_bridge_status`` / ``code_bridge_result`` follow it, including the
    pushed branch, PR and independent-review comment of a cloud job that was
    submitted with ``land``. Each tool runs the CLI command, so placement
    (``where="auto"``), approvals, redaction and landing behave identically.

    Gated like ``code_write``: absent unless ``allow_write=True``
    (``--allow-unsafe``), because it starts coding agents that write code. Cloud
    jobs additionally need ``allow_cloud=true`` on every submit. ``cwd`` is
    confined to ``code_root`` / ``LAZYTOOLS_CODE_ROOT`` (else the process' cwd).
    """
    if not allow_write:
        raise RuntimeError("code_bridge is opt-in only: pass allow_write=True (--allow-unsafe).")

    from lazytools.code_bridge._mcp import CodeBridgeTools
    from lazytools.projects.task_service import TaskPrincipal

    config = data_source or {}
    principal = config.get("projects_task_principal")
    return CodeBridgeTools(
        root=config.get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        task_principal=TaskPrincipal.model_validate(principal).model_dump_json() if principal is not None else None,
        projects_db=config.get("projects_store_db"),
    )


@_register("dispatch")
def _dispatch_provider(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    from lazytools.code_bridge._mcp_dispatch import DispatchTools

    config = data_source or {}
    return DispatchTools(allow_write=allow_write, projects_db=config.get("projects_store_db"),
                         launch_mode=config.get("dispatch_launch_mode"))


@_register("fleet")
def _fleet(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Code-bridge fleet, routing, model, and capability views; ticket decisions and cancel with ``allow_write``."""
    from lazytools.code_bridge._mcp_fleet import FleetTools

    config = data_source or {}
    return FleetTools(
        root=config.get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        allow_write=allow_write,
        projects_db=config.get("projects_store_db"),
    )


@_register("knowledge")
def _knowledge(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """The dispatcher's lessons store: ``lessons_search``; ``lessons_record`` only with ``allow_write``.

    ``data_source`` key: ``knowledge_db`` (else ``LAZYTOOLS_KNOWLEDGE_DB``, else
    ``~/.lazytools/knowledge.sqlite``).
    """
    from lazytools.code_bridge._mcp_knowledge import KnowledgeTools

    return KnowledgeTools((data_source or {}).get("knowledge_db"), allow_write=allow_write)


@_register("pr")
def _pr(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Pull-request tools: ``pr_watch_poll`` always; navigate / publish / apply with ``allow_write``."""
    from lazytools.code_bridge._mcp_pr import PrTools

    config = data_source or {}
    return PrTools(
        root=config.get("code_root") or os.environ.get("LAZYTOOLS_CODE_ROOT"),
        projects_db=config.get("projects_store_db"),
        allow_write=allow_write,
    )


@_register("telegram")
def _telegram(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Telegram send (message + document), bounded to an allow-listed chat.

    Lights up when ``TELEGRAM_BOT_TOKEN`` is set (needs the ``telegram`` extra,
    httpx). Sends are allow-listed to ``TELEGRAM_CHAT_ID``. MCP has no
    interactive confirm step, so the one-shot confirmation gate is disabled
    ONLY when an allow-list is present — a send can then reach the user's own
    chat but never an arbitrary one. With no allow-list, sends stay gated
    (and therefore blocked over MCP), while the surface remains visible.
    """
    from lazytools.connectors.telegram import TelegramClient, TelegramTools

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set; telegram connector skipped.")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    allow: list[int | str] | None = [chat] if chat else None
    # Confine document uploads to a controlled reports directory so
    # telegram_send_document can never exfiltrate arbitrary readable host files
    # (SSH keys, secrets) even when the confirmation gate is disabled. Only
    # create the directory when send is actually enabled (write mode).
    attachments = os.environ.get("LAZYTOOLS_ATTACHMENTS_DIR") or os.path.join(_data_home(), "reports")
    if allow_write:
        os.makedirs(attachments, exist_ok=True)
    client = TelegramClient.from_token(token)
    return TelegramTools(
        client,
        allowed_chat_ids=allow,
        require_confirmation=allow is None,
        attachments_dir=attachments,
    )


@_register("gmail")
def _gmail(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Gmail read / draft / send. Opt-in and non-interactive only.

    Requires ``LAZYTOOLS_GMAIL_CREDENTIALS`` (OAuth client secret) and an
    already-authorized ``LAZYTOOLS_GMAIL_TOKEN`` file — if the token file is
    absent the provider is skipped rather than triggering an interactive OAuth
    flow at server startup. Sends stay gated unless ``LAZYTOOLS_EMAIL_ALLOWLIST``
    (comma-separated recipients) is set.
    """
    creds = os.environ.get("LAZYTOOLS_GMAIL_CREDENTIALS")
    token = os.environ.get("LAZYTOOLS_GMAIL_TOKEN")
    if not (creds and token and os.path.exists(token)):
        raise RuntimeError(
            "Gmail not configured (need LAZYTOOLS_GMAIL_CREDENTIALS and an existing "
            "LAZYTOOLS_GMAIL_TOKEN file); gmail connector skipped."
        )
    scopes = ["https://www.googleapis.com/auth/gmail.modify"]
    # Guard against an interactive OAuth flow at server startup: a token file
    # can exist yet be expired without a usable refresh token, in which case
    # GmailClient.from_credentials would fall through to run_local_server and
    # block the stdio server. Pre-validate (and refresh) the cached token here,
    # non-interactively, and skip the provider if it can't be made valid.
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
    except ImportError as exc:
        raise RuntimeError("Gmail extra not installed; gmail connector skipped.") from exc
    cached = Credentials.from_authorized_user_file(token, scopes)
    if not cached.valid:
        if cached.expired and cached.refresh_token:
            cached.refresh(Request())  # non-interactive
        else:
            raise RuntimeError(
                "Gmail token is invalid and not refreshable without an interactive "
                "flow; gmail connector skipped."
            )
    from lazytools.connectors.gmail import GmailClient, GmailTools

    # Token is now valid (or refreshable), so from_credentials takes its
    # non-interactive branch and never opens a local server.
    client = GmailClient.from_credentials(credentials_path=creds, token_path=token, scopes=scopes)
    allow_env = os.environ.get("LAZYTOOLS_EMAIL_ALLOWLIST")
    allow = [a.strip() for a in allow_env.split(",") if a.strip()] if allow_env else None
    return GmailTools(client, allowed_recipients=allow, require_confirmation=allow is None)


@_register("outlook")
def _outlook(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Outlook (local desktop, COM) read / draft / send. Opt-in.

    Enable with ``LAZYTOOLS_ENABLE_OUTLOOK=1`` (needs ``pywin32`` and a running,
    signed-in Outlook on Windows). Sends stay gated unless
    ``LAZYTOOLS_EMAIL_ALLOWLIST`` is set.
    """
    if os.environ.get("LAZYTOOLS_ENABLE_OUTLOOK") != "1":
        raise RuntimeError("Outlook connector disabled (set LAZYTOOLS_ENABLE_OUTLOOK=1 to enable).")
    from lazytools.connectors.outlook import OutlookClient, OutlookTools

    client = OutlookClient.connect()
    allow_env = os.environ.get("LAZYTOOLS_EMAIL_ALLOWLIST")
    allow = [a.strip() for a in allow_env.split(",") if a.strip()] if allow_env else None
    return OutlookTools(client, allowed_recipients=allow, require_confirmation=allow is None)


@_register("pulse")
def _pulse(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Read-only visibility into a LazyCEO deployment's shared state (backlog,
    approval tickets) -- NOT its PulseAgent task schedules, which would
    require importing lazypulse (forbidden; see the connector's docstring).

    Needs the ``lazyceo`` package (an application built on lazypulse/
    lazybridge, not a LazyTools extra) -- skipped like any other provider
    whose optional dependency is missing. No write surface: ``allow_write``
    is accepted and ignored, same convention as ``econ_calendar`` -- this
    provider's tools are inherently read-only in v1.0 of the CEO blueprint's
    phased rollout, not read-only-by-default.

    ``data_source`` key: ``ceo_state_db`` (path to the shared CEO state
    SQLite store; defaults to an in-memory Store if omitted, which is only
    useful for tests -- a real deployment must set it).
    """
    from lazytools.connectors.pulse import PulseTools

    ds = data_source or {}
    return PulseTools(ceo_state_db=ds.get("ceo_state_db"))


@_register("projects")
def _projects(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """The shared project registry (``lazytools.projects``) -- read tools always;
    bookkeeping write tools (create/promote/pause/plan-edit/contracts/verification
    decisions) only with ``allow_write=True``.

    Points at the SAME Store a live LazyCEO deployment writes, PROVIDED one is
    configured -- see ``lazytools.connectors.projects.tools`` for the resolution
    order (``data_source["projects_store_db"]`` > ``LAZYTOOLS_PROJECTS_STORE_DB``
    > ``LAZYCEO_CEO_STORE_DB`` env var). With none of those set this opens an
    in-memory store, never LazyCEO's real file by default -- see that module's
    docstring. Never delegation, Telegram, specialist lifecycle, autonomy-level
    changes, or merges -- those stay LazyCEO's own policy, or
    ``lazytools-code-bridge``'s.
    """
    from lazytools.connectors.projects import ProjectsTools
    from lazytools.projects.task_service import TaskPrincipal

    config = data_source or {}
    principal = config.get("projects_task_principal")
    return ProjectsTools(
        store_db=config.get("projects_store_db"),
        allow_write=allow_write,
        task_principal=TaskPrincipal.model_validate(principal) if principal is not None else None,
        quarantine_threshold=config.get("projects_task_quarantine_threshold", 3),
        approver_credential_file=config.get("projects_approver_credential_file"),
    )


@_register("registry")
def _registry(allow_write: bool = False, *, data_source: dict[str, Any] | None = None) -> Any:
    """Ecosystem DB registry + cross-repo artifact catalog. Core, no extra needed.

    ``allow_write`` enables ``artifact_register``; ``registry_status``/
    ``artifact_search``/``artifact_get`` are always read-only regardless.
    """
    from lazytools.registry import RegistryTools

    return RegistryTools(allow_write=allow_write)


def default_providers(
    ids: list[str] | None = None,
    *,
    allow_write: bool = False,
    data_source: dict[str, Any] | None = None,
) -> list[Any]:
    """Instantiate the default providers.

    ``ids`` selects a subset (validated against :data:`PROVIDER_FACTORIES`);
    ``None`` builds them all. ``allow_write`` is threaded to every factory —
    ``False`` (default) yields read-only providers, ``True`` yields the
    write-enabled shapes (the CLI's ``--allow-unsafe`` path). ``data_source``
    is ALSO threaded to every factory (each already accepts it -- ``path``
    for market-data-hub, ``regime_db_path`` for the regime depot, etc.) --
    until this was wired up here, every factory's ``data_source`` parameter
    was silent dead code: nothing ever called ``default_providers`` with one,
    so it was always ``None`` no matter what a factory's own docstring
    implied was configurable. See ``__main__.py``'s ``--config`` flag for
    where a caller actually populates this now.

    A factory that raises at construction time (rare — most only fail later,
    at ``as_tools()``) is skipped so one missing dependency never sinks the
    server. A factory may return a single provider, or a ``list``/``tuple``
    of several (e.g. ``report``'s ``[ReportTools(...), ReportFiles(...)]`` —
    the same shape ``lazytools.skills`` uses to wire the same two providers
    for an agent) — either shape is flattened into the returned list.
    """
    selected = list(PROVIDER_FACTORIES) if ids is None else ids
    unknown = [i for i in selected if i not in PROVIDER_FACTORIES]
    if unknown:
        raise ValueError(
            f"Unknown provider id(s): {', '.join(unknown)}. Known: {', '.join(PROVIDER_FACTORIES)}"
        )

    providers: list[Any] = []
    for provider_id in selected:
        try:
            built = PROVIDER_FACTORIES[provider_id](allow_write, data_source=data_source)
        except WebCachePathError:
            raise  # a cache path aliasing the production store must stop startup, not be skipped
        except Exception as exc:  # construction failure is non-fatal
            import logging

            logging.getLogger("lazytools.mcp_server").warning(
                "Could not construct provider %r: %s", provider_id, exc
            )
            continue
        expanded = list(built) if isinstance(built, (list, tuple)) else [built]
        for provider in expanded:
            # Preserve the catalog identity through expansion. Provider class
            # names are not a stable key (and one catalog entry may construct
            # several providers), while the MCP server needs this id to turn
            # tool_metadata access into protocol annotations.
            provider._lazytools_mcp_provider_id = provider_id
            if provider_id == "web":
                provider._lazytools_web_cache_db = (data_source or {}).get("web_cache_db")
        providers.extend(expanded)
    return providers
