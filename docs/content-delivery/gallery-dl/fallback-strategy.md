# Fallback Strategy

How the bot falls back to gallery-dl when yt-dlp fails.

## Overview

The bot uses a fallback strategy:
1. Try yt-dlp first (primary)
2. If fails, try gallery-dl (fallback)
3. If both fail, send error

## When Fallback Happens

### yt-dlp Failures
- Download failed (network error, rate limit, etc.)
- Format not available
- File too large

### Platform Not Supported by yt-dlp
- Platforms not in `SUPPORTED_PLATFORMS`
- Platforms where yt-dlp doesn't work well

## Fallback Logic

```python
# src/handlers.py (inside handle_url)
# Categorize URLs by domain support
ytdlp_domains = get_ytdlp_domains()
gallery_dl_domains = get_gallery_dl_domains()

youtube_urls, other_ytdlp_urls, gallery_dl_urls, unsupported_urls = [], [], [], []

for url in urls:
    domain = extract_domain(url)
    platform = detect_platform(url)
    if platform == "youtube":
        youtube_urls.append(url)
    elif platform in ("tiktok", "instagram"):
        other_ytdlp_urls.append(url)          # platform-specific handlers
    elif domain in ytdlp_domains:
        other_ytdlp_urls.append(url)          # generic yt-dlp  <-- checked FIRST
    elif domain in gallery_dl_domains:
        gallery_dl_urls.append(url)           # gallery-dl fallback
    else:
        unsupported_urls.append(url)          # skip: skip_reason "unsupported"
```

## Domain Precedence — yt-dlp Wins Ties

Many domains appear in **both** generated whitelists (`src/ytdlp_domains.py` and
`src/gallery_dl_domains.py`) — `x.com`/`twitter.com` is the prominent example.
Because `get_ytdlp_domains()` is checked before `get_gallery_dl_domains()` in both
`handle_url()` (P2P/groups) and `_download_and_build_result()` (guest mode),
**such domains are always downloaded by yt-dlp**; gallery-dl only sees domains
that yt-dlp does not list.

Practical consequence: those downloads go through `VIDEO_FORMAT_SELECTOR`
("best quality under 50MB"), so a large-but-legal file (e.g. a 4K X/Twitter clip
around 34MB) is expected behavior, not a gallery-dl issue.

## Domain Whitelist Check

Before trying gallery-dl, bot checks if domain is in whitelist:

```python
# src/handlers.py
async def handle_gallery_dl_fallback(url: str, request_id: str) -> str:
    """Try gallery-dl as fallback."""
    domain = extract_domain(url)
    
    # Check whitelist
    if domain not in get_gallery_dl_domains():
        details_logger.info("gallery-dl: domain not in whitelist", extra={
            "url": url,
            "domain": domain,
            "request_id": request_id
        })
        return None
    
    # Try download
    # ...
```

## Image vs Video Detection

gallery-dl downloads files. Bot detects type by extension using `glob.glob()`:

```python
# src/downloader.py (inside download_gallery_dl_images)
images = sorted(
    glob.glob(f"{output_dir}/**/*.jpg", recursive=True)
    + glob.glob(f"{output_dir}/**/*.jpeg", recursive=True)
    + glob.glob(f"{output_dir}/**/*.png", recursive=True)
    + glob.glob(f"{output_dir}/**/*.webp", recursive=True)
)

# src/downloader.py (inside download_gallery_dl_video)
video_extensions = ["*.mp4", "*.webm", "*.mkv", "*.mov"]
videos = []
for ext in video_extensions:
    videos.extend(glob.glob(f"{output_dir}/**/{ext}", recursive=True))
# Returns the largest video found
return max(videos, key=os.path.getsize) if videos else None
```

## Error Handling

### gallery-dl Fails
- Bot sends error to user
- Logs failure to request-details.jsonl

### No Files Downloaded
- Bot sends "Unsupported platform" message
- Logs as expected failure

## Logging

Fallback attempts are logged:

```json
{
  "event": "gallery_dl_attempt",
  "url": "https://example.com/image.jpg",
  "domain": "example.com",
  "request_id": "abc123",
  "success": true
}
```

## Related

- [Supported Sites](supported-sites.md) - Gallery-dl supported platforms
- [yt-dlp Integration](../yt-dlp/) - Primary downloads
