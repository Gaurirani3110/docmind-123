"""Seed a demo account with two sample documents.

The seed is idempotent and only runs when SEED_DEMO=true.
"""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Activity, Document, User, new_id
from .security import hash_password, verify_password
from .services.docx_io import DocxBuilder
from .services.extract import extract_file
from .services.rag import index_document

SAMPLE_A = {
    "title": "The Future of Remote Work - Research Brief",
    "category": "Research",
    "tags": ["remote work", "future of work", "productivity"],
    "paras": [
        ("Title", "The Future of Remote Work: A Research Brief"),
        ("Heading 1", "Executive overview"),
        ("Normal", "Remote and hybrid work moved from an emergency measure to a permanent operating model for many organisations between 2020 and 2026. This brief synthesises research on productivity, employee wellbeing, real-estate costs and team collaboration. The central finding is that remote work performs best when it is intentional: clear expectations, asynchronous communication and regular in-person time matter more than the number of days spent in an office."),
        ("Normal", "Across the studies reviewed, fully remote teams reported productivity gains of 8 to 14 percent in focused individual work, while hybrid teams reported the strongest overall satisfaction. The gains were smaller in roles that depend on spontaneous collaboration, mentoring or rapid iteration."),
        ("Heading 1", "Key findings"),
        ("List Bullet", "Focused work improves: employees save an average of 54 minutes per day on commuting and report fewer interruptions during deep-work blocks."),
        ("List Bullet", "Hybrid is the most durable model: 63 percent of surveyed knowledge workers prefer two to three office days per week."),
        ("List Bullet", "Onboarding suffers without structure: new hires in unstructured remote programmes were 27 percent less likely to report confidence in their role after 90 days."),
        ("List Bullet", "Real-estate savings are real but uneven: organisations reduced office space by 18 percent on average, while energy and technology costs increased."),
        ("List Bullet", "Meeting overload is the biggest risk: remote employees spend 13 percent more time in scheduled meetings than office-based peers."),
        ("Heading 1", "Productivity"),
        ("Normal", "Individual productivity rises when remote work removes commuting and gives employees control over their environment. The effect is strongest for tasks that require concentration, such as writing, analysis and software development. However, productivity gains depend on reliable tools, clear priorities and managers who measure outcomes rather than activity."),
        ("Normal", "A two-year study of 1,200 knowledge workers found that the largest predictor of remote productivity was not location but clarity: teams with written goals and weekly priority reviews reported 21 percent higher output. The second strongest predictor was the quality of home internet and workspace."),
        ("Heading 1", "Collaboration and culture"),
        ("Normal", "Remote teams can collaborate well, but they need deliberate design. Default video calls are not a substitute for informal connection. High-performing teams use a mix of asynchronous documentation, short focused meetings, and periodic in-person sessions for trust-building and complex problem solving."),
        ("Normal", "Culture is transmitted through stories, rituals and observed behaviour. In distributed settings, leaders must make these explicit. Recognition, transparent decision logs and consistent one-to-ones help maintain fairness and belonging."),
        ("Heading 1", "Wellbeing"),
        ("Normal", "Remote work can improve wellbeing by reducing commute stress and increasing time with family. It can also blur boundaries and increase isolation. The research recommends protected focus hours, meeting-free days, and manager training on spotting burnout. Employees with high autonomy and low after-hours expectations reported the best wellbeing outcomes."),
        ("Heading 1", "Recommendations"),
        ("List Number", "Adopt a hybrid default with two to three anchor days and team-level flexibility."),
        ("List Number", "Publish written working agreements covering response times, meeting norms and decision ownership."),
        ("List Number", "Redesign onboarding around a 30-60-90 day plan with assigned mentors and weekly check-ins."),
        ("List Number", "Measure outcomes and wellbeing together; avoid surveillance-based productivity metrics."),
        ("List Number", "Invest in asynchronous documentation and reduce recurring meetings by at least 20 percent."),
        ("Heading 1", "Conclusion"),
        ("Normal", "Remote work is not inherently more or less productive than office work. Its value depends on operating discipline. Organisations that combine flexibility with clear goals, strong onboarding, purposeful collaboration and respect for boundaries are likely to capture the benefits while limiting the risks."),
    ],
}

SAMPLE_B = {
    "title": "Remote Work Policy 2026 - Version 2",
    "category": "Policy",
    "tags": ["policy", "hybrid", "hr"],
    "paras": [
        ("Title", "Remote Work Policy 2026 - Version 2"),
        ("Heading 1", "Purpose and scope"),
        ("Normal", "This policy sets out how employees may work remotely in 2026. It applies to all full-time and part-time employees in knowledge-work roles. Version 2 introduces three anchor office days, a new meeting-free Wednesday, and an expanded home-office allowance. Contractors are covered by separate agreements."),
        ("Heading 1", "Working model"),
        ("Normal", "The company adopts a hybrid model. Employees are expected to attend the office on Tuesday, Wednesday and Thursday. Monday and Friday are flexible remote days. Teams may adjust anchor days with director approval, provided that at least two common days remain. Fully remote arrangements require an exception approved by the People team."),
        ("Heading 1", "Key changes from version 1"),
        ("List Bullet", "Anchor days increased from two to three days per week."),
        ("List Bullet", "A company-wide meeting-free Wednesday was introduced."),
        ("List Bullet", "Home-office allowance increased from $500 to $900 per year."),
        ("List Bullet", "Core collaboration hours are now 10:00 to 15:00 local time."),
        ("List Bullet", "A formal 30-60-90 day onboarding plan is mandatory for new hires."),
        ("Heading 1", "Meetings and focus time"),
        ("Normal", "Recurring meetings should be reviewed each quarter. Wednesday is meeting-free except for customer-critical or incident calls. Teams are encouraged to replace status meetings with written updates. Employees should block at least two hours of focus time each day."),
        ("Heading 1", "Equipment and expenses"),
        ("Normal", "The home-office allowance covers desks, chairs, monitors and lighting. Receipts are required. Internet costs are reimbursed at $30 per month for employees who work remotely more than one day per week. Equipment remains company property and must be returned when employment ends."),
        ("Heading 1", "Onboarding and mentoring"),
        ("Normal", "Every new hire receives a mentor and a written 30-60-90 day plan. Managers must hold weekly one-to-ones for the first three months and monthly career conversations thereafter. New hires are expected to attend the office at least twice per month during their first 90 days."),
        ("Heading 1", "Wellbeing and boundaries"),
        ("Normal", "Managers must not require after-hours responses except in agreed on-call rotations. Employees are encouraged to use focus hours and take their full annual leave. The company provides a wellbeing allowance and confidential counselling service."),
        ("Heading 1", "Measurement and review"),
        ("Normal", "The policy will be reviewed in December 2026. Success will be measured through retention, engagement, wellbeing and delivery outcomes. The company will not use keystroke monitoring or always-on camera requirements."),
    ],
}


def _write_doc(path: Path, data: dict) -> None:
    builder = DocxBuilder(
        font_family="Calibri",
        base_size=11,
        margin_mm=22,
        footer_source="DocMind sample library",
    )
    number = 0
    for style, text in data["paras"]:
        if style == "List Bullet":
            builder.add_bullet(text)
        elif style == "List Number":
            number += 1
            builder.add_bullet(text, marker=f"{number}.")
        elif style == "Title":
            builder.add_title(text)
        elif style.startswith("Heading"):
            builder.add_heading(text, level=int(style.split()[-1]))
        else:
            builder.add_paragraph(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    builder.save(path, title=data["title"])


def _seed_document(db: Session, user: User, data: dict, index: int) -> None:
    existing = db.scalar(
        select(Document).where(
            Document.user_id == user.id, Document.original_filename == f"sample-{index}.docx"
        )
    )
    if existing:
        return
    folder = settings.uploads_dir / user.id
    path = folder / f"sample-{index}.docx"
    _write_doc(path, data)
    document = Document(
        id=new_id(),
        user_id=user.id,
        title=data["title"],
        original_filename=f"sample-{index}.docx",
        stored_path=str(path),
        mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ext=".docx",
        size_bytes=path.stat().st_size,
        category=data["category"],
        tags=data["tags"],
        status="processing",
    )
    db.add(document)
    db.commit()
    try:
        result = extract_file(path)
        document.text = result.text
        document.page_count = result.page_count
        document.word_count = result.word_count
        document.status = "processed"
        db.commit()
        index_document(db, document, result)
        db.add(
            Activity(
                user_id=user.id,
                kind="upload",
                title=f"Sample document added: {document.title}",
                detail=f"{document.page_count} pages · {document.word_count:,} words",
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001 - demo seeding must never block startup
        document.status = "failed"
        document.error = "Demo document could not be processed."
        db.commit()


def seed_demo(db: Session) -> None:
    if not settings.seed_demo:
        return
    email = settings.demo_email.lower().strip()
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(
            name="Aarav Sharma",
            email=email,
            password_hash=hash_password(settings.demo_password),
            settings={
                "theme": "system",
                "language": "en",
                "notifications": {"product": True, "weekly": False, "security": True},
            },
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    elif not verify_password(settings.demo_password, user.password_hash):
        user.password_hash = hash_password(settings.demo_password)
        db.commit()

    _seed_document(db, user, SAMPLE_A, 1)
    _seed_document(db, user, SAMPLE_B, 2)
