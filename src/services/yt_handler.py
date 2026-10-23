import asyncio
import logging
import os
import random
import shutil
import tempfile
import time
from collections import OrderedDict
from math import ceil

import yt_dlp

from src.config import (
    COOKIES_FILE,
    COOKIES_BROWSER,
    YT_MIN_REQUEST_INTERVAL,
    YT_RATE_LIMIT_COOLDOWN,
)

logger = logging.getLogger("YTDL")


def _cookie_options() -> dict:
    if COOKIES_FILE:
        return {'cookiefile': COOKIES_FILE}
    if COOKIES_BROWSER:
        return {'cookiesfrombrowser': (COOKIES_BROWSER,)}
    return {}


class YTRateLimitError(RuntimeError):
    """YouTube limitó la sesión: no se deben hacer más requests hasta que pase el cooldown."""

    def __init__(self, retry_in: float):
        self.retry_in = max(0.0, retry_in)
        minutes = max(1, ceil(self.retry_in / 60))
        super().__init__(
            "YouTube limitó temporalmente las solicitudes del bot (rate limit). "
            f"Se pausan las consultas durante ~{minutes} min para no alargar el bloqueo."
        )


class YTDLSource:
    # Mínimo de segundos entre requests a YouTube (serializados con un lock global).
    MIN_REQUEST_INTERVAL = YT_MIN_REQUEST_INTERVAL
    # Tiempo sin consultar YouTube tras detectar un rate limit.
    RATE_LIMIT_COOLDOWN = YT_RATE_LIMIT_COOLDOWN
    # Caché de metadatos (evita repetir búsquedas de lo mismo).
    CACHE_TTL = 6 * 60 * 60
    CACHE_MAX_ENTRIES = 500

    TEMP_DIR_PREFIX = "botcchi-audio-"
    UNAVAILABLE_TITLES = {'[private video]', '[deleted video]'}

    BASE_OPTIONS = {
        'restrictfilenames': True,
        'noplaylist': True,
        'nocheckcertificate': True,
        'quiet': True,
        'no_warnings': True,
        'default_search': 'ytsearch',
        'source_address': '0.0.0.0',
        'socket_timeout': 20,
        # Cada reintento interno de yt-dlp es otro request: con rate limit solo empeora.
        'extractor_retries': 1,
        'sleep_interval_requests': 1,
    }

    # Instancia usada solo para metadatos. extract_flat hace que una búsqueda
    # cueste UN request (título, duración, canal) en vez de uno por resultado.
    YTDL_OPTIONS = {
        **BASE_OPTIONS,
        'format': 'bestaudio/best',
        'extract_flat': 'in_playlist',
        'ignoreerrors': False,
        **_cookie_options(),
    }

    AGE_RESTRICTED_PATTERNS = (
        'sign in to confirm your age',
        'confirm your age',
        'this video may be inappropriate for some users',
    )

    RATE_LIMIT_PATTERNS = (
        'rate-limited',
        'rate limited',
        'rate limit',
        'too many requests',
        'http error 429',
    )

    ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)

    _cache: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
    _lock = None
    _lock_loop = None
    _last_request_at = 0.0
    _cooldown_until = 0.0

    # ------------------------------------------------------------------ estado

    @classmethod
    def reset_state(cls):
        """Limpia caché, cooldown y temporizadores (útil para tests)."""
        cls._cache.clear()
        cls._lock = None
        cls._lock_loop = None
        cls._last_request_at = 0.0
        cls._cooldown_until = 0.0

    @classmethod
    def cooldown_remaining(cls) -> float:
        return max(0.0, cls._cooldown_until - time.monotonic())

    @classmethod
    def _check_cooldown(cls):
        remaining = cls.cooldown_remaining()
        if remaining > 0:
            raise YTRateLimitError(remaining)

    @classmethod
    def _start_cooldown(cls) -> float:
        cls._cooldown_until = time.monotonic() + cls.RATE_LIMIT_COOLDOWN
        logger.warning(
            "Rate limit de YouTube detectado: se pausan las consultas %d s.", int(cls.RATE_LIMIT_COOLDOWN)
        )
        return cls.RATE_LIMIT_COOLDOWN

    @classmethod
    def _get_lock(cls) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if cls._lock is None or cls._lock_loop is not loop:
            cls._lock = asyncio.Lock()
            cls._lock_loop = loop
        return cls._lock

    @classmethod
    def _is_age_restricted_error(cls, error: Exception) -> bool:
        message = str(error).lower()
        return any(pattern in message for pattern in cls.AGE_RESTRICTED_PATTERNS)

    @classmethod
    def _is_rate_limit_error(cls, error: Exception) -> bool:
        message = str(error).lower()
        return any(pattern in message for pattern in cls.RATE_LIMIT_PATTERNS)

    @classmethod
    async def _run_throttled(cls, func):
        """Ejecuta una llamada bloqueante de yt-dlp respetando cooldown y espaciado global.

        - Si hay cooldown activo, falla al instante sin tocar la red.
        - Serializa las llamadas y deja MIN_REQUEST_INTERVAL entre una y otra.
        - Si YouTube responde con rate limit, activa el cooldown y lanza YTRateLimitError.
        """
        cls._check_cooldown()
        async with cls._get_lock():
            cls._check_cooldown()

            wait = cls.MIN_REQUEST_INTERVAL - (time.monotonic() - cls._last_request_at)
            if wait > 0:
                await asyncio.sleep(wait + random.uniform(0, 0.5))

            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(None, func)
            except Exception as exc:
                if cls._is_rate_limit_error(exc):
                    raise YTRateLimitError(cls._start_cooldown()) from exc
                raise
            finally:
                cls._last_request_at = time.monotonic()


    @classmethod
    def _cache_get(cls, query: str):
        key = query.strip().lower()
        entry = cls._cache.get(key)
        if entry is None:
            return None
        stored_at, info = entry
        if time.monotonic() - stored_at > cls.CACHE_TTL:
            cls._cache.pop(key, None)
            return None
        cls._cache.move_to_end(key)
        return dict(info)

    @classmethod
    def _cache_set(cls, query: str, info: dict):
        keys = {query.strip().lower()}
        if info.get('webpage_url'):
            keys.add(info['webpage_url'].lower())
        for key in keys:
            cls._cache[key] = (time.monotonic(), dict(info))
            cls._cache.move_to_end(key)
        while len(cls._cache) > cls.CACHE_MAX_ENTRIES:
            cls._cache.popitem(last=False)


    @staticmethod
    def _build_search_query(query: str, add_topic: bool = False) -> str:
        prepared = query.strip()
        if not prepared:
            return prepared

        lowered = prepared.lower()
        if lowered.startswith(("http://", "https://", "ytsearch:", "ytsearch1:", "ytsearchdate:")):
            return prepared

        prepared = prepared.replace(":", " ")
        prepared = " ".join(prepared.split())
        lowered = prepared.lower()
        if add_topic and not lowered.endswith(' topic'):
            prepared = f"{prepared} topic"

        return prepared

    @classmethod
    def _topic_variant(cls, query: str | None) -> str | None:
        """Búsqueda alternativa "<texto> topic" (solo para texto, nunca para URLs)."""
        if not query:
            return None
        if query.strip().lower().startswith(("http://", "https://", "ytsearch")):
            return None
        return cls._build_search_query(query, add_topic=True) or None

    @classmethod
    def _normalize(cls, data: dict) -> dict:
        """Convierte un resultado de yt-dlp (completo o flat) en el dict que usa el bot."""
        if not data:
            raise yt_dlp.utils.DownloadError("La búsqueda de YouTube no devolvió resultados.")

        if 'entries' in data:
            entries = [entry for entry in (data.get('entries') or []) if entry]
            if not entries:
                raise yt_dlp.utils.DownloadError("La búsqueda de YouTube devolvió una entrada vacía.")
            data = entries[0]

        webpage_url = data.get('webpage_url') or ''
        if not webpage_url:
            raw_url = data.get('url') or ''
            if data.get('_type') == 'url' and raw_url.startswith('http'):
                webpage_url = raw_url
            elif data.get('id'):
                webpage_url = f"https://www.youtube.com/watch?v={data['id']}"

        thumbnail = data.get('thumbnail') or ''
        if not thumbnail and data.get('thumbnails'):
            thumbnail = (data['thumbnails'][-1] or {}).get('url', '')

        seconds = int(data.get('duration') or 0)
        mins, secs = divmod(seconds, 60)

        return {
            'url': data.get('url', ''),
            'webpage_url': webpage_url,
            'title': data.get('title') or 'Desconocido',
            'thumbnail': thumbnail,
            'duration_str': f"{mins}:{secs:02d}",
            'uploader': data.get('uploader') or data.get('channel') or 'Canal Desconocido',
            'http_headers': data.get('http_headers', {}),
        }


    @classmethod
    async def extract_info(cls, query: str, status_callback=None):
        """Metadatos de una canción (título, duración, canal...) con UN request y caché.

        No descarga nada. Para texto de búsqueda usa extract_flat (un solo request).
        Reintenta con "<texto> topic" únicamente si hay restricción de edad.
        """
        cached = cls._cache_get(query)
        if cached is not None:
            return cached

        first = cls._build_search_query(query)
        if not first:
            raise RuntimeError("La búsqueda está vacía.")

        attempts = [first]
        alt = cls._topic_variant(query)
        if alt and alt != first:
            attempts.append(alt)

        last_error = None
        tried = 0

        for index, attempt in enumerate(attempts, start=1):
            tried = index
            try:
                if status_callback and index > 1:
                    await status_callback(
                        f"⚠️ **Restricción de edad detectada.**\n"
                        f"Reintentando ({index}/{len(attempts)}) con búsqueda alternativa: `{attempt}`..."
                    )

                data = await cls._run_throttled(
                    lambda current_query=attempt: cls.ytdl.extract_info(current_query, download=False)
                )
                info = cls._normalize(data)
                cls._cache_set(query, info)
                return info
            except YTRateLimitError:
                raise
            except Exception as exc:
                last_error = exc
                if cls._is_age_restricted_error(exc) and index < len(attempts):
                    continue
                break

        raise RuntimeError(
            f"No se pudo obtener la canción tras ({tried}/{len(attempts)}) intentos.\n"
            f"**Detalle:** `{last_error}`"
        ) from last_error


    @classmethod
    def _download_sync(cls, target: str):
        temp_dir = tempfile.mkdtemp(prefix=cls.TEMP_DIR_PREFIX)
        options = {
            **cls.BASE_OPTIONS,
            'format': 'bestaudio/best',
            'outtmpl': os.path.join(temp_dir, '%(id)s.%(ext)s'),
            **_cookie_options(),
        }

        try:
            with yt_dlp.YoutubeDL(options) as ytdl:
                data = ytdl.extract_info(target, download=True)

                if data and 'entries' in data:
                    entries = [entry for entry in (data.get('entries') or []) if entry]
                    data = entries[0] if entries else None

                if not data:
                    raise RuntimeError("No se pudo descargar el audio.")

                downloads = data.get('requested_downloads') or []
                filepath = downloads[0].get('filepath') if downloads else None
                return data, filepath or ytdl.prepare_filename(data)
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @classmethod
    async def fetch_audio(cls, source: str, fallback_query: str | None = None):
        """Resuelve Y descarga el audio en una sola llamada a yt-dlp.

        Devuelve (info_normalizada, ruta_del_archivo). `source` puede ser una URL o un texto
        de búsqueda. `fallback_query` es el texto original, usado para el reintento
        "<texto> topic" si la URL resulta tener restricción de edad.
        """
        first = cls._build_search_query(source)
        attempts = [first]
        alt = cls._topic_variant(fallback_query or source)
        if alt and alt != first:
            attempts.append(alt)

        last_error = None
        for index, target in enumerate(attempts, start=1):
            try:
                data, path = await cls._run_throttled(lambda t=target: cls._download_sync(t))
                return cls._normalize(data), path
            except YTRateLimitError:
                raise
            except Exception as exc:
                last_error = exc
                if cls._is_age_restricted_error(exc) and index < len(attempts):
                    continue
                break

        raise RuntimeError(f"No se pudo descargar el audio.\n**Detalle:** `{last_error}`") from last_error

    @classmethod
    def cleanup_file(cls, path: str | None):
        """Borra el archivo descargado y su carpeta temporal."""
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass

        directory = os.path.dirname(path)
        if os.path.basename(directory).startswith(cls.TEMP_DIR_PREFIX):
            shutil.rmtree(directory, ignore_errors=True)

    # ------------------------------------------------------------------ playlists

    @classmethod
    async def extract_playlist(cls, url: str) -> list[dict]:
        """Lee una playlist/Mix de YouTube con UN request.

        Devuelve [{'source': url_del_video, 'info': metadatos}] usando los datos flat de la
        propia playlist, así no hace falta consultar cada video al encolar.
        """
        opts = {
            **cls.BASE_OPTIONS,
            'noplaylist': False,
            'extract_flat': 'in_playlist',
            'skip_download': True,
            # Los errores de extracción de la playlist deben propagarse (para detectar rate limit);
            # solo se ignoran los fallos individuales de descarga.
            'ignoreerrors': 'only_download',
            **_cookie_options(),
        }

        def _get_playlist():
            with yt_dlp.YoutubeDL(opts) as ytdl:
                return ytdl.extract_info(url, download=False)

        try:
            data = await cls._run_throttled(_get_playlist)
        except YTRateLimitError:
            raise
        except Exception as exc:
            raise RuntimeError(f"Error al leer la playlist de YouTube: {exc}") from exc

        if not data:
            raise RuntimeError("La playlist de YouTube no devolvió resultados.")

        if data.get('entries') is None:
            info = cls._normalize(data)
            return [{'source': info['webpage_url'] or url, 'info': info}]

        results = []
        for entry in data['entries']:
            if not entry:
                continue
            try:
                info = cls._normalize(entry)
            except Exception:
                continue

            if info['title'].strip().lower() in cls.UNAVAILABLE_TITLES or not info['webpage_url']:
                continue

            results.append({'source': info['webpage_url'], 'info': info})

        if not results:
            raise RuntimeError("No se encontraron canciones válidas en la playlist.")

        return results
