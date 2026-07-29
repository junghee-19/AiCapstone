"""라즈베리파이 로컬 라벨링 이미지 API."""

from __future__ import annotations

import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from runtime.dataset_capture import LABEL_CAPTURE_DIR, capture_labeling_images
from runtime.inspection_control import _trigger_lock

router = APIRouter(prefix="/edge/dataset", tags=["Edge Dataset"])
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class ArchiveRequest(BaseModel):
    files: list[str] = Field(default_factory=list, max_length=200)


def _all_images() -> list[Path]:
    LABEL_CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
    return [
        path for path in LABEL_CAPTURE_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    ]


def _safe_image(relative_name: str) -> Path:
    if not relative_name or Path(relative_name).is_absolute():
        raise HTTPException(status_code=400, detail="잘못된 파일 경로입니다.")
    target = (LABEL_CAPTURE_DIR / relative_name).resolve()
    if LABEL_CAPTURE_DIR not in target.parents:
        raise HTTPException(status_code=400, detail="허용되지 않은 파일 경로입니다.")
    if not target.is_file() or target.suffix.lower() not in SUPPORTED_SUFFIXES:
        raise HTTPException(status_code=404, detail="이미지를 찾을 수 없습니다.")
    return target


def _item(path: Path) -> dict:
    stat = path.stat()
    relative = path.relative_to(LABEL_CAPTURE_DIR).as_posix()
    return {
        "name": relative,
        "filename": path.name,
        "sizeBytes": stat.st_size,
        "createdAt": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "downloadUrl": f"/edge/dataset/images/{relative}",
    }


@router.post("/capture")
async def capture(
    count: int = Query(1, ge=1, le=200),
    interval: float = Query(3.0, ge=0.1, le=60.0),
) -> dict:
    async with _trigger_lock:
        return await capture_labeling_images(count=count, interval_seconds=interval)


@router.get("/images")
async def list_images(
    order: Literal["asc", "desc"] = "desc",
    from_date: datetime | None = Query(None, alias="from"),
    to_date: datetime | None = Query(None, alias="to"),
) -> list[dict]:
    images = _all_images()
    if from_date is not None:
        images = [path for path in images if path.stat().st_mtime >= from_date.timestamp()]
    if to_date is not None:
        images = [path for path in images if path.stat().st_mtime <= to_date.timestamp()]
    images.sort(key=lambda path: path.stat().st_mtime, reverse=order == "desc")
    return [_item(path) for path in images]


@router.get("/images/{relative_name:path}")
async def download_image(relative_name: str) -> FileResponse:
    path = _safe_image(relative_name)
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@router.delete("/images/{relative_name:path}", status_code=204)
async def delete_image(relative_name: str) -> Response:
    path = _safe_image(relative_name)
    path.unlink()
    parent = path.parent
    if parent != LABEL_CAPTURE_DIR and not any(parent.iterdir()):
        parent.rmdir()
    return Response(status_code=204)


@router.post("/archive")
async def download_archive(request: ArchiveRequest) -> StreamingResponse:
    if not request.files:
        raise HTTPException(status_code=400, detail="다운로드할 이미지를 선택해 주세요.")
    paths = [_safe_image(name) for name in dict.fromkeys(request.files)]
    buffer = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in paths:
            archive.write(path, arcname=path.relative_to(LABEL_CAPTURE_DIR).as_posix())
    filename = f"label-images-{datetime.now():%Y%m%d_%H%M%S}.zip"
    buffer.seek(0)

    def stream():
        try:
            while chunk := buffer.read(1024 * 1024):
                yield chunk
        finally:
            buffer.close()

    return StreamingResponse(
        stream(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
