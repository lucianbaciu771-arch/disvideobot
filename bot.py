import discord
from discord.ext import tasks
import os
import io
import json
import random
from datetime import time

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("CHANNEL_ID"))
FOLDER_ID = os.getenv("FOLDER_ID")

credentials_info = json.loads(os.getenv("GOOGLE_JSON"))

credentials = service_account.Credentials.from_service_account_info(
    credentials_info,
    scopes=["https://www.googleapis.com/auth/drive.readonly"],
)

service = build("drive", "v3", credentials=credentials)

intents = discord.Intents.default()
client = discord.Client(intents=intents)

POSTED_FILE = "posted.json"


def load_posted():
    if not os.path.exists(POSTED_FILE):
        return []
    with open(POSTED_FILE, "r") as f:
        return json.load(f)


def save_posted(data):
    with open(POSTED_FILE, "w") as f:
        json.dump(data, f)


def get_videos():
    results = service.files().list(
        q=f"'{FOLDER_ID}' in parents",
        fields="files(id, name, size)",
    ).execute()

    files = results.get("files", [])

    videos = []
    for f in files:
        if f["name"].lower().endswith((".mp4", ".mov")):
            videos.append(f)

    return videos


def download_file(file_id, filename):
    request = service.files().get_media(fileId=file_id)
    fh = io.FileIO(filename, "wb")
    downloader = MediaIoBaseDownload(fh, request)

    done = False
    while not done:
        _, done = downloader.next_chunk()


@tasks.loop(time=time(hour=16, minute=0))
async def post_videos():
    channel = client.get_channel(CHANNEL_ID)

    videos = get_videos()
    posted = load_posted()

    unposted = [v for v in videos if v["id"] not in posted]

    if len(unposted) < 6:
        posted = []
        save_posted(posted)
        unposted = videos

    selected = random.sample(unposted, min(6, len(unposted)))

    files = []
    downloaded_filenames = []

    for video in selected:
        filename = video["name"]
        download_file(video["id"], filename)
        files.append(discord.File(filename))
        downloaded_filenames.append(filename)

    await channel.send(files=files)

    for video in selected:
        posted.append(video["id"])
    save_posted(posted)

    for filename in downloaded_filenames:
        if os.path.exists(filename):
            os.remove(filename)


@client.event
async def on_ready():
    print("Bot online")
    post_videos.start()


client.run(DISCORD_TOKEN)
