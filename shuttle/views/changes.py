"""Change requests: changes sent by users who are not administrators, waiting for an
administrator to approve or reject them (approvals.py holds them). Administrators see everyone's;
anyone else sees their own, and opening the page clears the answers from their bell."""
from __future__ import annotations

import io
import json

from flask import Blueprint, abort, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from .. import approvals
from ..extensions import db
from ..models import ChangeRequest, ChangeRequestFile, audit, utcnow
from ..security import admin_required

bp = Blueprint("changes", __name__)

SHOW = {"waiting": "Waiting", "decided": "Answered", "all": "All"}
DECIDED = ("approved", "failed", "rejected", "withdrawn")
LIMIT = 200


def _mine():
    query = ChangeRequest.query
    if not current_user.is_admin:
        query = query.filter(ChangeRequest.user_id == current_user.id)
    return query


def _back():
    return redirect(request.referrer or url_for("changes.requests"))


def _decide(req: ChangeRequest, status: str, note: str | None = None, result: list[str] | None = None) -> None:
    req.status = status
    req.decided_at = utcnow()
    req.decided_by_id, req.decided_by_name = current_user.id, current_user.name
    req.decision_note = (note or "")[:500] or None
    req.result = json.dumps(result) if result is not None else None
    # the user who sent it sees the answer under the bell (not for their own withdrawal)
    req.seen_by_requester = status == "withdrawn"


@bp.route("/changes")
@login_required
def requests():
    show = request.args.get("show") or ("waiting" if current_user.is_admin else "all")
    if show not in SHOW:
        show = "waiting"
    counts = dict(_mine().with_entities(ChangeRequest.status, func.count(ChangeRequest.id))
                  .group_by(ChangeRequest.status).all())
    query = _mine()
    if show == "waiting":
        query = query.filter(ChangeRequest.status.in_(("pending", "applying"))).order_by(ChangeRequest.created_at)
    else:
        if show == "decided":
            query = query.filter(ChangeRequest.status.in_(DECIDED))
        query = query.order_by(ChangeRequest.created_at.desc())
    items = query.limit(LIMIT).all()
    # answers this user has not seen yet are marked "New" this once, then cleared from the bell
    new_ids = {r.id for r in ChangeRequest.query.filter_by(user_id=current_user.id, seen_by_requester=False)
               .with_entities(ChangeRequest.id)}
    if new_ids:
        ChangeRequest.query.filter(ChangeRequest.id.in_(new_ids)).update(
            {"seen_by_requester": True}, synchronize_session=False)
        db.session.commit()
    waiting = counts.get("pending", 0) + counts.get("applying", 0)
    decided = sum(counts.get(s, 0) for s in DECIDED)
    return render_template("changes/list.html", items=items, show=show, shows=SHOW, new_ids=new_ids,
                           tab_counts={"waiting": waiting, "decided": decided, "all": waiting + decided},
                           limited=len(items) >= LIMIT)


@bp.route("/changes/<int:request_id>/approve", methods=["POST"])
@admin_required
def approve(request_id: int):
    req = db.session.get(ChangeRequest, request_id) or abort(404)
    # claim it first, so two administrators approving at once cannot apply it twice
    claimed = (ChangeRequest.query.filter_by(id=req.id, status="pending")
               .update({"status": "applying"}, synchronize_session=False))
    db.session.commit()
    if not claimed:
        db.session.refresh(req)
        flash(f"Change request #{req.id} is already {req.status_label.lower()}.", "info")
        return _back()
    try:
        ok, messages = approvals.apply(req)
    except Exception:  # noqa: BLE001 - never leave it stuck as "being applied"
        db.session.rollback()
        ok, messages = False, ["It could not be applied because of an error in the app."]
    req = db.session.get(ChangeRequest, request_id)
    _decide(req, "approved" if ok else "failed", result=messages)
    audit("change_approved" if ok else "change_failed",
          f"#{req.id} from {req.user_name}: {req.headline}"[:500],
          {"request": req.id, "endpoint": req.endpoint, "result": messages[:5]}, commit=False)
    db.session.commit()
    if ok:
        flash(f"Approved and applied: {req.headline}. {req.user_name} sees the answer under the bell.", "success")
    else:
        flash(f"Approved, but it could not be applied: {'; '.join(messages) or 'no reason given'}. "
              f"Nothing was changed. {req.user_name} sees this under the bell.", "error")
    return _back()


@bp.route("/changes/<int:request_id>/reject", methods=["POST"])
@admin_required
def reject(request_id: int):
    req = db.session.get(ChangeRequest, request_id) or abort(404)
    if req.status != "pending":
        flash(f"Change request #{req.id} is already {req.status_label.lower()}.", "info")
        return _back()
    reason = " ".join((request.form.get("reason") or "").split())[:500]
    _decide(req, "rejected", note=reason)
    audit("change_rejected", f"#{req.id} from {req.user_name}: {req.headline}"[:500],
          {"request": req.id, "endpoint": req.endpoint, "reason": reason}, commit=False)
    db.session.commit()
    flash(f"Rejected: {req.headline}. Nothing was changed. {req.user_name} sees the answer under the bell.", "info")
    return _back()


@bp.route("/changes/<int:request_id>/withdraw", methods=["POST"])
@login_required
def withdraw(request_id: int):
    req = db.session.get(ChangeRequest, request_id) or abort(404)
    if req.user_id != current_user.id:
        abort(404)
    if req.status != "pending":
        flash(f"Change request #{req.id} is already {req.status_label.lower()}.", "info")
        return _back()
    _decide(req, "withdrawn")
    audit("change_withdrawn", f"#{req.id}: {req.headline}"[:500], {"request": req.id}, commit=False)
    db.session.commit()
    flash(f"Withdrawn: {req.headline}. It will not be applied.", "info")
    return _back()


@bp.route("/changes/<int:request_id>/files/<int:file_id>")
@login_required
def file(request_id: int, file_id: int):
    """A file uploaded with a request, for the administrator to check before approving."""
    f = db.session.get(ChangeRequestFile, file_id)
    if f is None or f.request_id != request_id:
        abort(404)
    if not current_user.is_admin and f.request.user_id != current_user.id:
        abort(404)
    return send_file(io.BytesIO(f.data), mimetype=f.mimetype or "application/octet-stream",
                     as_attachment=True, download_name=f.filename)
