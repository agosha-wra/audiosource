"""Weekly new releases from AllMusic's "Featured New Releases" pages.

Not the separate Editors' Choice list (/newreleases/editorschoice).

AllMusic has no API. Each week's picks are a plain server-rendered page,
/newreleases/YYYYMMDD keyed by the release Friday, that allows general clients in
robots.txt. We read one page per week, with an honest User-Agent, and nothing
else. (The previous source, Album of the Year, now blocks automated access.)
"""
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from sqlalchemy.orm import Session

from app.models import NewRelease, NewReleasesScrapeStatus

logger = logging.getLogger(__name__)

BASE_URL = "https://www.allmusic.com"
USER_AGENT = "AudioSource/2.0 (self-hosted music library; weekly new-releases check)"
REQUEST_TIMEOUT_SECONDS = 20


class AllMusicNotPublished(Exception):
    """AllMusic hasn't published its picks for this week yet."""


def friday_of_iso_week(year: int, week: int) -> date:
    """AllMusic keys each week by its release Friday."""
    return date.fromisocalendar(year, week, 5)


def current_iso_week() -> Tuple[int, int]:
    iso = datetime.utcnow().isocalendar()
    return iso[0], iso[1]


def previous_iso_week(year: int, week: int) -> Tuple[int, int]:
    monday = date.fromisocalendar(year, week, 1)
    iso = date.fromordinal(monday.toordinal() - 7).isocalendar()
    return iso[0], iso[1]


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node else ""


def _absolute(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return url if url.startswith("http") else f"{BASE_URL}{url}"


def _largest_cover(img) -> Optional[str]:
    """Pick the biggest entry from srcset (e.g. the 400w one), falling back to src."""
    if not img:
        return None
    best, best_width = img.get("src"), 0
    for part in (img.get("srcset") or "").split(","):
        bits = part.strip().split()
        if len(bits) == 2 and bits[1].endswith("w") and bits[1][:-1].isdigit():
            width = int(bits[1][:-1])
            if width > best_width:
                best, best_width = bits[0], width
    return best


def parse_week_page(html: str) -> List[Dict[str, Any]]:
    """Parse a /newreleases/YYYYMMDD page into release dicts (page order kept).

    Raises AllMusicNotPublished when the page says the week has no picks yet.
    """
    soup = BeautifulSoup(html, "lxml")
    items = soup.select("article.newReleaseItem")
    if not items:
        if soup.select_one(".noResultsMsg"):
            raise AllMusicNotPublished()
        raise ValueError("AllMusic page had no releases and no 'no results' message; the layout may have changed")

    releases = []
    for item in items:
        title_link = item.select_one(".title a")
        if not title_link:
            continue
        artist_box = item.select_one(".artist")
        artists = [_text(a) for a in artist_box.select("a")] if artist_box else []
        artist_name = " & ".join(a for a in artists if a) or _text(artist_box) or "Various Artists"

        rating = None
        rating_node = item.select_one(".allmusicRating")
        if rating_node:
            for cls in rating_node.get("class", []):
                m = re.fullmatch(r"ratingAllmusic(\d+)", cls)
                if m and int(m.group(1)) > 0:
                    rating = int(m.group(1))  # 0-10, i.e. half stars

        review_node = item.select_one(".headlineReview")
        author = None
        review = None
        if review_node:
            author_node = review_node.select_one(".author")
            if author_node:
                author = _text(author_node).lstrip("—–- ").strip() or None
                author_node.extract()
            review = _text(review_node) or None

        genres = [_text(a) for a in item.select(".genres a")]
        releases.append({
            "artist_name": artist_name,
            "album_title": _text(title_link),
            "url": _absolute(title_link.get("href")),
            "cover_art_url": _largest_cover(item.select_one(".nrImage img, img")),
            "label": _text(item.select_one(".labels")) or None,
            "genre": ", ".join(g for g in genres if g) or None,
            "critic_score": rating * 10 if rating is not None else None,
            "review": review,
            "review_author": author,
        })
    return releases


class AllMusicService:
    def __init__(self, db: Session):
        self.db = db

    def get_or_create_scrape_status(self) -> NewReleasesScrapeStatus:
        status = self.db.query(NewReleasesScrapeStatus).first()
        if not status:
            status = NewReleasesScrapeStatus(status="idle")
            self.db.add(status)
            self.db.commit()
            self.db.refresh(status)
        return status

    def fetch_week(self, year: int, week: int) -> List[Dict[str, Any]]:
        friday = friday_of_iso_week(year, week)
        url = f"{BASE_URL}/newreleases/{friday:%Y%m%d}"
        logger.info(f"[ALLMUSIC] Fetching {url}")
        response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS)
        if response.status_code != 200:
            raise RuntimeError(f"AllMusic returned HTTP {response.status_code} for {url}")
        return parse_week_page(response.text)

    def save_week(self, year: int, week: int, releases: List[Dict[str, Any]]) -> int:
        """Replace the stored picks for a week (also drops old AOTY rows for it)."""
        friday = friday_of_iso_week(year, week)
        self.db.query(NewRelease).filter(
            NewRelease.week_year == year, NewRelease.week_number == week
        ).delete(synchronize_session=False)
        seen_urls = set()
        for data in releases:
            if not data["url"] or data["url"] in seen_urls:
                continue
            seen_urls.add(data["url"])
            # The same album can appear in two weeks' pages; the URL column is unique.
            self.db.query(NewRelease).filter(NewRelease.aoty_url == data["url"]).delete(synchronize_session=False)
            self.db.add(NewRelease(
                artist_name=data["artist_name"],
                album_title=data["album_title"],
                release_date=f"{friday:%b} {friday.day}",
                release_type="Album",
                aoty_url=data["url"],  # column predates AllMusic; holds the source page URL
                cover_art_url=data["cover_art_url"],
                critic_score=data["critic_score"],
                num_critics=None,
                genre=data["genre"],
                label=data["label"],
                review=data["review"],
                review_author=data["review_author"],
                week_year=year,
                week_number=week,
                scraped_at=datetime.utcnow(),
            ))
        self.db.commit()
        return len(seen_urls)

    def scrape_weeks(self, weeks: List[Tuple[int, int]]) -> Dict[str, Any]:
        """Fetch and store the given (year, week) pairs; status reflects the first."""
        status = self.get_or_create_scrape_status()
        status.status = "scraping"
        status.last_scrape_at = datetime.utcnow()
        status.error_message = None
        self.db.commit()

        found_first = 0
        try:
            for i, (year, week) in enumerate(weeks):
                try:
                    count = self.save_week(year, week, self.fetch_week(year, week))
                except AllMusicNotPublished:
                    logger.info(f"[ALLMUSIC] Week {year}-W{week} not published yet")
                    count = 0
                if i == 0:
                    found_first = count
            status.status = "completed"
            status.albums_found = found_first
        except Exception as e:
            self.db.rollback()
            logger.error(f"[ALLMUSIC] Fetch failed: {e}")
            status = self.get_or_create_scrape_status()
            status.status = "error"
            status.error_message = str(e)[:500]
        self.db.commit()
        return {"status": status.status, "albums_found": status.albums_found}

    def get_releases(self, year: int, week: int, limit: int = 50) -> List[NewRelease]:
        return (
            self.db.query(NewRelease)
            .filter(NewRelease.week_year == year, NewRelease.week_number == week)
            .order_by(NewRelease.critic_score.desc().nullslast(), NewRelease.id.asc())
            .limit(limit)
            .all()
        )

    def get_latest_releases(self, limit: int = 50) -> List[NewRelease]:
        latest = self.db.query(NewRelease).order_by(
            NewRelease.week_year.desc(), NewRelease.week_number.desc()
        ).first()
        if not latest:
            return []
        return self.get_releases(latest.week_year, latest.week_number, limit)
