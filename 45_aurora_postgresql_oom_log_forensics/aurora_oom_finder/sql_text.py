"""Explicit report contract for captured SQL (Unicode characters, not bytes)."""
SQL_TEXT_LIMIT = 1_000_000

def captured_sql(text):
    text = text or ""
    return {"statement": text[:SQL_TEXT_LIMIT], "statement_original_characters": len(text),
            "statement_truncated": len(text) > SQL_TEXT_LIMIT, "statement_character_limit": SQL_TEXT_LIMIT}
