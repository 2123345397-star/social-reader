"""Load each backend only when its CLI command or MCP tool runs."""


def resolve_link(*args, **kwargs):
    from .adapters import resolve_link

    return resolve_link(*args, **kwargs)


def get_transcript(*args, **kwargs):
    from .transcript import get_transcript

    return get_transcript(*args, **kwargs)


def extract_keyframes(*args, **kwargs):
    from .keyframes import extract_keyframes

    return extract_keyframes(*args, **kwargs)


def extract_audio(*args, **kwargs):
    from .audio import extract_audio

    return extract_audio(*args, **kwargs)


def search_social(*args, **kwargs):
    from .search import search_social

    return search_social(*args, **kwargs)
