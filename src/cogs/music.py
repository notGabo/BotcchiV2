import discord
from discord.ext import commands
from math import ceil
from src.config import BOT_PREFIX, BOT_SERVIDORES_MANTENER_CONECTADO
from src.services.yt_handler import YTDLSource, YTRateLimitError
from src.services.spotify_handler import SpotifyHandler
from src.services.lyrics_handler import LyricsHandler
from src.utils.embed_builder import EmbedBuilder
import asyncio

# Tras este número de canciones seguidas que fallan, se detiene la reproducción automática
# (cada fallo es un request más a YouTube; seguir avanzando por la cola solo empeora un bloqueo).
MAX_CONSECUTIVE_FAILURES = 3


class MusicState:
    def __init__(self):
        self.queue = []
        self.current = None
        self.lock = asyncio.Lock()
        self.consecutive_failures = 0


FFMPEG_OPTIONS = {
    'options': '-vn'
}


class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.states = {}
        self.spotify = SpotifyHandler()

    def should_keep_connected(self, guild_id):
        if not BOT_SERVIDORES_MANTENER_CONECTADO:
            return True
        return guild_id in BOT_SERVIDORES_MANTENER_CONECTADO

    def is_youtube_playlist_url(self, url):
        # Solo URLs: una búsqueda como "playlist de rock" no debe tratarse como playlist.
        if not url.startswith(("http://", "https://")):
            return False
        return "list=" in url or "/playlist" in url

    async def resolve_inputs(self, source):
        """Devuelve [{'source', 'info'}] sin consultar YouTube canción por canción."""
        if self.spotify.is_spotify_url(source):
            return await asyncio.to_thread(self.spotify.get_track_entries, source)
        if self.is_youtube_playlist_url(source):
            return await YTDLSource.extract_playlist(source)

        info = await YTDLSource.extract_info(source)
        return [{'source': source, 'info': info}]

    def build_item(self, ctx, info, source):
        return {'info': info, 'requester': ctx.author.name, 'source': source, 'retry_count': 0}

    async def enqueue_resolved_tracks(self, ctx, entries):
        if not entries:
            raise RuntimeError("No se encontraron canciones válidas en la fuente proporcionada.")

        state = self.get_state(ctx.guild.id)
        had_queue_items = bool(state.current or state.queue)
        total = len(entries)

        for entry in entries:
            state.queue.append(self.build_item(ctx, entry['info'], entry['source']))

        if had_queue_items or total > 1:
            suffix = "canción" if total == 1 else "canciones"
            await ctx.send(
                embed=EmbedBuilder.info(
                    "Cola actualizada",
                    f"Se añadieron exitosamente **{total}** {suffix} a la cola."
                )
            )

        if not ctx.voice_client.is_playing() and not state.current:
            await self.play_next(ctx)

    def get_state(self, guild_id):
        if guild_id not in self.states:
            self.states[guild_id] = MusicState()
        return self.states[guild_id]

    def schedule_next(self, ctx):
        asyncio.run_coroutine_threadsafe(self.play_next(ctx, announce=False), self.bot.loop)

    def build_queue_embed(self, state, page: int = 1, per_page: int = 8):
        queue_list = state.queue
        total_pages = max(1, ceil(len(queue_list) / per_page))
        page = max(1, min(page, total_pages))

        embed = discord.Embed(
            title="Lista de canciones en la cola",
            color=discord.Color.green()
        )

        current = state.current
        if current and current.get('info', {}).get('thumbnail'):
            embed.set_thumbnail(url=current['info']['thumbnail'])

        current_title = current['info']['title'] if current else "None"
        lines = [f"Reproduciendo ahora: **{current_title}**\n"]

        start_index = (page - 1) * per_page
        page_items = queue_list[start_index:start_index + per_page]

        if not page_items:
            lines.append("*No hay más canciones en la cola.*")
        else:
            for absolute_index, item in enumerate(page_items, start=start_index + 1):
                info = item.get('info', {})
                requester = item.get('requester', 'Desconocido')
                title = info.get('title', 'Sin título')
                uploader = info.get('uploader', 'Desconocido')
                duration = info.get('duration_str', '0:00')

                lines.append(
                    f"`{absolute_index}`. **{title}**\n"
                    f"Artista: {uploader} | Duración: {duration} | Solicitado por: {requester}"
                )

        embed.description = "\n\n".join(lines)
        if total_pages > 1:
            embed.set_footer(text=f"Página {page}/{total_pages} | Reacciona con ◀️ ▶️ y ⏹️")
        return embed, total_pages

    async def paginate_queue(self, ctx):
        state = self.get_state(ctx.guild.id)
        embed, total_pages = self.build_queue_embed(state, page=1)
        message = await ctx.send(embed=embed)

        if total_pages <= 1:
            return

        controls = {"◀️": -1, "▶️": 1, "⏹️": 0}
        for emoji in controls:
            try:
                await message.add_reaction(emoji)
            except Exception:
                pass

        current_page = 1

        def check(reaction, user):
            return (
                user == ctx.author
                and reaction.message.id == message.id
                and str(reaction.emoji) in controls
            )

        while True:
            try:
                reaction, user = await self.bot.wait_for("reaction_add", timeout=60, check=check)
            except asyncio.TimeoutError:
                try:
                    await message.clear_reactions()
                except Exception:
                    pass
                break

            emoji = str(reaction.emoji)
            if emoji == "⏹️":
                try:
                    await message.clear_reactions()
                except Exception:
                    pass
                break

            if emoji == "◀️" and current_page > 1:
                current_page -= 1
            elif emoji == "▶️" and current_page < total_pages:
                current_page += 1
            else:
                continue

            embed, _ = self.build_queue_embed(state, page=current_page)
            await message.edit(embed=embed)

            try:
                await message.remove_reaction(reaction.emoji, user)
            except Exception:
                pass

    async def play_next(self, ctx, announce: bool = True):
        state = self.get_state(ctx.guild.id)

        # El lock evita que dos llamadas simultáneas descarguen/reproduzcan a la vez.
        async with state.lock:
            # 1. Validar que el bot siga efectivamente conectado al canal de voz
            if not ctx.voice_client or not ctx.voice_client.is_connected():
                state.current = None
                return

            # 2. Evitar dobles reproducciones simultáneas por condiciones de carrera
            if ctx.voice_client.is_playing():
                return

            if state.queue:
                state.current = state.queue.pop(0)
                await self.play_current_item(ctx, state.current, announce=announce)
            else:
                state.current = None
                if ctx.voice_client and ctx.voice_client.is_connected() and not self.should_keep_connected(ctx.guild.id):
                    await ctx.voice_client.disconnect()

    async def handle_playback_failure(self, ctx, item, exc):
        """Informa el fallo de una canción y salta a la siguiente, con un tope de fallos seguidos."""
        state = self.get_state(ctx.guild.id)
        state.consecutive_failures += 1

        raw_error = str(exc.__cause__ or exc)
        print(f"[Music] No se pudo crear la fuente de audio: {raw_error}")

        failed_title = item['info'].get('title', 'Desconocido')
        if "403" in raw_error or "Forbidden" in raw_error:
            description = (
                f"No se pudo reproducir **{failed_title}**.\n\n"
                f"Detalle técnico: el servicio remoto devolvió **HTTP 403 Forbidden** al intentar obtener el audio."
            )
        else:
            detail = raw_error.replace("`", "'")[:300]
            description = f"No se pudo reproducir **{failed_title}**.\n\n**Detalle:** `{detail}`"

        if state.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            state.current = None
            state.consecutive_failures = 0
            description += (
                f"\n\nFallaron {MAX_CONSECUTIVE_FAILURES} canciones seguidas, así que detuve la reproducción "
                f"automática para no saturar a YouTube. La cola se conservó: usa `{BOT_PREFIX}resume` para continuar."
            )
            await ctx.send(embed=EmbedBuilder.error(description))
            return

        await ctx.send(embed=EmbedBuilder.error(description))
        self.schedule_next(ctx)

    async def play_current_item(self, ctx, item, announce: bool = True):
        state = self.get_state(ctx.guild.id)

        source = item['info'].get('webpage_url') or item.get('source')
        if not source:
            print("[Music] No se encontró una fuente válida para reproducir.")
            self.schedule_next(ctx)
            return

        YTDLSource.cleanup_file(item.pop('file_path', None))

        # Un único request a YouTube por canción: resolver + descargar en una sola llamada.
        try:
            fresh_info, file_path = await YTDLSource.fetch_audio(source, fallback_query=item.get('source'))
        except YTRateLimitError as exc:
            # No se avanza por la cola: cada intento extra alarga el bloqueo.
            # La canción vuelve al frente para reintentarla con `resume`.
            state.queue.insert(0, item)
            state.current = None
            state.consecutive_failures = 0
            await ctx.send(
                embed=EmbedBuilder.error(
                    f"{exc}\n\nLa cola se conservó ({len(state.queue)} en espera). "
                    f"Cuando pase el bloqueo usa `{BOT_PREFIX}resume` para continuar."
                )
            )
            return
        except Exception as exc:
            await self.handle_playback_failure(ctx, item, exc)
            return

        item['file_path'] = file_path
        item['info'] = {**item['info'], **{key: value for key, value in fresh_info.items() if value}}

        # El bot pudo ser desconectado (--stop) mientras se descargaba el audio.
        if not ctx.voice_client or not ctx.voice_client.is_connected():
            YTDLSource.cleanup_file(item.pop('file_path', None))
            state.current = None
            return

        def after_playing(error):
            YTDLSource.cleanup_file(item.pop('file_path', None))

            if error:
                print(f"[Music] Error en reproducción de FFmpeg: {error}")

                retry_count = item.get('retry_count', 0)
                if retry_count < 1:
                    item['retry_count'] = retry_count + 1
                    asyncio.run_coroutine_threadsafe(
                        self.play_current_item(ctx, item, announce=False), self.bot.loop
                    )
                    return

            self.schedule_next(ctx)

        try:
            audio_source = discord.FFmpegPCMAudio(file_path, options=FFMPEG_OPTIONS['options'])
            ctx.voice_client.play(audio_source, after=after_playing)
        except Exception as exc:
            YTDLSource.cleanup_file(item.pop('file_path', None))
            await self.handle_playback_failure(ctx, item, exc)
            return

        state.consecutive_failures = 0

        if announce:
            info = item['info']
            embed = EmbedBuilder.now_playing(info, item['requester'])
            content_text = (f"Se está reproduciendo: {info.get('title', 'Desconocido')} - "
                            f"{info.get('uploader', 'Desconocido')} ({info.get('duration_str', '0:00')})")
            await ctx.send(content=content_text, embed=embed)

    @commands.command(name="play", aliases=["p"])
    async def play(self, ctx, *, query: str):
        if not ctx.author.voice:
            return await ctx.send(embed=EmbedBuilder.error("Debes estar en un canal de voz."))

        if not ctx.voice_client:
            await ctx.author.voice.channel.connect()

        query = query.strip()

        try:
            async with ctx.typing():
                if self.spotify.is_spotify_url(query) or self.is_youtube_playlist_url(query):
                    entries = await self.resolve_inputs(query)
                    await self.enqueue_resolved_tracks(ctx, entries)
                    return

                info = await YTDLSource.extract_info(query)
                state = self.get_state(ctx.guild.id)
                state.queue.append(self.build_item(ctx, info, query))

                if not ctx.voice_client.is_playing() and not state.current:
                    await self.play_next(ctx)
                else:
                    embed = EmbedBuilder.info(
                        "Añadido a la cola",
                        f"**{info['title']}** ({info['duration_str']})"
                    )
                    await ctx.send(embed=embed)

        except Exception as exc:
            await ctx.send(embed=EmbedBuilder.error(f"Error al reproducir la canción: {exc}"))

    @commands.command(name="playlist")
    async def playlist(self, ctx, url: str):
        if not ctx.author.voice:
            return await ctx.send(embed=EmbedBuilder.error("Debes estar en un canal de voz."))

        if not ctx.voice_client:
            await ctx.author.voice.channel.connect()

        try:
            async with ctx.typing():
                entries = await self.resolve_inputs(url)
                await self.enqueue_resolved_tracks(ctx, entries)

        except RuntimeError as exc:
            await ctx.send(embed=EmbedBuilder.error(str(exc)))
        except Exception as exc:
            await ctx.send(embed=EmbedBuilder.error(f"Error al cargar la playlist: {exc}"))

    @commands.command(name="resume", aliases=["retry"])
    async def resume(self, ctx):
        """Reanuda la cola si se detuvo (rate limit de YouTube o fallos seguidos)."""
        state = self.get_state(ctx.guild.id)

        if not ctx.voice_client or not ctx.voice_client.is_connected():
            return await ctx.send(embed=EmbedBuilder.error("No estoy conectado a un canal de voz."))

        if ctx.voice_client.is_playing():
            return await ctx.send(embed=EmbedBuilder.error("Ya se está reproduciendo una canción."))

        if not state.queue:
            return await ctx.send(embed=EmbedBuilder.error("No hay canciones en la cola."))

        async with ctx.typing():
            await self.play_next(ctx)

    @commands.command(name="skip")
    async def skip(self, ctx, index: int = None):
        state = self.get_state(ctx.guild.id)

        if index is not None and index < 0:
            return await ctx.send(embed=EmbedBuilder.error("El índice debe ser un número positivo."))

        if index is None or index == 0:
            if ctx.voice_client and ctx.voice_client.is_playing():
                ctx.voice_client.stop()
                await ctx.send(embed=EmbedBuilder.info("Skip", "Canción saltada."))
            else:
                await ctx.send(embed=EmbedBuilder.error("No hay nada reproduciéndose."))
            return

        if not state.current and not state.queue:
            return await ctx.send(embed=EmbedBuilder.error("No hay ninguna canción en cola."))

        if index > len(state.queue) + 1:
            return await ctx.send(
                embed=EmbedBuilder.error(
                    f"El índice **{index}** no existe en la cola actual."
                )
            )

        if index > 1:
            state.queue = state.queue[index - 1:]

        if ctx.voice_client and ctx.voice_client.is_playing():
            ctx.voice_client.stop()
            await ctx.send(embed=EmbedBuilder.info("Skip", f"Saltando hasta la canción en posición **{index}**."))
        else:
            await self.play_next(ctx)
            await ctx.send(embed=EmbedBuilder.info("Skip", f"Saltando hasta la canción en posición **{index}**."))

    @commands.command(name="move")
    async def move(self, ctx, from_index: int, to_index: int):
        state = self.get_state(ctx.guild.id)

        if from_index < 1 or to_index < 1:
            return await ctx.send(embed=EmbedBuilder.error("Usa posiciones positivas empezando desde 1."))

        queue_length = len(state.queue)
        if queue_length == 0:
            return await ctx.send(embed=EmbedBuilder.error("No hay canciones en la cola para mover."))

        if from_index > queue_length or to_index > queue_length:
            return await ctx.send(
                embed=EmbedBuilder.error(
                    f"La cola actual solo tiene **{queue_length}** canciones en espera."
                )
            )

        if from_index == to_index:
            return await ctx.send(embed=EmbedBuilder.info("Move", "La canción ya está en esa posición."))

        item = state.queue.pop(from_index - 1)
        state.queue.insert(to_index - 1, item)
        await ctx.send(
            embed=EmbedBuilder.info(
                "Cola reordenada",
                f"La canción de la posición **{from_index}** se movió a la posición **{to_index}**."
            )
        )

    @commands.command(name="stop")
    async def stop(self, ctx):
        if ctx.voice_client:
            state = self.get_state(ctx.guild.id)
            state.queue.clear()
            state.current = None
            state.consecutive_failures = 0
            await ctx.voice_client.disconnect()
            await ctx.send(embed=EmbedBuilder.info("Desconectado", "Bot desconectado del canal de voz."))

    @commands.command(name="clear")
    async def clear(self, ctx):
        state = self.get_state(ctx.guild.id)
        state.queue.clear()
        await ctx.send(embed=EmbedBuilder.info("Cola limpiada", "Se han eliminado todas las canciones de la cola."))

    @commands.command(name="queue", aliases=["q"])
    async def queue(self, ctx):
        state = self.get_state(ctx.guild.id)

        if not state.current and not state.queue:
            return await ctx.send(
                embed=EmbedBuilder.info("Cola de reproducción", "No hay ninguna canción reproduciéndose ni en la cola.")
            )

        await self.paginate_queue(ctx)

    @commands.command(name="np")
    async def np(self, ctx):
        state = self.get_state(ctx.guild.id)
        if state.current:
            embed = EmbedBuilder.now_playing(state.current['info'], state.current['requester'])
            await ctx.send(embed=embed)
        else:
            await ctx.send(embed=EmbedBuilder.error("No hay ninguna canción reproduciéndose."))

    @commands.command(name="lyrics")
    async def lyrics(self, ctx, *, query: str = None):
        state = self.get_state(ctx.guild.id)

        # 1. Determinar el término de búsqueda
        search_query = query
        if not search_query:
            if state.current and state.current.get('info'):
                search_query = state.current['info']['title']
            else:
                return await ctx.send(
                    embed=EmbedBuilder.error("No hay ninguna canción reproduciéndose ni especificaste una búsqueda.")
                )

        async with ctx.typing():
            result = await LyricsHandler.get_lyrics(search_query)

            if not result:
                return await ctx.send(
                    embed=EmbedBuilder.error(f"No se encontró la letra para **{search_query}**.")
                )

            lyrics_text = result['lyrics']
            if len(lyrics_text) > 4000:
                lyrics_text = lyrics_text[:3997] + "..."

            embed = discord.Embed(
                title=f"🎵 Letra: {result['artist']} - {result['title']}",
                description=lyrics_text,
                color=discord.Color.purple()
            )
            embed.set_footer(text=f"Fuente: {result['source']}")
            await ctx.send(embed=embed)


async def setup(bot):
    await bot.add_cog(Music(bot))
