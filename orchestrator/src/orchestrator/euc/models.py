"""EUC Lab ORM models. Two tables, isolated from Server-lab schema."""

from datetime import datetime

from sqlalchemy import (
    Column, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import relationship

from orchestrator.models.database import Base


class EucUploadORM(Base):
    __tablename__ = "euc_uploads"

    id = Column(Integer, primary_key=True, autoincrement=True)
    test_case_id = Column(String(255), nullable=False)
    agent_name = Column(String(255), nullable=False)
    agent_version = Column(String(128), nullable=False)
    host_name = Column(String(255), nullable=False)
    cycle_count = Column(Integer, nullable=False)
    folder_path = Column(String(1024), nullable=False)
    status = Column(String(32), nullable=False, default="ok")
    uploaded_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    notes = Column(Text, nullable=True)

    cycles = relationship(
        "EucCycleORM",
        back_populates="upload",
        cascade="all, delete-orphan",
        order_by="EucCycleORM.cycle_number",
    )

    __table_args__ = (
        UniqueConstraint("test_case_id", "agent_name", "agent_version",
                         name="uq_euc_uploads_tc_agent_version"),
    )


class EucCycleORM(Base):
    __tablename__ = "euc_cycles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    upload_id = Column(Integer, ForeignKey("euc_uploads.id", ondelete="CASCADE"),
                       nullable=False, index=True)
    cycle_number = Column(Integer, nullable=False)
    procyon_run_id = Column(String(64), nullable=True)

    procyon_overall_score = Column(Float, nullable=True)
    procyon_word_score = Column(Float, nullable=True)
    procyon_excel_score = Column(Float, nullable=True)
    procyon_ppt_score = Column(Float, nullable=True)
    procyon_outlook_score = Column(Float, nullable=True)

    procyon_per_task_json = Column(Text, nullable=True)
    stats_aggregated_json = Column(Text, nullable=True)

    sample_count = Column(Integer, nullable=True)
    duration_seconds = Column(Float, nullable=True)

    upload = relationship("EucUploadORM", back_populates="cycles")
