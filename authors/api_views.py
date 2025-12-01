import uuid
from urllib.parse import urlparse

import requests
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from django.conf import settings
from django.db.models import Q
import json
import base64
from django.core.files.base import ContentFile

from requests.auth import HTTPBasicAuth
from rest_framework.decorators import api_view, permission_classes, authentication_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework import status
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes, OpenApiExample, OpenApiResponse
from authors.models import RemoteNode, Author
from authors.normalize import normalize_inbound_post, normalize_inbound_author, canonical_url
from entries.models import Entry
from social.models import Comment, Like, Follow
from authors.utils import build_author_payload, get_author_api_root, get_frontend_root
from .serializers import (
    RemoteAuthorSerializer,
    RemoteCommentCollectionSerializer,
    RemoteLikeCollectionSerializer,
    RemotePostCollectionSerializer,
    RemotePostSerializer,
    RemoteAuthorCollectionSerializer,
)

import mimetypes
from django.core.files.storage import default_storage
def _absolute_url(request, url_value):
    if not url_value:
        return url_value
    url_str = str(url_value)
    if url_str.startswith("http://") or url_str.startswith("https://"):
        return url_str
    try:
        return request.build_absolute_uri(url_str)
    except Exception:
        return url_str


def authenticate_remote_node(request):
    auth_header = request.META.get('HTTP_AUTHORIZATION','')
    print(f"DEBUG AUTH: {auth_header}")
    if not auth_header.startswith('Basic '):
        return False
    try:
        encoded = auth_header.split(' ')[1]
        decoded = base64.b64decode(encoded).decode('utf-8')
        username, password = decoded.split(':',1)
        print(f"DEBUG AUTH: Username: {username}")
        exists = RemoteNode.objects.filter(
            username=username,
            password=password,
            is_active=True
        ).exists()
        print(f"DEBUG AUTH: RemoteNode exists: {exists}")
        return exists
    except Exception as e:
        print(f"DEBUG AUTH: Error: {e}")
        return False


# Return author as Json
@extend_schema(
    summary="Retrieve author profile, need HTTPBasicAuth",
    tags=["Authors"],
    parameters=[OpenApiParameter("author_id", OpenApiTypes.STR, OpenApiParameter.PATH)],
    responses={200: RemoteAuthorSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_api_detail(request, author_id):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    # Public GET: no basic-auth required for retrieving an author profile.
    author = get_object_or_404(Author, id=author_id)
    author_data = {
        "type": "author",
        "id": author.url,
        "displayName": author.display_name,
        "host": author.host,
        "url": author.url,
        "github": author.github or "",
        "profileImage": _absolute_url(request, author.profile_image) or "",
        "bio": author.bio or "",
    }
    return Response(author_data)


# Return list of all authors on our node
@extend_schema(
    summary="List all authors on this node",
    tags=["Authors"],
    responses={200: RemoteAuthorCollectionSerializer, 401: OpenApiResponse(description="Unauthorized")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def authors_list_api(request):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    # Public GET: list local authors on this node (no basic-auth required).
    authors = Author.objects.filter(user__isnull=False).order_by('display_name')

    items = []
    for author in authors:
        items.append({
            "type": "author",
            "id": author.url,
            "displayName": author.display_name,
            "host": author.host,
            "url": author.url,
            "github": author.github or "",
            "profileImage": _absolute_url(request, author.profile_image) or "",
            "bio": author.bio or "",
        })

    return Response({"type": "authors", "authors": items})



def save_base64_image_to_entry(entry, content, content_type):
    if not content_type or "base64" not in content_type:
        return None

    try:
        mime = content_type.split(";")[0]      
        ext = mime.split("/")[-1]              

        image_data = base64.b64decode(content)
        filename = f"{uuid.uuid4()}.{ext}"

        
        entry.image.save(filename, ContentFile(image_data), save=False)

        return entry.image.url
    except Exception as e:
        return None


# Posts handling from remote
@extend_schema(
    summary="Post activity to inbox",
    tags=["Inbox"],
    parameters=[OpenApiParameter("author_id", OpenApiTypes.STR, OpenApiParameter.PATH)],
    request=OpenApiTypes.OBJECT,
    examples=[
        OpenApiExample(
            "Create post",
            description="Entry or post activity sent to an author's inbox.",
            value={"type": "post", "id": "https://remote/api/authors/1/posts/10", "author": {"id": "https://remote/api/authors/1"}, "title": "Hello"},
        ),
        OpenApiExample(
            "Follow",
            description="Follow activity payload.",
            value={"type": "follow", "actor": {"id": "https://remote/api/authors/2"}, "object": {"id": "https://local/api/authors/1"}},
        ),
    ],
    responses={202: OpenApiResponse(description="Accepted"), 400: OpenApiResponse(description="Invalid payload"), 401: OpenApiResponse(description="Unauthorized")},
)
@api_view(["POST"])
@permission_classes([AllowAny])
@authentication_classes([])
def inbox_view(request, author_id):
    print(f"DEBUG INBOX: ANY request received for author {author_id}")
    print(f"DEBUG INBOX: Method: {request.method}")
    print(f"DEBUG INBOX: Headers: {dict(request.headers)}")
    print(f"DEBUG INBOX: Body: {request.body}")
    try:
        print("DEBUG INBOX PARSED JSON:", json.loads(request.body.decode("utf-8")))
    except Exception as e:
        print("DEBUG INBOX JSON PARSE ERROR:", e)
    print(f"About to authenticate")
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    print(f"authenticate worked")
    
    target_author = get_object_or_404(Author, id=author_id)
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except json.JSONDecodeError:
        return Response({"error": "Invalid JSON"}, status=status.HTTP_400_BAD_REQUEST)
    object_type = (payload.get("type") or "").lower()
    handlers = {
        "entry": _handle_inbox_entry,
        "post": _handle_inbox_entry, 
        "comment": _handle_inbox_comment,
        "like": _handle_inbox_like,
        "delete": _handle_inbox_delete,
        "follow": _handle_inbox_follow,
        "followrequest": _handle_inbox_follow,
        "unlike": _handle_inbox_unlike,
        "unfollow": _handle_inbox_unfollow,
    }
    handler = handlers.get(object_type)
    if not handler:
        return Response({"error": f"Unsupported type {payload.get('type')}"}, status=status.HTTP_400_BAD_REQUEST)
    try:
        handler(target_author, payload)
    except Exception as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({"message": "Accepted"}, status=status.HTTP_202_ACCEPTED)


def _handle_inbox_unlike(target_author, data):
    author_data = data.get("author")
    if not author_data:
        raise ValueError("Unlike missing 'author' field")

    normalized_author = normalize_inbound_author(author_data)
    remote_author = _get_or_create_remote_author(normalized_author)

    # 2. Get the object URL (what they liked before)
    object_url = data.get("object")
    if not object_url:
        raise ValueError("Unlike missing 'object' field")

    Like.objects.filter(
        author=remote_author,
        object=object_url
    ).delete()


def _handle_inbox_unfollow(target_author, data):
    actor_data = data.get("actor")
    if not actor_data:
        raise ValueError("Unfollow missing 'actor' field")

    remote_actor = _get_or_create_remote_author(normalize_inbound_author(actor_data))

    Follow.objects.filter(
        from_author=remote_actor,
        to_author=target_author
    ).delete()

def _extract_image_url(data):
    if data.get("image_url"):
        return data["image_url"]
    image_value = data.get("image")
    if isinstance(image_value, dict):
        return image_value.get("url")
    if isinstance(image_value, str):
        return image_value
    return None


def store_entry_payload(data):
    entry_id = data["id"]
    author_data = data["author"] or data["author_data"]
    normalized_author = normalize_inbound_author(author_data)
    remote_author = _get_or_create_remote_author(normalized_author)
    visibility = data.get("visibility", "PUBLIC")
    is_deleted = (
        str(visibility).upper() == "DELETED"
        or bool(data.get("deleted"))
        or bool(data.get("isDeleted"))
        or str(data.get("status", "")).lower() == "deleted"
    )
    title = data.get("title") or data.get("summary") or "Untitled Entry"
    raw_content = data.get("content", "")
    if "base64" in data.get("contentType", ""):
        raw_content = ""
        title = data.get("title") or data.get("summary") or "Untitled Entry"
    defaults = {
        "author": remote_author,
        "title": title,
        "summary": data.get("summary", title),
        "description": data.get("description", ""),
        "content": raw_content,
        "content_type": data.get("contentType", "text/plain"),
        "visibility": visibility,
        "is_deleted": is_deleted,
        "source": data.get("source", entry_id),
        "origin": data.get("origin", entry_id),
    }
    image_url = _extract_image_url(data)
    if not image_url and "base64" in data.get("contentType", ""):
        temp_entry = Entry()
        decoded_url = save_base64_image_to_entry(temp_entry, data.get("content"), data.get("contentType"))
        if decoded_url:
            image_url = decoded_url
    if image_url:
        defaults["remote_image_url"] = image_url
    entry, created = Entry.objects.get_or_create(fqid=entry_id, defaults=defaults)
    
    if not created:
        for key, value in defaults.items():
            if key == "is_deleted":
                value = entry.is_deleted or value
            setattr(entry, key, value)
    if image_url is not None:
        entry.remote_image_url = image_url or ""
    published_str = data.get("published")
    updated_str = data.get("updated")
    published_dt = parse_datetime(published_str) if published_str else None
    updated_dt = parse_datetime(updated_str) if updated_str else None
    entry.save()
    published_value = published_dt or entry.published_at
    updated_value = updated_dt or published_value or timezone.now()
    Entry.objects.filter(pk=entry.pk).update(published_at=published_value, updated_at=updated_value)
    return entry


def _entry_aliases(entry, request):
    aliases = []
    canonical = entry.fqid
    if canonical:
        aliases.append(canonical)
    local_url = request.build_absolute_uri(entry.get_absolute_url())
    if local_url and local_url not in aliases:
        aliases.append(local_url)
    return aliases


@extend_schema(
    exclude=True,
    summary="List comments for a post",
    tags=["Comments"],
    parameters=[
        OpenApiParameter("author_id", OpenApiTypes.STR, OpenApiParameter.PATH),
        OpenApiParameter("post_id", OpenApiTypes.STR, OpenApiParameter.PATH),
    ],
    responses={200: RemoteCommentCollectionSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_post_comments(request, author_id, post_id):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    entry = get_object_or_404(Entry, id=post_id, author_id=author_id)
    aliases = _entry_aliases(entry, request)
    comments = Comment.objects.filter(entry__in=aliases).order_by("published")
    items = []
    for comment in comments:
        items.append({
            "type": "comment",
            "id": comment.id,
            "comment": comment.comment,
            "contentType": comment.content_type,
            "published": comment.published.isoformat(),
            "object": comment.entry,
            "entry": comment.entry,
            "author": build_author_payload(comment.author),
        })
    return Response({"type": "comments", "items": items, "comments": items, "count": len(items)})


@extend_schema(
    summary="List comments for an entry (remote)",
    tags=["Comments"],
    parameters=[
        OpenApiParameter("author_serial", OpenApiTypes.STR, OpenApiParameter.PATH, description="Author UUID"),
        OpenApiParameter("entry_serial", OpenApiTypes.STR, OpenApiParameter.PATH, description="Entry UUID"),
    ],
    responses={200: RemoteCommentCollectionSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_entry_comments(request, author_serial, entry_serial):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    author = get_object_or_404(Author, id=author_serial)
    entry = get_object_or_404(Entry, id=entry_serial, author=author)
    
    if entry.is_deleted or entry.visibility == "DELETED":
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    
    if entry.visibility != "PUBLIC":
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    
    aliases = _entry_aliases(entry, request)
    comments = Comment.objects.filter(entry__in=aliases).order_by("published")
    items = []
    for comment in comments:
        author_payload = build_author_payload(comment.author)
        # Ensure entry uses the canonical FQID or local URL
        entry_id = entry.fqid or request.build_absolute_uri(entry.get_absolute_url())
        items.append({
            "type": "comment",
            "author": {
                "type": author_payload.get("type", "author"),
                "id": author_payload.get("id", ""),
                "web": author_payload.get("web", ""),
                "host": author_payload.get("host", ""),
                "displayName": author_payload.get("displayName", ""),
                "github": author_payload.get("github", ""),
                "profileImage": author_payload.get("profileImage", ""),
            },
            "comment": comment.comment,
            "contentType": comment.content_type,
            "published": comment.published.isoformat() if comment.published else "",
            "id": comment.id,
            "entry": entry_id,
        })
    return Response({"type": "comments", "items": items, "comments": items, "count": len(items)})


@extend_schema(
    summary="List likes for a post",
    tags=["Likes"],
    parameters=[
        OpenApiParameter("author_id", OpenApiTypes.STR, OpenApiParameter.PATH),
        OpenApiParameter("post_id", OpenApiTypes.STR, OpenApiParameter.PATH),
    ],
    responses={200: RemoteLikeCollectionSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_post_likes(request, author_id, post_id):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    entry = get_object_or_404(Entry, id=post_id, author_id=author_id)
    aliases = _entry_aliases(entry, request)
    likes = Like.objects.filter(object__in=aliases).order_by("published")
    items = []
    for like in likes:
        items.append({
            "type": "like",
            "id": like.id,
            "object": like.object,
            "published": like.published.isoformat(),
            "author": build_author_payload(like.author),
        })
    return Response({"type": "likes", "items": items, "count": len(items)})


def _handle_inbox_entry(target_author, data):
    normalized = normalize_inbound_post(data)
    store_entry_payload(normalized)

def _is_valid_uuid(val):
    try:
        uuid.UUID(str(val))
        return True
    except (ValueError, TypeError):
        return False

def _generate_variants(raw):
    if not raw:
        return set()
    s = str(raw).strip()
    vals = {s}
    # Handle trailing slashes
    no_trailing = s.rstrip("/")
    vals.add(no_trailing)
    vals.add(no_trailing + "/")
    # Handle path variations
    if "/posts/" in s:
        vals.add(s.replace("/posts/", "/entries/"))
    if "/entries/" in s:
        vals.add(s.replace("/entries/", "/posts/"))
    if "/api/" in s:
        vals.add(s.replace("/api/", "/"))
    if "/authors/" in s and "/api/authors/" not in s:
        vals.add(s.replace("/authors/", "/api/authors/"))
    if "/api/authors/" in s:
        vals.add(s.replace("/api/authors/", "/authors/"))
    try:
        parsed = urlparse(s)
        path = parsed.path.rstrip("/")
        if path:
            last_segment = path.split("/")[-1]
            if last_segment:
                vals.add(last_segment)
    except Exception:
        pass
    return {v for v in vals if v and isinstance(v, str)}

def _handle_inbox_comment(target_author, data):
    print(f"DEBUG INBOX_COMMENT: Received comment for author: {target_author.id}")
    print(f"DEBUG INBOX_COMMENT: Comment data: {data}")
    
    author_data = data["author"]
    normalized_author = normalize_inbound_author(author_data)
    print(f"DEBUG INBOX_COMMENT: Normalized author: {normalized_author}")
    
    remote_author = _get_or_create_remote_author(normalized_author)
    print(f"DEBUG INBOX_COMMENT: Remote author: {remote_author.id}")

    entry_fqid = data.get("entry") or data.get("object")
    print(f"DEBUG INBOX_COMMENT: Entry FQID: {entry_fqid}")

    candidate_ids = _generate_variants(entry_fqid)
    uuid_candidates = [cid for cid in candidate_ids if _is_valid_uuid(cid)]

    q_filter = Q(fqid__in=candidate_ids) | Q(source__in=candidate_ids) | Q(origin__in=candidate_ids)
    if uuid_candidates:
        q_filter |= Q(id__in=uuid_candidates)

    if Entry.objects.filter(q_filter & (Q(is_deleted=True) | Q(visibility="DELETED"))).exists():
        print(f"DEBUG INBOX_COMMENT: Blocked comment on deleted entry: {entry_fqid}")
        raise ValueError(f"Cannot comment on deleted entry: {entry_fqid}")

    published_dt = parse_datetime(data.get("published")) if data.get("published") else timezone.now()
    print(f"DEBUG INBOX_COMMENT: Published date: {published_dt}")

    comment_id = data["id"]
    print(f"DEBUG INBOX_COMMENT: Comment ID: {comment_id}")

    comment, created = Comment.objects.update_or_create(
        id=comment_id,
        defaults={
            "author": remote_author,
            "author_fqid": normalized_author["id"],
            "comment": data.get("comment", ""),
            "content_type": data.get("contentType", "text/plain"),
            "published": published_dt,
            "entry": entry_fqid,
        },
    )
    print(f"DEBUG INBOX_COMMENT: Comment {'created' if created else 'updated'}: {comment.id}")



def _handle_inbox_like(target_author, data):
    print(f"DEBUG INBOX_LIKE: Received like for author: {target_author.id}")
    print(f"DEBUG INBOX_LIKE: Like data: {data}")
    
    author_data = data.get("author") or data.get("actor")
    if not author_data:
        print("DEBUG INBOX_LIKE: Missing author/actor field")
        raise ValueError("Like missing 'actor' or 'author'")
    
    normalized_author = normalize_inbound_author(author_data)
    print(f"DEBUG INBOX_LIKE: Normalized author: {normalized_author}")
    
    remote_author = _get_or_create_remote_author(normalized_author)
    print(f"DEBUG INBOX_LIKE: Remote author: {remote_author.id}")

    object_fqid = data.get("object") or data.get("object_fqid")
    print(f"DEBUG INBOX_LIKE: Object FQID: {object_fqid}")

    # Check if it's an entry or comment
    entry_obj = Entry.objects.filter(fqid=object_fqid).first()
    comment_obj = Comment.objects.filter(id=object_fqid).first()
    print(f"DEBUG INBOX_LIKE: Found entry: {entry_obj}, Found comment: {comment_obj}")

    published_dt = parse_datetime(data.get("published")) if data.get("published") else timezone.now()
    print(f"DEBUG INBOX_LIKE: Published date: {published_dt}")

    like_id = data.get("id") or data.get("url") or object_fqid
    print(f"DEBUG INBOX_LIKE: Like ID: {like_id}")

    # Delete existing likes
    deleted_count = Like.objects.filter(author=remote_author, object=object_fqid).exclude(id=like_id).delete()
    print(f"DEBUG INBOX_LIKE: Deleted {deleted_count} existing likes")

    like, created = Like.objects.update_or_create(
        id=like_id,
        defaults={
            "author": remote_author,
            "author_fqid": normalized_author["id"],
            "published": published_dt,
            "object": object_fqid, 
        },
    )
    print(f"DEBUG INBOX_LIKE: Like {'created' if created else 'updated'}: {like.id}")

    try:
        from social import services as social_services
        social_services._fan_out_like_to_followers(like)
        print("DEBUG INBOX_LIKE: Fan out completed")
    except Exception as e:
        print(f"DEBUG INBOX_LIKE: Fan out error: {e}")


def _handle_inbox_delete(target_author, data):
    target_obj = data.get("object") or data.get("id")
    if isinstance(target_obj, dict):
        target_id = target_obj.get("id") or target_obj.get("url")
    else:
        target_id = target_obj
    if not target_id:
        raise ValueError("Delete payload missing 'object' or 'id'")
    candidate_ids = _generate_variants(target_id)
    def _variants(raw):
        if not raw:
            return set()
        s = str(raw).strip()
        vals = {s}
        vals.add(s.rstrip("/"))
        vals.add(s.rstrip("/") + "/")
        if "/posts/" in s:
            vals.add(s.replace("/posts/", "/entries/"))
        if "/entries/" in s:
            vals.add(s.replace("/entries/", "/posts/"))
        if "/api/" in s:
            vals.add(s.replace("/api/", "/"))
        if "/authors/" in s and "/api/authors/" not in s:
            vals.add(s.replace("/authors/", "/api/authors/"))
        if "/api/authors/" in s:
            vals.add(s.replace("/api/authors/", "/authors/"))
        try:
            last_segment = urlparse(s).path.rstrip("/").split("/")[-1]
            if last_segment:
                vals.add(last_segment)
        except Exception:
            pass
        return {v for v in vals if v}

    candidate_ids = _variants(target_id)
    entry = (
        Entry.objects.filter(
            Q(fqid__in=candidate_ids)
            | Q(source__in=candidate_ids)
            | Q(origin__in=candidate_ids)
            | Q(fqid__endswith=target_id)
            | Q(source__endswith=target_id)
            | Q(origin__endswith=target_id)
            | Q(fqid__icontains=str(target_id))
            | Q(source__icontains=str(target_id))
            | Q(origin__icontains=str(target_id))
        )
        .order_by("-updated_at")
        .first()
    )
    if not entry:
        try:
            last_segment = urlparse(str(target_id)).path.rstrip("/").split("/")[-1]
            entry = Entry.objects.filter(id=last_segment).first()
            if not entry and last_segment:
                updated = Entry.objects.filter(
                    Q(fqid__icontains=last_segment)
                    | Q(source__icontains=last_segment)
                    | Q(origin__icontains=last_segment)
                )
                if updated.exists():
                    updated.update(visibility="DELETED", is_deleted=True)
                    return
        except Exception:
            entry = None
    if not entry:
        # Fallback: match by author URL from the target_id and delete all entries for that author from that host.
        try:
            parsed = urlparse(str(target_id))
            path_parts = parsed.path.rstrip("/").split("/")
            if "authors" in path_parts:
                idx = path_parts.index("authors")
                if len(path_parts) > idx + 1:
                    author_serial = path_parts[idx + 1]
                    author_url = f"{parsed.scheme}://{parsed.netloc}/authors/{author_serial}"
                    Entry.objects.filter(author__url=author_url, is_deleted=False).update(
                        visibility="DELETED", is_deleted=True
                    )
                    return
        except Exception:
            return
    entry.visibility = "DELETED"
    entry.is_deleted = True
    entry.save(update_fields=["visibility", "is_deleted", "updated_at"])



def _handle_inbox_follow(target_author, data):
    print(f"DEBUG INBOX_FOLLOW: Received follow request for author: {target_author.id}")
    print(f"DEBUG INBOX_FOLLOW: Actor data: {data['actor']}")
    normalized_actor = normalize_inbound_author(data["actor"])
    print(f"DEBUG INBOX_FOLLOW: Normalized actor: {normalized_actor}")
    actor = _get_or_create_remote_author(normalized_actor)
    print(f"DEBUG INBOX_FOLLOW: Actor object: {actor}, ID: {getattr(actor, 'id', 'None')}")
    Follow.objects.update_or_create(
        from_author=actor,
        to_author=target_author,
        defaults={"status": "pending"},
    )




def _get_or_create_remote_author(author_data):
    author_data = normalize_inbound_author(author_data)
    print(f"DEBUG GET_REMOTE_AUTHOR: Input: {author_data}")
    if not author_data or not author_data.get("id"):
        return None

    canonical = canonical_url(author_data["id"])
    author_uuid = canonical.rstrip("/").split("/")[-1]


    defaults = {
        "display_name": author_data["displayName"],
        "host": author_data["host"],
        "url": canonical,
        "github": author_data["github"],
        "profile_image": author_data["profileImage"],
        "bio": author_data["bio"],
    }
    print(f"default is fine")

    actor_id = (author_data.get("id") or "").lower()


    
    if "crimson" in actor_id:
        author, _ = Author.objects.update_or_create(
            url=canonical,
            defaults=defaults,
        )
        return author
    try:
        author, _ = Author.objects.update_or_create(
            id=author_uuid,
            defaults=defaults,
        )
    except:
        author, _ = Author.objects.update_or_create(
        url=canonical,
        defaults=defaults,
    )

    return author




def sync_author_entries(author):
    host = author.host
    if not host:
        return

    # We only sync remote authors (user is None)
    if author.user is not None:
        return

    remote_node = RemoteNode.objects.filter(url__contains=host).first()
    if not remote_node:
        # Fallback: try matching just the domain
        try:
            domain = urlparse(host).netloc
            remote_node = RemoteNode.objects.filter(url__contains=domain).first()
        except:
            pass

    if not remote_node:
        return

    base_url = f"{host.rstrip('/')}/authors/{author.id}/entries/"
    print(f"Syncing entries for author {author.id}")

    try:
        # Authenticated
        response = requests.get(
            base_url,
            auth=HTTPBasicAuth(remote_node.username, remote_node.password),
            headers={'Accept': 'application/json'},
            timeout=5
        )

        # Anonymous Retry
        if response.status_code == 403:
            response = requests.get(
                base_url,
                headers={'Accept': 'application/json'},
                timeout=5
            )

        if response.status_code == 200:
            print("DEBUG RAW JSON:", response.text)
            data = response.json()

            items = data.get("src", []) or data.get("items", []) or data.get("entries", [])

            for item in items:
                # Get ID
                entry_fqid = item.get("id")
                if not entry_fqid:
                    continue

                # Parse Date
                published_dt = timezone.now()
                if item.get("published"):
                    try:
                        published_dt = parse_datetime(item.get("published"))
                    except:
                        pass

                # Use EXACT SAME logic as store_entry_payload
                visibility = item.get("visibility", "PUBLIC")
                is_deleted = (
                    str(visibility).upper() == "DELETED"
                    or bool(item.get("deleted"))
                    or bool(item.get("isDeleted"))
                    or str(item.get("status", "")).lower() == "deleted"
                )
                title = item.get("title") or item.get("summary") or "Untitled Entry"
                raw_content = item.get("content", "")
                if "base64" in item.get("contentType", ""):
                    raw_content = ""
                    title = item.get("title") or item.get("summary") or "Untitled Entry"
                
                # Build defaults - EXACT SAME as store_entry_payload
                defaults = {
                    "author": author,
                    "title": title,
                    "summary": item.get("summary", title),
                    "description": item.get("description", ""),
                    "content": raw_content,
                    "content_type": item.get("contentType", "text/plain"),
                    "visibility": visibility,
                    "is_deleted": is_deleted,  # Same logic!
                    "source": item.get("source", entry_fqid),
                    "origin": item.get("origin", entry_fqid),
                }
                
                # Handle image if present (matching store_entry_payload logic)
                image_url = None
                if "image" in item and isinstance(item["image"], dict):
                    image_url = item["image"].get("url")
                elif "image" in item and isinstance(item["image"], str):
                    image_url = item["image"]
                
                if image_url:
                    defaults["remote_image_url"] = image_url
                
                # Use get_or_create with fqid - same as store_entry_payload
                try:
                    entry, created = Entry.objects.get_or_create(
                        fqid=entry_fqid,
                        defaults=defaults
                    )
                    
                    # If entry already exists, update it - SIMPLER VERSION
                    if not created:
                        for key, value in defaults.items():
                            # For is_deleted, use OR logic (once deleted, stay deleted)
                            if key == "is_deleted":
                                entry.is_deleted = entry.is_deleted or value
                            else:
                                setattr(entry, key, value)
                        
                        # Handle updated_at like store_entry_payload does
                        updated_str = item.get("updated")
                        updated_dt = parse_datetime(updated_str) if updated_str else None
                        
                        entry.save()
                        
                        # Update published_at and updated_at separately like store_entry_payload
                        published_value = published_dt or entry.published_at
                        updated_value = updated_dt or published_value or timezone.now()
                        Entry.objects.filter(pk=entry.pk).update(
                            published_at=published_value, 
                            updated_at=updated_value
                        )
                        
                        print(f"Updated entry: {entry_fqid}")
                    else:
                        # For new entries, set published_at
                        entry.published_at = published_dt
                        entry.save()
                        print(f"Created entry: {entry_fqid}")
                        
                except Exception as e:
                    print(f"Error processing entry {entry_fqid}: {e}")
                    
    except Exception as e:
        print(f"Sync error for {author.display_name}: {e}")

@extend_schema(
    summary="List posts for an author",
    tags=["Posts"],
    parameters=[OpenApiParameter("author_id", OpenApiTypes.STR, OpenApiParameter.PATH)],
    responses={200: RemotePostCollectionSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_posts_api(request, author_id):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    author = get_object_or_404(Author, id=author_id)


    posts = Entry.objects.filter(author=author, is_deleted=False, visibility="PUBLIC").order_by('-published_at')
    items = []
    for entry in posts:
        image_href = entry.image_href
        image_payload = None
        if image_href:
            image_url = _absolute_url(request, image_href)
            if image_url:
                image_payload = {"type": "Image", "url": image_url}
        items.append({
            "type": "entry",
            "id": entry.fqid,
            "title": entry.title,
            "content": entry.content,
            "contentType": entry.content_type,
            "visibility": entry.visibility,
            "published": entry.published_at.isoformat(),
            "updated": entry.updated_at.isoformat(),
            "author": {
                "id": author.url,
                "displayName": author.display_name,
                "host": author.host,
                "url": author.url,
                "github": author.github or "",
                "profileImage": _absolute_url(request, author.profile_image) or "",
            },
            "source": entry.source,
            "origin": entry.origin,
            "summary": entry.summary,
            "description": entry.description,
            "image": image_payload,
        })
    return Response({"type": "entries", "src": items})


@extend_schema(
    summary="Get a specific entry by author and entry serial",
    tags=["Posts"],
    parameters=[
        OpenApiParameter("author_serial", OpenApiTypes.STR, OpenApiParameter.PATH, description="Author UUID"),
        OpenApiParameter("entry_serial", OpenApiTypes.STR, OpenApiParameter.PATH, description="Entry UUID"),
    ],
    responses={200: RemotePostSerializer, 401: OpenApiResponse(description="Unauthorized"), 404: OpenApiResponse(description="Not found")},
)
@api_view(["GET"])
@permission_classes([AllowAny])
@authentication_classes([])
def author_entry_api(request, author_serial, entry_serial):
    if not authenticate_remote_node(request):
        return Response({"error": "Unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)
    
    author = get_object_or_404(Author, id=author_serial)
    entry = get_object_or_404(Entry, id=entry_serial, author=author)
    
    if entry.is_deleted or entry.visibility == "DELETED":
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    
    if entry.visibility != "PUBLIC":
        return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    
    aliases = _entry_aliases(entry, request)
    
    api_root = get_author_api_root(author)
    frontend_root = get_frontend_root(api_root)
    
    entry_web_url = entry.get_absolute_url()
    if not entry_web_url.startswith("http") and frontend_root:
        entry_web_url = f"{frontend_root}{entry_web_url}"
    elif not entry_web_url.startswith("http"):
        entry_web_url = request.build_absolute_uri(entry.get_absolute_url())
    
    entry_id = entry.fqid or (
        f"{api_root}/authors/{author.id}/entries/{entry.id}" if api_root else str(entry.id)
    )
    
    comments = Comment.objects.filter(entry__in=aliases).order_by("-published")[:5]
    total_comments_count = Comment.objects.filter(entry__in=aliases).count()
    comment_src = []
    for comment in comments:
        comment_likes = Like.objects.filter(object=comment.id).order_by("-published")[:50]
        comment_like_src = []
        for comment_like in comment_likes:
            comment_like_src.append({
                "type": "like",
                "author": build_author_payload(comment_like.author),
                "published": comment_like.published.isoformat() if comment_like.published else "",
                "id": comment_like.id,
                "object": comment_like.object,
            })
        
        comment_web_url = entry_web_url
        comment_api_id = str(comment.id)
        comment_likes_web = f"{comment_web_url}#comment-{comment.id}"
        comment_likes_id = f"{api_root}/comments/{comment.id}/likes" if api_root else f"{comment.id}/likes"
        
        comment_src.append({
            "type": "comment",
            "author": build_author_payload(comment.author),
            "comment": comment.comment,
            "contentType": comment.content_type,
            "published": comment.published.isoformat() if comment.published else "",
            "id": comment_api_id,
            "entry": comment.entry,
            "web": comment_web_url,
            "likes": {
                "type": "likes",
                "id": comment_likes_id,
                "web": comment_likes_web,
                "page_number": 1,
                "size": 50,
                "count": Like.objects.filter(object=comment.id).count(),
                "src": comment_like_src,
            },
        })
    
    likes = Like.objects.filter(object__in=aliases).order_by("-published")[:5]
    total_likes_count = Like.objects.filter(object__in=aliases).count()
    like_src = []
    for like in likes:
        like_src.append({
            "type": "like",
            "author": build_author_payload(like.author),
            "published": like.published.isoformat() if like.published else "",
            "id": like.id,
            "object": like.object,
        })
    
    image_href = entry.image_href
    image_payload = None
    if image_href:
        image_url = _absolute_url(request, image_href)
        if image_url:
            image_payload = {"type": "Image", "url": image_url}
    
    entry_data = {
        "type": "entry",
        "title": entry.title,
        "id": entry_id,
        "web": entry_web_url,
        "description": entry.description or "",
        "contentType": entry.content_type,
        "content": entry.content,
        "author": build_author_payload(author),
        "comments": {
            "type": "comments",
            "web": entry_web_url,
            "id": f"{entry_id}/comments",
            "page_number": 1,
            "size": 5,
            "count": total_comments_count,
            "src": comment_src,
        },
        "likes": {
            "type": "likes",
            "web": entry_web_url,
            "id": f"{entry_id}/likes",
            "page_number": 1,
            "size": 5,
            "count": total_likes_count,
            "src": like_src,
        },
        "published": entry.published_at.isoformat() if entry.published_at else "",
        "visibility": entry.visibility,
    }
    
    if entry.source:
        entry_data["source"] = entry.source
    if entry.origin:
        entry_data["origin"] = entry.origin
    if entry.summary:
        entry_data["summary"] = entry.summary
    if image_payload:
        entry_data["image"] = image_payload
    
    return Response(entry_data)
