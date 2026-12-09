"""SQLAlchemy ORM モデル定義。

スキーマの正典は ``docs/DATA_MODEL.md``。ここの定義と一致させること。
スキーマを変更したら Alembic でマイグレーションを生成すること:

    alembic revision --autogenerate -m "短い説明"
    alembic upgrade head
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db.session import Base


def _utcnow() -> datetime:
    """SQLite では timezone-aware を保持するために、こちらで UTC 時刻を生成する。"""
    return datetime.now(timezone.utc)


# ── users ──────────────────────────────────────────────────────────────────
class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    picture_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
    last_login_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    company: Mapped[str | None] = mapped_column(String(200), nullable=True)
    job_title: Mapped[str | None] = mapped_column(String(200), nullable=True)

    google_refresh_token: Mapped[str | None] = mapped_column(String(512), nullable=True)

    transcripts: Mapped[list["Transcript"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    speaker_history: Mapped[list["SpeakerHistory"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    vocabulary: Mapped[list["UserVocabulary"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


# ── transcripts ────────────────────────────────────────────────────────────
class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    original_filename: Mapped[str] = mapped_column(String(500), nullable=False)
    # ユーザーがリネームした表示名。未設定なら original_filename を表示に使う。
    title: Mapped[str | None] = mapped_column(String(500), nullable=True)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    audio_duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)

    # ステータス列挙: uploading / processing / completed / failed / deleted
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)

    # モデル選択: best / nano
    model_tier: Mapped[str] = mapped_column(String(10), nullable=False, default="best")
    language: Mapped[str] = mapped_column(String(10), nullable=False, default="ja")

    assemblyai_transcript_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cost_yen: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        index=True,
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )

    # OKF (OpenKnowledgeFormat) メタ情報 — Claude 整文のコンテキストとして使用
    meeting_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    meeting_location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    overview: Mapped[str | None] = mapped_column(Text, nullable=True)
    meeting_purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    meeting_agenda: Mapped[str | None] = mapped_column(Text, nullable=True)
    # JSON 配列テキスト: ["田中", "鈴木"] — 話者ポップアップ候補に統合
    meeting_participants: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 最後に整文を実行した日時（コンテキスト更新後の再整文促進に使用）
    last_polished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 文字起こし完了後に自動ピックアップした固有名詞候補（JSON配列文字列）
    pickup_suggestions: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 文字起こし完了後の品質チェック結果（JSON配列文字列: [{segment_id, type, note}]）
    quality_check_result: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(back_populates="transcripts")
    segments: Mapped[list["Segment"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
        order_by="Segment.order_index",
    )
    speakers: Mapped[list["Speaker"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
    )
    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
    )
    polish_logs: Mapped[list["PolishLog"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
    )
    shares: Mapped[list["TranscriptShare"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
    )
    vocabulary: Mapped[list["TranscriptVocabulary"]] = relationship(
        back_populates="transcript",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        # 「一覧表示」（ユーザー別・soft delete 除外・新しい順）用の複合 INDEX
        Index(
            "ix_transcripts_user_deleted_created",
            "user_id",
            "deleted_at",
            "created_at",
        ),
    )


# ── segments ───────────────────────────────────────────────────────────────
class Segment(Base):
    __tablename__ = "segments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("transcripts.id", ondelete="CASCADE"),
        nullable=False,
    )
    order_index: Mapped[int] = mapped_column(Integer, nullable=False)

    start_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    end_seconds: Mapped[float] = mapped_column(Float, nullable=False)

    # 内部ラベル（例: "SPEAKER_00"）
    speaker_label: Mapped[str] = mapped_column(String(50), nullable=False)
    text_content: Mapped[str] = mapped_column(Text, nullable=False)
    # AssemblyAI が返した元のテキスト（変更不可）。
    original_asr_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 整文実行直前の text_content（ユーザーの編集・承認済み状態）。「整文前に戻す」で使用。
    pre_polish_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 個別の話者名上書き（NULL なら speakers テーブルの display_name を引く）
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)

    is_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_polished: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_bookmarked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    bookmark_memo: Mapped[str | None] = mapped_column(Text, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "decision"（決定事項）/ "todo"（アクションアイテム）/ None
    tag: Mapped[str | None] = mapped_column(String(20), nullable=True)

    # セグメントレビュー (collaboration v1)
    reviewed_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    comment_author_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    comment_author: Mapped["User | None"] = relationship(foreign_keys=[comment_author_user_id])

    bookmarked_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # 最後にテキストを編集したユーザー（共同編集の帰属表示用）
    last_editor_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    transcript: Mapped["Transcript"] = relationship(back_populates="segments")
    reviewed_by: Mapped["User | None"] = relationship(foreign_keys=[reviewed_by_user_id])
    last_editor: Mapped["User | None"] = relationship(foreign_keys=[last_editor_user_id])

    __table_args__ = (
        Index("ix_segments_transcript_order", "transcript_id", "order_index"),
    )


# ── speakers ───────────────────────────────────────────────────────────────
class Speaker(Base):
    __tablename__ = "speakers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("transcripts.id", ondelete="CASCADE"),
        nullable=False,
    )
    speaker_label: Mapped[str] = mapped_column(String(50), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    color: Mapped[str | None] = mapped_column(String(20), nullable=True)
    person_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("people.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
    )

    transcript: Mapped["Transcript"] = relationship(back_populates="speakers")
    person: Mapped["Person | None"] = relationship(foreign_keys=[person_id])

    __table_args__ = (
        UniqueConstraint(
            "transcript_id", "speaker_label", name="uq_speakers_transcript_label"
        ),
    )


# ── speaker_history ────────────────────────────────────────────────────────
class SpeakerHistory(Base):
    __tablename__ = "speaker_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    last_used_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
    )
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    user: Mapped["User"] = relationship(back_populates="speaker_history")

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_speaker_history_user_name"),
        Index("ix_speaker_history_user_recent", "user_id", "last_used_at"),
    )


# ── people ────────────────────────────────────────────────────────────────
class Person(Base):
    """ユーザーごとの人物台帳。話者リネームの候補・参加者管理に使用。"""

    __tablename__ = "people"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    company: Mapped[str | None] = mapped_column(String(200), nullable=True)
    job_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    role: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    owner: Mapped["User"] = relationship()

    __table_args__ = (
        UniqueConstraint("owner_user_id", "name", name="uq_people_owner_name"),
    )


# ── transcript_shares ──────────────────────────────────────────────────────
class TranscriptShare(Base):
    __tablename__ = "transcript_shares"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transcripts.id", ondelete="CASCADE"), nullable=False
    )
    shared_with_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    # コラボレーション機能 (collaboration v1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="invited")
    can_edit_segments: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_edit_meeting_info: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    can_polish: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    transcript: Mapped["Transcript"] = relationship(back_populates="shares")
    shared_with: Mapped["User"] = relationship(foreign_keys=[shared_with_user_id])

    __table_args__ = (
        UniqueConstraint("transcript_id", "shared_with_user_id", name="uq_transcript_share"),
    )


# ── themes ─────────────────────────────────────────────────────────────────
class Theme(Base):
    __tablename__ = "themes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    projects: Mapped[list["Project"]] = relationship(
        back_populates="theme", cascade="all, delete-orphan"
    )


# ── projects ────────────────────────────────────────────────────────────────
class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    theme_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("themes.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    theme: Mapped["Theme | None"] = relationship(back_populates="projects")
    members: Mapped[list["ProjectMember"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    vocabulary: Mapped[list["ProjectVocabulary"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )
    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="project", cascade="all, delete-orphan"
    )


# ── project_members ─────────────────────────────────────────────────────────
class ProjectMember(Base):
    __tablename__ = "project_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    # 社外メンバーの場合は手入力（user_id=None の場合に使用）
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    company: Mapped[str | None] = mapped_column(String(200), nullable=True)
    job_title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    project_role: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    project: Mapped["Project"] = relationship(back_populates="members")
    user: Mapped["User | None"] = relationship()


# ── project_vocabulary ──────────────────────────────────────────────────────
class ProjectVocabulary(Base):
    __tablename__ = "project_vocabulary"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    word: Mapped[str] = mapped_column(String(200), nullable=False)
    meaning: Mapped[str | None] = mapped_column(Text, nullable=True)
    reading: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    project: Mapped["Project"] = relationship(back_populates="vocabulary")


# ── transcript_vocabulary ────────────────────────────────────────────────────
class TranscriptVocabulary(Base):
    """個別音声ファイルに紐づく固有名詞辞書。整文コンテキストに使用する。"""

    __tablename__ = "transcript_vocabulary"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transcripts.id", ondelete="CASCADE"), nullable=False
    )
    word: Mapped[str] = mapped_column(String(200), nullable=False)
    meaning: Mapped[str | None] = mapped_column(Text, nullable=True)
    reading: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    transcript: Mapped["Transcript"] = relationship(back_populates="vocabulary")


# ── user_vocabulary ──────────────────────────────────────────────────────────
class UserVocabulary(Base):
    """ユーザー全体で有効な常用語辞書。プロジェクト・スポット問わず整文・Haiku処理に使用する。"""

    __tablename__ = "user_vocabulary"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    word: Mapped[str] = mapped_column(String(200), nullable=False)
    meaning: Mapped[str | None] = mapped_column(Text, nullable=True)
    reading: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    user: Mapped["User"] = relationship(back_populates="vocabulary")


# ── attachments ─────────────────────────────────────────────────────────────
class Attachment(Base):
    """PJTまたは個別MTGに添付する資料。Claude の整文コンテキストとして使用する。"""

    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # PJT添付: project_id 設定、transcript_id は NULL
    # MTG添付: transcript_id 設定、project_id は NULL
    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    transcript_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("transcripts.id", ondelete="CASCADE"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    # 'url' | 'text' | 'markdown'
    attachment_type: Mapped[str] = mapped_column(String(20), nullable=False)
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    raw_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 登録時に一度だけ Claude で処理したサマリー。整文時はこれを使う。
    processed_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    project: Mapped["Project | None"] = relationship(back_populates="attachments")
    transcript: Mapped["Transcript | None"] = relationship(back_populates="attachments")


# ── polish_logs ──────────────────────────────────────────────────────────────
class PolishLog(Base):
    """整文実行のコストログ。管理者ダッシュボードの今月コストに反映する。"""

    __tablename__ = "polish_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transcript_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transcripts.id", ondelete="CASCADE"), nullable=False
    )
    # 'haiku' | 'sonnet'
    model: Mapped[str] = mapped_column(String(20), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_yen: Mapped[float] = mapped_column(Float, nullable=False)
    created_by_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    # 採用前の整文結果JSON。採用 or キャンセル後にNULLクリア。
    # サーバー再起動後もページロード時に結果を復元できるようにする。
    pending_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 'running' | 'done' | 'error' | 'dismissed'
    job_status: Mapped[str] = mapped_column(String(20), nullable=False, server_default='done')

    transcript: Mapped["Transcript"] = relationship(back_populates="polish_logs")


# ── error_logs ────────────────────────────────────────────────────────────────
class ErrorLog(Base):
    """ユーザーが遭遇した HTTP エラーの自動記録。管理者ダッシュボードで確認できる。"""

    __tablename__ = "error_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, index=True
    )
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    user_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    path: Mapped[str] = mapped_column(String(500), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    transcript_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
