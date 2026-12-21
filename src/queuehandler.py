import asyncio
import discord

class Cancion:
    def __init__(
            self,
            nombrecancion: str,
            uploadercancion: str,
            thumbnail: str,
            urlcancion: str,
            ruta_audio: str,
            duration: int,
            requester: str,
            directorio_temporal,
            loop: bool = False,
    ):
        self.nombrecancion = nombrecancion
        self.uploadercancion = uploadercancion
        self.thumbnail = thumbnail
        self.ruta_audio = ruta_audio
        self.urlcancion = urlcancion
        self.duration = duration
        self.requester = requester
        self.directorio_temporal = directorio_temporal
        self.loop = loop

    def cleanup(self):
        if self.directorio_temporal is not None:
            self.directorio_temporal.cleanup()
            self.directorio_temporal = None

    def __str__(self):
        return f"{self.nombrecancion} - {self.uploadercancion} ({self.duration // 60}:{self.duration % 60:02d})"

class QueueHandler:
    def __init__(
            self,
            queue = [],
            current_song = None,
            now_playing = None,
            loop_queue = False,
            is_playing = False,
            voice_channel = None,
            ctx = None,
            loop = None,
        ):
        self.queue = queue
        self.current_song = current_song
        self.now_playing = now_playing
        self.loop_queue = loop_queue
        self.is_playing = is_playing
        self.voice_channel = voice_channel
        self.ctx = ctx
        self.voice_client = None
        self.loop = loop

    async def play_cancion(self, cancion: Cancion):
        ffmpeg_opts = {
            'options': '-vn -b:a 256k -bufsize 3072k -ar 48000 -af silenceremove=1:0:-50dB'
        }
        if self.voice_channel is None:
            await self.ctx.message.add_reaction("❌")
            await self.ctx.send("Necesitas estar en un canal de voz para usar este comando")
            cancion.cleanup()
            return

        if self.ctx.voice_client is None:
            await self.voice_channel.connect()

        if self.ctx.voice_client.is_playing():
            self.ctx.voice_client.stop()

        fuente = discord.FFmpegPCMAudio(cancion.ruta_audio, **ffmpeg_opts)
        fuente_volume = discord.PCMVolumeTransformer(fuente, volume=self.volume if hasattr(self, 'volume') else 0.5)
        voice_client = self.ctx.voice_client or await self.voice_channel.connect()

        self.now_playing = cancion

        def after_playing(error):
            if error:
                print(f"Error al reproducir: {error}")
            cancion.cleanup()
            asyncio.run_coroutine_threadsafe(self.play_next(), self.ctx.bot.loop)

        voice_client.play(fuente_volume, after=after_playing)
        # voice_client.play(fuente_volume, after=lambda e: self.song_finiched(e, after_playing))
        embed = discord.Embed(title="Reproduciendo", description=f"[{cancion.nombrecancion}]({cancion.urlcancion})", color=0x00ff00)
        embed.set_thumbnail(url=cancion.thumbnail)
        embed.add_field(name="Duración", value=f"{cancion.duration // 60}:{cancion.duration % 60:02d}", inline=True)
        embed.add_field(name="Subido por", value=cancion.uploadercancion
, inline=True)
        embed.add_field(name="Pedido por", value=cancion.requester, inline=True)
        await self.ctx.send(embed=embed)

    async def play_next(self):
        if self.queue:
            self.is_playing = True
            self.current_song = self.queue.pop(0)
            await self.play_cancion(self.current_song)
        else:
            self.is_playing = False
            self.current_song = None
            self.now_playing = None
            if self.ctx.voice_client and self.ctx.voice_client.is_connected():
                await self.ctx.voice_client.disconnect()

    def add_cancion(self, cancion: Cancion):
        self.queue.append(cancion)
        for i in self.queue:
            print(f"Cola: {i.nombrecancion} - {i.uploadercancion} ({i.duration // 60}:{i.duration % 60:02d})")
        if not self.is_playing:
            asyncio.create_task(self.play_next())

    async def skip_cancion(self):
        await self.play_next()

    def stop(self):
        for cancion in self.queue:
            cancion.cleanup()
        self.queue.clear()
        self.current_song = None
        self.now_playing = None
        self.is_playing = False
        if self.voice_client:
            asyncio.create_task(self.voice_client.disconnect())
            self.voice_client = None

    def clear_queue(self):
        for cancion in self.queue:
            cancion.cleanup()
        self.queue.clear()
        self.current_song = None
        self.now_playing = None
        self.is_playing = False

    async def now_playing_info(self):
        if self.current_song:
            await self.ctx.send(f"Reproduciendo: {self.current_song}")
        else:
            await self.ctx.send("No hay canciones en la cola.")
