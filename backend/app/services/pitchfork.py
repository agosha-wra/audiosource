"""Critic album reviews: Pitchfork (RSS feed) and Northern Transmissions (WordPress
API; its RSS feed redirects to the homepage). Each stored review has a "source".

The feed only holds the latest ~30 reviews (about six days), so it is polled every
few hours and every review is kept. Reviews are matched to new releases when the
releases are read, not when they are fetched, so a review published weeks after
an album came out still shows up on that album's week.

The feed has no scores and no separate artist field. The review URL slug is
"<artist>-<album>" (e.g. /reviews/albums/cameron-winter-dave-harrington-heavy-metal-redux/),
and the item title is the album, so the artist part is the slug minus the album.

Northern Transmissions titles are "Artist – Album", occasionally the other way round
("Thanatos – Atlas Sound"); posts carry artist-<slug> classes that tell them apart.
"""
import html
import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Dict, Iterable, List, Optional

import musicbrainzngs
import requests
from sqlalchemy.orm import Session

from app.models import NewRelease, PitchforkReview

logger = logging.getLogger(__name__)

FEED_URL = "https://pitchfork.com/feed/feed-album-reviews/rss"
# Album Review category; 30 posts is about two months of reviews.
NT_POSTS_URL = (
    "https://northerntransmissions.com/wp-json/wp/v2/posts?categories=15&per_page=30"
    "&_fields=link,slug,date_gmt,title,excerpt,class_list,yoast_head_json"
)
SOURCE_LABELS = {"pitchfork": "Pitchfork", "northern_transmissions": "Northern Transmissions"}
SUMMARY_MAX_CHARS = 240
MEDIA_NS = "{http://search.yahoo.com/mrss/}"
# Reviews of old music (Sunday Review, reissues, archival sets) aren't new releases.
REISSUE_TEXT = re.compile(
    r"\b(reissues?|reissued|archival|anniversary|box set|boxed set|compilation|remaster(ed)?|"
    r"from the vault|vault|unearthed|previously unreleased)\b",
    re.IGNORECASE,
)
REISSUE_MAX_AGE_DAYS = 365  # released more than a year before the review: old music
USER_AGENT = "AudioSource/2.0 (self-hosted music library; album review feed)"
REQUEST_TIMEOUT_SECONDS = 20


def slugify(text: str) -> str:
    """'Cameron Winter & Dave Harrington' -> 'cameron-winter-dave-harrington'."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"['’`]", "", text.lower())
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def parse_feed(xml_bytes: bytes) -> List[Dict]:
    root = ET.fromstring(xml_bytes)
    reviews = []
    for item in root.iter("item"):
        url = (item.findtext("link") or "").strip()
        title = (item.findtext("title") or "").strip()
        if "/reviews/albums/" not in url or not title:
            continue
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        title_slug = slugify(title)
        # Pitchfork sometimes spells "&" as "and" in the URL ("ralf-and-florian").
        artist_slug = None
        for suffix in (title_slug, slugify(title.replace("&", " and "))):
            if suffix and slug.endswith(suffix) and len(slug) > len(suffix):
                artist_slug = slug[: -len(suffix)].rstrip("-") or None
                break
        if artist_slug is None:
            # Punctuation can slug differently ("1981–1986" vs "1981-1986"): cut the URL
            # slug where the title's first words start.
            head = "-".join(title_slug.split("-")[:2])
            pos = slug.find(f"-{head}") if head else -1
            if pos > 0:
                artist_slug = slug[:pos]
        published = None
        if item.findtext("pubDate"):
            try:
                published = parsedate_to_datetime(item.findtext("pubDate")).replace(tzinfo=None)
            except (TypeError, ValueError):
                pass
        reviews.append({
            "url": url,
            "slug": slug,
            "title": title,
            "title_slug": title_slug,
            "artist_slug": artist_slug,
            "author": (item.findtext("{http://purl.org/dc/elements/1.1/}creator") or "").strip() or None,
            "summary": (item.findtext("description") or "").strip() or None,
            "keywords": (item.findtext(f"{MEDIA_NS}keywords") or "").strip()[:300] or None,
            "thumbnail_url": (item.find(f"{MEDIA_NS}thumbnail").get("url") if item.find(f"{MEDIA_NS}thumbnail") is not None else None),
            "published_at": published,
            "source": "pitchfork",
        })
    return reviews


def _plain_text(fragment: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", fragment or ""))
    return re.sub(r"\s+", " ", text).strip()


def _first_sentences(text: str, limit: int = SUMMARY_MAX_CHARS) -> Optional[str]:
    """Whole sentences up to limit characters (the first one cut if it's longer)."""
    text = re.sub(r"\s*(\[…\]|\[\.\.\.\]|…)\s*$", "", text or "").strip()
    if not text:
        return None
    summary = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if summary and len(summary) + len(sentence) + 1 > limit:
            break
        summary = f"{summary} {sentence}".strip()
    if len(summary) > limit:
        summary = summary[:limit].rsplit(" ", 1)[0] + "…"
    return summary


def _nt_critic(description: Optional[str]) -> Optional[str]:
    """"Highway to Hell by Star Moles album review by Samuel Leon for Northern Transmissions…" -> "Samuel Leon"."""
    match = re.search(r"\breview by (.+?) for Northern Transmissions", description or "", re.IGNORECASE)
    return match.group(1).strip()[:200] if match else None


def parse_nt_posts(posts: List[Dict]) -> List[Dict]:
    reviews = []
    for post in posts:
        url = (post.get("link") or "").strip()
        title = _plain_text((post.get("title") or {}).get("rendered", ""))
        parts = re.split(r"\s+[–—-]\s+", title, maxsplit=1)
        if not url or len(parts) != 2:
            continue
        artist, album = (p.strip() for p in parts)
        tagged = {c[len("artist-"):].replace("_", "-") for c in post.get("class_list") or [] if c.startswith("artist-")}
        if tagged and slugify(album) in tagged and slugify(artist) not in tagged:
            artist, album = album, artist  # "Album – Artist"
        if not artist or not album:
            continue
        meta = post.get("yoast_head_json") or {}
        images = meta.get("og_image") or []
        published = None
        if post.get("date_gmt"):
            try:
                published = datetime.strptime(post["date_gmt"][:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                pass
        reviews.append({
            "url": url,
            "slug": post.get("slug") or url.rstrip("/").rsplit("/", 1)[-1],
            "title": album,
            "title_slug": slugify(album),
            "artist_slug": slugify(artist) or None,
            "artist_name": artist,  # replaced by the MusicBrainz credit when found
            # The post author is the site's editor; the critic is named in the description.
            "author": _nt_critic(meta.get("description") or meta.get("og_description")),
            "summary": _first_sentences(_plain_text((post.get("excerpt") or {}).get("rendered", ""))),
            "keywords": None,
            "thumbnail_url": images[0].get("url") if images and isinstance(images[0], dict) else None,
            "published_at": published,
            "source": "northern_transmissions",
        })
    return reviews


def _fetch_pitchfork() -> List[Dict]:
    response = requests.get(FEED_URL, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")
    return parse_feed(response.content)


def _fetch_northern_transmissions() -> List[Dict]:
    response = requests.get(NT_POSTS_URL, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")
    return parse_nt_posts(response.json())


FETCHERS = (("pitchfork", _fetch_pitchfork), ("northern_transmissions", _fetch_northern_transmissions))


def poll_feed(db: Session) -> Dict[str, int]:
    """Fetch every review source and store reviews we haven't seen. Returns new
    reviews per source; a source that fails doesn't stop the others."""
    known = {url for (url,) in db.query(PitchforkReview.url)}
    counts: Dict[str, int] = {}
    errors = []
    for source, fetch in FETCHERS:
        try:
            parsed = fetch()
        except Exception as e:
            errors.append(f"{SOURCE_LABELS[source]}: {e}")
            continue
        new = 0
        for review in parsed:
            if review["url"] in known:
                continue
            db.add(PitchforkReview(**review, fetched_at=datetime.utcnow()))
            known.add(review["url"])
            new += 1
        db.commit()
        counts[source] = new
    if errors:
        logger.warning(f"[REVIEWS] Fetch failed: {'; '.join(errors)}")
        if not counts:
            raise RuntimeError("; ".join(errors))
    return counts


def _artist_matches(review: PitchforkReview, artist_name: str) -> bool:
    if not review.artist_slug:
        return False
    full = slugify(artist_name)
    if review.artist_slug == full:
        return True
    # "Erykah Badu & The Alchemist" vs a review slugged for one of them, or the
    # other way round; require a whole-word prefix so "cam" doesn't match "cameron".
    first = slugify(re.split(r"\s*(?:&|,|\bfeat\.?|\bwith\b|\band\b|/)\s*", artist_name)[0])
    review_is_longer = bool(first) and (review.artist_slug + "-").startswith(first + "-")
    release_is_longer = (full + "-").startswith(review.artist_slug + "-")
    return review_is_longer or release_is_longer


def match_reviews(db: Session, releases: Iterable) -> Dict[int, List[PitchforkReview]]:
    """Map release id -> its reviews (at most one per source, earliest first),
    matching album title and artist slugs."""
    releases = list(releases)
    by_title: Dict[str, List] = {}
    for release in releases:
        by_title.setdefault(slugify(release.album_title), []).append(release)
    if not by_title:
        return {}
    matches: Dict[int, List[PitchforkReview]] = {}
    query = db.query(PitchforkReview).filter(PitchforkReview.title_slug.in_(list(by_title)))
    for review in query.order_by(PitchforkReview.published_at, PitchforkReview.id):
        for release in by_title.get(review.title_slug, []):
            found = matches.get(release.id, [])
            if all(r.source != review.source for r in found) and _artist_matches(review, release.artist_name):
                matches[release.id] = found + [review]
    return matches


def display_artist(review: PitchforkReview) -> str:
    """MusicBrainz artist name if we found one, else a readable form of the URL slug."""
    if review.artist_name:
        return review.artist_name
    return (review.artist_slug or "Unknown artist").replace("-", " ").title()


def _parse_mb_date(value: Optional[str]) -> Optional[datetime]:
    """MusicBrainz dates are YYYY, YYYY-MM or YYYY-MM-DD; partial ones start the period."""
    for fmt, length in (("%Y-%m-%d", 10), ("%Y-%m", 7), ("%Y", 4)):
        if value and len(value) >= length:
            try:
                return datetime.strptime(value[:length], fmt)
            except ValueError:
                continue
    return None


def _is_reissue(review: PitchforkReview, release_date: Optional[str]) -> bool:
    if "sunday review" in (review.keywords or "").lower():
        return True
    if REISSUE_TEXT.search(f"{review.title} {review.summary or ''}"):
        return True
    released = _parse_mb_date(release_date)
    if released and review.published_at:
        return (review.published_at - released).days > REISSUE_MAX_AGE_DAYS
    return False


def lookup_on_musicbrainz(db: Session, limit: int = 20) -> int:
    """Find each new review's album on MusicBrainz (release group, artist, release
    date) and flag reissues. A failed lookup is retried on the next poll."""
    from app.services.musicbrainz import MusicBrainzService

    pending = db.query(PitchforkReview).filter(PitchforkReview.mb_checked == False).limit(limit).all()
    done = 0
    for review in pending:
        title = review.title.replace('"', "")
        try:
            MusicBrainzService._rate_limit()
            groups = musicbrainzngs.search_release_groups(query=f'releasegroup:"{title}"', limit=15).get("release-group-list", [])
        except Exception as e:
            logger.warning(f"[PITCHFORK] MusicBrainz lookup failed for {review.slug}: {e}")
            continue
        match = None
        for group in groups:
            if slugify(group.get("title", "")) != review.title_slug:
                continue
            credits = [c for c in group.get("artist-credit", []) if isinstance(c, dict)]
            names = [c.get("artist", {}).get("name") or c.get("name") for c in credits]
            joined = " ".join(n for n in names if n)
            stand_in = PitchforkReview(artist_slug=review.artist_slug)
            if review.artist_slug and (_artist_matches(stand_in, joined) or any(_artist_matches(stand_in, n) for n in names if n)):
                match = (group, credits)
                break
        if match:
            group, credits = match
            review.musicbrainz_id = group.get("id")
            review.artist_name = group.get("artist-credit-phrase") or (credits[0].get("artist", {}).get("name") if credits else None)
            review.artist_musicbrainz_id = credits[0].get("artist", {}).get("id") if credits else None
            review.release_date = (group.get("first-release-date") or None)
        review.is_reissue = _is_reissue(review, review.release_date)
        review.mb_checked = True
        db.commit()
        done += 1
    return done


def _iso_week(date_str: Optional[str]):
    if not date_str or len(date_str) < 10:
        return None  # needs a full date to pick a week
    try:
        iso = datetime.strptime(date_str[:10], "%Y-%m-%d").isocalendar()
    except ValueError:
        return None
    return iso[0], iso[1]


def place_on_release_weeks(db: Session) -> int:
    """Add each reviewed new album to the week it came out, so it shows there even
    if ListenBrainz didn't list it or the week was never fetched. Idempotent:
    an album already stored in any week (same MusicBrainz page) is left alone."""
    placed = 0
    added_urls = set()  # the session doesn't autoflush: two outlets reviewing one album
    for review in db.query(PitchforkReview).filter(
        PitchforkReview.mb_checked == True,
        PitchforkReview.is_reissue == False,
        PitchforkReview.musicbrainz_id.isnot(None),
    ):
        week = _iso_week(review.release_date)
        if not week:
            continue
        url = f"https://musicbrainz.org/release-group/{review.musicbrainz_id}"
        if url in added_urls or db.query(NewRelease.id).filter(NewRelease.aoty_url == url).first():
            continue
        added_urls.add(url)
        released = datetime.strptime(review.release_date[:10], "%Y-%m-%d")
        db.add(NewRelease(
            artist_name=display_artist(review),
            album_title=review.title,
            release_date=f"{released:%b} {released.day}",
            release_type="Album",
            aoty_url=url,
            cover_art_url=f"https://coverartarchive.org/release-group/{review.musicbrainz_id}/front-250",
            popularity=None,
            in_top=False,
            musicbrainz_id=review.musicbrainz_id,
            artist_musicbrainz_id=review.artist_musicbrainz_id,
            week_year=week[0],
            week_number=week[1],
            scraped_at=datetime.utcnow(),
        ))
        placed += 1
    if placed:
        db.commit()
    return placed


def reviews_published_in_week(db: Session, year: int, week: int) -> List[PitchforkReview]:
    """Reviews of new music published in the ISO week, newest first."""
    from datetime import date, timedelta
    monday = date.fromisocalendar(year, week, 1)
    start = datetime(monday.year, monday.month, monday.day)
    end = start + timedelta(days=7)
    return (
        db.query(PitchforkReview)
        .filter(
            PitchforkReview.published_at >= start,
            PitchforkReview.published_at < end,
            PitchforkReview.is_reissue == False,
        )
        .order_by(PitchforkReview.published_at.desc())
        .all()
    )
