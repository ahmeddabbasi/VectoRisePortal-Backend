from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.deps import get_current_user
from app.core.lockout import login_guard
from app.database import get_db
from app.models.employee import Employee
from app.models.user import User
from app.schemas.hrm import LoginRequest, PasswordChange, TokenResponse, UserOut
from app.services.auth import authenticate_user, create_access_token, hash_password, verify_password
from app.services.audit import AuditService
from app.services.hierarchy import HierarchyService
from app.services.presence import presence_acknowledged

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    from app.core.background_writes import persist_login

    ip = request.client.host if request.client else "unknown"
    login_guard.check(ip, payload.email)
    user = authenticate_user(db, payload.email, payload.password)
    if not user:
        login_guard.fail(ip, payload.email)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    login_guard.succeed(payload.email)
    employee = user.employee
    background_tasks.add_task(persist_login, user.id)
    return TokenResponse(
        access_token=create_access_token(user.email, user.role, user.employee_id, user.token_version or 0),
        role=user.role,
        employee_id=user.employee_id,
        name=employee.name if employee else None,
        email=user.email,
        sales_access=user.role == "admin" or bool(user.sales_access),
        can_review_tasks=user.role == "admin" or bool(user.can_review_tasks),
        leads_team=_leads_team(db, user),
        presence_acknowledged=presence_acknowledged(user),
    )


def _leads_team(db: Session, user: User) -> bool:
    if user.role == "admin":
        return True
    if not user.employee_id:
        return False
    return bool(HierarchyService(db).report_ids(user.employee_id))


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.summary_cache import get_summary, store_summary

    cached = get_summary(user.id, "/api/auth/me", "")
    if cached is not None:
        return cached
    employee = db.get(Employee, user.employee_id) if user.employee_id else None
    payload = UserOut(
        id=user.id,
        email=user.email,
        role=user.role,
        employee_id=user.employee_id,
        is_active=user.is_active,
        name=employee.name if employee else None,
        sales_access=user.role == "admin" or bool(user.sales_access),
        can_review_tasks=user.role == "admin" or bool(user.can_review_tasks),
        leads_team=_leads_team(db, user),
        presence_acknowledged=presence_acknowledged(user),
    )
    store_summary(user.id, "/api/auth/me", "", payload)
    return payload


@router.post("/change-password")
def change_password(payload: PasswordChange, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.hashed_password = hash_password(payload.new_password)
    user.token_version = int(user.token_version or 0) + 1
    AuditService(db).log("password_changed", user)
    db.commit()
    from app.core.auth_cache import invalidate_user

    invalidate_user(user.email, user.id)
    return {
        "status": "ok",
        "access_token": create_access_token(user.email, user.role, user.employee_id, user.token_version),
    }
