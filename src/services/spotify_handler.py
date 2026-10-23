import re
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from src.config import SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET


class SpotifyHandler:
    def __init__(self):
        self.sp = None
        if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
            auth_manager = SpotifyClientCredentials(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET
            )
            self.sp = spotipy.Spotify(auth_manager=auth_manager)

    def is_spotify_url(self, url: str) -> bool:
        return "open.spotify.com" in url

    def extract_spotify_id(self, url: str) -> tuple[str | None, str | None]:
        """Extrae el tipo (track, playlist, album) y el ID limpio eliminando parámetros de URL."""
        match = re.search(r'open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|playlist|album)/([a-zA-Z0-9]+)', url)
        if match:
            return match.group(1), match.group(2)
        return None, None

    @staticmethod
    def _format_duration(duration_ms) -> str:
        seconds = int((duration_ms or 0) // 1000)
        mins, secs = divmod(seconds, 60)
        return f"{mins}:{secs:02d}"

    def _build_entry(self, track: dict, fallback_cover: str = "") -> dict | None:
        """Convierte un track de Spotify en {'source': búsqueda para YouTube, 'info': metadatos}.

        Los metadatos (título, artista, duración, portada) vienen de Spotify, así que encolar
        no necesita ninguna consulta a YouTube: la búsqueda real se hace al reproducir.
        """
        name = track.get('name')
        if not name:
            return None

        artists = ", ".join([artist['name'] for artist in track.get('artists', []) if 'name' in artist])
        images = (track.get('album') or {}).get('images') or []
        cover = images[0]['url'] if images else fallback_cover

        return {
            'source': f"{name} {artists} topic",
            'info': {
                'url': '',
                'webpage_url': '',
                'title': name,
                'thumbnail': cover,
                'duration_str': self._format_duration(track.get('duration_ms')),
                'uploader': artists or 'Desconocido',
                'http_headers': {},
            },
        }

    def get_track_entries(self, url: str) -> list[dict]:
        """Obtiene las canciones de un track/playlist/álbum de Spotify con sus metadatos."""
        if not self.sp:
            print("[SpotifyHandler] Error: SPOTIFY_CLIENT_ID o SPOTIFY_CLIENT_SECRET no configurados.")
            return []

        item_type, item_id = self.extract_spotify_id(url)
        if not item_type or not item_id:
            print(f"[SpotifyHandler] No se pudo obtener el ID válido desde la URL: {url}")
            return []

        entries = []
        try:
            if item_type == "track":
                track = self.sp.track(item_id)
                entry = self._build_entry(track) if track else None
                if entry:
                    entries.append(entry)

            elif item_type == "playlist":
                results = self.sp.playlist_items(item_id)
                while results:
                    for item in results.get('items', []):
                        if not item:
                            continue
                        track = item.get('track')
                        if track and track.get('name') and track.get('type') == 'track':
                            entry = self._build_entry(track)
                            if entry:
                                entries.append(entry)
                    results = self.sp.next(results) if results.get('next') else None

            elif item_type == "album":
                album_cover = ""
                try:
                    images = self.sp.album(item_id).get('images') or []
                    album_cover = images[0]['url'] if images else ""
                except Exception:
                    pass

                results = self.sp.album_tracks(item_id)
                while results:
                    for item in results.get('items', []):
                        if item and item.get('name'):
                            entry = self._build_entry(item, fallback_cover=album_cover)
                            if entry:
                                entries.append(entry)
                    results = self.sp.next(results) if results.get('next') else None

        except spotipy.SpotifyException as exc:
            print(f"[SpotifyHandler] Error consultando Spotify API ({item_type} ID: {item_id}): {exc}")
            if exc.http_status in (403, 404):
                raise RuntimeError(
                    "Spotify no permite leer este contenido desde la API (error "
                    f"{exc.http_status}). Pasa con playlists generadas por Spotify (Daily Mix, "
                    "Descubrimiento semanal, Radar de novedades, etc.) y con playlists privadas. "
                    "Copia las canciones a una playlist pública tuya y usa ese enlace."
                ) from exc
        except Exception as exc:
            print(f"[SpotifyHandler] Error consultando Spotify API ({item_type} ID: {item_id}): {exc}")

        return entries

    def get_tracks(self, url: str) -> list[str]:
        """Obtiene la lista de términos de búsqueda ("Título Artista topic") para YouTube."""
        return [entry['source'] for entry in self.get_track_entries(url)]