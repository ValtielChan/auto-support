"""Live mailbox ('augmented inbox'): browse the real IMAP folder, toggle read/
unread, reply and delete - merged with the agent's verdict on each message."""

import hashlib

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..models import Email, Mailbox, Reply, Translation, utcnow
from ..schemas import (
    InboxAgentDetail,
    InboxDeleteIn,
    InboxFlagIn,
    InboxList,
    InboxMessage,
    InboxReplyIn,
    InboxReplyOut,
    InboxSuggestIn,
    InboxSuggestOut,
    InboxTranslateOut,
)
from ..services import bbcode, crypto, imap_client, llm, smtp_client
from .deps import get_current_user, get_db

router = APIRouter(
    prefix="/api/mailboxes", tags=["inbox"], dependencies=[Depends(get_current_user)]
)


def _mailbox(db: Session, mailbox_id: int) -> Mailbox:
    mailbox = db.get(Mailbox, mailbox_id)
    if mailbox is None:
        raise HTTPException(status_code=404, detail="Mailbox not found")
    return mailbox


def _imap_args(mailbox: Mailbox) -> dict:
    return dict(
        host=mailbox.imap_host,
        port=mailbox.imap_port,
        use_ssl=mailbox.imap_ssl,
        username=mailbox.imap_username,
        password=crypto.decrypt(mailbox.imap_password_enc),
        folder=mailbox.imap_folder,
    )


def _verdicts(db: Session, mailbox_id: int, message_ids: list[str]) -> dict:
    """Map message_id -> the agent's ingested Email row, for the given messages."""
    if not message_ids:
        return {}
    rows = (
        db.query(Email)
        .filter(Email.mailbox_id == mailbox_id, Email.message_id.in_(message_ids))
        .all()
    )
    return {e.message_id: e for e in rows}


@router.get("/{mailbox_id}/inbox", response_model=InboxList)
def list_inbox(
    mailbox_id: int,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    mailbox = _mailbox(db, mailbox_id)
    try:
        page = imap_client.list_mailbox(**_imap_args(mailbox), limit=limit, offset=offset)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")
    messages = page["items"]
    verdicts = _verdicts(db, mailbox_id, [m["message_id"] for m in messages if m["message_id"]])
    items = []
    for m in messages:
        e = verdicts.get(m["message_id"])
        items.append(
            {
                **m,
                "agent_email_id": e.id if e else None,
                "agent_status": e.status if e else None,
                "agent_category": e.category if e else None,
                "agent_reason": (e.error if e and e.status == "error" else (e.action_reason or e.category_reason) if e else None),
            }
        )
    return InboxList(items=items, total=page["total"], offset=offset)


@router.get("/{mailbox_id}/inbox/{uid}", response_model=InboxMessage)
def get_inbox_message(mailbox_id: int, uid: int, db: Session = Depends(get_db)):
    mailbox = _mailbox(db, mailbox_id)
    try:
        m = imap_client.fetch_message(**_imap_args(mailbox), uid=uid)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")
    e = _verdicts(db, mailbox_id, [m["message_id"]]).get(m["message_id"])
    agent_detail = None
    if e:
        agent_detail = InboxAgentDetail(
            email_id=e.id,
            status=e.status,
            category=e.category,
            category_reason=e.category_reason,
            action_reason=e.action_reason,
            processed_at=e.processed_at,
            fetched_at=e.fetched_at,
            error=e.error,
            replies=[
                InboxReplyOut.model_validate(r)
                for r in sorted(e.replies, key=lambda r: r.id)
            ],
        )
    return InboxMessage(
        uid=m["imap_uid"],
        message_id=m["message_id"],
        from_address=m["from_address"],
        to_address=m.get("to_address", ""),
        subject=m["subject"],
        received_at=m.get("received_at"),
        seen=m.get("seen", False),
        body_text=m.get("body_text", ""),
        body_html=m.get("body_html", ""),
        agent_email_id=e.id if e else None,
        agent_status=e.status if e else None,
        agent_category=e.category if e else None,
        agent_reason=(e.error if e and e.status == "error" else (e.action_reason or e.category_reason) if e else None),
        agent=agent_detail,
    )


@router.post("/{mailbox_id}/inbox/flags", status_code=204)
def set_inbox_flags(mailbox_id: int, payload: InboxFlagIn, db: Session = Depends(get_db)):
    mailbox = _mailbox(db, mailbox_id)
    try:
        imap_client.set_seen(**_imap_args(mailbox), uids=payload.uids, seen=payload.seen)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")


@router.post("/{mailbox_id}/inbox/delete", status_code=204)
def delete_inbox_messages(mailbox_id: int, payload: InboxDeleteIn, db: Session = Depends(get_db)):
    mailbox = _mailbox(db, mailbox_id)
    try:
        imap_client.delete_messages(**_imap_args(mailbox), uids=payload.uids)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")


@router.post("/{mailbox_id}/inbox/{uid}/reply", status_code=204)
def reply_inbox_message(
    mailbox_id: int, uid: int, payload: InboxReplyIn, db: Session = Depends(get_db)
):
    mailbox = _mailbox(db, mailbox_id)
    if not payload.body.strip():
        raise HTTPException(status_code=422, detail="Reply body is empty")
    try:
        original = imap_client.fetch_message(**_imap_args(mailbox), uid=uid)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")
    subject = original["subject"]
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}"
    # The composer speaks BBCode; send a plain-text body plus an HTML alternative.
    try:
        smtp_client.send_email(
            host=mailbox.smtp_host,
            port=mailbox.smtp_port,
            use_tls=mailbox.smtp_tls,
            username=mailbox.smtp_username,
            password=crypto.decrypt(mailbox.smtp_password_enc),
            from_name=mailbox.name,
            from_addr=mailbox.email_address,
            to_addr=original["from_address"],
            subject=subject,
            body=bbcode.to_plain(payload.body),
            html=bbcode.to_html(payload.body),
            in_reply_to=original["message_id"] or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SMTP error: {exc}")
    # A manual reply settles the message: log it on the agent's row, supersede any
    # pending draft (it must not be sent twice) and mark it read so the next run
    # doesn't re-queue it.
    e = _verdicts(db, mailbox_id, [original["message_id"]] if original["message_id"] else []).get(
        original["message_id"]
    )
    if e:
        for r in e.replies:
            if r.status == "draft":
                r.status = "superseded"
        e.replies.append(
            Reply(body=bbcode.to_plain(payload.body), status="sent", model_used="manual", sent_at=utcnow())
        )
        e.status = "replied"
        db.commit()
    try:
        imap_client.set_seen(**_imap_args(mailbox), uids=[uid], seen=True)
    except Exception:
        pass  # the reply is sent; a failed flag update must not report an error


@router.post("/{mailbox_id}/inbox/{uid}/suggest", response_model=InboxSuggestOut)
def suggest_reply(
    mailbox_id: int, uid: int, payload: InboxSuggestIn, db: Session = Depends(get_db)
):
    mailbox = _mailbox(db, mailbox_id)
    agent = mailbox.agent
    if agent is None:
        raise HTTPException(status_code=422, detail="No agent configured for this mailbox")
    try:
        m = imap_client.fetch_message(**_imap_args(mailbox), uid=uid)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")
    # Transient (not persisted) Email just to carry context into the drafting prompt.
    transient = Email(
        from_address=m["from_address"],
        subject=m["subject"],
        received_at=m.get("received_at"),
        body_text=m.get("body_text", ""),
    )
    try:
        client, default_model = llm.get_llm(db)
    except llm.LLMNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    model = agent.model or default_model
    try:
        body = llm.draft_reply(client, model, agent, agent.documents, transient, payload.instruction)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM error: {exc}")
    return InboxSuggestOut(body=body)


@router.post("/{mailbox_id}/inbox/{uid}/translate", response_model=InboxTranslateOut)
def translate_inbox_message(mailbox_id: int, uid: int, db: Session = Depends(get_db)):
    """Translate the thread as it stands (message + replies + the agent's reasons)
    into French - unless it is already French or English (fields stay null).
    Cached in DB: a thread is only ever translated once per version."""
    mailbox = _mailbox(db, mailbox_id)
    try:
        m = imap_client.fetch_message(**_imap_args(mailbox), uid=uid)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"IMAP error: {exc}")
    e = _verdicts(db, mailbox_id, [m["message_id"]] if m["message_id"] else []).get(m["message_id"])
    replies = [r.body for r in sorted(e.replies, key=lambda r: r.id)] if e else []
    reasons = [(e.category_reason or "") if e else "", (e.action_reason or "") if e else ""]
    texts = [m.get("body_text", "") or "", *replies, *reasons]
    key = hashlib.sha256("\x00".join(texts).encode()).hexdigest()
    cached = db.get(Translation, key)
    if cached:
        return InboxTranslateOut.model_validate_json(cached.payload)
    try:
        client, default_model = llm.get_llm(db)
    except llm.LLMNotConfigured as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    agent = mailbox.agent
    try:
        r = llm.translate_thread(client, (agent.model if agent else None) or default_model, texts)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"LLM error: {exc}")
    out = InboxTranslateOut(language=r["language"])
    if r["texts"]:
        t = r["texts"]
        out.body, out.replies = t[0], t[1 : 1 + len(replies)]
        out.category_reason, out.action_reason = (x or None for x in t[-2:])
    # Cache real translations and genuine FR/EN verdicts; a failed translation of a
    # foreign thread is retried on the next open.
    if r["texts"] or r["language"] in llm.TRANSLATE_SKIP:
        db.merge(Translation(key=key, payload=out.model_dump_json()))
        db.commit()
    return out
