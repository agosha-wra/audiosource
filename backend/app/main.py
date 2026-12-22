from fastapi import FastAPI, Depends, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import os
import threading
import asyncio

from app.database import get_db, engine, Base, SessionLocal
from app.models import Album, Artist, ScanStatus, ScanSchedule, UpcomingReleasesStatus, Download, NewReleasesScrapeStatus, ReleaseCheckReport, NewRelease, HiddenNewRelease
from app.schemas import (
    AlbumResponse,
    AlbumDetailResponse,
    ArtistResponse,
    ArtistDetailResponse,
    ScanStatusResponse,
    ScanRequest,
    ScanScheduleResponse,
    ScanScheduleUpdate,
    WishlistAddRequest,
    MusicBrainzSearchResult,
    UpcomingReleasesStatusResponse,
    NewReleaseResponse,
    NewReleasesScrapeStatusResponse,
    DownloadResponse,
    SlskdStatusResponse,
    BannedSlskdUserResponse,
    BatchDownloadRequest,
    BatchDownloadResponse,
    ManualDownloadRequest,
    DownloadFolderListing,
    DiscogsImportRequest,
    DiscogsImportStatusResponse,
    DownloadQueueStatusResponse,
    MetadataMatchCandidate,
    ApplyMetadataRequest,
    AppSettingsResponse,
    SlskdSettingsResponse,
    BeetsCandidateResponse,
    BeetsAppliedMatchResponse,
    ReleaseCheckReportResponse,
    PitchforkReviewResponse,
    ReleaseReviewBadge,
)
from app.config import get_settings
from difflib import SequenceMatcher
from app.services.scanner import ScannerService, discography_lock
from app.services.musicbrainz import MusicBrainzService
from app.services import discogs_import
from app.services.upcoming import UpcomingReleasesService
from app.services.listenbrainz import ListenBrainzReleasesService, current_iso_week, previous_iso_week
from app.services import pitchfork

# Create tables
Base.metadata.create_all(bind=engine)

# Run migrations for new columns on existing tables
def run_migrations():
    """Add any missing columns to existing tables."""
    from sqlalchemy import text
    with engine.connect() as conn:
        # Check and add beets_candidates column to downloads table
        try:
            result = conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'downloads' AND column_name = 'beets_candidates'"
            ))
            if result.fetchone() is None:
                conn.execute(text("ALTER TABLE downloads ADD COLUMN beets_candidates TEXT"))
                conn.commit()
                print("Migration: Added beets_candidates column to downloads table")
        except Exception as e:
            print(f"Migration check failed (may be normal on first run): {e}")
        
        # Check and add beets_applied_match column to downloads table
        try:
            result = conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'downloads' AND column_name = 'beets_applied_match'"
            ))
            if result.fetchone() is None:
                conn.execute(text("ALTER TABLE downloads ADD COLUMN beets_applied_match TEXT"))
                conn.commit()
                print("Migration: Added beets_applied_match column to downloads table")
        except Exception as e:
            print(f"Migration check failed (may be normal on first run): {e}")

        # released_at: when a download left the batch queue / was restarted
        try:
            conn.execute(text("ALTER TABLE downloads ADD COLUMN IF NOT EXISTS released_at TIMESTAMP"))
            conn.commit()
        except Exception as e:
            print(f"Migration check failed (may be normal on first run): {e}")

        # is_manual: download created by pointing an album at a folder in the downloads dir
        try:
            conn.execute(text("ALTER TABLE downloads ADD COLUMN IF NOT EXISTS is_manual BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.commit()
        except Exception as e:
            print(f"Migration check failed (may be normal on first run): {e}")

        # failed_files_retried: failed files of the current source were re-queued once
        try:
            conn.execute(text("ALTER TABLE downloads ADD COLUMN IF NOT EXISTS failed_files_retried BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.commit()
        except Exception as e:
            print(f"Migration check failed (may be normal on first run): {e}")

        for col in ("slskd_remote_folder", "local_folder_path"):
            try:
                result = conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    f"WHERE table_name = 'downloads' AND column_name = '{col}'"
                ))
                if result.fetchone() is None:
                    conn.execute(text(f"ALTER TABLE downloads ADD COLUMN {col} TEXT"))
                    conn.commit()
                    print(f"Migration: Added {col} column to downloads table")
            except Exception as e:
                print(f"Migration check failed (may be normal on first run): {e}")

run_migrations()

app = FastAPI(
    title="AudioSource",
    description="A music library management application",
    version="2.0.25",
)

# CORS middleware for frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Background scan lock
_scan_lock = threading.Lock()
_scheduler_running = False


def run_scan_in_background(force_rescan: bool, cleanup_artists: bool = False):
    """Run the library scan in a background thread.

    cleanup_artists (nightly run): afterwards remove artists left with no owned
    or wishlisted album. Skipped if the scan didn't complete, since ownership may
    then be only partly updated.
    """
    db = SessionLocal()
    try:
        with _scan_lock:
            scanner = ScannerService(db)
            status = scanner.scan_library(force_rescan)
            if cleanup_artists and status.status == "completed":
                try:
                    removed = cleanup_orphan_artists(db)
                    print(f"Nightly artist cleanup removed {len(removed)} artist(s)")
                except Exception as e:
                    db.rollback()
                    print(f"Nightly artist cleanup failed: {e}")
    finally:
        db.close()


def _delete_artist_records(db: Session, artist: Artist) -> None:
    """Delete an artist with its (non-owned) albums, their tracks and downloads, and
    unlink vinyl releases / concerts. Caller checks ownership and commits."""
    from app.models import VinylRelease, Concert, Track

    db.query(VinylRelease).filter(VinylRelease.matched_artist_id == artist.id).update(
        {"matched_artist_id": None}, synchronize_session=False
    )
    db.query(Concert).filter(Concert.artist_id == artist.id).update(
        {"artist_id": None}, synchronize_session=False
    )
    album_ids = [a.id for a in db.query(Album.id).filter(Album.artist_id == artist.id).all()]
    if album_ids:
        db.query(Download).filter(Download.album_id.in_(album_ids)).delete(synchronize_session=False)
        db.query(Track).filter(Track.album_id.in_(album_ids)).delete(synchronize_session=False)
        db.query(Album).filter(Album.id.in_(album_ids)).delete(synchronize_session=False)
    db.delete(artist)


def find_orphan_artists(db: Session) -> List[Artist]:
    """Artists with no owned and no wishlisted album. Artists with any download
    record are kept so download history isn't wiped behind the user's back."""
    from sqlalchemy import exists, and_, or_
    keep_album = exists().where(and_(
        Album.artist_id == Artist.id,
        or_(Album.is_owned == True, Album.is_wishlisted == True),
    ))
    has_download = exists().where(and_(
        Album.artist_id == Artist.id,
        Download.album_id == Album.id,
    ))
    return db.query(Artist).filter(~keep_album, ~has_download).order_by(Artist.name).all()


def cleanup_orphan_artists(db: Session) -> List[str]:
    """Delete every orphan artist (see find_orphan_artists). Returns their names.
    Waits for a running discography fetch (started at the end of each scan), which
    otherwise crashes when an artist it's working on disappears."""
    with discography_lock:
        artists = find_orphan_artists(db)
        names = [a.name for a in artists]
        for artist in artists:
            _delete_artist_records(db, artist)
        db.commit()
    return names


# Forward declare vinyl scrape function (defined later, used in scheduler)
_vinyl_lock = threading.Lock()

def run_vinyl_scrape_in_background():
    """Run the vinyl releases scrape in a background thread."""
    print("[VINYL] Background task started")
    from app.services.reddit import RedditService
    db = SessionLocal()
    try:
        print("[VINYL] Acquiring lock...")
        with _vinyl_lock:
            print("[VINYL] Lock acquired, starting scrape...")
            service = RedditService(db)
            result = service.scrape_vinyl_releases(is_background=True)
            print(f"[VINYL] Scrape result: {result}")
    except Exception as e:
        import traceback
        print(f"[VINYL] Background task error: {e}")
        print(f"[VINYL] Traceback: {traceback.format_exc()}")
    finally:
        db.close()
        print("[VINYL] Background task finished")


# Forward declare concert scrape function
_concert_lock = threading.Lock()

def run_concert_scrape_in_background():
    """Run the concert scrape in a background thread."""
    print("[CONCERTS] Background task started")
    from app.services.bandsintown import BandsintownService
    db = SessionLocal()
    try:
        with _concert_lock:
            service = BandsintownService(db)
            result = service.scrape_concerts()
            print(f"[CONCERTS] Scrape result: {result}")
    except Exception as e:
        import traceback
        print(f"[CONCERTS] Background task error: {e}")
        print(f"[CONCERTS] Traceback: {traceback.format_exc()}")
    finally:
        db.close()
        print("[CONCERTS] Background task finished")


# Pitchfork's review feed holds ~6 days of reviews; polling this often never misses one
# (Northern Transmissions is polled at the same time).
PITCHFORK_POLL_HOURS = 3
_pitchfork_last_poll: Optional[datetime] = None  # in memory: a restart polls right away


def run_pitchfork_poll():
    db = SessionLocal()
    try:
        new = pitchfork.poll_feed(db)
        if any(new.values()):
            stored = ", ".join(f"{pitchfork.SOURCE_LABELS[s]} {n}" for s, n in new.items() if n)
            print(f"[REVIEWS] Stored new reviews: {stored}")
    except Exception as e:
        print(f"[REVIEWS] Fetch failed: {e}")
    try:
        # Runs even if the poll failed: earlier lookups may still be pending.
        looked_up = pitchfork.lookup_on_musicbrainz(db)
        placed = pitchfork.place_on_release_weeks(db)
        if looked_up or placed:
            print(f"[REVIEWS] Looked up {looked_up} review(s) on MusicBrainz, added {placed} to their release week")
    except Exception as e:
        db.rollback()
        print(f"[REVIEWS] MusicBrainz lookup/placement failed: {e}")
    finally:
        db.close()


# Nightly release checks may only start within this many hours after the
# nightly hour (nightly_scan_hour, local time).
NIGHTLY_RELEASE_WINDOW_HOURS = 4


def nightly_trigger_utc(now_utc: datetime) -> datetime:
    """Today's nightly trigger (nightly_scan_hour in nightly_timezone, so it stays
    at the same local hour across daylight saving changes), as naive UTC."""
    settings = get_settings()
    try:
        tz = ZoneInfo(settings.nightly_timezone)
    except Exception:
        print(f"Unknown NIGHTLY_TIMEZONE {settings.nightly_timezone!r}; using UTC")
        tz = timezone.utc
    local_now = now_utc.replace(tzinfo=timezone.utc).astimezone(tz)
    local_trigger = local_now.replace(hour=settings.nightly_scan_hour, minute=0, second=0, microsecond=0)
    return local_trigger.astimezone(timezone.utc).replace(tzinfo=None)


async def scheduled_scan_loop():
    """Background loop that checks for scheduled scans and upcoming releases."""
    global _scheduler_running
    _scheduler_running = True
    
    while _scheduler_running:
        try:
            db = SessionLocal()
            try:
                now = datetime.utcnow()

                # Today's nightly trigger time (as UTC). Jobs are eligible any
                # time after this point in the (local) day, and run at most once
                # per day by comparing against last-run timestamps.
                today_trigger = nightly_trigger_utc(now)
                nightly_window_open = now >= today_trigger

                schedule = db.query(ScanSchedule).first()
                scan_started_this_tick = False
                if schedule and schedule.enabled and nightly_window_open:
                    # Run nightly library scan if we haven't already tonight
                    if schedule.last_scan_at is None or schedule.last_scan_at < today_trigger:
                        status = db.query(ScanStatus).first()
                        if not status or status.status not in ("scanning", "pending"):
                            print(f"Starting nightly library scan at {now}")
                            thread = threading.Thread(
                                target=run_scan_in_background,
                                args=(False, True)
                            )
                            thread.start()
                            scan_started_this_tick = True

                            schedule.last_scan_at = now
                            schedule.next_scan_at = today_trigger + timedelta(days=1)
                            db.commit()

                # Nightly release checks (upcoming releases, then missing albums).
                # Only started inside the nightly window so a restart during the
                # day doesn't kick off a long MusicBrainz crawl. The manual
                # buttons still work at any time. last_discography_fetch_at is
                # only written here, so it marks "the nightly run happened".
                upcoming_status = db.query(UpcomingReleasesStatus).first()
                in_release_window = (
                    today_trigger <= now < today_trigger + timedelta(hours=NIGHTLY_RELEASE_WINDOW_HOURS)
                )
                # Wait for tonight's library scan and the artist cleanup that follows
                # it (both run under _scan_lock): the cleanup deletes artists, which
                # used to crash a release check iterating over them.
                scan_status = db.query(ScanStatus).first()
                scan_due_tonight = bool(
                    schedule and schedule.enabled
                    and (schedule.last_scan_at is None or schedule.last_scan_at < today_trigger)
                )
                scan_busy = (
                    scan_started_this_tick
                    or _scan_lock.locked()
                    or (scan_status is not None and scan_status.status in ("scanning", "pending"))
                )
                if upcoming_status and in_release_window and not scan_due_tonight and not scan_busy:
                    upcoming_busy = upcoming_status.status in ("scanning", "pending")
                    already_ran = (
                        upcoming_status.last_discography_fetch_at is not None
                        and upcoming_status.last_discography_fetch_at >= today_trigger
                    )
                    if not already_ran and not upcoming_busy:
                        print(f"Starting nightly release checks at {now}")
                        # Mark preemptively so cancellations don't cause the
                        # scheduler to re-trigger this run the same night.
                        upcoming_status.last_discography_fetch_at = now
                        db.commit()
                        threading.Thread(
                            target=run_release_checks,
                            args=(["upcoming", "fetch_missing"], "nightly"),
                            daemon=True,
                        ).start()

                # Pitchfork review feed: only ~6 days deep, so poll every few hours.
                global _pitchfork_last_poll
                if (
                    _pitchfork_last_poll is None
                    or now - _pitchfork_last_poll > timedelta(hours=PITCHFORK_POLL_HOURS)
                ):
                    _pitchfork_last_poll = now
                    threading.Thread(target=run_pitchfork_poll, daemon=True).start()

                # Check for vinyl releases hourly
                from app.models import VinylReleasesScrapeStatus
                vinyl_status = db.query(VinylReleasesScrapeStatus).first()
                if vinyl_status:
                    should_scrape = (
                        vinyl_status.last_scrape_at is None or
                        (now - vinyl_status.last_scrape_at) > timedelta(hours=1)
                    )
                    if should_scrape and vinyl_status.status != "scraping":
                        print(f"Starting scheduled vinyl releases scrape at {now}")
                        thread = threading.Thread(target=run_vinyl_scrape_in_background)
                        thread.start()
                
                # Check for concerts daily
                from app.models import ConcertScrapeStatus
                concert_status = db.query(ConcertScrapeStatus).first()
                if concert_status:
                    should_scrape = (
                        concert_status.last_scrape_at is None or
                        (now - concert_status.last_scrape_at) > timedelta(hours=24)
                    )
                    if should_scrape and concert_status.status != "scraping":
                        print(f"Starting scheduled concert scrape at {now}")
                        thread = threading.Thread(target=run_concert_scrape_in_background)
                        thread.start()
                
                # Check for timed out downloads (every minute)
                service = SlskdService(db)
                timed_out = service.check_and_timeout_downloads(timeout_minutes=5)
                if timed_out > 0:
                    print(f"Timed out {timed_out} stuck downloads")
                
                # Nightly new-releases refresh (current + previous week: MusicBrainz
                # editors keep adding a week's releases for days afterwards).
                nr_status = db.query(NewReleasesScrapeStatus).first()
                if (
                    in_release_window
                    and not _aoty_is_running()
                    and (nr_status is None or nr_status.last_scrape_at is None or nr_status.last_scrape_at < today_trigger)
                ):
                    print(f"Starting nightly new releases refresh at {now}")
                    this_week = current_iso_week()
                    _aoty_set_running(True)
                    threading.Thread(
                        target=run_new_releases_fetch,
                        args=([this_week, previous_iso_week(*this_week)],),
                        daemon=True,
                    ).start()
            finally:
                db.close()
        except Exception as e:
            print(f"Scheduler error: {e}")
        
        # Check every minute
        await asyncio.sleep(60)


@app.on_event("startup")
async def startup_event():
    """Initialize scheduled scanning on startup."""
    # Run database migrations for new columns
    from sqlalchemy import text
    with engine.connect() as conn:
        # Add vinyl scrape progress columns if they don't exist
        try:
            conn.execute(text("ALTER TABLE vinyl_releases_scrape_status ADD COLUMN IF NOT EXISTS current_post INTEGER DEFAULT 0"))
            conn.execute(text("ALTER TABLE vinyl_releases_scrape_status ADD COLUMN IF NOT EXISTS total_posts INTEGER DEFAULT 0"))
            # Add dismissed column to vinyl_releases and concerts
            conn.execute(text("ALTER TABLE vinyl_releases ADD COLUMN IF NOT EXISTS dismissed BOOLEAN DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE concerts ADD COLUMN IF NOT EXISTS dismissed BOOLEAN DEFAULT FALSE"))
            # Add AOTY columns to albums
            conn.execute(text("ALTER TABLE albums ADD COLUMN IF NOT EXISTS critic_score INTEGER"))
            conn.execute(text("ALTER TABLE albums ADD COLUMN IF NOT EXISTS aoty_url TEXT"))
            # New-releases details (AllMusic, then ListenBrainz)
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS popularity BIGINT"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS in_top BOOLEAN NOT NULL DEFAULT TRUE"))
            # Pitchfork review enrichment (MusicBrainz lookup, reissue flag, thumbnail)
            for column_sql in (
                "keywords VARCHAR(300)", "thumbnail_url TEXT", "mb_checked BOOLEAN NOT NULL DEFAULT FALSE",
                "musicbrainz_id VARCHAR(36)", "artist_name VARCHAR(500)", "artist_musicbrainz_id VARCHAR(36)",
                "release_date VARCHAR(10)", "is_reissue BOOLEAN NOT NULL DEFAULT FALSE",
                "source VARCHAR(30) NOT NULL DEFAULT 'pitchfork'",
            ):
                conn.execute(text(f"ALTER TABLE pitchfork_reviews ADD COLUMN IF NOT EXISTS {column_sql}"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS musicbrainz_id VARCHAR(36)"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS artist_musicbrainz_id VARCHAR(36)"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS genre VARCHAR(200)"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS label VARCHAR(300)"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS review TEXT"))
            conn.execute(text("ALTER TABLE new_releases ADD COLUMN IF NOT EXISTS review_author VARCHAR(200)"))
            # Discogs tag (set by the Discogs collection import)
            conn.execute(text("ALTER TABLE albums ADD COLUMN IF NOT EXISTS from_discogs BOOLEAN DEFAULT FALSE"))
            conn.execute(text("ALTER TABLE albums ADD COLUMN IF NOT EXISTS discogs_url TEXT"))
            # Create AOTY enrichment status table if needed
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS aoty_enrichment_status (
                    id INTEGER PRIMARY KEY,
                    status VARCHAR(50) DEFAULT 'idle',
                    last_run_at TIMESTAMP,
                    last_artist_id INTEGER,
                    last_artist_name VARCHAR(500),
                    albums_enriched INTEGER DEFAULT 0,
                    total_albums_enriched INTEGER DEFAULT 0,
                    error_message TEXT
                )
            """))
            # Add last_discography_fetch_at column for scheduled fetch missing albums
            conn.execute(text("ALTER TABLE upcoming_releases_status ADD COLUMN IF NOT EXISTS last_discography_fetch_at TIMESTAMP"))
            conn.commit()
        except Exception as e:
            print(f"Migration note: {e}")
    
    recover_interrupted_release_checks()

    # 2.0.20 linked new releases to listenbrainz.org/album/, which 404s for albums
    # ListenBrainz hasn't synced yet; point them at MusicBrainz instead.
    try:
        with engine.connect() as conn:
            conn.execute(text(
                "UPDATE new_releases SET aoty_url = 'https://musicbrainz.org/release-group/' || musicbrainz_id "
                "WHERE aoty_url LIKE 'https://listenbrainz.org/album/%' AND musicbrainz_id IS NOT NULL"
            ))
            conn.commit()
    except Exception as e:
        print(f"Migration note (new release links): {e}")

    # Create default schedule if it doesn't exist
    db = SessionLocal()
    try:
        schedule = db.query(ScanSchedule).first()
        if not schedule:
            now = datetime.utcnow()
            next_trigger = nightly_trigger_utc(now)
            if next_trigger <= now:
                next_trigger += timedelta(days=1)
            schedule = ScanSchedule(
                enabled=True,
                interval_hours=24,  # kept for backwards compatibility; scheduler uses nightly hour
                next_scan_at=next_trigger,
            )
            db.add(schedule)
            db.commit()
    finally:
        db.close()
    
    # Start the scheduler
    asyncio.create_task(scheduled_scan_loop())

    # Start the download progress monitor
    recover_interrupted_downloads()
    _download_monitor_stop.clear()
    threading.Thread(target=download_monitor_loop, daemon=True, name="download-monitor-loop").start()
    threading.Thread(target=download_queue_loop, daemon=True, name="download-queue-loop").start()


@app.on_event("shutdown")
async def shutdown_event():
    """Stop the scheduler on shutdown."""
    global _scheduler_running
    _scheduler_running = False
    _download_monitor_stop.set()


@app.get("/")
def root():
    """Root endpoint."""
    return {"message": "AudioSource API", "version": "2.0.25"}


@app.get("/api/albums", response_model=List[AlbumResponse])
def list_albums(
    skip: int = 0,
    limit: int = 100,
    search: Optional[str] = None,
    owned_only: bool = True,
    sort: str = "title",
    db: Session = Depends(get_db)
):
    """List albums with optional search and sorting. By default only shows owned albums."""
    query = db.query(Album)

    if owned_only:
        query = query.filter(Album.is_owned == True)

    if search:
        search_term = f"%{search}%"
        query = query.filter(Album.title.ilike(search_term))

    # Apply sorting
    if sort == "title":
        query = query.order_by(Album.title)
    elif sort == "title_desc":
        query = query.order_by(Album.title.desc())
    elif sort == "date_added":
        query = query.order_by(Album.created_at.desc())
    elif sort == "release_date":
        query = query.order_by(Album.release_date.desc().nullslast())
    elif sort == "release_date_asc":
        query = query.order_by(Album.release_date.asc().nullsfirst())
    elif sort == "artist":
        query = query.join(Artist, isouter=True).order_by(Artist.name, Album.title)
    elif sort == "artist_desc":
        query = query.join(Artist, isouter=True).order_by(Artist.name.desc(), Album.title)
    else:
        query = query.order_by(Album.title)

    albums = query.offset(skip).limit(limit).all()
    return albums


@app.get("/api/albums/{album_id}", response_model=AlbumDetailResponse)
def get_album(album_id: int, db: Session = Depends(get_db)):
    """Get a specific album with its tracks."""
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    return album


@app.delete("/api/albums/{album_id}")
def delete_album(album_id: int, db: Session = Depends(get_db)):
    """
    Delete an album and its folder/files from the filesystem.
    If the artist has no albums left and no wishlisted items, delete the artist too.
    """
    import shutil
    import os
    
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    
    artist_id = album.artist_id
    folder_path = album.folder_path
    
    # Delete the folder and files from filesystem if it exists
    if folder_path and os.path.exists(folder_path):
        try:
            shutil.rmtree(folder_path)
        except Exception as e:
            print(f"Error deleting album folder {folder_path}: {e}")
            # Continue with database deletion even if filesystem delete fails
    
    # Delete associated downloads first (foreign key constraint)
    db.query(Download).filter(Download.album_id == album_id).delete()
    
    # Delete the album from database (tracks are cascade deleted via relationship)
    db.delete(album)
    db.commit()
    
    # Check if artist should be deleted (no albums left and no wishlisted items)
    if artist_id:
        remaining_albums = db.query(Album).filter(Album.artist_id == artist_id).count()
        if remaining_albums == 0:
            # Artist has no albums left, delete the artist
            artist = db.query(Artist).filter(Artist.id == artist_id).first()
            if artist:
                # Unlink vinyl releases and concerts from this artist first
                from app.models import VinylRelease, Concert
                db.query(VinylRelease).filter(VinylRelease.matched_artist_id == artist_id).update(
                    {"matched_artist_id": None}
                )
                db.query(Concert).filter(Concert.artist_id == artist_id).update(
                    {"artist_id": None}
                )
                db.delete(artist)
                db.commit()
                return {"message": "Album and artist deleted"}

    return {"message": "Album deleted"}


@app.post("/api/albums/refresh-covers")
def refresh_album_covers(
    force: bool = False,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db)
):
    """Refresh cover art URLs for albums. Use force=true to refresh all, otherwise only missing."""
    def refresh_covers_task(force_all: bool):
        db_local = SessionLocal()
        try:
            if force_all:
                # Refresh all albums with musicbrainz_id
                albums = db_local.query(Album).filter(
                    Album.musicbrainz_id != None
                ).all()
            else:
                # Only refresh albums without cover art
                albums = db_local.query(Album).filter(
                    Album.cover_art_url == None,
                    Album.musicbrainz_id != None
                ).all()
            
            refreshed = 0
            for album in albums:
                # Try to get release group ID from MusicBrainz
                release_details = MusicBrainzService.get_release_details(album.musicbrainz_id)
                if release_details:
                    release_group = release_details.get("release-group", {})
                    rg_id = release_group.get("id")
                    if rg_id:
                        album.cover_art_url = MusicBrainzService.get_release_group_cover_art_url(rg_id)
                        refreshed += 1
                    else:
                        # Fallback to release cover
                        album.cover_art_url = MusicBrainzService.get_cover_art_url(album.musicbrainz_id)
                        refreshed += 1
            
            db_local.commit()
            print(f"Refreshed cover art for {refreshed} albums")
        except Exception as e:
            print(f"Error refreshing covers: {e}")
        finally:
            db_local.close()
    
    if force:
        # Count all albums with musicbrainz_id
        count = db.query(Album).filter(Album.musicbrainz_id != None).count()
        if count > 0:
            background_tasks.add_task(refresh_covers_task, True)
            return {"message": f"Force refreshing cover art for {count} albums in the background"}
        else:
            return {"message": "No albums with MusicBrainz IDs to refresh"}
    else:
        # Count albums needing refresh
        count = db.query(Album).filter(
            Album.cover_art_url == None,
            Album.musicbrainz_id != None
        ).count()
        
        if count > 0:
            background_tasks.add_task(refresh_covers_task, False)
            return {"message": f"Refreshing cover art for {count} albums in the background"}
        else:
            return {"message": "No albums need cover art refresh"}


@app.get("/api/artists", response_model=List[ArtistDetailResponse])
def list_artists(
    skip: int = 0,
    limit: int = 100,
    sort: str = "name",
    search: str = "",
    db: Session = Depends(get_db)
):
    """List all artists with album counts."""
    from sqlalchemy import func
    
    # Subquery for owned album count
    owned_count_subq = db.query(
        Album.artist_id,
        func.count(Album.id).label('owned_count')
    ).filter(Album.is_owned == True).group_by(Album.artist_id).subquery()
    
    # Subquery for wishlisted album count
    wishlisted_count_subq = db.query(
        Album.artist_id,
        func.count(Album.id).label('wishlisted_count')
    ).filter(Album.is_owned == False, Album.is_wishlisted == True).group_by(Album.artist_id).subquery()
    
    # Base query with outerjoin to get counts
    query = db.query(Artist).outerjoin(
        owned_count_subq, Artist.id == owned_count_subq.c.artist_id
    ).outerjoin(
        wishlisted_count_subq, Artist.id == wishlisted_count_subq.c.artist_id
    )

    # Apply search filter
    if search:
        query = query.filter(Artist.name.ilike(f"%{search}%"))

    # Apply sorting
    if sort == "name":
        query = query.order_by(Artist.name)
    elif sort == "name_desc":
        query = query.order_by(Artist.name.desc())
    elif sort == "date_added":
        query = query.order_by(Artist.id.desc())
    elif sort == "owned_desc":
        query = query.order_by(func.coalesce(owned_count_subq.c.owned_count, 0).desc(), Artist.name)
    elif sort == "owned_asc":
        query = query.order_by(func.coalesce(owned_count_subq.c.owned_count, 0).asc(), Artist.name)
    elif sort == "wishlisted_desc":
        query = query.order_by(func.coalesce(wishlisted_count_subq.c.wishlisted_count, 0).desc(), Artist.name)
    elif sort == "wishlisted_asc":
        query = query.order_by(func.coalesce(wishlisted_count_subq.c.wishlisted_count, 0).asc(), Artist.name)
    else:
        query = query.order_by(Artist.name)

    artists = query.offset(skip).limit(limit).all()
    
    result = []
    for artist in artists:
        owned_count = db.query(Album).filter(
            Album.artist_id == artist.id,
            Album.is_owned == True
        ).count()
        # Missing albums NOT in wishlist
        missing_count = db.query(Album).filter(
            Album.artist_id == artist.id,
            Album.is_owned == False,
            Album.is_wishlisted == False
        ).count()
        # Missing albums in wishlist
        wishlisted_count = db.query(Album).filter(
            Album.artist_id == artist.id,
            Album.is_owned == False,
            Album.is_wishlisted == True
        ).count()
        
        artist_data = ArtistDetailResponse(
            id=artist.id,
            name=artist.name,
            musicbrainz_id=artist.musicbrainz_id,
            sort_name=artist.sort_name,
            country=artist.country,
            image_url=artist.image_url,
            created_at=artist.created_at,
            owned_album_count=owned_count,
            missing_album_count=missing_count,
            wishlisted_album_count=wishlisted_count
        )
        result.append(artist_data)
    
    return result


# Must stay above /api/artists/{artist_id}: routes match in declaration order and
# "cleanup" would otherwise be parsed as an artist id (422).
@app.get("/api/artists/cleanup")
def preview_artist_cleanup(db: Session = Depends(get_db)):
    """Artists that the cleanup would remove (no owned or wishlisted album)."""
    artists = find_orphan_artists(db)
    return {"count": len(artists), "names": [a.name for a in artists]}


@app.post("/api/artists/cleanup")
def run_artist_cleanup():
    """Remove artists with no owned or wishlisted album. Also runs nightly after
    the library scan. Refused while a scan runs (it may be adding albums)."""
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A library scan is running; try again when it's done")
    db = SessionLocal()
    try:
        names = cleanup_orphan_artists(db)
    finally:
        db.close()
        _scan_lock.release()
    return {"removed": len(names), "names": names}


@app.get("/api/artists/{artist_id}", response_model=ArtistDetailResponse)
def get_artist(artist_id: int, db: Session = Depends(get_db)):
    """Get a specific artist with album counts."""
    artist = db.query(Artist).filter(Artist.id == artist_id).first()
    if not artist:
        raise HTTPException(status_code=404, detail="Artist not found")
    
    owned_count = db.query(Album).filter(
        Album.artist_id == artist.id,
        Album.is_owned == True
    ).count()
    # Missing albums NOT in wishlist
    missing_count = db.query(Album).filter(
        Album.artist_id == artist.id,
        Album.is_owned == False,
        Album.is_wishlisted == False
    ).count()
    # Missing albums in wishlist
    wishlisted_count = db.query(Album).filter(
        Album.artist_id == artist.id,
        Album.is_owned == False,
        Album.is_wishlisted == True
    ).count()
    
    return ArtistDetailResponse(
        id=artist.id,
        name=artist.name,
        musicbrainz_id=artist.musicbrainz_id,
        sort_name=artist.sort_name,
        country=artist.country,
        image_url=artist.image_url,
        created_at=artist.created_at,
        owned_album_count=owned_count,
        missing_album_count=missing_count,
        wishlisted_album_count=wishlisted_count
    )


@app.get("/api/artists/{artist_id}/albums", response_model=List[AlbumResponse])
def get_artist_albums(
    artist_id: int,
    owned: Optional[bool] = None,
    db: Session = Depends(get_db)
):
    """
    Get all albums for a specific artist.
    Use owned=true for owned albums, owned=false for missing albums, or omit for all.
    """
    artist = db.query(Artist).filter(Artist.id == artist_id).first()
    if not artist:
        raise HTTPException(status_code=404, detail="Artist not found")
    
    query = db.query(Album).filter(Album.artist_id == artist_id)
    
    if owned is not None:
        query = query.filter(Album.is_owned == owned)
    
    # Sort: owned albums first, then by release date
    albums = query.order_by(Album.is_owned.desc(), Album.release_date.desc()).all()
    return albums


@app.post("/api/artists/refresh-images")
def refresh_artist_images(db: Session = Depends(get_db)):
    """Refresh images for all artists that don't have one."""
    from app.services.musicbrainz import MusicBrainzService
    
    artists = db.query(Artist).filter(
        Artist.musicbrainz_id != None,
        Artist.image_url == None
    ).all()
    
    updated = 0
    for artist in artists:
        try:
            image_url = MusicBrainzService.get_artist_image_url(artist.musicbrainz_id)
            if image_url:
                # Update using a direct query to ensure it persists
                db.query(Artist).filter(Artist.id == artist.id).update(
                    {"image_url": image_url}
                )
                db.commit()
                updated += 1
                print(f"Updated image for {artist.name}: {image_url}")
        except Exception as e:
            print(f"Error getting image for {artist.name}: {e}")
    
    return {"message": f"Updated {updated} artist images", "total_checked": len(artists)}


@app.delete("/api/artists/{artist_id}")
def delete_artist(artist_id: int, db: Session = Depends(get_db)):
    """
    Delete an artist and all their non-owned albums.
    Cannot delete artists that have owned albums.
    """
    artist = db.query(Artist).filter(Artist.id == artist_id).first()
    if not artist:
        raise HTTPException(status_code=404, detail="Artist not found")

    # Check if artist has owned albums
    owned_count = db.query(Album).filter(
        Album.artist_id == artist_id,
        Album.is_owned == True
    ).count()

    if owned_count > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete artist with {owned_count} owned album(s)"
        )

    _delete_artist_records(db, artist)
    db.commit()

    return {"message": "Artist deleted"}


@app.post("/api/scan", response_model=ScanStatusResponse)
def start_scan(
    request: ScanRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Start a library scan."""
    scanner = ScannerService(db)
    status = scanner.get_or_create_scan_status()

    # If already scanning, return current status
    if status.status == "scanning":
        return status

    # Mark as pending to indicate scan is queued
    status.status = "pending"
    db.commit()
    db.refresh(status)

    # Start background scan - the scanner will set status to "scanning"
    background_tasks.add_task(run_scan_in_background, request.force_rescan)

    return status


@app.get("/api/scan/status", response_model=ScanStatusResponse)
def get_scan_status(db: Session = Depends(get_db)):
    """Get the current scan status."""
    scanner = ScannerService(db)
    return scanner.get_or_create_scan_status()


@app.post("/api/scan/cancel", response_model=ScanStatusResponse)
def cancel_scan(db: Session = Depends(get_db)):
    """Cancel an ongoing library scan."""
    scanner = ScannerService(db)
    status = scanner.get_or_create_scan_status()
    
    if status.status == "scanning" or status.status == "pending":
        status.status = "cancelled"
        status.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(status)
    
    return status


@app.get("/api/scan/schedule", response_model=ScanScheduleResponse)
def get_scan_schedule(db: Session = Depends(get_db)):
    """Get the scan schedule settings."""
    schedule = db.query(ScanSchedule).first()
    if not schedule:
        schedule = ScanSchedule(enabled=True, interval_hours=24)
        db.add(schedule)
        db.commit()
        db.refresh(schedule)
    return schedule


@app.put("/api/scan/schedule", response_model=ScanScheduleResponse)
def update_scan_schedule(
    update: ScanScheduleUpdate,
    db: Session = Depends(get_db)
):
    """Update the scan schedule settings."""
    schedule = db.query(ScanSchedule).first()
    if not schedule:
        schedule = ScanSchedule(enabled=True, interval_hours=24)
        db.add(schedule)
    
    if update.enabled is not None:
        schedule.enabled = update.enabled
    if update.interval_hours is not None:
        schedule.interval_hours = update.interval_hours
        # Update next scan time
        if schedule.enabled:
            schedule.next_scan_at = datetime.utcnow() + timedelta(hours=update.interval_hours)
    
    db.commit()
    db.refresh(schedule)
    return schedule


@app.get("/api/stats")
def get_stats(db: Session = Depends(get_db)):
    """Get library statistics."""
    owned_album_count = db.query(Album).filter(Album.is_owned == True).count()
    missing_album_count = db.query(Album).filter(Album.is_owned == False).count()
    wishlisted_count = db.query(Album).filter(Album.is_wishlisted == True).count()
    artist_count = db.query(Artist).count()

    return {
        "album_count": owned_album_count,
        "missing_album_count": missing_album_count,
        "wishlist_count": wishlisted_count,
        "artist_count": artist_count,
    }


# ============ Wishlist Endpoints ============

@app.get("/api/wishlist", response_model=List[AlbumResponse])
def get_wishlist(sort: str = "date_added", db: Session = Depends(get_db)):
    """Get all wishlisted albums."""
    query = db.query(Album).filter(Album.is_wishlisted == True)
    if sort == "release_date":
        query = query.order_by(Album.release_date.desc().nullslast(), Album.title)
    elif sort == "artist":
        query = query.outerjoin(Artist).order_by(Artist.name, Album.title)
    elif sort == "album":
        query = query.order_by(Album.title)
    else:
        query = query.order_by(Album.created_at.desc(), Album.title)
    return query.all()


@app.post("/api/wishlist", response_model=AlbumResponse)
def add_to_wishlist(request: WishlistAddRequest, db: Session = Depends(get_db)):
    """Add an album to the wishlist."""
    
    # If album_id is provided, just mark existing album as wishlisted
    if request.album_id:
        album = db.query(Album).filter(Album.id == request.album_id).first()
        if not album:
            raise HTTPException(status_code=404, detail="Album not found")
        album.is_wishlisted = True
        db.commit()
        db.refresh(album)
        return album
    
    # Check if album already exists by MusicBrainz ID
    if request.musicbrainz_id:
        existing = db.query(Album).filter(Album.musicbrainz_id == request.musicbrainz_id).first()
        if existing:
            existing.is_wishlisted = True
            db.commit()
            db.refresh(existing)
            return existing
    
    # Check if album exists by title + artist name (for AOTY releases without MusicBrainz ID)
    if request.title and request.artist_name:
        existing = db.query(Album).join(Artist).filter(
            func.lower(Album.title) == func.lower(request.title),
            func.lower(Artist.name) == func.lower(request.artist_name)
        ).first()
        if existing:
            existing.is_wishlisted = True
            db.commit()
            db.refresh(existing)
            return existing
    
    # Need at least a title to create a new album
    if not request.title:
        raise HTTPException(status_code=400, detail="Either album_id, musicbrainz_id, or title is required")
    
    # Get or create artist
    artist = None
    if request.artist_musicbrainz_id:
        artist = db.query(Artist).filter(Artist.musicbrainz_id == request.artist_musicbrainz_id).first()
        if not artist and request.artist_name:
            artist = Artist(
                name=request.artist_name,
                musicbrainz_id=request.artist_musicbrainz_id
            )
            db.add(artist)
            db.commit()
            db.refresh(artist)
    elif request.artist_name:
        artist = db.query(Artist).filter(func.lower(Artist.name) == func.lower(request.artist_name)).first()
        if not artist:
            artist = Artist(name=request.artist_name)
            db.add(artist)
            db.commit()
            db.refresh(artist)
    
    # Create new album
    album = Album(
        title=request.title,
        musicbrainz_id=request.musicbrainz_id,
        artist_id=artist.id if artist else None,
        release_date=request.release_date,
        release_type=request.release_type,
        cover_art_url=request.cover_art_url,
        is_owned=False,
        is_wishlisted=True,
        is_scanned=True
    )
    db.add(album)
    db.commit()
    db.refresh(album)
    
    return album


# ============ Discogs Import ============

@app.post("/api/import/discogs", response_model=DiscogsImportStatusResponse)
def import_discogs_collection(request: DiscogsImportRequest):
    """
    Import a Discogs collection CSV export: every album not already in the library or
    wishlist is added to the wishlist. Runs in the background (MusicBrainz is rate
    limited, so hundreds of albums take minutes) - poll GET /api/import/discogs/status.
    """
    try:
        rows = discogs_import.parse_discogs_csv(request.content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not rows:
        raise HTTPException(status_code=400, detail="No albums found in this file.")

    try:
        return discogs_import.start_import(rows, request.filename)
    except discogs_import.ImportAlreadyRunning:
        raise HTTPException(status_code=409, detail="A Discogs import is already running.")


@app.get("/api/import/discogs/status", response_model=DiscogsImportStatusResponse)
def get_discogs_import_status():
    return discogs_import.get_status()


@app.post("/api/import/discogs/cancel")
def cancel_discogs_import():
    return {"cancelling": discogs_import.request_cancel()}


@app.delete("/api/wishlist/{album_id}")
def remove_from_wishlist(album_id: int, db: Session = Depends(get_db)):
    """Remove an album from the wishlist. Cleans up orphaned artists."""
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    
    artist_id = album.artist_id

    # If album is not owned, delete it entirely
    if not album.is_owned:
        # Downloads reference the album (FK), so deleting it used to fail with a 500
        # for any album that had a download. Stop the ones still in flight, then keep
        # the history rows (they carry artist/title for display) but unlink them.
        downloads = db.query(Download).filter(Download.album_id == album.id).all()
        in_flight = [d for d in downloads if d.status in SlskdService.CANCELLABLE_STATUSES]
        if in_flight:
            service = SlskdService(db)
            for download in in_flight:
                try:
                    service.cancel_download(download.id)
                except Exception as e:
                    print(f"Wishlist removal: could not cancel download {download.id}: {e}")
                    download.status = "cancelled"
                    download.error_message = "Cancelled: album removed from wishlist"
        db.query(Download).filter(Download.album_id == album.id).update(
            {"album_id": None}, synchronize_session=False
        )
        db.delete(album)
    else:
        album.is_wishlisted = False

    db.commit()

    # Clean up orphaned artist (no albums left at all)
    if artist_id:
        remaining_albums = db.query(Album).filter(Album.artist_id == artist_id).count()
        if remaining_albums == 0:
            artist = db.query(Artist).filter(Artist.id == artist_id).first()
            if artist:
                _delete_artist_records(db, artist)
                db.commit()

    return {"message": "Removed from wishlist"}


# ============ MusicBrainz Search ============

@app.get("/api/search/musicbrainz", response_model=List[MusicBrainzSearchResult])
def search_musicbrainz(q: str = "", artist: Optional[str] = None, db: Session = Depends(get_db)):
    """Search MusicBrainz for albums, optionally restricted to an artist."""
    q = q.strip()
    artist = (artist or "").strip() or None
    if len(q) < 2 and not artist:
        return []

    # Search MusicBrainz
    results = MusicBrainzService.search_releases_multi(q, limit=25, artist=artist)
    
    # Check which ones we already have
    response = []
    for result in results:
        mbid = result.get("musicbrainz_id")
        existing = None
        if mbid:
            existing = db.query(Album).filter(Album.musicbrainz_id == mbid).first()
        
        response.append(MusicBrainzSearchResult(
            musicbrainz_id=result.get("musicbrainz_id", ""),
            title=result.get("title", "Unknown"),
            artist_name=result.get("artist_name"),
            artist_musicbrainz_id=result.get("artist_musicbrainz_id"),
            release_date=result.get("release_date"),
            release_type=result.get("release_type"),
            cover_art_url=result.get("cover_art_url"),
            existing_album_id=existing.id if existing else None,
            is_owned=existing.is_owned if existing else False,
            is_wishlisted=existing.is_wishlisted if existing else False,
        ))
    
    return response


# ============ Upcoming Releases ============

# Background task lock for upcoming releases
_upcoming_lock = threading.Lock()


def _release_job_section(service: UpcomingReleasesService, status: UpcomingReleasesStatus, started_at: datetime) -> dict:
    return {
        "status": status.status,
        "artists_checked": status.artists_checked or 0,
        "total_artists": status.total_artists or 0,
        "added": service.added,
        "failures": service.failures,
        "error": status.error_message,
        "started_at": started_at.isoformat(),
        "completed_at": datetime.utcnow().isoformat(),
    }


def run_release_checks(jobs: List[str], trigger: str):
    """Run release-check jobs one after the other and store a report.

    jobs is any of "upcoming" (upcoming releases -> wishlist) and
    "fetch_missing" (full discographies -> missing albums). A cancel stops the
    remaining jobs too.
    """
    import json
    db = SessionLocal()
    try:
        with _upcoming_lock:
            report = ReleaseCheckReport(trigger=trigger, status="running", started_at=datetime.utcnow())
            db.add(report)
            db.commit()

            outcomes = []
            for job in jobs:
                service = UpcomingReleasesService(db)
                started_at = datetime.utcnow()
                try:
                    if job == "upcoming":
                        status = service.check_upcoming_releases()
                    else:
                        status = service.fetch_missing_albums_for_all_artists()
                    section = _release_job_section(service, status, started_at)
                except Exception as e:
                    db.rollback()
                    section = {
                        "status": "error", "artists_checked": 0, "total_artists": 0,
                        "added": service.added, "failures": service.failures, "error": str(e),
                        "started_at": started_at.isoformat(), "completed_at": datetime.utcnow().isoformat(),
                    }
                setattr(report, job, json.dumps(section))
                db.commit()
                outcomes.append(section["status"])
                if section["status"] == "cancelled":
                    break

            if "error" in outcomes:
                report.status = "error"
            elif "cancelled" in outcomes:
                report.status = "cancelled"
            else:
                report.status = "completed"
            report.completed_at = datetime.utcnow()
            db.commit()
    finally:
        db.close()


def run_upcoming_check_in_background():
    """Run the upcoming releases check (manual trigger) in a background thread."""
    run_release_checks(["upcoming"], "manual")


def recover_interrupted_release_checks():
    """A restart kills the check thread but leaves its status 'scanning', which
    kept the sidebar progress bar up forever and blocked the nightly run."""
    db = SessionLocal()
    try:
        status = db.query(UpcomingReleasesStatus).first()
        if status and status.status in ("scanning", "pending"):
            print(f"Resetting release check status stuck in '{status.status}' after restart")
            status.status = "error"
            status.error_message = "Interrupted by a server restart"
            status.completed_at = datetime.utcnow()
        for report in db.query(ReleaseCheckReport).filter(ReleaseCheckReport.status == "running").all():
            report.status = "interrupted"
            report.completed_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()


@app.post("/api/upcoming/check", response_model=UpcomingReleasesStatusResponse)
def check_upcoming_releases(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """
    Start checking for upcoming releases from artists with owned albums.
    Upcoming releases are automatically added to the wishlist.
    """
    service = UpcomingReleasesService(db)
    status = service.get_or_create_status()
    
    # If already scanning, return current status
    if status.status == "scanning":
        return status
    
    # Mark as pending
    status.status = "pending"
    db.commit()
    db.refresh(status)
    
    # Start background check
    background_tasks.add_task(run_upcoming_check_in_background)
    
    return status


@app.get("/api/upcoming/status", response_model=UpcomingReleasesStatusResponse)
def get_upcoming_status(db: Session = Depends(get_db)):
    """Get the current upcoming releases check status."""
    service = UpcomingReleasesService(db)
    return service.get_or_create_status()


@app.post("/api/upcoming/cancel", response_model=UpcomingReleasesStatusResponse)
def cancel_upcoming_check(db: Session = Depends(get_db)):
    """Cancel an ongoing upcoming releases check (or missing-albums fetch).

    Both jobs share the same status record, so a single cancel endpoint covers
    whichever one is currently running.
    """
    service = UpcomingReleasesService(db)
    status = service.get_or_create_status()

    if status.status in ("scanning", "pending"):
        status.status = "cancelled"
        status.completed_at = datetime.utcnow()
        db.commit()
        db.refresh(status)

    return status


@app.get("/api/upcoming/albums", response_model=List[AlbumResponse])
def get_upcoming_albums(db: Session = Depends(get_db)):
    """Get all upcoming albums (future release dates) that are in the wishlist."""
    from datetime import date
    today = date.today().isoformat()
    
    albums = db.query(Album).filter(
        Album.is_wishlisted == True,
        Album.release_date > today
    ).order_by(Album.release_date).all()
    
    return albums


# Background task for fetching missing albums
def run_fetch_missing_albums_in_background():
    """Run the missing albums fetch (manual trigger) in a background thread."""
    run_release_checks(["fetch_missing"], "manual")


@app.post("/api/artists/fetch-missing", response_model=UpcomingReleasesStatusResponse)
def fetch_missing_albums(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """
    Fetch missing albums from MusicBrainz for all artists in the library.
    This populates the 'missing albums' count for each artist.
    """
    service = UpcomingReleasesService(db)
    status = service.get_or_create_status()
    
    # If already scanning, return current status
    if status.status == "scanning":
        return status
    
    # Mark as pending
    status.status = "pending"
    db.commit()
    db.refresh(status)
    
    # Start background fetch
    background_tasks.add_task(run_fetch_missing_albums_in_background)
    
    return status


# ============ Release check reports ============

def _report_to_response(report: ReleaseCheckReport) -> ReleaseCheckReportResponse:
    import json
    return ReleaseCheckReportResponse(
        id=report.id,
        trigger=report.trigger,
        status=report.status,
        started_at=report.started_at,
        completed_at=report.completed_at,
        seen=report.seen,
        upcoming=json.loads(report.upcoming) if report.upcoming else None,
        fetch_missing=json.loads(report.fetch_missing) if report.fetch_missing else None,
    )


@app.get("/api/release-reports", response_model=List[ReleaseCheckReportResponse])
def list_release_reports(limit: int = 14, db: Session = Depends(get_db)):
    """Most recent release-check reports, newest first."""
    reports = (
        db.query(ReleaseCheckReport)
        .order_by(ReleaseCheckReport.started_at.desc())
        .limit(max(1, min(limit, 100)))
        .all()
    )
    return [_report_to_response(r) for r in reports]


@app.post("/api/release-reports/{report_id}/seen", response_model=ReleaseCheckReportResponse)
def mark_release_report_seen(report_id: int, db: Session = Depends(get_db)):
    report = db.query(ReleaseCheckReport).filter(ReleaseCheckReport.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    report.seen = True
    db.commit()
    db.refresh(report)
    return _report_to_response(report)


# ============ New Releases (ListenBrainz, ranked by artist popularity) ============
# The _aoty_* names predate the switch from Album of the Year.

# Background task lock for new-releases fetches
_aoty_lock = threading.Lock()
_aoty_running_lock = threading.Lock()
_aoty_running = False


def _aoty_is_running() -> bool:
    with _aoty_running_lock:
        return _aoty_running


def _aoty_set_running(running: bool) -> None:
    global _aoty_running
    with _aoty_running_lock:
        _aoty_running = running


def _release_stale_aoty_status(status: NewReleasesScrapeStatus, db: Session) -> NewReleasesScrapeStatus:
    """
    A restart or a crashed thread can leave status as pending/scraping.
    The new-releases button treats that as in progress and stays disabled,
    so clear it when no scrape thread is actually running.
    """
    if status.status not in ("scraping", "pending") or _aoty_is_running():
        return status

    started = status.last_scrape_at
    if started and datetime.utcnow() - started < timedelta(seconds=20):
        return status

    print(f"[NEW RELEASES] Clearing stale {status.status} status (no fetch thread running)")
    status.status = "error"
    status.error_message = "Previous fetch stopped before it finished. Try again."
    db.commit()
    db.refresh(status)
    return status


def run_new_releases_fetch(weeks):
    """Fetch new releases for the given (year, week) pairs in a background thread.
    The caller sets _aoty_set_running(True) before starting the thread."""
    db = SessionLocal()
    try:
        with _aoty_lock:
            ListenBrainzReleasesService(db).scrape_weeks(weeks)
    except Exception as e:
        import traceback
        print(f"New releases fetch error: {e}")
        traceback.print_exc()
        try:
            status = db.query(NewReleasesScrapeStatus).first()
            if status and status.status in ("scraping", "pending"):
                status.status = "error"
                status.error_message = str(e)
                db.commit()
        except Exception:
            pass
    finally:
        _aoty_set_running(False)
        db.close()


@app.post("/api/new-releases/scrape", response_model=NewReleasesScrapeStatusResponse)
def scrape_new_releases(
    year: Optional[int] = None,
    week: Optional[int] = None,
    db: Session = Depends(get_db)
):
    """Fetch a week's new releases from ListenBrainz (default: current week)."""
    service = ListenBrainzReleasesService(db)
    status = _release_stale_aoty_status(service.get_or_create_scrape_status(), db)

    if _aoty_is_running():
        return status

    status.status = "pending"
    status.last_scrape_at = datetime.utcnow()
    status.error_message = None
    db.commit()
    db.refresh(status)

    _aoty_set_running(True)
    week_to_fetch = (year, week) if year and week else current_iso_week()
    thread = threading.Thread(
        target=run_new_releases_fetch,
        args=([week_to_fetch],),
        daemon=True,
    )
    try:
        thread.start()
    except Exception:
        _aoty_set_running(False)
        status.status = "error"
        status.error_message = "Could not start the fetch"
        db.commit()
        db.refresh(status)

    return status


@app.get("/api/new-releases/status", response_model=NewReleasesScrapeStatusResponse)
def get_new_releases_scrape_status(db: Session = Depends(get_db)):
    """Get the current new-releases fetch status."""
    service = ListenBrainzReleasesService(db)
    return _release_stale_aoty_status(service.get_or_create_scrape_status(), db)


@app.get("/api/new-releases", response_model=List[NewReleaseResponse])
def get_new_releases(
    year: Optional[int] = None,
    week: Optional[int] = None,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """
    Get a week's new releases.
    If year/week not specified, returns the latest stored week.
    Sorted by artist popularity (ListenBrainz listens), most popular first.
    """
    service = ListenBrainzReleasesService(db)
    
    if year and week:
        week_rows = service.get_releases(year, week)
    else:
        week_rows = service.get_latest_releases()

    # Show the week's top list plus any other album of the week that a critic
    # (Pitchfork, Northern Transmissions) reviewed (matched now, so a late review surfaces it retroactively).
    # Reviewed albums go first, each group most popular first (rows come sorted).
    reviews = pitchfork.match_reviews(db, week_rows)
    releases = [r for r in week_rows if r.in_top or r.id in reviews]
    releases.sort(key=lambda r: r.id not in reviews)  # stable: keeps popularity order
    releases = releases[:max(limit, 1) + len(reviews)]

    # Hidden albums are returned too (flagged), so the page can offer "Show hidden".
    hidden_urls = set()
    if releases:
        hidden_urls = {
            h.source_url for h in db.query(HiddenNewRelease).filter(
                HiddenNewRelease.week_year == releases[0].week_year,
                HiddenNewRelease.week_number == releases[0].week_number,
            )
        }
    
    # Enrich with database status (owned/wishlisted)
    result = []
    for release in releases:
        matching_album = _find_library_album(db, release.musicbrainz_id, release.album_title, release.artist_name)
        
        result.append(NewReleaseResponse(
            id=release.id,
            artist_name=release.artist_name,
            album_title=release.album_title,
            release_date=release.release_date,
            release_type=release.release_type,
            url=release.aoty_url,
            cover_art_url=release.cover_art_url,
            critic_score=release.critic_score,
            popularity=release.popularity,
            genre=release.genre,
            musicbrainz_id=release.musicbrainz_id,
            artist_musicbrainz_id=release.artist_musicbrainz_id,
            week_year=release.week_year,
            week_number=release.week_number,
            scraped_at=release.scraped_at,
            existing_album_id=matching_album.id if matching_album else None,
            is_owned=matching_album.is_owned if matching_album else False,
            is_wishlisted=matching_album.is_wishlisted if matching_album else False,
            is_hidden=release.aoty_url in hidden_urls,
            in_top=release.in_top,
            reviews=[
                ReleaseReviewBadge(
                    source=review.source,
                    source_label=pitchfork.SOURCE_LABELS.get(review.source, review.source),
                    url=review.url,
                    summary=review.summary,
                    author=review.author,
                    published_at=review.published_at,
                )
                for review in reviews.get(release.id, [])
            ],
        ))
    
    return result


def _find_library_album(db: Session, musicbrainz_id: Optional[str], title: str, artist_name: str) -> Optional[Album]:
    """Library album for a release: by MusicBrainz release group first, then by
    case-insensitive title + artist name."""
    if musicbrainz_id:
        album = db.query(Album).filter(Album.musicbrainz_id == musicbrainz_id).first()
        if album:
            return album
    return db.query(Album).join(Artist).filter(
        func.lower(Album.title) == func.lower(title),
        func.lower(Artist.name) == func.lower(artist_name),
    ).first()


@app.get("/api/pitchfork/reviews", response_model=List[PitchforkReviewResponse])
def get_pitchfork_week(year: int, week: int, db: Session = Depends(get_db)):
    """Critic reviews of new music published in an ISO week (any release date)."""
    result = []
    for review in pitchfork.reviews_published_in_week(db, year, week):
        artist = pitchfork.display_artist(review)
        album = _find_library_album(db, review.musicbrainz_id, review.title, artist)
        result.append(PitchforkReviewResponse(
            id=review.id,
            source=review.source,
            source_label=pitchfork.SOURCE_LABELS.get(review.source, review.source),
            url=review.url,
            title=review.title,
            artist_name=artist,
            author=review.author,
            summary=review.summary,
            thumbnail_url=review.thumbnail_url,
            published_at=review.published_at,
            release_date=review.release_date,
            musicbrainz_id=review.musicbrainz_id,
            artist_musicbrainz_id=review.artist_musicbrainz_id,
            existing_album_id=album.id if album else None,
            is_owned=album.is_owned if album else False,
            is_wishlisted=album.is_wishlisted if album else False,
        ))
    return result


@app.post("/api/new-releases/{release_id}/hide")
def hide_new_release(release_id: int, db: Session = Depends(get_db)):
    """Hide an album from its week's new releases. Survives refetches."""
    release = db.query(NewRelease).filter(NewRelease.id == release_id).first()
    if not release:
        raise HTTPException(status_code=404, detail="Release not found")
    exists = db.query(HiddenNewRelease).filter(
        HiddenNewRelease.week_year == release.week_year,
        HiddenNewRelease.week_number == release.week_number,
        HiddenNewRelease.source_url == release.aoty_url,
    ).first()
    if not exists:
        db.add(HiddenNewRelease(week_year=release.week_year, week_number=release.week_number, source_url=release.aoty_url))
        db.commit()
    return {"hidden": True}


@app.delete("/api/new-releases/{release_id}/hide")
def unhide_new_release(release_id: int, db: Session = Depends(get_db)):
    """Show a hidden album again."""
    release = db.query(NewRelease).filter(NewRelease.id == release_id).first()
    if not release:
        raise HTTPException(status_code=404, detail="Release not found")
    db.query(HiddenNewRelease).filter(
        HiddenNewRelease.week_year == release.week_year,
        HiddenNewRelease.week_number == release.week_number,
        HiddenNewRelease.source_url == release.aoty_url,
    ).delete(synchronize_session=False)
    db.commit()
    return {"hidden": False}


# ============ Downloads (slskd Integration) ============

from app.services.slskd import SlskdService, slskd_config, BATCH_DOWNLOAD_INTERVAL_SECONDS

# Background task lock for downloads
_download_lock = threading.Lock()


def run_download_in_background(download_id: int):
    """Run the album download in a background thread."""
    db = SessionLocal()
    try:
        with _download_lock:
            service = SlskdService(db)
            service.search_and_download_album(download_id)
    except Exception as e:
        print(f"Download error: {e}")
        # Update download status to failed
        try:
            download = db.query(Download).filter(Download.id == download_id).first()
            if download:
                download.status = "failed"
                download.error_message = str(e)
                db.commit()
        except:
            pass
    finally:
        db.close()


def run_move_download_in_background(download_id: int):
    """Move completed download to music library in background."""
    from app.services.slskd import end_match
    db = SessionLocal()
    try:
        service = SlskdService(db)
        service.move_completed_download(download_id)
    except Exception as e:
        print(f"Move download error: {e}")
    finally:
        end_match(download_id)
        db.close()


# ---- Download progress monitor ----
# Progress used to be advanced only when the browser polled GET /api/downloads/{id}, so
# a download would sit there (and a slow tag lookup would block that request) until the
# page was open and refreshed. The monitor advances downloads server-side instead; the
# UI just reads the current state.
_DOWNLOAD_MONITOR_INTERVAL_SECONDS = 3
_download_monitor_stop = threading.Event()
_download_monitor_inflight: set = set()
_download_monitor_inflight_lock = threading.Lock()


def _monitor_one_download(download_id: int):
    db = SessionLocal()
    try:
        SlskdService(db).update_download_progress(download_id)
    except Exception as e:
        print(f"Download monitor error for {download_id}: {e}")
    finally:
        db.close()
        with _download_monitor_inflight_lock:
            _download_monitor_inflight.discard(download_id)


def download_monitor_loop():
    from concurrent.futures import ThreadPoolExecutor

    # Each worker may block for a while on tag matching, so use a few of them so one
    # slow album doesn't hold up progress of the others.
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="download-monitor")
    while not _download_monitor_stop.is_set():
        try:
            if slskd_config.is_configured():
                db = SessionLocal()
                try:
                    ids = [
                        row[0] for row in db.query(Download.id).filter(
                            Download.status == "downloading",
                            Download.slskd_username != None,
                        ).all()
                    ]
                finally:
                    db.close()

                for download_id in ids:
                    with _download_monitor_inflight_lock:
                        if download_id in _download_monitor_inflight:
                            continue
                        _download_monitor_inflight.add(download_id)
                    executor.submit(_monitor_one_download, download_id)
        except Exception as e:
            print(f"Download monitor loop error: {e}")
        _download_monitor_stop.wait(_DOWNLOAD_MONITOR_INTERVAL_SECONDS)
    executor.shutdown(wait=False)


_DOWNLOAD_QUEUE_TICK_SECONDS = 5


def download_queue_loop():
    """
    Feeds the batch queue to Soulseek, one album at a time.

    This loop only *asks* the service whether a release is allowed; the actual rate limit
    (BATCH_DOWNLOAD_INTERVAL_SECONDS between searches, nothing else mid-search) lives in
    SlskdService.release_next_queued() and is backed by a persisted clock.
    """
    while not _download_monitor_stop.is_set():
        try:
            if slskd_config.is_configured():
                db = SessionLocal()
                try:
                    download_id = SlskdService(db).release_next_queued()
                finally:
                    db.close()

                if download_id is not None:
                    threading.Thread(
                        target=run_download_in_background,
                        args=(download_id,),
                        daemon=True,
                        name=f"queued-download-{download_id}",
                    ).start()
        except Exception as e:
            print(f"Download queue loop error: {e}")
        _download_monitor_stop.wait(_DOWNLOAD_QUEUE_TICK_SECONDS)


def recover_interrupted_downloads():
    """
    Tag matching runs in-process. If the server restarted mid-match, the download is
    left in "matching" with nothing working on it. Put it back to "completed" so
    Move to Library is available again.
    """
    db = SessionLocal()
    try:
        stuck = db.query(Download).filter(Download.status == "matching").all()
        for download in stuck:
            print(f"Recovering download {download.id} stuck in matching after restart")
            download.status = "completed"
        if stuck:
            db.commit()
    except Exception as e:
        print(f"Download recovery error: {e}")
    finally:
        db.close()


@app.get("/api/downloads/slskd-status", response_model=SlskdStatusResponse)
def get_slskd_status(db: Session = Depends(get_db)):
    """Check if slskd integration is enabled and available."""
    service = SlskdService(db)
    return SlskdStatusResponse(
        enabled=slskd_config.enabled,
        available=service.is_available(),
        url=slskd_config.url if slskd_config.enabled else None
    )


@app.get("/api/downloads/banned-users", response_model=List[BannedSlskdUserResponse])
def list_banned_users(db: Session = Depends(get_db)):
    """List Soulseek users on the download banlist."""
    service = SlskdService(db)
    return service.get_banned_users()


@app.delete("/api/downloads/banned-users/{username}")
def unban_user(username: str, db: Session = Depends(get_db)):
    """Remove a Soulseek user from the download banlist."""
    service = SlskdService(db)
    if not service.unban_username(username):
        raise HTTPException(status_code=404, detail="User is not on the banlist")
    return {"message": f"Unbanned {username}"}


@app.post("/api/downloads/batch", response_model=BatchDownloadResponse)
def start_batch_download(request: BatchDownloadRequest, db: Session = Depends(get_db)):
    """
    Queue several wishlisted albums. They are NOT started now: the queue starts one
    album every BATCH_DOWNLOAD_INTERVAL_SECONDS (Soulseek bans clients that flood it).
    """
    if not slskd_config.is_configured():
        raise HTTPException(status_code=400, detail="slskd integration is not configured")
    if not request.album_ids:
        raise HTTPException(status_code=400, detail="No albums selected")

    service = SlskdService(db)
    if not service.is_available():
        raise HTTPException(status_code=503, detail="slskd is not available")

    result = service.queue_albums(request.album_ids)
    return BatchDownloadResponse(
        queued=result["queued"],
        skipped=len(result["skipped_reasons"]),
        interval_seconds=BATCH_DOWNLOAD_INTERVAL_SECONDS,
        skipped_reasons=result["skipped_reasons"],
    )


@app.get("/api/downloads/queue-status", response_model=DownloadQueueStatusResponse)
def get_download_queue_status(db: Session = Depends(get_db)):
    """How many albums are waiting and when the next one may start."""
    service = SlskdService(db)
    return DownloadQueueStatusResponse(
        queued_count=service.count_queued(),
        interval_seconds=BATCH_DOWNLOAD_INTERVAL_SECONDS,
        seconds_until_next=service.seconds_until_next_release(),
    )


@app.get("/api/downloads/folders", response_model=DownloadFolderListing)
def list_download_folders(path: str = "", db: Session = Depends(get_db)):
    """Browse the downloads directory (folder picker for manual downloads)."""
    try:
        return SlskdService(db).list_download_folders(path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/downloads/manual", response_model=DownloadResponse)
def start_manual_download(
    request: ManualDownloadRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """
    Use a folder that is already in the downloads directory as the source for a
    wishlisted album. Skips the Soulseek search; tag matching and import run exactly
    like a normal download (auto-applied when confident, otherwise pending review).
    """
    from app.services.slskd import try_start_match, end_match

    service = SlskdService(db)
    try:
        download = service.start_manual_download(request.album_id, request.folder_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Same guard as /move: only one tag lookup per download at a time.
    if not try_start_match(download.id):
        db.refresh(download)
        return _build_download_response(download)

    background_tasks.add_task(run_move_download_in_background, download.id)
    return _build_download_response(download)


def _build_download_response(download: Download) -> DownloadResponse:
    """Helper to build DownloadResponse with parsed beets JSON fields."""
    import json
    
    progress = 0
    if download.total_bytes > 0:
        progress = (download.completed_bytes / download.total_bytes) * 100
    elif download.total_files > 0:
        progress = (download.completed_files / download.total_files) * 100
    
    # Parse beets candidates JSON
    beets_candidates = None
    if download.beets_candidates:
        try:
            candidates_data = json.loads(download.beets_candidates)
            beets_candidates = [BeetsCandidateResponse(**c) for c in candidates_data]
        except (json.JSONDecodeError, TypeError):
            pass
    
    # Parse beets applied match JSON
    beets_applied_match = None
    if download.beets_applied_match:
        try:
            applied_data = json.loads(download.beets_applied_match)
            beets_applied_match = BeetsAppliedMatchResponse(**applied_data)
        except (json.JSONDecodeError, TypeError):
            pass
    
    return DownloadResponse(
        id=download.id,
        album_id=download.album_id,
        artist_name=download.artist_name,
        album_title=download.album_title,
        slskd_username=download.slskd_username,
        total_files=download.total_files,
        completed_files=download.completed_files,
        total_bytes=download.total_bytes,
        completed_bytes=download.completed_bytes,
        status=download.status,
        error_message=download.error_message,
        created_at=download.created_at,
        started_at=download.started_at,
        completed_at=download.completed_at,
        progress_percent=round(progress, 1),
        is_manual=bool(download.is_manual),
        beets_candidates=beets_candidates,
        beets_applied_match=beets_applied_match,
    )


@app.get("/api/downloads", response_model=List[DownloadResponse])
def get_downloads(db: Session = Depends(get_db)):
    """Get all downloads."""
    service = SlskdService(db)
    downloads = service.get_all_downloads()
    return [_build_download_response(d) for d in downloads]


@app.post("/api/downloads/{album_id}", response_model=DownloadResponse)
def start_download(
    album_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Start downloading an album from Soulseek via slskd."""
    if not slskd_config.is_configured():
        raise HTTPException(status_code=400, detail="slskd integration is not configured")
    
    service = SlskdService(db)
    if not service.is_available():
        raise HTTPException(status_code=503, detail="slskd is not available")
    
    # Check album exists
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    
    # Check if already downloading this album
    existing = db.query(Download).filter(
        Download.album_id == album_id,
        Download.status.in_(["queued", "pending", "searching", "downloading"])
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Album is already being downloaded")
    
    # Create pending download record
    artist_name = album.artist.name if album.artist else "Unknown Artist"
    download = Download(
        album_id=album_id,
        artist_name=artist_name,
        album_title=album.title,
        status="pending"
    )
    db.add(download)
    db.commit()
    db.refresh(download)
    
    # Start download in background - pass download_id, not album_id
    background_tasks.add_task(run_download_in_background, download.id)
    
    return _build_download_response(download)


@app.get("/api/downloads/{download_id}", response_model=DownloadResponse)
def get_download(download_id: int, db: Session = Depends(get_db)):
    """Get a specific download. Progress itself is advanced by the background monitor."""
    download = db.query(Download).filter(Download.id == download_id).first()
    
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    return _build_download_response(download)


@app.post("/api/downloads/{download_id}/move", response_model=DownloadResponse)
def move_download(
    download_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Look up tags for a completed download, then move or ask for review."""
    from app.services.slskd import try_start_match

    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    if download.status == "matching":
        return _build_download_response(download)

    if download.status != "completed":
        raise HTTPException(status_code=400, detail="Download is not completed")

    if not try_start_match(download.id):
        db.refresh(download)
        return _build_download_response(download)

    download.status = "matching"
    download.error_message = None
    db.commit()
    db.refresh(download)
    
    background_tasks.add_task(run_move_download_in_background, download_id)
    
    return _build_download_response(download)


@app.get("/api/downloads/{download_id}/candidates", response_model=List[BeetsCandidateResponse])
def get_download_candidates(
    download_id: int,
    db: Session = Depends(get_db)
):
    """Get beets match candidates for a download pending review."""
    import json
    
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    if not download.beets_candidates:
        return []
    
    try:
        candidates_data = json.loads(download.beets_candidates)
        return [BeetsCandidateResponse(**c) for c in candidates_data]
    except (json.JSONDecodeError, TypeError):
        return []


@app.post("/api/downloads/{download_id}/apply-match")
def apply_download_match(
    download_id: int,
    match_id: Optional[str] = None,
    skip_tagging: bool = False,
    background_tasks: BackgroundTasks = None,
    db: Session = Depends(get_db)
):
    """Apply a beets match and move the download to library."""
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    if download.status not in ["completed", "pending_review"]:
        raise HTTPException(status_code=400, detail="Download must be completed or pending review")

    from app.services.slskd import try_start_match, end_match
    if not try_start_match(download_id):
        return {"message": "Already applying match"}

    # Flip to "matching" right away. Otherwise the status stays "pending_review" while
    # beets runs, the UI sees nothing active and stops polling until a manual refresh.
    download.status = "matching"
    download.error_message = None
    db.commit()
    
    # Run in background
    def apply_and_move():
        from app.database import SessionLocal
        db_session = SessionLocal()
        try:
            from app.services.slskd import SlskdService
            service = SlskdService(db_session)
            service.apply_match_and_move(download_id, match_id, skip_tagging)
        except Exception as e:
            print(f"Apply match error: {e}")
        finally:
            end_match(download_id)
            db_session.close()
    
    if background_tasks:
        background_tasks.add_task(apply_and_move)
    else:
        apply_and_move()
    
    return {"message": "Applying match and moving to library"}


@app.post("/api/downloads/{download_id}/cancel", response_model=DownloadResponse)
def cancel_download(
    download_id: int,
    db: Session = Depends(get_db)
):
    """Cancel an active download."""
    service = SlskdService(db)
    download = service.cancel_download(download_id)
    
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    return _build_download_response(download)


@app.post("/api/downloads/{download_id}/retry", response_model=DownloadResponse)
def retry_download(
    download_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """Retry a failed or cancelled download."""
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    if download.status not in ["failed", "cancelled"]:
        raise HTTPException(status_code=400, detail="Only failed or cancelled downloads can be retried")

    # Manual downloads have no Soulseek source to search for: redo the tag matching
    # on the folder that was picked.
    if download.is_manual:
        from app.services.slskd import try_start_match
        if not download.local_folder_path or not os.path.isdir(download.local_folder_path):
            raise HTTPException(status_code=400, detail="The selected folder no longer exists")
        if not try_start_match(download.id):
            return _build_download_response(download)
        download.status = "matching"
        download.error_message = None
        download.beets_candidates = None
        download.beets_applied_match = None
        db.commit()
        db.refresh(download)
        background_tasks.add_task(run_move_download_in_background, download.id)
        return _build_download_response(download)
    
    # Reset download status
    download.status = "pending"
    download.error_message = None
    download.completed_files = 0
    download.completed_bytes = 0
    download.slskd_username = None
    download.released_at = datetime.utcnow()
    db.commit()
    db.refresh(download)
    
    # Start retry in background
    background_tasks.add_task(run_download_in_background, download.id)
    
    return _build_download_response(download)


@app.post("/api/downloads/{download_id}/ban-user-and-restart", response_model=DownloadResponse)
def ban_user_and_restart_download(
    download_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db)
):
    """
    Ban the Soulseek user this download is using, then restart the download
    so another source can be tried.
    """
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")

    if download.status not in ["downloading", "failed", "searching", "completed", "pending_review"]:
        raise HTTPException(
            status_code=400,
            detail="Only active, failed, completed, or pending-review downloads can ban a user and restart",
        )

    if not download.slskd_username:
        raise HTTPException(status_code=400, detail="No source user associated with this download yet")

    # Ban immediately so concurrent searches also skip this user
    service = SlskdService(db)
    service.ban_username(download.slskd_username)

    # Mark pending so the UI reflects the restart right away
    download.status = "pending"
    download.error_message = f"Banned {download.slskd_username}; searching for another source..."
    download.completed_files = 0
    download.completed_bytes = 0
    banned_username = download.slskd_username
    download.slskd_username = None
    download.slskd_remote_folder = None
    download.local_folder_path = None
    download.started_at = None
    download.completed_at = None
    download.beets_candidates = None
    download.beets_applied_match = None
    download.released_at = datetime.utcnow()
    db.commit()
    db.refresh(download)

    # Cancel transfers / cleanup / re-search in background.
    # Pass the banned username back via a dedicated background path that
    # re-reads the banlist (already persisted) and restarts the search.
    background_tasks.add_task(run_ban_and_restart_after_ban, download.id, banned_username)

    return _build_download_response(download)


def run_ban_and_restart_after_ban(download_id: int, banned_username: str):
    """Cancel transfers for a banned user, cleanup files, and re-search."""
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        with _download_lock:
            service = SlskdService(db)
            download = db.query(Download).filter(Download.id == download_id).first()
            if not download:
                return

            # Temporarily restore username so cleanup/cancel can find files
            download.slskd_username = banned_username
            db.commit()

            service._cancel_slskd_transfers(
                download, all_for_user=True, username=banned_username
            )

            service._cleanup_download_files(download)

            download.status = "pending"
            download.error_message = None
            download.completed_files = 0
            download.completed_bytes = 0
            download.total_files = 0
            download.total_bytes = 0
            download.slskd_username = None
            download.slskd_remote_folder = None
            download.local_folder_path = None
            download.started_at = None
            download.completed_at = None
            download.beets_candidates = None
            download.beets_applied_match = None
            db.commit()

            service.search_and_download_album(download_id)
    except Exception as e:
        print(f"Ban-and-restart error: {e}")
        download = db.query(Download).filter(Download.id == download_id).first()
        if download:
            download.status = "failed"
            download.error_message = str(e)
            db.commit()
    finally:
        db.close()


@app.delete("/api/downloads/{download_id}")
def delete_download(download_id: int, db: Session = Depends(get_db)):
    """Delete a download record."""
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    db.delete(download)
    db.commit()
    
    return {"message": "Download deleted"}


# ============ Vinyl Releases Endpoints ============

from app.services.reddit import RedditService
from app.schemas import VinylReleaseResponse, VinylReleasesScrapeStatusResponse


@app.get("/api/vinyl-releases", response_model=List[VinylReleaseResponse])
def get_vinyl_releases(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """Get vinyl releases that match library artists."""
    from app.models import VinylRelease
    
    releases = db.query(VinylRelease).order_by(
        VinylRelease.posted_at.desc().nullslast()
    ).offset(skip).limit(limit).all()
    
    return releases


@app.post("/api/vinyl-releases/scrape", response_model=VinylReleasesScrapeStatusResponse)
def scrape_vinyl_releases(db: Session = Depends(get_db)):
    """Scrape r/vinylreleases for matching posts (runs synchronously)."""
    service = RedditService(db)
    status = service.get_or_create_scrape_status()
    
    # If already scraping, check if it's stuck (more than 5 minutes or no timestamp)
    if status.status == "scraping":
        if status.last_scrape_at:
            stuck_threshold = timedelta(minutes=5)
            if datetime.utcnow() - status.last_scrape_at > stuck_threshold:
                # Reset stuck status
                print(f"[VINYL] Resetting stuck scraping status (started {status.last_scrape_at})")
                status.status = "idle"
                status.error_message = "Previous scrape timed out"
                db.commit()
            else:
                # Still actively scraping
                return status
        else:
            # No timestamp means it's from a broken previous run - reset it
            print(f"[VINYL] Resetting scraping status with no timestamp (broken previous run)")
            status.status = "idle"
            status.error_message = None
            db.commit()
    
    # Run scrape synchronously so errors are returned to the client
    print(f"[VINYL] Starting synchronous scrape...")
    try:
        result = service.scrape_vinyl_releases(is_background=True)
        print(f"[VINYL] Scrape result: {result}")
        
        # Refresh status after scrape
        db.refresh(status)
        
        # If there was an error in the result, raise it
        if result.get("status") == "error":
            raise HTTPException(status_code=500, detail=result.get("message", "Scrape failed"))
        
        return status
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        error_msg = f"Scrape failed: {str(e)}"
        print(f"[VINYL] {error_msg}")
        print(f"[VINYL] Traceback: {traceback.format_exc()}")
        
        # Update status to error
        status.status = "error"
        status.error_message = error_msg
        db.commit()
        
        raise HTTPException(status_code=500, detail=error_msg)


@app.get("/api/vinyl-releases/status", response_model=VinylReleasesScrapeStatusResponse)
def get_vinyl_releases_status(db: Session = Depends(get_db)):
    """Get the current vinyl releases scrape status."""
    service = RedditService(db)
    return service.get_or_create_scrape_status()


@app.delete("/api/vinyl-releases/{release_id}")
def delete_vinyl_release(release_id: int, db: Session = Depends(get_db)):
    """Dismiss a vinyl release (hide it and prevent re-adding)."""
    from app.models import VinylRelease
    
    release = db.query(VinylRelease).filter(VinylRelease.id == release_id).first()
    if not release:
        raise HTTPException(status_code=404, detail="Vinyl release not found")
    
    # Mark as dismissed instead of deleting (prevents re-adding on next scrape)
    release.dismissed = True
    db.commit()
    
    return {"message": "Vinyl release dismissed"}


# ============ Concert Endpoints ============

from app.services.bandsintown import BandsintownService
from app.schemas import ConcertResponse, ConcertScrapeStatusResponse


@app.get("/api/concerts", response_model=List[ConcertResponse])
def get_concerts(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db)
):
    """Get upcoming concerts for library artists, filtered by CONCERT_CITY env var."""
    settings = get_settings()
    city_filter = settings.concert_city if settings.concert_city else None
    
    service = BandsintownService(db)
    return service.get_concerts(limit=limit, skip=skip, city_filter=city_filter)


@app.post("/api/concerts/scrape", response_model=ConcertScrapeStatusResponse)
def scrape_concerts(db: Session = Depends(get_db)):
    """Scrape Bandsintown for concerts (runs synchronously)."""
    service = BandsintownService(db)
    status = service.get_or_create_scrape_status()
    
    # If already scraping, check if stuck
    if status.status == "scraping":
        if status.last_scrape_at:
            stuck_threshold = timedelta(minutes=30)  # Concerts take longer
            if datetime.utcnow() - status.last_scrape_at > stuck_threshold:
                print(f"[CONCERTS] Resetting stuck scraping status")
                status.status = "idle"
                status.error_message = "Previous scrape timed out"
                db.commit()
            else:
                return status
        else:
            print(f"[CONCERTS] Resetting scraping status with no timestamp")
            status.status = "idle"
            db.commit()
    
    # Run scrape synchronously
    print(f"[CONCERTS] Starting synchronous concert scrape...")
    try:
        result = service.scrape_concerts()
        print(f"[CONCERTS] Scrape result: {result}")
        
        db.refresh(status)
        
        if result.get("status") == "error":
            raise HTTPException(status_code=500, detail=result.get("message", "Scrape failed"))
        
        return status
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        error_msg = f"Scrape failed: {str(e)}"
        print(f"[CONCERTS] {error_msg}")
        print(f"[CONCERTS] Traceback: {traceback.format_exc()}")
        
        status.status = "error"
        status.error_message = error_msg
        db.commit()
        
        raise HTTPException(status_code=500, detail=error_msg)


@app.get("/api/concerts/status", response_model=ConcertScrapeStatusResponse)
def get_concerts_status(db: Session = Depends(get_db)):
    """Get the current concert scrape status."""
    service = BandsintownService(db)
    return service.get_or_create_scrape_status()


@app.delete("/api/concerts/{concert_id}")
def delete_concert(concert_id: int, db: Session = Depends(get_db)):
    """Dismiss a concert (hide it and prevent re-adding)."""
    from app.models import Concert
    
    concert = db.query(Concert).filter(Concert.id == concert_id).first()
    if not concert:
        raise HTTPException(status_code=404, detail="Concert not found")
    
    # Mark as dismissed instead of deleting (prevents re-adding on next scrape)
    concert.dismissed = True
    db.commit()
    
    return {"message": "Concert dismissed"}


# ============ Settings Endpoints ============

@app.get("/api/settings", response_model=AppSettingsResponse)
def get_app_settings():
    """Get current app settings from environment variables."""
    settings = get_settings()
    
    # Mask database URL for security
    db_url = settings.database_url
    if "@" in db_url:
        # Mask password in connection string
        parts = db_url.split("@")
        if ":" in parts[0]:
            prefix = parts[0].rsplit(":", 1)[0]
            db_url = f"{prefix}:****@{parts[1]}"
    
    return AppSettingsResponse(
        music_folder=settings.music_folder,
        database_url=db_url,
        slskd=SlskdSettingsResponse(
            enabled=settings.slskd_enabled,
            url=settings.slskd_url,
            download_dir=settings.slskd_download_dir,
            api_key_set=bool(settings.slskd_api_key)
        ),
        concert_city=settings.concert_city
    )


# ============ Metadata Match Endpoints ============

@app.get("/api/albums/{album_id}/metadata-matches", response_model=List[MetadataMatchCandidate])
def get_metadata_matches(album_id: int, db: Session = Depends(get_db)):
    """Search MusicBrainz for metadata matches for an album."""
    from app.models import Track
    
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    
    artist_name = album.artist.name if album.artist else ""
    query = f"{artist_name} {album.title}"
    
    # Search MusicBrainz
    results = MusicBrainzService.search_releases_multi(query)
    
    candidates = []
    for result in results[:10]:  # Limit to top 10
        # Skip results without a musicbrainz_id
        mb_id = result.get("musicbrainz_id")
        if not mb_id:
            continue
        
        # Calculate match score
        title_ratio = SequenceMatcher(None, album.title.lower(), result.get("title", "").lower()).ratio()
        artist_ratio = SequenceMatcher(None, artist_name.lower(), result.get("artist_name", "").lower()).ratio()
        match_score = int((title_ratio * 0.6 + artist_ratio * 0.4) * 100)
        
        # Get cover art URL - the search returns release group IDs, so use directly
        cover_url = result.get("cover_art_url")
        if not cover_url:
            cover_url = MusicBrainzService.get_release_group_cover_art_url(mb_id)
        
        candidates.append(MetadataMatchCandidate(
            musicbrainz_id=mb_id,
            title=result.get("title", "Unknown"),
            artist_name=result.get("artist_name"),
            release_date=result.get("release_date"),
            release_type=result.get("release_type"),
            track_count=None,  # Release groups don't have track count
            country=None,  # Release groups don't have country
            cover_art_url=cover_url,
            match_score=match_score
        ))
    
    # Sort by match score descending
    candidates.sort(key=lambda c: c.match_score, reverse=True)
    
    return candidates


@app.post("/api/albums/{album_id}/apply-metadata", response_model=AlbumDetailResponse)
def apply_metadata(
    album_id: int,
    request: ApplyMetadataRequest,
    db: Session = Depends(get_db)
):
    """Apply MusicBrainz metadata to an album."""
    from app.models import Track
    
    album = db.query(Album).filter(Album.id == album_id).first()
    if not album:
        raise HTTPException(status_code=404, detail="Album not found")
    
    # Check if another album already has this musicbrainz_id
    existing = db.query(Album).filter(
        Album.musicbrainz_id == request.musicbrainz_id,
        Album.id != album_id
    ).first()
    
    if existing:
        # If the existing album is not owned (it's a "missing" album), delete it
        # and transfer the metadata to the owned album
        if not existing.is_owned and album.is_owned:
            db.delete(existing)
            db.flush()
        else:
            raise HTTPException(
                status_code=400, 
                detail=f"This MusicBrainz ID is already used by album '{existing.title}'"
            )
    
    # Get release details from MusicBrainz - try as release first, then as release group
    release_details = MusicBrainzService.get_release_details(request.musicbrainz_id)
    if not release_details:
        # It might be a release group ID, try to get first release from release group
        try:
            import musicbrainzngs
            rg_result = musicbrainzngs.get_release_group_by_id(
                request.musicbrainz_id,
                includes=["releases"]
            )
            releases = rg_result.get("release-group", {}).get("release-list", [])
            if releases:
                # Get the first release's details
                release_details = MusicBrainzService.get_release_details(releases[0].get("id"))
        except:
            pass
    
    if not release_details:
        raise HTTPException(status_code=404, detail="Release not found on MusicBrainz")
    
    # Update album fields
    album.musicbrainz_id = request.musicbrainz_id
    album.title = release_details.get("title", album.title)
    album.release_date = release_details.get("date")
    album.release_type = release_details.get("primary-type")
    
    # Get cover art
    rg_id = release_details.get("release-group", {}).get("id")
    if rg_id:
        album.cover_art_url = MusicBrainzService.get_release_group_cover_art_url(rg_id)
    if not album.cover_art_url:
        album.cover_art_url = MusicBrainzService.get_cover_art_url(request.musicbrainz_id)
    
    # Update artist if available
    artist_credit = release_details.get("artist-credit", [])
    if artist_credit:
        artist_info = artist_credit[0].get("artist", {})
        if artist_info:
            artist_name = artist_info.get("name")
            if artist_name and album.artist:
                album.artist.name = artist_name
                album.artist.musicbrainz_id = artist_info.get("id")
    
    # Update tracks if we have media info
    media = release_details.get("media", [])
    if media:
        mb_tracks = []
        for medium in media:
            for track in medium.get("tracks", []):
                mb_tracks.append({
                    "number": track.get("number"),
                    "title": track.get("title"),
                    "position": track.get("position")
                })
        
        # Get existing tracks
        existing_tracks = db.query(Track).filter(Track.album_id == album_id).all()
        
        # Match and update tracks
        for local_track in existing_tracks:
            best_match = None
            best_ratio = 0
            
            for mb_track in mb_tracks:
                ratio = SequenceMatcher(None, 
                    local_track.title.lower(), 
                    mb_track["title"].lower()
                ).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_match = mb_track
            
            if best_match and best_ratio > 0.5:
                local_track.title = best_match["title"]
                if best_match.get("position"):
                    local_track.track_number = best_match["position"]
        
        album.track_count = len(mb_tracks)
    
    db.commit()
    db.refresh(album)
    
    return album
