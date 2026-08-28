"""Telegram inline keyboard builders."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

PAGE_SIZE = 8


def build_collection_keyboard(
    colls: list[dict], page: int = 0, include_new: bool = True
) -> InlineKeyboardMarkup:
    """Build a paginated inline keyboard for collection selection."""
    total_pages = max(1, (len(colls) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start = page * PAGE_SIZE
    page_colls = colls[start : start + PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for c in page_colls:
        label = c["name"]
        if len(label) > 30:
            label = label[:27] + "..."
        row.append(InlineKeyboardButton(label, callback_data=f"c:{c['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀", callback_data=f"p:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="p:0"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("▶", callback_data=f"p:{page + 1}"))
        rows.append(nav)

    action_row = [InlineKeyboardButton("🔍 Search", callback_data="search")]
    if include_new:
        action_row.append(InlineKeyboardButton("➕ New", callback_data="n"))
    action_row.append(InlineKeyboardButton("Cancel", callback_data="x"))
    rows.append(action_row)
    return InlineKeyboardMarkup(rows)


def build_search_results_keyboard(
    results: list[dict], *, include_new: bool = True
) -> InlineKeyboardMarkup:
    """Build a keyboard from a filtered list of collections."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for c in results[:PAGE_SIZE]:
        label = c["name"]
        if len(label) > 30:
            label = label[:27] + "..."
        row.append(InlineKeyboardButton(label, callback_data=f"c:{c['id']}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    action_row = [InlineKeyboardButton("🔍 Search again", callback_data="search")]
    if include_new:
        action_row.append(InlineKeyboardButton("➕ New", callback_data="n"))
    action_row.append(InlineKeyboardButton("📋 Show all", callback_data="showall"))
    rows.append(action_row)
    rows.append([InlineKeyboardButton("Cancel", callback_data="x")])
    return InlineKeyboardMarkup(rows)
