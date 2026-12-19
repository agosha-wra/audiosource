import { useState, useEffect, useRef, useCallback } from 'react';
import type { Artist, UpcomingStatus } from '../types';
import { deleteArtist, fetchMissingAlbums, getUpcomingStatus, previewArtistCleanup, cleanupArtists } from '../api';

interface ArtistsViewProps {
  onArtistClick: (artistId: number) => void;
  artists: Artist[];
  setArtists: (artists: Artist[]) => void;
  loaded: boolean;
  loadArtists: () => Promise<void>;
  loadMoreArtists: () => Promise<void>;
  hasMore: boolean;
  sort: string;
  onSortChange: (sort: string) => void;
  search: string;
  onSearchChange: (search: string) => void;
  savedScrollPos: number;
  shouldRestoreScroll: boolean;
  onScrollRestored: () => void;
  onFetchFinished?: () => void;
}

const SORT_OPTIONS = [
  { value: 'name', label: 'Name (A-Z)' },
  { value: 'name_desc', label: 'Name (Z-A)' },
  { value: 'date_added', label: 'Recently Added' },
  { value: 'owned_desc', label: 'Most Owned Albums' },
  { value: 'owned_asc', label: 'Fewest Owned Albums' },
  { value: 'wishlisted_desc', label: 'Most Wishlisted' },
];

function getInitials(name: string): string {
  if (!name) return '?';
  return name.split(' ').map(w => w[0]).join('').substring(0, 2).toUpperCase();
}

export default function ArtistsView({ 
  onArtistClick, 
  artists, 
  setArtists, 
  loaded, 
  loadArtists, 
  loadMoreArtists, 
  hasMore, 
  sort, 
  onSortChange,
  search,
  onSearchChange,
  savedScrollPos,
  shouldRestoreScroll,
  onScrollRestored,
  onFetchFinished
}: ArtistsViewProps) {
  const [loading, setLoading] = useState(!loaded);
  const [loadingMore, setLoadingMore] = useState(false);
  const [deleting, setDeleting] = useState<Set<number>>(new Set());
  const [fetchingMissing, setFetchingMissing] = useState(false);
  const [fetchStatus, setFetchStatus] = useState<UpcomingStatus | null>(null);
  const observerRef = useRef<IntersectionObserver | null>(null);
  const loadMoreRef = useRef<HTMLDivElement | null>(null);

  // The text box is driven by local state so typing is instant; the (expensive) query is
  // only sent once typing pauses. The committed value lives in App so it survives
  // navigation.
  const [searchInput, setSearchInput] = useState(search);
  useEffect(() => {
    if (searchInput === search) return;
    const timer = setTimeout(() => onSearchChange(searchInput), 300);
    return () => clearTimeout(timer);
  }, [searchInput, search, onSearchChange]);

  // Load artists if not already loaded or when sort/search changes
  useEffect(() => {
    if (loaded) {
      setLoading(false);
      return;
    }
    // loadArtists identity changes with sort/search; a superseded load must not flip the
    // spinner off while the newer one is still running.
    let superseded = false;
    setLoading(true);
    loadArtists().finally(() => {
      if (!superseded) setLoading(false);
    });
    return () => {
      superseded = true;
    };
  }, [loaded, loadArtists]);
  
  // Restore scroll position when returning to the list
  useEffect(() => {
    if (loaded && shouldRestoreScroll && savedScrollPos > 0) {
      // Use setTimeout to ensure DOM is fully ready after render
      const timer = setTimeout(() => {
        window.scrollTo(0, savedScrollPos);
        onScrollRestored();
      }, 50);
      return () => clearTimeout(timer);
    }
  }, [loaded, shouldRestoreScroll, savedScrollPos, onScrollRestored]);

  // Load more when scrolling
  const loadMore = useCallback(async () => {
    if (loadingMore || !hasMore) return;
    
    setLoadingMore(true);
    try {
      await loadMoreArtists();
    } finally {
      setLoadingMore(false);
    }
  }, [hasMore, loadingMore, loadMoreArtists]);

  // Intersection observer for infinite scroll
  useEffect(() => {
    if (loading) return;

    observerRef.current = new IntersectionObserver(
      (entries) => {
        if (entries[0].isIntersecting && hasMore && !loadingMore) {
          loadMore();
        }
      },
      { threshold: 0.1 }
    );

    if (loadMoreRef.current) {
      observerRef.current.observe(loadMoreRef.current);
    }

    return () => {
      if (observerRef.current) {
        observerRef.current.disconnect();
      }
    };
  }, [loading, hasMore, loadingMore, loadMore]);

  const handleDelete = async (e: React.MouseEvent, artistId: number) => {
    e.stopPropagation();
    
    if (deleting.has(artistId)) return;
    
    setDeleting(prev => new Set(prev).add(artistId));
    
    try {
      await deleteArtist(artistId);
      setArtists(artists.filter(a => a.id !== artistId));
    } catch (error) {
      console.error('Error deleting artist:', error);
    } finally {
      setDeleting(prev => {
        const next = new Set(prev);
        next.delete(artistId);
        return next;
      });
    }
  };

  const canDelete = (artist: Artist) => {
    return (artist.owned_album_count || 0) === 0;
  };

  const [cleaningUp, setCleaningUp] = useState(false);

  // Remove artists with no owned or wishlisted album (also done nightly after the scan)
  const handleCleanup = async () => {
    if (cleaningUp) return;
    setCleaningUp(true);
    try {
      const preview = await previewArtistCleanup();
      if (preview.count === 0) {
        window.alert('Nothing to clean up: every artist has an owned or wishlisted album.');
        return;
      }
      const shown = preview.names.slice(0, 15).join('\n');
      const more = preview.count > 15 ? `\n…and ${preview.count - 15} more` : '';
      if (!window.confirm(`Remove ${preview.count} artist${preview.count > 1 ? 's' : ''} with no owned or wishlisted album?\n\n${shown}${more}`)) {
        return;
      }
      const result = await cleanupArtists();
      await loadArtists();
      window.alert(`Removed ${result.removed} artist${result.removed === 1 ? '' : 's'}.`);
    } catch (error) {
      console.error('Error cleaning up artists:', error);
      window.alert(String(error).includes('409')
        ? 'A library scan is running. Try again when it has finished.'
        : 'Cleanup failed, see the console for details.');
    } finally {
      setCleaningUp(false);
    }
  };

  // Handle fetch missing albums
  const handleFetchMissing = async () => {
    try {
      setFetchingMissing(true);
      await fetchMissingAlbums();
    } catch (error) {
      console.error('Error starting fetch:', error);
      setFetchingMissing(false);
    }
  };

  // Poll for fetch status when fetching
  useEffect(() => {
    if (!fetchingMissing) return;

    const interval = setInterval(async () => {
      try {
        const status = await getUpcomingStatus();
        setFetchStatus(status);
        
        if (status.status === 'completed' || status.status === 'error' || status.status === 'idle' || status.status === 'cancelled') {
          setFetchingMissing(false);
          // Refresh artists list
          loadArtists();
          onFetchFinished?.();
        }
      } catch (error) {
        console.error('Error checking fetch status:', error);
      }
    }, 1000);

    return () => clearInterval(interval);
  }, [fetchingMissing, loadArtists, onFetchFinished]);

  return (
    <>
      <header className="header">
        <h1>Artists</h1>
        <div className="header-controls header-controls--stacked">
          <div className="search-box">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
              <circle cx="11" cy="11" r="8"/>
              <path d="M21 21l-4.35-4.35"/>
            </svg>
            <input
              type="text"
              placeholder="Search artists..."
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
            />
          </div>
          <div className="header-controls-toolbar">
          <button 
            className="fetch-missing-btn"
            onClick={handleFetchMissing}
            disabled={fetchingMissing}
          >
            {fetchingMissing ? (
              <>
                <div className="btn-spinner-small" />
                <span>
                  {fetchStatus ? `${fetchStatus.artists_checked}/${fetchStatus.total_artists}` : 'Starting...'}
                </span>
              </>
            ) : (
              <>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <path d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/>
                  <path d="M12 8v4l2 2"/>
                </svg>
                <span>Fetch Missing</span>
              </>
            )}
          </button>
          <button
            className="fetch-missing-btn"
            onClick={handleCleanup}
            disabled={cleaningUp}
            title="Remove artists with no owned or wishlisted album (also runs nightly after the library scan)"
          >
            {cleaningUp ? (
              <div className="btn-spinner-small" />
            ) : (
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6"/>
              </svg>
            )}
            <span>Clean Up</span>
          </button>
          <select 
            className="sort-select" 
            value={sort} 
            onChange={(e) => onSortChange(e.target.value)}
          >
            {SORT_OPTIONS.map(option => (
              <option key={option.value} value={option.value}>{option.label}</option>
            ))}
          </select>
          </div>
        </div>
      </header>
      
      <div className="content">
        {loading ? (
          <div className="loading">
            <div className="loading-spinner" />
          </div>
        ) : artists.length === 0 ? (
          <div className="empty-state">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
              <circle cx="12" cy="8" r="4"/>
              <path d="M4 20c0-4 4-6 8-6s8 2 8 6"/>
            </svg>
            <h2>{search ? 'No matching artists' : 'No artists found'}</h2>
            <p>{search ? `No artists match "${search}"` : 'Scan your library to discover artists.'}</p>
          </div>
        ) : (
          <>
            <div className="artists-grid">
              {artists.map((artist) => (
                <div
                  key={artist.id}
                  className="artist-card"
                  onClick={() => onArtistClick(artist.id)}
                >
                  {canDelete(artist) && (
                    <button
                      className="artist-delete-btn"
                      onClick={(e) => handleDelete(e, artist.id)}
                      disabled={deleting.has(artist.id)}
                      title="Delete artist"
                    >
                      {deleting.has(artist.id) ? (
                        <div className="btn-spinner-small" />
                      ) : (
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                          <path d="M18 6L6 18M6 6l12 12"/>
                        </svg>
                      )}
                    </button>
                  )}
                  {artist.image_url ? (
                    <div className="artist-image">
                      <img 
                        src={artist.image_url} 
                        alt={artist.name}
                        onError={(e) => {
                          e.currentTarget.style.display = 'none';
                          e.currentTarget.parentElement?.classList.add('show-fallback');
                        }}
                      />
                      <span className="artist-initials">{getInitials(artist.name)}</span>
                    </div>
                  ) : (
                    <div className="artist-avatar">{getInitials(artist.name)}</div>
                  )}
                  <div className="artist-name">{artist.name}</div>
                  <div className="artist-album-counts">
                    <span className="owned-count">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M20 6L9 17l-5-5"/>
                      </svg>
                      {artist.owned_album_count || 0}
                    </span>
                    {(artist.missing_album_count || 0) > 0 && (
                      <span className="missing-count">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                          <circle cx="12" cy="12" r="10"/>
                          <path d="M15 9l-6 6M9 9l6 6"/>
                        </svg>
                        {artist.missing_album_count}
                      </span>
                    )}
                    {(artist.wishlisted_album_count || 0) > 0 && (
                      <span className="wishlisted-count">
                        <svg viewBox="0 0 24 24" fill="currentColor" stroke="currentColor" strokeWidth="2">
                          <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>
                        </svg>
                        {artist.wishlisted_album_count}
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
            <div ref={loadMoreRef} className="load-more-trigger">
              {loadingMore && (
                <div className="loading-more">
                  <div className="loading-spinner" />
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </>
  );
}
