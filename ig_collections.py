"""collections.py — list / get / create / assign helpers."""
import re


def _slugify(name: str) -> str:
    """Lowercase, strip, replace spaces/_ with -, keep [a-z0-9-], collapse --, trim -."""
    s = name.lower().strip()
    s = re.sub(r"[\s_]+", "-", s)
    s = re.sub(r"[^a-z0-9-]", "", s)
    s = re.sub(r"-{2,}", "-", s)
    return s.strip("-")


def list_collections(conn) -> list[dict]:
    """Return all collections with post counts.

    Ordered by recency (last_used_at DESC), system collections pinned to
    the top as a tiebreaker.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.name, c.slug, c.is_system, c.created_at,
                   c.last_used_at,
                   COUNT(spc.post_pk) AS post_count
            FROM collections c
            LEFT JOIN saved_post_collections spc ON spc.collection_id = c.id
            GROUP BY c.id, c.name, c.slug, c.is_system, c.created_at, c.last_used_at
            ORDER BY c.is_system DESC, c.last_used_at DESC NULLS LAST, lower(c.name)
            """
        )
        rows = cur.fetchall()
    return [
        {
            "id": str(r[0]),
            "name": r[1],
            "slug": r[2],
            "is_system": r[3],
            "created_at": r[4],
            "last_used_at": r[5],
            "post_count": r[6],
        }
        for r in rows
    ]


def get_collection(conn, collection_id) -> dict | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, name, slug, description, is_system, created_at, last_used_at "
            "FROM collections WHERE id = %s",
            (collection_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "id": str(row[0]),
        "name": row[1],
        "slug": row[2],
        "description": row[3],
        "is_system": row[4],
        "created_at": row[5],
        "last_used_at": row[6],
    }


def get_by_name(conn, name: str) -> dict | None:
    """Case-insensitive lookup on lower(trim(name))."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, name, slug, description, is_system, created_at, last_used_at "
            "FROM collections WHERE lower(trim(name)) = lower(trim(%s))",
            (name,),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "id": str(row[0]),
        "name": row[1],
        "slug": row[2],
        "description": row[3],
        "is_system": row[4],
        "created_at": row[5],
        "last_used_at": row[6],
    }


def search_collections(conn, query: str) -> list[dict]:
    """Case-insensitive partial match on collection name, recency-ordered."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.name, c.slug, c.is_system, c.created_at,
                   c.last_used_at,
                   COUNT(spc.post_pk) AS post_count
            FROM collections c
            LEFT JOIN saved_post_collections spc ON spc.collection_id = c.id
            WHERE lower(c.name) LIKE lower(%s)
            GROUP BY c.id, c.name, c.slug, c.is_system, c.created_at, c.last_used_at
            ORDER BY c.is_system DESC, c.last_used_at DESC NULLS LAST, lower(c.name)
            """,
            (f"%{query}%",),
        )
        rows = cur.fetchall()
    return [
        {
            "id": str(r[0]),
            "name": r[1],
            "slug": r[2],
            "is_system": r[3],
            "created_at": r[4],
            "last_used_at": r[5],
            "post_count": r[6],
        }
        for r in rows
    ]


def create_collection(conn, name: str, description: str | None = None) -> dict:
    """Create a collection or return the existing one (idempotent).

    Raises ValueError for empty names or names longer than 40 chars.
    On slug collision with a *different* name, appends -2, -3, ...
    """
    name = name.strip()
    if not name:
        raise ValueError("Collection name cannot be empty")
    if len(name) > 40:
        raise ValueError("Collection name must be 40 characters or fewer")

    existing = get_by_name(conn, name)
    if existing:
        return existing

    slug = _slugify(name)
    base_slug = slug
    suffix = 2
    with conn.cursor() as cur:
        while True:
            cur.execute("SELECT 1 FROM collections WHERE slug = %s", (slug,))
            if not cur.fetchone():
                break
            slug = f"{base_slug}-{suffix}"
            suffix += 1

        cur.execute(
            """
            INSERT INTO collections (name, slug, description, is_system)
            VALUES (%s, %s, %s, FALSE)
            RETURNING id, name, slug, description, is_system, created_at, last_used_at
            """,
            (name, slug, description),
        )
        row = cur.fetchone()
    return {
        "id": str(row[0]),
        "name": row[1],
        "slug": row[2],
        "description": row[3],
        "is_system": row[4],
        "created_at": row[5],
        "last_used_at": row[6],
    }


def assign_post(conn, post_pk: int, collection_id, source: str) -> bool:
    """Attach a post to a collection (idempotent via ON CONFLICT DO NOTHING).

    Returns True if the membership was actually inserted, False if it already
    existed. Touches collections.last_used_at only on a real insert so that
    re-filing a post doesn't bump a collection's recency.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO saved_post_collections (post_pk, collection_id, source)
            VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            RETURNING 1
            """,
            (post_pk, collection_id, source),
        )
        inserted = cur.fetchone() is not None
        if inserted:
            cur.execute(
                "UPDATE collections SET last_used_at = now() WHERE id = %s",
                (collection_id,),
            )
        return inserted


def remove_assignments_by_source(conn, post_pk: int, source: str) -> None:
    """Remove a post's memberships that were added by a given source.

    Used when a user overrides an automatic (e.g. 'llm_auto') assignment.
    """
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM saved_post_collections WHERE post_pk = %s AND source = %s",
            (post_pk, source),
        )
