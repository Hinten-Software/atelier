"""What is defined once and read everywhere: the models a painter may be (their names on the site, their prices)
and each studio's night. Until 2026-12-05 the names were in pages.py and in atelier.js (which had drifted: no
Fable 5.2), the prices in budget.py and the nights in atelier.py. A new model is one entry here; a studio's night
is the "night" of its record in DATA/artists.json (else the default below)."""

# id: the name shown, and $ per million tokens: input, output, cache read, cache write (5 min), cache write (1 h)
MODELS = {
    "claude-opus-5-5": {"label": "Claude Opus 5.5", "usd": (4.0, 20.0, 0.20, 5.0, 8.0)},
    "claude-sonnet-5-5": {"label": "Claude Sonnet 5.5", "usd": (2.0, 10.0, 0.20, 2.5, 4.0)},
    "claude-fable-5-1": {"label": "Claude Fable 5.1", "usd": (10.0, 50.0, 0.25, 12.5, 20.0)},
    "claude-fable-5-2": {"label": "Claude Fable 5.2", "usd": (8.0, 40.0, 0.20, 10.0, 16.0)},
}
LABELS = {k: v["label"] for k, v in MODELS.items()}
PRICES = {k: v["usd"] for k, v in MODELS.items()}

# the pace (the owner, 2026-10-13: three paintings a week, not two or three a night): each studio paints on its own
# night of the week, so a new painting hangs on three mornings: Monday (I), Wednesday (II) and Friday (III). Python's
# weekdays, Monday 0, of the evening the night begins. A work not finished in its night goes on the next nights, as
# before; a work set aside leaves its studio's night free for another start.
# Studio IV, the commission studio (2026-11-23): Saturday night, so its picture is there on Sunday morning.
NIGHTS = {"i": 6, "ii": 1, "iii": 3, "iv": 5}


def nights(registry: dict) -> dict:
    """Each studio's night: the defaults, and over them a record's own "night" (0-6; None: no night of its own)."""
    out = dict(NIGHTS)
    for id, rec in registry.items():
        if "night" in rec:
            n = rec["night"]
            if isinstance(n, int) and 0 <= n <= 6:
                out[id] = n
            else:
                out.pop(id, None)
    return out
