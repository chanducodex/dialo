"""Web addresses in text Dialo didn't write. Claude's answers are built from transcripts and invites that people
outside the company control, so an address in them is never a link to click and never carries data out: on a page
it shows as words with the site's real domain, and in an email it keeps no query string or fragment."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

# an address as email programs link it: with "https://", "www." or a bare domain and a path ("evil.example/pay")
URL = re.compile(r"(?:https?://|www\.)[^\s<>\"']+|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}/[^\s<>\"']*", re.I)
MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^()\s]+)\)", re.I)
CLOSING = re.compile(r"[)\]}.,;:!?]*$")           # punctuation that ends the sentence, not the address


def domain(address: str) -> str:
    """The host the address really goes to ("https://dialo.example@evil.example/" -> "evil.example"); "" if none. A
    name in other scripts shows in its ASCII form ("xn--..."), so a look-alike of a known name can't pass as it."""
    try:
        host = (urlsplit(address).hostname or "").lower()
    except ValueError:
        return ""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host.encode("ascii", "backslashreplace").decode("ascii")


def without_query(address: str) -> str:
    """The address up to its path: no ?query and no #fragment."""
    return re.split(r"[?#]", address, maxsplit=1)[0]


def _cut_query(address: str) -> str:
    """An address from running text without its query and fragment, keeping the punctuation that closed it."""
    kept = without_query(address)
    return address if kept == address else kept + CLOSING.search(address).group(0)


def words_and_domain(words: str, address: str) -> str:
    """A link's words followed by the domain it goes to, unless the words are the address itself (written in ASCII:
    a look-alike name always gets its real domain after it)."""
    host, plain = domain(address), words.strip()
    if not host or (plain.isascii() and plain in (address, without_query(address), host)):
        return without_query(words) if plain == address else words
    return f"{words} ({host})"


def for_email(text: str) -> str:
    """Answer text for an email: [words](address) becomes "words (domain)" and every other address (with or without
    "https://") loses its query string and fragment (email programs turn bare addresses into links)."""
    named = MARKDOWN_LINK.sub(lambda m: words_and_domain(m.group(1), m.group(2)), text or "")
    return URL.sub(lambda m: _cut_query(m.group(0)), named)
