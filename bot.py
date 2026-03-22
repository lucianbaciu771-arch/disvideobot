import discord
from discord.ext import tasks
import os
import io
import json
import random
import tempfile
from datetime import time, datetime, timedelta
from pathlib import Path

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))
FOLDER_ID = os.getenv("FOLDER_ID")

# Setează din ENV dacă vrei altă limită. Exemplu: MAX_TOTAL_UPLOAD_MB=45
MAX_TOTAL_UPLOAD_MB = int(os.getenv("MAX_TOTAL_UPLOAD_MB", "45"))
MAX_TOTAL_UPLOAD_BYTES = MAX_TOTAL_UPLOAD_MB * 1024 * 1024
MAX_FILES_PER_POST = 6
POST_HOUR = int(os.getenv("POST_HOUR", "16"))
POST_MINUTE = int(os.getenv("POST_MINUTE", "0"))
BASE_INTERVAL_HOURS = float(os.getenv("BASE_INTERVAL_HOURS", "12"))
MIN_INTERVAL_HOURS = float(os.getenv("MIN_INTERVAL_HOURS", "3"))
HIGH_ACTIVITY_THRESHOLD = int(os.getenv("HIGH_ACTIVITY_THRESHOLD", "60"))
MEDIUM_ACTIVITY_THRESHOLD = int(os.getenv("MEDIUM_ACTIVITY_THRESHOLD", "24"))
SCHEDULER_CHECK_MINUTES = int(os.getenv("SCHEDULER_CHECK_MINUTES", "10"))
NEXT_RUN_FILE = "next_run.json"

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




def load_next_run() -> datetime | None:
    if not os.path.exists(NEXT_RUN_FILE):
        return None
    try:
        with open(NEXT_RUN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        value = data.get("next_run")
        return datetime.fromisoformat(value) if value else None
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return None


def save_next_run(next_run: datetime) -> None:
    with open(NEXT_RUN_FILE, "w", encoding="utf-8") as f:
        json.dump({"next_run": next_run.isoformat()}, f)


def get_interval_hours(unposted_count: int) -> float:
    if unposted_count >= HIGH_ACTIVITY_THRESHOLD:
        return MIN_INTERVAL_HOURS
    if unposted_count >= MEDIUM_ACTIVITY_THRESHOLD:
        return 6.0
    return BASE_INTERVAL_HOURS


def schedule_next_run(unposted_count: int) -> datetime:
    interval_hours = get_interval_hours(unposted_count)
    next_run = datetime.now() + timedelta(hours=interval_hours)
    save_next_run(next_run)
    print(
        f"Next post scheduled in {interval_hours:.1f} hours "
        f"at {next_run.strftime('%Y-%m-%d %H:%M:%S')}"
    )
    return next_run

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


@tasks.loop(minutes=SCHEDULER_CHECK_MINUTES)
async def post_videos():
    try:
        now = datetime.now()
        next_run = load_next_run()

        if next_run is None:
            next_run = datetime.now().replace(
                hour=POST_HOUR,
                minute=POST_MINUTE,
                second=0,
                microsecond=0,
            )
            if now >= next_run:
                next_run = now
            save_next_run(next_run)

        if now < next_run:
            return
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

        unposted_count_before_send = len(unposted)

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

        remaining_unposted = max(0, unposted_count_before_send - len(selected))
        schedule_next_run(remaining_unposted)

        print(f"Posted {len(selected)} videos successfully.")

    except Exception as e:
        print(f"post_videos error: {type(e).__name__}: {e}")
        schedule_next_run(HIGH_ACTIVITY_THRESHOLD)


@post_videos.before_loop
async def before_post_videos():
    await client.wait_until_ready()


@client.event
async def on_ready():
    print(f"Bot online as {client.user}")
    if load_next_run() is None:
        first_run = datetime.now().replace(
            hour=POST_HOUR,
            minute=POST_MINUTE,
            second=0,
            microsecond=0,
        )
        if datetime.now() >= first_run:
            save_next_run(datetime.now())
        else:
            save_next_run(first_run)

    if not post_videos.is_running():
        post_videos.start()


client.run(DISCORD_TOKEN)

