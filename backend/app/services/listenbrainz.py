"""Weekly new releases from ListenBrainz, ranked by artist popularity.

Two official API calls per week, no key needed:
  1. /1/explore/fresh-releases: every release MusicBrainz knows for the week.
     (Its listen_count is always 0, so it can't rank anything by itself.)
  2. /1/popularity/artist: all-time listen counts for those artists, which we
     use as the ranking: a big artist's new album comes first.

This ranks how popular the *artist* is, not how good the *album* is: there are
no reviews or ratings here. (AOTY and AllMusic, which had ratings, both put a
Cloudflare bot challenge in front of automated requests.)
"""
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Tuple

import requests
from sqlalchemy.orm import Session

from app.models import NewRelease, NewReleasesScrapeStatus

logger = logging.getLogger(__name__)

API_BASE = "https://api.listenbrainz.org/1"
USER_AGENT = "AudioSource/2.0 (self-hosted music library; weekly new-releases check)"
REQUEST_TIMEOUT_SECONDS = 30
POPULARITY_BATCH = 500
TOP_N = 40
EXTRAS_KEEP_WEEKS = 12  # how long non-top albums wait for a Pitchfork review
VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"

# Reissues and variants of an old album would otherwise rank on the artist's fame.
RELEASE_TYPES = ("Album", "EP")  # ranked together; the card tags EPs
VARIANT_TITLE = re.compile(
    r"\b(anniversary|instrumentals?|remaster(ed)?|deluxe|expanded|edition|reissue|"
    r"demos?|karaoke|a\s?cappella|acapella|live at|live in|greatest hits|best of)\b",
    re.IGNORECASE,
)


def week_bounds(year: int, week: int) -> Tuple[date, date]:
    """Monday and Sunday of an ISO week."""
    return date.fromisocalendar(year, week, 1), date.fromisocalendar(year, week, 7)


def current_iso_week() -> Tuple[int, int]:
    iso = datetime.utcnow().isocalendar()
    return iso[0], iso[1]


def previous_iso_week(year: int, week: int) -> Tuple[int, int]:
    iso = (date.fromisocalendar(year, week, 1) - timedelta(days=7)).isocalendar()
    return iso[0], iso[1]


def _session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def fetch_week_albums(http: requests.Session, year: int, week: int) -> List[Dict[str, Any]]:
    """Every album and EP released in the ISO week. "candidate" marks the ones eligible for
    the top list: no compilations/live/soundtracks, no anniversary editions etc.
    The rest are still kept so a later Pitchfork review can surface them."""
    monday, sunday = week_bounds(year, week)
    response = http.get(
        f"{API_BASE}/explore/fresh-releases/",
        params={"release_date": sunday.isoformat(), "days": 6, "past": "true", "future": "false"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        raise RuntimeError(f"ListenBrainz fresh-releases returned HTTP {response.status_code}")
    if "json" not in response.headers.get("content-type", ""):
        # Seen Dec 2026: a "Verifying your browser" bot-check page served with HTTP 200.
        raise RuntimeError("ListenBrainz returned a browser-check page instead of data (bot protection); try again later")
    releases = response.json().get("payload", {}).get("releases", [])

    albums, seen_groups = [], set()
    for r in releases:
        if r.get("release_group_primary_type") not in RELEASE_TYPES:
            continue
        if not (monday.isoformat() <= (r.get("release_date") or "") <= sunday.isoformat()):
            continue
        artist_mbids = [m for m in (r.get("artist_mbids") or []) if m != VARIOUS_ARTISTS_MBID]
        group = r.get("release_group_mbid")
        if not artist_mbids or not group or group in seen_groups:
            continue
        seen_groups.add(group)
        candidate = not r.get("release_group_secondary_type") and not VARIANT_TITLE.search(r.get("release_name") or "")
        albums.append({**r, "artist_mbids": artist_mbids, "candidate": candidate})
    return albums


def fetch_artist_popularity(http: requests.Session, artist_mbids: List[str]) -> Dict[str, int]:
    """All-time listen count per artist MBID (missing artists count as 0)."""
    popularity: Dict[str, int] = {}
    unique = sorted(set(artist_mbids))
    for i in range(0, len(unique), POPULARITY_BATCH):
        response = http.post(
            f"{API_BASE}/popularity/artist",
            json={"artist_mbids": unique[i:i + POPULARITY_BATCH]},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            raise RuntimeError(f"ListenBrainz popularity returned HTTP {response.status_code}")
        for row in response.json():
            if row.get("artist_mbid"):
                popularity[row["artist_mbid"]] = row.get("total_listen_count") or 0
    return popularity


def rank_albums(albums: List[Dict[str, Any]], popularity: Dict[str, int], top_n: int = TOP_N) -> List[Dict[str, Any]]:
    """Set each album's popularity (its most popular credited artist) and mark the
    top_n candidates with in_top. Returns every album, most popular first."""
    for album in albums:
        album["popularity"] = max(popularity.get(m, 0) for m in album["artist_mbids"])
    ranked = sorted(albums, key=lambda a: a["popularity"], reverse=True)
    top = [a for a in ranked if a["candidate"] and a["popularity"] > 0][:top_n]
    top_ids = {id(a) for a in top}
    for album in ranked:
        album["in_top"] = id(album) in top_ids
    return ranked


def _cover_url(album: Dict[str, Any]) -> str:
    if album.get("caa_id") and album.get("caa_release_mbid"):
        return f"https://coverartarchive.org/release/{album['caa_release_mbid']}/{album['caa_id']}-250.jpg"
    return f"https://coverartarchive.org/release-group/{album['release_group_mbid']}/front-250"


class ListenBrainzReleasesService:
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
        http = _session()
        albums = fetch_week_albums(http, year, week)
        logger.info(f"[LISTENBRAINZ] {year}-W{week}: {len(albums)} albums")
        if not albums:
            return []
        popularity = fetch_artist_popularity(http, [m for a in albums for m in a["artist_mbids"]])
        return rank_albums(albums, popularity)

    def save_week(self, year: int, week: int, albums: List[Dict[str, Any]]) -> int:
        """Replace the stored releases for a week (also drops older AOTY/AllMusic rows).
        Returns how many top-list albums the week has."""
        self.db.query(NewRelease).filter(
            NewRelease.week_year == year, NewRelease.week_number == week
        ).delete(synchronize_session=False)
        for album in albums:
            # MusicBrainz, not listenbrainz.org/album/: ListenBrainz album pages
            # only exist once its metadata cache has synced the album, which takes
            # a while for brand-new releases ("page not found" until then).
            url = f"https://musicbrainz.org/release-group/{album['release_group_mbid']}"
            # The URL column is unique, but an album can come out in two weeks (e.g.
            # digital, then CD/vinyl). It belongs to the earliest one: skip it here if
            # an earlier week has it, move it here if a later week has it.
            other = self.db.query(NewRelease).filter(NewRelease.aoty_url == url).first()
            if other is not None:
                if (other.week_year, other.week_number) < (year, week):
                    continue
                self.db.delete(other)
                self.db.flush()
            released = date.fromisoformat(album["release_date"])
            tags = [t for t in (album.get("release_tags") or []) if t][:3]
            self.db.add(NewRelease(
                artist_name=album.get("artist_credit_name") or "Unknown Artist",
                album_title=album.get("release_name") or "Unknown Album",
                release_date=f"{released:%b} {released.day}",
                release_type=album.get("release_group_primary_type") or "Album",
                aoty_url=url,  # column predates ListenBrainz; holds the source page URL
                cover_art_url=_cover_url(album),
                critic_score=None,
                popularity=album["popularity"],
                in_top=album["in_top"],
                genre=", ".join(tags) or None,
                musicbrainz_id=album["release_group_mbid"],
                artist_musicbrainz_id=album["artist_mbids"][0],
                week_year=year,
                week_number=week,
                scraped_at=datetime.utcnow(),
            ))
        self.db.commit()
        return self.db.query(NewRelease).filter(
            NewRelease.week_year == year, NewRelease.week_number == week, NewRelease.in_top == True
        ).count()

    def prune_old_extras(self, keep_weeks: int = EXTRAS_KEEP_WEEKS) -> int:
        """Drop non-top albums nobody reviewed once their week is keep_weeks old:
        they are only kept in case a late Pitchfork review surfaces them."""
        from app.services import pitchfork  # local import: pitchfork imports models too

        cutoff = (date.today() - timedelta(weeks=keep_weeks)).isocalendar()
        old_extras = self.db.query(NewRelease).filter(
            NewRelease.in_top == False,
            (NewRelease.week_year < cutoff[0])
            | ((NewRelease.week_year == cutoff[0]) & (NewRelease.week_number < cutoff[1])),
        ).all()
        reviewed = pitchfork.match_reviews(self.db, old_extras)
        doomed = [r.id for r in old_extras if r.id not in reviewed]
        if doomed:
            self.db.query(NewRelease).filter(NewRelease.id.in_(doomed)).delete(synchronize_session=False)
            self.db.commit()
        return len(doomed)

    def scrape_weeks(self, weeks: List[Tuple[int, int]]) -> Dict[str, Any]:
        """Fetch and store the given (year, week) pairs; status counts the first."""
        status = self.get_or_create_scrape_status()
        status.status = "scraping"
        status.last_scrape_at = datetime.utcnow()
        status.error_message = None
        self.db.commit()
        try:
            found_first = 0
            for i, (year, week) in enumerate(weeks):
                count = self.save_week(year, week, self.fetch_week(year, week))
                if i == 0:
                    found_first = count
            # save_week replaced those weeks' rows, including albums that were only
            # there because Pitchfork reviewed them: put those back.
            from app.services import pitchfork
            pitchfork.place_on_release_weeks(self.db)
            pruned = self.prune_old_extras()
            if pruned:
                logger.info(f"[LISTENBRAINZ] Pruned {pruned} old unreviewed extra albums")
            status.status = "completed"
            status.albums_found = found_first
        except Exception as e:
            self.db.rollback()
            logger.error(f"[LISTENBRAINZ] Fetch failed: {e}")
            status = self.get_or_create_scrape_status()
            status.status = "error"
            status.error_message = str(e)[:500]
        self.db.commit()
        return {"status": status.status, "albums_found": status.albums_found}

    def get_releases(self, year: int, week: int) -> List[NewRelease]:
        """Every stored album for the week (top list and extras), most popular first."""
        return (
            self.db.query(NewRelease)
            .filter(NewRelease.week_year == year, NewRelease.week_number == week)
            .order_by(
                NewRelease.popularity.desc().nullslast(),
                NewRelease.critic_score.desc().nullslast(),
                NewRelease.id.asc(),
            )
            .all()
        )

    def get_latest_releases(self) -> List[NewRelease]:
        latest = self.db.query(NewRelease).order_by(
            NewRelease.week_year.desc(), NewRelease.week_number.desc()
        ).first()
        if not latest:
            return []
        return self.get_releases(latest.week_year, latest.week_number)
