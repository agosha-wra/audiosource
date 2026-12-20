import type { Album, Artist, ScanStatus, Stats, MusicBrainzSearchResult, WishlistAddRequest, UpcomingStatus, NewRelease, NewReleasesScrapeStatus, Download, BatchDownloadResult, DownloadFolderListing, DownloadQueueStatus, DiscogsImportStatus, SlskdStatus, BannedSlskdUser, MetadataMatchCandidate, AppSettings, VinylRelease, VinylReleasesScrapeStatus, BeetsCandidate, ReleaseCheckReport, PitchforkReview } from './types';

const API_BASE = '/api';

async function fetchApi<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`${API_BASE}${endpoint}`, {
    headers: {
      'Content-Type': 'application/json',
    },
    ...options,
  });
  
  if (!response.ok) {
    throw new Error(`API error: ${response.status}`);
  }
  
  return response.json();
}

export async function getAlbums(search = '', skip = 0, limit = 100, sort = 'title'): Promise<Album[]> {
  const params = new URLSearchParams();
  if (search) params.set('search', search);
  params.set('skip', skip.toString());
  params.set('limit', limit.toString());
  params.set('sort', sort);
  return fetchApi<Album[]>(`/albums?${params.toString()}`);
}

export async function getAlbum(id: number): Promise<Album> {
  return fetchApi<Album>(`/albums/${id}`);
}

export async function deleteAlbum(id: number): Promise<void> {
  await fetchApi(`/albums/${id}`, { method: 'DELETE' });
}

export async function getArtists(skip = 0, limit = 100, sort = 'name', search = ''): Promise<Artist[]> {
  const params = new URLSearchParams();
  params.set('skip', skip.toString());
  params.set('limit', limit.toString());
  params.set('sort', sort);
  if (search) params.set('search', search);
  return fetchApi<Artist[]>(`/artists?${params.toString()}`);
}

export async function getArtist(id: number): Promise<Artist> {
  return fetchApi<Artist>(`/artists/${id}`);
}

export async function getArtistAlbums(artistId: number): Promise<Album[]> {
  return fetchApi<Album[]>(`/artists/${artistId}/albums`);
}

export async function deleteArtist(artistId: number): Promise<void> {
  await fetchApi(`/artists/${artistId}`, { method: 'DELETE' });
}

export async function previewArtistCleanup(): Promise<{ count: number; names: string[] }> {
  return fetchApi('/artists/cleanup');
}

export async function cleanupArtists(): Promise<{ removed: number; names: string[] }> {
  return fetchApi('/artists/cleanup', { method: 'POST' });
}

export async function getStats(): Promise<Stats> {
  return fetchApi<Stats>('/stats');
}

export async function startScan(forceRescan = false): Promise<ScanStatus> {
  return fetchApi<ScanStatus>('/scan', {
    method: 'POST',
    body: JSON.stringify({ force_rescan: forceRescan }),
  });
}

export async function getScanStatus(): Promise<ScanStatus> {
  return fetchApi<ScanStatus>('/scan/status');
}

// Wishlist
export async function getWishlist(): Promise<Album[]> {
  return fetchApi<Album[]>('/wishlist');
}

export async function addToWishlist(request: WishlistAddRequest): Promise<Album> {
  return fetchApi<Album>('/wishlist', {
    method: 'POST',
    body: JSON.stringify(request),
  });
}

export async function removeFromWishlist(albumId: number): Promise<void> {
  await fetchApi<void>(`/wishlist/${albumId}`, {
    method: 'DELETE',
  });
}

// MusicBrainz Search
export async function searchMusicBrainz(query: string, artist = ''): Promise<MusicBrainzSearchResult[]> {
  const params = new URLSearchParams({ q: query.trim() });
  if (artist.trim()) params.set('artist', artist.trim());
  return fetchApi<MusicBrainzSearchResult[]>(`/search/musicbrainz?${params.toString()}`);
}

// Upcoming Releases
export async function checkUpcomingReleases(): Promise<UpcomingStatus> {
  return fetchApi<UpcomingStatus>('/upcoming/check', { method: 'POST' });
}

export async function getUpcomingStatus(): Promise<UpcomingStatus> {
  return fetchApi<UpcomingStatus>('/upcoming/status');
}

export async function cancelUpcomingCheck(): Promise<UpcomingStatus> {
  return fetchApi<UpcomingStatus>('/upcoming/cancel', { method: 'POST' });
}

export async function getUpcomingAlbums(): Promise<Album[]> {
  return fetchApi<Album[]>('/upcoming/albums');
}

export async function fetchMissingAlbums(): Promise<UpcomingStatus> {
  return fetchApi<UpcomingStatus>('/artists/fetch-missing', { method: 'POST' });
}

// New Releases (ListenBrainz)
export async function getNewReleases(year?: number, week?: number): Promise<NewRelease[]> {
  const params = new URLSearchParams();
  if (year) params.append('year', year.toString());
  if (week) params.append('week', week.toString());
  const queryString = params.toString();
  return fetchApi<NewRelease[]>(`/new-releases${queryString ? `?${queryString}` : ''}`);
}

export async function scrapeNewReleases(year?: number, week?: number): Promise<NewReleasesScrapeStatus> {
  const params = new URLSearchParams();
  if (year) params.append('year', year.toString());
  if (week) params.append('week', week.toString());
  const queryString = params.toString();
  return fetchApi<NewReleasesScrapeStatus>(`/new-releases/scrape${queryString ? `?${queryString}` : ''}`, {
    method: 'POST',
  });
}

export async function getNewReleasesScrapeStatus(): Promise<NewReleasesScrapeStatus> {
  return fetchApi<NewReleasesScrapeStatus>('/new-releases/status');
}

// Downloads (slskd integration)
export async function getSlskdStatus(): Promise<SlskdStatus> {
  return fetchApi<SlskdStatus>('/downloads/slskd-status');
}

export async function getDownloads(): Promise<Download[]> {
  return fetchApi<Download[]>('/downloads');
}

// Queue several albums; the server starts one every `interval_seconds` (Soulseek rate limit).
export async function startBatchDownload(albumIds: number[]): Promise<BatchDownloadResult> {
  return fetchApi<BatchDownloadResult>('/downloads/batch', {
    method: 'POST',
    body: JSON.stringify({ album_ids: albumIds }),
  });
}

async function throwApiError(response: Response): Promise<never> {
  let detail = `API error: ${response.status}`;
  try {
    const body = await response.json();
    if (typeof body?.detail === 'string') detail = body.detail;
  } catch { /* keep the generic message */ }
  throw new Error(detail);
}

// Browse the downloads directory (for the manual download folder picker)
export async function getDownloadFolders(path = ''): Promise<DownloadFolderListing> {
  const response = await fetch(`${API_BASE}/downloads/folders?path=${encodeURIComponent(path)}`);
  if (!response.ok) return throwApiError(response);
  return response.json();
}

// Use a folder from the downloads dir as the source for a wishlisted album
export async function startManualDownload(albumId: number, folderPath: string): Promise<Download> {
  const response = await fetch(`${API_BASE}/downloads/manual`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ album_id: albumId, folder_path: folderPath }),
  });
  if (!response.ok) return throwApiError(response);
  return response.json();
}

export async function getDownloadQueueStatus(): Promise<DownloadQueueStatus> {
  return fetchApi<DownloadQueueStatus>('/downloads/queue-status');
}

// Discogs collection CSV -> wishlist (runs in the background on the server)
export async function startDiscogsImport(content: string, filename: string): Promise<DiscogsImportStatus> {
  const response = await fetch(`${API_BASE}/import/discogs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content, filename }),
  });
  if (!response.ok) {
    let detail = `API error: ${response.status}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch { /* keep the generic message */ }
    throw new Error(detail);
  }
  return response.json();
}

export async function getDiscogsImportStatus(): Promise<DiscogsImportStatus> {
  return fetchApi<DiscogsImportStatus>('/import/discogs/status');
}

export async function cancelDiscogsImport(): Promise<{ cancelling: boolean }> {
  return fetchApi<{ cancelling: boolean }>('/import/discogs/cancel', { method: 'POST' });
}

export async function getDownload(downloadId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${downloadId}`);
}

export async function startDownload(albumId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${albumId}`, { method: 'POST' });
}

export async function moveDownload(downloadId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${downloadId}/move`, { method: 'POST' });
}

export async function retryDownload(downloadId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${downloadId}/retry`, { method: 'POST' });
}

export async function cancelDownload(downloadId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${downloadId}/cancel`, { method: 'POST' });
}

export async function banUserAndRestartDownload(downloadId: number): Promise<Download> {
  return fetchApi<Download>(`/downloads/${downloadId}/ban-user-and-restart`, { method: 'POST' });
}

export async function getBannedUsers(): Promise<BannedSlskdUser[]> {
  return fetchApi<BannedSlskdUser[]>('/downloads/banned-users');
}

export async function unbanUser(username: string): Promise<void> {
  await fetchApi(`/downloads/banned-users/${encodeURIComponent(username)}`, { method: 'DELETE' });
}

export async function deleteDownload(downloadId: number): Promise<void> {
  await fetchApi(`/downloads/${downloadId}`, { method: 'DELETE' });
}

export async function getDownloadCandidates(downloadId: number): Promise<BeetsCandidate[]> {
  return fetchApi<BeetsCandidate[]>(`/downloads/${downloadId}/candidates`);
}

export async function applyDownloadMatch(
  downloadId: number, 
  matchId?: string, 
  skipTagging: boolean = false
): Promise<void> {
  const params = new URLSearchParams();
  if (matchId) params.set('match_id', matchId);
  if (skipTagging) params.set('skip_tagging', 'true');
  const queryString = params.toString();
  await fetchApi(`/downloads/${downloadId}/apply-match${queryString ? `?${queryString}` : ''}`, { 
    method: 'POST' 
  });
}

// Cancel scan
export async function cancelScan(): Promise<ScanStatus> {
  return fetchApi<ScanStatus>('/scan/cancel', { method: 'POST' });
}

// Metadata matching
export async function getMetadataMatches(albumId: number): Promise<MetadataMatchCandidate[]> {
  return fetchApi<MetadataMatchCandidate[]>(`/albums/${albumId}/metadata-matches`);
}

export async function applyMetadata(albumId: number, musicbrainzId: string): Promise<Album> {
  return fetchApi<Album>(`/albums/${albumId}/apply-metadata`, {
    method: 'POST',
    body: JSON.stringify({ musicbrainz_id: musicbrainzId }),
  });
}

// Settings
export async function getAppSettings(): Promise<AppSettings> {
  return fetchApi<AppSettings>('/settings');
}

// Vinyl Releases
export async function getVinylReleases(skip = 0, limit = 50): Promise<VinylRelease[]> {
  return fetchApi<VinylRelease[]>(`/vinyl-releases?skip=${skip}&limit=${limit}`);
}

export async function scrapeVinylReleases(): Promise<VinylReleasesScrapeStatus> {
  return fetchApi<VinylReleasesScrapeStatus>('/vinyl-releases/scrape', { method: 'POST' });
}

export async function getVinylReleasesStatus(): Promise<VinylReleasesScrapeStatus> {
  return fetchApi<VinylReleasesScrapeStatus>('/vinyl-releases/status');
}

export async function deleteVinylRelease(releaseId: number): Promise<void> {
  await fetchApi(`/vinyl-releases/${releaseId}`, { method: 'DELETE' });
}

// Concerts
import type { Concert, ConcertScrapeStatus } from './types';

export async function getConcerts(skip = 0, limit = 50): Promise<Concert[]> {
  return fetchApi<Concert[]>(`/concerts?skip=${skip}&limit=${limit}`);
}

export async function scrapeConcerts(): Promise<ConcertScrapeStatus> {
  return fetchApi<ConcertScrapeStatus>('/concerts/scrape', { method: 'POST' });
}

export async function getConcertStatus(): Promise<ConcertScrapeStatus> {
  return fetchApi<ConcertScrapeStatus>('/concerts/status');
}

export async function deleteConcert(concertId: number): Promise<void> {
  await fetchApi(`/concerts/${concertId}`, { method: 'DELETE' });
}

export async function getReleaseReports(limit = 14): Promise<ReleaseCheckReport[]> {
  return fetchApi<ReleaseCheckReport[]>(`/release-reports?limit=${limit}`);
}

export async function markReleaseReportSeen(id: number): Promise<ReleaseCheckReport> {
  return fetchApi<ReleaseCheckReport>(`/release-reports/${id}/seen`, { method: 'POST' });
}

export async function setNewReleaseHidden(releaseId: number, hidden: boolean): Promise<{ hidden: boolean }> {
  return fetchApi(`/new-releases/${releaseId}/hide`, { method: hidden ? 'POST' : 'DELETE' });
}

export async function getPitchforkWeek(year: number, week: number): Promise<PitchforkReview[]> {
  return fetchApi<PitchforkReview[]>(`/pitchfork/reviews?year=${year}&week=${week}`);
}
