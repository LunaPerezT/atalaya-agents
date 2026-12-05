"""Phase 00 smoke module: proves packaging, typing and tests are wired."""


def hello(name: str = "Atalaya") -> str:
    """Return a greeting. Rejects empty names to exercise input validation in tests."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("name must not be empty")
    return f"Hola, {cleaned}"
