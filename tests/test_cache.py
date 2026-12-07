import os
from unittest.mock import patch, MagicMock

import httpx

from cache import (
    get_cached,
    store,
    get_stats,
    cleanup_older_than,
    purge_videos,
    _extract_tiktok_id,
    _extract_youtube_id,
    _extract_instagram_shortcode,
    _get_cache_key,
    _metadata_hash,
    _resolve_tiktok_redirect,
    _url_hash,
    clear_redirect_cache,
)


def test_cache_creates_database_file(tmp_path, monkeypatch):
    """Cache module creates SQLite database on first use."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    # Force re-initialization
    import cache
    cache._db_path = None
    cache._conn = None

    # Trigger DB creation by calling store (generates a valid cache key)
    store("https://www.tiktok.com/@user/video/1234567890", "tiktok", "id", "video")

    db_file = tmp_path / "media_cache.db"
    assert db_file.exists()


def test_extract_tiktok_id_from_full_url():
    """Extract video ID from tiktok.com/@user/video/ID URL."""
    url = "https://www.tiktok.com/@ghosttunnel.vpn/video/7634892654269959446?_r=1&u_code=test"
    assert _extract_tiktok_id(url) == "7634892654269959446"


def test_extract_tiktok_id_from_short_url():
    """Short vt.tiktok.com URLs return None (need metadata)."""
    url = "https://vt.tiktok.com/ZSQqy1R4y/"
    assert _extract_tiktok_id(url) is None


def test_extract_youtube_id_from_watch_url():
    """Extract video ID from youtube.com/watch?v=ID."""
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLrAXtmErZgOeiKm4sgNOknGvNjby9efdf"
    assert _extract_youtube_id(url) == "dQw4w9WgXcQ"


def test_extract_youtube_id_from_short_url():
    """Extract video ID from youtu.be/ID."""
    url = "https://youtu.be/dQw4w9WgXcQ"
    assert _extract_youtube_id(url) == "dQw4w9WgXcQ"


def test_extract_instagram_shortcode():
    """Extract shortcode from instagram.com/p/SHORTCODE/."""
    url = "https://www.instagram.com/p/ABC123XYZ/"
    assert _extract_instagram_shortcode(url) == "ABC123XYZ"


def test_extract_instagram_shortcode_from_reel():
    """Extract shortcode from instagram.com/reel/SHORTCODE/."""
    url = "https://www.instagram.com/reel/ABC123XYZ/"
    assert _extract_instagram_shortcode(url) == "ABC123XYZ"


def test_get_cache_key_tiktok_full_url():
    """TikTok full URL generates tiktok:ID key."""
    url = "https://www.tiktok.com/@user/video/7634892654269959446"
    assert _get_cache_key(url, "tiktok") == "tiktok:7634892654269959446"


def test_get_cache_key_tiktok_short_url_no_metadata():
    """TikTok short URL without metadata falls back to URL hash."""
    clear_redirect_cache()
    url = "https://vt.tiktok.com/ZSQqy1R4y/"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.side_effect = httpx.RequestError("Connection failed")

        key = _get_cache_key(url, "tiktok")
        assert key is not None
        assert key.startswith("tiktok:")
        # Should be a hash-based key
        assert len(key) == 19  # "tiktok:" + 12 char hash

    clear_redirect_cache()


def test_get_cache_key_tiktok_short_url_with_metadata():
    """TikTok short URL with metadata generates tiktok:ID key."""
    url = "https://vt.tiktok.com/ZSQqy1R4y/"
    metadata = {"id": "7650818360782884114", "title": "test"}
    assert _get_cache_key(url, "tiktok", metadata) == "tiktok:7650818360782884114"


def test_get_cache_key_youtube():
    """YouTube URL generates youtube:ID key."""
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert _get_cache_key(url, "youtube") == "youtube:dQw4w9WgXcQ"


def test_get_cache_key_youtube_audio_variant():
    """YouTube URL with audio variant generates youtube:ID:audio key."""
    url = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"
    assert _get_cache_key(url, "youtube", None, "audio") == "youtube:dQw4w9WgXcQ:audio"


def test_get_cache_key_youtube_variant_empty_matches_default():
    """Empty variant produces the same key as no variant (backward compatible)."""
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert _get_cache_key(url, "youtube", None, "") == _get_cache_key(url, "youtube")


def test_cache_audio_variant_does_not_collide_with_video(monkeypatch, tmp_path):
    """Audio and video entries for the same URL are stored separately."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"
    store(url, "youtube", "audio_file_id", "audio", "Song", 0.5, None, "audio")
    store(url, "youtube", "video_file_id", "video", "Song", 5.0)

    audio_hit = get_cached(url, "youtube", None, "audio")
    video_hit = get_cached(url, "youtube")

    assert audio_hit == ("audio_file_id", "audio")
    assert video_hit == ("video_file_id", "video")


def test_cache_audio_variant_miss_when_only_video_cached(monkeypatch, tmp_path):
    """Audio variant lookup misses when only the video entry exists."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://music.youtube.com/watch?v=dQw4w9WgXcQ"
    store(url, "youtube", "video_file_id", "video", "Song", 5.0)

    assert get_cached(url, "youtube", None, "audio") is None
    assert get_cached(url, "youtube") == ("video_file_id", "video")


def test_get_cache_key_instagram():
    """Instagram URL generates instagram:SHORTCODE key."""
    url = "https://www.instagram.com/p/ABC123XYZ/"
    assert _get_cache_key(url, "instagram") == "instagram:ABC123XYZ"


def test_get_cache_key_unknown_platform_with_metadata():
    """Unknown platform uses metadata hash."""
    url = "https://example.com/video"
    metadata = {"title": "Test Video", "duration": 120, "uploader": "testuser"}
    key = _get_cache_key(url, None, metadata)
    assert key.startswith("meta:")
    assert len(key) == 13  # "meta:" + 8 char hash


def test_get_cache_key_unknown_platform_no_metadata():
    """Unknown platform without metadata returns None."""
    url = "https://example.com/video"
    assert _get_cache_key(url, None) is None


def test_metadata_hash_deterministic():
    """Same metadata produces same hash."""
    metadata = {"title": "Test", "duration": 60, "uploader": "user"}
    hash1 = _metadata_hash(metadata)
    hash2 = _metadata_hash(metadata)
    assert hash1 == hash2


def test_metadata_hash_different_for_different_content():
    """Different metadata produces different hash."""
    meta1 = {"title": "Video A", "duration": 60, "uploader": "user1"}
    meta2 = {"title": "Video B", "duration": 120, "uploader": "user2"}
    assert _metadata_hash(meta1) != _metadata_hash(meta2)


def test_store_and_retrieve(monkeypatch, tmp_path):
    """Store a value and retrieve it."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://www.tiktok.com/@user/video/1234567890"
    store(url, "tiktok", "test_file_id_123", "video", "Test Video", 5.0)

    result = get_cached(url, "tiktok")
    assert result is not None
    file_id, media_type = result
    assert file_id == "test_file_id_123"
    assert media_type == "video"


def test_cache_miss(monkeypatch, tmp_path):
    """Cache miss returns None."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    result = get_cached("https://www.tiktok.com/@user/video/9999999999", "tiktok")
    assert result is None


def test_cache_overwrite(monkeypatch, tmp_path):
    """Storing same key twice overwrites previous value."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://www.tiktok.com/@user/video/1234567890"
    store(url, "tiktok", "old_file_id", "video", "Old", 5.0)
    store(url, "tiktok", "new_file_id", "video", "New", 6.0)

    result = get_cached(url, "tiktok")
    assert result[0] == "new_file_id"


def test_cache_with_metadata_key(monkeypatch, tmp_path):
    """Cache works with metadata-based keys."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://vt.tiktok.com/ZSQqy1R4y/"
    metadata = {"id": "7650818360782884114", "title": "test"}
    store(url, "tiktok", "file_id_456", "video", "Test", 5.0, metadata)

    result = get_cached(url, "tiktok", metadata)
    assert result is not None
    assert result[0] == "file_id_456"


def test_cache_increments_use_count(monkeypatch, tmp_path):
    """Cache increments use_count on each retrieval."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://www.tiktok.com/@user/video/1234567890"
    store(url, "tiktok", "test_id", "video", "Test", 5.0)

    get_cached(url, "tiktok")
    get_cached(url, "tiktok")

    conn = cache._get_db()
    row = conn.execute("SELECT use_count FROM media_cache WHERE cache_key = ?",
                       ("tiktok:1234567890",)).fetchone()
    assert row[0] == 3  # 1 from store + 2 from get_cached


def test_cache_preserves_use_count_on_overwrite(monkeypatch, tmp_path):
    """Storing same key preserves use_count."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    url = "https://www.tiktok.com/@user/video/1234567890"
    store(url, "tiktok", "old_id", "video", "Old", 5.0)
    get_cached(url, "tiktok")  # Increment use_count to 2
    get_cached(url, "tiktok")  # Increment use_count to 3

    store(url, "tiktok", "new_id", "video", "New", 6.0)  # Overwrite

    result = get_cached(url, "tiktok")
    assert result[0] == "new_id"  # New file_id

    conn = cache._get_db()
    row = conn.execute("SELECT use_count FROM media_cache WHERE cache_key = ?",
                       ("tiktok:1234567890",)).fetchone()
    assert row[0] == 4  # 3 from before + 1 from this get_cached


def test_get_stats(monkeypatch, tmp_path):
    """Stats returns correct counts."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    store("https://www.tiktok.com/@user/video/1", "tiktok", "id1", "video", "V1", 1.0)
    store("https://www.tiktok.com/@user/video/2", "tiktok", "id2", "video", "V2", 2.0)

    stats = get_stats()
    assert stats["total_entries"] == 2
    assert stats["total_size_mb"] == 3.0


def test_get_stats_empty_cache(monkeypatch, tmp_path):
    """Stats on empty cache returns zeros."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    stats = get_stats()
    assert stats["total_entries"] == 0
    assert stats["total_size_mb"] == 0


def test_cleanup_older_than(monkeypatch, tmp_path):
    """Cleanup removes entries older than specified days."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    conn = cache._get_db()
    conn.execute("""
        INSERT INTO media_cache (cache_key, file_id, media_type, created_at)
        VALUES ('old:key', 'old_id', 'video', datetime('now', '-31 days'))
    """)
    conn.execute("""
        INSERT INTO media_cache (cache_key, file_id, media_type, created_at)
        VALUES ('new:key', 'new_id', 'video', datetime('now'))
    """)
    conn.commit()

    removed = cleanup_older_than(30)
    assert removed == 1

    stats = get_stats()
    assert stats["total_entries"] == 1


def test_cleanup_older_than_removes_nothing(monkeypatch, tmp_path):
    """Cleanup with no old entries removes nothing."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    store("https://www.tiktok.com/@user/video/1", "tiktok", "id1", "video", "V1", 1.0)

    removed = cleanup_older_than(30)
    assert removed == 0

    stats = get_stats()
    assert stats["total_entries"] == 1


def test_purge_videos_removes_only_video_rows(monkeypatch, tmp_path):
    """One-off post-fix purge: video rows go (codec unknowable), audio/photo stay."""
    monkeypatch.setenv("CACHE_DIR", str(tmp_path))
    import cache
    cache._db_path = None
    cache._conn = None

    store("https://www.tiktok.com/@user/video/1111111111111", "tiktok", "vid_id", "video", "V", 1.0)
    store("https://www.tiktok.com/@user/video/2222222222222", "tiktok", "aud_id", "audio", "A", 1.0, None, "audio")
    store("https://www.instagram.com/p/ABC/", "instagram", "pic_id", "photo", "P", 0.5)

    assert purge_videos() == 1
    assert get_cached("https://www.tiktok.com/@user/video/1111111111111", "tiktok") is None
    assert get_cached("https://www.tiktok.com/@user/video/2222222222222", "tiktok", None, "audio") is not None
    assert get_cached("https://www.instagram.com/p/ABC/", "instagram") is not None


def test_resolve_tiktok_redirect_success():
    """Redirect resolution extracts video ID from final URL."""
    clear_redirect_cache()
    mock_response = MagicMock()
    mock_response.url = "https://www.tiktok.com/@user/video/7634892654269959446"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.return_value = mock_response

        result = _resolve_tiktok_redirect("https://vt.tiktok.com/ZSQqy1R4y/")
        assert result == "7634892654269959446"

    clear_redirect_cache()


def test_resolve_tiktok_redirect_failure():
    """Redirect resolution returns None on HTTP error."""
    clear_redirect_cache()

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.side_effect = httpx.RequestError("Connection failed")

        result = _resolve_tiktok_redirect("https://vt.tiktok.com/ZSQqy1R4y/")
        assert result is None

    clear_redirect_cache()


def test_resolve_tiktok_redirect_non_tiktok_final_url():
    """Redirect resolution returns None when final URL is not TikTok."""
    clear_redirect_cache()
    mock_response = MagicMock()
    mock_response.url = "https://example.com/some-page"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.return_value = mock_response

        result = _resolve_tiktok_redirect("https://vt.tiktok.com/ZSQqy1R4y/")
        assert result is None

    clear_redirect_cache()


def test_resolve_tiktok_redirect_caches_result():
    """Redirect resolution caches results in memory."""
    clear_redirect_cache()
    mock_response = MagicMock()
    mock_response.url = "https://www.tiktok.com/@user/video/7634892654269959446"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.return_value = mock_response

        # First call
        result1 = _resolve_tiktok_redirect("https://vt.tiktok.com/ZSQqy1R4y/")
        # Second call (should use cache, not make HTTP request)
        result2 = _resolve_tiktok_redirect("https://vt.tiktok.com/ZSQqy1R4y/")

        assert result1 == result2 == "7634892654269959446"
        # head should only be called once
        assert mock_client.head.call_count == 1

    clear_redirect_cache()


def test_url_hash_deterministic():
    """URL hash is deterministic."""
    url = "https://vt.tiktok.com/ZSQqy1R4y/"
    hash1 = _url_hash(url)
    hash2 = _url_hash(url)
    assert hash1 == hash2
    assert len(hash1) == 12


def test_url_hash_different_for_different_urls():
    """Different URLs produce different hashes."""
    url1 = "https://vt.tiktok.com/ZSQqy1R4y/"
    url2 = "https://vt.tiktok.com/ZS4YCMwhv/"
    assert _url_hash(url1) != _url_hash(url2)


def test_get_cache_key_tiktok_short_url_with_redirect(monkeypatch):
    """TikTok short URL uses redirect resolution when available."""
    clear_redirect_cache()
    mock_response = MagicMock()
    mock_response.url = "https://www.tiktok.com/@user/video/7634892654269959446"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.return_value = mock_response

        key = _get_cache_key("https://vt.tiktok.com/ZSQqy1R4y/", "tiktok")
        assert key == "tiktok:7634892654269959446"

    clear_redirect_cache()


def test_get_cache_key_tiktok_short_url_redirect_fallback_to_hash():
    """TikTok short URL falls back to hash when redirect fails."""
    clear_redirect_cache()

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.side_effect = httpx.RequestError("Connection failed")

        key = _get_cache_key("https://vt.tiktok.com/ZSQqy1R4y/", "tiktok")
        assert key is not None
        assert key.startswith("tiktok:")
        # Should be a hash-based key
        assert len(key) == 19  # "tiktok:" + 12 char hash

    clear_redirect_cache()


def test_get_cache_key_tiktok_metadata_takes_precedence_over_redirect():
    """Metadata ID takes precedence over redirect resolution."""
    clear_redirect_cache()
    mock_response = MagicMock()
    mock_response.url = "https://www.tiktok.com/@user/video/7634892654269959446"

    with patch("cache.httpx.Client") as mock_client:
        mock_client.return_value.__enter__ = MagicMock(return_value=mock_client)
        mock_client.return_value.__exit__ = MagicMock(return_value=False)
        mock_client.head.return_value = mock_response

        metadata = {"id": "9999999999999999999", "title": "test"}
        key = _get_cache_key("https://vt.tiktok.com/ZSQqy1R4y/", "tiktok", metadata)
        # Metadata should take precedence
        assert key == "tiktok:9999999999999999999"
        # head should NOT be called (metadata was sufficient)
        assert mock_client.head.call_count == 0

    clear_redirect_cache()
