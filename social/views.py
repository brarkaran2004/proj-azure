from django.contrib.auth.decorators import login_required
from django.http import (
    JsonResponse,
    HttpResponseForbidden,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
)
from django.shortcuts import get_object_or_404, render, redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST, require_GET
from django.contrib import messages
from django.urls import reverse

from authors.models import Author
from entries.models import Entry
from entries.views import stream as entries_stream
from .models import Follow, Comment, Like

from authors.api_views import inbox_view
from django.views.decorators.csrf import csrf_exempt


# All core logics moved to social/services.py rn
from . import services as svc

import json

# Follow

@login_required
def follow_request(request, author_id, target_id):
    """Send a follow request from author_id to target_id (idempotent)."""
    from_author = get_object_or_404(Author, id=author_id)
    to_author = get_object_or_404(Author, id=target_id)

    if from_author == to_author:
        return JsonResponse({"error": "Cannot follow yourself."}, status=400)
    if from_author.user != request.user:
        return HttpResponseForbidden("You can only use your own author account.")

    ok = svc.follow(from_author, to_author)
    return JsonResponse({"message": "Follow request sent." if ok else "Follow request failed."}, status=200 if ok else 400)

@login_required
def unfollow(request, author_id, target_id):
    """Unfollow from author_id to target_id (idempotent)."""
    from_author = get_object_or_404(Author, id=author_id)
    to_author = get_object_or_404(Author, id=target_id)

    if from_author == to_author:
        return JsonResponse({"error": "Cannot unfollow yourself."}, status=400)
    if from_author.user != request.user:
        return HttpResponseForbidden("You can only use your own author account.")

    ok = svc.unfollow(from_author, to_author)
    return JsonResponse({"message": "Unfollowed" if ok else "Unfollow failed."}, status=204 if ok else 400)


@login_required
def follow_requests_list(request, author_id):
    """Incoming follow requests for an author."""
    author = get_object_or_404(Author, id=author_id)
    if author.user != request.user:
        return HttpResponseForbidden("You can only view your own follow requests.")

    requests = Follow.objects.filter(to_author=author, status="pending")
    return render(request, "social/follow_requests.html", {"requests": requests, "author": author})

@login_required
def approve_follow(request, author_id, request_id):
    author = get_object_or_404(Author, id=author_id)
    if author.user != request.user:
        return HttpResponseForbidden("You can only approve your own follow requests.")

    f = get_object_or_404(Follow, id=request_id, to_author=author, status="pending")
    f.status = "approved"
    f.save(update_fields=["status"])
    return JsonResponse({"message": "Follow request approved."}, status=200)

@login_required
def deny_follow(request, author_id, request_id):
    author = get_object_or_404(Author, id=author_id)
    if author.user != request.user:
        return HttpResponseForbidden("You can only deny your own follow requests.")

    f = get_object_or_404(Follow, id=request_id, to_author=author, status="pending")
    f.status = "denied"
    f.save(update_fields=["status"])
    return JsonResponse({"message": "Follow request denied."})

@require_POST
@login_required
def follow_toggle(request, target_id):
    me = svc.get_author_for_user(request.user)
    to_author = get_object_or_404(Author, id=target_id)

    if me == to_author:
        return HttpResponseForbidden("Cannot follow yourself.")

    following_now = svc.follow_toggle(me, to_author)
    followers_count = svc.follower_count(to_author, approved_only=True)

    # AJAX → JSON
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "following": following_now, "followers_count": followers_count})

    # Non‑AJAX: PRG redirect back safely, else to profile
    next_url = request.POST.get("next") or request.GET.get("next") or request.META.get("HTTP_REFERER")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("authors:author_profile", author_id=to_author.id)


# Comments API (split: list vs create)
def _entry_block_response(request, author_serial=None, entry_serial=None, message=None, status_code=410):
    payload = {"error": True}
    if message:
        payload["message"] = message
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse(payload, status=status_code)
    if message:
        messages.error(request, message)
    if author_serial and entry_serial:
        return _safe_back_to_entry(request, author_serial, entry_serial)
    next_url = request.POST.get("next") or request.GET.get("next") or request.META.get("HTTP_REFERER")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("home")

@require_GET
@login_required
def list_entry_comments(request, author_serial, entry_serial):
    entry = svc.get_entry(author_serial, entry_serial)
    _, entry_aliases = svc.entry_fqid_aliases(entry, request)

    if not svc.can_view_entry(request.user, entry):
        return HttpResponseForbidden("Not allowed to view comments for this entry.")

    comments = Comment.objects.filter(entry__in=entry_aliases).order_by("published")
    return JsonResponse({
        "comments": [
            {
                "id": c.id,
                "author": c.author_fqid,
                "comment": c.comment,
                "content_type": c.content_type,
                "published": c.published,
                "entry": c.entry,
            }
            for c in comments
        ]
    })

@require_POST
@login_required
def create_entry_comment(request, author_serial, entry_serial):
    entry = svc.get_entry(author_serial, entry_serial)
    entry_fqid, _ = svc.entry_fqid_aliases(entry, request)

    if entry.is_deleted or entry.visibility == "DELETED":
        return _entry_block_response(
            request,
            author_serial,
            entry_serial,
            "This entry has been deleted; you cannot comment on it.",
        )

    if not svc.can_comment_on(request.user, entry):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return HttpResponseForbidden("Not allowed to comment on this entry.")
        messages.error(request, "You can't comment on this entry.")
        return _safe_back_to_entry(request, author_serial, entry_serial)

    text = request.POST.get("comment")
    if not text and request.body:
        try:
            data = json.loads(request.body.decode("utf-8"))
            text = data.get("comment")
        except Exception:
            text = None
    text = (text or "").strip()
    if not text:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return HttpResponseBadRequest("Comment cannot be empty.")
        messages.error(request, "Comment cannot be empty.")
        return _safe_back_to_entry(request, author_serial, entry_serial)

    me_author = svc.get_author_for_user(request.user)
    svc.add_comment(request=request, me_author=me_author, entry_fqid=entry_fqid, text=text)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "message": "Comment posted."}, status=201)

    messages.success(request, "Comment posted.")
    return _safe_back_to_entry(request, author_serial, entry_serial)


def list_entry_fqid_comments(request, entry_fqid):
    comments = Comment.objects.filter(entry=entry_fqid).order_by("published")
    return JsonResponse({
        "comments": [
            {
                "id": c.id,
                "author": c.author_fqid,
                "comment": c.comment,
                "published": c.published,
                "entry": c.entry,
            }
            for c in comments
        ]
    })

# Likes API (split: list vs create)

@require_GET
@login_required
def list_entry_likes(request, author_serial, entry_serial):
    entry = svc.get_entry(author_serial, entry_serial)
    _, entry_aliases = svc.entry_fqid_aliases(entry, request)

    likes = Like.objects.filter(object__in=entry_aliases).order_by("published")
    return JsonResponse({
        "likes": [
            {
                "id": l.id,
                "author": l.author_fqid,
                "published": l.published,
                "object": l.object,
            }
            for l in likes
        ]
    })


@require_POST
@login_required
def create_entry_like(request, author_serial, entry_serial):
    entry = svc.get_entry(author_serial, entry_serial)
    entry_fqid, _ = svc.entry_fqid_aliases(entry, request)

    if entry.is_deleted or entry.visibility == "DELETED":
        return _entry_block_response(
            request,
            author_serial,
            entry_serial,
            "This entry has been deleted; you cannot like it.",
        )

    if not svc.can_like_entry(request.user, entry):
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return HttpResponseForbidden("Not allowed to comment on this entry.")
        messages.error(request, "You can't like this entry.")
        return _safe_back_to_entry(request, author_serial, entry_serial)

    me_author = svc.get_author_for_user(request.user)
    created = svc.add_like(request=request, me_author=me_author, object_fqid=entry_fqid)


    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "created": created}, status=201 if created else 200)

    messages.success(request, "Liked." if created else "You already liked this.")
    return _safe_back_to_entry(request, author_serial, entry_serial)


def list_entry_fqid_likes(request, entry_fqid):
    likes = Like.objects.filter(object=entry_fqid).order_by("published")
    return JsonResponse({
        "likes": [
            {
                "id": l.id,
                "author": l.author_fqid,
                "published": l.published,
                "object": l.object,
            }
            for l in likes
        ]
    })


def list_comment_likes(request, comment_fqid):
    base = str(comment_fqid).rstrip("/")
    aliases = [base, f"{base}/"]
    likes = Like.objects.filter(object__in=aliases).order_by("published")
    return JsonResponse({
        "likes": [
            {
                "id": l.id,
                "author": l.author_fqid,
                "published": l.published,
                "object": l.object,
            }
            for l in likes
        ]
    })


@require_POST
@login_required
def create_comment_like(request, comment_fqid):
    comment = get_object_or_404(Comment, id=comment_fqid)

    entry_lookup = [str(comment.entry)]
    base_entry = str(comment.entry).rstrip("/")
    if base_entry and base_entry not in entry_lookup:
        entry_lookup.append(base_entry)
    if base_entry and f"{base_entry}/" not in entry_lookup:
        entry_lookup.append(f"{base_entry}/")
    entry = Entry.objects.filter(fqid__in=entry_lookup).first()
    if entry and (entry.is_deleted or entry.visibility == "DELETED"):
        return _entry_block_response(
            request,
            message="This comment belongs to a deleted entry; you cannot like it.",
        )

    me_author = svc.get_author_for_user(request.user)

    created = svc.add_like(request=request, me_author=me_author, object_fqid=comment_fqid)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"ok": True, "created": created}, status=201 if created else 200)

    messages.success(request, "Liked." if created else "You already liked this.")
    next_url = request.POST.get("next") or request.GET.get("next") or request.META.get("HTTP_REFERER")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("home")

# Inbox stub (federation)

@csrf_exempt
def author_inbox(request, author_serial):
    return inbox_view(request, author_id=author_serial)


def _safe_back_to_entry(request, author_serial, entry_serial):
    """
    Prefer ?next=, then Referer, else canonical entry detail.
    """
    next_url = request.POST.get("next") or request.GET.get("next") or request.META.get("HTTP_REFERER")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)

    # fallback to your entry detail route (adjust name/kwargs if different)
    return redirect(
        "entries:detail",
        author_id=str(author_serial),
        entry_id=str(entry_serial),
    )

def home(request):
    return entries_stream(request)
