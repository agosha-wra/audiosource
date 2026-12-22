import { useState, useEffect, useCallback } from 'react';
import type { NewRelease, NewReleasesScrapeStatus, PitchforkReview } from '../types';
import { getNewReleases, scrapeNewReleases, getNewReleasesScrapeStatus, addToWishlist, setNewReleaseHidden, getPitchforkWeek } from '../api';

// "Reviewed this week" shows this many cards until expanded.
const REVIEWS_PREVIEW_COUNT = 6;

interface NewReleasesViewProps {
  onWishlistChange?: () => void;
  initialYear?: number;
  initialWeek?: number;
  onWeekChange?: (year: number, week: number) => void;
}

// 5806849 -> "5.8M", 493140 -> "493K"
function formatListens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1)}M`;
  if (n >= 1_000) return `${Math.round(n / 1_000)}K`;
  return String(n);
}

// Get ISO week number and year for a given date
function getISOWeek(date: Date): { year: number; week: number } {
  const d = new Date(Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()));
  const dayNum = d.getUTCDay() || 7;
  d.setUTCDate(d.getUTCDate() + 4 - dayNum);
  const yearStart = new Date(Date.UTC(d.getUTCFullYear(), 0, 1));
  const weekNo = Math.ceil((((d.getTime() - yearStart.getTime()) / 86400000) + 1) / 7);
  return { year: d.getUTCFullYear(), week: weekNo };
}

// Get date range for a given ISO week
function getWeekDateRange(year: number, week: number): { start: Date; end: Date } {
  const jan4 = new Date(year, 0, 4);
  const dayOfWeek = jan4.getDay() || 7;
  const firstMonday = new Date(jan4);
  firstMonday.setDate(jan4.getDate() - dayOfWeek + 1);
  
  const start = new Date(firstMonday);
  start.setDate(firstMonday.getDate() + (week - 1) * 7);
  
  const end = new Date(start);
  end.setDate(start.getDate() + 6);
  
  return { start, end };
}

// Format date range as "Dec 16 - Dec 22"
function formatWeekRange(year: number, week: number): string {
  const { start, end } = getWeekDateRange(year, week);
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  return `${months[start.getMonth()]} ${start.getDate()} - ${months[end.getMonth()]} ${end.getDate()}`;
}

// Navigate to previous/next week
function navigateWeek(year: number, week: number, delta: number): { year: number; week: number } {
  const { start } = getWeekDateRange(year, week);
  start.setDate(start.getDate() + delta * 7);
  return getISOWeek(start);
}

export default function NewReleasesView({ onWishlistChange, initialYear, initialWeek, onWeekChange }: NewReleasesViewProps) {
  // Initialize with URL params or current week
  const currentWeek = getISOWeek(new Date());
  const [selectedYear, setSelectedYear] = useState(initialYear || currentWeek.year);
  const [selectedWeek, setSelectedWeek] = useState(initialWeek || currentWeek.week);
  
  const [releases, setReleases] = useState<NewRelease[]>([]);
  const [loading, setLoading] = useState(true);
  const [scrapeStatus, setScrapeStatus] = useState<NewReleasesScrapeStatus | null>(null);
  const [isScraping, setIsScraping] = useState(false);
  const [scrapeError, setScrapeError] = useState<string | null>(null);
  const [failedImages, setFailedImages] = useState<Set<number>>(new Set());
  const [wishlisted, setWishlisted] = useState<Set<number>>(new Set());
  const [addingToWishlist, setAddingToWishlist] = useState<Set<number>>(new Set());
  const [showHidden, setShowHidden] = useState(false);
  const [weekReviews, setWeekReviews] = useState<PitchforkReview[]>([]);
  const [showAllReviews, setShowAllReviews] = useState(false);
  const [reviewWishlisted, setReviewWishlisted] = useState<Set<number>>(new Set());

  const fetchReleases = useCallback(async (year: number, week: number) => {
    setLoading(true);
    // Reviews published this week load alongside; a failure just hides the section.
    setShowAllReviews(false);
    getPitchforkWeek(year, week).then(setWeekReviews).catch(() => setWeekReviews([]));
    try {
      const data = await getNewReleases(year, week);
      setReleases(data);
    } catch (error) {
      console.error('Error fetching releases:', error);
      setReleases([]);
    } finally {
      setLoading(false);
    }
  }, []);

  const fetchScrapeStatus = useCallback(async () => {
    try {
      const status = await getNewReleasesScrapeStatus();
      setScrapeStatus(status);
      return status;
    } catch (error) {
      console.error('Error fetching scrape status:', error);
      return null;
    }
  }, []);

  useEffect(() => {
    fetchReleases(selectedYear, selectedWeek);
    fetchScrapeStatus().then((status) => {
      if (status && (status.status === 'scraping' || status.status === 'pending')) {
        setIsScraping(true);
      }
    });
  }, [selectedYear, selectedWeek, fetchReleases, fetchScrapeStatus]);

  useEffect(() => {
    if (!isScraping) return;

    const interval = setInterval(async () => {
      const status = await fetchScrapeStatus();
      if (status && (status.status === 'completed' || status.status === 'error' || status.status === 'idle')) {
        setIsScraping(false);
        if (status.status === 'error' && status.error_message) {
          setScrapeError(status.error_message);
        }
        fetchReleases(selectedYear, selectedWeek);
      }
    }, 1000);

    return () => clearInterval(interval);
  }, [isScraping, fetchScrapeStatus, fetchReleases, selectedYear, selectedWeek]);

  const handleScrape = async () => {
    setScrapeError(null);
    setIsScraping(true);
    try {
      const status = await scrapeNewReleases(selectedYear, selectedWeek);
      setScrapeStatus(status);
      if (status.status === 'scraping' || status.status === 'pending') {
        setIsScraping(true);
      } else {
        setIsScraping(false);
        if (status.status === 'error' && status.error_message) {
          setScrapeError(status.error_message);
        }
        fetchReleases(selectedYear, selectedWeek);
      }
    } catch (error) {
      console.error('Error starting scrape:', error);
      setIsScraping(false);
      setScrapeError('Could not start the fetch. Try again.');
    }
  };

  const handlePrevWeek = () => {
    const prev = navigateWeek(selectedYear, selectedWeek, -1);
    setSelectedYear(prev.year);
    setSelectedWeek(prev.week);
    onWeekChange?.(prev.year, prev.week);
  };

  const handleNextWeek = () => {
    const next = navigateWeek(selectedYear, selectedWeek, 1);
    // Don't allow navigating past current week
    if (next.year > currentWeek.year || (next.year === currentWeek.year && next.week > currentWeek.week)) {
      return;
    }
    setSelectedYear(next.year);
    setSelectedWeek(next.week);
    onWeekChange?.(next.year, next.week);
  };

  const handleCurrentWeek = () => {
    setSelectedYear(currentWeek.year);
    setSelectedWeek(currentWeek.week);
    onWeekChange?.(currentWeek.year, currentWeek.week);
  };

  const isCurrentWeek = selectedYear === currentWeek.year && selectedWeek === currentWeek.week;

  const hiddenCount = releases.filter(r => r.is_hidden).length;
  const visibleReleases = showHidden ? releases : releases.filter(r => !r.is_hidden);

  const handleToggleHidden = async (release: NewRelease) => {
    const hidden = !release.is_hidden;
    // Optimistic: flip it now, put it back if the server refuses.
    setReleases(prev => prev.map(r => r.id === release.id ? { ...r, is_hidden: hidden } : r));
    try {
      await setNewReleaseHidden(release.id, hidden);
    } catch (error) {
      console.error('Error hiding release:', error);
      setReleases(prev => prev.map(r => r.id === release.id ? { ...r, is_hidden: !hidden } : r));
    }
  };

  const handleWishlistReview = async (review: PitchforkReview) => {
    if (review.is_owned || review.is_wishlisted || reviewWishlisted.has(review.id)) return;
    try {
      await addToWishlist({
        album_id: review.existing_album_id || undefined,
        musicbrainz_id: review.musicbrainz_id || undefined,
        artist_musicbrainz_id: review.artist_musicbrainz_id || undefined,
        title: review.title,
        artist_name: review.artist_name,
        release_date: review.release_date || undefined,
        cover_art_url: review.thumbnail_url || undefined,
      });
      setReviewWishlisted(prev => new Set(prev).add(review.id));
      onWishlistChange?.();
    } catch (error) {
      console.error('Error adding reviewed album to wishlist:', error);
    }
  };

  const formatMbDate = (value: string | null) => {
    if (!value) return 'Not on MusicBrainz yet';
    const d = new Date(`${value.length === 4 ? `${value}-01-01` : value.length === 7 ? `${value}-01` : value}T00:00:00`);
    if (Number.isNaN(d.getTime())) return value;
    return value.length === 4 ? value : d.toLocaleDateString(undefined, { month: 'short', day: value.length === 10 ? 'numeric' : undefined, year: d.getFullYear() === new Date().getFullYear() ? undefined : 'numeric' });
  };

  const handleImageError = (id: number) => {
    setFailedImages(prev => new Set(prev).add(id));
  };

  // Check if a release is already in our library (owned or wishlisted)
  const isInLibrary = (release: NewRelease) => {
    return release.is_owned || release.is_wishlisted || wishlisted.has(release.id);
  };

  const getButtonState = (release: NewRelease): 'owned' | 'wishlisted' | 'available' => {
    if (release.is_owned) return 'owned';
    if (release.is_wishlisted || wishlisted.has(release.id)) return 'wishlisted';
    return 'available';
  };

  const handleAddToWishlist = async (e: React.MouseEvent, release: NewRelease) => {
    e.preventDefault();
    e.stopPropagation();
    
    if (isInLibrary(release) || addingToWishlist.has(release.id)) return;
    
    setAddingToWishlist(prev => new Set(prev).add(release.id));
    
    try {
      await addToWishlist({
        musicbrainz_id: release.musicbrainz_id || undefined,
        artist_musicbrainz_id: release.artist_musicbrainz_id || undefined,
        title: release.album_title,
        artist_name: release.artist_name,
        release_date: release.release_date || undefined,
        release_type: release.release_type || undefined,
        cover_art_url: release.cover_art_url || undefined,
      });
      
      setWishlisted(prev => new Set(prev).add(release.id));
      onWishlistChange?.();
    } catch (error) {
      console.error('Error adding to wishlist:', error);
    } finally {
      setAddingToWishlist(prev => {
        const next = new Set(prev);
        next.delete(release.id);
        return next;
      });
    }
  };

  const getScoreColor = (score: number | null) => {
    if (score === null) return 'var(--text-muted)';
    if (score >= 80) return '#22c55e';
    if (score >= 70) return '#84cc16';
    if (score >= 60) return '#eab308';
    if (score >= 50) return '#f97316';
    return '#ef4444';
  };

  const formatLastScrape = (date: string | null) => {
    if (!date) return 'Never';
    const d = new Date(date);
    const now = new Date();
    const diff = now.getTime() - d.getTime();
    const hours = Math.floor(diff / (1000 * 60 * 60));
    if (hours < 1) return 'Just now';
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    return `${days}d ago`;
  };

  return (
    <>
      <header className="header">
        <div className="header-title-group">
          <h1>New Releases</h1>
          <span className="header-subtitle">
            New albums from ListenBrainz, ranked by artist popularity
          </span>
        </div>
        <div className="header-actions">
          <span className="scrape-info">
            Last updated: {formatLastScrape(scrapeStatus?.last_scrape_at ?? null)}
            {(scrapeError || (scrapeStatus?.status === 'error' && scrapeStatus.error_message)) && (
              <> · <span className="scrape-error" title={scrapeError || scrapeStatus?.error_message || ''}>Failed</span></>
            )}
          </span>
          <button 
            className="refresh-btn"
            onClick={handleScrape}
            disabled={isScraping}
          >
            <svg 
              viewBox="0 0 24 24" 
              fill="none" 
              stroke="currentColor" 
              strokeWidth="2"
              className={isScraping ? 'spinning' : ''}
            >
              <path d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/>
              <path d="M12 8v4l2 2"/>
            </svg>
            <span>{isScraping ? 'Refreshing...' : 'Refresh'}</span>
          </button>
        </div>
      </header>

      {/* Week Selector */}
      <div className="week-selector">
        <button 
          className="week-nav-btn" 
          onClick={handlePrevWeek}
          title="Previous week"
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <polyline points="15,18 9,12 15,6"/>
          </svg>
        </button>
        
        <div className="week-info">
          <span className="week-label">Week {selectedWeek}, {selectedYear}</span>
          <span className="week-dates">{formatWeekRange(selectedYear, selectedWeek)}</span>
        </div>
        
        <button 
          className="week-nav-btn" 
          onClick={handleNextWeek}
          disabled={isCurrentWeek}
          title={isCurrentWeek ? 'Already on current week' : 'Next week'}
        >
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <polyline points="9,18 15,12 9,6"/>
          </svg>
        </button>
        
        {!isCurrentWeek && (
          <button 
            className="week-today-btn"
            onClick={handleCurrentWeek}
            title="Go to current week"
          >
            Today
          </button>
        )}

        {hiddenCount > 0 && (
          <button
            className={`week-hidden-toggle ${showHidden ? 'active' : ''}`}
            onClick={() => setShowHidden(v => !v)}
            title={showHidden ? 'Hide the albums you hid again' : 'Show the albums you hid this week'}
          >
            {showHidden ? 'Hide hidden' : `Show hidden (${hiddenCount})`}
          </button>
        )}
      </div>
      
      <div className="content">
        {!loading && weekReviews.length > 0 && (
          <section className="pitchfork-week">
            <h2 className="pitchfork-week-title">
              Reviewed this week <span>{weekReviews.length}</span>
            </h2>
            <div className="pitchfork-week-grid">
              {(showAllReviews ? weekReviews : weekReviews.slice(0, REVIEWS_PREVIEW_COUNT)).map(review => {
                const inLibrary = review.is_owned || review.is_wishlisted || reviewWishlisted.has(review.id);
                return (
                  <div key={review.id} className={`pitchfork-week-card review-source-${review.source}`}>
                    <a href={review.url} target="_blank" rel="noopener noreferrer" className="pitchfork-week-link" title={review.summary || undefined}>
                      {review.thumbnail_url ? (
                        <img src={review.thumbnail_url} alt="" loading="lazy" referrerPolicy="no-referrer" />
                      ) : (
                        <div className="pitchfork-week-noimg" />
                      )}
                      <div className="pitchfork-week-info">
                        <div className="pitchfork-week-album">{review.title}</div>
                        <div className="pitchfork-week-artist">{review.artist_name}</div>
                        <div className="pitchfork-week-meta">
                          <span className="pitchfork-week-source">{review.source_label}</span> · {review.release_date ? `Released ${formatMbDate(review.release_date)}` : 'Not on MusicBrainz yet'}{review.author ? ` · ${review.author}` : ''}
                        </div>
                      </div>
                    </a>
                    <button
                      className={`pitchfork-week-wishlist ${review.is_owned ? 'owned' : inLibrary ? 'wishlisted' : ''}`}
                      onClick={() => handleWishlistReview(review)}
                      disabled={inLibrary}
                      title={review.is_owned ? 'Already in library' : inLibrary ? 'In wishlist' : 'Add to wishlist'}
                    >
                      {review.is_owned ? (
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"><polyline points="20,6 9,17 4,12"/></svg>
                      ) : (
                        <svg viewBox="0 0 24 24" fill={inLibrary ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth="2">
                          <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>
                        </svg>
                      )}
                    </button>
                  </div>
                );
              })}
            </div>
            {weekReviews.length > REVIEWS_PREVIEW_COUNT && (
              <button className="pitchfork-week-more" onClick={() => setShowAllReviews(v => !v)}>
                {showAllReviews ? 'Show fewer' : `Show all ${weekReviews.length}`}
              </button>
            )}
          </section>
        )}
        {loading ? (
          <div className="loading">
            <div className="loading-spinner" />
          </div>
        ) : visibleReleases.length === 0 ? (
          <div className="empty-state">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
              <path d="M9 19V6l12-3v13"/>
              <circle cx="6" cy="18" r="3"/>
              <circle cx="18" cy="16" r="3"/>
            </svg>
            {releases.length > 0 ? (
              <>
                <h2>All albums this week are hidden</h2>
                <p>Use "Show hidden" above to bring them back.</p>
              </>
            ) : (
              <>
                <h2>No releases for this week</h2>
                <p>
                  New albums appear as MusicBrainz editors add them, often a few days late.
                  This page refreshes the current and previous week every night.
                </p>
                <button className="primary-btn" onClick={handleScrape} disabled={isScraping}>
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                    <path d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z"/>
                    <path d="M12 8v4l2 2"/>
                  </svg>
                  <span>{isScraping ? 'Fetching...' : 'Fetch Releases'}</span>
                </button>
              </>
            )}
          </div>
          ) : (
            <div className="new-releases-grid">
              {visibleReleases.map((release, index) => (
              <div key={release.id} className={`new-release-row ${release.is_hidden ? 'is-hidden' : ''}`}>
                <a
                  href={release.url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="new-release-card"
                >
                  <div className="new-release-rank">#{index + 1}</div>
                  <div className="new-release-cover">
                    {release.cover_art_url && !failedImages.has(release.id) ? (
                      <img 
                        src={release.cover_art_url} 
                        alt={release.album_title}
                        loading="lazy"
                        referrerPolicy="no-referrer"
                        onError={() => handleImageError(release.id)}
                      />
                    ) : (
                      <div className="cover-placeholder">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
                          <circle cx="12" cy="12" r="10"/>
                          <circle cx="12" cy="12" r="3"/>
                        </svg>
                      </div>
                    )}
                    {release.popularity ? (
                      <div
                        className="critic-score popularity-score"
                        title={`${release.popularity.toLocaleString()} all-time listens for this artist on ListenBrainz`}
                      >
                        {formatListens(release.popularity)}
                      </div>
                    ) : release.critic_score !== null && (
                      <div
                        className="critic-score"
                        style={{ backgroundColor: getScoreColor(release.critic_score) }}
                      >
                        {release.critic_score}
                      </div>
                    )}
                  </div>
                  <div className="new-release-info">
                    <div className="new-release-title">
                      {release.release_type === 'EP' && <span className="release-type-tag">EP</span>}
                      {release.album_title}
                    </div>
                    <div className="new-release-artist">{release.artist_name}</div>
                    <div className="new-release-meta">
                      {release.reviews.map(review => (
                        <span
                          key={review.source}
                          className={`review-badge review-badge-${review.source}`}
                          role="link"
                          tabIndex={0}
                          title={[review.summary, review.author && `— ${review.author}`].filter(Boolean).join(' ') || `Read the ${review.source_label} review`}
                          onClick={(e) => {
                            // The card is itself a link; a nested <a> isn't valid HTML.
                            e.preventDefault();
                            e.stopPropagation();
                            window.open(review.url, '_blank', 'noopener,noreferrer');
                          }}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') {
                              e.preventDefault();
                              e.stopPropagation();
                              window.open(review.url, '_blank', 'noopener,noreferrer');
                            }
                          }}
                        >
                          {review.source === 'northern_transmissions' ? 'NT' : review.source_label} review
                        </span>
                      ))}
                      <span className="release-date">{release.release_date || 'TBA'}</span>
                      {release.genre && (
                        <>
                          <span className="meta-separator">•</span>
                          <span className="release-label">{release.genre}</span>
                        </>
                      )}
                    </div>
                  </div>
                  <div className="aoty-link">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M18 13v6a2 2 0 01-2 2H5a2 2 0 01-2-2V8a2 2 0 012-2h6"/>
                      <polyline points="15,3 21,3 21,9"/>
                      <line x1="10" y1="14" x2="21" y2="3"/>
                    </svg>
                  </div>
                </a>
                <button
                  className={`new-release-hide-btn ${release.is_hidden ? 'active' : ''}`}
                  onClick={() => handleToggleHidden(release)}
                  title={release.is_hidden ? 'Show this album again' : 'Hide this album for this week'}
                  aria-label={release.is_hidden ? 'Unhide album' : 'Hide album'}
                >
                  {release.is_hidden ? (
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>
                      <circle cx="12" cy="12" r="3"/>
                    </svg>
                  ) : (
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/>
                      <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/>
                      <path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/>
                      <line x1="1" y1="1" x2="23" y2="23"/>
                    </svg>
                  )}
                </button>
                <button
                  className={`new-release-wishlist-btn ${getButtonState(release)}`}
                  onClick={(e) => handleAddToWishlist(e, release)}
                  disabled={isInLibrary(release) || addingToWishlist.has(release.id)}
                  title={
                    release.is_owned ? 'Already in library' :
                    (release.is_wishlisted || wishlisted.has(release.id)) ? 'In wishlist' :
                    'Add to wishlist'
                  }
                >
                  {addingToWishlist.has(release.id) ? (
                    <div className="btn-spinner" />
                  ) : release.is_owned ? (
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                      <polyline points="20,6 9,17 4,12"/>
                    </svg>
                  ) : (
                    <svg viewBox="0 0 24 24" fill={(release.is_wishlisted || wishlisted.has(release.id)) ? 'currentColor' : 'none'} stroke="currentColor" strokeWidth="2">
                      <path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/>
                    </svg>
                  )}
                </button>
              </div>
            ))}
            </div>
        )}
      </div>
    </>
  );
}
