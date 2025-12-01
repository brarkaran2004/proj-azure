from urllib.parse import urlparse

# The following normailzer file is revised by ChatGPT, OpenAI, "How do we normalize data sent from other nodes so our code doesn't crash? ", 2025-11-20



def canonical_url(url):
    if not url:
        return None
    
    return url.strip().rstrip("/") + "/"

def extract_last_segment(url):
    return url.rstrip("/").split("/")[-1]

def normalize_inbound_author(data):
    if not data:
        return None

    raw_author_id = (
        data.get("id")              
        or data.get("url")
        or data.get("web")            
        or data.get("fqid")
        or data.get("profile")
        or (
            f"{data.get('host')}authors/{data.get('uuid')}"
            if data.get("uuid") and data.get("host")
            else None
        )
    )


    author_id = canonical_url(raw_author_id)

    host = data.get("host")
    if not host and author_id:
        try:
            p = urlparse(author_id)
            host = f"{p.scheme}://{p.netloc}/"
        except Exception:
            host = ""
    else:
        host = host.rstrip("/") + "/" if host else ""

    author_url = canonical_url(
        data.get("url")
        or data.get("id")
        or data.get("web")
        or author_id
    )

    return {
        "id": author_id,
        "pk": extract_last_segment(author_id),
        "url": author_url,
        "host": host,
        "displayName": (
            data.get("displayName")
            or data.get("display_name")
            or data.get("username")
            or data.get("name")
            or "Unknown"
        ),
        "profileImage": (
            data.get("profileImage")
            or data.get("profile_image")
            or data.get("profile_picture")
            or data.get("image")
            or ""
        ),
        "github": data.get("github") or "",
        "bio": data.get("bio") or data.get("about") or data.get("description") or "",
    }


def normalize_inbound_post(data):
    if (
        data.get("id")
        and data.get("displayName")
        and data.get("host")
        and "entries" not in data.get("id", "")
    ):
        author = normalize_inbound_author(data)
    else:
        author = normalize_inbound_author(
            data.get("author") or data.get("author_data") or data.get("actor") or data.get("owner") or {}
        )

    raw_id = (
        data.get("id")
        or data.get("url")
        or data.get("fqid")
        or data.get("source")
        or data.get("origin")
    )

    entry_id = raw_id

    if entry_id and not entry_id.startswith("http"):
        if author:
            host = (author.get("host") or "").rstrip("/")
            author_uuid = author.get("pk") or author["id"].rstrip("/").split("/")[-1]
            entry_id = f"{host}/authors/{author_uuid}/entries/{entry_id}/"

    if "/posts/" in entry_id and author:
        host = (author.get("host") or "").rstrip("/")
        author_uuid = author.get("pk") or author["id"].rstrip("/").split("/")[-1]
        temp_id = entry_id.rstrip("/").split("/")[-1]
        entry_id = f"{host}/authors/{author_uuid}/entries/{temp_id}"

    return {
        "id": entry_id,
        "title": data.get("title") or data.get("summary") or "Untitled",
        "content": data.get("content") or data.get("text") or data.get("comment") or "",
        "contentType": data.get("contentType") or data.get("content_type") or "text/plain",
        "description": data.get("description", ""),
        "summary": data.get("summary") or "",
        "visibility": data.get("visibility", "PUBLIC"),
        "published": data.get("published") or data.get("updated"),
        "origin": data.get("origin") or entry_id,
        "source": data.get("source") or entry_id,
        "image": data.get("image") or data.get("image_url") or None,
        "author": author,
    }
