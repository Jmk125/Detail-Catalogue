from __future__ import annotations

import logging
import os
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

from .database import connect, utc_now
from .detector import detect_candidate_detail_boxes
from .pdf_tools import render_pdf_page
from .settings import get_settings
from .storage import cancel_background_work, process_all_pending_ai_jobs, project_dir, update_page_failed, update_page_ready

logger = logging.getLogger(__name__)

_PROCESSOR = ThreadPoolExecutor(max_workers=int(os.getenv("DETAIL_PROCESSING_WORKERS", "1")))
_CANCEL_REQUESTED = Event()
_FUTURES_LOCK = Lock()
_PROCESSING_FUTURES: set[Future] = set()


def _track_future(future: Future) -> None:
    with _FUTURES_LOCK:
        _PROCESSING_FUTURES.add(future)
    future.add_done_callback(_untrack_future)


def _untrack_future(future: Future) -> None:
    with _FUTURES_LOCK:
        _PROCESSING_FUTURES.discard(future)


def enqueue_project_processing(project_id: str) -> None:
    _CANCEL_REQUESTED.clear()
    _track_future(_PROCESSOR.submit(process_project_pages, project_id))


def request_background_cancel() -> dict:
    """Cancel queued background work and ask active workers to stop at the next safe checkpoint."""
    _CANCEL_REQUESTED.set()
    canceled_futures = 0
    with _FUTURES_LOCK:
        for future in list(_PROCESSING_FUTURES):
            if future.cancel():
                canceled_futures += 1
    counts = cancel_background_work()
    return {**counts, "canceled_futures": canceled_futures}


def recover_stalled_processing() -> None:
    """Re-queue processing for projects left with pending/processing pages after a crash or restart."""
    with connect() as conn:
        conn.execute("UPDATE pages SET status='pending', updated_at=? WHERE status='processing'", (utc_now(),))
        conn.execute("UPDATE ai_jobs SET status='pending', updated_at=? WHERE status='running'", (utc_now(),))
        conn.execute("UPDATE details SET ai_status='pending', updated_at=? WHERE ai_status='running'", (utc_now(),))
        project_ids = [
            row["project_id"]
            for row in conn.execute("SELECT DISTINCT project_id FROM pages WHERE status='pending'")
        ]
    for project_id in project_ids:
        enqueue_project_processing(project_id)
    if project_ids:
        _track_future(_PROCESSOR.submit(process_all_pending_ai_jobs))


def process_project_pages(project_id: str) -> None:
    settings = get_settings()
    with connect() as conn:
        pages = conn.execute(
            """
            SELECT pages.id, pages.global_index, pages.source_page_index, source_files.storage_path
            FROM pages JOIN source_files ON source_files.id = pages.source_file_id
            WHERE pages.project_id=? AND pages.status='pending'
            ORDER BY pages.global_index
            """,
            (project_id,),
        ).fetchall()
    for page in pages:
        if _CANCEL_REQUESTED.is_set():
            update_page_failed(page["id"], "Cancelled by user before processing started.")
            continue
        try:
            with connect() as conn:
                conn.execute("UPDATE pages SET status='processing', updated_at=? WHERE id=?", (utc_now(), page["id"]))
            pdir = project_dir(project_id)
            pdf_path = pdir / page["storage_path"]
            output_stem = f"page_{page['global_index'] + 1:04d}"
            info = render_pdf_page(pdf_path, pdir / "pages", page["source_page_index"], output_stem, zoom=settings.render_zoom)
            image_rel = f"pages/{Path(info['image_path']).name}"
            image_path = pdir / image_rel
            print(
                f"[detail-detect] project={project_id} page={page['global_index'] + 1} "
                f"image={image_rel} starting",
                flush=True,
            )
            if _CANCEL_REQUESTED.is_set():
                update_page_failed(page["id"], "Cancelled by user before detail detection started.")
                continue
            boxes = detect_candidate_detail_boxes(
                image_path,
                pdf_path=pdf_path,
                source_page_index=page["source_page_index"],
                zoom=settings.render_zoom,
                page_size=(info["width"], info["height"]),
            )
            print(
                f"[detail-detect] project={project_id} page={page['global_index'] + 1} "
                f"boxes={len(boxes)} image={image_rel}",
                flush=True,
            )
            if _CANCEL_REQUESTED.is_set():
                update_page_failed(page["id"], "Cancelled by user after detail detection finished.")
                continue
            update_page_ready(page["id"], image_rel, info, boxes)
        except Exception as exc:  # durable per-page failure lets rest of batch continue
            logger.exception("Failed to process project %s page %s", project_id, page["id"])
            update_page_failed(page["id"], str(exc))
    with connect() as conn:
        remaining = conn.execute(
            "SELECT count(*) AS c FROM pages WHERE project_id=? AND status IN ('pending', 'processing')",
            (project_id,),
        ).fetchone()["c"]
        conn.execute("UPDATE projects SET status=? WHERE id=?", ("ready" if remaining == 0 else "processing", project_id))
