"""Client for Star Cineplex's live catalog and showtime inventory APIs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

STAR_CINEPLEX_ORG_ID = "0ab00001-0000-0000-0000-000000000001"
API_BASE = "https://api.kichole.com"
SITE_BASE = "https://starcineplex.com"
DHAKA_TZ = timezone(timedelta(hours=6))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": SITE_BASE,
    "Referer": f"{SITE_BASE}/",
}


class StarCineplexError(RuntimeError):
    """Raised when the Star Cineplex API cannot be queried."""


@dataclass(frozen=True)
class ShowInfo:
    """Normalized active showtime record."""

    show_id: str
    movie_id: str
    venue_id: str
    venue_name: str
    venue_slug: str
    date: str
    time: str
    format: str
    language: str
    status: str
    available_seats: int
    total_seats: int
    online_seats: int
    sales_channel: str
    min_price_bdt: int | None
    max_price_bdt: int | None
    seat_url: str


@dataclass(frozen=True)
class AvailabilityResult:
    """Result of checking ticket sales for a target movie."""

    movie_id: str
    slug: str
    title: str
    movie_url: str
    release_date: str | None
    local_release_date: str | None
    bd_release_mode: str | None
    release_classification: str | None
    is_now_showing: bool
    is_listed_on_sale: bool
    active_shows: list[ShowInfo] = field(default_factory=list)
    total_raw_shows: int = 0
    checked_at_utc: str = ""
    date_filters: list[str] = field(default_factory=list)
    branch_filters: list[str] = field(default_factory=list)

    @property
    def tickets_on_sale(self) -> bool:
        """Return True if matching shows are selling, or (when unfiltered) the film is marked on sale."""
        if self.date_filters or self.branch_filters:
            return len(self.active_shows) > 0
        return len(self.active_shows) > 0 or self.is_listed_on_sale


def _dhaka_today() -> date:
    return datetime.now(DHAKA_TZ).date()


def _extract_localized(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("en") or value.get("bn") or "")
    if value is None:
        return ""
    return str(value)


def _paisa_to_bdt(paisa: Any) -> int | None:
    if isinstance(paisa, (int, float)) and paisa > 0:
        return round(paisa / 100)
    return None


def fetch_json(url: str, timeout: int = 15) -> Any:
    """Fetch and parse a JSON payload from Star Cineplex's API."""
    req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise StarCineplexError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise StarCineplexError(f"Failed fetching {url}: {exc}") from exc


def resolve_movie(movie_query: str, org_id: str = STAR_CINEPLEX_ORG_ID) -> dict[str, Any]:
    """Resolve a movie by slug or title substring from the catalog API."""
    slug_candidate = movie_query.strip().lower().replace(" ", "-")
    direct = fetch_json(f"{API_BASE}/catalog/api/movies/{urllib.parse.quote(slug_candidate)}")
    if isinstance(direct, dict) and direct.get("id"):
        return direct

    all_movies = fetch_json(
        f"{API_BASE}/catalog/api/movies?orgId={urllib.parse.quote(org_id)}"
    )
    if not isinstance(all_movies, list):
        raise StarCineplexError("Unexpected response from catalog movies endpoint.")

    needle = movie_query.strip().lower()
    for movie in all_movies:
        slug = str(movie.get("slug") or "").lower()
        title_en = _extract_localized(movie.get("title")).lower()
        title_bn = str(movie.get("title", {}).get("bn") or "").lower() if isinstance(movie.get("title"), dict) else ""
        if needle == slug or needle == title_en or needle in title_en or needle in slug or (title_bn and needle in title_bn):
            return movie

    raise StarCineplexError(f"Movie matching '{movie_query}' was not found in Star Cineplex catalog.")


def fetch_venues(org_id: str = STAR_CINEPLEX_ORG_ID) -> dict[str, dict[str, str]]:
    """Fetch Star Cineplex branches keyed by venueId."""
    data = fetch_json(f"{API_BASE}/catalog/api/venues?orgId={urllib.parse.quote(org_id)}")
    venues: dict[str, dict[str, str]] = {}
    if isinstance(data, list):
        for item in data:
            vid = str(item.get("id") or "")
            if vid:
                venues[vid] = {
                    "name": _extract_localized(item.get("name")) or vid,
                    "slug": str(item.get("slug") or ""),
                }
    return venues


def is_show_sellable(
    show: dict[str, Any],
    today: date | None = None,
    branch_filters: list[str] | None = None,
    venue_info: dict[str, str] | None = None,
    date_filters: list[str] | None = None,
) -> bool:
    """Return True only when a show is actively selling online for today or future dates."""
    if str(show.get("status") or "").strip().lower() != "selling":
        return False

    show_date_str = str(show.get("date") or "").strip()
    try:
        show_date = date.fromisoformat(show_date_str)
    except ValueError:
        return False

    ref_today = today or _dhaka_today()
    if show_date < ref_today:
        return False

    if date_filters:
        allowed_dates = {d.strip() for d in date_filters if d.strip()}
        if show_date_str not in allowed_dates:
            return False

    available = int(show.get("availableSeats") or 0)
    if available <= 0:
        return False

    channel = str(show.get("effectiveSalesChannel") or show.get("salesChannel") or "Both").strip().lower()
    online_seats = int(show.get("onlineSeats") or 0)
    if channel == "counteronly" or (channel not in ("online", "both") and online_seats <= 0):
        return False

    if branch_filters:
        v_name = (venue_info or {}).get("name", "").lower()
        v_slug = (venue_info or {}).get("slug", "").lower()
        vid = str(show.get("venueId") or "").lower()
        if not any(f.lower() in v_name or f.lower() in v_slug or f.lower() == vid for f in branch_filters):
            return False

    return True


def check_ticket_availability(
    movie_query: str = "avengers-doomsday",
    branch_filters: list[str] | None = None,
    org_id: str = STAR_CINEPLEX_ORG_ID,
    today: date | None = None,
    venues_cache: dict[str, dict[str, str]] | None = None,
    date_filters: list[str] | None = None,
) -> AvailabilityResult:
    """Check whether tickets are currently on sale for the target movie."""
    movie = resolve_movie(movie_query, org_id=org_id)
    movie_id = str(movie["id"])
    slug = str(movie.get("slug") or "")
    title = _extract_localized(movie.get("title")) or movie_query

    venues = venues_cache if venues_cache is not None else fetch_venues(org_id=org_id)

    on_sale_list = fetch_json(
        f"{API_BASE}/catalog/api/movies?listing=on-sale&orgId={urllib.parse.quote(org_id)}"
    )
    in_on_sale_listing = isinstance(on_sale_list, list) and any(
        str(m.get("id") or "") == movie_id or str(m.get("slug") or "") == slug
        for m in on_sale_list
    )

    shows_url = (
        f"{API_BASE}/inventory/api/shows?"
        f"{urllib.parse.urlencode({'orgId': org_id, 'movieId': movie_id})}"
    )
    raw_shows = fetch_json(shows_url)
    shows_list = raw_shows if isinstance(raw_shows, list) else []

    active_shows: list[ShowInfo] = []
    for s in shows_list:
        vid = str(s.get("venueId") or "")
        v_info = venues.get(vid, {"name": vid, "slug": ""})
        if not is_show_sellable(
            s,
            today=today,
            branch_filters=branch_filters,
            venue_info=v_info,
            date_filters=date_filters,
        ):
            continue
        price_range = s.get("priceRange") or {}
        sid = str(s.get("id") or "")
        active_shows.append(
            ShowInfo(
                show_id=sid,
                movie_id=movie_id,
                venue_id=vid,
                venue_name=v_info["name"],
                venue_slug=v_info["slug"],
                date=str(s.get("date") or ""),
                time=str(s.get("time") or ""),
                format=str(s.get("format") or ""),
                language=str(s.get("language") or ""),
                status=str(s.get("status") or ""),
                available_seats=int(s.get("availableSeats") or 0),
                total_seats=int(s.get("totalSeats") or 0),
                online_seats=int(s.get("onlineSeats") or 0),
                sales_channel=str(s.get("effectiveSalesChannel") or s.get("salesChannel") or ""),
                min_price_bdt=_paisa_to_bdt(price_range.get("minPaisa")),
                max_price_bdt=_paisa_to_bdt(price_range.get("maxPaisa")),
                seat_url=f"{SITE_BASE}/shows/{sid}/seats" if sid else f"{SITE_BASE}/movies/{slug}",
            )
        )

    active_shows.sort(key=lambda item: (item.date, item.time, item.venue_name))

    is_now_showing = bool(movie.get("isNowShowing"))
    is_listed_on_sale = is_now_showing or in_on_sale_listing

    return AvailabilityResult(
        movie_id=movie_id,
        slug=slug,
        title=title,
        movie_url=f"{SITE_BASE}/movies/{slug}" if slug else f"{SITE_BASE}/showtimes",
        release_date=movie.get("releaseDate"),
        local_release_date=movie.get("localReleaseDate"),
        bd_release_mode=movie.get("bdReleaseMode"),
        release_classification=movie.get("releaseClassification"),
        is_now_showing=is_now_showing,
        is_listed_on_sale=is_listed_on_sale,
        active_shows=active_shows,
        total_raw_shows=len(shows_list),
        checked_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        date_filters=list(date_filters or []),
        branch_filters=list(branch_filters or []),
    )
