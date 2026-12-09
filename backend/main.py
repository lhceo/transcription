"""FastAPI エントリポイント。

Phase 2: Google OAuth 認証を追加。
未認証ユーザーは / にアクセスすると /login にリダイレクトされる。

起動方法:
    uvicorn backend.main:app --reload
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from backend.auth import router as auth_router
from backend.auth.dependencies import AdminUser, CurrentUser, _RedirectToLogin
from backend.config import APP_VERSION, load_settings
from backend.db import get_db
from backend.db.models import PolishLog, Segment, SpeakerHistory, Transcript, TranscriptShare, User
from backend.projects import router as projects_router
from backend.transcribe import router as transcribe_router
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload
from fastapi import Depends
from typing import Annotated

logger = logging.getLogger(__name__)


def _utc_iso(dt) -> str | None:
    """naive datetime (UTC) を 'Z' 付き ISO 文字列に変換する。JS が正しく UTC 解釈できるようにする。"""
    if dt is None:
        return None
    from datetime import timezone as _tz
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz.utc)
    return dt.isoformat().replace('+00:00', 'Z')


def _log_task_error(task) -> None:
    """asyncio.create_task() の done callback。例外が握りつぶされないようにログへ記録する。"""
    if not task.cancelled() and task.exception():
        logger.error(
            "バックグラウンドタスクが失敗しました: %s",
            task.exception(),
            exc_info=task.exception(),
        )


settings = load_settings()

_BACKEND_DIR = Path(__file__).resolve().parent
_MAINTENANCE_FLAG = Path("/data/maintenance.flag")
_REPO_ROOT = _BACKEND_DIR.parent
_TEMPLATES_DIR = _BACKEND_DIR / "templates"
_STATIC_DIR = _BACKEND_DIR / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """起動時の初期化と、バックグラウンドタスクの起動/停止。

    1. Alembic マイグレーション (Railway 永続ボリュームは Start フェーズで
       初めてマウントされるためここで実行)
    2. 自動削除バックグラウンドタスクの起動 (v1.0.2)
    """
    # 0. 直接 sqlite3 でスキーマ修復 (alembic が誤ったDBに当たっても最低限保証)
    import sqlite3 as _sq3
    import os as _os
    _db_url = _os.environ.get("DATABASE_URL", "")
    _db_path = _db_url.replace("sqlite:///", "") if _db_url.startswith("sqlite:") else None
    if _db_path:
        logger.info("スキーマ修復開始: %s", _db_path)
        try:
            _co = _sq3.connect(_db_path)
            _cu = _co.cursor()
            # 新規DBの場合はコアテーブルが存在しないのでスキーマ修復をスキップ
            # （Alembicが初回マイグレーションを正常に実行できるようにするため）
            _tables = {r[0] for r in _cu.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            _skip = "users" not in _tables or "transcripts" not in _tables
            if _skip:
                logger.info("新規DBのためスキーマ修復スキップ（Alembicに任せる）")
                _co.close()
                _co = None
            if not _skip:
                for _sql in [
                    "ALTER TABLE transcripts ADD COLUMN meeting_date DATETIME",
                    "ALTER TABLE transcripts ADD COLUMN meeting_location VARCHAR(200)",
                    "ALTER TABLE transcripts ADD COLUMN meeting_purpose TEXT",
                    "ALTER TABLE transcripts ADD COLUMN meeting_agenda TEXT",
                    "ALTER TABLE transcripts ADD COLUMN last_polished_at DATETIME",
                    "ALTER TABLE transcripts ADD COLUMN meeting_participants TEXT",
                    "ALTER TABLE users ADD COLUMN last_seen_at DATETIME",
                    "ALTER TABLE project_vocabulary ADD COLUMN meaning TEXT",
                    "ALTER TABLE segments ADD COLUMN is_bookmarked INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE segments ADD COLUMN bookmark_memo TEXT",
                    "ALTER TABLE segments ADD COLUMN is_polished INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE segments ADD COLUMN comment TEXT",
                    "ALTER TABLE segments ADD COLUMN pre_polish_text TEXT",
                    "ALTER TABLE transcripts ADD COLUMN pickup_suggestions TEXT",
                    "ALTER TABLE transcripts ADD COLUMN quality_check_result TEXT",
                    "ALTER TABLE transcript_shares ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'invited'",
                    "ALTER TABLE transcript_shares ADD COLUMN can_edit_segments INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE transcript_shares ADD COLUMN can_edit_meeting_info INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE transcript_shares ADD COLUMN can_polish INTEGER NOT NULL DEFAULT 0",
                    "ALTER TABLE segments ADD COLUMN reviewed_by_user_id INTEGER",
                    "ALTER TABLE segments ADD COLUMN reviewed_at DATETIME",
                    "ALTER TABLE segments ADD COLUMN comment_author_user_id INTEGER",
                    "ALTER TABLE transcript_vocabulary ADD COLUMN created_by_user_id INTEGER",
                    "ALTER TABLE project_vocabulary ADD COLUMN created_by_user_id INTEGER",
                    "ALTER TABLE segments ADD COLUMN tag VARCHAR(20)",
                    "ALTER TABLE segments ADD COLUMN bookmarked_by_user_id INTEGER",
                    "ALTER TABLE users ADD COLUMN google_refresh_token VARCHAR(512)",
                ]:
                    try:
                        _cu.execute(_sql)
                        logger.debug("schema repair 追加: %s", _sql[12:50])
                    except Exception as _col_e:
                        _msg = str(_col_e).lower()
                        if "duplicate column" in _msg or "already exists" in _msg:
                            logger.debug("schema repair スキップ（既存）: %s", _sql[12:50])
                        else:
                            logger.warning("schema repair 予期せぬエラー: %s | %s", _sql[12:50], _col_e)
                _cu.execute(
                    "CREATE TABLE IF NOT EXISTS transcript_shares("
                    "id INTEGER NOT NULL,"
                    "transcript_id INTEGER NOT NULL,"
                    "shared_with_user_id INTEGER NOT NULL,"
                    "created_at DATETIME NOT NULL,"
                    "PRIMARY KEY(id),"
                    "CONSTRAINT uq_transcript_share "
                    "UNIQUE(transcript_id,shared_with_user_id),"
                    "FOREIGN KEY(transcript_id) "
                    "REFERENCES transcripts(id) ON DELETE CASCADE,"
                    "FOREIGN KEY(shared_with_user_id) "
                    "REFERENCES users(id) ON DELETE CASCADE)"
                )
                try:
                    _cu.execute(
                        "CREATE INDEX ix_transcript_shares_user "
                        "ON transcript_shares(shared_with_user_id)"
                    )
                except Exception:
                    pass
                _cu.execute(
                    "CREATE TABLE IF NOT EXISTS people("
                    "id INTEGER NOT NULL,"
                    "owner_user_id INTEGER NOT NULL,"
                    "name VARCHAR(100) NOT NULL,"
                    "company VARCHAR(200),"
                    "job_title VARCHAR(200),"
                    "role VARCHAR(200),"
                    "created_at DATETIME NOT NULL,"
                    "PRIMARY KEY(id),"
                    "CONSTRAINT uq_people_owner_name "
                    "UNIQUE(owner_user_id,name),"
                    "FOREIGN KEY(owner_user_id) "
                    "REFERENCES users(id) ON DELETE CASCADE)"
                )
                try:
                    _cu.execute("ALTER TABLE people ADD COLUMN role VARCHAR(200)")
                except Exception:
                    pass
                try:
                    _cu.execute("ALTER TABLE speakers ADD COLUMN person_id INTEGER")
                except Exception:
                    pass
                try:
                    _cu.execute("ALTER TABLE project_vocabulary ADD COLUMN reading VARCHAR(200)")
                except Exception:
                    pass
                try:
                    _cu.execute("ALTER TABLE transcripts ADD COLUMN overview TEXT")
                except Exception:
                    pass
                try:
                    _cu.execute("ALTER TABLE segments ADD COLUMN original_asr_text TEXT")
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS transcript_vocabulary (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            transcript_id INTEGER NOT NULL REFERENCES transcripts(id) ON DELETE CASCADE,
                            word VARCHAR(200) NOT NULL,
                            meaning TEXT,
                            reading VARCHAR(200),
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS user_vocabulary (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            word VARCHAR(200) NOT NULL,
                            meaning TEXT,
                            reading VARCHAR(200),
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                # 古い DB（projects 追加以前）に対して projects 系テーブルを保証する
                # 注意: カラム名は backend/db/models.py の ORM 定義と一致させること
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS themes (
                            id INTEGER NOT NULL PRIMARY KEY,
                            name VARCHAR(200) NOT NULL,
                            description TEXT,
                            created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS projects (
                            id INTEGER NOT NULL PRIMARY KEY,
                            theme_id INTEGER REFERENCES themes(id) ON DELETE SET NULL,
                            name VARCHAR(200) NOT NULL,
                            description TEXT,
                            created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS project_members (
                            id INTEGER NOT NULL PRIMARY KEY,
                            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                            name VARCHAR(200),
                            company VARCHAR(200),
                            job_title VARCHAR(200),
                            project_role VARCHAR(200),
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS project_vocabulary (
                            id INTEGER NOT NULL PRIMARY KEY,
                            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                            word VARCHAR(200) NOT NULL,
                            meaning TEXT,
                            reading VARCHAR(200),
                            created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                            created_at DATETIME NOT NULL
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS polish_logs (
                            id INTEGER NOT NULL PRIMARY KEY,
                            transcript_id INTEGER NOT NULL REFERENCES transcripts(id) ON DELETE CASCADE,
                            model VARCHAR(20) NOT NULL,
                            input_tokens INTEGER NOT NULL,
                            output_tokens INTEGER NOT NULL,
                            cost_yen REAL NOT NULL,
                            created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                            created_at DATETIME NOT NULL,
                            pending_result TEXT,
                            job_status VARCHAR(20) NOT NULL DEFAULT 'done'
                        )
                    """)
                except Exception:
                    pass
                try:
                    _cu.execute("""
                        CREATE TABLE IF NOT EXISTS error_logs (
                            id INTEGER NOT NULL PRIMARY KEY,
                            created_at DATETIME NOT NULL,
                            user_id INTEGER,
                            user_email VARCHAR(320),
                            method VARCHAR(10) NOT NULL,
                            path VARCHAR(500) NOT NULL,
                            status_code INTEGER NOT NULL,
                            error_code VARCHAR(100),
                            transcript_id INTEGER
                        )
                    """)
                except Exception:
                    pass
                # ── alembic_version の安全な更新 ──────────────────────────────
                # 【重要】新マイグレーション追加時は必ず以下を更新する:
                #   1. _REPAIR_HEAD を新しいマイグレーションIDに更新
                #   2. _MIGRATION_CHAIN の末尾に新IDを追加
                #   3. 上の try ブロックにスキーマ変更を追記
                # 【なぜこの順序比較が必要か】
                #   無条件に UPDATE すると、新マイグレーションが追加されても
                #   alembic_version が毎起動 REPAIR_HEAD に戻り、そのマイグレーション
                #   (batch_alter_table など) が毎起動再実行される。テーブル再作成で
                #   display_name 等が消えた 2026-09-08/09 の教訓。
                _REPAIR_HEAD = 'c2e4f6a8b0d1'
                _MIGRATION_CHAIN = [
                    '345631e1988b', '724191df3d68', 'ae525721359b', 'b1c2d3e4f5a6',
                    'c2d4e6f8a0b1', 'c4f7e9a3b021', 'd1a9f3c8e042', 'd3e5f7a9b1c2',
                    'e2b8f1c9d054', 'e4f6a8b0c2d3', 'f3c9e2a7b165', 'f5a7b9c1d3e4',
                    'a1b2c3d4e5f6', 'b2c3d4e5f6a7', 'c4d5e6f7a8b9',
                    'b3c4d5e6f7a8', 'c5d6e7f8a9b0', 'a3c5e7b9d1f2', 'b4d5e6f7a8c9',
                    'd6e8f0a2b4c6', 'e5f7a9b1c3d4', 'f7b9c1d3e5a6', 'a1b3c5d7e9f0',
                    'b2d4f6a8c0e1', 'c3e5f7a9b1d2', 'd4f6a8b0c2e3', 'e6a8b0c2d4f5',
                    'a2b4c6d8e0f1', 'b1d3f5a7c9e2', 'c2e4f6a8b0d1',
                ]
                def _ver_idx(v):
                    if not v:
                        return -1
                    for _i, _m in enumerate(_MIGRATION_CHAIN):
                        if v.startswith(_m) or _m.startswith(v[:12]):
                            return _i
                    return -1
                _row = _cu.execute("SELECT version_num FROM alembic_version").fetchone()
                _cur_ver = _row[0] if _row else None
                if _ver_idx(_cur_ver) < _ver_idx(_REPAIR_HEAD):
                    if _cur_ver is None:
                        _cu.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (_REPAIR_HEAD,))
                    else:
                        _cu.execute("UPDATE alembic_version SET version_num=?", (_REPAIR_HEAD,))
                    logger.info("alembic_version 更新: %s → %s", _cur_ver, _REPAIR_HEAD)
                else:
                    logger.info("alembic_version 維持: %s (修復ヘッド %s 以上)", _cur_ver, _REPAIR_HEAD)
                _co.commit()
                # 重要カラムの存在を検証（不足があれば ERROR ログ → Railway で即確認できる）
                for _stmt in [
                    "ALTER TABLE polish_logs ADD COLUMN pending_result TEXT",
                    "ALTER TABLE polish_logs ADD COLUMN job_status TEXT NOT NULL DEFAULT 'done'",
                    "ALTER TABLE segments ADD COLUMN last_editor_user_id INTEGER",
                ]:
                    try: _cu.execute(_stmt)
                    except Exception: pass
                _co.commit()
                for _tbl, _col in [
                    ("segments", "reviewed_by_user_id"),
                    ("segments", "reviewed_at"),
                    ("segments", "last_editor_user_id"),
                    ("transcript_shares", "status"),
                    ("transcript_shares", "can_edit_segments"),
                    ("polish_logs", "pending_result"),
                    ("polish_logs", "job_status"),
                ]:
                    _cols = {r[1] for r in _cu.execute(f"PRAGMA table_info({_tbl})").fetchall()}
                    if _col in _cols:
                        logger.debug("カラム確認OK: %s.%s", _tbl, _col)
                    else:
                        logger.error("カラム不足: %s.%s が存在しません", _tbl, _col)
                _co.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                _co.close()
                logger.info("スキーマ修復完了")
        except Exception as _e:
            logger.warning("スキーマ修復失敗: %s", _e)

    # 1. マイグレーション
    alembic_ini = _REPO_ROOT / "alembic.ini"
    logger.info("Alembic マイグレーション開始: %s", alembic_ini)
    cfg = AlembicConfig(str(alembic_ini))
    command.upgrade(cfg, "head")
    logger.info("Alembic マイグレーション完了")

    # 1b. 起動時スウィープ: デプロイ中断などで processing のまま固着したジョブを failed に
    from datetime import datetime, timezone as _tz_startup
    from backend.db import SessionLocal as _SL_startup
    from backend.db.models import Transcript as _Tr_startup
    try:
        with _SL_startup() as _db_sw:
            _stale = list(_db_sw.scalars(
                select(_Tr_startup).where(_Tr_startup.status == "processing")
            ))
            if _stale:
                for _t in _stale:
                    _t.status = "failed"
                    _t.error_message = "サーバー再起動により処理が中断されました（再アップロードしてください）"
                _db_sw.commit()
                logger.warning("起動時スウィープ: %d 件の stale processing → failed", len(_stale))
    except Exception as _sw_err:
        logger.error("起動時スウィープ失敗: %s", _sw_err)

    # 2. 自動削除タスクを起動 (5 分後に初回スキャン、その後 24 時間ごと)
    import asyncio
    from backend.transcribe.retention import retention_loop

    retention_task = asyncio.create_task(retention_loop())
    retention_task.add_done_callback(_log_task_error)
    logger.info("自動削除バックグラウンドタスク起動")

    # 2c. エラーログクリーンアップ (30日より古いエントリを毎日削除)
    async def _error_log_cleanup_loop():
        from backend.db.session import SessionLocal as _EL_CL_SL
        from backend.db.models import ErrorLog as _EL_CL_Model
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import delete as _sa_delete
        await asyncio.sleep(60)
        while True:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(days=30)
                with _EL_CL_SL() as _db_cl:
                    result = _db_cl.execute(
                        _sa_delete(_EL_CL_Model).where(_EL_CL_Model.created_at < cutoff)
                    )
                    _db_cl.commit()
                    if result.rowcount:
                        logger.info("エラーログ自動削除: %d 件 (30日以上前)", result.rowcount)
            except Exception as _cl_err:
                logger.error("エラーログクリーンアップ失敗: %s", _cl_err, exc_info=True)
            await asyncio.sleep(24 * 3600)

    error_log_cleanup_task = asyncio.create_task(_error_log_cleanup_loop())
    error_log_cleanup_task.add_done_callback(_log_task_error)

    # 2b. B2 自動バックアップ (Tier 2)
    from backend.transcribe.b2_backup import backup_loop as b2_backup_loop
    from pathlib import Path as _BPath
    if _db_path:
        _B2_DB_PATH = _BPath(_db_path)
    else:
        from backend.db.session import _DB_PATH as _B2_DB_PATH
    b2_task = asyncio.create_task(b2_backup_loop(_B2_DB_PATH))
    b2_task.add_done_callback(_log_task_error)
    logger.info("B2バックアップタスク起動")

    # 3. WAL チェックポイント (10分ごと)
    # SQLite WAL を main DB に書き込み済みにすることで、
    # 万一のプロセスクラッシュ時のデータ損失ゼロを目指す。
    async def _wal_checkpoint_loop():
        from backend.db.session import RESOLVED_DB_PATH
        import sqlite3
        if not RESOLVED_DB_PATH:
            return
        await asyncio.sleep(60)
        while True:
            try:
                conn = sqlite3.connect(str(RESOLVED_DB_PATH))
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()
                logger.debug("WAL チェックポイント完了")
            except Exception as e:
                logger.warning("WAL チェックポイント失敗: %s", e)
            await asyncio.sleep(600)

    wal_task = asyncio.create_task(_wal_checkpoint_loop())
    wal_task.add_done_callback(_log_task_error)
    logger.info("WAL チェックポイントタスク起動")

    try:
        yield
    finally:
        retention_task.cancel()
        wal_task.cancel()
        b2_task.cancel()
        error_log_cleanup_task.cancel()
        for task in (retention_task, wal_task, b2_task, error_log_cleanup_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
        logger.info("バックグラウンドタスク停止")


_MAINTENANCE_BYPASS_PREFIXES = (
    "/health",
    "/admin",
    "/api/admin",
    "/login",
    "/auth",
    "/static",
)


class MaintenanceMiddleware(BaseHTTPMiddleware):
    """メンテナンスフラグファイルが存在する間、管理者以外に 503 を返す。"""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not any(path.startswith(p) for p in _MAINTENANCE_BYPASS_PREFIXES):
            if _MAINTENANCE_FLAG.exists():
                # 管理者はメンテナンス中も全ページにアクセス可能
                user = request.session.get("user") if hasattr(request, "session") else None
                is_admin = (
                    isinstance(user, dict)
                    and user.get("email", "").lower() == settings.admin_email
                )
                if not is_admin:
                    html = _BACKEND_DIR / "templates" / "maintenance.html"
                    body = html.read_text(encoding="utf-8") if html.exists() else "<h1>メンテナンス中</h1>"
                    return HTMLResponse(content=body, status_code=503)
        return await call_next(request)


app = FastAPI(
    title="Transcription Web App",
    version=APP_VERSION,
    description="社内向け音声文字起こし Web アプリ",
    lifespan=lifespan,
)

# メンテナンスミドルウェア（SessionMiddleware より先に追加 = リクエスト処理の先頭で動く）
app.add_middleware(MaintenanceMiddleware)

# セッション Cookie（署名付き）の設定。
# Cookie 属性は本番環境では Secure を強制したいので、APP_ENV で切り替える。
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    session_cookie="transcription_session",
    max_age=14 * 24 * 60 * 60,  # 14日（SECURITY.md の方針通り）
    same_site="lax",
    https_only=settings.is_production,
)


# 未認証時の RedirectResponse は HTTPException ではないので、
# 専用の例外ハンドラで /login にリダイレクトする。
# ただし /api/* は AJAX 経由なので、302 では fetch() が /login を取得して
# 200 を返してしまい「保存できているように見えて実は失敗」が起きる。
# API パスでは 401 JSON を返し、フロント側で再ログイン誘導する。
@app.exception_handler(_RedirectToLogin)
async def _redirect_to_login_handler(
    request: Request, exc: _RedirectToLogin
) -> JSONResponse | RedirectResponse:
    if request.url.path.startswith("/api/"):
        return JSONResponse(
            status_code=401,
            content={
                "code": "UNAUTHENTICATED",
                "message": "セッションが切れました。ページを再読み込みしてログインしてください。",
            },
        )
    return RedirectResponse(url="/login", status_code=302)


_ERROR_LOG_SKIP_PREFIXES = ("/static/", "/health", "/auth/")

_ERROR_CODE_LABELS: dict[str, str] = {
    "NOT_FOUND": "セグメントまたは文字起こしが見つかりません（削除済みの可能性）",
    "FORBIDDEN": "アクセス権限がありません",
    "INVALID_TEXT": "テキストが空のまま保存されました",
    "AUDIO_NOT_FOUND": "音声ファイルが見つかりません",
    "UNAUTHENTICATED": "セッション切れ（再ログインが必要）",
    "FFMPEG_NOT_FOUND": "サーバー設定エラー（ffmpeg が見つかりません）",
    "COST_LIMIT_EXCEEDED": "月次コスト上限に達しました",
    "STORAGE_FULL": "ストレージ容量が上限に達しています",
}


@app.exception_handler(HTTPException)
async def _http_exception_handler(
    request: Request, exc: HTTPException
) -> JSONResponse:
    path = request.url.path
    # 静的ファイル・ヘルスチェック・認証フローはログ不要
    if any(path.startswith(p) for p in _ERROR_LOG_SKIP_PREFIXES):
        if isinstance(exc.detail, (dict, list)):
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    # 401 は通常の未認証フロー（_RedirectToLogin 経由外）なのでスキップ
    if exc.status_code == 401:
        if isinstance(exc.detail, (dict, list)):
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    try:
        from backend.db.session import SessionLocal as _EL_SL
        from backend.db.models import ErrorLog as _EL_Model
        import re as _re
        user = request.session.get("user") if hasattr(request, "session") else None
        error_code = None
        if isinstance(exc.detail, dict):
            error_code = exc.detail.get("code")
        m = _re.search(r"/(?:api/)?transcripts/(\d+)", path)
        transcript_id = int(m.group(1)) if m else None
        with _EL_SL() as _db_el:
            _db_el.add(_EL_Model(
                user_id=user.get("id") if user else None,
                user_email=user.get("email") if user else None,
                method=request.method,
                path=path,
                status_code=exc.status_code,
                error_code=error_code,
                transcript_id=transcript_id,
            ))
            _db_el.commit()
    except Exception as _el_err:
        logger.warning("エラーログ保存失敗: %s", _el_err)

    if exc.status_code >= 500:
        try:
            from backend.transcribe.chatwork import notify_critical_error
            from backend.config import load_settings as _ls
            _s = _ls()
            _admin_url = (f"{_s.app_base_url}/admin") if _s.app_base_url else "(Noto管理画面 > エラーログ)"
            asyncio.create_task(notify_critical_error(
                status_code=exc.status_code,
                error_code=error_code,
                path=path,
                method=request.method,
                user_email=user.get("email") if user else None,
                error_label=_ERROR_CODE_LABELS.get(error_code or "", "サーバー内部エラー"),
                admin_url=_admin_url,
            ))
        except Exception as _notify_err:
            logger.warning("Chatwork エラー通知タスク作成失敗: %s", _notify_err)

    if isinstance(exc.detail, (dict, list)):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")
templates = Jinja2Templates(directory=_TEMPLATES_DIR)

from backend.transcribe.eta import compute_eta_text  # noqa: E402
from backend.release_notes import get_release_notes  # noqa: E402
templates.env.globals["eta_text"] = compute_eta_text
templates.env.globals["release_notes"] = get_release_notes(APP_VERSION)

from backend.transcribe.cost import get_cost_summary  # noqa: E402
from backend.transcribe.display import has_stored_audio, transcript_display_name  # noqa: E402
from backend.transcribe.retention import expiry_status  # noqa: E402
from backend.transcribe.storage_usage import get_summary as get_storage_summary  # noqa: E402
from backend.transcribe.cost import get_anthropic_balance_summary  # noqa: E402
templates.env.globals["display_name"] = transcript_display_name
templates.env.globals["has_audio"] = has_stored_audio
templates.env.globals["expiry_status"] = expiry_status
templates.env.globals["storage_usage"] = get_storage_summary
templates.env.globals["cost_usage"] = get_cost_summary
templates.env.globals["anthropic_balance"] = get_anthropic_balance_summary

# 認証ルート（/login, /auth/google, /auth/google/callback, /auth/logout）
app.include_router(auth_router)

# 文字起こしルート（POST /api/transcripts, GET /api/transcripts）
app.include_router(transcribe_router)

# プロジェクト管理ルート（/themes, /projects, /profile）
app.include_router(projects_router)


@app.post("/api/heartbeat")
async def heartbeat(
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """ログイン中ユーザーの最終アクティブ時刻を更新する。フロントが60秒ごとに呼ぶ。"""
    from datetime import datetime, timezone
    u = db.get(User, user["id"])
    if u:
        u.last_seen_at = datetime.now(timezone.utc)
        db.commit()
    return JSONResponse({"ok": True})


@app.post("/api/save-failure-report")
async def save_failure_report(
    request: Request,
    user: CurrentUser,
) -> JSONResponse:
    """セグメント保存失敗をサーバー側でログ＆Chatwork 通知する。"""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)

    transcript_id = body.get("transcript_id")
    segment_id = body.get("segment_id")
    error_type = body.get("error_type", "unknown")

    logger.error(
        "セグメント保存失敗報告: user=%s transcript=%s segment=%s error=%s",
        user.get("email"), transcript_id, segment_id, error_type,
    )

    import asyncio
    from backend.transcribe.chatwork import notify_save_failure
    asyncio.create_task(notify_save_failure(
        user_name=user.get("name") or user.get("email", "不明"),
        user_email=user.get("email", ""),
        transcript_id=transcript_id,
        segment_id=segment_id,
        error_type=error_type,
    ))
    return JSONResponse({"ok": True})


@app.get("/health")
async def health() -> JSONResponse:
    """Railway などのヘルスチェック用エンドポイント。認証不要。"""
    return JSONResponse({"status": "ok", "version": app.version})


@app.get("/api/admin/users-stats")
async def admin_users_stats(
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者向け: 全ユーザーの利用状況サマリー。"""
    from sqlalchemy import func
    from backend.transcribe.storage_usage import _AUDIO_DIR
    from backend.transcribe.cost import month_start_utc, estimate_cost_yen
    from backend.transcribe.retention import _ensure_utc_aware

    try:
        users = list(db.scalars(
            select(User)
            .options(selectinload(User.transcripts))
            .order_by(User.last_login_at.desc())
        ))
    except Exception as e:
        logger.error("users-stats: DB クエリ失敗 %s", e)
        return JSONResponse({"users": [], "db_error": str(e)}, status_code=200)

    audio_sizes: dict[int, int] = {}
    if _AUDIO_DIR.exists():
        for f in _AUDIO_DIR.iterdir():
            if f.is_file():
                try:
                    tid = int(f.stem)
                    audio_sizes[tid] = f.stat().st_size
                except ValueError:
                    pass

    month_start = month_start_utc()

    # 整文コスト（今月）をユーザー別に集計
    polish_rows = db.execute(
        select(
            PolishLog.created_by_user_id,
            func.count(PolishLog.id).label("count"),
            func.sum(PolishLog.cost_yen).label("cost"),
        )
        .where(PolishLog.created_at >= month_start)
        .group_by(PolishLog.created_by_user_id)
    ).all()
    polish_by_user: dict[int, dict] = {
        row.created_by_user_id: {"count": row.count, "cost": float(row.cost or 0)}
        for row in polish_rows
    }

    result = []
    for u in users:
        active_transcripts = [t for t in u.transcripts if t.deleted_at is None]
        audio_bytes = sum(audio_sizes.get(t.id, 0) for t in active_transcripts)
        last_upload = max((t.created_at for t in active_transcripts), default=None)

        # 累計音声時間（completed のみ）
        total_audio_secs = sum(
            t.audio_duration_seconds or 0
            for t in active_transcripts
            if t.status == "completed"
        )

        transcription_cost_month = 0
        count_this_month = 0
        for t in active_transcripts:
            if t.created_at is None:
                continue
            if _ensure_utc_aware(t.created_at) < month_start:
                continue
            count_this_month += 1
            if t.status == "completed":
                transcription_cost_month += int(t.cost_yen or 0)
            elif t.status in ("uploaded", "processing"):
                transcription_cost_month += estimate_cost_yen(t.audio_duration_seconds, t.model_tier or "best")

        polish_stats = polish_by_user.get(u.id, {"count": 0, "cost": 0.0})
        polish_cost_month = int(polish_stats["cost"])
        total_cost_month = transcription_cost_month + polish_cost_month

        # 累計音声時間の表示形式
        if total_audio_secs >= 3600:
            audio_time_pretty = f"{total_audio_secs / 3600:.1f}時間"
        elif total_audio_secs >= 60:
            audio_time_pretty = f"{int(total_audio_secs / 60)}分"
        else:
            audio_time_pretty = f"{int(total_audio_secs)}秒" if total_audio_secs > 0 else "—"

        result.append({
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "picture": u.picture_url,
            "transcript_count": len(active_transcripts),
            "transcript_count_this_month": count_this_month,
            "audio_bytes": audio_bytes,
            "audio_pretty": f"{audio_bytes / 1_000_000:.1f} MB" if audio_bytes > 0 else "0 MB",
            "total_audio_seconds": total_audio_secs,
            "audio_time_pretty": audio_time_pretty,
            "transcription_cost_this_month_yen": transcription_cost_month,
            "polish_cost_this_month_yen": polish_cost_month,
            "polish_count_this_month": polish_stats["count"],
            "total_cost_this_month_yen": total_cost_month,
            "total_cost_this_month_pretty": f"¥{total_cost_month:,}" if total_cost_month > 0 else "¥0",
            "last_login_at": _utc_iso(u.last_login_at),
            "last_upload_at": _utc_iso(last_upload),
            "last_seen_at": _utc_iso(u.last_seen_at),
        })

    # 処理中ジョブ数（デプロイ安全チェック用）
    processing_jobs = list(db.scalars(
        select(Transcript)
        .where(Transcript.status.in_(("uploaded", "processing")))
        .where(Transcript.deleted_at.is_(None))
    ))
    processing_jobs_info = [
        {
            "transcript_id": t.id,
            "status": t.status,
            "filename": t.original_filename,
            "user_id": t.user_id,
        }
        for t in processing_jobs
    ]

    # 整文中ジョブ（デプロイ安全チェック用）
    from backend.projects.routes import get_active_polish_jobs
    active_polish = get_active_polish_jobs()
    polish_jobs_info = []
    for job in active_polish:
        t_id = job.get("transcript_id")
        transcript = db.scalar(select(Transcript).where(Transcript.id == t_id)) if t_id else None
        owner = db.scalar(select(User).where(User.id == transcript.user_id)) if transcript else None
        # ユーザー名をresultから引く（すでにロード済み）
        user_name = owner.name if owner else "不明"
        polish_jobs_info.append({
            "job_id": job["job_id"],
            "transcript_id": t_id,
            "transcript_name": (transcript.original_filename or f"#{t_id}") if transcript else f"#{t_id}",
            "user_name": user_name,
            "batch_done": job["batch_done"],
            "batch_total": job["batch_total"],
        })

    return JSONResponse({"users": result, "processing_jobs": processing_jobs_info, "polish_jobs": polish_jobs_info})


@app.get("/api/admin/disk-status")
async def disk_status(user: AdminUser) -> JSONResponse:
    """ディスク使用量の診断。管理者確認用。"""
    import shutil
    from backend.db.session import RESOLVED_DB_PATH, DATABASE_URL
    _DB_PATH = RESOLVED_DB_PATH

    def dir_size(path: str) -> dict:
        p = Path(path)
        if not p.exists():
            return {"exists": False, "path": path}
        try:
            total = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            count = sum(1 for f in p.rglob("*") if f.is_file())
            return {"exists": True, "path": path, "bytes": total, "files": count,
                    "pretty": f"{total / 1_000_000:.1f} MB"}
        except Exception as e:
            return {"exists": True, "path": path, "error": str(e)}

    def file_info(path: str) -> dict:
        p = Path(path)
        if not p.exists():
            return {"exists": False, "path": path}
        try:
            return {"exists": True, "path": path, "bytes": p.stat().st_size,
                    "pretty": f"{p.stat().st_size / 1_000_000:.2f} MB"}
        except Exception as e:
            return {"exists": True, "path": path, "error": str(e)}

    def disk_free(path: str) -> dict:
        try:
            stat = shutil.disk_usage(path)
            return {
                "path": path,
                "total_gb": round(stat.total / 1e9, 2),
                "used_gb": round(stat.used / 1e9, 2),
                "free_gb": round(stat.free / 1e9, 2),
                "used_pct": round(stat.used * 100 / stat.total, 1),
            }
        except Exception as e:
            return {"path": path, "error": str(e)}

    # 音声ファイル一覧（transcriptID別サイズ）
    from backend.transcribe.storage_usage import _AUDIO_DIR
    audio_files = []
    if _AUDIO_DIR.exists():
        for f in sorted(_AUDIO_DIR.iterdir()):
            if f.is_file():
                audio_files.append({
                    "filename": f.name,
                    "bytes": f.stat().st_size,
                    "pretty": f"{f.stat().st_size / 1_000_000:.1f} MB",
                })

    db_path = str(_DB_PATH)
    return JSONResponse({
        "database_url": DATABASE_URL,
        "db_file": file_info(db_path),
        "db_wal": file_info(db_path + "-wal"),
        "db_shm": file_info(db_path + "-shm"),
        "data_dir": dir_size("/data"),
        "audio_files": audio_files,
        "disk_data": disk_free("/data"),
        "disk_app": disk_free("/app"),
    })


@app.post("/api/admin/free-audio-space")
async def free_audio_space(user: AdminUser) -> JSONResponse:
    """緊急: ディスクフル時に音声ファイルをDBへの書き込みなしで削除する。"""
    from backend.transcribe.storage_usage import _AUDIO_DIR
    deleted = []
    errors = []
    freed_bytes = 0
    if _AUDIO_DIR.exists():
        for f in sorted(_AUDIO_DIR.iterdir()):
            if f.is_file():
                size = f.stat().st_size
                try:
                    f.unlink()
                    deleted.append({"filename": f.name, "bytes": size})
                    freed_bytes += size
                    logger.info("緊急領域解放: 音声削除 %s (%d bytes)", f.name, size)
                except Exception as e:
                    errors.append({"filename": f.name, "error": str(e)})
    return JSONResponse({
        "deleted": deleted,
        "errors": errors,
        "freed_bytes": freed_bytes,
        "freed_pretty": f"{freed_bytes / 1_000_000:.1f} MB",
    })


@app.get("/api/admin/maintenance/status")
async def maintenance_status(user: AdminUser) -> JSONResponse:
    """メンテナンスモードの現在の状態を返す。"""
    active = _MAINTENANCE_FLAG.exists()
    return JSONResponse({"active": active})


@app.post("/api/admin/maintenance/start")
async def maintenance_start(user: AdminUser) -> JSONResponse:
    """メンテナンスモードを開始する（フラグファイルを作成）。"""
    _MAINTENANCE_FLAG.parent.mkdir(parents=True, exist_ok=True)
    _MAINTENANCE_FLAG.touch()
    logger.info("メンテナンスモード開始: %s", user["email"])
    return JSONResponse({"active": True})


@app.post("/api/admin/maintenance/stop")
async def maintenance_stop(user: AdminUser) -> JSONResponse:
    """メンテナンスモードを終了する（フラグファイルを削除）。"""
    if _MAINTENANCE_FLAG.exists():
        _MAINTENANCE_FLAG.unlink()
    logger.info("メンテナンスモード終了: %s", user["email"])
    return JSONResponse({"active": False})


@app.get("/api/admin/backup/db")
async def admin_download_backup(user: AdminUser):
    """管理者専用: SQLite DB を安全にバックアップしてダウンロードする。
    sqlite3.backup() を使うため、書き込み中でもデータ整合性が保たれる。
    """
    import sqlite3
    import tempfile
    from datetime import datetime, timezone
    from fastapi.responses import FileResponse
    from starlette.background import BackgroundTask
    from backend.db.session import RESOLVED_DB_PATH

    if not RESOLVED_DB_PATH or not RESOLVED_DB_PATH.exists():
        raise HTTPException(status_code=503, detail="バックアップ対象のDBファイルが見つかりません")

    jst_now = datetime.now(timezone.utc).astimezone()
    timestamp = jst_now.strftime("%Y%m%d_%H%M%S")
    filename = f"noto_backup_{timestamp}.db"
    tmp = Path(tempfile.mkdtemp()) / filename

    src = sqlite3.connect(str(RESOLVED_DB_PATH))
    dst = sqlite3.connect(str(tmp))
    src.backup(dst)
    src.close()
    dst.close()

    logger.info("DB バックアップダウンロード by %s: %s", user["email"], filename)
    return FileResponse(
        path=str(tmp),
        filename=filename,
        media_type="application/octet-stream",
        background=BackgroundTask(lambda: tmp.unlink(missing_ok=True)),
    )


@app.delete("/api/admin/speaker-history")
async def clear_speaker_history(
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
    user_id: int | None = None,
) -> JSONResponse:
    """管理者専用: 話者候補の履歴を削除する。
    user_id 指定 → そのユーザーのみ削除。
    user_id 未指定 → 管理者以外の全ユーザーの履歴を削除。
    """
    settings = load_settings()
    if user_id is not None:
        target = db.get(User, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
        result = db.execute(delete(SpeakerHistory).where(SpeakerHistory.user_id == user_id))
        count = result.rowcount
    else:
        # 管理者ユーザーの ID を除外
        admin_ids = [u.id for u in db.scalars(select(User).where(User.email == settings.admin_email))]
        stmt = delete(SpeakerHistory)
        if admin_ids:
            stmt = stmt.where(SpeakerHistory.user_id.notin_(admin_ids))
        result = db.execute(stmt)
        count = result.rowcount
    db.commit()
    logger.info("話者履歴クリア by %s: %d 件削除 (target_user_id=%s)", user["email"], count, user_id)
    return JSONResponse({"deleted": count})


@app.get("/api/admin/transcripts/{transcript_id}/polish-status")
async def admin_transcript_polish_status(
    transcript_id: int,
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者専用: 指定トランスクリプトのセグメントごとの整文状態を返す。
    整文済み(is_polished=True)のセグメントとそうでないセグメントの分布を確認するために使用。
    """
    transcript = db.get(Transcript, transcript_id)
    if transcript is None:
        raise HTTPException(status_code=404, detail="トランスクリプトが見つかりません")

    segments = list(db.scalars(
        select(Segment)
        .where(Segment.transcript_id == transcript_id)
        .order_by(Segment.order_index)
    ))

    def fmt_time(secs: float) -> str:
        h = int(secs // 3600)
        m = int((secs % 3600) // 60)
        s = int(secs % 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    polished = [s for s in segments if s.is_polished]
    not_polished = [s for s in segments if not s.is_polished]

    # 未整文セグメントの先頭10件（時刻付き）
    not_polished_sample = [
        {"id": s.id, "start": fmt_time(s.start_seconds), "text": s.text_content[:60]}
        for s in not_polished[:10]
    ]
    # 整文済みの最後のセグメント
    last_polished = polished[-1] if polished else None

    return JSONResponse({
        "transcript_id": transcript_id,
        "total": len(segments),
        "polished_count": len(polished),
        "not_polished_count": len(not_polished),
        "last_polished_start": fmt_time(last_polished.start_seconds) if last_polished else None,
        "last_polished_text": last_polished.text_content[:80] if last_polished else None,
        "not_polished_sample": not_polished_sample,
    })


@app.get("/admin/users/{target_user_id}", response_class=HTMLResponse)
async def admin_user_detail(
    request: Request,
    target_user_id: int,
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """管理者専用: 指定ユーザーの文字起こし一覧ページ。"""
    target = db.get(User, target_user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    return templates.TemplateResponse(
        request,
        "admin_user.html",
        {
            "app_version": app.version,
            "env": settings.env,
            "user": user,
            "is_admin": True,
            "target_user": {
                "id": target.id,
                "name": target.name,
                "email": target.email,
                "picture": target.picture_url,
            },
        },
    )


@app.get("/api/admin/users/{target_user_id}/transcripts")
async def admin_user_transcripts(
    target_user_id: int,
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者専用: 指定ユーザーの文字起こし一覧 (削除済み含む)。"""
    from backend.transcribe.storage_usage import _AUDIO_DIR
    from backend.transcribe.display import transcript_display_name

    target = db.get(User, target_user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")

    rows = list(
        db.scalars(
            select(Transcript)
            .where(Transcript.user_id == target_user_id)
            .order_by(Transcript.created_at.desc())
        )
    )

    # O(1)検索のためにstemの辞書を事前構築
    audio_stems: set[str] = set()
    if _AUDIO_DIR.exists():
        audio_stems = {f.stem for f in _AUDIO_DIR.iterdir()}

    result = []
    for t in rows:
        result.append({
            "id": t.id,
            "title": transcript_display_name(t),
            "status": t.status,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "deleted_at": t.deleted_at.isoformat() if t.deleted_at else None,
            "duration_sec": t.audio_duration_seconds,
            "file_size_bytes": t.file_size_bytes,
            "has_audio": str(t.id) in audio_stems,
        })

    return JSONResponse({"transcripts": result, "user": {"name": target.name, "email": target.email}})


@app.delete("/api/admin/transcripts/{transcript_id}/audio")
async def admin_delete_audio(
    transcript_id: int,
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者専用: 音声ファイルのみ削除（テキスト・セグメントは残す）。"""
    from backend.transcribe.storage import delete_stored_audio

    transcript = db.get(Transcript, transcript_id)
    if transcript is None:
        raise HTTPException(status_code=404, detail="文字起こしが見つかりません")

    deleted = delete_stored_audio(transcript_id)
    logger.info("管理者 %s が transcript %d の音声を削除", user["email"], transcript_id)
    return JSONResponse({"deleted": deleted})


@app.delete("/api/admin/transcripts/{transcript_id}")
async def admin_delete_transcript(
    transcript_id: int,
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者専用: 文字起こし全削除（音声＋ソフト削除）。"""
    from backend.transcribe.storage import delete_stored_audio
    from datetime import datetime, timezone

    transcript = db.get(Transcript, transcript_id)
    if transcript is None:
        raise HTTPException(status_code=404, detail="文字起こしが見つかりません")

    transcript.deleted_at = datetime.now(timezone.utc)
    db.commit()
    delete_stored_audio(transcript_id)
    logger.info("管理者 %s が transcript %d を全削除", user["email"], transcript_id)
    return JSONResponse({"deleted": True})


@app.get("/api/admin/error-logs")
async def admin_error_logs(
    user: AdminUser,
    db: Annotated[Session, Depends(get_db)],
) -> JSONResponse:
    """管理者専用: 直近100件のエラーログ。"""
    from backend.db.models import ErrorLog
    logs = list(db.scalars(
        select(ErrorLog)
        .order_by(ErrorLog.created_at.desc())
        .limit(100)
    ))
    return JSONResponse({
        "logs": [
            {
                "id": log.id,
                "created_at": log.created_at.isoformat() if log.created_at else None,
                "user_email": log.user_email,
                "method": log.method,
                "path": log.path,
                "status_code": log.status_code,
                "error_code": log.error_code,
                "transcript_id": log.transcript_id,
                "label": _ERROR_CODE_LABELS.get(log.error_code or "", ""),
            }
            for log in logs
        ]
    })


@app.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, user: AdminUser) -> HTMLResponse:
    """管理ページ。管理者のみ。"""
    import shutil
    from backend.transcribe.storage_usage import get_summary

    try:
        du = shutil.disk_usage("/data")
        disk_info = {
            "ok": True,
            "total_gb": f"{du.total / 1e9:.2f}",
            "used_gb": f"{du.used / 1e9:.2f}",
            "free_gb": f"{du.free / 1e9:.2f}",
            "percent": int(du.used * 100 / du.total),
        }
    except Exception as e:
        disk_info = {"ok": False, "error": str(e)}

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "app_version": app.version,
            "env": settings.env,
            "user": user,
            "is_admin": True,
            "disk_info": disk_info,
            "storage": get_summary(),
        },
    )


@app.post("/api/admin/free-audio-space-redirect", response_class=HTMLResponse)
async def free_audio_space_redirect(request: Request, user: AdminUser) -> HTMLResponse:
    """フォーム POST から呼ばれる版（ブラウザリダイレクト付き）。"""
    from backend.transcribe.storage_usage import _AUDIO_DIR
    import shutil
    freed_bytes = 0
    deleted_count = 0
    if _AUDIO_DIR.exists():
        for f in sorted(_AUDIO_DIR.iterdir()):
            if f.is_file():
                size = f.stat().st_size
                try:
                    f.unlink()
                    freed_bytes += size
                    deleted_count += 1
                    logger.info("緊急領域解放: 音声削除 %s (%d bytes)", f.name, size)
                except Exception as e:
                    logger.warning("音声削除失敗: %s %s", f.name, e)
    try:
        du = shutil.disk_usage("/data")
        disk_info = f"合計 {du.total/1e9:.2f} GB / 使用 {du.used/1e9:.2f} GB / 空き {du.free/1e9:.2f} GB ({du.used*100//du.total}%)"
    except Exception:
        disk_info = "取得失敗"
    html = f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>削除完了</title>
<style>body{{font-family:sans-serif;max-width:600px;margin:40px auto;padding:0 20px}}
.ok{{background:#f0fff4;border:1px solid #9ae6b4;padding:16px;border-radius:8px}}</style></head>
<body>
<h1>削除完了</h1>
<div class="ok">
<p>✅ {deleted_count} 件の音声ファイルを削除しました（{freed_bytes/1_000_000:.1f} MB 解放）</p>
<p><strong>現在のディスク:</strong> {disk_info}</p>
</div>
<p>これで新しいファイルをアップロードできるようになりました。</p>
<p><a href="/">← ホームに戻る</a></p>
</body></html>"""
    return HTMLResponse(html)


@app.get("/", response_class=HTMLResponse)
async def home(
    request: Request,
    user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
) -> HTMLResponse:
    """ホーム画面。認証必須。アップロード UI + 履歴一覧。

    v1.0.2 以降、月次コストはヘッダーの cost インジケーター (base.html)
    で表示するためここでは渡さない。ストレージ使用量も同様にヘッダー側で
    取得する。
    """
    stmt = (
        select(Transcript)
        .where(Transcript.user_id == user["id"])
        .where(Transcript.deleted_at.is_(None))
        .order_by(Transcript.created_at.desc())
        .limit(50)
    )
    transcripts = list(db.scalars(stmt))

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

    from backend.transcribe.storage_usage import get_effective_max_upload_bytes
    from backend.projects.routes import get_polish_status_map
    transcript_ids = [t.id for t in transcripts] + [t.id for t in shared_transcripts]
    polish_status_map = get_polish_status_map(transcript_ids, db)

    # 自分のtranscriptを共有しているユーザー一覧（ダッシュボード表示用）
    own_ids = [t.id for t in transcripts]
    shares_map: dict[int, list[dict]] = {}
    if own_ids:
        all_shares = list(db.scalars(
            select(TranscriptShare).where(TranscriptShare.transcript_id.in_(own_ids))
        ))
        for s in all_shares:
            shares_map.setdefault(s.transcript_id, []).append({
                "name": s.shared_with.name if s.shared_with else "ユーザー",
                "picture_url": (s.shared_with.picture_url or "") if s.shared_with else "",
            })

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "app_version": app.version,
            "env": settings.env,
            "user": user,
            "is_admin": user["email"].lower() == settings.admin_email,
            "transcripts": transcripts,
            "shared_transcripts": shared_transcripts,
            "max_upload_bytes": get_effective_max_upload_bytes(),
            "polish_status_map": polish_status_map,
            "shares_map": shares_map,
        },
    )


@app.get("/help", response_class=HTMLResponse)
async def help_page(
    request: Request,
    user: CurrentUser,
) -> HTMLResponse:
    """使い方ガイド (ヘルプ画面)。ログイン必須。"""
    return templates.TemplateResponse(
        request,
        "help.html",
        {
            "app_version": app.version,
            "env": settings.env,
            "user": user,
            "is_admin": user["email"].lower() == settings.admin_email,
        },
    )
