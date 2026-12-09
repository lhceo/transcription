"""プロジェクト管理（大テーマ → プロジェクト）のHTTPルート。"""

from __future__ import annotations

import asyncio as _asyncio
import logging
import math as _math
import time as _time
import uuid as _uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from backend.auth.dependencies import CurrentUser
from backend.config import APP_VERSION, load_settings
from backend.db import SessionLocal, get_db
from backend.db.models import Attachment, Person, PolishLog, Project, ProjectMember, ProjectVocabulary, Segment, Speaker, Theme, Transcript, TranscriptShare, TranscriptVocabulary, User, UserVocabulary
from datetime import timezone as _tz
from backend.transcribe.cost import get_anthropic_balance_summary, get_cost_summary
from backend.transcribe.display import has_stored_audio, transcript_display_name
from backend.transcribe.retention import expiry_status
from backend.transcribe.storage_usage import get_summary as get_storage_summary
from backend.transcribe.polish import (
    MODELS as POLISH_MODELS,
    _SAFE_OUTPUT_TOKENS as _POLISH_SAFE_TOKENS,
    build_context_text,
    estimate_tokens,
    estimate_cost,
    pickup_proper_nouns,
    extract_word_contexts,
    run_polish,
    fetch_url_contexts,
)

logger = logging.getLogger(__name__)

# 整文バックグラウンドジョブのインメモリストア
# {job_id: {status, batch_done, batch_total, started_at, result?, error?}}
_polish_jobs: dict[str, dict] = {}

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=_TEMPLATES_DIR)
templates.env.globals["display_name"] = transcript_display_name
templates.env.globals["has_audio"] = has_stored_audio
templates.env.globals["expiry_status"] = expiry_status
templates.env.globals["storage_usage"] = get_storage_summary
templates.env.globals["cost_usage"] = get_cost_summary
templates.env.globals["anthropic_balance"] = get_anthropic_balance_summary

router = APIRouter()

settings = load_settings()


# ── Pydantic スキーマ ────────────────────────────────────────────────────────

class ThemeCreate(BaseModel):
    name: str
    description: str | None = None


class ThemeUpdate(BaseModel):
    name: str | None = None
    description: str | None = None


class ProjectCreate(BaseModel):
    name: str
    description: str | None = None


class ProjectUpdate(BaseModel):
    name: str | None = None
    description: str | None = None


class MemberAdd(BaseModel):
    user_id: int | None = None
    name: str | None = None
    company: str | None = None
    job_title: str | None = None
    project_role: str | None = None


class ParticipantMemberAdd(BaseModel):
    name: str


class MemberUpdate(BaseModel):
    name: str | None = None
    company: str | None = None
    job_title: str | None = None
    project_role: str | None = None


class VocabularyAdd(BaseModel):
    word: str
    meaning: str | None = None
    reading: str | None = None


class VocabularyUpdate(BaseModel):
    word: str | None = None
    meaning: str | None = None
    reading: str | None = None


class TranscriptMetadataUpdate(BaseModel):
    meeting_date: str | None = None       # ISO 8601 文字列、フロントから渡す
    meeting_location: str | None = None
    overview: str | None = None
    meeting_purpose: str | None = None
    meeting_agenda: str | None = None
    meeting_participants: list[str] | None = None  # 参加者名リスト


class ProfileUpdate(BaseModel):
    company: str | None = None
    job_title: str | None = None


class PersonCreate(BaseModel):
    name: str
    company: str | None = None
    job_title: str | None = None
    role: str | None = None


class PersonUpdate(BaseModel):
    name: str | None = None
    company: str | None = None
    job_title: str | None = None
    role: str | None = None


# ── ヘルパー ────────────────────────────────────────────────────────────────

def _get_project_or_404(project_id: int, user_id: int, db: Session) -> Project:
    """プロジェクトを取得する。存在しない or 他ユーザーのものなら 404。"""
    proj = db.get(Project, project_id)
    if not proj or proj.created_by_user_id != user_id:
        raise HTTPException(status_code=404, detail="プロジェクトが見つかりません")
    return proj


def _get_theme_or_404(theme_id: int, user_id: int, db: Session) -> Theme:
    theme = db.get(Theme, theme_id)
    if not theme or theme.created_by_user_id != user_id:
        raise HTTPException(status_code=404, detail="テーマが見つかりません")
    return theme


def _common_ctx(user: dict, db: Session) -> dict:
    """全ページで共通のテンプレートコンテキスト。"""
    return {
        "app_version": APP_VERSION,
        "env": settings.env,
        "user": user,
        "is_admin": user["email"].lower() == settings.admin_email,
    }


def _member_display_name(member: ProjectMember) -> str:
    """メンバーの表示名を返す（社内ユーザーなら DB の name、社外なら入力 name）。"""
    if member.user:
        return member.user.name
    return member.name or "（名前なし）"


# ── テーマ ─────────────────────────────────────────────────────────────────

@router.get("/themes", response_class=HTMLResponse)
async def themes_page(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """テーマ一覧ページ。"""
    themes = list(
        db.scalars(
            select(Theme)
            .options(selectinload(Theme.projects))
            .where(Theme.created_by_user_id == user["id"])
            .order_by(Theme.created_at.desc())
        )
    )
    standalone = list(
        db.scalars(
            select(Project)
            .where(
                Project.theme_id.is_(None),
                Project.created_by_user_id == user["id"],
            )
            .order_by(Project.created_at.desc())
        )
    )
    ctx = _common_ctx(user, db)
    ctx.update({"themes": themes, "standalone_projects": standalone})
    return templates.TemplateResponse(request, "themes.html", ctx)


@router.post("/api/themes", status_code=status.HTTP_201_CREATED)
async def create_theme(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ThemeCreate,
) -> JSONResponse:
    """テーマを作成する。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="テーマ名は必須です")
    theme = Theme(
        name=name,
        description=body.description,
        created_by_user_id=user["id"],
    )
    db.add(theme)
    db.commit()
    db.refresh(theme)
    return JSONResponse({"id": theme.id, "name": theme.name}, status_code=201)


@router.post("/api/themes/{theme_id}")
async def update_theme(
    theme_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ThemeUpdate,
) -> JSONResponse:
    """テーマを更新する。"""
    theme = _get_theme_or_404(theme_id, user["id"], db)
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="テーマ名は必須です")
        theme.name = name
    if body.description is not None:
        theme.description = body.description
    db.commit()
    return JSONResponse({"id": theme.id, "name": theme.name})


@router.delete("/api/themes/{theme_id}")
async def delete_theme(
    theme_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """テーマを削除する（配下のプロジェクトも cascade 削除）。"""
    theme = _get_theme_or_404(theme_id, user["id"], db)
    db.delete(theme)
    db.commit()
    return JSONResponse({"ok": True})


@router.post("/api/themes/{theme_id}/projects", status_code=status.HTTP_201_CREATED)
async def create_project_under_theme(
    theme_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ProjectCreate,
) -> JSONResponse:
    """テーマ配下にプロジェクトを作成する。"""
    _get_theme_or_404(theme_id, user["id"], db)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="プロジェクト名は必須です")
    proj = Project(
        theme_id=theme_id,
        name=name,
        description=body.description,
        created_by_user_id=user["id"],
    )
    db.add(proj)
    db.commit()
    db.refresh(proj)
    return JSONResponse({"id": proj.id, "name": proj.name}, status_code=201)


# ── プロジェクト ────────────────────────────────────────────────────────────

@router.post("/api/projects", status_code=status.HTTP_201_CREATED)
async def create_standalone_project(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ProjectCreate,
) -> JSONResponse:
    """スタンドアロンプロジェクト（theme_id=None）を作成する。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="プロジェクト名は必須です")
    proj = Project(
        theme_id=None,
        name=name,
        description=body.description,
        created_by_user_id=user["id"],
    )
    db.add(proj)
    db.commit()
    db.refresh(proj)
    return JSONResponse({"id": proj.id, "name": proj.name}, status_code=201)


def get_active_polish_jobs() -> list[dict]:
    """現在実行中の整文ジョブ一覧（インメモリ）。管理者向け。"""
    result = []
    for job_id, job in _polish_jobs.items():
        if job.get("status") == "running":
            result.append({
                "job_id": job_id,
                "transcript_id": job.get("transcript_id"),
                "batch_done": job.get("batch_done", 0),
                "batch_total": job.get("batch_total", 0),
                "started_at": job.get("started_at"),
            })
    return result


def get_polish_status_map(transcript_ids: list[int], db: Session) -> dict[int, str]:
    """transcript_id → 'running' | 'done' のマップを返す。ダッシュボード・プロジェクトページのバッジ表示用。"""
    from datetime import datetime, timedelta, timezone
    result: dict[int, str] = {}
    if not transcript_ids:
        return result
    id_set = set(transcript_ids)
    for job in _polish_jobs.values():
        tid = job.get("transcript_id")
        if tid not in id_set:
            continue
        if job.get("status") == "running":
            result[tid] = "running"
        elif job.get("status") == "reviewing" and tid not in result:
            result[tid] = "reviewing"
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    # DB上でrunning状態のログ（サーバー再起動で_polish_jobsが消えた場合のフォールバック）
    running_logs = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id.in_(transcript_ids))
        .where(PolishLog.job_status == 'running')
        .where(PolishLog.created_at >= cutoff)
    ).all()
    for log in running_logs:
        if log.transcript_id not in result:
            result[log.transcript_id] = "running"
    logs = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id.in_(transcript_ids))
        .where(PolishLog.pending_result.isnot(None))
        .where(PolishLog.created_at >= cutoff)
    ).all()
    for log in logs:
        if log.transcript_id not in result:
            result[log.transcript_id] = "done"
    return result


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_detail_page(
    project_id: int,
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """プロジェクト詳細ページ。"""
    proj = db.scalars(
        select(Project)
        .options(
            selectinload(Project.theme),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.vocabulary),
        )
        .where(Project.id == project_id, Project.created_by_user_id == user["id"])
    ).first()
    if not proj:
        raise HTTPException(status_code=404, detail="プロジェクトが見つかりません")

    # 関連文字起こし
    related_transcripts = list(
        db.scalars(
            select(Transcript)
            .where(Transcript.project_id == project_id)
            .where(Transcript.deleted_at.is_(None))
            .order_by(Transcript.created_at.desc())
        )
    )

    # 社内ユーザー一覧（メンバー追加用）
    all_users = list(db.scalars(
        select(User).where(~User.email.like('%@test.noto')).order_by(User.name)
    ))

    # プロジェクト内の音声データ由来の固有名詞（表示用・重複除去済み）
    project_vocab_words = {v.word.lower() for v in proj.vocabulary}
    all_transcript_vocab = list(db.scalars(
        select(TranscriptVocabulary)
        .join(Transcript, TranscriptVocabulary.transcript_id == Transcript.id)
        .where(
            Transcript.project_id == project_id,
            Transcript.deleted_at.is_(None),
        )
        .order_by(TranscriptVocabulary.word)
    ))
    seen_words: set[str] = set()
    transcript_vocab_items: list[dict] = []
    for v in all_transcript_vocab:
        key = v.word.lower()
        if key not in seen_words and key not in project_vocab_words:
            seen_words.add(key)
            transcript_vocab_items.append({"id": v.id, "transcript_id": v.transcript_id, "word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""})

    transcript_ids = [t.id for t in related_transcripts]
    polish_status_map = get_polish_status_map(transcript_ids, db)

    ctx = _common_ctx(user, db)
    ctx.update({
        "project": proj,
        "related_transcripts": related_transcripts,
        "all_users": all_users,
        "member_display_name": _member_display_name,
        "transcript_vocab_items": transcript_vocab_items,
        "polish_status_map": polish_status_map,
    })
    return templates.TemplateResponse(request, "project_detail.html", ctx)


@router.post("/api/projects/{project_id}")
async def update_project(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ProjectUpdate,
) -> JSONResponse:
    """プロジェクトを更新する。"""
    proj = _get_project_or_404(project_id, user["id"], db)
    update_fields = body.model_fields_set
    if "name" in update_fields or body.name is not None:
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="プロジェクト名は必須です")
        proj.name = name
    if "description" in update_fields:
        proj.description = body.description
    db.commit()
    return JSONResponse({"id": proj.id, "name": proj.name})


@router.delete("/api/projects/{project_id}")
async def delete_project(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """プロジェクトを削除する。

    project_id の FK は ON DELETE SET NULL のため、削除前に紐付き transcripts の
    project_id を NULL にするとリテンション免除が外れてしまう。
    そのため transcripts の deleted_at を現在時刻に設定してから削除する代わりに、
    紐付き transcript の completed_at を NULL にリセットして60日カウンターを維持
    するのではなく、project_id を維持したまま project 行を DELETE する。
    SQLite の ON DELETE SET NULL が走る前に completed_at をリセットして
    リテンション対象外フラグ相当を維持する必要がある。

    最もシンプルで安全な方法: 紐付き transcripts の project_id を None に
    セットする前に completed_at を現在時刻でリセットし、60日の猶予を与える。
    """
    proj = _get_project_or_404(project_id, user["id"], db)

    # 紐付き transcripts の completed_at をリセット（60日猶予を与える）
    # ON DELETE SET NULL で project_id が NULL になる前に実施
    linked_transcripts = list(db.scalars(
        select(Transcript).where(Transcript.project_id == project_id)
    ))
    from datetime import datetime, timezone as _tz2
    now = datetime.now(_tz2.utc)
    for t in linked_transcripts:
        t.completed_at = now
    db.flush()

    db.delete(proj)
    db.commit()
    return JSONResponse({"ok": True})


# ── メンバー ────────────────────────────────────────────────────────────────

@router.post("/api/projects/{project_id}/members", status_code=status.HTTP_201_CREATED)
async def add_member(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: MemberAdd,
) -> JSONResponse:
    """プロジェクトにメンバーを追加する。"""
    _get_project_or_404(project_id, user["id"], db)

    member = ProjectMember(
        project_id=project_id,
        user_id=body.user_id,
        name=body.name,
        company=body.company,
        job_title=body.job_title,
        project_role=body.project_role,
    )
    db.add(member)
    db.commit()
    db.refresh(member)

    # 社内ユーザーの場合は name を DB から引く
    display = _member_display_name(member)
    return JSONResponse({
        "id": member.id,
        "display_name": display,
        "company": member.company,
        "job_title": member.job_title,
        "project_role": member.project_role,
        "is_internal": member.user_id is not None,
    }, status_code=201)


@router.post("/api/projects/{project_id}/members/from-participant")
async def add_member_from_participant(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ParticipantMemberAdd,
) -> JSONResponse:
    """MTG参加者名からプロジェクトメンバーを追加する（名前重複チェックあり）。"""
    _get_project_or_404(project_id, user["id"], db)

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="name is required")

    existing = db.scalars(
        select(ProjectMember)
        .options(selectinload(ProjectMember.user))
        .where(ProjectMember.project_id == project_id)
    )
    for m in existing:
        display = m.user.name if m.user else (m.name or "")
        if display.strip().lower() == name.lower():
            return JSONResponse({"ok": True, "added": False})

    member = ProjectMember(project_id=project_id, name=name)
    db.add(member)
    db.commit()
    return JSONResponse({"ok": True, "added": True})


@router.post("/api/projects/{project_id}/members/{member_id}")
async def update_member(
    project_id: int,
    member_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: MemberUpdate,
) -> JSONResponse:
    """メンバー情報を更新する（project_role 等）。"""
    _get_project_or_404(project_id, user["id"], db)
    member = db.get(ProjectMember, member_id)
    if not member or member.project_id != project_id:
        raise HTTPException(status_code=404, detail="メンバーが見つかりません")

    fields = body.model_fields_set
    if 'name' in fields:
        member.name = body.name
    if 'company' in fields:
        member.company = body.company
    if 'job_title' in fields:
        member.job_title = body.job_title
    if 'project_role' in fields:
        member.project_role = body.project_role
    db.commit()
    display = _member_display_name(member)
    return JSONResponse({
        "id": member.id,
        "display_name": display,
        "company": member.company,
        "job_title": member.job_title,
        "project_role": member.project_role,
        "is_internal": member.user_id is not None,
    })


@router.delete("/api/projects/{project_id}/members/{member_id}")
async def delete_member(
    project_id: int,
    member_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """メンバーを削除する。"""
    _get_project_or_404(project_id, user["id"], db)
    member = db.get(ProjectMember, member_id)
    if not member or member.project_id != project_id:
        raise HTTPException(status_code=404, detail="メンバーが見つかりません")
    db.delete(member)
    db.commit()
    return JSONResponse({"ok": True})


# ── 固有名詞 ────────────────────────────────────────────────────────────────

@router.post("/api/projects/{project_id}/vocabulary", status_code=status.HTTP_201_CREATED)
async def add_vocabulary(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: VocabularyAdd,
) -> JSONResponse:
    """固有名詞を追加する。"""
    _get_project_or_404(project_id, user["id"], db)
    word = body.word.strip()
    if not word:
        raise HTTPException(status_code=400, detail={"code": "INVALID_WORD", "message": "単語が空です"})
    meaning = body.meaning.strip() if body.meaning else None
    reading = body.reading.strip() if body.reading else None
    vocab = ProjectVocabulary(project_id=project_id, word=word, meaning=meaning, reading=reading,
                               created_by_user_id=user["id"])
    db.add(vocab)
    db.commit()
    db.refresh(vocab)
    return JSONResponse({"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning, "reading": vocab.reading}, status_code=201)


@router.delete("/api/projects/{project_id}/vocabulary/{vocab_id}")
async def delete_vocabulary(
    project_id: int,
    vocab_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """固有名詞を削除する。"""
    _get_project_or_404(project_id, user["id"], db)
    vocab = db.get(ProjectVocabulary, vocab_id)
    if not vocab or vocab.project_id != project_id:
        raise HTTPException(status_code=404, detail="単語が見つかりません")
    # Only project owner or vocab creator can delete
    project = db.get(Project, project_id)
    if project.created_by_user_id != user["id"] and vocab.created_by_user_id not in (None, user["id"]):
        raise HTTPException(status_code=403, detail="削除権限がありません")
    db.delete(vocab)
    db.commit()
    return JSONResponse({"ok": True})


@router.patch("/api/projects/{project_id}/vocabulary/{vocab_id}")
async def update_vocabulary(
    project_id: int,
    vocab_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: VocabularyUpdate,
) -> JSONResponse:
    """固有名詞を更新する。"""
    _get_project_or_404(project_id, user["id"], db)
    vocab = db.get(ProjectVocabulary, vocab_id)
    if not vocab or vocab.project_id != project_id:
        raise HTTPException(status_code=404, detail="単語が見つかりません")
    # Only project owner or vocab creator can update
    project = db.get(Project, project_id)
    if project.created_by_user_id != user["id"] and vocab.created_by_user_id not in (None, user["id"]):
        raise HTTPException(status_code=403, detail="編集権限がありません")
    fields = body.model_fields_set
    if 'word' in fields:
        word = (body.word or "").strip()
        if not word:
            raise HTTPException(status_code=400, detail={"code": "INVALID_WORD", "message": "単語が空です"})
        vocab.word = word
    if 'reading' in fields:
        vocab.reading = body.reading.strip() if body.reading else None
    if 'meaning' in fields:
        vocab.meaning = body.meaning.strip() if body.meaning else None
    db.commit()
    db.refresh(vocab)
    return JSONResponse({"id": vocab.id, "word": vocab.word, "meaning": vocab.meaning or "", "reading": vocab.reading or ""})


@router.get("/api/projects/{project_id}/available-transcripts")
async def available_transcripts_for_project(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """このプロジェクトにまだ追加されていない完了済み文字起こし一覧を返す。"""
    _get_project_or_404(project_id, user["id"], db)
    rows = list(db.scalars(
        select(Transcript)
        .where(
            Transcript.user_id == user["id"],
            Transcript.status == "completed",
            Transcript.deleted_at.is_(None),
            (Transcript.project_id != project_id) | Transcript.project_id.is_(None),
        )
        .order_by(Transcript.created_at.desc())
        .limit(200)
    ))
    return JSONResponse([
        {
            "id": t.id,
            "name": transcript_display_name(t),
            "created_at": t.created_at.strftime("%Y/%m/%d"),
            "duration_seconds": t.audio_duration_seconds,
            "project_id": t.project_id,
        }
        for t in rows
    ])


class BatchAddTranscriptsBody(BaseModel):
    transcript_ids: list[int]


@router.post("/api/projects/{project_id}/batch-add-transcripts")
async def batch_add_transcripts(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: BatchAddTranscriptsBody,
) -> JSONResponse:
    """複数の文字起こしを一括でプロジェクトに追加する。"""
    _get_project_or_404(project_id, user["id"], db)
    added = 0
    total_imported = 0
    existing_names = {
        (m.name or "").lower()
        for m in db.scalars(
            select(ProjectMember).where(ProjectMember.project_id == project_id)
        )
    }
    for tid in body.transcript_ids[:50]:
        transcript = db.get(Transcript, tid)
        if transcript is None or transcript.user_id != user["id"] or transcript.deleted_at:
            continue
        if transcript.project_id == project_id:
            continue
        transcript.project_id = project_id
        added += 1
        # 話者→People リンクからメンバーを自動取り込み
        speakers = list(db.scalars(
            select(Speaker)
            .options(selectinload(Speaker.person))
            .where(Speaker.transcript_id == tid, Speaker.person_id.isnot(None))
        ))
        for s in speakers:
            p = s.person
            if p is None or p.name.lower() in existing_names:
                continue
            db.add(ProjectMember(
                project_id=project_id,
                name=p.name,
                company=p.company or "",
                job_title=p.job_title or "",
                user_id=None,
            ))
            existing_names.add(p.name.lower())
            total_imported += 1
    db.commit()
    return JSONResponse({"added": added, "members_imported": total_imported})


# ── アップロードフォーム用 API ───────────────────────────────────────────────

@router.get("/api/themes-list")
async def themes_list(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """テーマ一覧（プロジェクト情報込み）を返す。"""
    themes = list(
        db.scalars(
            select(Theme)
            .options(selectinload(Theme.projects))
            .where(Theme.created_by_user_id == user["id"])
            .order_by(Theme.created_at.desc())
        )
    )
    result = [
        {
            "id": t.id,
            "name": t.name,
            "description": t.description,
            "projects": [{"id": p.id, "name": p.name} for p in t.projects],
        }
        for t in themes
    ]
    return JSONResponse(result)


@router.get("/api/projects-list")
async def projects_list(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """プロジェクト一覧（アップロードフォーム選択 + プロジェクトページ共用）。"""
    count_sq = (
        select(Transcript.project_id, func.count().label("cnt"))
        .where(Transcript.deleted_at.is_(None))
        .group_by(Transcript.project_id)
        .subquery()
    )
    rows = db.execute(
        select(Project, count_sq.c.cnt)
        .outerjoin(count_sq, Project.id == count_sq.c.project_id)
        .where(Project.created_by_user_id == user["id"])
        .order_by(Project.name)
    ).all()
    result = [
        {
            "id": p.id,
            "name": p.name,
            "transcript_count": cnt or 0,
        }
        for p, cnt in rows
    ]
    return JSONResponse(result)


@router.get("/api/projects/{project_id}/context")
async def project_context(
    project_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """アップロード時に使うプロジェクトコンテキストを返す。
    vocabulary はテーマの vocabulary + プロジェクトの vocabulary を合算。
    """
    proj = db.scalars(
        select(Project)
        .options(
            selectinload(Project.theme).selectinload(Theme.projects)
            .selectinload(Project.vocabulary),
            selectinload(Project.members).selectinload(ProjectMember.user),
            selectinload(Project.vocabulary),
        )
        .where(Project.id == project_id, Project.created_by_user_id == user["id"])
    ).first()
    if not proj:
        raise HTTPException(status_code=404, detail="プロジェクトが見つかりません")

    # 固有名詞: プロジェクト分 + テーマ配下の全プロジェクトからではなく、
    # 「テーマ自体の vocabulary」は Theme モデルには無いので
    # プロジェクトの語彙のみを使う（仕様上テーマレベルの語彙は ProjectVocabulary で管理）
    vocab_words = [{"word": v.word, "meaning": v.meaning, "reading": v.reading or ""} for v in proj.vocabulary]

    members_out = []
    for m in proj.members:
        members_out.append({
            "display_name": _member_display_name(m),
            "project_role": m.project_role or "",
        })

    return JSONResponse({
        "members": members_out,
        "vocabulary": vocab_words,
        "member_count": len(members_out),
    })


# ── 文字起こし OKF メタ情報 ──────────────────────────────────────────────────

@router.post("/api/transcripts/{transcript_id}/metadata")
async def update_transcript_metadata(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: TranscriptMetadataUpdate,
) -> JSONResponse:
    """MTG の OKF メタ情報（日時・場所・目的・アジェンダ）を更新する。"""
    transcript = db.get(Transcript, transcript_id)
    if not transcript or transcript.deleted_at is not None:
        raise HTTPException(status_code=404, detail="文字起こしが見つかりません")
    # オーナーまたは can_edit_meeting_info=True の共有ユーザーのみ更新可
    if transcript.user_id != user["id"]:
        from backend.db.models import TranscriptShare
        share = db.scalar(
            select(TranscriptShare).where(
                TranscriptShare.transcript_id == transcript_id,
                TranscriptShare.shared_with_user_id == user["id"],
            )
        )
        if share is None or not share.can_edit_meeting_info:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": "MTG情報の編集権限がありません"})

    fields = body.model_fields_set
    if "meeting_date" in fields:
        if not body.meeting_date:
            transcript.meeting_date = None
        else:
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(body.meeting_date)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=_tz.utc)
                transcript.meeting_date = dt
            except ValueError:
                raise HTTPException(status_code=400, detail="meeting_date の形式が不正です")

    if "meeting_location" in fields:
        transcript.meeting_location = (body.meeting_location or "").strip() or None
    if "overview" in fields:
        transcript.overview = (body.overview or "").strip() or None
    if "meeting_purpose" in fields:
        transcript.meeting_purpose = (body.meeting_purpose or "").strip() or None
    if "meeting_agenda" in fields:
        transcript.meeting_agenda = (body.meeting_agenda or "").strip() or None
    if "meeting_participants" in fields:
        import json as _json
        cleaned = [n.strip() for n in (body.meeting_participants or []) if n.strip()]
        transcript.meeting_participants = _json.dumps(cleaned, ensure_ascii=False) if cleaned else None

    db.commit()
    return JSONResponse({"ok": True})


# ── 整文（Claude API） ────────────────────────────────────────────────────────

class PolishEstimateRequest(BaseModel):
    model_key: str = "haiku"


class PolishPickupRequest(BaseModel):
    pass


class PolishRunRequest(BaseModel):
    model_key: str = "haiku"
    extra_vocabulary: list[dict] | None = None  # ピックアップ後に追加登録した語句
    only_unpolished: bool = False  # True の場合、is_polished=False のセグメントのみ対象


class PolishAcceptRequest(BaseModel):
    """セグメントごとの採否を受け取る。accepted_texts は {segment_id: text}。"""
    accepted_texts: dict[int, str]
    skip_ids: list[int] = []  # スキップ（元のまま）セグメント: テキスト変更なし・is_polished=True


class PolishRevertRequest(BaseModel):
    """整文リバートリクエスト。segment_ids 省略で全件リバート。"""
    segment_ids: list[int] | None = None


class PolishAcceptOneRequest(BaseModel):
    """レビュー中の1セグメント即時採用リクエスト。"""
    segment_id: int
    text: str


def _get_transcript_or_404(transcript_id: int, user_id: int, db: Session) -> Transcript:
    t = db.get(Transcript, transcript_id)
    if not t or t.deleted_at is not None:
        raise HTTPException(status_code=404, detail="文字起こしが見つかりません")
    if t.user_id == user_id:
        return t
    # can_polish=True の共有ユーザーも整文エンドポイントを利用可能
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == user_id,
            TranscriptShare.can_polish == True,  # noqa: E712
        )
    )
    if share:
        return t
    raise HTTPException(status_code=404, detail="文字起こしが見つかりません")


def _view_transcript_or_404(transcript_id: int, user_id: int, db: Session) -> Transcript:
    """閲覧・共同レビュー用アクセスチェック（整文実行権限不要）。
    can_polish に関係なく、トランスクリプト閲覧権限があれば通過する。
    """
    t = db.get(Transcript, transcript_id)
    if not t or t.deleted_at is not None:
        raise HTTPException(status_code=404, detail="文字起こしが見つかりません")
    if t.user_id == user_id:
        return t
    share = db.scalar(
        select(TranscriptShare).where(
            TranscriptShare.transcript_id == transcript_id,
            TranscriptShare.shared_with_user_id == user_id,
        )
    )
    if share:
        return t
    raise HTTPException(status_code=404, detail="文字起こしが見つかりません")


def _build_transcript_context(transcript: Transcript, db: Session) -> str:
    """トランスクリプトに紐づくPJT/MTGのコンテキストテキストを構築する。"""
    from sqlalchemy.orm import selectinload as _sil
    project = None
    members: list[dict] = []
    vocabulary: list[dict] = []

    if transcript.project_id:
        project = db.scalars(
            select(Project)
            .options(
                selectinload(Project.members).selectinload(ProjectMember.user),
                selectinload(Project.vocabulary),
            )
            .where(Project.id == transcript.project_id)
        ).first()
        if project:
            for m in project.members:
                display = m.user.name if m.user else (m.name or "")
                members.append({
                    "display_name": display,
                    "company": m.company or "",
                    "project_role": m.project_role or "",
                })
            for v in project.vocabulary:
                vocabulary.append({"word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""})

    # PJTがない場合、Speaker→Peopleリンクから話者情報を補完する
    if not members:
        speakers = list(db.scalars(
            select(Speaker)
            .options(_sil(Speaker.person))
            .where(Speaker.transcript_id == transcript.id, Speaker.person_id.isnot(None))
        ))
        for s in speakers:
            p = s.person
            if p is None:
                continue
            members.append({
                "display_name": s.display_name or p.name,
                "company": p.company or "",
                "project_role": " / ".join(filter(None, [p.job_title, p.role])),
            })

    # meeting_participants を members に補完する（PJTメンバー・話者と重複する名前は除外）
    if transcript.meeting_participants:
        try:
            import json as _json2
            participant_names = _json2.loads(transcript.meeting_participants)
            existing_names = {m["display_name"].lower() for m in members}
            for name in participant_names:
                if name and name.strip() and name.lower() not in existing_names:
                    members.append({"display_name": name.strip(), "company": "", "project_role": ""})
                    existing_names.add(name.lower())
        except Exception:
            pass

    meeting_date_str = None
    if transcript.meeting_date:
        meeting_date_str = transcript.meeting_date.strftime("%Y年%m月%d日 %H:%M")

    # PJT添付資料のサマリーを収集
    project_attachment_summaries: list[str] | None = None
    if project:
        pjt_attachments = list(db.scalars(
            select(Attachment)
            .where(Attachment.project_id == project.id, Attachment.processed_summary.isnot(None))
        ))
        if pjt_attachments:
            project_attachment_summaries = [
                f"[{a.title}]\n{a.processed_summary}" for a in pjt_attachments
            ]

    # MTG添付資料のサマリーを収集
    mtg_attachment_summaries: list[str] | None = None
    mtg_attachments = list(db.scalars(
        select(Attachment)
        .where(Attachment.transcript_id == transcript.id, Attachment.processed_summary.isnot(None))
    ))
    if mtg_attachments:
        mtg_attachment_summaries = [
            f"[{a.title}]\n{a.processed_summary}" for a in mtg_attachments
        ]

    existing_words = {v["word"].lower() for v in vocabulary}
    # プロジェクト内の全音声データの固有名詞辞書をマージ（重複はスキップ）
    # プロジェクト未所属の場合は現在の音声データのみ対象
    if transcript.project_id:
        sibling_vocab_rows = list(db.scalars(
            select(TranscriptVocabulary)
            .join(Transcript, TranscriptVocabulary.transcript_id == Transcript.id)
            .where(
                Transcript.project_id == transcript.project_id,
                Transcript.deleted_at.is_(None),
            )
        ))
        for v in sibling_vocab_rows:
            if v.word.lower() not in existing_words:
                vocabulary.append({"word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""})
                existing_words.add(v.word.lower())
    else:
        transcript_vocab_rows = list(db.scalars(
            select(TranscriptVocabulary).where(TranscriptVocabulary.transcript_id == transcript.id)
        ))
        for v in transcript_vocab_rows:
            if v.word.lower() not in existing_words:
                vocabulary.append({"word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""})
                existing_words.add(v.word.lower())

    # 常用語辞書（ユーザー全体）をマージ（重複はスキップ）
    user_vocab_rows = list(db.scalars(
        select(UserVocabulary).where(UserVocabulary.user_id == transcript.user_id)
    ))
    for v in user_vocab_rows:
        if v.word.lower() not in existing_words:
            vocabulary.append({"word": v.word, "meaning": v.meaning or "", "reading": v.reading or ""})
            existing_words.add(v.word.lower())

    return build_context_text(
        project_name=project.name if project else None,
        project_description=project.description if project else None,
        members=members or None,
        vocabulary=vocabulary or None,
        project_attachments_summaries=project_attachment_summaries,
        meeting_date=meeting_date_str,
        meeting_location=transcript.meeting_location,
        meeting_overview=transcript.overview,
        meeting_purpose=transcript.meeting_purpose,
        meeting_agenda=transcript.meeting_agenda,
        mtg_attachments_summaries=mtg_attachment_summaries,
    )


@router.get("/api/transcripts/{transcript_id}/polish/estimate")
async def polish_estimate(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    model_key: str = "haiku",
    only_unpolished: bool = False,
) -> JSONResponse:
    """整文の予想コスト・コンテキスト充実度を返す。"""
    transcript = _get_transcript_or_404(transcript_id, user["id"], db)

    # セグメントテキストを結合してトークン数を概算
    segments = list(db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ))
    if only_unpolished:
        segments = [s for s in segments if not s.is_polished]
    full_text = "\n".join(s.text_content for s in segments)

    context_text = _build_transcript_context(transcript, db)
    input_tokens = estimate_tokens(context_text) + estimate_tokens(full_text) + 500
    output_tokens = estimate_tokens(full_text)

    costs = {k: estimate_cost(input_tokens, output_tokens, k) for k in POLISH_MODELS}

    # コンテキスト充実度（6項目）
    has_project = transcript.project_id is not None
    has_purpose = bool(transcript.meeting_purpose)
    has_agenda = bool(transcript.meeting_agenda)

    vocab_count = 0
    from sqlalchemy import func
    if transcript.project_id:
        vocab_count = db.scalar(
            select(func.count()).where(ProjectVocabulary.project_id == transcript.project_id)
        ) or 0
    # 個別音声の固有名詞も合算する
    transcript_vocab_count = db.scalar(
        select(func.count()).where(TranscriptVocabulary.transcript_id == transcript_id)
    ) or 0
    vocab_count += transcript_vocab_count

    # 参加者情報 = transcript.meeting_participants（会議の出席者リスト）
    # ProjectMember（プロジェクト共同編集者）とは別物なので混同しない
    import json as _json_est
    try:
        _participants = _json_est.loads(transcript.meeting_participants) if transcript.meeting_participants else []
    except Exception:
        _participants = []
    participant_count = len(_participants)

    # 話者名設定チェック（「未設定話者X」のままだと整文の主語補完精度が大幅低下）
    # Segment.display_name による個別リネームも考慮する（Speaker テーブルが更新されない場合がある）
    all_speakers = list(db.scalars(
        select(Speaker).where(Speaker.transcript_id == transcript_id)
    ))
    speaker_count = len(all_speakers)
    import re as _re_est
    _unnamed_re = _re_est.compile(r"^未設定話者")
    # 各 speaker_label で使われている Segment.display_name を収集
    _seg_names_by_label: dict[str, set] = {}
    for seg in segments:
        if seg.display_name:
            _seg_names_by_label.setdefault(seg.speaker_label, set()).add(seg.display_name)
    unnamed_count = sum(
        1 for s in all_speakers
        if _unnamed_re.match(s.display_name or "")
        and not any(not _unnamed_re.match(n) for n in _seg_names_by_label.get(s.speaker_label, set()))
    )
    speakers_named = speaker_count > 0 and unnamed_count == 0
    if speaker_count > 0 and unnamed_count > 0:
        speaker_label = f"話者名の設定（{speaker_count - unnamed_count}/{speaker_count}人）"
    else:
        speaker_label = f"話者名が設定されている（{speaker_count}人）"

    context_items = [
        {"label": speaker_label, "ok": speakers_named, "action": "scroll_speakers"},
        {"label": "PJTに紐づいている", "ok": has_project, "action": None},
        {"label": f"固有名詞辞書（{vocab_count}件）", "ok": vocab_count > 0, "action": None},
        {"label": "MTGの目的が設定されている", "ok": has_purpose, "action": "scroll_mtg"},
        {"label": "アジェンダが設定されている", "ok": has_agenda, "action": "scroll_mtg"},
        {"label": f"参加者情報（{participant_count}人）", "ok": participant_count > 0, "action": "scroll_mtg"},
    ]
    context_score = sum(1 for c in context_items if c["ok"])

    # 採用済みセグメント数（only_unpolished モード表示用）
    all_segments_for_count = list(db.scalars(
        select(Segment).where(Segment.transcript_id == transcript_id)
    ))
    polished_count = sum(1 for s in all_segments_for_count if s.is_polished)
    total_count = len(all_segments_for_count)

    return JSONResponse({
        "segment_count": len(segments),
        "total_segment_count": total_count,
        "polished_count": polished_count,
        "unpolished_count": total_count - polished_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "costs": costs,
        "context_items": context_items,
        "context_score": context_score,
        "context_total": len(context_items),
        "has_anthropic": settings.has_anthropic,
    })


@router.post("/api/transcripts/{transcript_id}/polish/pickup")
async def polish_pickup(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """整文前に固有名詞候補をピックアップする。自動ピックアップ済みの候補があれば即返す。"""
    if not settings.has_anthropic:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY が設定されていません")

    transcript = _get_transcript_or_404(transcript_id, user["id"], db)

    segments = list(db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ))
    full_text = "\n".join(s.text_content for s in segments)

    # 文字起こし完了時に自動ピックアップ済みの候補があれば返してクリア（API呼び出しを節約）
    if transcript.pickup_suggestions:
        import json as _json_pickup
        try:
            raw = _json_pickup.loads(transcript.pickup_suggestions)
        except Exception:
            raw = []
        transcript.pickup_suggestions = None
        db.commit()
        # str/dict 両フォーマット対応・context を付与して返す
        word_items = extract_word_contexts(raw, full_text)
        return JSONResponse({"words": word_items})

    # 登録済み語句（PJT辞書 + 個別辞書 + ユーザー辞書）
    registered: list[str] = []
    if transcript.project_id:
        registered = list(db.scalars(
            select(ProjectVocabulary.word)
            .where(ProjectVocabulary.project_id == transcript.project_id)
        ))
    existing_lower = {w.lower() for w in registered}
    for w in db.scalars(
        select(TranscriptVocabulary.word)
        .where(TranscriptVocabulary.transcript_id == transcript_id)
    ):
        if w.lower() not in existing_lower:
            registered.append(w)
            existing_lower.add(w.lower())
    for w in db.scalars(
        select(UserVocabulary.word)
        .where(UserVocabulary.user_id == user["id"])
    ):
        if w.lower() not in existing_lower:
            registered.append(w)
            existing_lower.add(w.lower())

    import anthropic
    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    words, inp_tokens, out_tokens = await pickup_proper_nouns(client, full_text, registered)
    word_items = extract_word_contexts(words, full_text)

    # ピックアップのAPIコストをPolishLogに記録
    if inp_tokens or out_tokens:
        from backend.transcribe.polish import actual_cost_yen
        cost = actual_cost_yen(inp_tokens, out_tokens, "haiku")
        pickup_log = PolishLog(
            transcript_id=transcript_id,
            model="haiku(pickup)",
            input_tokens=inp_tokens,
            output_tokens=out_tokens,
            cost_yen=cost,
            created_by_user_id=user["id"],
        )
        db.add(pickup_log)
        db.commit()

    return JSONResponse({"words": word_items})


async def _polish_bg_task(
    job_id: str,
    transcript_id: int,
    user_id: int,
    seg_dicts: list[dict],
    context_text: str,
    model_key: str,
) -> None:
    """整文をバックグラウンドで実行し、_polish_jobs に結果を書き込む。"""
    try:
        import anthropic
        from datetime import datetime
        logger.info("整文BG開始 job=%s transcript=%s model=%s segs=%d", job_id, transcript_id, model_key, len(seg_dicts))
        job = _polish_jobs[job_id]
        client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=3600.0)
        logger.info("整文BG: Anthropicクライアント作成完了 job=%s", job_id)

        def on_progress(done: int, total: int) -> None:
            job["batch_done"] = done
            job["batch_total"] = total

        result = await run_polish(client, seg_dicts, context_text, model_key, progress_callback=on_progress)

        import json as _json
        result_payload = {
            "suggestions": result.suggestions,
            "flags": result.flags,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "cost_yen": result.cost_yen,
            "model_key": model_key,
            "failed_batches": result.failed_batches,
        }
        db = SessionLocal()
        try:
            log_id = job.get("_log_id")
            if log_id:
                log = db.get(PolishLog, log_id)
                if log:
                    log.input_tokens = result.input_tokens
                    log.output_tokens = result.output_tokens
                    log.cost_yen = result.cost_yen
                    log.pending_result = _json.dumps(result_payload, ensure_ascii=False)
                    log.job_status = 'done'
            else:
                log = PolishLog(
                    transcript_id=transcript_id,
                    model=model_key,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    cost_yen=result.cost_yen,
                    created_by_user_id=user_id,
                    pending_result=_json.dumps(result_payload, ensure_ascii=False),
                    job_status='done',
                )
                db.add(log)
                _polish_jobs[job_id]["_log_id"] = log.id if log else None
            transcript = db.get(Transcript, transcript_id)
            if transcript:
                transcript.last_polished_at = datetime.now(_tz.utc)
            db.commit()
        finally:
            db.close()

        job["status"] = "done"
        job["result"] = result_payload

        # 整文完了通知（Chatwork）
        try:
            from backend.transcribe.chatwork import notify_polish_done, maybe_notify_low_anthropic_credit
            from backend.transcribe.cost import get_anthropic_balance_summary
            from backend.transcribe.display import transcript_display_name
            changed_count = len(result.suggestions)
            _db2 = SessionLocal()
            try:
                _tr = _db2.get(Transcript, transcript_id)
                _user = _db2.get(User, user_id)
                _title = transcript_display_name(_tr) if _tr else f"#{transcript_id}"
                _uname = (_user.name or _user.email) if _user else "不明"
            finally:
                _db2.close()
            base = settings.app_base_url
            url = f"{base}/transcripts/{transcript_id}" if base else f"/transcripts/{transcript_id}"
            await notify_polish_done(_title, changed_count, _uname, url)
            # クレジット残高チェック
            balance = get_anthropic_balance_summary()
            if balance.is_configured:
                await maybe_notify_low_anthropic_credit(balance.remaining_yen)
        except Exception as _ce:
            logger.warning("整文完了通知エラー: %s", _ce)

    except Exception as e:
        logger.error("整文バックグラウンドジョブエラー [%s]: %s (type=%s)", job_id, e, type(e).__name__, exc_info=True)
        if job_id in _polish_jobs:
            _polish_jobs[job_id]["status"] = "error"
            _polish_jobs[job_id]["error"] = f"Claude API エラー: {e}"
        _log_id = _polish_jobs.get(job_id, {}).get("_log_id")
        if _log_id:
            _db_err = SessionLocal()
            try:
                _log_err = _db_err.get(PolishLog, _log_id)
                if _log_err and _log_err.job_status == 'running':
                    _log_err.job_status = 'error'
                    _db_err.commit()
            except Exception as _e:
                logger.error("PolishLog エラーステータス更新失敗: %s", _e, exc_info=True)
            finally:
                _db_err.close()


@router.post("/api/transcripts/{transcript_id}/polish/run")
async def polish_run(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PolishRunRequest,
) -> JSONResponse:
    """整文ジョブを開始し job_id を即返す。進捗は /polish/status/{job_id} でポーリングする。"""
    if not settings.has_anthropic:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY が設定されていません")

    model_key = body.model_key if body.model_key in POLISH_MODELS else "haiku"
    transcript = _get_transcript_or_404(transcript_id, user["id"], db)

    segments = list(db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ))
    if not segments:
        raise HTTPException(status_code=400, detail="セグメントがありません")

    # 未採用セグメントのみモードの場合、is_polished=False のものだけに絞る
    if body.only_unpolished:
        segments = [s for s in segments if not s.is_polished]
        if not segments:
            raise HTTPException(status_code=400, detail="採用済みでないセグメントがありません（すべて採用済みです）")
        logger.info("未採用のみ整文: transcript_id=%s 対象=%d件", transcript_id, len(segments))

    context_text = _build_transcript_context(transcript, db)

    if body.extra_vocabulary:
        sanitized_extra = [
            {
                "word": str(v.get("word") or "").strip()[:200],
                "reading": str(v.get("reading") or "").strip()[:200],
                "meaning": str(v.get("meaning") or "").strip()[:500],
            }
            for v in body.extra_vocabulary[:30]
            if str(v.get("word") or "").strip()
        ]
        extra_lines = []
        for v in sanitized_extra:
            line = f"  - {v['word']}"
            if v["reading"]:
                line += f"（読み: {v['reading']}）"
            if v["meaning"]:
                line += f": {v['meaning']}"
            extra_lines.append(line)
        if extra_lines:
            context_text += "\n【追加固有名詞（今回登録）】\n" + "\n".join(extra_lines)

    speakers_for_map = list(db.scalars(
        select(Speaker).where(Speaker.transcript_id == transcript_id)
    ))
    speaker_name_map = {s.speaker_label: (s.display_name or s.speaker_label) for s in speakers_for_map}

    seg_dicts = [
        {
            "id": s.id,
            "speaker": s.display_name or speaker_name_map.get(s.speaker_label, s.speaker_label),
            "text": s.text_content,
            "comment": s.comment or "",
        }
        for s in segments
    ]

    # コメント内URLをフェッチしてコンテキストに追加
    all_comments = [s["comment"] for s in seg_dicts if s.get("comment")]
    if all_comments:
        url_contexts = await fetch_url_contexts(all_comments)
        if url_contexts:
            url_lines = ["\n【参照URL内容（コメントから自動取得）】"]
            for uc in url_contexts:
                url_lines.append(f"\nURL: {uc['url']}\n---\n{uc['content']}\n---")
            context_text += "\n".join(url_lines)
            logger.info("参照URL %d件をコンテキストに追加", len(url_contexts))

    # バッチ数を事前推定（進捗表示用）
    estimated_output = int(sum(estimate_tokens(s["text"]) for s in seg_dicts) * 1.2)
    n_batches_est = max(1, _math.ceil(estimated_output / _POLISH_SAFE_TOKENS))

    # 古いジョブを掃除（60分超）
    cutoff_ts = _time.time() - 3600
    for old_id in [k for k, v in list(_polish_jobs.items()) if v.get("started_at", 0) < cutoff_ts]:
        _polish_jobs.pop(old_id, None)

    # ジョブ開始時点でDBにログを作成（サーバー再起動後も状態を復元できるよう）
    import json as _json_run
    log_record = PolishLog(
        transcript_id=transcript_id,
        model=model_key,
        input_tokens=0,
        output_tokens=0,
        cost_yen=0.0,
        created_by_user_id=user["id"],
        pending_result=None,
        job_status='running',
    )
    db.add(log_record)
    db.commit()
    db.refresh(log_record)
    log_id = log_record.id

    job_id = str(_uuid.uuid4())
    _polish_jobs[job_id] = {
        "status": "running",
        "batch_done": 0,
        "batch_total": n_batches_est,
        "started_at": _time.time(),
        "transcript_id": transcript_id,
        "_log_id": log_id,
    }

    _asyncio.create_task(_polish_bg_task(job_id, transcript_id, user["id"], seg_dicts, context_text, model_key))

    return JSONResponse({"job_id": job_id, "segment_count": len(segments)}, status_code=202)


@router.get("/api/transcripts/{transcript_id}/polish/status/{job_id}")
async def polish_status(
    transcript_id: int,
    job_id: str,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """整文ジョブのステータスを返す。"""
    _view_transcript_or_404(transcript_id, user["id"], db)
    job = _polish_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="ジョブが見つかりません（期限切れの可能性）")
    return JSONResponse({k: v for k, v in job.items() if k != "started_at"})


@router.get("/api/transcripts/{transcript_id}/polish/active")
async def polish_active(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """このトランスクリプトに対して実行中 or 完了済み（未採用）の最新ジョブを返す。
    メモリ上のジョブを優先し、なければDBの pending_result を参照する。"""
    _view_transcript_or_404(transcript_id, user["id"], db)
    import json as _json
    # ① メモリ上の最新ジョブを確認
    best = None
    best_started = -1
    for jid, job in _polish_jobs.items():
        if job.get("transcript_id") != transcript_id:
            continue
        if job.get("status") not in ("running", "pending", "done"):
            continue
        if job.get("started_at", 0) > best_started:
            best_started = job.get("started_at", 0)
            best = (jid, job)
    if best:
        jid, job = best
        payload = {k: v for k, v in job.items() if k not in ("started_at", "_log_id")}
        payload["job_id"] = jid
        return JSONResponse(payload)

    # ①.5 メモリにない & DB上でrunning → サーバー再起動による中断
    from sqlalchemy import desc as _desc_active
    from datetime import datetime as _dt_active, timezone as _tz_active, timedelta as _td_active
    cutoff_active = _dt_active.now(_tz_active.utc) - _td_active(hours=2)
    interrupted_log = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.job_status == 'running')
        .where(PolishLog.created_at >= cutoff_active)
        .order_by(_desc_active(PolishLog.created_at))
        .limit(1)
    ).first()
    if interrupted_log:
        return JSONResponse({
            "job_id": f"interrupted-{interrupted_log.id}",
            "status": "interrupted",
        })

    # ② メモリになければDBのpending_resultを確認（サーバー再起動後の復元）
    from sqlalchemy import desc
    from datetime import datetime, timezone, timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    log = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.pending_result.isnot(None))
        .where(PolishLog.created_at >= cutoff)
        .order_by(desc(PolishLog.created_at))
        .limit(1)
    ).first()
    if not log or not log.pending_result:
        return JSONResponse({"job_id": None})
    try:
        result = _json.loads(log.pending_result)
    except Exception:
        return JSONResponse({"job_id": None})
    return JSONResponse({
        "job_id": f"db-{log.id}",
        "status": "done",
        "result": result,
        "batch_done": 0,
        "batch_total": 0,
    })


@router.post("/api/transcripts/{transcript_id}/polish/accept")
async def polish_accept(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PolishAcceptRequest,
) -> JSONResponse:
    """採用されたセグメントのテキストをDBに保存する。"""
    transcript = _get_transcript_or_404(transcript_id, user["id"], db)

    updated = 0
    for seg_id, text in body.accepted_texts.items():
        seg = db.get(Segment, seg_id)
        if seg and seg.transcript_id == transcript_id:
            if seg.text_content != text:
                if seg.pre_polish_text is None:
                    seg.pre_polish_text = seg.text_content
                seg.text_content = text
                seg.is_edited = True
            seg.is_polished = True  # テキスト変更有無にかかわらず整文済みにマーク
            updated += 1

    # スキップ（元のまま）セグメントも is_polished=True にマーク（次回「未整文のみ」の対象外にする）
    for seg_id in body.skip_ids:
        seg = db.get(Segment, seg_id)
        if seg and seg.transcript_id == transcript_id:
            seg.is_polished = True

    # 採用完了 → pending_result をクリア（DBを節約 + 次回ロード時に復元されないようにする）
    from datetime import datetime, timezone, timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    stale_logs = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.pending_result.isnot(None))
        .where(PolishLog.created_at >= cutoff)
    ).all()
    for lg in stale_logs:
        lg.pending_result = None
        lg.job_status = 'dismissed'
    db.commit()
    return JSONResponse({"ok": True, "updated": updated})


@router.post("/api/transcripts/{transcript_id}/polish/accept-one")
async def polish_accept_one(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PolishAcceptOneRequest,
) -> JSONResponse:
    """レビュー中に1セグメントをDBに即時採用する。pending_resultはクリアしない。"""
    t = _view_transcript_or_404(transcript_id, user["id"], db)
    # 閲覧専用ゲスト（can_edit_segments=False かつ can_polish=False）は書き込み不可
    if t.user_id != user["id"]:
        share = db.scalar(
            select(TranscriptShare).where(
                TranscriptShare.transcript_id == transcript_id,
                TranscriptShare.shared_with_user_id == user["id"],
            )
        )
        if not share or (not share.can_edit_segments and not share.can_polish):
            raise HTTPException(status_code=403, detail="編集権限が必要です")
    seg = db.get(Segment, body.segment_id)
    if not seg or seg.transcript_id != transcript_id:
        raise HTTPException(status_code=404, detail="セグメントが見つかりません")
    if seg.text_content != body.text:
        if seg.pre_polish_text is None:
            seg.pre_polish_text = seg.text_content
        seg.text_content = body.text
        seg.is_edited = True
        seg.is_polished = True
        seg.last_editor_user_id = user["id"]
        db.commit()
    return JSONResponse({"ok": True})


@router.post("/api/transcripts/{transcript_id}/polish/start-review")
async def polish_start_review(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """ユーザーがファイルを開いてレビューを開始したとき done → reviewing に遷移する。"""
    _view_transcript_or_404(transcript_id, user["id"], db)
    for job in _polish_jobs.values():
        if job.get("transcript_id") == transcript_id and job.get("status") == "done":
            job["status"] = "reviewing"
            break
    return JSONResponse({"ok": True})


@router.post("/api/transcripts/{transcript_id}/polish/dismiss")
async def polish_dismiss(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """整文完了バナーを × で閉じたとき pending_result をクリアしてダッシュボードバッジを消す。"""
    _get_transcript_or_404(transcript_id, user["id"], db)
    from datetime import datetime, timezone, timedelta
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    # 完了済みログのクリア
    done_logs = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.pending_result.isnot(None))
        .where(PolishLog.created_at >= cutoff)
    ).all()
    for lg in done_logs:
        lg.pending_result = None
        lg.job_status = 'dismissed'
    # 中断ログのクリア（サーバー再起動で running のまま残ったもの）
    interrupted_logs = db.scalars(
        select(PolishLog)
        .where(PolishLog.transcript_id == transcript_id)
        .where(PolishLog.job_status == 'running')
        .where(PolishLog.created_at >= cutoff)
    ).all()
    for lg in interrupted_logs:
        lg.job_status = 'dismissed'
    db.commit()
    # インメモリジョブも即時 dismissed にしてゲストへの is_review_active を止める
    for job in _polish_jobs.values():
        if job.get("transcript_id") == transcript_id:
            job["status"] = "dismissed"
    return JSONResponse({"ok": True})


@router.get("/api/transcripts/{transcript_id}/polish/diff")
async def polish_diff(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """採用済み整文の差分を返す。{seg_id: pre_polish_text} 形式。"""
    _view_transcript_or_404(transcript_id, user["id"], db)
    segs = list(db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id, Segment.is_polished == True)
        .order_by(Segment.order_index)
    ))
    pre_polish_texts = {s.id: s.pre_polish_text for s in segs if s.pre_polish_text is not None}
    return JSONResponse({"polished_count": len(pre_polish_texts), "pre_polish_texts": pre_polish_texts})


@router.post("/api/transcripts/{transcript_id}/polish/revert")
async def polish_revert(
    transcript_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PolishRevertRequest,
) -> JSONResponse:
    """整文をリバートする。segment_ids 省略で全件、指定で部分リバート。"""
    transcript = _get_transcript_or_404(transcript_id, user["id"], db)
    q = select(Segment).where(Segment.transcript_id == transcript_id, Segment.is_polished == True)
    if body.segment_ids:
        q = q.where(Segment.id.in_(body.segment_ids))
    segs = list(db.scalars(q))
    reverted = 0
    for seg in segs:
        if seg.pre_polish_text is not None:
            seg.text_content = seg.pre_polish_text
            seg.is_edited = seg.pre_polish_text != (seg.original_asr_text or "")
            seg.is_polished = False
            seg.pre_polish_text = None
            reverted += 1
    if reverted > 0:
        remaining = db.scalar(
            select(func.count()).where(Segment.transcript_id == transcript_id, Segment.is_polished == True)
        )
        if remaining == 0:
            transcript.last_polished_at = None
        db.commit()
    return JSONResponse({"reverted": reverted})


# ── プロフィール ─────────────────────────────────────────────────────────────

@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """プロフィール編集ページ。"""
    db_user = db.get(User, user["id"])
    if not db_user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    ctx = _common_ctx(user, db)
    ctx["db_user"] = db_user
    return templates.TemplateResponse(request, "profile.html", ctx)


@router.post("/api/profile")
async def update_profile(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: ProfileUpdate,
) -> JSONResponse:
    """会社名・役職を更新する。"""
    db_user = db.get(User, user["id"])
    if not db_user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    fields = body.model_fields_set
    if "company" in fields:
        db_user.company = (body.company or "").strip() or None
    if "job_title" in fields:
        db_user.job_title = (body.job_title or "").strip() or None
    db.commit()
    return JSONResponse({"ok": True, "company": db_user.company, "job_title": db_user.job_title})


# ── People台帳 ────────────────────────────────────────────────────────────────

@router.get("/people", response_class=HTMLResponse)
async def people_page(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """People台帳管理ページ。"""
    ctx = _common_ctx(user, db)
    return templates.TemplateResponse(request, "people.html", ctx)


@router.get("/api/people")
async def list_people(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """ログインユーザーの People台帳を返す。"""
    rows = db.scalars(
        select(Person)
        .where(Person.owner_user_id == user["id"])
        .order_by(Person.name)
    )
    return JSONResponse([
        {"id": p.id, "name": p.name, "company": p.company or "", "job_title": p.job_title or "", "role": p.role or ""}
        for p in rows
    ])


@router.post("/api/people")
async def create_person(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PersonCreate,
) -> JSONResponse:
    """People台帳に人物を追加する。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="名前は必須です")
    existing = db.scalar(
        select(Person)
        .where(Person.owner_user_id == user["id"], Person.name == name)
    )
    if existing:
        raise HTTPException(status_code=409, detail="同じ名前がすでに登録されています")
    person = Person(
        owner_user_id=user["id"],
        name=name,
        company=body.company.strip() if body.company else None,
        job_title=body.job_title.strip() if body.job_title else None,
        role=body.role.strip() if body.role else None,
    )
    db.add(person)
    db.commit()
    db.refresh(person)
    return JSONResponse({"id": person.id, "name": person.name, "company": person.company or "", "job_title": person.job_title or "", "role": person.role or ""})


@router.put("/api/people/{person_id}")
async def update_person(
    person_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: PersonUpdate,
) -> JSONResponse:
    """People台帳の人物情報を更新する。"""
    person = db.scalar(
        select(Person).where(Person.id == person_id, Person.owner_user_id == user["id"])
    )
    if not person:
        raise HTTPException(status_code=404, detail="見つかりません")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="名前は必須です")
        person.name = name
    if body.company is not None:
        person.company = body.company.strip() or None
    if body.job_title is not None:
        person.job_title = body.job_title.strip() or None
    if body.role is not None:
        person.role = body.role.strip() or None
    db.commit()
    return JSONResponse({"id": person.id, "name": person.name, "company": person.company or "", "job_title": person.job_title or "", "role": person.role or ""})


@router.delete("/api/people/{person_id}")
async def delete_person(
    person_id: int,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """People台帳から人物を削除する。"""
    person = db.scalar(
        select(Person).where(Person.id == person_id, Person.owner_user_id == user["id"])
    )
    if not person:
        raise HTTPException(status_code=404, detail="見つかりません")
    db.delete(person)
    db.commit()
    return JSONResponse({"ok": True})
