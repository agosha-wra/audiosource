from sqlalchemy import Column, Integer, BigInteger, String, Text, DateTime, ForeignKey, Boolean, UniqueConstraint
from sqlalchemy.orm import relationship
from datetime import datetime
from app.database import Base


class Artist(Base):
    __tablename__ = "artists"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(500), nullable=False, index=True)
    musicbrainz_id = Column(String(36), unique=True, nullable=True, index=True)
    sort_name = Column(String(500), nullable=True)
    disambiguation = Column(Text, nullable=True)
    country = Column(String(100), nullable=True)
    image_url = Column(Text, nullable=True)  # Artist photo URL
    discography_fetched = Column(Boolean, default=False)  # True if we've fetched all albums
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    albums = relationship("Album", back_populates="artist")


class Album(Base):
    __tablename__ = "albums"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(500), nullable=False, index=True)
    musicbrainz_id = Column(String(36), unique=True, nullable=True, index=True)
    artist_id = Column(Integer, ForeignKey("artists.id"), nullable=True)
    release_date = Column(String(50), nullable=True)
    release_type = Column(String(100), nullable=True)  # Album, EP, Single, etc.
    cover_art_url = Column(Text, nullable=True)
    folder_path = Column(Text, nullable=True, unique=True)  # NULL for missing albums
    track_count = Column(Integer, nullable=True)
    is_owned = Column(Boolean, default=True)  # True if we have it locally
    is_wishlisted = Column(Boolean, default=False)  # True if user wants this album
    is_scanned = Column(Boolean, default=False)
    # True if this album is in the user's Discogs collection (set by the Discogs import)
    from_discogs = Column(Boolean, default=False)
    # Discogs master/release page, from the MusicBrainz release group's URL links
    # (filled by the missing-albums check)
    discogs_url = Column(Text, nullable=True)
    # AOTY (Album of the Year) data
    critic_score = Column(Integer, nullable=True)  # 0-100 critic score from AOTY
    aoty_url = Column(Text, nullable=True)  # Link to album page on AOTY
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    artist = relationship("Artist", back_populates="albums")
    tracks = relationship("Track", back_populates="album", cascade="all, delete-orphan")


class Track(Base):
    __tablename__ = "tracks"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(500), nullable=False)
    album_id = Column(Integer, ForeignKey("albums.id"), nullable=False)
    track_number = Column(Integer, nullable=True)
    disc_number = Column(Integer, default=1)
    duration_seconds = Column(Integer, nullable=True)
    file_path = Column(Text, nullable=False, unique=True)
    file_format = Column(String(20), nullable=True)
    musicbrainz_id = Column(String(36), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    album = relationship("Album", back_populates="tracks")


class ScanStatus(Base):
    __tablename__ = "scan_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, scanning, completed, error
    current_folder = Column(Text, nullable=True)
    total_folders = Column(Integer, default=0)
    scanned_folders = Column(Integer, default=0)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=True)


class ScanSchedule(Base):
    __tablename__ = "scan_schedule"

    id = Column(Integer, primary_key=True, index=True)
    enabled = Column(Boolean, default=True)
    interval_hours = Column(Integer, default=24)  # Scan every N hours
    last_scan_at = Column(DateTime, nullable=True)
    next_scan_at = Column(DateTime, nullable=True)


class UpcomingReleasesStatus(Base):
    __tablename__ = "upcoming_releases_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, scanning, completed, error
    artists_checked = Column(Integer, default=0)
    total_artists = Column(Integer, default=0)
    releases_found = Column(Integer, default=0)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    last_check_at = Column(DateTime, nullable=True)
    last_discography_fetch_at = Column(DateTime, nullable=True)  # For daily fetch missing albums job
    error_message = Column(Text, nullable=True)


class ReleaseCheckReport(Base):
    """Summary of one run of the release checks (nightly or manual).

    A nightly run fills both sections; a manual run fills only the job that was
    launched. Each section is JSON: status, artists_checked, total_artists,
    added (list of {artist, title, release_date}), failures (list of
    {artist, error}), error, started_at, completed_at.
    """
    __tablename__ = "release_check_reports"

    id = Column(Integer, primary_key=True, index=True)
    trigger = Column(String(20), default="nightly")  # nightly, manual
    status = Column(String(20), default="running")  # running, completed, error, cancelled, interrupted
    started_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    upcoming = Column(Text, nullable=True)
    fetch_missing = Column(Text, nullable=True)
    seen = Column(Boolean, default=False, nullable=False)


class NewRelease(Base):
    """Weekly new releases (ListenBrainz, ranked by artist popularity; formerly AOTY/AllMusic)."""
    __tablename__ = "new_releases"

    id = Column(Integer, primary_key=True, index=True)
    artist_name = Column(String(500), nullable=False)
    album_title = Column(String(500), nullable=False)
    release_date = Column(String(50), nullable=True)  # e.g., "Oct 31"
    release_type = Column(String(100), nullable=True)  # LP, EP, etc.
    aoty_url = Column(Text, nullable=False, unique=True)  # Source album page URL (name predates the switch from AOTY)
    cover_art_url = Column(Text, nullable=True)
    critic_score = Column(Integer, nullable=True)  # 0-100; AOTY/AllMusic rows only
    num_critics = Column(Integer, nullable=True)  # AOTY rows only
    popularity = Column(BigInteger, nullable=True)  # ListenBrainz all-time listens of the top credited artist
    # False: not in the week's top list; only shown if Pitchfork reviews it.
    in_top = Column(Boolean, nullable=False, default=True, server_default="true")
    genre = Column(String(200), nullable=True)  # ListenBrainz tags, comma-separated
    musicbrainz_id = Column(String(36), nullable=True)  # release group
    artist_musicbrainz_id = Column(String(36), nullable=True)
    label = Column(String(300), nullable=True)  # AllMusic rows only
    review = Column(Text, nullable=True)  # AllMusic rows only
    review_author = Column(String(200), nullable=True)  # AllMusic rows only
    week_year = Column(Integer, nullable=False)  # e.g., 2025
    week_number = Column(Integer, nullable=False)  # e.g., 44
    scraped_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)


class HiddenNewRelease(Base):
    """An album the user hid from one week's new releases.

    Kept apart from new_releases on purpose: a refetch (manual or the nightly
    refresh) deletes and recreates that week's rows, which would drop a flag.
    Keyed by week + the release's source URL, which is stable across refetches.
    """
    __tablename__ = "hidden_new_releases"
    __table_args__ = (UniqueConstraint("week_year", "week_number", "source_url", name="uq_hidden_new_release"),)

    id = Column(Integer, primary_key=True, index=True)
    week_year = Column(Integer, nullable=False)
    week_number = Column(Integer, nullable=False)
    source_url = Column(Text, nullable=False)
    hidden_at = Column(DateTime, default=datetime.utcnow)


class PitchforkReview(Base):
    """A critic album review (kept; the sources only list the latest ones).
    The table name predates Northern Transmissions: source says which outlet."""
    __tablename__ = "pitchfork_reviews"

    id = Column(Integer, primary_key=True, index=True)
    source = Column(String(30), nullable=False, default="pitchfork", server_default="pitchfork")  # pitchfork, northern_transmissions
    url = Column(Text, nullable=False, unique=True)
    slug = Column(String(500), nullable=False)
    title = Column(String(500), nullable=False)
    title_slug = Column(String(500), nullable=False, index=True)
    artist_slug = Column(String(500), nullable=True)
    author = Column(String(200), nullable=True)
    summary = Column(Text, nullable=True)
    keywords = Column(String(300), nullable=True)  # e.g. "Sunday Review" (old albums)
    thumbnail_url = Column(Text, nullable=True)
    published_at = Column(DateTime, nullable=True)
    fetched_at = Column(DateTime, default=datetime.utcnow)
    # Filled by a MusicBrainz lookup after the poll (mb_checked once tried successfully)
    mb_checked = Column(Boolean, nullable=False, default=False, server_default="false")
    musicbrainz_id = Column(String(36), nullable=True)  # release group
    artist_name = Column(String(500), nullable=True)
    artist_musicbrainz_id = Column(String(36), nullable=True)
    release_date = Column(String(10), nullable=True)  # YYYY-MM-DD (may be YYYY or YYYY-MM)
    is_reissue = Column(Boolean, nullable=False, default=False, server_default="false")


class NewReleasesScrapeStatus(Base):
    """Status of the weekly new-releases fetch."""
    __tablename__ = "new_releases_scrape_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, scraping, completed, error
    last_scrape_at = Column(DateTime, nullable=True)
    next_scrape_at = Column(DateTime, nullable=True)
    albums_found = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)


class BannedSlskdUser(Base):
    """Soulseek users we should never download from again."""
    __tablename__ = "banned_slskd_users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Download(Base):
    """Tracks downloads from slskd."""
    __tablename__ = "downloads"

    id = Column(Integer, primary_key=True, index=True)
    album_id = Column(Integer, ForeignKey("albums.id"), nullable=True)
    
    # Album info (for display even if album is deleted)
    artist_name = Column(String(500), nullable=False)
    album_title = Column(String(500), nullable=False)
    
    # slskd info
    slskd_username = Column(String(255), nullable=True)  # User we're downloading from
    slskd_remote_folder = Column(Text, nullable=True)  # Remote path chosen at download start
    local_folder_path = Column(Text, nullable=True)  # Resolved path on disk for this download
    # True when the user pointed the album at an existing folder in the downloads dir
    # instead of searching Soulseek (no slskd user / remote folder involved).
    is_manual = Column(Boolean, default=False, nullable=False, server_default="false")
    # True once the individually failed files of the current source were re-queued
    # (done at most once per source, reset when a new source is picked).
    failed_files_retried = Column(Boolean, default=False, nullable=False, server_default="false")
    total_files = Column(Integer, default=0)
    completed_files = Column(Integer, default=0)
    total_bytes = Column(Integer, default=0)
    completed_bytes = Column(Integer, default=0)
    
    # Status
    # queued, pending, searching, downloading, matching, completed, pending_review, failed, moved, cancelled
    # "queued" = waiting in the batch queue; the queue releases one at a time (see slskd.py).
    status = Column(String(50), default="pending")
    error_message = Column(Text, nullable=True)
    
    # Beets tagging candidates (JSON array of match options)
    beets_candidates = Column(Text, nullable=True)
    # Beets applied match info (JSON with applied match details including MB ID)
    beets_applied_match = Column(Text, nullable=True)
    
    # Timestamps
    created_at = Column(DateTime, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    # When the download left the queue / was (re)started. The stuck-download timeout is
    # measured from here (falling back to created_at) so a long-queued album isn't
    # timed out the moment it is released.
    released_at = Column(DateTime, nullable=True)
    
    # Relationship
    album = relationship("Album")


class DownloadQueueState(Base):
    """
    Single-row table holding when we last started a Soulseek search. Persisted so the
    spacing between searches survives restarts - Soulseek bans clients that look like
    they are flooding the network.
    """
    __tablename__ = "download_queue_state"

    id = Column(Integer, primary_key=True)
    last_search_started_at = Column(DateTime, nullable=True)


class VinylRelease(Base):
    """Vinyl releases from r/vinylreleases that match library artists."""
    __tablename__ = "vinyl_releases"

    id = Column(Integer, primary_key=True, index=True)
    reddit_id = Column(String(50), unique=True, nullable=False, index=True)
    title = Column(Text, nullable=False)
    url = Column(Text, nullable=False)
    author = Column(String(100), nullable=True)
    score = Column(Integer, default=0)
    num_comments = Column(Integer, default=0)
    flair = Column(String(100), nullable=True)
    thumbnail = Column(Text, nullable=True)
    
    # Matched artist info
    matched_artist_id = Column(Integer, ForeignKey("artists.id"), nullable=True)
    matched_artist_name = Column(String(500), nullable=True)
    
    # User dismissed this release (won't show in list, won't be re-added)
    dismissed = Column(Boolean, default=False, index=True)
    
    # Timestamps
    posted_at = Column(DateTime, nullable=True)
    scraped_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationship
    matched_artist = relationship("Artist")


class VinylReleasesScrapeStatus(Base):
    """Status of the Reddit vinyl releases scraping."""
    __tablename__ = "vinyl_releases_scrape_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, scraping, completed, error
    last_scrape_at = Column(DateTime, nullable=True)
    posts_found = Column(Integer, default=0)
    matches_found = Column(Integer, default=0)
    current_post = Column(Integer, default=0)  # Progress: current post being processed
    total_posts = Column(Integer, default=0)   # Progress: total posts to process
    error_message = Column(Text, nullable=True)


class Concert(Base):
    """Upcoming concerts from Bandsintown for library artists."""
    __tablename__ = "concerts"

    id = Column(Integer, primary_key=True, index=True)
    bandsintown_id = Column(String(50), unique=True, nullable=False, index=True)
    
    # Artist info
    artist_id = Column(Integer, ForeignKey("artists.id"), nullable=True)
    artist_name = Column(String(500), nullable=False)
    
    # Event info
    event_date = Column(DateTime, nullable=False)
    venue_name = Column(String(500), nullable=True)
    venue_city = Column(String(200), nullable=True)
    venue_region = Column(String(200), nullable=True)  # State/Province
    venue_country = Column(String(100), nullable=True)
    
    # Links
    ticket_url = Column(Text, nullable=True)
    event_url = Column(Text, nullable=True)
    
    # Additional info
    lineup = Column(Text, nullable=True)  # Other artists on the bill
    description = Column(Text, nullable=True)
    
    # User dismissed this concert (won't show in list, won't be re-added)
    dismissed = Column(Boolean, default=False, index=True)
    
    # Timestamps
    scraped_at = Column(DateTime, default=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationship
    artist = relationship("Artist")


class ConcertScrapeStatus(Base):
    """Status of the Bandsintown concert scraping."""
    __tablename__ = "concert_scrape_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, scraping, completed, error
    last_scrape_at = Column(DateTime, nullable=True)
    artists_checked = Column(Integer, default=0)
    total_artists = Column(Integer, default=0)
    concerts_found = Column(Integer, default=0)
    current_artist = Column(Integer, default=0)  # Progress tracking
    error_message = Column(Text, nullable=True)


class UserSettings(Base):
    """User-configurable settings stored in the database."""
    __tablename__ = "user_settings"

    id = Column(Integer, primary_key=True, index=True)
    concert_city = Column(String(200), nullable=True)  # Filter concerts by this city
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AOTYEnrichmentStatus(Base):
    """Status of the AOTY enrichment job that runs periodically."""
    __tablename__ = "aoty_enrichment_status"

    id = Column(Integer, primary_key=True, index=True)
    status = Column(String(50), default="idle")  # idle, running, completed, error
    last_run_at = Column(DateTime, nullable=True)
    last_artist_id = Column(Integer, nullable=True)  # Last artist processed (for round-robin)
    last_artist_name = Column(String(500), nullable=True)
    albums_enriched = Column(Integer, default=0)  # Total albums enriched in last run
    total_albums_enriched = Column(Integer, default=0)  # Grand total
    error_message = Column(Text, nullable=True)
