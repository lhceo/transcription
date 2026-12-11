"""文字起こし関連の HTTP ルート。

Phase 3 ではアップロード受付と履歴表示までを実装する。
AssemblyAI への送信・結果取得は Phase 4 で追加する。
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, selectinload

from backend.auth.dependencies import CurrentUser
from backend.config import APP_VERSION, load_settings
from backend.db import get_db
from backend.db.models import Person, Project, ProjectMember, ProjectVocabulary, Segment, Speaker, SpeakerHistory, Transcript, TranscriptShare, TranscriptVocabulary, User, UserVocabulary
from backend.transcribe.constants import ALLOWED_EXTENSIONS, MAX_UPLOAD_BYTES, MEDIA_TYPES
from backend.transcribe.cost import (
    get_anthropic_balance_summary,
    get_cost_summary,
    next_month_start_jst_text,
    will_exceed_limit,
)
from backend.transcribe.eta import compute_eta_text
from backend.transcribe.display import has_stored_audio, transcript_display_name
from backend.transcribe.mailer import send_share_notification
from backend.transcribe.retention import expiry_status
from backend.transcribe.storage import (
    UploadTooLargeError,
    _UPLOADS_DIR,
    delete_stored_audio,
    find_stored_audio,
    save_upload_to_tmp,
)
from backend.transcribe.storage_usage import (
    get_summary as get_storage_summary,
    would_exceed_hard_limit,
)
from backend.transcribe.tasks import process_transcript
from backend.transcribe.audio_merge import merge_audio_files

logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=_TEMPLATES_DIR)
templates.env.globals["eta_text"] = compute_eta_text
templates.env.globals["display_name"] = transcript_display_name
templates.env.globals["has_audio"] = has_stored_audio
templates.env.globals["expiry_status"] = expiry_status
templates.env.globals["storage_usage"] = get_storage_summary
templates.env.globals["cost_usage"] = get_cost_summary
templates.env.globals["anthropic_balance"] = get_anthropic_balance_summary

router = APIRouter()


# ── pickup_suggestions パース ──────────────────────────────────────────────────

def _parse_pickup_suggestions(raw: str | None) -> tuple[list, list]:
    """pickup_suggestions JSONをパースして (words, clusters) を返す。後方互換あり。"""
    if not raw:
        return [], []
    try:
        import json as _json
        data = _json.loads(raw)
        if isinstance(data, list):
            return data, []  # 旧フォーマット（リストは words として扱う）
        return data.get("words", []), data.get("clusters", [])
    except Exception:
        return [], []


# ── バックグラウンドタスク エラーロギング ─────────────────────────────────────

def _reading_to_from_list(reading: str) -> list[str]:
    """読み欄を分割して custom_spelling の from リストを返す。
    改行・カンマ・読点のいずれで区切っても OK。
    例: "えのさん\nえんさん" → ["えのさん", "えんさん"]
    """
    import re as _re
    parts = [p.strip() for p in _re.split(r'[\n,、]', reading) if p.strip()]
    return parts if parts else [reading]


def _log_task_error(task: asyncio.Task) -> None:
    """create_task() の done callback。例外が握りつぶされないようにログへ記録する。"""
    if not task.cancelled() and task.exception():
        logger.error(
            "バックグラウンドタスクが失敗しました: %s",
            task.exception(),
            exc_info=task.exception(),
        )


# ── アクセス制御ヘルパー ────────────────────────────────────────────────────

def _is_owner(transcript: Transcript, user_id: int) -> bool:
    return transcript.user_id == user_id


def _can_access(transcript: Transcript, user_id: int, db: Session) -> bool:
    """オーナーまたは共有されたユーザーならアクセス可。副作用なし。"""
    if _is_owner(transcript, user_id):
        return True
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript.id,
            TranscriptShare.shared_with_user_id == user_id,
        )
    )
    return share is not None


def _ensure_accepted(transcript_id: int, user_id: int, db: Session) -> None:
    """共有ユーザーの初回訪問時に invited → accepted に昇格させる。
    transcript_detail ルートのみから呼ぶ（GET の副作用を集約）。
    """
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == user_id,
        )
    )
    if share and share.status == "invited":
        share.status = "accepted"
        db.commit()


def _require_transcript_access(
    transcript: "Transcript | None",
    user: dict,
    db: Session,
    *,
    require_not_deleted: bool = True,
) -> tuple[bool, bool]:
    """アクセス権を検証し (is_owner, is_admin) を返す。

    失敗時は HTTPException(404) を raise する。
    is_admin=True のユーザーは所有者チェックをバイパスする。
    """
    from backend.config import load_settings
    settings = load_settings()
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if require_not_deleted and transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not is_admin and not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    is_owner = _is_owner(transcript, user["id"]) or is_admin
    return is_owner, is_admin


def _get_share(transcript_id: int, user_id: int, db: Session) -> "TranscriptShare | None":
    """非オーナーの共有レコードを返す。オーナーは None。"""
    return db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == user_id,
        )
    )


class ShareBody(BaseModel):
    shared_with_user_id: int
    can_edit_segments: bool = True
    can_edit_meeting_info: bool = True
    can_polish: bool = False


class SharePermissionBody(BaseModel):
    can_edit_segments: bool | None = None
    can_edit_meeting_info: bool | None = None
    can_polish: bool | None = None


# ── 共有 API ─────────────────────────────────────────────────────────────────

@router.get("/api/transcripts/{transcript_id}/shares")
async def list_shares(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """共有先ユーザー一覧を返す（オーナーのみ）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _is_owner(transcript, user["id"]) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    shares = db.scalars(
        select(TranscriptShare)
        .where(TranscriptShare.transcript_id == transcript_id)
    ).all()
    return JSONResponse([
        {
            "user_id": s.shared_with_user_id,
            "name": s.shared_with.name,
            "email": s.shared_with.email,
            "picture_url": s.shared_with.picture_url,
            "status": s.status,
            "can_edit_segments": s.can_edit_segments,
            "can_edit_meeting_info": s.can_edit_meeting_info,
            "can_polish": s.can_polish,
        }
        for s in shares
    ])


@router.post("/api/transcripts/{transcript_id}/shares", status_code=201)
async def add_share(
    request: Request,
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ShareBody,
) -> JSONResponse:
    """共有先を追加する（オーナーのみ）。追加後に招待メールを送信する。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _is_owner(transcript, user["id"]) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if body.shared_with_user_id == user["id"]:
        raise HTTPException(status_code=400, detail="自分自身には共有できません")
    target = db.get(User, body.shared_with_user_id)
    if target is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    existing = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == body.shared_with_user_id,
        )
    )
    if existing:
        return JSONResponse({"ok": True, "already": True})
    share = TranscriptShare(
        transcript_id=transcript_id,
        shared_with_user_id=body.shared_with_user_id,
        status="invited",
        can_edit_segments=body.can_edit_segments,
        can_edit_meeting_info=body.can_edit_meeting_info,
        can_polish=body.can_polish,
    )
    db.add(share)
    db.commit()

    # 招待メール送信（fire-and-forget）
    settings = load_settings()
    base_url = str(request.base_url).rstrip("/")
    _share_task = asyncio.create_task(send_share_notification(
        smtp_user=settings.smtp_user,
        smtp_password=settings.smtp_password,
        to_email=target.email,
        to_name=target.name,
        sharer_name=user["name"],
        transcript_title=transcript_display_name(transcript),
        transcript_url=f"{base_url}/transcripts/{transcript_id}",
    ))
    _share_task.add_done_callback(_log_task_error)

    return JSONResponse({"ok": True, "name": target.name}, status_code=201)


@router.delete("/api/transcripts/{transcript_id}/shares/{target_user_id}")
async def remove_share(
    transcript_id: int,
    target_user_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """共有を解除する（オーナーのみ）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _is_owner(transcript, user["id"]) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == target_user_id,
        )
    )
    if share:
        db.delete(share)
        db.commit()
    return JSONResponse({"ok": True})


@router.patch("/api/transcripts/{transcript_id}/shares/{target_user_id}")
async def update_share_permissions(
    transcript_id: int,
    target_user_id: int,
    body: SharePermissionBody,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """共有権限を更新する（オーナーのみ）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _is_owner(transcript, user["id"]) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == target_user_id,
        )
    )
    if share is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if body.can_edit_segments is not None:
        share.can_edit_segments = body.can_edit_segments
    if body.can_edit_meeting_info is not None:
        share.can_edit_meeting_info = body.can_edit_meeting_info
    if body.can_polish is not None:
        share.can_polish = body.can_polish
    db.commit()
    return JSONResponse({
        "ok": True,
        "can_edit_segments": share.can_edit_segments,
        "can_edit_meeting_info": share.can_edit_meeting_info,
        "can_polish": share.can_polish,
    })


@router.get("/api/users")
async def list_users(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """共有先選択用のユーザー一覧（自分以外・テストゲスト除外）。"""
    users = db.scalars(
        select(User)
        .where(User.id != user["id"])
        .where(~User.email.like('%@test.noto'))
        .order_by(User.name)
    ).all()
    return JSONResponse([{"id": u.id, "name": u.name, "email": u.email} for u in users])


@router.get("/api/invitations/new")
async def new_invitations(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    since: float = Query(0),
) -> JSONResponse:
    """since（Unix ミリ秒）以降に自分宛に届いた招待を返す。ダッシュボードのポーリング用。"""
    from datetime import datetime, timezone, timedelta
    # since=0（未指定）の場合は直近24時間のみ返す（全件返しを防ぐ）
    since_dt = datetime.fromtimestamp(since / 1000.0, tz=timezone.utc)
    min_dt = datetime.now(timezone.utc) - timedelta(hours=24)
    if since_dt < min_dt:
        since_dt = min_dt

    shares = db.scalars(
        select(TranscriptShare)
        .where(
            TranscriptShare.shared_with_user_id == user["id"],
            TranscriptShare.created_at > since_dt,
        )
        .order_by(TranscriptShare.created_at.desc())
        .options(
            selectinload(TranscriptShare.transcript).selectinload(Transcript.user)
        )
    ).all()

    result = []
    for s in shares:
        if not s.transcript or s.transcript.deleted_at is not None:
            continue
        result.append({
            "transcript_id": s.transcript_id,
            "title": s.transcript.title or s.transcript.original_filename,
            "sharer_name": s.transcript.user.name if s.transcript.user else "ユーザー",
            "created_at_ms": int(s.created_at.timestamp() * 1000),
        })
    return JSONResponse(result)



@router.post("/api/transcripts", status_code=status.HTTP_201_CREATED)
async def create_transcript(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    file: UploadFile = File(...),
    model_tier: str = Form("best"),
    audio_duration_seconds: str | None = Form(None),
    speakers_expected: str | None = Form(None),
    word_boost: str | None = Form(None),
    project_id: str | None = Form(None),
    meeting_date: str | None = Form(None),
    meeting_location: str | None = Form(None),
    meeting_purpose: str | None = Form(None),
    meeting_agenda: str | None = Form(None),
) -> HTMLResponse:
    """音声ファイルをアップロードし、ジョブを作成する。

    Phase 3 ではここで処理は止まる（AssemblyAI 送信は Phase 4）。
    レスポンスは HTMX の swap 用 HTML 断片。

    `audio_duration_seconds` はクライアント側で `<audio>`/`<video>` の
    metadata から読み取った概算値（任意）。処理時間目安の表示に使う。
    AssemblyAI 完了時に正確な値で上書きされる。
    """
    # ──── 入力バリデーション ────────────────────────────────────────────────
    if model_tier not in {"best", "nano"}:
        raise HTTPException(
            status_code=400, detail={"code": "INVALID_MODEL_TIER", "message": "モデル指定が不正です"}
        )

    if not file.filename:
        raise HTTPException(
            status_code=400, detail={"code": "INVALID_FILE", "message": "ファイル名がありません"}
        )

    suffix = Path(file.filename).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail={
                "code": "INVALID_FILE_FORMAT",
                "message": (
                    "対応していないファイル形式です。"
                    "mp3 / mp4 / m4a / wav / mov をご利用ください。"
                ),
            },
        )

    # クライアント側で読み取った音声長を解釈する（信頼境界の外なので
    # 現実的な範囲 0 < x <= 6時間 にクランプ）。コスト上限チェックと
    # DB 保存の両方で使う。
    parsed_duration: float | None = None
    if audio_duration_seconds:
        try:
            d = float(audio_duration_seconds)
            if 0 < d <= 6 * 3600:
                parsed_duration = d
        except (TypeError, ValueError):
            pass

    parsed_speakers: int | None = None
    if speakers_expected:
        try:
            n = int(speakers_expected)
            if 2 <= n <= 10:
                parsed_speakers = n
        except (TypeError, ValueError):
            pass

    user_word_boost: list[str] = []
    if word_boost and word_boost.strip():
        import re as _re
        user_word_boost = [w.strip() for w in _re.split(r'[\n,]', word_boost) if w.strip()]

    parsed_project_id: int | None = None
    if project_id:
        try:
            _pid = int(project_id)
            _proj = db.get(Project, _pid)
            if _proj is None or _proj.created_by_user_id != user["id"]:
                raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "このプロジェクトにアクセスできません"})
            parsed_project_id = _pid
        except HTTPException:
            raise
        except (TypeError, ValueError):
            pass

    # ──── 月次コスト上限チェック ────────────────────────────────────────────
    settings = load_settings()
    if settings.monthly_cost_limit_yen > 0:
        exceeded, _estimate, current = will_exceed_limit(
            db,
            parsed_duration,
            model_tier,
            settings.monthly_cost_limit_yen,
        )
        if exceeded:
            reset_text = next_month_start_jst_text()
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "MONTHLY_BUDGET_EXCEEDED",
                    "message": (
                        f"今月の文字起こし予算 (¥{settings.monthly_cost_limit_yen:,}) "
                        f"に達したため、新規のアップロードを停止しています。"
                        f"次の月初 ({reset_text}) にリセットされます。"
                        f"早めにご利用が必要な場合は管理者にご相談ください。"
                        f"（今月の利用額: ¥{current:,}）"
                    ),
                },
            )

    # ──── ストレージ容量チェック (v1.0.2) ──────────────────────────────────
    # Content-Length が分かれば受信開始前に拒否できる。これでアップロード
    # 時間を浪費せずに済む。クライアント側でも予防警告するが、最終的な
    # 安全網はここ。
    incoming_size = file.size if file.size is not None else 0
    if incoming_size > 0 and would_exceed_hard_limit(incoming_size):
        usage = get_storage_summary()
        raise HTTPException(
            status_code=413,
            detail={
                "code": "STORAGE_HARD_LIMIT_EXCEEDED",
                "message": (
                    f"ストレージが満杯です ({usage.used_pretty} / {usage.limit_pretty})。"
                    f"古い文字起こしを削除してから再度アップロードしてください。"
                ),
                "usage": {
                    "used_bytes": usage.used_bytes,
                    "limit_bytes": usage.limit_bytes,
                    "percent": usage.percent,
                },
            },
        )

    # ──── ファイル保存 ─────────────────────────────────────────────────────
    try:
        save_path, size_bytes = await save_upload_to_tmp(file, max_bytes=MAX_UPLOAD_BYTES)
    except UploadTooLargeError:
        raise HTTPException(
            status_code=413,
            detail={
                "code": "FILE_TOO_LARGE",
                "message": "ファイルサイズが 2GB を超えています。",
            },
        )
    except Exception as exc:
        logger.exception("ファイル一時保存に失敗: %s", exc)
        raise HTTPException(
            status_code=500,
            detail={
                "code": "FILE_SAVE_ERROR",
                "message": f"ファイル保存に失敗しました ({type(exc).__name__}): {exc}",
            },
        )

    # 受信完了後にもう一度ストレージ容量を確認する。受信中に他ユーザーの
    # アップロードが完了して上限を超えるレース状態を吸収する。超過時は
    # 保存した tmp を掃除して 413 を返す。
    if would_exceed_hard_limit(size_bytes):
        try:
            save_path.unlink(missing_ok=True)
            cleanup_dir = save_path.parent
            if cleanup_dir.exists():
                import shutil
                shutil.rmtree(cleanup_dir, ignore_errors=True)
        except Exception:
            logger.exception("容量超過の保存ファイル掃除失敗")
        usage = get_storage_summary()
        raise HTTPException(
            status_code=413,
            detail={
                "code": "STORAGE_HARD_LIMIT_EXCEEDED",
                "message": (
                    f"ストレージが満杯です ({usage.used_pretty} / {usage.limit_pretty})。"
                    f"古い文字起こしを削除してから再度アップロードしてください。"
                ),
                "usage": {
                    "used_bytes": usage.used_bytes,
                    "limit_bytes": usage.limit_bytes,
                    "percent": usage.percent,
                },
            },
        )

    # ──── DB レコード作成 ──────────────────────────────────────────────────
    # AssemblyAI 未設定の時は uploaded（処理されない）、設定済なら processing
    initial_status = "processing" if settings.has_assemblyai else "uploaded"

    try:
        from datetime import datetime as _dt
        parsed_meeting_date: datetime | None = None
        if meeting_date and meeting_date.strip():
            try:
                parsed_meeting_date = _dt.fromisoformat(meeting_date.strip())
            except ValueError:
                pass

        transcript = Transcript(
            user_id=user["id"],
            original_filename=file.filename,
            file_size_bytes=size_bytes,
            audio_duration_seconds=parsed_duration,
            status=initial_status,
            model_tier=model_tier,
            language="ja",
            created_at=datetime.now(timezone.utc),
            project_id=parsed_project_id,
            meeting_date=parsed_meeting_date,
            meeting_location=meeting_location.strip() if meeting_location else None,
            meeting_purpose=meeting_purpose.strip() if meeting_purpose else None,
            meeting_agenda=meeting_agenda.strip() if meeting_agenda else None,
        )
        db.add(transcript)
        db.commit()
        db.refresh(transcript)
    except Exception as exc:
        logger.exception("DB レコード作成に失敗: %s", exc)
        raise HTTPException(
            status_code=500,
            detail={
                "code": "DB_ERROR",
                "message": f"データベースエラーが発生しました ({type(exc).__name__}): {exc}",
            },
        )

    logger.info(
        "Transcript レコード作成: id=%s user_id=%s filename=%s size=%s tier=%s status=%s",
        transcript.id,
        user["id"],
        file.filename,
        size_bytes,
        model_tier,
        initial_status,
    )

    # ──── word_boost と custom_spelling を自動収集 ────────────────────────
    # ユーザー入力語 → 常用語辞書 → PJT固有名詞辞書 → People台帳の名前 の順でマージし上限50語
    auto_boost: list[str] = []
    auto_custom_spelling: list[dict] = []
    # 常用語辞書（ユーザー全体）
    user_vocab_rows = list(db.scalars(
        select(UserVocabulary).where(UserVocabulary.user_id == user["id"])
    ))
    for v in user_vocab_rows:
        if v.word:
            auto_boost.append(v.word)
        if v.reading and v.word:
            auto_custom_spelling.append({"from": _reading_to_from_list(v.reading), "to": v.word})
    vocab_rows: list = []
    if parsed_project_id:
        vocab_rows = list(db.scalars(
            select(ProjectVocabulary).where(ProjectVocabulary.project_id == parsed_project_id)
        ))
        for v in vocab_rows:
            if v.word:
                auto_boost.append(v.word)
            if v.reading and v.word:
                auto_custom_spelling.append({"from": _reading_to_from_list(v.reading), "to": v.word})
    people_names = list(db.scalars(
        select(Person.name).where(Person.owner_user_id == user["id"])
    ))
    auto_boost.extend(people_names)

    merged = list(dict.fromkeys(user_word_boost + auto_boost))  # 重複排除・順序保持
    if len(merged) > 50:
        logger.warning("word_boost が50語を超えるため先頭50語に切り詰めます (total=%s)", len(merged))
    parsed_word_boost = merged[:50] if merged else None
    parsed_custom_spelling = auto_custom_spelling if auto_custom_spelling else None

    logger.info(
        "word_boost 自動補完: user=%s user_vocab=%s pjt_vocab=%s people=%s total=%s custom_spelling=%s",
        len(user_word_boost), len(user_vocab_rows), len(vocab_rows), len(people_names),
        len(merged), len(auto_custom_spelling),
    )

    # ──── バックグラウンドで文字起こしを開始 ───────────────────────────
    if settings.has_assemblyai:
        # asyncio.create_task で fire-and-forget。
        # レスポンスが返った後も event loop 上で動き続ける。
        _process_task = asyncio.create_task(process_transcript(transcript.id, save_path, speakers_expected=parsed_speakers, word_boost=parsed_word_boost, custom_spelling=parsed_custom_spelling))
        _process_task.add_done_callback(_log_task_error)
    else:
        logger.warning(
            "ASSEMBLYAI_API_KEY 未設定のため、ジョブ %s は uploaded 状態のままです",
            transcript.id,
        )

    # ──── レスポンス（HTMX で履歴行を append する HTML 断片） ───────────
    try:
        return templates.TemplateResponse(
            request,
            "_transcript_row.html",
            {"transcript": transcript},
        )
    except Exception as exc:
        logger.exception("テンプレート描画に失敗: transcript_id=%s %s", transcript.id, exc)
        raise HTTPException(
            status_code=500,
            detail={
                "code": "TEMPLATE_ERROR",
                "message": f"レスポンス生成に失敗しました ({type(exc).__name__}): {exc}",
            },
        )


@router.post("/api/transcripts/multi", response_class=HTMLResponse)
async def create_transcript_multi(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    files: list[UploadFile] = File(...),
    model_tier: str = Form("best"),
    audio_duration_seconds: str | None = Form(None),
    speakers_expected: str | None = Form(None),
    word_boost: str | None = Form(None),
    project_id: str | None = Form(None),
    meeting_date: str | None = Form(None),
    meeting_location: str | None = Form(None),
    meeting_purpose: str | None = Form(None),
    meeting_agenda: str | None = Form(None),
    title: str | None = Form(None),
) -> HTMLResponse:
    """複数の音声ファイルを受け取り、ffmpeg で結合してから 1 件として処理する。

    ※ 元ファイルはサーバーに保存されません。結合後のファイルのみ保存されます。
    """
    import shutil

    if not files or len(files) < 1:
        raise HTTPException(status_code=400, detail={"code": "NO_FILES", "message": "ファイルがありません"})

    if model_tier not in {"best", "nano"}:
        raise HTTPException(status_code=400, detail={"code": "INVALID_MODEL_TIER", "message": "モデル指定が不正です"})

    # 各ファイルの拡張子チェック
    for f in files:
        if not f.filename:
            raise HTTPException(status_code=400, detail={"code": "INVALID_FILE", "message": "ファイル名がありません"})
        suffix = Path(f.filename).suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=415,
                detail={"code": "INVALID_FILE_FORMAT", "message": f"{f.filename}: 対応していないファイル形式です。mp3 / mp4 / m4a / wav / mov をご利用ください。"},
            )

    parsed_duration: float | None = None
    if audio_duration_seconds:
        try:
            d = float(audio_duration_seconds)
            if 0 < d <= 6 * 3600:
                parsed_duration = d
        except (TypeError, ValueError):
            pass

    parsed_speakers: int | None = None
    if speakers_expected:
        try:
            n = int(speakers_expected)
            if 2 <= n <= 10:
                parsed_speakers = n
        except (TypeError, ValueError):
            pass

    user_word_boost: list[str] = []
    if word_boost and word_boost.strip():
        import re as _re
        user_word_boost = [w.strip() for w in _re.split(r'[\n,]', word_boost) if w.strip()]

    parsed_project_id: int | None = None
    if project_id:
        try:
            _pid = int(project_id)
            _proj = db.get(Project, _pid)
            if _proj is None or _proj.created_by_user_id != user["id"]:
                raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "このプロジェクトにアクセスできません"})
            parsed_project_id = _pid
        except HTTPException:
            raise
        except (TypeError, ValueError):
            pass

    settings = load_settings()

    # コスト上限チェック
    if settings.monthly_cost_limit_yen > 0:
        exceeded, _estimate, current = will_exceed_limit(db, parsed_duration, model_tier, settings.monthly_cost_limit_yen)
        if exceeded:
            reset_text = next_month_start_jst_text()
            raise HTTPException(
                status_code=402,
                detail={"code": "MONTHLY_BUDGET_EXCEEDED", "message": f"今月の文字起こし予算 (¥{settings.monthly_cost_limit_yen:,}) に達したため新規アップロードを停止しています。{reset_text}にリセットされます。（今月の利用額: ¥{current:,}）"},
            )

    # ──── 各ファイルを一時保存 ────────────────────────────────────────────
    tmp_paths: list[Path] = []
    try:
        try:
            for upload in files:
                try:
                    save_path, _ = await save_upload_to_tmp(upload, max_bytes=MAX_UPLOAD_BYTES)
                    tmp_paths.append(save_path)
                except UploadTooLargeError:
                    raise HTTPException(
                        status_code=413,
                        detail={"code": "FILE_TOO_LARGE", "message": f"{upload.filename}: ファイルサイズが 2GB を超えています。"},
                    )

            total_size = sum(p.stat().st_size for p in tmp_paths)

            # ストレージ容量チェック
            if would_exceed_hard_limit(total_size):
                usage = get_storage_summary()
                raise HTTPException(
                    status_code=413,
                    detail={
                        "code": "STORAGE_HARD_LIMIT_EXCEEDED",
                        "message": f"ストレージが満杯です ({usage.used_pretty} / {usage.limit_pretty})。古い文字起こしを削除してから再度アップロードしてください。",
                        "usage": {"used_bytes": usage.used_bytes, "limit_bytes": usage.limit_bytes, "percent": usage.percent},
                    },
                )

            # ──── ffmpeg で結合 ───────────────────────────────────────────────
            import uuid as _uuid
            merge_dir = _UPLOADS_DIR / str(_uuid.uuid4())
            merge_dir.mkdir(parents=True, exist_ok=True)
            merged_path = merge_dir / "merged.m4a"

            try:
                await merge_audio_files(tmp_paths, merged_path)
            except FileNotFoundError:
                raise HTTPException(
                    status_code=500,
                    detail={"code": "FFMPEG_NOT_FOUND", "message": "ffmpeg が見つかりません。サーバー管理者に連絡してください。"},
                )
            except RuntimeError as exc:
                raise HTTPException(
                    status_code=500,
                    detail={"code": "MERGE_ERROR", "message": str(exc)},
                )

        finally:
            # 元ファイルの一時ディレクトリを必ず削除（ffmpeg エラー時も含む）
            for p in tmp_paths:
                try:
                    shutil.rmtree(p.parent, ignore_errors=True)
                except Exception:
                    pass
            tmp_paths.clear()

        merged_size = merged_path.stat().st_size

        # ──── DB レコード作成 ──────────────────────────────────────────────
        initial_status = "processing" if settings.has_assemblyai else "uploaded"

        filenames = [f.filename for f in files]
        if len(filenames) == 1:
            combined_name = filenames[0]
        elif len(filenames) == 2:
            combined_name = f"{filenames[0]} + {filenames[1]}"
        else:
            combined_name = f"{filenames[0]} ほか{len(filenames) - 1}ファイル"

        from datetime import datetime as _dt
        parsed_meeting_date: datetime | None = None
        if meeting_date and meeting_date.strip():
            try:
                parsed_meeting_date = _dt.fromisoformat(meeting_date.strip())
            except ValueError:
                pass

        parsed_title: str | None = None
        if title and title.strip():
            parsed_title = title.strip()[:500]

        try:
            transcript = Transcript(
                user_id=user["id"],
                original_filename=combined_name,
                title=parsed_title,
                file_size_bytes=merged_size,
                audio_duration_seconds=parsed_duration,
                status=initial_status,
                model_tier=model_tier,
                language="ja",
                created_at=datetime.now(timezone.utc),
                project_id=parsed_project_id,
                meeting_date=parsed_meeting_date,
                meeting_location=meeting_location.strip() if meeting_location else None,
                meeting_purpose=meeting_purpose.strip() if meeting_purpose else None,
                meeting_agenda=meeting_agenda.strip() if meeting_agenda else None,
            )
            db.add(transcript)
            db.commit()
            db.refresh(transcript)
        except Exception as exc:
            logger.exception("DB レコード作成に失敗 (multi): %s", exc)
            raise HTTPException(status_code=500, detail={"code": "DB_ERROR", "message": f"データベースエラーが発生しました: {exc}"})

        logger.info("Transcript(multi) 作成: id=%s files=%d merged_size=%s", transcript.id, len(files), merged_size)

        # word_boost 収集（常用語辞書 → PJT語彙 → People名前）
        auto_boost: list[str] = []
        auto_custom_spelling: list[dict] = []
        _user_vocab_rows = list(db.scalars(select(UserVocabulary).where(UserVocabulary.user_id == user["id"])))
        for v in _user_vocab_rows:
            if v.word:
                auto_boost.append(v.word)
            if v.reading and v.word:
                auto_custom_spelling.append({"from": _reading_to_from_list(v.reading), "to": v.word})
        if parsed_project_id:
            vocab_rows = list(db.scalars(select(ProjectVocabulary).where(ProjectVocabulary.project_id == parsed_project_id)))
            for v in vocab_rows:
                if v.word:
                    auto_boost.append(v.word)
                if v.reading and v.word:
                    auto_custom_spelling.append({"from": _reading_to_from_list(v.reading), "to": v.word})
        people_names = list(db.scalars(select(Person.name).where(Person.owner_user_id == user["id"])))
        auto_boost.extend(people_names)
        _merged_boost = list(dict.fromkeys(user_word_boost + auto_boost))
        if len(_merged_boost) > 50:
            logger.warning("word_boost が50語を超えるため先頭50語に切り詰めます (total=%s)", len(_merged_boost))
        merged_boost = _merged_boost[:50] or None
        parsed_custom_spelling = auto_custom_spelling or None

        if settings.has_assemblyai:
            _merge_process_task = asyncio.create_task(process_transcript(
                transcript.id, merged_path,
                speakers_expected=parsed_speakers,
                word_boost=merged_boost,
                custom_spelling=parsed_custom_spelling,
            ))
            _merge_process_task.add_done_callback(_log_task_error)
        else:
            logger.warning("ASSEMBLYAI_API_KEY 未設定のため、ジョブ %s は uploaded 状態のままです", transcript.id)

        return templates.TemplateResponse(request, "_transcript_row.html", {"transcript": transcript})

    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("create_transcript_multi 予期しないエラー: %s", exc)
        raise HTTPException(status_code=500, detail={"code": "UNEXPECTED_ERROR", "message": f"予期しないエラーが発生しました: {exc}"})


@router.get("/ui-test", response_class=HTMLResponse)
async def ui_test(request: Request, user: CurrentUser) -> HTMLResponse:
    """UI テストページ。認証済みユーザーのみアクセス可。社外からの不用意なアクセスを防ぐ。"""
    settings = load_settings()
    return templates.TemplateResponse(request, "ui_test.html", {
        "user": user,
        "app_version": APP_VERSION,
        "env": "development",
        "is_admin": user.get("email", "").lower() == settings.admin_email,
    })


@router.get("/api/transcripts", response_class=HTMLResponse)
async def list_transcripts(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """履歴一覧を返す（HTMX で部分更新するための HTML）。"""
    my_stmt = (
        select(Transcript)
        .where(Transcript.user_id == user["id"])
        .where(Transcript.deleted_at.is_(None))
        .order_by(Transcript.created_at.desc())
        .limit(100)
    )
    transcripts = list(db.scalars(my_stmt))

    # 共有されたファイル（自分がオーナーでないもの）
    shared_ids = db.scalars(
        select(TranscriptShare.transcript_id)
        .where(TranscriptShare.shared_with_user_id == user["id"])
    ).all()
    shared_transcripts: list[Transcript] = []
    if shared_ids:
        shared_transcripts = list(db.scalars(
            select(Transcript)
            .where(Transcript.id.in_(shared_ids))
            .where(Transcript.deleted_at.is_(None))
            .order_by(Transcript.created_at.desc())
        ))

    return templates.TemplateResponse(
        request,
        "_transcript_list.html",
        {"transcripts": transcripts, "shared_transcripts": shared_transcripts},
    )


@router.patch("/api/transcripts/{transcript_id}")
async def update_transcript(
    transcript_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """文字起こしの表示名 (title) を更新する。

    request body: {"title": "山田さんとの 1on1"} もしくは {"title": ""}（クリア）
    title は最大 500 文字。空文字を渡すと NULL に戻し original_filename 表示に
    戻す。
    """
    transcript = db.get(Transcript, transcript_id)
    if (
        transcript is None
        or transcript.user_id != user["id"]
        or transcript.deleted_at is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    raw = payload.get("title")
    if raw is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_TITLE", "message": "title フィールドが必要です"},
        )
    title = str(raw).strip()
    if len(title) > 500:
        raise HTTPException(
            status_code=400,
            detail={"code": "TITLE_TOO_LONG", "message": "名前は 500 文字以内で入力してください"},
        )
    transcript.title = title or None
    db.commit()
    db.refresh(transcript)
    return JSONResponse(
        {
            "id": transcript.id,
            "title": transcript.title,
            "original_filename": transcript.original_filename,
        }
    )


@router.get("/api/transcripts/{transcript_id}/audio")
async def get_audio(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> FileResponse:
    """音声ファイルを配信する（HTML5 <audio> 要素から参照される）。

    認証必須。所有権チェックを行う。ファイルが存在しない場合 404。
    Range リクエストは FileResponse が自動で扱う（シーク・部分再生に対応）。
    """
    settings = load_settings()
    transcript = db.get(Transcript, transcript_id)
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not is_admin and not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    path = find_stored_audio(transcript_id)
    if path is None or not path.exists():
        raise HTTPException(
            status_code=404,
            detail={"code": "AUDIO_NOT_FOUND", "message": "音声ファイルが見つかりません"},
        )

    suffix = path.suffix.lower()
    media_type = MEDIA_TYPES.get(suffix, "application/octet-stream")
    return FileResponse(path=str(path), media_type=media_type)


@router.delete("/api/transcripts/{transcript_id}/audio")
async def delete_audio(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """音声ファイルだけを削除する（文字起こしテキストは残す）。"""
    transcript = db.get(Transcript, transcript_id)
    if (
        transcript is None
        or transcript.user_id != user["id"]
        or transcript.deleted_at is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    deleted = delete_stored_audio(transcript_id)
    return JSONResponse({"deleted": deleted})


@router.delete("/api/transcripts/{transcript_id}", status_code=200)
async def delete_transcript(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    """文字起こしをソフト削除する（deleted_at を設定）。

    HTMX 側は hx-swap="delete" でこの行を DOM から削除する。
    """
    transcript = db.get(Transcript, transcript_id)
    if (
        transcript is None
        or transcript.user_id != user["id"]
        or transcript.deleted_at is not None
    ):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript.deleted_at = datetime.now(timezone.utc)
    db.commit()
    # 永続側の音声も削除する (ソフト削除でテキストは残るが、音声は復活する意味が薄い)
    delete_stored_audio(transcript_id)
    # HTMX が delete swap を実行するために 2xx を返す（ボディ不要）
    return Response(status_code=200, content="")


class ProjectAssignBody(BaseModel):
    project_id: int | None = None


@router.patch("/api/transcripts/{transcript_id}/project")
async def update_transcript_project(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ProjectAssignBody,
) -> JSONResponse:
    """文字起こしのプロジェクト帰属を変更する（あとから追加・移動・解除）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or transcript.user_id != user["id"] or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    # プロジェクトの所有権を確認する
    if body.project_id is not None:
        project = db.get(Project, body.project_id)
        if project is None or project.created_by_user_id != user["id"]:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})

    # project_id を非NULLからNULLにする（プロジェクトから外す）場合、
    # completed_at を現在時刻にリセットして60日カウンターを再起動する。
    # これがないと60日以上前のデータが翌日の retention スキャンで削除される。
    if body.project_id is None and transcript.project_id is not None:
        transcript.completed_at = datetime.now(timezone.utc)

    transcript.project_id = body.project_id

    # プロジェクトに追加する場合、話者→People リンクからメンバーを自動取り込み
    imported = 0
    if body.project_id:
        speakers = list(db.scalars(
            select(Speaker)
            .options(selectinload(Speaker.person))
            .where(Speaker.transcript_id == transcript_id, Speaker.person_id.isnot(None))
        ))
        existing_names = {
            (m.name or "").lower()
            for m in db.scalars(
                select(ProjectMember).where(ProjectMember.project_id == body.project_id)
            )
        }
        for s in speakers:
            p = s.person
            if p is None:
                continue
            if p.name.lower() in existing_names:
                continue
            db.add(ProjectMember(
                project_id=body.project_id,
                name=p.name,
                company=p.company,
                job_title=p.job_title,
                project_role=p.role,
            ))
            existing_names.add(p.name.lower())
            imported += 1

    db.commit()
    return JSONResponse({"ok": True, "project_id": body.project_id, "members_imported": imported})


@router.get("/api/transcripts/{transcript_id}/row", response_class=HTMLResponse)
async def get_transcript_row(
    request: Request,
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """1行分の HTML を返す（HTMX で processing 行を polling 更新するため）。

    HTMX 側で hx-get="/api/transcripts/{id}/row" hx-trigger="every 5s" を使い、
    自分自身の li を入れ替える。
    """
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or transcript.deleted_at is not None or transcript.user_id != user["id"]:
        # 「存在しない」と「権限がない」を区別しない（SECURITY.md 方針）
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    return templates.TemplateResponse(
        request,
        "_transcript_row.html",
        {"transcript": transcript},
    )


@router.get("/transcripts/{transcript_id}", response_class=HTMLResponse)
async def transcript_detail(
    request: Request,
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """文字起こし詳細ページ（カード形式の発言表示・編集 UI）。"""
    settings = load_settings()
    is_admin = user["email"].lower() == settings.admin_email
    transcript = db.get(Transcript, transcript_id)
    if (
        transcript is None
        or transcript.deleted_at is not None
        or (not is_admin and not _can_access(transcript, user["id"], db))
    ):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    is_owner = _is_owner(transcript, user["id"]) or is_admin
    if not is_owner:
        _ensure_accepted(transcript_id, user["id"], db)

    segments = list(
        db.scalars(
            select(Segment)
            .options(selectinload(Segment.last_editor))
            .where(Segment.transcript_id == transcript_id)
            .order_by(Segment.order_index)
        )
    )
    speakers = list(
        db.scalars(
            select(Speaker).where(Speaker.transcript_id == transcript_id)
        )
    )
    # speaker_label → display_name の辞書
    speaker_name_map = {s.speaker_label: s.display_name for s in speakers}

    # 同じ表示名（effective name）に同じ色を割り当てるためのマップ。
    # 出現順に色 0〜7 を循環。
    name_to_color: dict[str, int] = {}
    for seg in segments:
        effective = (
            seg.display_name
            or speaker_name_map.get(seg.speaker_label)
            or seg.speaker_label
        )
        if effective not in name_to_color:
            name_to_color[effective] = len(name_to_color) % 8

    # ユーザーが過去に使った話者名（候補リスト）
    history_names = _user_speaker_history_names(user["id"], db)
    people_registry = _user_people_registry(user["id"], db)

    # 参加者リスト（JSON テキスト → Python list）
    import json as _json
    try:
        meeting_participants: list[str] = _json.loads(transcript.meeting_participants) if transcript.meeting_participants else []
    except (ValueError, TypeError):
        meeting_participants = []

    # パンくず用プロジェクト情報 & メンバー名一覧（参加者→メンバー追加ボタン用）
    breadcrumb_project = None
    project_member_names: list[str] = []
    if transcript.project_id:
        breadcrumb_project = db.get(Project, transcript.project_id)
        members_q = db.scalars(
            select(ProjectMember)
            .options(selectinload(ProjectMember.user))
            .where(ProjectMember.project_id == transcript.project_id)
        )
        for m in members_q:
            display = m.user.name if m.user else (m.name or "")
            if display:
                project_member_names.append(display)

    # 個別音声の固有名詞辞書
    transcript_vocabulary = list(
        db.scalars(
            select(TranscriptVocabulary)
            .where(TranscriptVocabulary.transcript_id == transcript_id)
            .order_by(TranscriptVocabulary.id)
        )
    )

    polished_count = sum(1 for s in segments if s.is_polished)

    # コラボレーション: 共有情報・権限・レビュー済みセグメント
    shares_data: list[dict] = []
    if is_owner:
        shares_list = db.scalars(
            select(TranscriptShare)
            .where(TranscriptShare.transcript_id == transcript_id)
        ).all()
        shares_data = [
            {
                "user_id": s.shared_with_user_id,
                "name": s.shared_with.name,
                "email": s.shared_with.email,
                "picture_url": s.shared_with.picture_url,
                "status": s.status,
                "can_edit_segments": s.can_edit_segments,
                "can_edit_meeting_info": s.can_edit_meeting_info,
                "can_polish": s.can_polish,
            }
            for s in shares_list
        ]

    # 現在のユーザーの権限（オーナーは全権限 True がデフォルト）
    current_user_permissions = {
        "can_edit_segments": True,
        "can_edit_meeting_info": True,
        "can_polish": True,
    }
    if not is_owner:
        share_rec = _get_share(transcript_id, user["id"], db)
        if share_rec:
            current_user_permissions = {
                "can_edit_segments": share_rec.can_edit_segments,
                "can_edit_meeting_info": share_rec.can_edit_meeting_info,
                "can_polish": share_rec.can_polish,
            }

    # レビュー済みセグメントマップ
    reviewed_segments: dict[int, dict] = {}
    _user_cache: dict[int, User | None] = {}

    def _get_user(uid: int | None) -> "User | None":
        if uid is None:
            return None
        if uid not in _user_cache:
            _user_cache[uid] = db.get(User, uid)
        return _user_cache[uid]

    for seg in segments:
        if seg.reviewed_by_user_id is not None:
            reviewer = _get_user(seg.reviewed_by_user_id)
            reviewed_segments[seg.id] = {
                "reviewer_name": reviewer.name if reviewer else None,
                "reviewer_picture": reviewer.picture_url if reviewer else None,
                "reviewed_at": seg.reviewed_at.isoformat() if seg.reviewed_at else None,
            }

    # ブックマーク・コメントの著者情報マップ
    bookmark_authors: dict[int, dict] = {}
    comment_authors: dict[int, dict] = {}
    for seg in segments:
        if seg.is_bookmarked and seg.bookmarked_by_user_id:
            u = _get_user(seg.bookmarked_by_user_id)
            if u:
                bookmark_authors[seg.id] = {"name": u.name, "picture": u.picture_url or ""}
        if seg.comment and seg.comment_author_user_id:
            u = _get_user(seg.comment_author_user_id)
            if u:
                comment_authors[seg.id] = {"name": u.name, "picture": u.picture_url or ""}

    import json as _json
    quality_check_data: list[dict] = []
    auto_merged_count: int = 0
    filler_cleaned_count: int = 0
    quality_check_ran: bool = False
    if transcript.quality_check_result:
        try:
            parsed = _json.loads(transcript.quality_check_result)
            if isinstance(parsed, list):
                # 旧形式（issues配列のみ）との後方互換
                quality_check_data = parsed
                quality_check_ran = True
            elif isinstance(parsed, dict):
                quality_check_data = parsed.get("issues", [])
                auto_merged_count = parsed.get("merged_count", 0)
                filler_cleaned_count = parsed.get("filler_cleaned_count", 0)
                quality_check_ran = not parsed.get("skipped", False)
        except Exception:
            pass

    def _polish_level(seg):
        if not seg.is_polished or not seg.pre_polish_text:
            return None
        ratio = difflib.SequenceMatcher(None, seg.pre_polish_text, seg.text_content).quick_ratio()
        change = 1.0 - ratio
        if change < 0.12:
            return "minor"
        elif change < 0.35:
            return "moderate"
        return "major"
    polish_levels = {s.id: _polish_level(s) for s in segments if s.is_polished}

    # 話者ごとの発話時間集計（話者分析バー用）
    _speaker_seconds: dict[str, float] = {}
    for seg in segments:
        eff = seg.display_name or speaker_name_map.get(seg.speaker_label) or seg.speaker_label
        dur = max(0.0, (seg.end_seconds or 0) - (seg.start_seconds or 0))
        _speaker_seconds[eff] = _speaker_seconds.get(eff, 0.0) + dur
    _total_sec = sum(_speaker_seconds.values()) or 1
    speaker_stats = sorted(
        [
            {
                "name": name,
                "seconds": round(sec),
                "percent": round(sec / _total_sec * 100, 1),
                "color_idx": name_to_color.get(name, 0),
            }
            for name, sec in _speaker_seconds.items()
        ],
        key=lambda x: x["seconds"],
        reverse=True,
    )

    # 整文中ジョブをページ初期描画に埋め込む（非同期fetchより先にバナーを表示するため）
    from backend.projects.routes import _polish_jobs
    active_polish_init = None
    _best: tuple | None = None
    _best_started = -1
    for _jid, _job in _polish_jobs.items():
        if _job.get("transcript_id") != transcript_id:
            continue
        if _job.get("status") in ("running", "pending", "done"):
            if _job.get("started_at", 0) > _best_started:
                _best_started = _job.get("started_at", 0)
                _best = (_jid, _job)
    if _best:
        active_polish_init = {"job_id": _best[0], "status": _best[1]["status"]}

    # 整文レビューがアクティブかどうか（招待ユーザーの自動レビューモード起動に使用）
    from backend.db.models import PolishLog
    from datetime import datetime as _dt_ar, timezone as _tz_ar, timedelta as _td_ar
    _ar_cutoff = _dt_ar.now(_tz_ar.utc) - _td_ar(hours=24)
    _active_polish_log = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.pending_result.isnot(None))
        .where(PolishLog.created_at >= _ar_cutoff)
        .order_by(PolishLog.created_at.desc())
        .limit(1)
    ).first()
    # メモリ上のrunning/doneジョブも考慮
    has_active_review = _active_polish_log is not None or (
        active_polish_init is not None and active_polish_init.get("status") in ("running", "pending", "done")
    )

    return templates.TemplateResponse(
        request,
        "transcript_detail.html",
        {
            "app_version": APP_VERSION,
            "env": settings.env,
            "user": user,
            "is_admin": user["email"].lower() == settings.admin_email,
            "transcript": transcript,
            "segments": segments,
            "polished_count": polished_count,
            "polish_levels": polish_levels,
            "speakers": speakers,
            "speaker_name_map": speaker_name_map,
            "name_to_color": name_to_color,
            "history_names": history_names,
            "people_registry": people_registry,
            "meeting_participants": meeting_participants,
            "project_member_names": project_member_names,
            "is_owner": is_owner,
            "breadcrumb_project": breadcrumb_project,
            "transcript_vocabulary": transcript_vocabulary,
            "has_pickup_suggestions": bool(transcript.pickup_suggestions),
            "quality_check_data": quality_check_data,
            "auto_merged_count": auto_merged_count,
            "filler_cleaned_count": filler_cleaned_count,
            "quality_check_ran": quality_check_ran,
            "current_user_id": user["id"],
            "shares_data": shares_data,
            "current_user_permissions": current_user_permissions,
            "reviewed_segments": reviewed_segments,
            "bookmark_authors": bookmark_authors,
            "comment_authors": comment_authors,
            "speaker_stats": speaker_stats,
            "active_polish_init": active_polish_init,
            "has_active_review": has_active_review,
        },
    )


def _user_people_registry(user_id: int, db: Session) -> dict:
    """People台帳を {name: {id, name, company, job_title, role}} で返す。"""
    rows = db.scalars(
        select(Person).where(Person.owner_user_id == user_id)
    )
    return {
        p.name: {
            "id": p.id,
            "name": p.name,
            "company": p.company or "",
            "job_title": p.job_title or "",
            "role": p.role or "",
        }
        for p in rows
    }


def _user_speaker_history_names(user_id: int, db: Session) -> list[str]:
    """話者リネームの候補 = 自分の名前 + People台帳。
    speaker_history（過去の使用履歴）はゴミが混入するため除外。"""
    db_user = db.get(User, user_id)
    own_name = db_user.name if db_user else None

    people_names = list(db.scalars(
        select(Person.name)
        .where(Person.owner_user_id == user_id)
        .order_by(Person.name)
    ))

    # 自分の名前を先頭に（People台帳に同名がなければ追加）
    if own_name and own_name not in people_names:
        return [own_name] + people_names
    return people_names


def _link_speaker_to_person(speaker: Speaker, to_name: str, user_id: int, db: Session) -> None:
    """話者リネーム時に Person レコードへリンクする。
    People台帳に同名がなければ自動作成する（話者リネームだけで台帳が育つ）。"""
    from datetime import datetime, timezone as _tz
    person = db.scalars(
        select(Person).where(Person.owner_user_id == user_id, Person.name == to_name)
    ).first()
    if person is None:
        person = Person(
            owner_user_id=user_id,
            name=to_name,
            created_at=datetime.now(_tz.utc),
        )
        db.add(person)
        db.flush()
    speaker.person_id = person.id


@router.get("/api/transcripts/{transcript_id}/segments/html", response_class=HTMLResponse)
async def transcript_segments_html(
    request: Request,
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    offset: int = 0,
    limit: int = 200,
) -> HTMLResponse:
    """セグメントHTMLチャンク（遅延読み込み用）。"""
    limit = min(limit, 300)
    transcript = db.get(Transcript, transcript_id)
    settings = load_settings()
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None or transcript.deleted_at is not None or (not is_admin and not _can_access(transcript, user["id"], db)):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    is_owner = _is_owner(transcript, user["id"]) or is_admin

    # このチャンクのセグメント
    segments = list(
        db.scalars(
            select(Segment)
            .where(Segment.transcript_id == transcript_id)
            .order_by(Segment.order_index)
            .offset(offset)
            .limit(limit)
        )
    )

    speakers = list(db.scalars(select(Speaker).where(Speaker.transcript_id == transcript_id)))
    speaker_name_map = {s.speaker_label: s.display_name for s in speakers}

    # 色の一貫性のため全セグメントのspeaker_label+display_nameをクエリ（軽量）
    all_labels = db.execute(
        select(Segment.speaker_label, Segment.display_name)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ).all()
    name_to_color: dict[str, int] = {}
    for speaker_label, display_name in all_labels:
        effective = display_name or speaker_name_map.get(speaker_label) or speaker_label
        if effective not in name_to_color:
            name_to_color[effective] = len(name_to_color) % 8

    def _polish_level(seg):
        if not seg.is_polished or not seg.pre_polish_text:
            return None
        ratio = difflib.SequenceMatcher(None, seg.pre_polish_text, seg.text_content).quick_ratio()
        change = 1.0 - ratio
        if change < 0.12:
            return "minor"
        elif change < 0.35:
            return "moderate"
        return "major"

    polish_levels = {s.id: _polish_level(s) for s in segments if s.is_polished}

    # 前チャンクの最後のセグメント（マージン計算用）
    prev_effective_name = None
    if offset > 0:
        prev_seg = db.scalar(
            select(Segment)
            .where(Segment.transcript_id == transcript_id)
            .order_by(Segment.order_index)
            .offset(offset - 1)
            .limit(1)
        )
        if prev_seg:
            prev_effective_name = (
                prev_seg.display_name
                or speaker_name_map.get(prev_seg.speaker_label)
                or prev_seg.speaker_label
            )

    # ブックマーク・コメントの著者情報マップ（チャンク分のみ）
    _chunk_user_cache: dict[int, User | None] = {}
    def _get_chunk_user(uid: int | None) -> "User | None":
        if uid is None:
            return None
        if uid not in _chunk_user_cache:
            _chunk_user_cache[uid] = db.get(User, uid)
        return _chunk_user_cache[uid]

    chunk_comment_authors: dict[int, dict] = {}
    chunk_bookmark_authors: dict[int, dict] = {}
    for seg in segments:
        if seg.comment and seg.comment_author_user_id:
            u = _get_chunk_user(seg.comment_author_user_id)
            if u:
                chunk_comment_authors[seg.id] = {"name": u.name, "picture": u.picture_url or ""}
        if seg.is_bookmarked and seg.bookmarked_by_user_id:
            u = _get_chunk_user(seg.bookmarked_by_user_id)
            if u:
                chunk_bookmark_authors[seg.id] = {"name": u.name, "picture": u.picture_url or ""}

    return templates.TemplateResponse(
        request,
        "_segment_chunk.html",
        {
            "segments": segments,
            "speaker_name_map": speaker_name_map,
            "name_to_color": name_to_color,
            "polish_levels": polish_levels,
            "prev_effective_name": prev_effective_name,
            "is_owner": is_owner,
            "user": user,
            "comment_authors": chunk_comment_authors,
            "bookmark_authors": chunk_bookmark_authors,
        },
    )


@router.get("/api/transcripts/{transcript_id}/status")
async def get_transcript_status(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """軽量なステータス確認用 JSON エンドポイント。"""
    transcript = db.get(Transcript, transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    return JSONResponse(
        {
            "id": transcript.id,
            "status": transcript.status,
            "audio_duration_seconds": transcript.audio_duration_seconds,
            "cost_yen": transcript.cost_yen,
            "error_message": transcript.error_message if is_owner else None,
            "completed_at": (
                transcript.completed_at.isoformat() if transcript.completed_at else None
            ),
        }
    )


# ── セグメント編集 ─────────────────────────────────────────────────────


def _record_speaker_history(user_id: int, name: str, db: Session) -> None:
    """話者名の使用履歴を記録する。重複しない名前のみ。

    同一ユーザーが複数タブで同じ名前をほぼ同時にリネームしても、
    UniqueConstraint(user_id, name) 違反で 500 にならないよう
    SQLite の UPSERT (INSERT ... ON CONFLICT DO UPDATE) で原子的に処理する。
    """
    name = (name or "").strip()
    if not name:
        return

    now = datetime.now(timezone.utc)
    stmt = sqlite_insert(SpeakerHistory).values(
        user_id=user_id,
        name=name,
        last_used_at=now,
        use_count=1,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id", "name"],
        set_={
            "last_used_at": now,
            "use_count": SpeakerHistory.__table__.c.use_count + 1,
        },
    )
    db.execute(stmt)


@router.patch("/api/segments/{segment_id}")
async def update_segment(
    segment_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメント1件を更新（テキスト or 個別話者上書き）。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    # 非オーナーのセグメント編集権限チェック
    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "セグメントの編集権限がありません"})

    # text 更新
    if "text" in payload:
        new_text = (payload.get("text") or "").strip()
        if not new_text:
            raise HTTPException(
                status_code=400,
                detail={"code": "INVALID_TEXT", "message": "テキストは空にできません"},
            )
        segment.text_content = new_text
        segment.is_edited = True
        segment.last_editor_user_id = user["id"]
        # テキスト変更時はレビューをリセット
        if segment.reviewed_by_user_id:
            logger.info("レビュー状態リセット: segment=%d reviewed_by=%d edited_by=%d",
                        segment.id, segment.reviewed_by_user_id, user["id"])
        segment.reviewed_by_user_id = None
        segment.reviewed_at = None

    # display_name 個別上書き（カード単位の話者変更）
    if "display_name" in payload:
        name = payload.get("display_name")
        if name is None or name == "":
            segment.display_name = None
        else:
            name = str(name).strip()
            segment.display_name = name or None
            if name:
                _record_speaker_history(user["id"], name, db)

    # end_seconds 復元（Undo分割時に使用）
    if "end_seconds" in payload:
        val = payload.get("end_seconds")
        if val is not None:
            try:
                segment.end_seconds = float(val)
            except (TypeError, ValueError):
                pass

    # original_asr_text 復元（Undo分割時に使用）
    if "original_asr_text" in payload:
        segment.original_asr_text = payload.get("original_asr_text") or None

    # pre_polish_text 復元（Undo分割時に使用）
    if "pre_polish_text" in payload:
        segment.pre_polish_text = payload.get("pre_polish_text") or None

    db.commit()
    db.refresh(segment)

    return JSONResponse(
        {
            "id": segment.id,
            "text": segment.text_content,
            "display_name": segment.display_name,
            "is_edited": segment.is_edited,
        }
    )


# ── セグメント削除 ────────────────────────────────────────────────────


@router.delete("/api/segments/{segment_id}", status_code=200)
async def delete_segment(
    segment_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメント1件を削除する。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})

    deleted_transcript_id = segment.transcript_id
    db.delete(segment)
    db.flush()
    # 全セグメントを再連番（並行削除による order_index 衝突を防ぐ）
    _remaining = db.scalars(
        select(Segment)
        .where(Segment.transcript_id == deleted_transcript_id)
        .order_by(Segment.order_index)
    ).all()
    for _i, _seg in enumerate(_remaining):
        _seg.order_index = _i
    db.commit()
    return JSONResponse({"deleted": segment_id})


# ── セグメント保存確認（自動保存の自己検証用） ─────────────────────


@router.get("/api/transcripts/{transcript_id}/segments/count")
async def get_segments_count(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """保存済みセグメント件数を返す。フロントエンドの自動保存検証用。"""
    transcript = db.get(Transcript, transcript_id)
    _require_transcript_access(transcript, user, db)

    from sqlalchemy import func
    from backend.db.models import Segment
    count = db.scalar(
        select(func.count()).where(Segment.transcript_id == transcript_id)
    )
    return JSONResponse({"count": count, "transcript_id": transcript_id})


@router.get("/api/transcripts/{transcript_id}/segments/texts")
async def get_segment_texts(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """共同編集の同期用: 全セグメントの id・テキスト・更新日時を返す。"""
    transcript = db.get(Transcript, transcript_id)
    _require_transcript_access(transcript, user, db)

    from backend.db.models import User as _User
    rows = db.execute(
        select(
            Segment.id, Segment.text_content, Segment.updated_at,
            Segment.is_polished,
            Segment.last_editor_user_id,
            _User.name.label("last_editor_name"),
            _User.picture_url.label("last_editor_picture"),
        )
        .outerjoin(_User, _User.id == Segment.last_editor_user_id)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ).all()
    my_id = user["id"]
    return JSONResponse([
        {
            "id": r.id,
            "text": r.text_content,
            "ts": r.updated_at.timestamp(),
            "is_polished": bool(r.is_polished),
            "last_editor_id": r.last_editor_user_id,
            "last_editor_name": r.last_editor_name or "",
            "last_editor_picture": r.last_editor_picture or "",
            "last_editor_is_me": r.last_editor_user_id == my_id,
        }
        for r in rows
    ])


# ── セグメント分割（Shift+Return で1つを2つに分ける） ──────────────


@router.post("/api/segments/{segment_id}/bookmark")
async def toggle_bookmark(
    segment_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """ブックマークをトグルする。memo を含む場合は同時に保存する。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    transcript = db.get(Transcript, segment.transcript_id)
    _require_transcript_access(transcript, user, db)

    segment.is_bookmarked = not bool(segment.is_bookmarked)
    if "memo" in payload:
        segment.bookmark_memo = payload["memo"] or None
    if not segment.is_bookmarked:
        segment.bookmark_memo = None  # ブックマーク解除時はメモも削除
        segment.bookmarked_by_user_id = None
    else:
        segment.bookmarked_by_user_id = user["id"]
    db.commit()
    author = db.get(User, user["id"])
    return JSONResponse({
        "bookmarked": bool(segment.is_bookmarked),
        "memo": segment.bookmark_memo or "",
        "author_name": author.name if author else "",
        "author_picture": author.picture_url if author else "",
    })


@router.patch("/api/segments/{segment_id}/bookmark-memo")
async def update_bookmark_memo(
    segment_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """ブックマークのメモだけを更新する（ブックマーク状態は変えない）。"""
    segment = db.get(Segment, segment_id)
    if segment is None or not segment.is_bookmarked:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    transcript = db.get(Transcript, segment.transcript_id)
    _require_transcript_access(transcript, user, db)

    segment.bookmark_memo = payload.get("memo") or None
    db.commit()
    return JSONResponse({"memo": segment.bookmark_memo or ""})


@router.post("/api/segments/{segment_id}/split")
async def split_segment(
    segment_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメントを文字位置 ``position`` で2つに分割する。

    request body: {"position": int}  (現在のテキスト内のカーソル位置)

    挙動:
    - text[:position] を現セグメントに残す
    - text[position:] を新セグメントとして直後に挿入
    - 新セグメントは話者ラベルを継承
    - 後続セグメントの order_index は +1 ずらす
    - 時間は現セグメントを按分する（簡易）

    レスポンス:
    {
        "current": {"id": ..., "text": ...},
        "new":     {"id": ..., "order_index": ..., "start_seconds": ..., ...}
    }
    """
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})

    raw_position = payload.get("position")
    try:
        position = int(raw_position)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_POSITION", "message": "位置の指定が不正です"},
        )

    # フロントエンドから現在のテキストが送られた場合はそれを使う。
    # 未保存の入力がある状態でも正しい位置で分割できる。
    client_text = payload.get("text")
    if client_text is not None:
        segment.text_content = client_text
        segment.is_edited = True

    full_text = segment.text_content or ""
    position = max(0, min(position, len(full_text)))

    before = full_text[:position].rstrip()
    after = full_text[position:].lstrip()

    if not before and not after:
        raise HTTPException(
            status_code=400,
            detail={"code": "EMPTY_SPLIT", "message": "空のセグメントは分割できません"},
        )

    # 時間の按分（文字数比率）。元のテキスト長が 0 のときは半分にする。
    original_end = segment.end_seconds
    duration = original_end - segment.start_seconds
    if len(full_text) > 0 and position > 0:
        ratio = position / len(full_text)
    else:
        ratio = 0.5
    split_time = segment.start_seconds + duration * ratio

    # 後続セグメントの order_index を +1 ずらす（重複しないよう新セグメントの席を作る）
    db.execute(
        Segment.__table__.update()
        .where(Segment.transcript_id == segment.transcript_id)
        .where(Segment.order_index > segment.order_index)
        .values(order_index=Segment.order_index + 1)
    )

    # original_asr_text / pre_polish_text を文字数比率で分割（revert が正しく動くよう）
    orig_asr = segment.original_asr_text or ""
    pre_polish = segment.pre_polish_text or ""
    if orig_asr:
        asr_pos = max(0, min(int(len(orig_asr) * ratio), len(orig_asr)))
        orig_asr_before = orig_asr[:asr_pos].rstrip() or None
        orig_asr_after = orig_asr[asr_pos:].lstrip() or None
    else:
        orig_asr_before = orig_asr_after = None
    if pre_polish:
        pp_pos = max(0, min(int(len(pre_polish) * ratio), len(pre_polish)))
        pre_polish_before = pre_polish[:pp_pos].rstrip() or None
        pre_polish_after = pre_polish[pp_pos:].lstrip() or None
    else:
        pre_polish_before = pre_polish_after = None

    # 現セグメントを更新（前半テキスト）
    segment.text_content = before or "（無音）"
    segment.end_seconds = split_time
    segment.is_edited = True
    segment.original_asr_text = orig_asr_before
    segment.pre_polish_text = pre_polish_before

    # 新セグメントを追加（後半テキスト）
    # 元セグメントの effective_name を引き継ぐ（speakers テーブルがデフォルト名のまま
    # でも、分割後の新セグメントが「未設定話者」に戻らないよう display_name を明示的に設定）
    speakers_for_split = list(
        db.scalars(select(Speaker).where(Speaker.transcript_id == segment.transcript_id))
    )
    split_name_map = {s.speaker_label: s.display_name for s in speakers_for_split}
    inherited_display_name = (
        segment.display_name
        or split_name_map.get(segment.speaker_label)
        or None
    )
    new_segment = Segment(
        transcript_id=segment.transcript_id,
        order_index=segment.order_index + 1,
        start_seconds=split_time,
        end_seconds=original_end,
        speaker_label=segment.speaker_label,
        display_name=inherited_display_name,
        text_content=after or "（無音）",
        is_edited=True,
        original_asr_text=orig_asr_after,
        pre_polish_text=pre_polish_after,
    )

    db.add(new_segment)
    db.commit()
    db.refresh(segment)
    db.refresh(new_segment)

    return JSONResponse(
        {
            "current": {
                "id": segment.id,
                "text": segment.text_content,
                "start_seconds": segment.start_seconds,
                "end_seconds": segment.end_seconds,
                "is_edited": segment.is_edited,
            },
            "new": {
                "id": new_segment.id,
                "order_index": new_segment.order_index,
                "start_seconds": new_segment.start_seconds,
                "end_seconds": new_segment.end_seconds,
                "speaker_label": new_segment.speaker_label,
                "text": new_segment.text_content,
                "is_edited": new_segment.is_edited,
            },
        }
    )


@router.post("/api/segments/{segment_id}/merge-prev")
async def merge_segment_with_prev(
    segment_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """現セグメントを直前セグメントに結合する。

    request body: {"current_text": str}  (現在 textarea に入力されているテキスト)

    挙動:
    - prev.text_content += " " + current_text（末尾に連結）
    - current セグメントを削除
    - prev の end_seconds を current の end_seconds に拡張

    レスポンス:
    {
        "prev_id": int,
        "prev_text": str,
        "prev_end_seconds": float,
        "deleted_id": int
    }
    """
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "セグメントの編集権限がありません"})

    # 直前のセグメントを取得（order_index が 1 つ小さいもの）
    prev = db.scalars(
        select(Segment)
        .where(
            Segment.transcript_id == segment.transcript_id,
            Segment.order_index < segment.order_index,
        )
        .order_by(Segment.order_index.desc())
        .limit(1)
    ).first()

    if prev is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "NO_PREV", "message": "先頭セグメントは結合できません"},
        )

    current_text = str(payload.get("current_text", "") or "").strip()
    prev_text = (prev.text_content or "").rstrip()
    sep = '' if prev_text.endswith(("。", "、", "！", "？", ".", "!")) else ' '
    merged_text = (prev_text + sep + current_text).strip()

    prev.text_content = merged_text
    prev.end_seconds = segment.end_seconds
    prev.is_edited = True
    # original_asr_text と pre_polish_text も結合して revert が正しく動くようにする。
    # 片方だけ存在する場合、存在しない側は text_content で補完する（欠落防止）。
    if prev.original_asr_text is not None or segment.original_asr_text is not None:
        prev_asr = (prev.original_asr_text if prev.original_asr_text is not None else prev.text_content or "").rstrip()
        seg_asr = (segment.original_asr_text if segment.original_asr_text is not None else current_text or "").lstrip()
        sep = '' if prev_asr.endswith(("。", "、", "！", "？", ".", "!")) else ' '
        prev.original_asr_text = (prev_asr + sep + seg_asr).strip()
    if prev.pre_polish_text is not None or segment.pre_polish_text is not None:
        prev_pp = (prev.pre_polish_text if prev.pre_polish_text is not None else prev.text_content or "").rstrip()
        seg_pp = (segment.pre_polish_text if segment.pre_polish_text is not None else current_text or "").lstrip()
        sep = '' if prev_pp.endswith(("。", "、", "！", "？", ".", "!")) else ' '
        prev.pre_polish_text = (prev_pp + sep + seg_pp).strip() or None

    db.delete(segment)
    db.flush()
    _remaining = db.scalars(
        select(Segment)
        .where(Segment.transcript_id == prev.transcript_id)
        .order_by(Segment.order_index)
    ).all()
    for _i, _seg in enumerate(_remaining):
        _seg.order_index = _i
    db.commit()
    db.refresh(prev)

    return JSONResponse(
        {
            "prev_id": prev.id,
            "prev_text": prev.text_content,
            "prev_end_seconds": prev.end_seconds,
            "deleted_id": segment_id,
        }
    )


@router.post("/api/segments/{segment_id}/revert")
async def revert_segment_to_original(
    segment_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメントを元の音声認識テキスト（original_asr_text）に戻す。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "セグメントの編集権限がありません"})

    if segment.pre_polish_text:
        # 整文済みセグメント：整文直前の状態（ユーザーの承認・編集済みテキスト）に戻す
        revert_text = segment.pre_polish_text
        segment.text_content = revert_text
        segment.is_polished = False
        segment.pre_polish_text = None
        # 整文前と原文が同じ → 編集なしだったので is_edited も戻す
        segment.is_edited = (revert_text != (segment.original_asr_text or ""))
    elif segment.original_asr_text:
        # 手動編集のみのセグメント：原文（ASR生テキスト）に戻す
        revert_text = segment.original_asr_text
        segment.text_content = revert_text
        segment.is_edited = False
        segment.is_polished = False
    else:
        raise HTTPException(
            status_code=400,
            detail={"code": "NO_ORIGINAL", "message": "元のテキストが保存されていません"},
        )

    db.commit()
    return JSONResponse({
        "text": revert_text,
        "is_polished": segment.is_polished,
        "is_edited": segment.is_edited,
    })


@router.patch("/api/segments/{segment_id}/comment")
async def update_segment_comment(
    segment_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: dict = Body(...),
) -> JSONResponse:
    """セグメントのコメントを保存・削除する。body: {"comment": "text or empty string"}"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    comment_text = (body.get("comment") or "").strip()

    # 他ユーザーのコメントは内容問わず変更不可（オーナーは除く）
    if segment.comment and segment.comment_author_user_id not in (None, user["id"]):
        if not is_owner:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})

    segment.comment = comment_text or None
    if segment.comment:
        segment.comment_author_user_id = user["id"]
    else:
        segment.comment_author_user_id = None
    db.commit()
    return JSONResponse({"ok": True, "comment": segment.comment})


# ── セグメントレビュー ─────────────────────────────────────────────────────


@router.post("/api/segments/{segment_id}/review")
async def mark_segment_reviewed(
    segment_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメントをレビュー済みにする。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)
    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "編集権限がありません"})

    segment.reviewed_by_user_id = user["id"]
    segment.reviewed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(segment)

    reviewer = db.get(User, user["id"])
    return JSONResponse({
        "reviewed_by_user_id": segment.reviewed_by_user_id,
        "reviewed_at": segment.reviewed_at.isoformat() if segment.reviewed_at else None,
        "reviewer_name": reviewer.name if reviewer else None,
        "reviewer_picture": reviewer.picture_url if reviewer else None,
    })


@router.delete("/api/segments/{segment_id}/review")
async def unmark_segment_reviewed(
    segment_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """セグメントのレビューを解除する。"""
    segment = db.get(Segment, segment_id)
    if segment is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    transcript = db.get(Transcript, segment.transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)
    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "編集権限がありません"})

    logger.info("レビュー状態リセット(手動): segment=%d reviewed_by=%s reset_by=%d",
                segment.id, segment.reviewed_by_user_id, user["id"])
    segment.reviewed_by_user_id = None
    segment.reviewed_at = None
    db.commit()
    return JSONResponse({
        "reviewed_by_user_id": None,
        "reviewed_at": None,
        "reviewer_name": None,
        "reviewer_picture": None,
    })


# ── プレゼンス（リアルタイム編集中表示） ─────────────────────────────────


class PresenceBody(BaseModel):
    segment_id: int | None = None
    leaving: bool = False


@router.post("/api/transcripts/{transcript_id}/presence")
async def update_presence(
    transcript_id: int,
    body: PresenceBody,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """プレゼンスを更新する（閲覧開始・編集開始・継続・離脱）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or transcript.deleted_at is not None or not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    from backend.transcribe.presence import update as presence_update, clear as presence_clear

    db_user = db.get(User, user["id"])
    if body.leaving:
        presence_clear(transcript_id, user["id"])
    else:
        presence_update(
            transcript_id=transcript_id,
            user_id=user["id"],
            user_name=db_user.name if db_user else user.get("name", ""),
            picture_url=db_user.picture_url if db_user else None,
            segment_id=body.segment_id,
        )
    return JSONResponse({"ok": True})


@router.get("/api/transcripts/{transcript_id}/presence")
async def get_presence(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """現在編集中のユーザー一覧を返す（自分を除く）。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or transcript.deleted_at is not None or not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    from backend.transcribe.presence import get_active

    active = get_active(transcript_id)
    # 自分自身は除外
    active = [p for p in active if p["user_id"] != user["id"]]

    # 総セグメント数（分母を全ユーザーで揃えるため）
    total_segment_count = db.query(Segment).filter(
        Segment.transcript_id == transcript_id,
    ).count()

    # チェック・ブックマーク・コメントの共有状態をスナップショット（状態があるセグメントのみ）
    segs = db.query(Segment).filter(
        Segment.transcript_id == transcript_id,
        or_(
            Segment.reviewed_by_user_id.is_not(None),
            Segment.is_bookmarked == True,
            Segment.comment.is_not(None),
        ),
    ).all()

    # 必要なユーザーIDを先に収集してまとめて取得（N+1 回避）
    needed_user_ids: set[int] = set()
    for seg in segs:
        if seg.reviewed_by_user_id:
            needed_user_ids.add(seg.reviewed_by_user_id)
        if seg.bookmarked_by_user_id:
            needed_user_ids.add(seg.bookmarked_by_user_id)
        if seg.comment_author_user_id:
            needed_user_ids.add(seg.comment_author_user_id)
    reviewer_cache: dict[int, User | None] = {}
    if needed_user_ids:
        for u in db.scalars(select(User).where(User.id.in_(needed_user_ids))):
            reviewer_cache[u.id] = u

    reviewed_segments: dict[str, dict] = {}
    bookmarked_segments: dict[str, dict] = {}
    commented_segments: dict[str, dict] = {}

    for seg in segs:
        sid = str(seg.id)
        if seg.reviewed_by_user_id is not None:
            reviewer = reviewer_cache.get(seg.reviewed_by_user_id)
            reviewed_segments[sid] = {
                "reviewer_name": reviewer.name if reviewer else None,
                "reviewer_picture": reviewer.picture_url if reviewer else None,
                "reviewed_at": seg.reviewed_at.isoformat() if seg.reviewed_at else None,
            }
        if seg.is_bookmarked:
            bm_author = reviewer_cache.get(seg.bookmarked_by_user_id) if seg.bookmarked_by_user_id else None
            bookmarked_segments[sid] = {
                "memo": seg.bookmark_memo or "",
                "start_seconds": seg.start_seconds,
                "author_name": bm_author.name if bm_author else "",
                "author_picture": bm_author.picture_url if bm_author else "",
            }
        if seg.comment:
            cm_author = reviewer_cache.get(seg.comment_author_user_id) if seg.comment_author_user_id else None
            commented_segments[sid] = {
                "comment": seg.comment,
                "author_name": cm_author.name if cm_author else "",
                "author_picture": cm_author.picture_url if cm_author else "",
            }

    # 整文レビューがアクティブかどうか（ゲストの自動レビューモード同期用）
    from backend.projects.routes import _polish_jobs as _pj
    _is_review_active = any(
        j.get("transcript_id") == transcript_id and j.get("status") in ("done", "reviewing", "running", "pending")
        for j in _pj.values()
    )
    if not _is_review_active:
        from backend.db.models import PolishLog as _PL
        from datetime import datetime as _dt_r, timezone as _tz_r, timedelta as _td_r
        _ar_cutoff = _dt_r.now(_tz_r.utc) - _td_r(hours=24)
        _is_review_active = db.scalar(
            select(_PL)
            .where(_PL.transcript_id == transcript_id)
            .where(_PL.pending_result.isnot(None))
            .where(_PL.created_at >= _ar_cutoff)
            .limit(1)
        ) is not None

    return JSONResponse({
        "active": active,
        "total_segment_count": total_segment_count,
        "reviewed_segments": reviewed_segments,
        "bookmarked_segments": bookmarked_segments,
        "commented_segments": commented_segments,
        "is_review_active": _is_review_active,
    })


# ── 固有名詞辞書（個別音声） ───────────────────────────────────────────


@router.post("/api/transcripts/{transcript_id}/vocabulary", status_code=status.HTTP_201_CREATED)
async def add_transcript_vocabulary(
    transcript_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """個別音声に固有名詞を追加する。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _can_access(transcript, user["id"], db) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not _is_owner(transcript, user["id"]):
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "編集権限がありません"})

    word = str(payload.get("word") or "").strip()[:200]
    if not word:
        raise HTTPException(status_code=422, detail={"code": "WORD_REQUIRED"})
    meaning = str(payload.get("meaning") or "").strip() or None
    reading = str(payload.get("reading") or "").strip()[:200] or None

    vocab = TranscriptVocabulary(
        transcript_id=transcript_id, word=word, meaning=meaning, reading=reading,
        created_by_user_id=user["id"]
    )
    db.add(vocab)
    db.commit()
    db.refresh(vocab)
    return JSONResponse(
        {"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning or "", "reading": vocab.reading or ""},
        status_code=201,
    )


@router.delete("/api/transcripts/{transcript_id}/vocabulary/{vocab_id}")
async def delete_transcript_vocabulary(
    transcript_id: int,
    vocab_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """個別音声の固有名詞を削除する。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _can_access(transcript, user["id"], db) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    vocab = db.get(TranscriptVocabulary, vocab_id)
    if vocab is None or vocab.transcript_id != transcript_id:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    # Non-owners can only delete their own vocabulary
    if not _is_owner(transcript, user["id"]) and vocab.created_by_user_id not in (None, user["id"]):
        raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})
    db.delete(vocab)
    db.commit()
    return JSONResponse({"ok": True})


@router.patch("/api/transcripts/{transcript_id}/vocabulary/{vocab_id}")
async def update_transcript_vocabulary(
    transcript_id: int,
    vocab_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """個別音声の固有名詞を更新する。"""
    transcript = db.get(Transcript, transcript_id)
    if transcript is None or not _can_access(transcript, user["id"], db) or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    vocab = db.get(TranscriptVocabulary, vocab_id)
    if vocab is None or vocab.transcript_id != transcript_id:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    # Non-owners can only edit their own vocabulary
    if not _is_owner(transcript, user["id"]) and vocab.created_by_user_id not in (None, user["id"]):
        raise HTTPException(status_code=403, detail={"code": "FORBIDDEN"})

    word = str(payload.get("word") or "").strip()[:200]
    if not word:
        raise HTTPException(status_code=422, detail={"code": "WORD_REQUIRED"})
    vocab.word = word
    vocab.meaning = str(payload.get("meaning") or "").strip() or None
    vocab.reading = str(payload.get("reading") or "").strip()[:200] or None
    db.commit()
    db.refresh(vocab)
    return JSONResponse({"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning or "", "reading": vocab.reading or ""})


# ── 固有名詞バリアント（揺れ）検出 ────────────────────────────────────────────


@router.get("/api/transcripts/{transcript_id}/noun-clusters")
async def get_noun_clusters(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """固有名詞の揺れクラスター一覧を返す。"""
    transcript = db.get(Transcript, transcript_id)
    _require_transcript_access(transcript, user, db)
    _, clusters = _parse_pickup_suggestions(transcript.pickup_suggestions)
    return JSONResponse({"clusters": clusters})


class NounClusterApplyBody(BaseModel):
    cluster_index: Annotated[int, Field(ge=0)]
    confirmed_word: Annotated[str, Field(min_length=1, max_length=200)]
    register_vocabulary: bool = True  # 語彙辞書に登録するか


@router.post("/api/transcripts/{transcript_id}/noun-clusters/apply")
async def apply_noun_cluster(
    transcript_id: int,
    body: NounClusterApplyBody,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """指定クラスターのバリアントを一括修正し、語彙辞書に登録する。"""
    import json as _json

    transcript = db.get(Transcript, transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "セグメントの編集権限がありません"})

    words, clusters = _parse_pickup_suggestions(transcript.pickup_suggestions)

    if body.cluster_index >= len(clusters):
        raise HTTPException(status_code=400, detail="Invalid cluster index")

    cluster = clusters[body.cluster_index]
    variants = cluster.get("variants", [])
    confirmed = body.confirmed_word.strip()

    if not confirmed or not variants:
        raise HTTPException(status_code=400, detail="Invalid data")

    # 全セグメントで variants → confirmed_word に置換
    segments = db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ).all()

    replaced_count = 0
    for seg in segments:
        text = seg.text_content or ""
        new_text = text
        for variant in variants:
            if variant != confirmed:
                new_text = new_text.replace(variant, confirmed)
        if new_text != text:
            seg.text_content = new_text
            seg.updated_at = datetime.now(timezone.utc)
            replaced_count += 1

    # 語彙辞書に登録
    if body.register_vocabulary:
        existing = db.scalar(
            select(TranscriptVocabulary)
            .where(TranscriptVocabulary.transcript_id == transcript_id)
            .where(TranscriptVocabulary.word == confirmed)
        )
        if not existing:
            db.add(TranscriptVocabulary(
                transcript_id=transcript_id,
                word=confirmed,
                meaning=cluster.get("note", "") or None,
                created_by_user_id=user["id"],
            ))

    # クラスターを "applied" としてマーク（再表示しない）
    clusters[body.cluster_index]["applied"] = True
    pickup_data = {"words": words, "clusters": clusters}
    transcript.pickup_suggestions = _json.dumps(pickup_data, ensure_ascii=False)

    db.commit()
    return JSONResponse({"replaced_count": replaced_count, "confirmed_word": confirmed})


# ── 常用語辞書（ユーザー全体） ─────────────────────────────────────────


@router.get("/api/user/vocabulary")
async def list_user_vocabulary(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    rows = list(db.scalars(
        select(UserVocabulary)
        .where(UserVocabulary.user_id == user["id"])
        .order_by(UserVocabulary.id)
    ))
    return JSONResponse([
        {"id": v.id, "word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""}
        for v in rows
    ])


@router.post("/api/user/vocabulary", status_code=status.HTTP_201_CREATED)
async def add_user_vocabulary(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    payload: Annotated[dict, Body()],
) -> JSONResponse:
    word = str(payload.get("word") or "").strip()[:200]
    if not word:
        raise HTTPException(status_code=422, detail={"code": "WORD_REQUIRED"})
    vocab = UserVocabulary(
        user_id=user["id"],
        word=word,
        meaning=str(payload.get("meaning") or "").strip() or None,
        reading=str(payload.get("reading") or "").strip()[:200] or None,
    )
    db.add(vocab)
    db.commit()
    db.refresh(vocab)
    return JSONResponse({"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning or "", "reading": vocab.reading or ""})


@router.delete("/api/user/vocabulary/{vocab_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user_vocabulary(
    vocab_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    vocab = db.get(UserVocabulary, vocab_id)
    if not vocab or vocab.user_id != user["id"]:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    db.delete(vocab)
    db.commit()
    return Response(status_code=204)


@router.patch("/api/user/vocabulary/{vocab_id}")
async def update_user_vocabulary(
    vocab_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    payload: Annotated[dict, Body()],
) -> JSONResponse:
    vocab = db.get(UserVocabulary, vocab_id)
    if not vocab or vocab.user_id != user["id"]:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    word = str(payload.get("word") or "").strip()[:200]
    if not word:
        raise HTTPException(status_code=422, detail={"code": "WORD_REQUIRED"})
    vocab.word = word
    vocab.meaning = str(payload.get("meaning") or "").strip() or None
    vocab.reading = str(payload.get("reading") or "").strip()[:200] or None
    db.commit()
    db.refresh(vocab)
    return JSONResponse({"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning or "", "reading": vocab.reading or ""})


# ── 話者一括リネーム ───────────────────────────────────────────────────


# ── エクスポート ───────────────────────────────────────────────────────


def _format_time_hms(seconds: float) -> str:
    """秒数を HH:MM:SS 形式に整形（時間が 0 なら MM:SS）。"""
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _format_time_srt(seconds: float) -> str:
    """SRT 形式のタイムコード（HH:MM:SS,mmm）。"""
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    ms = int((seconds - total) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _resolve_speaker_name(seg: Segment, name_map: dict[str, str]) -> str:
    """セグメントの表示名を解決する。segment.display_name 優先、なければ speakers から。"""
    if seg.display_name:
        return seg.display_name
    return name_map.get(seg.speaker_label, seg.speaker_label)


def _build_meta_block(
    transcript: "Transcript",
    speakers: list | None = None,
    segments: list | None = None,
) -> list[str]:
    """MTGメタ情報のテキスト行リストを返す（空の場合は空リスト）。

    speakers が渡された場合、【参加者】セクションを追加する。
    segments が渡された場合、セグメント側の display_name を優先して話者名を解決する。
    これにより個別リネームのみ行った場合も正しい名前がエクスポートされる。
    """
    from datetime import timezone as _tz
    lines: list[str] = []
    has_mtg = any([
        transcript.meeting_date,
        transcript.meeting_location,
        transcript.overview,
        transcript.meeting_purpose,
        transcript.meeting_agenda,
    ])
    if has_mtg:
        lines.append("【MTG情報】")
        if transcript.meeting_date:
            dt = transcript.meeting_date
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz.utc)
            try:
                import zoneinfo
                jst = zoneinfo.ZoneInfo("Asia/Tokyo")
                dt = dt.astimezone(jst)
            except Exception:
                pass
            lines.append(f"日時: {dt.strftime('%Y年%m月%d日 %H:%M')}")
        if transcript.meeting_location:
            lines.append(f"場所: {transcript.meeting_location}")
        if transcript.overview:
            lines.append(f"概要: {transcript.overview}")
        if transcript.meeting_purpose:
            lines.append(f"目的: {transcript.meeting_purpose}")
        if transcript.meeting_agenda:
            lines.append("アジェンダ:")
            lines.append(transcript.meeting_agenda)
    if speakers:
        # セグメントの display_name（個別リネーム済み）で Speaker.display_name を上書き。
        # 各 speaker_label で最も多く使われている display_name を採用する。
        effective: dict[str, str] = {s.speaker_label: s.display_name for s in speakers}
        if segments:
            from collections import Counter
            _counts: dict[str, Counter] = {}
            for seg in segments:
                if seg.display_name:
                    _counts.setdefault(seg.speaker_label, Counter())[seg.display_name] += 1
            for label, counter in _counts.items():
                if counter:
                    effective[label] = counter.most_common(1)[0][0]

        if lines:
            lines.append("")
        lines.append("【参加者】")
        for s in speakers:
            parts = [effective.get(s.speaker_label, s.display_name)]
            if s.person:
                if s.person.company:
                    parts.append(s.person.company)
                detail = s.person.job_title or s.person.role
                if detail:
                    parts.append(detail)
            lines.append("  " + " / ".join(parts))
    return lines


def _extract_comment_urls(segments: list[Segment], name_map: dict[str, str]) -> list[dict]:
    """セグメントコメントからURLを抽出して [{url, timestamp, speaker, note}] を返す。"""
    import re as _re
    _url_re = _re.compile(r'https?://\S+')
    results: list[dict] = []
    seen: set[str] = set()
    for seg in segments:
        if not seg.comment:
            continue
        for url in _url_re.findall(seg.comment):
            if url in seen:
                continue
            seen.add(url)
            name = _resolve_speaker_name(seg, name_map)
            ts = _format_time_hms(seg.start_seconds)
            note = _url_re.sub('', seg.comment).strip(' 。、・:：　')
            results.append({"url": url, "timestamp": ts, "speaker": name, "note": note or None})
    return results


def _calculate_quality_score(
    transcript: Transcript,
    segments: list[Segment],
    speakers: list[Speaker],
    vocab_items: list[dict],
) -> dict:
    import re as _re

    score = 0
    breakdown = []
    improvements = []
    _unnamed = _re.compile(r"^未設定話者")

    # 話者確定 (25pt)
    # Speaker.display_name だけでなく Segment.display_name の実効名も考慮する。
    # 個別セグメントのみリネームした場合、Speaker テーブルは更新されないため。
    _seg_names_by_label: dict[str, set[str]] = {}
    for _seg in segments:
        if _seg.display_name:
            _seg_names_by_label.setdefault(_seg.speaker_label, set()).add(_seg.display_name)

    total_sp = len(speakers)
    named_sp = 0
    for _s in speakers:
        if not _unnamed.match(_s.display_name or ""):
            named_sp += 1
        elif any(not _unnamed.match(n) for n in _seg_names_by_label.get(_s.speaker_label, set())):
            named_sp += 1

    if total_sp == 0:
        sp_pts = 0
    else:
        sp_pts = round(25 * named_sp / total_sp)
    score += sp_pts
    breakdown.append({"label": "話者の確定", "points": sp_pts, "max": 25,
                       "detail": f"{named_sp}/{total_sp}人が設定済み"})
    unnamed_count = total_sp - named_sp
    if unnamed_count > 0:
        improvements.append(f"話者名を設定する（{unnamed_count}人が未設定）")

    # 手動編集の痕跡 (30pt)
    # 3% 以上 または 絶対数 5 以上で初めてポイントを付与。
    # 極少数（1〜2件）の偶発的な編集がカウントされるのを防ぐ。
    total_s = len(segments)
    edited = sum(1 for s in segments if s.is_edited)
    edit_ratio = edited / total_s if total_s > 0 else 0
    if total_s == 0 or edited == 0:
        ed_pts = 0
    elif edit_ratio >= 0.3:
        ed_pts = 30
    elif edit_ratio >= 0.1:
        ed_pts = 20
    elif edit_ratio >= 0.03 or edited >= 5:
        ed_pts = 10
    else:
        ed_pts = 0
    score += ed_pts
    breakdown.append({"label": "手動編集の痕跡", "points": ed_pts, "max": 30,
                       "detail": f"{edited}セグメントを手動で確認・編集"})
    if ed_pts == 0:
        improvements.append("セグメントを手動で確認・修正する")

    # 固有名詞辞書 (20pt)
    vc = len(vocab_items)
    if vc >= 5:
        v_pts = 20
    elif vc >= 3:
        v_pts = 15
    elif vc >= 1:
        v_pts = 8
    else:
        v_pts = 0
    score += v_pts
    breakdown.append({"label": "固有名詞辞書", "points": v_pts, "max": 20,
                       "detail": f"{vc}語が登録済み"})
    if vc == 0:
        improvements.append("固有名詞を辞書に登録する")
    elif vc < 3:
        improvements.append("さらに固有名詞を登録する")

    # 内容確認・整文 (15pt)
    # 人間が編集 + AI整文を両方行うのが最高。人による編集の方が整文のみより信頼性が高い。
    polished = sum(1 for s in segments if s.is_polished)
    edited_and_polished = sum(1 for s in segments if s.is_edited and s.is_polished)
    edited_only = sum(1 for s in segments if s.is_edited and not s.is_polished)
    polished_only = sum(1 for s in segments if s.is_polished and not s.is_edited)
    if total_s == 0:
        p_pts = 0
        p_detail = "未実施"
    elif edited_and_polished >= 1 and (edited_and_polished / total_s >= 0.1 or edited_and_polished >= 3):
        p_pts = 15
        p_detail = f"編集＋整文済み {edited_and_polished}件"
    elif edited_only >= 1 and (edit_ratio >= 0.1 or edited_only >= 3):
        p_pts = 10
        p_detail = f"手動編集確認済み {edited_only}件（整文も実行するとさらに向上）"
    elif polished_only >= 1 and polished / total_s >= 0.2:
        p_pts = 6
        p_detail = f"整文済み {polished_only}件（内容を手動確認するとさらに向上）"
    elif polished >= 1:
        p_pts = 3
        p_detail = f"整文済み {polished}件"
    else:
        p_pts = 0
        p_detail = "未実施"
    score += p_pts
    breakdown.append({"label": "内容確認・整文", "points": p_pts, "max": 15,
                       "detail": p_detail})
    if polished == 0 and edited == 0:
        improvements.append("整文を実行するか、セグメントを手動で確認・編集する")
    elif polished == 0:
        improvements.append("整文を実行して内容をAIにチェックさせる")
    elif edited_and_polished == 0:
        improvements.append("整文後に内容を手動で確認・編集するとさらに品質が上がる")

    # MTGメタ情報 (10pt)
    ctx_pts = 0
    if transcript.meeting_purpose:
        ctx_pts += 4
    if transcript.meeting_agenda:
        ctx_pts += 3
    if transcript.meeting_date or transcript.meeting_location:
        ctx_pts += 3
    score += ctx_pts
    breakdown.append({"label": "MTGメタ情報", "points": ctx_pts, "max": 10,
                       "detail": "目的・議題・日時など"})
    if ctx_pts < 7:
        improvements.append("MTG情報（目的・議題）を入力する")

    # コメントに関するヒント（スコアには影響しない）
    # コメントは整文AI に segment 単位で直接渡され、文脈補完に活用される
    commented = sum(1 for s in segments if s.comment)
    tips: list[str] = []
    if commented == 0 and total_s > 0:
        tips.append("💬 セグメントへのコメントは整文AIに直接届きます。「この発言は○○の件について」など会話の背景を書くと、主語補完や言い換えの精度が上がります")

    if score >= 80:
        level = "trusted"
        level_label = "✅ 信頼できるコンテキスト"
    elif score >= 50:
        level = "partial"
        level_label = "⚠️ 部分的に確認済み"
    else:
        level = "unverified"
        level_label = "🔴 AI生成・未検証"

    return {
        "score": score,
        "level": level,
        "level_label": level_label,
        "breakdown": breakdown,
        "improvements": improvements,
        "tips": tips,
    }


def _build_export_txt(
    segments: list[Segment],
    name_map: dict[str, str],
    vocab_items: list[dict] | None = None,
    meta_lines: list[str] | None = None,
    quality_stamp: str | None = None,
    ref_urls: list[dict] | None = None,
) -> str:
    lines: list[str] = []
    if meta_lines:
        lines.extend(meta_lines)
        lines.append("")
    if vocab_items:
        lines.append("──── 固有名詞辞書 ────")
        for v in vocab_items:
            entry = v["word"]
            if v.get("reading"):
                entry += f"（読み: {v['reading']}）"
            if v.get("meaning"):
                entry += f": {v['meaning']}"
            lines.append(entry)
        lines.append("")
    for seg in segments:
        name = _resolve_speaker_name(seg, name_map)
        ts = _format_time_hms(seg.start_seconds)
        lines.append(f"[{ts} {name}]")
        lines.append(seg.text_content)
        if seg.comment:
            lines.append(f"# {seg.comment}")
        lines.append("")

    if ref_urls:
        lines.append("")
        lines.append("══════════════════════════════════════════")
        lines.append("【参照リンク一覧】")
        lines.append("このドキュメントをAIで分析する際は、以下のURLの内容も合わせて参照してください。")
        lines.append("")
        for r in ref_urls:
            entry = f"- [{r['timestamp']} {r['speaker']}] {r['url']}"
            if r.get("note"):
                entry += f"（{r['note']}）"
            lines.append(entry)
        lines.append("══════════════════════════════════════════")

    if quality_stamp:
        lines.append(quality_stamp)

    return "\n".join(lines).rstrip() + "\n"


def _build_export_srt(segments: list[Segment], name_map: dict[str, str]) -> str:
    parts: list[str] = []
    for i, seg in enumerate(segments, 1):
        name = _resolve_speaker_name(seg, name_map)
        parts.append(str(i))
        parts.append(
            f"{_format_time_srt(seg.start_seconds)} --> {_format_time_srt(seg.end_seconds)}"
        )
        text_line = f"[{name}] {seg.text_content}"
        if seg.comment:
            text_line += f"\n# {seg.comment}"
        parts.append(text_line)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def _build_export_json(
    transcript: Transcript,
    segments: list[Segment],
    name_map: dict[str, str],
    vocab_items: list[dict] | None = None,
    meta_lines: list[str] | None = None,
    speakers: list | None = None,
    quality_data: dict | None = None,
    ref_urls: list[dict] | None = None,
) -> str:
    import json
    from datetime import timezone as _tz

    meta: dict = {}
    if meta_lines:
        if transcript.meeting_date:
            dt = transcript.meeting_date
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz.utc)
            meta["meeting_date"] = dt.isoformat()
        if transcript.meeting_location:
            meta["meeting_location"] = transcript.meeting_location
        if transcript.overview:
            meta["overview"] = transcript.overview
        if transcript.meeting_purpose:
            meta["meeting_purpose"] = transcript.meeting_purpose
        if transcript.meeting_agenda:
            meta["meeting_agenda"] = transcript.meeting_agenda
    if speakers and meta_lines:
        participants = []
        for s in speakers:
            entry: dict = {"name": s.display_name}
            if s.person:
                if s.person.company:
                    entry["company"] = s.person.company
                if s.person.job_title:
                    entry["job_title"] = s.person.job_title
                if s.person.role:
                    entry["role"] = s.person.role
            participants.append(entry)
        meta["participants"] = participants

    data = {
        "version": 1,
        **({"meta": meta} if meta else {}),
        "transcript": {
            "id": transcript.id,
            "filename": transcript.original_filename,
            "audio_duration_seconds": transcript.audio_duration_seconds,
            "created_at": (
                transcript.created_at.isoformat() if transcript.created_at else None
            ),
            "completed_at": (
                transcript.completed_at.isoformat()
                if transcript.completed_at
                else None
            ),
        },
        "speakers": [
            {"speaker_label": label, "display_name": name}
            for label, name in name_map.items()
        ],
        "vocabulary": [
            {"word": v["word"], "reading": v.get("reading") or "", "meaning": v.get("meaning") or ""}
            for v in (vocab_items or [])
        ],
        "segments": [
            {
                "order_index": s.order_index,
                "start_seconds": s.start_seconds,
                "end_seconds": s.end_seconds,
                "speaker_label": s.speaker_label,
                "display_name": s.display_name,
                "text": s.text_content,
                "speaker": _resolve_speaker_name(s, name_map),
                "comment": s.comment,
            }
            for s in segments
        ],
    }

    if ref_urls:
        data["references"] = {
            "ai_instruction": "以下のURLを参照してからこのドキュメントを分析してください。",
            "urls": [
                {"url": r["url"], "timestamp": r["timestamp"], "speaker": r["speaker"],
                 **({"note": r["note"]} if r.get("note") else {})}
                for r in ref_urls
            ],
        }

    if quality_data:
        data["quality"] = quality_data

    return json.dumps(data, ensure_ascii=False, indent=2)


@router.get("/api/transcripts/{transcript_id}/export")
async def export_transcript(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    format: str = "txt",
    include_vocab: bool = True,
    include_meta: bool = True,
) -> Response:
    """文字起こしを TXT / SRT / JSON でダウンロード。"""
    settings = load_settings()
    transcript = db.get(Transcript, transcript_id)
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not is_admin and not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    segments = list(
        db.scalars(
            select(Segment)
            .where(Segment.transcript_id == transcript_id)
            .order_by(Segment.order_index)
        )
    )
    speakers = list(
        db.scalars(
            select(Speaker).where(Speaker.transcript_id == transcript_id)
        )
    )
    name_map = {s.speaker_label: s.display_name for s in speakers}

    # 固有名詞辞書（PJT辞書 + 個別辞書）を収集してエクスポートに添付
    vocab_items: list[dict] = []
    if transcript.project_id:
        proj_vocab = list(db.scalars(
            select(ProjectVocabulary)
            .where(ProjectVocabulary.project_id == transcript.project_id)
            .order_by(ProjectVocabulary.id)
        ))
        vocab_items.extend({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""} for v in proj_vocab)
    transcript_vocab = list(db.scalars(
        select(TranscriptVocabulary)
        .where(TranscriptVocabulary.transcript_id == transcript_id)
        .order_by(TranscriptVocabulary.id)
    ))
    existing_vocab_words = {v["word"].lower() for v in vocab_items}
    for v in transcript_vocab:
        if v.word.lower() not in existing_vocab_words:
            vocab_items.append({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""})
            existing_vocab_words.add(v.word.lower())
    user_vocab = list(db.scalars(
        select(UserVocabulary)
        .where(UserVocabulary.user_id == user["id"])
        .order_by(UserVocabulary.id)
    ))
    for v in user_vocab:
        if v.word.lower() not in existing_vocab_words:
            vocab_items.append({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""})

    # この音声の本文テキストに実際に登場する単語のみに絞る
    full_text = " ".join(s.text_content or "" for s in segments)
    vocab_items = [v for v in vocab_items if v["word"] and v["word"] in full_text]

    meta_lines = _build_meta_block(transcript, speakers if include_meta else None, segments if include_meta else None) if include_meta else None
    export_vocab = (vocab_items or None) if include_vocab else None

    quality = _calculate_quality_score(transcript, segments, speakers, vocab_items)
    ref_urls = _extract_comment_urls(segments, name_map) or None

    def _build_quality_stamp(q: dict) -> str:
        lines = ["", "══════════════════════════════════════════"]
        lines.append(f"コンテキスト品質: {q['level_label']}（スコア: {q['score']}/100）")
        if q["improvements"]:
            lines.append("AIツールへ入力する前に改善できる項目:")
            for imp in q["improvements"]:
                lines.append(f"  ・{imp}")
        else:
            lines.append("このドキュメントは人間によって確認・整備されています。")
        lines.append("Generated by Noto")
        lines.append("══════════════════════════════════════════")
        return "\n".join(lines)

    fmt = format.lower()
    if fmt == "txt":
        stamp = _build_quality_stamp(quality)
        content = _build_export_txt(segments, name_map, export_vocab, meta_lines, stamp, ref_urls)
        media_type = "text/plain; charset=utf-8"
        ext = "txt"
    elif fmt == "srt":
        content = _build_export_srt(segments, name_map)
        media_type = "application/x-subrip; charset=utf-8"
        ext = "srt"
    elif fmt == "json":
        content = _build_export_json(transcript, segments, name_map, export_vocab, meta_lines, speakers if include_meta else None, quality, ref_urls)
        media_type = "application/json; charset=utf-8"
        ext = "json"
    else:
        raise HTTPException(
            status_code=400,
            detail={"code": "UNKNOWN_FORMAT", "message": "未対応の形式です"},
        )

    # ファイル名: リネームがあれば title、なければ original_filename（拡張子除く）
    import os

    raw_name = transcript_display_name(transcript)
    base = os.path.splitext(raw_name)[0] or "transcript"
    download_name = f"{base}.{ext}"

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                # RFC 5987 形式で日本語ファイル名を扱う
                f"attachment; filename*=UTF-8''{_urlencode_filename(download_name)}"
            )
        },
    )


@router.post("/api/transcripts/{transcript_id}/export/google-docs")
async def export_to_google_docs(
    request: Request,
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    include_vocab: bool = True,
    include_meta: bool = True,
) -> JSONResponse:
    """Google Drive に Google Doc として書き起こしを作成し、URL を返す。"""
    import httpx
    import json
    import time

    settings = load_settings()
    transcript = db.get(Transcript, transcript_id)
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not is_admin and not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    # Google アクセストークンの取得・有効期限チェック（期限切れなら refresh_token で自動更新）
    access_token: str = request.session.get("google_access_token", "")
    expires_at: int = request.session.get("google_token_expires_at", 0)
    token_expired = not access_token or (expires_at and time.time() > expires_at - 60)

    if token_expired:
        # DB から refresh_token を取得して自動更新を試みる
        db_user = db.get(User, user["id"])
        refresh_token = db_user.google_refresh_token if db_user else None
        if refresh_token:
            try:
                async with httpx.AsyncClient(timeout=10.0) as _rc:
                    _r = await _rc.post(
                        "https://oauth2.googleapis.com/token",
                        data={
                            "client_id": settings.google_oauth_client_id,
                            "client_secret": settings.google_oauth_client_secret,
                            "refresh_token": refresh_token,
                            "grant_type": "refresh_token",
                        },
                    )
                if _r.status_code == 200:
                    _new = _r.json()
                    access_token = _new["access_token"]
                    request.session["google_access_token"] = access_token
                    request.session["google_token_expires_at"] = int(time.time()) + _new.get("expires_in", 3600)
                    # Google が新しい refresh_token を発行した場合は DB に保存
                    if "refresh_token" in _new and db_user:
                        db_user.google_refresh_token = _new["refresh_token"]
                        db.commit()
                else:
                    raise HTTPException(
                        status_code=401,
                        detail={"code": "GOOGLE_AUTH_REQUIRED", "message": "Google への再ログインが必要です"},
                    )
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(
                    status_code=401,
                    detail={"code": "GOOGLE_AUTH_REQUIRED", "message": "Google への再ログインが必要です"},
                )
        else:
            raise HTTPException(
                status_code=401,
                detail={"code": "GOOGLE_AUTH_REQUIRED", "message": "Google への再ログインが必要です"},
            )

    # エクスポート用テキストを生成（TXT と同じ内容）
    segments = list(
        db.scalars(
            select(Segment)
            .where(Segment.transcript_id == transcript_id)
            .order_by(Segment.order_index)
        )
    )
    speakers = list(
        db.scalars(select(Speaker).where(Speaker.transcript_id == transcript_id))
    )
    name_map = {s.speaker_label: s.display_name for s in speakers}

    vocab_items: list[dict] = []
    if include_vocab:
        if transcript.project_id:
            proj_vocab = list(db.scalars(
                select(ProjectVocabulary)
                .where(ProjectVocabulary.project_id == transcript.project_id)
                .order_by(ProjectVocabulary.id)
            ))
            vocab_items.extend({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""} for v in proj_vocab)
        transcript_vocab = list(db.scalars(
            select(TranscriptVocabulary)
            .where(TranscriptVocabulary.transcript_id == transcript_id)
            .order_by(TranscriptVocabulary.id)
        ))
        existing_words = {v["word"].lower() for v in vocab_items}
        for v in transcript_vocab:
            if v.word.lower() not in existing_words:
                vocab_items.append({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""})
                existing_words.add(v.word.lower())
        user_vocab = list(db.scalars(
            select(UserVocabulary).where(UserVocabulary.user_id == user["id"]).order_by(UserVocabulary.id)
        ))
        for v in user_vocab:
            if v.word.lower() not in existing_words:
                vocab_items.append({"word": v.word, "reading": v.reading or "", "meaning": v.meaning or ""})
        full_text = " ".join(s.text_content or "" for s in segments)
        vocab_items = [v for v in vocab_items if v["word"] and v["word"] in full_text]

    meta_lines = _build_meta_block(transcript, speakers if include_meta else None, segments if include_meta else None) if include_meta else None
    txt_content = _build_export_txt(segments, name_map, vocab_items or None, meta_lines, None, None)

    # Google Drive multipart upload で Google Doc に変換
    import os
    raw_name = transcript_display_name(transcript)
    doc_title = os.path.splitext(raw_name)[0] or "文字起こし"

    boundary = "noto_gdocs_boundary_xK9mP"
    metadata = json.dumps({"name": doc_title, "mimeType": "application/vnd.google-apps.document"}).encode("utf-8")
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
        + metadata
        + f"\r\n--{boundary}\r\nContent-Type: text/plain; charset=UTF-8\r\n\r\n".encode()
        + txt_content.encode("utf-8")
        + f"\r\n--{boundary}--".encode()
    )

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            res = await client.post(
                "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,webViewLink",
                content=body,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": f"multipart/related; boundary={boundary}",
                },
            )
        logger.info("Google Drive API: status=%s", res.status_code)
        if res.status_code in (401, 403):
            # 401: トークン無効、403: スコープ不足 or Drive API 未有効化
            try:
                err_msg = res.json().get("error", {}).get("message", "")
            except Exception:
                err_msg = res.text[:200]
            logger.warning("Google Drive API 認証エラー: %s %s", res.status_code, err_msg)
            raise HTTPException(
                status_code=401,
                detail={"code": "GOOGLE_AUTH_REQUIRED", "message": f"Google Drive へのアクセスが拒否されました（{err_msg}）。ログアウト後に再度ログインしてください。"},
            )
        if not res.is_success:
            try:
                err_msg = res.json().get("error", {}).get("message", res.text[:200])
            except Exception:
                err_msg = res.text[:200]
            logger.error("Google Drive API エラー: %s %s", res.status_code, err_msg)
            raise HTTPException(status_code=502, detail={"code": "GOOGLE_API_ERROR", "message": f"Google Drive エラー（{res.status_code}）: {err_msg}"})
        data = res.json()
        return JSONResponse({"url": data["webViewLink"], "title": doc_title})
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail={"code": "TIMEOUT", "message": "Google Drive への接続がタイムアウトしました"})


def _urlencode_filename(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")


@router.get("/api/transcripts/{transcript_id}/quality-score")
async def get_quality_score(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """エクスポート品質スコアを返す。"""
    settings = load_settings()
    transcript = db.get(Transcript, transcript_id)
    is_admin = user["email"].lower() == settings.admin_email
    if transcript is None or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})
    if not is_admin and not _can_access(transcript, user["id"], db):
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    segments = list(db.scalars(
        select(Segment).where(Segment.transcript_id == transcript_id).order_by(Segment.order_index)
    ))
    speakers = list(db.scalars(
        select(Speaker).where(Speaker.transcript_id == transcript_id)
    ))

    vocab_items: list[dict] = []
    if transcript.project_id:
        for v in db.scalars(select(ProjectVocabulary).where(ProjectVocabulary.project_id == transcript.project_id)):
            vocab_items.append({"word": v.word})
    existing = {v["word"].lower() for v in vocab_items}
    for v in db.scalars(select(TranscriptVocabulary).where(TranscriptVocabulary.transcript_id == transcript_id)):
        if v.word.lower() not in existing:
            vocab_items.append({"word": v.word})
            existing.add(v.word.lower())
    for v in db.scalars(select(UserVocabulary).where(UserVocabulary.user_id == user["id"])):
        if v.word.lower() not in existing:
            vocab_items.append({"word": v.word})
            existing.add(v.word.lower())

    return JSONResponse(_calculate_quality_score(transcript, segments, speakers, vocab_items))


@router.post("/api/transcripts/{transcript_id}/segments/rename-by-name")
async def rename_segments_by_effective_name(
    transcript_id: int,
    payload: dict,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """画面上の表示名（effective name）が一致するセグメントをまとめて改名する。

    Notta 方式の「すべての○○ に適用」用エンドポイント。
    元の speaker_label は無視し、現在表示されている名前が ``from_name`` の
    セグメントすべてに対し ``segment.display_name = to_name`` を個別にセットする。

    payload: {"from_name": "話者A", "to_name": "山田さん"}
    """
    transcript = db.get(Transcript, transcript_id)
    is_owner, _ = _require_transcript_access(transcript, user, db)

    if not is_owner:
        share = _get_share(transcript.id, user["id"], db)
        if share is None or not share.can_edit_segments:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "セグメントの編集権限がありません"})

    from_name = (payload.get("from_name") or "").strip()
    to_name = (payload.get("to_name") or "").strip()
    if not from_name or not to_name:
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_NAME", "message": "名前は空にできません"},
        )

    segments = list(
        db.scalars(select(Segment).where(Segment.transcript_id == transcript_id))
    )
    speakers = list(
        db.scalars(select(Speaker).where(Speaker.transcript_id == transcript_id))
    )
    name_map = {s.speaker_label: s.display_name for s in speakers}

    matched_ids: list[int] = []
    for seg in segments:
        effective = seg.display_name or name_map.get(seg.speaker_label) or seg.speaker_label
        if effective == from_name:
            matched_ids.append(seg.id)

    # speaker_label ごとにセグメントをグループ化
    label_segments: dict[str, list] = {}
    for seg in segments:
        label_segments.setdefault(seg.speaker_label, []).append(seg)

    # 実際に書き換える
    matched_ids_set = set(matched_ids)
    for seg in segments:
        if seg.id in matched_ids_set:
            seg.display_name = to_name

    # Speaker レコードの更新は「そのラベルの全セグメントが from_name だった場合」のみ。
    # 一部だけ一致するラベルを更新すると display_name=NULL のセグメントが
    # 意図せず to_name に変わってしまうため。
    speaker_map = {s.speaker_label: s for s in speakers}
    for label, label_segs in label_segments.items():
        all_match = all(
            (s.display_name or name_map.get(s.speaker_label) or s.speaker_label) == from_name
            for s in label_segs
        )
        if all_match and label in speaker_map:
            speaker_map[label].display_name = to_name
            _link_speaker_to_person(speaker_map[label], to_name, user["id"], db)

    _record_speaker_history(user["id"], to_name, db)
    db.commit()

    return JSONResponse(
        {
            "from_name": from_name,
            "to_name": to_name,
            "segment_ids": matched_ids,
        }
    )
