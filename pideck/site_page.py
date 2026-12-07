"""Render a plain-text page and recover its fields from a published copy."""
import hashlib
import re
from html import escape, unescape

PAGE_STYLE = """
:root { font-family: system-ui, sans-serif; color: #222e36; background: #f4f2eb; }
body { margin: 0; }
main { box-sizing: border-box; max-width: 48rem; margin: 8vh auto; padding: clamp(1.5rem, 5vw, 4rem);
       background: white; border-top: 5px solid #28665c; overflow-wrap: anywhere; }
h1 { font-size: clamp(1.8rem, 5vw, 3rem); line-height: 1.2; margin: 0 0 1.25rem; }
p { white-space: pre-wrap; line-height: 1.85; margin: 0; }
"""


class PageChanged(ValueError):
    pass


def revision(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def render_page(fields: dict) -> str:
    if not isinstance(fields, dict):
        raise ValueError("タイトルと本文を入力してください。")
    title, body = fields.get("title"), fields.get("body")
    if not isinstance(title, str) or not title.strip() or len(title) > 160:
        raise ValueError("タイトルは1〜160文字で入力してください。")
    if not isinstance(body, str) or len(body) > 30000:
        raise ValueError("本文は3万文字以内で入力してください。")
    title = escape(title)
    return (f'<!doctype html>\n<html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{title}</title><style>{PAGE_STYLE}</style></head>\n'
            f'<body><main><h1>{title}</h1><p>{escape(body)}</p></main></body></html>\n')


def page_fields(source: str) -> dict | None:
    match = re.search(r"<main><h1>([^<]*)</h1><p>([^<]*)</p></main>", source)
    if match:
        fields = {"title": unescape(match[1]), "body": unescape(match[2])}
        try:
            if render_page(fields) == source:
                return fields
        except ValueError:
            pass
    # Untouched starter pages from earlier releases also support text editing.
    legacy = re.search(r"<div class='card'><h1>([^<]+)</h1>", source)
    if legacy:
        legacy_title = unescape(legacy[1])
        if legacy_title.strip() and len(legacy_title) <= 160 and source == legacy_starter(legacy[1]):
            return {"title": legacy_title, "body": "PiDeck で稼働中の Web サーバーです。"}
    return None


def legacy_starter(title: str) -> str:
    return (
        f"<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
        f"<title>{title} — PiDeck</title>"
        f"<style>body{{font-family:-apple-system,sans-serif;display:grid;place-items:center;"
        f"min-height:100vh;margin:0;background:#f5f5f7;color:#1d1d1f;}}"
        f".card{{background:#fff;padding:40px 48px;border-radius:24px;"
        f"box-shadow:0 12px 32px rgba(0,0,0,.08);text-align:center;}}</style></head>"
        f"<body><div class='card'><h1>{title}</h1>"
        f"<p>PiDeck で稼働中の Web サーバーです。</p></div></body></html>"
    )
