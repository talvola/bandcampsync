from .config import VERSION as version
from .logger import get_logger
from .sync import Syncer
from .report import generate_report


log = get_logger("init")

__all__ = ["version", "do_sync", "generate_report", "Syncer"]


def do_sync(
    cookies,
    dir_path,
    media_format,
    temp_dir_root,
    ign_file_path,
    ign_patterns,
    notify_url,
    concurrency=1,
    max_retries=3,
    retry_wait=5,
    skip_item_index=False,
    sync_ignore_file=False,
    dir_format="artist-album",
    growth_file=None,
    track_counts=None,
):
    syncer = Syncer(
        cookies,
        dir_path,
        media_format,
        temp_dir_root,
        ign_file_path,
        ign_patterns,
        notify_url,
        concurrency,
        max_retries,
        retry_wait,
        skip_item_index,
        sync_ignore_file,
        dir_format,
    )

    if growth_file:
        # After the sync and never fatal to it: the downloads are done and recorded.
        try:
            # Imported here so `python -m bandcampsync.growth` does not load it twice.
            from .growth import write_candidates

            write_candidates(
                syncer.bandcamp.purchases,
                syncer.local_media,
                syncer.ignores,
                dir_format,
                growth_file,
                counts=track_counts,
            )
        except Exception as e:
            log.warning(f"Growth check failed, the sync itself is fine: {e!r}")

    return True
