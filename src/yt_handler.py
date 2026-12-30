import yt_dlp
import asyncio
import os
import shutil
import tempfile
from os import getenv
from dotenv import load_dotenv
load_dotenv()

COOKIES_FILE = getenv("COOKIES_FILE")
COOKIE_BROWSER = getenv("COOKIE_BROWSER") or getenv("COOKIES_BROWSER")
DENO_PATH = getenv("YTDLP_DENO_PATH") or shutil.which("deno")
if not DENO_PATH:
    deno_in_home = os.path.expanduser("~/.deno/bin/deno")
    if os.path.isfile(deno_in_home) and os.access(deno_in_home, os.X_OK):
        DENO_PATH = deno_in_home
USE_COOKIES = getenv("YTDLP_USE_COOKIES", "false").strip().lower() in {
    "1", "true", "yes"
}
YTError = yt_dlp.utils.DownloadError

if USE_COOKIES and not (
    (COOKIES_FILE and os.path.isfile(COOKIES_FILE)) or COOKIE_BROWSER
):
    raise ValueError(
        "YTDLP_USE_COOKIES está activado, pero falta COOKIES_FILE o COOKIE_BROWSER."
    )

async def descargar_ytdlp_async(query, ydl_opts):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: _descargar(query, ydl_opts))


def _descargar(query, ydl_opts):
    directorio_temporal = tempfile.TemporaryDirectory(prefix="botcchi-audio-")
    opciones = {
        **ydl_opts,
        "outtmpl": os.path.join(directorio_temporal.name, "%(id)s.%(ext)s"),
    }
    descarga_completa = False

    try:
        with yt_dlp.YoutubeDL(opciones) as ydl:
            info = ydl.extract_info(query, download=True)
            if info is None:
                raise YTError("yt-dlp no devolvió información para la búsqueda.")

            if info.get("entries") is not None:
                info = next((entry for entry in info["entries"] if entry), None)
            if info is None:
                raise YTError("No se encontraron canciones para descargar.")

            descargas = info.get("requested_downloads") or []
            ruta_archivo = next(
                (item.get("filepath") for item in descargas if item.get("filepath")),
                None,
            )
            if ruta_archivo is None:
                ruta_archivo = ydl.prepare_filename(info)

        if not os.path.isfile(ruta_archivo):
            archivos = [
                entrada.path
                for entrada in os.scandir(directorio_temporal.name)
                if entrada.is_file() and not entrada.name.endswith(".part")
            ]
            if len(archivos) != 1:
                raise YTError("No se pudo localizar el archivo de audio descargado.")
            ruta_archivo = archivos[0]

        descarga_completa = True
        return info, ruta_archivo, directorio_temporal
    finally:
        if not descarga_completa:
            directorio_temporal.cleanup()


def ytdlp_opts(noplaylist: bool = True):
    opts = {
        "format": "bestaudio/best",
        "noplaylist": noplaylist,
        "youtube_include_dash_manifest": False,
        "youtubeinclude_hls_manifest": False,
    }

    if DENO_PATH:
        opts["js_runtimes"] = {"deno": {"path": DENO_PATH}}

    if USE_COOKIES:
        if COOKIES_FILE and os.path.isfile(COOKIES_FILE):
            opts["cookiefile"] = COOKIES_FILE
        elif COOKIE_BROWSER:
            opts["cookiesfrombrowser"] = COOKIE_BROWSER

    return opts