"""Service for scanning upcoming releases and fetching artist images."""
from datetime import datetime, date
from sqlalchemy.orm import Session
from typing import List

from app.models import Artist, Album, Download, UpcomingReleasesStatus
from app.services.musicbrainz import MusicBrainzService


class UpcomingReleasesService:
    """Service for checking upcoming releases from artists with owned albums."""

    def __init__(self, db: Session):
        self.db = db
        # Filled during a run so the caller can build a report.
        self.added: List[dict] = []
        self.failures: List[dict] = []

    def get_or_create_status(self) -> UpcomingReleasesStatus:
        """Get or create the upcoming releases status record."""
        status = self.db.query(UpcomingReleasesStatus).first()
        if not status:
            status = UpcomingReleasesStatus(status="idle")
            self.db.add(status)
            self.db.commit()
            self.db.refresh(status)
        return status

    def _record_added(self, artist: Artist, title: str, release_date) -> None:
        self.added.append({"artist": artist.name, "title": title, "release_date": release_date})

    def _record_failure(self, artist_name: str, error: Exception) -> None:
        self.failures.append({"artist": artist_name, "error": str(error)[:300]})

    def _live_artist(self, artist_id: int):
        """Re-load an artist by id. The nightly artist cleanup or a wishlist removal
        can delete artists while a long run is iterating, so a row loaded at the
        start may be gone; None means skip it."""
        return self.db.get(Artist, artist_id)

    def _fail_run(self, status: UpcomingReleasesStatus, error: Exception, log) -> UpcomingReleasesStatus:
        """Record a run-level failure. Rolls back first: after a failed flush the
        session refuses further writes, which used to lose the error and counts."""
        self.db.rollback()
        log(f"Release check failed: {error}")
        status = self.get_or_create_status()
        status.status = "error"
        status.error_message = str(error)[:1000]
        status.completed_at = datetime.utcnow()
        self.db.commit()
        return status

    def get_artists_with_owned_albums(self) -> List[Artist]:
        """Get all artists that have at least one owned album."""
        # Subquery to find artist IDs with owned albums
        from sqlalchemy import distinct, select
        
        artist_ids_with_owned = (
            self.db.query(distinct(Album.artist_id))
            .filter(Album.is_owned == True, Album.artist_id != None)
            .all()
        )
        
        artist_ids = [aid[0] for aid in artist_ids_with_owned]
        
        return self.db.query(Artist).filter(
            Artist.id.in_(artist_ids),
            Artist.musicbrainz_id != None
        ).all()

    def check_upcoming_releases(self) -> UpcomingReleasesStatus:
        """
        Check for upcoming releases from all artists with owned albums.
        Automatically adds upcoming releases to the wishlist.
        """
        status = self.get_or_create_status()
        
        # Check if already scanning
        if status.status == "scanning":
            return status
        
        # Start scanning
        status.status = "scanning"
        status.started_at = datetime.utcnow()
        status.completed_at = None
        status.error_message = None
        status.releases_found = 0
        status.artists_checked = 0
        self.db.commit()
        
        try:
            artist_ids = [a.id for a in self.get_artists_with_owned_albums()]
            status.total_artists = len(artist_ids)
            self.db.commit()
            
            today = date.today().isoformat()
            total_found = 0
            
            for i, artist_id in enumerate(artist_ids):
                # Check if scan was cancelled
                self.db.refresh(status)
                if status.status == "cancelled":
                    print("Upcoming releases check cancelled by user")
                    status.completed_at = datetime.utcnow()
                    status.releases_found = total_found
                    self.db.commit()
                    return status

                status.artists_checked = i + 1
                self.db.commit()

                artist = self._live_artist(artist_id)
                if artist is None or not artist.musicbrainz_id:
                    continue
                artist_name = artist.name

                try:
                    # Also fetch artist image if we don't have one
                    if not artist.image_url:
                        image_url = MusicBrainzService.get_artist_image_url(artist.musicbrainz_id)
                        if image_url:
                            artist.image_url = image_url
                            self.db.commit()
                    
                    # Get upcoming releases
                    upcoming = MusicBrainzService.get_upcoming_releases(artist.musicbrainz_id, raise_errors=True)
                    
                    for release in upcoming:
                        mbid = release.get("musicbrainz_id")
                        if not mbid:
                            continue
                        
                        # Check if we already have this album
                        existing = self.db.query(Album).filter(
                            Album.musicbrainz_id == mbid
                        ).first()
                        
                        if existing:
                            # If exists but not wishlisted, add to wishlist
                            if not existing.is_owned and not existing.is_wishlisted:
                                existing.is_wishlisted = True
                                self.db.commit()
                                total_found += 1
                                self._record_added(artist, existing.title, existing.release_date)
                        else:
                            # Create new album and add to wishlist
                            new_album = Album(
                                title=release.get("title", "Unknown Album"),
                                musicbrainz_id=mbid,
                                artist_id=artist.id,
                                release_date=release.get("release_date"),
                                release_type=release.get("release_type"),
                                cover_art_url=release.get("cover_art_url"),
                                discogs_url=release.get("discogs_url"),
                                is_owned=False,
                                is_wishlisted=True,
                                is_scanned=True
                            )
                            self.db.add(new_album)
                            self.db.commit()
                            total_found += 1
                            self._record_added(artist, new_album.title, new_album.release_date)
                            print(f"Added upcoming release: {release.get('title')} by {artist.name} ({release.get('release_date')})")
                
                except Exception as e:
                    self.db.rollback()
                    print(f"Error checking releases for {artist_name}: {e}")
                    self._record_failure(artist_name, e)
                    continue
            
            status.releases_found = total_found
            status.status = "completed"
            status.completed_at = datetime.utcnow()
            status.last_check_at = datetime.utcnow()
            self.db.commit()
            return status

        except Exception as e:
            return self._fail_run(status, e, print)

    def update_artist_images(self) -> int:
        """Update images for all artists that don't have one yet."""
        artists = self.db.query(Artist).filter(
            Artist.musicbrainz_id != None,
            Artist.image_url == None
        ).all()
        
        updated = 0
        for artist in artists:
            try:
                image_url = MusicBrainzService.get_artist_image_url(artist.musicbrainz_id)
                if image_url:
                    artist.image_url = image_url
                    self.db.commit()
                    updated += 1
                    print(f"Updated image for {artist.name}")
            except Exception as e:
                print(f"Error fetching image for {artist.name}: {e}")
        
        return updated

    def fetch_missing_albums_for_all_artists(self) -> UpcomingReleasesStatus:
        """
        Fetch all albums from MusicBrainz for each artist and add missing ones.
        This populates the 'missing albums' for each artist.
        Also cleans up duplicate 'missing' albums that match owned albums by title.
        """
        import logging
        logger = logging.getLogger(__name__)
        
        status = self.get_or_create_status()
        
        # Check if already scanning
        if status.status == "scanning":
            return status
        
        # Start scanning
        status.status = "scanning"
        status.started_at = datetime.utcnow()
        status.completed_at = None
        status.error_message = None
        status.releases_found = 0
        status.artists_checked = 0
        self.db.commit()
        
        try:
            artist_ids = [a.id for a in self.get_artists_with_owned_albums()]
            status.total_artists = len(artist_ids)
            self.db.commit()
            
            # First pass: Clean up duplicate "missing" albums that match owned albums
            logger.info("[FETCH] Cleaning up duplicate missing albums...")
            duplicates_removed = 0
            for artist_id in artist_ids:
                # Check if scan was cancelled
                self.db.refresh(status)
                if status.status == "cancelled":
                    logger.info("[FETCH] Cancelled by user during cleanup phase")
                    status.completed_at = datetime.utcnow()
                    self.db.commit()
                    return status

                artist = self._live_artist(artist_id)
                if artist is None:
                    continue

                # Get owned albums for this artist
                owned_albums = self.db.query(Album).filter(
                    Album.artist_id == artist.id,
                    Album.is_owned == True
                ).all()
                
                # Get non-owned albums for this artist
                missing_albums = self.db.query(Album).filter(
                    Album.artist_id == artist.id,
                    Album.is_owned == False
                ).all()
                
                owned_titles = set()
                for owned in owned_albums:
                    owned_titles.add(owned.title.lower().strip())
                    # Also add cleaned version
                    owned_titles.add(owned.title.lower().strip().split('(')[0].strip())
                
                for missing in missing_albums:
                    missing_title = missing.title.lower().strip()
                    missing_clean = missing_title.split('(')[0].strip()
                    
                    if missing_title in owned_titles or (missing_clean in owned_titles and len(missing_clean) > 3):
                        logger.info(f"[FETCH] Removing duplicate: {missing.title} by {artist.name}")
                        # Downloads reference albums (FK): keep their history, unlink it.
                        self.db.query(Download).filter(Download.album_id == missing.id).update(
                            {"album_id": None}, synchronize_session=False
                        )
                        self.db.delete(missing)
                        duplicates_removed += 1
                
                self.db.commit()
            
            logger.info(f"[FETCH] Removed {duplicates_removed} duplicate albums")
            
            total_added = 0
            
            for i, artist_id in enumerate(artist_ids):
                # Check if scan was cancelled
                self.db.refresh(status)
                if status.status == "cancelled":
                    logger.info(f"[FETCH] Cancelled by user at {i}/{len(artist_ids)}")
                    status.completed_at = datetime.utcnow()
                    status.releases_found = total_added
                    self.db.commit()
                    return status

                status.artists_checked = i + 1
                self.db.commit()

                artist = self._live_artist(artist_id)
                if artist is None or not artist.musicbrainz_id:
                    continue
                artist_name = artist.name

                try:
                    logger.info(f"[FETCH] Fetching albums for {artist_name} ({i+1}/{len(artist_ids)})")
                    
                    # Also fetch artist image if we don't have one
                    if not artist.image_url:
                        image_url = MusicBrainzService.get_artist_image_url(artist.musicbrainz_id)
                        if image_url:
                            artist.image_url = image_url
                            self.db.commit()
                    
                    # Get ALL releases for this artist (albums and EPs)
                    releases = MusicBrainzService.get_artist_releases(artist.musicbrainz_id, raise_errors=True)
                    
                    for release in releases:
                        mbid = release.get("musicbrainz_id")
                        if not mbid:
                            continue
                        
                        release_title = release.get("title", "Unknown Album")
                        
                        # Check if we already have this album by musicbrainz_id
                        existing = self.db.query(Album).filter(
                            Album.musicbrainz_id == mbid
                        ).first()
                        discogs_url = release.get("discogs_url")

                        if existing:
                            if discogs_url and existing.discogs_url != discogs_url:
                                existing.discogs_url = discogs_url
                                self.db.commit()
                            continue
                        
                        # Also check by title similarity for this artist
                        # (in case local album has different/no musicbrainz_id)
                        artist_albums = self.db.query(Album).filter(
                            Album.artist_id == artist.id
                        ).all()
                        
                        title_match = False
                        release_title_lower = release_title.lower().strip()
                        for existing_album in artist_albums:
                            existing_title_lower = existing_album.title.lower().strip()
                            # Check for exact match or very close match
                            if existing_title_lower == release_title_lower:
                                title_match = True
                                # Same album (no/other MusicBrainz id locally): link it too.
                                if discogs_url and not existing_album.discogs_url:
                                    existing_album.discogs_url = discogs_url
                                    self.db.commit()
                                break
                            # Also check without common suffixes like "(Deluxe)", "(Remaster)", etc.
                            clean_existing = existing_title_lower.split('(')[0].strip()
                            clean_release = release_title_lower.split('(')[0].strip()
                            if clean_existing == clean_release and len(clean_existing) > 3:
                                title_match = True
                                break
                        
                        if title_match:
                            continue
                        
                        # Create new album as NOT owned and NOT wishlisted
                        # This populates the "missing" albums
                        new_album = Album(
                            title=release_title,
                            musicbrainz_id=mbid,
                            artist_id=artist.id,
                            release_date=release.get("release_date"),
                            release_type=release.get("release_type"),
                            cover_art_url=release.get("cover_art_url"),
                            discogs_url=discogs_url,
                            is_owned=False,
                            is_wishlisted=False,
                            is_scanned=True
                        )
                        self.db.add(new_album)
                        self.db.commit()
                        total_added += 1
                        self._record_added(artist, release_title, new_album.release_date)
                        logger.info(f"[FETCH] Added: {release_title} by {artist.name}")
                
                except Exception as e:
                    self.db.rollback()
                    logger.error(f"[FETCH] Error fetching albums for {artist_name}: {e}")
                    self._record_failure(artist_name, e)
                    continue
            
            status.releases_found = total_added
            status.status = "completed"
            status.completed_at = datetime.utcnow()
            status.last_check_at = datetime.utcnow()
            logger.info(f"[FETCH] Completed. Added {total_added} missing albums.")
            self.db.commit()
            return status

        except Exception as e:
            return self._fail_run(status, e, logger.error)