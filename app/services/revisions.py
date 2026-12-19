import json

from sqlalchemy.orm import Session

from app.core.time import format_pkt
from app.models.record_revision import RecordRevision
from app.models.user import User


def bump_version(row, expected: int | None) -> None:
    current = int(getattr(row, "version", 1) or 1)
    if expected is not None and int(expected) != current:
        from fastapi import HTTPException

        raise HTTPException(status_code=409, detail="This was updated by someone else. Refresh and try again.")
    row.version = current + 1


def record_revision(db: Session, actor: User | None, entity_type: str, entity_id: int, version: int, before: dict, after: dict) -> None:
    changes = {
        field: {"old": before.get(field), "new": after.get(field)}
        for field in sorted(set(before) | set(after))
        if before.get(field) != after.get(field)
    }
    if not changes:
        return
    db.add(
        RecordRevision(
            entity_type=entity_type,
            entity_id=entity_id,
            version=version,
            actor_id=actor.id if actor else None,
            summary=", ".join(changes),
            changes_json=json.dumps(changes, default=str),
        )
    )


def list_revisions(db: Session, entity_type: str, entity_id: int) -> list[dict]:
    rows = (
        db.query(RecordRevision)
        .filter(RecordRevision.entity_type == entity_type, RecordRevision.entity_id == entity_id)
        .order_by(RecordRevision.created_at.desc(), RecordRevision.id.desc())
        .all()
    )
    result = []
    for row in rows:
        actor = db.get(User, row.actor_id) if row.actor_id else None
        result.append(
            {
                "id": row.id,
                "version": row.version,
                "editor": actor.email if actor else "System",
                "summary": row.summary,
                "changes": json.loads(row.changes_json),
                "created_label": format_pkt(row.created_at),
            }
        )
    return result
