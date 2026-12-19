from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .ai import analyze_cross_board, analyze_hotspots
from .configuration import Config
from .mailer import send_report
from .models import ResearchItem, SourceStatus
from .normalize import matches_hotspot_scope
from .remote import RawArchive
from .reporting import build_markdown, write_report
from .scoring import score_hotspots, select_journal_papers, select_news
from .sources import EuropePMCEnricher, OpenAlexEnricher, PubMedSource, collect_registered_sources
from .storage import Storage


def _run_id() -> str:
    external = __import__("os").getenv("GITHUB_RUN_ID")
    return external or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _since(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


def _local_today(timezone_name: str) -> date:
    timezone_name = timezone_name or "Asia/Shanghai"
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(hours=8)) if timezone_name == "Asia/Shanghai" else timezone.utc
    return datetime.now(zone).date()


def _previous_natural_week(timezone_name: str) -> tuple[date, date]:
    today = _local_today(timezone_name)
    this_monday = today - timedelta(days=today.weekday())
    return this_monday - timedelta(days=7), this_monday - timedelta(days=1)


def _within(items: Iterable[ResearchItem], start: date, end: date) -> list[ResearchItem]:
    return [item for item in items if start.isoformat() <= (item.published_at or "")[:10] <= end.isoformat()]


def _dedupe(items: Iterable[ResearchItem]) -> list[ResearchItem]:
    result: dict[str, ResearchItem] = {}
    for item in items:
        item.finalize()
        key = item.doi or item.url or item.item_id
        existing = result.get(key)
        if not existing or (len(item.summary), item.published_at) > (len(existing.summary), existing.published_at):
            result[key] = item
    return list(result.values())


class Pipeline:
    def __init__(self, config: Config, storage: Storage, archive: RawArchive):
        self.config = config
        self.storage = storage
        self.archive = archive
        self.run_id = archive.run_id
        self.raw_artifacts: list[dict] = []

    def _archive(self, source_id: str, payload) -> None:
        artifact = self.archive.save(source_id, payload)
        self.raw_artifacts.append(artifact)
        self.storage.save_raw_artifact(self.run_id, artifact)

    def backfill(self, days: int = 365, retmax: int = 2000) -> int:
        q1 = self.config.scimago_issns()
        if not q1:
            status = SourceStatus(
                "pubmed-scimago-q1",
                "hotspots",
                "degraded",
                0,
                "SCImago Q1 ISSN reference is empty",
            )
            self.storage.save_statuses(self.run_id, [status])
            self.archive.upload_database(self.storage.path)
            return 0
        scope = self.config.settings["hotspot_scope"]
        pubmed = PubMedSource(self.config.topics)
        tracks = scope.get("tracks", [])
        per_track = max(100, retmax // max(1, len(tracks)))
        items: list[ResearchItem] = []
        raw: dict[str, dict] = {}
        for track in tracks:
            query = f"({scope['population_query']}) AND ({scope['disease_query']}) AND ({track['query']})"
            track_items, track_raw = pubmed.collect(
                days=days, journal_aliases=None, retmax=per_track, extra_term=query
            )
            for item in track_items:
                item.provenance["research_track"] = track["id"]
                item.provenance["research_track_label"] = track["label"]
                item.primary_topic = track["label"]
            items.extend(track_items)
            raw[track["id"]] = track_raw
        self._archive("pubmed-hotspot", raw)
        items = _dedupe([
            item for item in items
            if item.doi
            and not item.is_retracted
            and q1.intersection(item.issns)
            and matches_hotspot_scope(item, scope)
        ])[:retmax]
        EuropePMCEnricher().enrich(items, max_items=100)
        openalex_raw = OpenAlexEnricher().enrich(items, max_items=retmax)
        if openalex_raw:
            self._archive("openalex-hotspot", openalex_raw)
        eligible = []
        for item in items:
            item.kind = "hotspot_paper"
            item.provenance["hotspot_scope_version"] = scope["version"]
            if item.doi and not item.is_retracted and q1.intersection(item.issns):
                eligible.append(item.finalize())
        status = SourceStatus(
            "pubmed-scimago-q1",
            "hotspots",
            "success" if q1 else "degraded",
            len(eligible),
            "" if q1 else "SCImago Q1 ISSN reference is empty",
        )
        self.storage.delete_items("hotspot_paper")
        self.storage.upsert_items(eligible)
        self.storage.save_statuses(self.run_id, [status])
        self.archive.upload_database(self.storage.path)
        return len(eligible)

    def collect(self, days: int = 7) -> dict:
        statuses: list[SourceStatus] = []
        timezone_name = self.config.settings.get("project", {}).get("timezone", "Asia/Shanghai")
        week_start, week_end = _previous_natural_week(timezone_name)
        print("[collect] PubMed journal search")
        pubmed = PubMedSource(self.config.topics)
        papers, academic_raw = pubmed.collect(
            days, self.config.journal_aliases(), retmax=300,
            date_from=week_start if days == 7 else None,
            date_to=week_end if days == 7 else None,
        )
        self._archive("pubmed-journals", academic_raw)
        papers = [
            item for item in papers
            if (item.doi or item.pmid) and not item.is_retracted
        ]
        EuropePMCEnricher().enrich(papers, max_items=50)
        openalex_raw = OpenAlexEnricher().enrich(papers, max_items=500)
        if openalex_raw:
            self._archive("openalex-journals", openalex_raw)
        for item in papers:
            item.kind = "journal_paper"
            item.finalize()
        statuses.append(SourceStatus("pubmed", "journals", "success", len(papers)))

        print("[collect] News and health agency sources")
        with ThreadPoolExecutor(max_workers=2) as executor:
            news_future = executor.submit(
                collect_registered_sources,
                self.config.sources.get("news", []), "news", days, self.config.topics,
            )
            agency_future = executor.submit(
                collect_registered_sources,
                self.config.sources.get("agencies", []), "agencies", days, self.config.topics,
            )
            news, news_statuses, news_raw = news_future.result()
            agencies, agency_statuses, agency_raw = agency_future.result()
        statuses.extend(news_statuses)
        statuses.extend(agency_statuses)
        for source_id, payload in news_raw.items():
            self._archive(f"news-{source_id}", payload)
        for source_id, payload in agency_raw.items():
            self._archive(f"agency-{source_id}", payload)

        range_start = week_start if days == 7 else date.today() - timedelta(days=days)
        range_end = week_end if days == 7 else date.today()
        fallback_end = _local_today(timezone_name) if days == 7 else range_end
        all_news = _dedupe(news)
        all_agencies = _dedupe(agencies)
        news = [item for item in _within(all_news, range_start, range_end) if item.url]
        agencies = [item for item in _within(all_agencies, range_start, range_end) if item.url]
        if not news and any(status.status == "success" for status in news_statuses):
            for fallback_days in (14, 30):
                fallback_start = fallback_end - timedelta(days=fallback_days - 1)
                news = [
                    item for item in _within(all_news, fallback_start, fallback_end)
                    if item.url
                ]
                if news:
                    for item in news:
                        item.provenance["news_window_days"] = fallback_days
                    statuses.append(SourceStatus(
                        "layered-fallback", "news", "degraded", len(news),
                        f"上一自然周无结果；补充展示截至{fallback_end.isoformat()}的最近{fallback_days}天",
                    ))
                    break
        if not agencies and any(status.status == "success" for status in agency_statuses):
            for fallback_days in (14, 30):
                fallback_start = fallback_end - timedelta(days=fallback_days - 1)
                agencies = [
                    item for item in _within(all_agencies, fallback_start, fallback_end)
                    if item.url
                ]
                if agencies:
                    for item in agencies:
                        item.provenance["agency_window_days"] = fallback_days
                    statuses.append(SourceStatus(
                        "layered-fallback", "agencies", "degraded", len(agencies),
                        f"上一自然周无结果；补充展示截至{fallback_end.isoformat()}的最近{fallback_days}天",
                    ))
                    break
        self.storage.upsert_items([*papers, *news, *agencies])
        self.storage.save_statuses(self.run_id, statuses)
        self.archive.upload_database(self.storage.path)
        print(f"[collect] stored papers={len(papers)} news={len(news)} agencies={len(agencies)}")

        return {"papers": len(papers), "news": len(news), "agencies": len(agencies), "statuses": statuses}

    def build_report(self, send_email: bool = False) -> tuple[Path, Path, Path]:
        settings = self.config.settings
        hotspot_items = [
            item
            for item in self.storage.load_items(
                "hotspot_paper", _since(settings["windows"]["hotspot_days"])
            )
            if matches_hotspot_scope(item, settings["hotspot_scope"])
        ]
        hotspots = score_hotspots(hotspot_items, settings, self.config.scimago_issns())
        week_start, week_end = _previous_natural_week(
            settings.get("project", {}).get("timezone", "Asia/Shanghai")
        )
        fallback_end = _local_today(
            settings.get("project", {}).get("timezone", "Asia/Shanghai")
        )
        weekly_news = _within(self.storage.load_items("news"), week_start, week_end)
        if not weekly_news:
            candidates = self.storage.load_items("news", (fallback_end - timedelta(days=29)).isoformat())
            weekly_news = [item for item in candidates if item.provenance.get("news_window_days")]
        news = select_news(weekly_news, settings, self.config.sources.get("news", []))
        weekly_agencies = _within(self.storage.load_items("agency"), week_start, week_end)
        if not weekly_agencies:
            candidates = self.storage.load_items("agency", (fallback_end - timedelta(days=29)).isoformat())
            weekly_agencies = [item for item in candidates if item.provenance.get("agency_window_days")]
        agencies = weekly_agencies[: settings["limits"]["agencies"]]
        journals = select_journal_papers(
            [item for item in _within(self.storage.load_items("journal_paper"), week_start, week_end) if item.doi or item.pmid],
            settings,
        )
        source_names = {"pubmed": "PubMed"}
        for section in ("news", "agencies"):
            source_names.update(
                {source["id"]: source["name"] for source in self.config.sources.get(section, [])}
            )
        for item in [*hotspot_items, *news, *agencies, *journals]:
            item.source_name = source_names.get(item.source_id, item.source_id)
        statuses = self.storage.latest_statuses()
        previous_artifacts = self.storage.latest_raw_artifacts()
        hotspots, hotspot_ai_metadata, hotspot_ai_raw = analyze_hotspots(
            self.config.root, settings, hotspots
        )
        analysis = analyze_cross_board(
            self.config.root, settings, hotspots, news, agencies, journals
        )
        ai_success = analysis.metadata.get("status") == "success"
        ai_status = SourceStatus(
            "deepseek",
            "ai_analysis",
            "success" if ai_success else "degraded",
            1 if ai_success else 0,
            "" if ai_success else analysis.metadata.get(
                "error", analysis.metadata.get("status", "")
            ),
        )
        hotspot_ai_success = hotspot_ai_metadata.get("status") in {"success", "cache_hit"}
        hotspot_ai_status = SourceStatus(
            "deepseek-hotspots", "hotspot_ai_analysis",
            "success" if hotspot_ai_success else "degraded",
            int(hotspot_ai_metadata.get("enriched_hotspots", 0)),
            "" if hotspot_ai_success else hotspot_ai_metadata.get("error", hotspot_ai_metadata.get("status", "")),
        )
        self.storage.save_statuses(self.run_id, [ai_status, hotspot_ai_status])
        statuses = [
            status for status in statuses
            if not (status.source_id == "deepseek" and status.section == "ai_analysis")
        ] + [ai_status, hotspot_ai_status]
        if analysis.raw:
            self._archive("ai-cross-board", analysis.raw)
        if hotspot_ai_raw:
            self._archive("ai-hotspots", hotspot_ai_raw)
        markdown = build_markdown(
            hotspots,
            news,
            agencies,
            journals,
            statuses,
            self.config.scimago_metadata(),
            analysis.markdown,
            settings["hotspot_scope"],
        )
        all_items = [*hotspot_items, *news, *agencies, *journals]
        raw_artifacts = {
            (artifact["source_id"], artifact["sha256"]): artifact
            for artifact in [*previous_artifacts, *self.raw_artifacts]
        }.values()
        paths = write_report(
            self.config.root,
            markdown,
            all_items,
            statuses,
            list(raw_artifacts),
            analysis.metadata,
            {
                "version": settings["hotspot_scope"]["version"],
                "label": settings["hotspot_scope"]["label"],
                "window_days": settings["windows"]["hotspot_days"],
                "pubmed_retmax": 2000,
                "research_tracks": [track["id"] for track in settings["hotspot_scope"]["tracks"]],
            },
            hotspot_ai_metadata,
        )
        if send_email:
            send_report(paths[0], paths[2])
        return paths
