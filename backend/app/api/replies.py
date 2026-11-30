from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload

from ..models import Email, Reply
from ..schemas import ReplyOut, ReplyReviseIn, ReplyReviseOut, ReplyUpdate, ReplyWithEmail
from ..services import llm
from ..services.agent_runner import send_reply
from .deps import get_current_user, get_db

router = APIRouter(
    prefix="/api/replies", tags=["replies"], dependencies=[Depends(get_current_user)]
)


def _get_or_404(db: Session, reply_id: int) -> Reply:
    reply = db.get(Reply, reply_id)
    if reply is None:
        raise HTTPException(status_code=404, detail="Reply not found")
    return reply


@router.get("", response_model=list[ReplyWithEmail])
def list_replies(
    status: str = "draft", mailbox_id: int | None = None, db: Session = Depends(get_db)
):
    query = db.query(Reply).options(joinedload(Reply.email)).filter(Reply.status == status)
    if mailbox_id is not None:
        query = query.join(Email, Reply.email_id == Email.id).filter(
            Email.mailbox_id == mailbox_id
        )
    return query.order_by(Reply.id.desc()).all()


@router.put("/{reply_id}", response_model=ReplyOut)
def update_reply(reply_id: int, payload: ReplyUpdate, db: Session = Depends(get_db)):
    reply = _get_or_404(db, reply_id)
    if reply.status != "draft":
        raise HTTPException(status_code=400, detail="Only drafts can be edited")
    reply.body = payload.body
    db.commit()
    db.refresh(reply)
    return reply


@router.post("/{reply_id}/approve", response_model=ReplyOut)
def approve_reply(reply_id: int, db: Session = Depends(get_db)):
    reply = _get_or_404(db, reply_id)
    if reply.status != "draft":
        raise HTTPException(status_code=400, detail="Only drafts can be approved")
    try:
        send_reply(db, reply)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SMTP send failed: {exc}")
    return reply


@router.post("/{reply_id}/reject", response_model=ReplyOut)
def reject_reply(reply_id: int, db: Session = Depends(get_db)):
    reply = _get_or_404(db, reply_id)
    if reply.status != "draft":
        raise HTTPException(status_code=400, detail="Only drafts can be rejected")
    reply.status = "rejected"
    reply.email.status = "ignored"
    db.commit()
    db.refresh(reply)
    return reply


@router.post("/{reply_id}/revise", response_model=ReplyReviseOut)
def revise_reply(reply_id: int, payload: ReplyReviseIn, db: Session = Depends(get_db)):
    """Rewrite a draft with the AI per an instruction. Not persisted - the client
    edits the result and saves/approves it as usual."""
    reply = _get_or_404(db, reply_id)
    if reply.status != "draft":
        raise HTTPException(status_code=400, detail="Only drafts can be revised")
    email = reply.email
    agent = email.mailbox.agent
    if agent is None:
        raise HTTPException(status_code=422, detail="No agent configured for this mailbox")
    try:
        client, default_model = llm.get_llm(db)
    except llm.LLMNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    try:
        body = llm.draft_reply(
            client, agent.model or default_model, agent, agent.documents, email,
            payload.instruction, current_draft=payload.body or reply.body,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM error: {exc}")
    return ReplyReviseOut(body=body)
