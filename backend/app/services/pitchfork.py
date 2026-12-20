"""Pitchfork album reviews, from the official RSS feed.

The feed only holds the latest ~30 reviews (about six days), so it is polled every
few hours and every review is kept. Reviews are matched to new releases when the
releases are read, not when they are fetched, so a review published weeks after
an album came out still shows up on that album's week.

The feed has no scores and no separate artist field. The review URL slug is
"<artist>-<album>" (e.g. /reviews/albums/cameron-winter-dave-harrington-heavy-metal-redux/),
and the item title is the album, so the artist part is the slug minus the album.
"""
import logging
import re
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Dict, Iterable, List, Optional

import requests
from sqlalchemy.orm import Session

from app.models import PitchforkReview

logger = logging.getLogger(__name__)

FEED_URL = "https://pitchfork.com/feed/feed-album-reviews/rss"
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
        artist_slug = slug[: -len(title_slug)].rstrip("-") if title_slug and slug.endswith(title_slug) else None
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
            "published_at": published,
        })
    return reviews


def poll_feed(db: Session) -> int:
    """Fetch the feed and store reviews we haven't seen. Returns how many were new."""
    response = requests.get(FEED_URL, headers={"User-Agent": USER_AGENT}, timeout=REQUEST_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise RuntimeError(f"Pitchfork feed returned HTTP {response.status_code}")
    known = {url for (url,) in db.query(PitchforkReview.url)}
    new = 0
    for review in parse_feed(response.content):
        if review["url"] in known:
            continue
        db.add(PitchforkReview(**review, fetched_at=datetime.utcnow()))
        known.add(review["url"])
        new += 1
    db.commit()
    return new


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


def match_reviews(db: Session, releases: Iterable) -> Dict[int, PitchforkReview]:
    """Map release id -> Pitchfork review, matching album title and artist slugs."""
    releases = list(releases)
    by_title: Dict[str, List] = {}
    for release in releases:
        by_title.setdefault(slugify(release.album_title), []).append(release)
    if not by_title:
        return {}
    matches: Dict[int, PitchforkReview] = {}
    for review in db.query(PitchforkReview).filter(PitchforkReview.title_slug.in_(list(by_title))):
        for release in by_title.get(review.title_slug, []):
            if release.id not in matches and _artist_matches(review, release.artist_name):
                matches[release.id] = review
    return matches
