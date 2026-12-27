"""Filter berita ekonomi berdampak tinggi (High-Impact News USD) untuk XAUUSD/BTCUSD.

Mengambil jadwal kalender ekonomi publik (ForexFactory JSON mingguan) dengan
cache file lokal agar tidak membebani jaringan. Jika jadwal berita gagal diunduh
(misal offline/firewall), filter bersifat fail-safe (mencatat warning dan tidak
mematikan sistem).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

# Feed publik jadwal berita ekonomi mingguan (gratis, tanpa API key)
DEFAULT_NEWS_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

# Zona waktu WIB (UTC+7)
WIB_TZ = timezone(timedelta(hours=7))


@dataclass
class EconomicEvent:
    """Representasi satu jadwal berita ekonomi berdampak tinggi."""

    title: str
    country: str
    impact: str
    event_time_utc: datetime

    @property
    def event_time_wib_str(self) -> str:
        """Mengembalikan waktu berita dalam format WIB (UTC+7)."""
        return self.event_time_utc.astimezone(WIB_TZ).strftime("%d-%m-%Y %H:%M WIB")


class EconomicNewsFilter:
    """Pemeriksa jendela larangan entry di sekitar berita merah USD."""

    def __init__(
        self,
        enabled: bool = True,
        window_minutes: int = 30,
        cache_file: str = "logs/economic_news_cache.json",
        cache_ttl_minutes: int = 60,
        feed_url: str = DEFAULT_NEWS_FEED_URL,
        currencies: tuple[str, ...] = ("USD",),
        apply_to_btc: bool = False,
        timeout_seconds: int = 10,
    ) -> None:
        self.enabled = enabled
        self.window_minutes = max(0, int(window_minutes))
        self.cache_path = Path(cache_file)
        self.cache_ttl = timedelta(minutes=max(5, int(cache_ttl_minutes)))
        self.feed_url = feed_url
        self.currencies = {c.strip().upper() for c in currencies if c.strip()}
        self.apply_to_btc = apply_to_btc
        self.timeout_seconds = timeout_seconds
        self._events_cache: list[EconomicEvent] | None = None
        self._last_loaded_utc: datetime | None = None

    @staticmethod
    def _parse_events(raw_items: list[dict[str, Any]]) -> list[EconomicEvent]:
        """Mem-parsing item JSON kalender ekonomi menjadi daftar `EconomicEvent`."""
        events: list[EconomicEvent] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            impact = str(item.get("impact", "")).strip()
            if impact.lower() != "high":
                continue
            country = str(item.get("country", "")).strip().upper()
            title = str(item.get("title", "")).strip()
            raw_date = str(item.get("date", "")).strip()
            if not title or not raw_date:
                continue
            try:
                dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                else:
                    dt = dt.astimezone(timezone.utc)
            except ValueError:
                continue
            events.append(
                EconomicEvent(
                    title=title,
                    country=country,
                    impact="High",
                    event_time_utc=dt,
                )
            )
        return events

    def _load_from_disk_cache(self, now_utc: datetime) -> list[EconomicEvent] | None:
        """Membaca cache lokal jika masih segar (< cache_ttl)."""
        if not self.cache_path.exists():
            return None
        try:
            payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(payload.get("fetched_at_utc", ""))
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            if (now_utc - fetched_at) <= self.cache_ttl:
                return self._parse_events(payload.get("events", []))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.debug("Cache berita lokal tidak valid (%s); akan diunduh ulang.", exc)
        return None

    def _save_to_disk_cache(self, now_utc: datetime, raw_items: list[dict[str, Any]]) -> None:
        """Menyimpan hasil unduhan kalender ke disk agar hemat request."""
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "fetched_at_utc": now_utc.isoformat(),
                "events": raw_items,
            }
            self.cache_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            logger.debug("Gagal menyimpan cache berita lokal: %s", exc)

    def get_high_impact_events(
        self,
        now_utc: datetime | None = None,
        allow_network: bool = True,
    ) -> list[EconomicEvent]:
        """Mengembalikan daftar berita High-Impact dari memori, cache disk, atau feed."""
        now = now_utc or datetime.now(timezone.utc)
        if (
            self._events_cache is not None
            and self._last_loaded_utc is not None
            and (now - self._last_loaded_utc) <= self.cache_ttl
        ):
            return self._events_cache

        disk_events = self._load_from_disk_cache(now)
        if disk_events is not None:
            self._events_cache = disk_events
            self._last_loaded_utc = now
            return disk_events

        if not allow_network:
            return []

        try:
            resp = requests.get(
                self.feed_url,
                headers={"User-Agent": "xauusd-mt5-analyst/1.0"},
                timeout=self.timeout_seconds,
            )
            resp.raise_for_status()
            raw_items = resp.json()
            if isinstance(raw_items, list):
                self._save_to_disk_cache(now, raw_items)
                events = self._parse_events(raw_items)
                self._events_cache = events
                self._last_loaded_utc = now
                logger.info(
                    "Kalender ekonomi diperbarui: %d berita High-Impact minggu ini.",
                    len(events),
                )
                return events
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Gagal memuat kalender berita ekonomi (%s); filter berita dilewati sementara.",
                exc,
            )

        return []

    def check_pair(
        self,
        pair: str,
        now_utc: datetime | None = None,
        events_override: list[EconomicEvent] | None = None,
        allow_network: bool = True,
    ) -> tuple[bool, str]:
        """Memeriksa apakah pair aman dari berita ekonomi berdampak tinggi.

        Returns:
            Tuple `(is_safe, reason_text)`. `is_safe=False` jika sedang dalam
            jendela ±`window_minutes` dari berita High-Impact yang relevan.
        """
        if not self.enabled or self.window_minutes <= 0:
            return True, "Filter berita ekonomi dinonaktifkan."

        norm_pair = pair.strip().upper()
        if "BTC" in norm_pair and not self.apply_to_btc:
            return True, "BTCUSD dikecualikan dari filter berita USD."

        now = now_utc or datetime.now(timezone.utc)
        events = (
            events_override
            if events_override is not None
            else self.get_high_impact_events(now_utc=now, allow_network=allow_network)
        )

        window = timedelta(minutes=self.window_minutes)
        for ev in events:
            if self.currencies and ev.country not in self.currencies:
                continue
            delta = abs(ev.event_time_utc - now)
            if delta <= window:
                minutes_diff = int(round((ev.event_time_utc - now).total_seconds() / 60.0))
                if minutes_diff >= 0:
                    timing = f"dalam {minutes_diff} menit ({ev.event_time_wib_str})"
                else:
                    timing = f"{abs(minutes_diff)} menit lalu ({ev.event_time_wib_str})"
                return (
                    False,
                    f"Berita berdampak tinggi [{ev.country}] {ev.title} {timing} "
                    f"(batas aman ±{self.window_minutes} menit).",
                )

        return True, "Tidak ada berita ekonomi berdampak tinggi dalam jendela aman."
