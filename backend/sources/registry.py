"""Source registry.

Binds ``config/sources.yaml`` to adapter classes and to the ``sources`` table.

An adapter named in config but not yet implemented is recorded as **pending**
rather than silently dropped: the dashboard shows it as unknown/unavailable,
which is the honest state for a source that is configured but not collecting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from backend.config import paths
from backend.config.settings import load_yaml
from backend.database.base import Database
from backend.database.repositories.sources import SourceRepository
from backend.models.enums import BackfillCapability, SourceTier
from backend.sources.base import NewsSource
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: Config section -> the ``source_group`` stored on each row.
SOURCE_GROUPS = (
    "exchange", "regulator", "news", "company", "unofficial", "reference", "global",
)

#: Groups the news collection pipeline does not fetch. A reference file lists
#: which securities exist rather than what happened, so it has no article
#: adapter and is synced by :mod:`backend.entities.master`. Building it here
#: would report a feed that collected nothing, which is the opposite of what
#: an empty result should mean.
NON_COLLECTED_GROUPS = frozenset({"reference"})

AdapterFactory = Callable[[dict[str, Any]], NewsSource]


@dataclass(slots=True)
class SourceSpec:
    """One configured source, before an adapter is attached."""

    name: str
    adapter: str
    source_group: str
    tier: SourceTier
    backfill_capability: BackfillCapability
    url: str | None = None
    enabled: bool = True
    verified: bool = False
    rate_limit_seconds: float | None = None
    notes: str | None = None
    #: Name of the source this one mirrors. Two feeds from the same exchange
    #: can publish the same filing - NSE serves its announcements both as a
    #: JSON API and as an RSS file - and storing both would double-count the
    #: official record. A mirror's filing merges into the primary source's row
    #: when it matches one, and is stored on its own when it does not (the RSS
    #: feed is more current than the API's paged window, so it genuinely adds
    #: filings as well as repeating them).
    mirror_of: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def adapter_config(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source_group": self.source_group,
            "url": self.url,
            "enabled": self.enabled,
            "verified": self.verified,
            "rate_limit_seconds": self.rate_limit_seconds,
            "tier": self.tier.value,
            "backfill_capability": self.backfill_capability.value,
            **self.extra,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "adapter": self.adapter,
            "group": self.source_group,
            "tier": self.tier.value,
            "backfill_capability": self.backfill_capability.value,
            "url": self.url,
            "enabled": self.enabled,
            "verified": self.verified,
            "notes": self.notes,
            "mirror_of": self.mirror_of,
        }


class SourceRegistry:
    """Holds adapter factories and the configured source specs."""

    def __init__(self) -> None:
        self._factories: dict[str, AdapterFactory] = {}
        self._specs: dict[str, SourceSpec] = {}
        self._instances: dict[str, NewsSource] = {}
        self._defaults: dict[str, Any] = {}

    # --- adapter registration --------------------------------------------

    def register_adapter(self, adapter_name: str, factory: AdapterFactory) -> None:
        """Make an adapter implementation available under ``adapter_name``.

        Later phases call this from their package ``__init__`` (Phase 2 for
        ``rss``, Phase 3 for the NSE/BSE adapters).
        """
        if adapter_name in self._factories:
            logger.debug("adapter %s re-registered", adapter_name)
        self._factories[adapter_name] = factory

    def adapter_names(self) -> list[str]:
        return sorted(self._factories)

    def has_adapter(self, adapter_name: str) -> bool:
        return adapter_name in self._factories

    # --- config loading ---------------------------------------------------

    def load_config(self, path: str | None = None) -> list[SourceSpec]:
        """Read ``config/sources.yaml`` into specs."""
        raw = load_yaml(path or paths.SOURCES_FILE)
        self._defaults = dict(raw.get("defaults") or {})
        specs: list[SourceSpec] = []

        for group in SOURCE_GROUPS:
            for entry in raw.get(group) or []:
                spec = self._parse_entry(entry, group)
                if spec is None:
                    continue
                if spec.name in self._specs:
                    logger.error(
                        "duplicate source name %r in sources.yaml - keeping the first",
                        spec.name,
                    )
                    continue
                self._specs[spec.name] = spec
                specs.append(spec)

        logger.info(
            "loaded %d sources from config (%s)",
            len(specs),
            ", ".join(f"{g}={sum(1 for s in specs if s.source_group == g)}" for g in SOURCE_GROUPS),
        )
        return specs

    def _parse_entry(self, entry: dict[str, Any], group: str) -> SourceSpec | None:
        if not isinstance(entry, dict) or not entry.get("name"):
            logger.error("source entry in group %r has no name: %r", group, entry)
            return None

        known = {
            "name", "adapter", "tier", "backfill", "backfill_capability", "url",
            "enabled", "verified", "rate_limit_seconds", "timeout_seconds",
            "respect_robots_txt", "failure_threshold", "notes", "mirror_of",
        }
        tier = SourceTier.parse(entry.get("tier"))
        if tier is None:
            logger.error(
                "source %r has unknown tier %r; skipping it rather than guessing "
                "how much to trust it",
                entry["name"],
                entry.get("tier"),
            )
            return None

        capability = BackfillCapability.parse(
            entry.get("backfill") or entry.get("backfill_capability"),
            BackfillCapability.RECENT_ITEMS_ONLY,
        )

        return SourceSpec(
            name=str(entry["name"]),
            adapter=str(entry.get("adapter") or "unknown"),
            source_group=group,
            tier=tier,
            backfill_capability=capability,
            url=entry.get("url"),
            enabled=bool(entry.get("enabled", True)),
            verified=bool(entry.get("verified", False)),
            rate_limit_seconds=(
                entry.get("rate_limit_seconds")
                if entry.get("rate_limit_seconds") is not None
                else self._defaults.get("rate_limit_seconds")
            ),
            notes=entry.get("notes"),
            mirror_of=entry.get("mirror_of"),
            extra={k: v for k, v in entry.items() if k not in known},
        )

    # --- specs and instances ---------------------------------------------

    def specs(self, *, group: str | None = None, enabled_only: bool = False) -> list[SourceSpec]:
        out = list(self._specs.values())
        if group:
            out = [s for s in out if s.source_group == group]
        if enabled_only:
            out = [s for s in out if s.enabled]
        return sorted(out, key=lambda s: (s.source_group, s.name))

    def spec(self, name: str) -> SourceSpec | None:
        return self._specs.get(name)

    def pending_adapters(self) -> list[SourceSpec]:
        """Configured sources whose adapter is not implemented yet.

        Reference files are excluded: they are synced by the security master,
        not collected as articles, so they are not waiting for an adapter.
        """
        return [
            s
            for s in self.specs()
            if s.source_group not in NON_COLLECTED_GROUPS
            and not self.has_adapter(s.adapter)
        ]

    def build(self, name: str) -> NewsSource | None:
        """Instantiate the adapter for one source, or ``None`` if unavailable."""
        if name in self._instances:
            return self._instances[name]
        spec = self._specs.get(name)
        if spec is None:
            logger.error("no source configured with name %r", name)
            return None
        factory = self._factories.get(spec.adapter)
        if factory is None:
            logger.debug("adapter %r not implemented yet (source %s)", spec.adapter, name)
            return None
        try:
            instance = factory(spec.adapter_config())
        except Exception as exc:
            logger.error("adapter %r failed to construct for %s: %s", spec.adapter, name, exc)
            return None
        self._instances[name] = instance
        return instance

    def build_all(self, *, group: str | None = None, enabled_only: bool = True) -> list[NewsSource]:
        """Instantiate every source with an available adapter.

        Reference files are skipped unless asked for by name: the collection
        pipeline has nothing to do with them.
        """
        out: list[NewsSource] = []
        for spec in self.specs(group=group, enabled_only=enabled_only):
            if group is None and spec.source_group in NON_COLLECTED_GROUPS:
                continue
            instance = self.build(spec.name)
            if instance is not None:
                out.append(instance)
        return out

    # --- database synchronisation ----------------------------------------

    def sync_to_database(self, db: Database) -> dict[str, int]:
        """Write every configured source into the ``sources`` table.

        Health counters are preserved across restarts, so "unavailable since
        07:18" survives a restart instead of resetting to a clean slate.
        """
        repo = SourceRepository(db)
        registered = 0
        for spec in self.specs():
            repo.register(
                name=spec.name,
                adapter=spec.adapter,
                source_group=spec.source_group,
                tier=spec.tier,
                backfill_capability=spec.backfill_capability,
                url=spec.url,
                enabled=spec.enabled,
                verified=spec.verified,
                rate_limit_seconds=spec.rate_limit_seconds,
                config={"notes": spec.notes, **spec.extra} if (spec.notes or spec.extra) else None,
            )
            registered += 1

        pending = self.pending_adapters()
        if pending:
            logger.warning(
                "%d configured source(s) have no adapter implemented yet: %s",
                len(pending),
                ", ".join(sorted({s.adapter for s in pending})),
            )
        return {
            "registered": registered,
            "with_adapter": registered - len(pending),
            "pending_adapter": len(pending),
        }

    def summary(self) -> dict[str, Any]:
        specs = self.specs()
        return {
            "total": len(specs),
            "enabled": sum(1 for s in specs if s.enabled),
            "verified": sum(1 for s in specs if s.verified),
            "by_group": {
                group: sum(1 for s in specs if s.source_group == group)
                for group in SOURCE_GROUPS
            },
            "by_backfill": {
                capability.value: sum(
                    1 for s in specs if s.backfill_capability == capability
                )
                for capability in BackfillCapability
            },
            "adapters_available": self.adapter_names(),
            "adapters_pending": sorted({s.adapter for s in self.pending_adapters()}),
        }


def register_builtin_adapters(registry: SourceRegistry) -> None:
    """Attach every adapter implementation that currently exists.

    Each phase's adapters register themselves from their own package, so a
    source whose adapter has not been written yet stays visibly pending rather
    than failing at import time.
    """
    from backend.sources.bse import register as register_bse
    from backend.sources.company import register as register_company
    from backend.sources.news import register as register_news
    from backend.sources.nse import register as register_nse
    from backend.sources.regulator import register as register_regulator

    register_news(registry)
    register_nse(registry)
    register_bse(registry)
    register_regulator(registry)
    register_company(registry)


_registry: SourceRegistry | None = None


def get_registry(*, reload: bool = False) -> SourceRegistry:
    """Process-wide registry, loaded from config on first use."""
    global _registry
    if _registry is None or reload:
        _registry = SourceRegistry()
        register_builtin_adapters(_registry)
        _registry.load_config()
    return _registry


def set_registry(registry: SourceRegistry | None) -> None:
    """Replace the process-wide registry (used by tests)."""
    global _registry
    _registry = registry


__all__ = [
    "SOURCE_GROUPS",
    "NON_COLLECTED_GROUPS",
    "SourceSpec",
    "SourceRegistry",
    "register_builtin_adapters",
    "get_registry",
    "set_registry",
]
