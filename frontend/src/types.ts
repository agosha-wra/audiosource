export interface Artist {
  id: number;
  name: string;
  musicbrainz_id: string | null;
  sort_name: string | null;
  country: string | null;
  image_url: string | null;
  created_at: string;
  owned_album_count?: number;
  missing_album_count?: number;  // Missing albums NOT in wishlist
  wishlisted_album_count?: number;  // Missing albums in wishlist
}

export interface Album {
  id: number;
  title: string;
  musicbrainz_id: string | null;
  folder_path: string | null;
  release_date: string | null;
  release_type: string | null;
  cover_art_url: string | null;
  track_count: number | null;
  is_owned: boolean;
  is_wishlisted: boolean;
  is_scanned: boolean;
  // In the user's Discogs collection (set by the Discogs import)
  from_discogs?: boolean;
  // Discogs page linked from MusicBrainz (filled by the nightly missing-albums check)
  discogs_url?: string | null;
  // AOTY data
  critic_score: number | null;
  aoty_url: string | null;
  created_at: string;
  artist: Artist | null;
  tracks?: Track[];
}

export interface Track {
  id: number;
  title: string;
  track_number: number | null;
  disc_number: number;
  duration_seconds: number | null;
  file_path: string;
  file_format: string | null;
}

export interface ScanStatus {
  id: number;
  status: 'idle' | 'pending' | 'scanning' | 'completed' | 'error' | 'cancelled';
  current_folder: string | null;
  total_folders: number;
  scanned_folders: number;
  started_at: string | null;
  completed_at: string | null;
  error_message: string | null;
}

export interface Stats {
  album_count: number;
  missing_album_count: number;
  wishlist_count: number;
  artist_count: number;
}

export interface UpcomingStatus {
  id: number;
  status: 'idle' | 'pending' | 'scanning' | 'completed' | 'error' | 'cancelled';
  artists_checked: number;
  total_artists: number;
  releases_found: number;
  started_at: string | null;
  completed_at: string | null;
  last_check_at: string | null;
  error_message: string | null;
}

export interface MusicBrainzSearchResult {
  musicbrainz_id: string;
  title: string;
  artist_name: string | null;
  artist_musicbrainz_id: string | null;
  release_date: string | null;
  release_type: string | null;
  cover_art_url: string | null;
  existing_album_id: number | null;
  is_owned: boolean;
  is_wishlisted: boolean;
}

export interface WishlistAddRequest {
  album_id?: number;
  musicbrainz_id?: string;
  title?: string;
  artist_name?: string;
  artist_musicbrainz_id?: string;
  release_date?: string;
  release_type?: string;
  cover_art_url?: string;
}

// Weekly new releases (ListenBrainz, ranked by artist popularity)
export interface NewRelease {
  id: number;
  artist_name: string;
  album_title: string;
  release_date: string | null;
  release_type: string | null;
  url: string;
  cover_art_url: string | null;
  critic_score: number | null; // older AOTY/AllMusic rows only (0-100)
  popularity: number | null; // all-time ListenBrainz listens of the top credited artist
  genre: string | null; // ListenBrainz tags, comma-separated
  musicbrainz_id: string | null; // release group
  artist_musicbrainz_id: string | null;
  is_hidden: boolean; // hidden by the user for this week (survives refetches)
  in_top: boolean; // false: outside the top list, shown because a critic reviewed it
  reviews: ReleaseReviewBadge[]; // critic reviews, matched when the list is read
  week_year: number;
  week_number: number;
  scraped_at: string;
  // Database status
  existing_album_id: number | null;
  is_owned: boolean;
  is_wishlisted: boolean;
}

export interface NewReleasesScrapeStatus {
  id: number;
  status: 'idle' | 'pending' | 'scraping' | 'completed' | 'error';
  last_scrape_at: string | null;
  next_scrape_at: string | null;
  albums_found: number;
  error_message: string | null;
}

// Downloads (slskd integration)
export interface BeetsCandidate {
  id: string;
  artist: string;
  album: string;
  year: number | null;
  tracks: number;
  distance: number;
  confidence: number;
  musicbrainz_url: string | null;
}

export interface BeetsAppliedMatch {
  status: string;  // applied, skipped, no_match, failed, etc.
  musicbrainz_id?: string | null;
  musicbrainz_url?: string | null;
  note?: string | null;
  error?: string | null;
  selected_match_id?: string | null;
}

export interface Download {
  id: number;
  album_id: number | null;
  artist_name: string;
  album_title: string;
  slskd_username: string | null;
  total_files: number;
  completed_files: number;
  total_bytes: number;
  completed_bytes: number;
  status: 'queued' | 'pending' | 'searching' | 'downloading' | 'matching' | 'completed' | 'pending_review' | 'failed' | 'moved' | 'cancelled';
  error_message: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  progress_percent: number;
  is_manual?: boolean;
  beets_candidates?: BeetsCandidate[] | null;
  beets_applied_match?: BeetsAppliedMatch | null;
}

export interface BatchDownloadResult {
  queued: number;
  skipped: number;
  interval_seconds: number;
  skipped_reasons: string[];
}

export interface DownloadFolderEntry {
  name: string;
  path: string; // relative to the downloads directory
  audio_count: number;
  has_subfolders: boolean;
}

export interface DownloadFolderListing {
  path: string; // '' = downloads root
  parent: string | null;
  audio_count: number;
  folders: DownloadFolderEntry[];
}

export interface DownloadQueueStatus {
  queued_count: number;
  interval_seconds: number;
  seconds_until_next: number;
}

export interface DiscogsImportStatus {
  status: 'idle' | 'running' | 'completed' | 'cancelled' | 'error';
  message: string | null;
  filename: string | null;
  started_at: string | null;
  finished_at: string | null;
  total_rows: number;
  already_owned: number;
  already_wishlisted: number;
  tagged_existing: number;
  to_lookup: number;
  processed: number;
  added: number;
  added_unmatched: number;
  failed: number;
  current: string | null;
  estimated_seconds_left: number | null;
  unmatched: string[];
  failed_items: string[];
}

export interface SlskdStatus {
  enabled: boolean;
  available: boolean;
  url: string | null;
}

export interface BannedSlskdUser {
  id: number;
  username: string;
  created_at: string;
}

export type View = 'albums' | 'artists' | 'artist-detail' | 'wishlist' | 'new-releases' | 'downloads' | 'vinyl-releases' | 'concerts' | 'settings';

export interface MetadataMatchCandidate {
  musicbrainz_id: string;
  title: string;
  artist_name: string | null;
  release_date: string | null;
  release_type: string | null;
  track_count: number | null;
  country: string | null;
  cover_art_url: string | null;
  match_score: number;
}

export interface AppSettings {
  music_folder: string;
  database_url: string;
  slskd: {
    enabled: boolean;
    url: string | null;
    download_dir: string | null;
    api_key_set: boolean;
  };
}

export interface VinylRelease {
  id: number;
  reddit_id: string;
  title: string;
  url: string;
  author: string | null;
  score: number;
  num_comments: number;
  flair: string | null;
  thumbnail: string | null;
  matched_artist_id: number | null;
  matched_artist_name: string | null;
  posted_at: string | null;
  scraped_at: string;
  created_at: string;
}

export interface VinylReleasesScrapeStatus {
  id: number;
  status: 'idle' | 'scraping' | 'completed' | 'error';
  last_scrape_at: string | null;
  posts_found: number;
  matches_found: number;
  current_post: number;
  total_posts: number;
  error_message: string | null;
}

export interface Concert {
  id: number;
  bandsintown_id: string;
  artist_id: number | null;
  artist_name: string;
  event_date: string;
  venue_name: string | null;
  venue_city: string | null;
  venue_region: string | null;
  venue_country: string | null;
  ticket_url: string | null;
  event_url: string | null;
  lineup: string | null;
  description: string | null;
  scraped_at: string;
}

export interface ConcertScrapeStatus {
  id: number;
  status: 'idle' | 'scraping' | 'completed' | 'error';
  last_scrape_at: string | null;
  artists_checked: number;
  total_artists: number;
  concerts_found: number;
  current_artist: number;
  error_message: string | null;
}

export interface UserSettings {
  id: number;
  concert_city: string | null;
}

export interface ReleaseCheckSection {
  status: 'scanning' | 'completed' | 'error' | 'cancelled' | string;
  artists_checked: number;
  total_artists: number;
  added: { artist: string; title: string; release_date: string | null }[];
  failures: { artist: string; error: string }[];
  error: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface ReleaseCheckReport {
  id: number;
  trigger: 'nightly' | 'manual' | string;
  status: 'running' | 'completed' | 'error' | 'cancelled' | 'interrupted' | string;
  started_at: string | null;
  completed_at: string | null;
  seen: boolean;
  upcoming: ReleaseCheckSection | null;
  fetch_missing: ReleaseCheckSection | null;
}

export type ReviewSource = 'pitchfork' | 'northern_transmissions';

export interface ReleaseReviewBadge {
  source: ReviewSource;
  source_label: string;
  url: string;
  summary: string | null;
  author: string | null;
  published_at: string | null;
}

// A critic review of new music published in a given week (any release date)
export interface PitchforkReview {
  id: number;
  source: ReviewSource;
  source_label: string;
  url: string;
  title: string;
  artist_name: string;
  author: string | null;
  summary: string | null;
  thumbnail_url: string | null;
  published_at: string | null;
  release_date: string | null; // YYYY-MM-DD from MusicBrainz; null if not found there
  musicbrainz_id: string | null;
  artist_musicbrainz_id: string | null;
  existing_album_id: number | null;
  is_owned: boolean;
  is_wishlisted: boolean;
}
