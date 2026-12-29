import asyncio
import json
import unicodedata
from collections import deque
from pathlib import Path

import discord
from colorama import Fore
from discord import option

from bot import bot
from log import log
from json_utils import update_user, get_sound_price, get_user_field, add_sound, add_sound_uses

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SOUNDS_DIR = PROJECT_ROOT / "sounds"
INTROS_DIR = SOUNDS_DIR / "intros"
SHOP_SOUNDS_DIR = SOUNDS_DIR / "shop_sounds"
SLAM_PATH = SOUNDS_DIR / "slam.mp3"
VOICE_DISCONNECT_GRACE_SECONDS = 0.5

sound_queue = deque()
sound_dict = {}
_queue_lock = asyncio.Lock()
_queue_worker = None


def normalize_sound_name(name):
    if not isinstance(name, str):
        return None

    name = name.strip()
    if name.lower().endswith(".mp3"):
        name = name[:-4].rstrip()

    if (not name or name in {".", ".."}
            or any(character == "/" or unicodedata.category(character) == "Cc" for character in name)):
        return None

    return name


def get_shop_sound_path(sound_name):
    normalized_name = normalize_sound_name(sound_name)
    if normalized_name is None:
        return None
    return SHOP_SOUNDS_DIR / f"{normalized_name}.mp3"


def get_intro_path(file_name):
    if not isinstance(file_name, str) or not file_name or Path(file_name).name != file_name:
        return None
    if Path(file_name).suffix.lower() != ".mp3":
        return None
    return INTROS_DIR / file_name


async def init():
    global sound_dict

    with open(PROJECT_ROOT / "json_files" / "item_prices.json", 'r') as file:
        sound_dict = json.load(file)

    await create_file_structure()


async def create_file_structure():
    if not INTROS_DIR.exists() or not SHOP_SOUNDS_DIR.exists():
        await log("Creating sounds directories")
    INTROS_DIR.mkdir(parents=True, exist_ok=True)
    SHOP_SOUNDS_DIR.mkdir(parents=True, exist_ok=True)


@bot.slash_command(name="shop", description="Display the sounds shop")
async def shop(ctx: discord.ApplicationContext):
    messages = ["Use **/play *[Sound Name]*** to play the sound\n"]
    max_message_length = 2000
    message_count = 0

    for sound_name in sound_dict:
        if len(messages[message_count]) >= max_message_length - 100:
            message_count = message_count + 1
            messages.insert(message_count, "**Shop Continued:**\n")
        
        sound_price = sound_dict[sound_name]['price']
        messages[message_count] += f"> Name: **{sound_name}** | Price: **{sound_price:,}**\n"
    
    for i in range(len(messages)):
        if i == 0:
            await ctx.respond(messages[i])
        else:
            await ctx.channel.send(messages[i])


async def get_sorted_sound_list(ctx: discord.AutocompleteContext):
    sorted_keys = sorted(sound_dict.items(), key=lambda r: r[1]['times_used'], reverse=True)
    return [sound_name[0] for sound_name in sorted_keys]


@bot.slash_command(name="play", description="Play a sound")
@option(
    "sound_name",
    description="Name of the sound you want to play",
    autocomplete=get_sorted_sound_list,
    required=True,
)
async def pay_to_play(ctx: discord.ApplicationContext, sound_name):
    current_points = await get_user_field(ctx.author.id, "points")
    cost = await get_sound_price(sound_name)

    if current_points is None:
        await ctx.respond("You're not registered in the points system", ephemeral=True)
        return

    if ctx.author.voice is None or ctx.author.voice.channel is None:
        await ctx.respond("You ain't in no channel", ephemeral=True)
        return

    if cost is None:
        await ctx.respond("There's no sound with that name ¯\\_(ツ)_/¯", ephemeral=True)
        return

    sound_path = get_shop_sound_path(sound_name)
    if sound_path is None or not sound_path.is_file():
        await ctx.respond("That sound file is unavailable right now", ephemeral=True)
        return

    if current_points >= cost:
        await ctx.respond(f"Playing {sound_name}.mp3")
        await log(f"Playing {Fore.YELLOW + sound_name}.mp3{Fore.RESET}")
        await add_sound_uses(sound_name)
        await update_user(ctx.author.id, "points", current_points - cost)
        await add_to_queue(ctx.author, sound_path)
    else:
        await ctx.respond("Aha you're poor. You're missing {:,} points".format(
            cost - current_points), ephemeral=True)


@bot.slash_command(name="air_drop", description="Play a sound in a channel (2x listed price)")
@option(
    "sound_name",
    description="Name of the sound you want to play",
    autocomplete=get_sorted_sound_list,
    required=True,
)
async def air_drop(ctx: discord.ApplicationContext, sound_name, channel: discord.VoiceChannel):
    current_points = await get_user_field(ctx.author.id, "points")
    listed_cost = await get_sound_price(sound_name)

    if current_points is None:
        await ctx.respond("You're not registered in the points system", ephemeral=True)
        return

    if listed_cost is None:
        await ctx.respond("There's no sound with that name ¯\\_(ツ)_/¯", ephemeral=True)
        return

    cost = listed_cost * 2
    sound_path = get_shop_sound_path(sound_name)
    if sound_path is None or not sound_path.is_file():
        await ctx.respond("That sound file is unavailable right now", ephemeral=True)
        return

    if current_points >= cost:
        await ctx.respond(f"Playing {sound_name}.mp3")
        await log(f"Playing {Fore.YELLOW + sound_name}.mp3{Fore.RESET}")

        await add_sound_uses(sound_name)
        await update_user(ctx.author.id, "points", current_points - cost)
        await add_to_queue_channel(ctx.author, channel, sound_path)
    else:
        await ctx.respond("Aha you're poor. You're missing {:,} points".format(
            cost - current_points), ephemeral=True)


@bot.slash_command(name="add_to_shop", description="Adds a new sound to the shop", )
@option(
    "attachment",
    discord.Attachment,
    description="An .mp3 file to add to the shop",
    required=True,
)
async def add_to_shop(ctx: discord.ApplicationContext, attachment: discord.Attachment, cost, name: discord.Option(str) = ""):
    try:
        price = int(cost)
    except (TypeError, ValueError):
        await ctx.respond("The cost must be a number", ephemeral=True)
        return

    if price < 0:
        await ctx.respond("The cost cannot be negative", ephemeral=True)
        return

    if attachment.content_type != "audio/mpeg":
        await ctx.respond("Please upload an .mp3 file", ephemeral=True)
        return

    file_name = normalize_sound_name(name) if name else normalize_sound_name(Path(attachment.filename or "").stem)
    if file_name is None:
        await ctx.respond("Please use a valid sound name without path characters", ephemeral=True)
        return

    if any(existing_name.casefold() == file_name.casefold() for existing_name in sound_dict):
        await ctx.respond("A sound with that name already exists", ephemeral=True)
        return

    sound_path = get_shop_sound_path(file_name)
    await attachment.save(sound_path)
    await add_sound(file_name, price)
    sound_dict[file_name] = {"price": price, "times_used": 0}

    await ctx.respond(f"Sound {file_name} has been added", ephemeral=True)
    await log(f"Added sound {Fore.YELLOW + file_name + Fore.RESET} to shop")


@bot.slash_command(name="de", description="Stomp your way out")
async def dramatic_exit(ctx: discord.ApplicationContext):
    if ctx.author.voice is not None:
        await ctx.respond("Dramatic.", ephemeral=True)
        await add_to_queue(ctx.author, SLAM_PATH)
    else:
        await ctx.respond("How can you exit that which you are not in?", ephemeral=True)


async def dramatic_exit_kick(author):
    await asyncio.sleep(3.5)
    await author.move_to(None)


@bot.slash_command(name="test_intro", description="Play someone else's intro")
async def test_intro(ctx: discord.ApplicationContext, username):
    if not ctx.author.guild_permissions.administrator:
        await ctx.respond("You must have the administrator permission to play other members' intros", ephemeral=True)
        return

    if len(username) > 0:
        try:
            user = await ctx.guild.fetch_member(username.strip("<@!>"))

        # Intercepts an exception when a user does not provide a snowflake.
        except discord.errors.HTTPException:
            await ctx.respond("Please include the '@' at the start of the name of the user's name", ephemeral=True)
        else:
            filename = await get_user_field(user.id, 'file_name')
            file_path = get_intro_path(filename)
            
            if file_path is not None and file_path.is_file():
                await ctx.respond(f"Playing {user.display_name}'s intro", ephemeral=True)
                await add_to_queue(ctx.author, file_path.absolute())
            else:
                await ctx.respond(f"Cannot find {user.display_name}'s intro", ephemeral=True)


async def play_queue():
    global _queue_worker
    voice = None

    try:
        while True:
            async with _queue_lock:
                if not sound_queue:
                    break
                sound_item = sound_queue.popleft()

            try:
                voice = await play_sound(sound_item, voice)
            except Exception as error:
                await log(f"Audio playback failed: {error}")
                if voice and voice.is_connected():
                    await voice.disconnect(force=True)
                voice = None

            async with _queue_lock:
                next_sound = sound_queue[0] if sound_queue else None

            if voice and next_sound is not None and next_sound["channel"] != sound_item["channel"]:
                if voice.is_connected():
                    await voice.disconnect()
                voice = None
    finally:
        async with _queue_lock:
            queue_is_empty = not sound_queue

        if queue_is_empty and voice and voice.is_connected():
            await asyncio.sleep(VOICE_DISCONNECT_GRACE_SECONDS)

        async with _queue_lock:
            if sound_queue:
                _queue_worker = asyncio.create_task(play_queue())
            else:
                if voice and voice.is_connected():
                    try:
                        await voice.disconnect(force=True)
                    except discord.DiscordException as error:
                        await log(f"Voice disconnect failed: {error}")
                _queue_worker = None


async def play_sound(sound_item, voice=None):
    path = Path(sound_item["path"])
    if not path.is_file():
        await log(f"Audio file not found: {path}")
        return voice

    voice_channel: discord.VoiceChannel = sound_item["channel"]

    if voice is None or not voice.is_connected():
        voice = next((connected_voice for connected_voice in bot.voice_clients
                      if connected_voice.guild == voice_channel.guild
                      and connected_voice.channel == voice_channel
                      and connected_voice.is_connected()), None)

    if voice and voice.is_connected() and voice.channel != voice_channel:
        await voice.disconnect(force=True)
        voice = None

    if voice is None or not voice.is_connected():
        for connected_voice in bot.voice_clients:
            if connected_voice.guild == voice_channel.guild and connected_voice.is_connected():
                await connected_voice.disconnect(force=True)

        try:
            voice = await voice_channel.connect()
        except discord.DiscordException as error:
            await log(f"Voice connect failed: {error}")
            return None

    try:
        if not voice.is_connected():
            await log("Voice client not connected before playing audio.")
            return None

        playback = voice.play(
            discord.FFmpegPCMAudio(source=str(path), options="-loglevel panic"),
            wait_finish=True,
        )

        if path.resolve() == SLAM_PATH.resolve():
            kick_task = asyncio.create_task(dramatic_exit_kick(sound_item["member"]))
            try:
                playback_error = await playback
            finally:
                await kick_task
        else:
            playback_error = await playback

        if playback_error is not None:
            raise playback_error
    except Exception as error:
        await log(f"Audio playback failed for {path}: {error}")
        if voice.is_connected():
            await voice.disconnect(force=True)
        return None

    return voice


async def add_to_queue_channel(member: discord.Interaction.user, channel: discord.VoiceChannel, sound_path):
    return await _enqueue_sound(member, channel, sound_path)


async def add_to_queue(member: discord.Interaction.user, sound_path):
    voice_state = getattr(member, "voice", None)
    channel = getattr(voice_state, "channel", None)
    if channel is None:
        await log("Cannot queue audio for a member who is not in a voice channel.")
        return False
    return await _enqueue_sound(member, channel, sound_path)


async def _enqueue_sound(member, channel, sound_path):
    global _queue_worker

    async with _queue_lock:
        sound_queue.append({"channel": channel, "path": sound_path, "member": member})
        if _queue_worker is None or _queue_worker.done():
            _queue_worker = asyncio.create_task(play_queue())

    return True
