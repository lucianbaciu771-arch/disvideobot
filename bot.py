import discord
from discord.ext import tasks
import os
import io
import json
import random
import tempfile
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))
FOLDER_ID = os.getenv("FOLDER_ID")

# Setează din ENV dacă vrei altă limită. Exemplu: MAX_TOTAL_UPLOAD_MB=45
MAX_TOTAL_UPLOAD_MB = int(os.getenv("MAX_TOTAL_UPLOAD_MB", "49"))
MAX_TOTAL_UPLOAD_BYTES = MAX_TOTAL_UPLOAD_MB * 1024 * 1024
MAX_FILES_PER_POST = 6

credentials_info = json.loads(os.getenv("GOOGLE_JSON"))
credentials = service_account.Credentials.from_service_account_info(
    credentials_info,
    scopes=["https://www.googleapis.com/auth/drive.readonly"],
)
service = build("drive", "v3", credentials=credentials)

intents = discord.Intents.default()
client = discord.Client(intents=intents)

POSTED_FILE = "posted.json"
TEMP_DIR = Path("tmp_downloads")
TEMP_DIR.mkdir(exist_ok=True)


def load_posted() -> list[str]:
    if not os.path.exists(POSTED_FILE):
        return []
    try:
        with open(POSTED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_posted(data: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)


def get_videos() -> list[dict]:
    videos = []
    page_token = None

    while True:
        results = service.files().list(
            q=f"'{FOLDER_ID}' in parents and trashed=false",
            fields="nextPageToken, files(id, name, size, mimeType)",
            pageToken=page_token,
        ).execute()

        for f in results.get("files", []):
            name = f.get("name", "")
            if name.lower().endswith((".mp4", ".mov")):
                try:
                    f["size"] = int(f.get("size", 0))
                except (TypeError, ValueError):
                    f["size"] = 0
                videos.append(f)

        page_token = results.get("nextPageToken")
        if not page_token:
            break

    return videos


def download_file(file_id: str, target_path: Path) -> None:
    request = service.files().get_media(fileId=file_id)
    with open(target_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


def pick_batch(unposted: list[dict]) -> list[dict]:
    shuffled = unposted[:]
    random.shuffle(shuffled)

    selected = []
    total_size = 0

    for video in shuffled:
        video_size = int(video.get("size", 0))

        # Dacă fișierul singur depășește limita totală, îl sărim.
        if video_size > MAX_TOTAL_UPLOAD_BYTES:
            print(
                f"Skip {video.get('name')} - single file too large: "
                f"{video_size / 1024 / 1024:.2f} MB"
            )
            continue

        if len(selected) >= MAX_FILES_PER_POST:
            break

        if total_size + video_size > MAX_TOTAL_UPLOAD_BYTES:
            continue

        selected.append(video)
        total_size += video_size

    print(
        f"Selected {len(selected)} files, total size: "
        f"{total_size / 1024 / 1024:.2f} MB / {MAX_TOTAL_UPLOAD_MB} MB"
    )
    return selected


async def send_batch(channel: discord.abc.Messageable, selected: list[dict]) -> bool:
    if not selected:
        print("No valid videos selected for posting.")
        return False

    files = []
    downloaded_paths = []

    try:
        for index, video in enumerate(selected, start=1):
            suffix = Path(video["name"]).suffix or ".mp4"
            with tempfile.NamedTemporaryFile(
                dir=TEMP_DIR,
                prefix=f"video_{index}_",
                suffix=suffix,
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)

            download_file(video["id"], temp_path)
            files.append(discord.File(str(temp_path), filename=video["name"]))
            downloaded_paths.append(temp_path)

        await channel.send(files=files)
        return True

    finally:
        for discord_file in files:
            try:
                discord_file.close()
            except Exception:
                pass

        for path in downloaded_paths:
            try:
                if path.exists():
                    path.unlink()
            except Exception as cleanup_error:
                print(f"Cleanup error for {path}: {cleanup_error}")


@tasks.loop(hours=12)
async def post_videos():
    try:
        channel = client.get_channel(CHANNEL_ID)
        if channel is None:
            channel = await client.fetch_channel(CHANNEL_ID)

        videos = get_videos()
        if not videos:
            print("No videos found in Drive folder.")
            return

        posted = load_posted()
        unposted = [v for v in videos if v["id"] not in posted]

        if not unposted:
            posted = []
            save_posted(posted)
            unposted = videos[:]
            print("Posted list reset because all videos were already used.")

        selected = pick_batch(unposted)

        if not selected:
            print("No batch could fit under the upload size limit.")
            return

        sent = await send_batch(channel, selected)
        if not sent:
            print("Batch was not sent.")
            return

        posted_ids = set(posted)
        for video in selected:
            posted_ids.add(video["id"])
        save_posted(list(posted_ids))

        print(f"Posted {len(selected)} videos successfully.")

    except Exception as e:
        print(f"post_videos error: {type(e).__name__}: {e}")


@post_videos.before_loop
async def before_post_videos():
    await client.wait_until_ready()


@client.event
async def on_ready():
    print(f"Bot online as {client.user}")
    if not post_videos.is_running():
        post_videos.start()


client.run(DISCORD_TOKEN)
