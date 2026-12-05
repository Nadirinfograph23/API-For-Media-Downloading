# Multi-platform Media Downloader API

A Flask REST API for downloading publicly accessible media from YouTube, Instagram, TikTok, Pinterest, and Facebook. Powers the backend of [VidiFlow](https://vidiflow.co).

---

## Features

- **YouTube** — Video (up to 4K), MP3 audio extraction, Shorts
- **Instagram** — Reels, videos, and images
- **TikTok** — Public videos and MP3 audio
- **Pinterest** — Public video and image pins
- **Facebook** — Public video metadata, MP4, and MP3
- **Multi-client fallback** — Tries `ios → android → web_embedded → web` for maximum reliability
- **Optional legacy cookie hooks** — Not needed for public URLs; do not upload personal browser-session cookies
- **ffmpeg integration** — Auto-detected via `imageio-ffmpeg`
- **Docker ready** — Includes `Dockerfile` and `render.yaml` for one-click deploy
- **API secret auth** — Required token-based protection (header only)
- **URL validation** — HTTPS and platform-host allowlist before extraction
- **Auto cleanup** — Temp files deleted after each request

---

## Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | Health check & status |
| `POST` | `/youtube/info` | Fetch video metadata & available formats |
| `POST` | `/youtube/video` | Download YouTube video (choose quality) |
| `POST` | `/youtube/audio` | Download YouTube audio as MP3 |
| `POST` | `/youtube/shorts` | Download YouTube Shorts |
| `POST` | `/instagram/info` | Fetch Instagram post metadata |
| `POST` | `/instagram/video` | Download Instagram Reel / video |
| `POST` | `/instagram/image` | Download Instagram image |
| `POST` | `/youtube/debug` | Debug all yt-dlp clients for a URL |
| `POST` | `/tiktok/info` | Public TikTok metadata |
| `POST` | `/tiktok/video` | Download public TikTok video |
| `POST` | `/tiktok/audio` | Extract public TikTok audio as MP3 |
| `POST` | `/pinterest/info` | Public Pinterest pin metadata |
| `POST` | `/pinterest/pin` | Download a public pin |
| `POST` | `/facebook/info` | Public Facebook video metadata |
| `POST` | `/facebook/video` | Download public Facebook video |
| `POST` | `/facebook/audio` | Extract public Facebook audio as MP3 |

---

## Getting Started

### 1. Clone the repo

```bash
git clone https://github.com/vanshkapadia11/API-For-Youtube-And-Instagram-Downloader.git
cd API-For-Youtube-And-Instagram-Downloader
```

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Run locally

```bash
python main.py
```

Server starts at `http://localhost:5000`

---

## Docker

```bash
docker build -t vidiflow-api .
docker run -p 5000:5000 vidiflow-api
```

---

## Environment Variables

| Variable | Description |
|----------|-------------|
| `API_SECRET` | **Required.** All API requests except `/` must include `x-api-secret` header |
| `YOUTUBE_COOKIES` | Optional legacy setting; do not use personal session cookies or attempt to access restricted media |
| `INSTAGRAM_COOKIES` | Optional legacy setting; public media only is the intended use |
| `YTDLP_PROXY` | Optional proxy URL |
| `PORT` | Server port (default: `5000`) |

---

## Usage Examples

### Get YouTube video info

```bash
curl -X POST http://localhost:5000/youtube/info \
  -H "Content-Type: application/json" \
  -H "x-api-secret: YOUR_SECRET" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}'
```

### Download YouTube audio as MP3

```bash
curl -X POST http://localhost:5000/youtube/audio \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}' \
  --output audio.mp3
```

### Download YouTube video at 1080p

```bash
curl -X POST http://localhost:5000/youtube/video \
  -H "Content-Type: application/json" \
  -d '{"url": "https://youtu.be/...", "quality": "1080p"}' \
  --output video.mp4
```

### Download Instagram Reel

```bash
curl -X POST http://localhost:5000/instagram/video \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.instagram.com/reel/..."}' \
  --output reel.mp4
```

---

## Supported Quality Options

`144p` · `240p` · `360p` · `480p` · `720p` · `1080p` · `1440p` · `2160p`

---

## Tech Stack

| Layer | Tech |
|-------|------|
| Language | Python 3 |
| Framework | Flask |
| Downloader | yt-dlp |
| Media Processing | ffmpeg via imageio-ffmpeg |
| Containerization | Docker |
| Deployment | Render |

---

## Deploy to Render

This repo includes a `render.yaml` — just connect it to your Render account and deploy in one click.

Set your environment variables (`API_SECRET`, `YOUTUBE_COOKIES`, etc.) in the Render dashboard.

---

## Access and privacy

- The API accepts only HTTPS URLs from the matching platform hostnames.
- The API secret must be configured on the server and sent in the `x-api-secret` request header. Do not put it in query strings, browser code, or public repositories.
- The integration is intended for publicly accessible media and does not automate user login. A provider may still reject a public URL; do not use personal cookies or attempt to access restricted media.
- Do not upload personal browser cookies to this service. Cookie-based access is not required for the public-media workflow.

## License

The upstream README states MIT, but the upstream repository does not contain a LICENSE file and GitHub reports no license metadata. Confirm the rights with the upstream author before redistributing this derivative project.
