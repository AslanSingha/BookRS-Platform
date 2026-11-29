"""Assemble the text that represents a work to the embedding model.

The composition differs from the BookRS-System thesis, which encoded
title, authors, description and genre labels over Goodreads data. Two
fields have no like-for-like MARC equivalent:

* Goodreads genres are a short closed vocabulary. MARC subject headings
  are open-ended and structured -- "Europe — History, Military —
  1492-1648" is a topic plus subdivisions, closer to a compressed
  abstract than a tag. They are used here in place of genre, but they
  are not the same signal.
* Descriptions are near-universal on Goodreads and rare in MARC: 520 is
  present on 8.9% of the MARC21 reference corpus and 330 on 16.1% of the
  UNIMARC one.

Authors are currently excluded. A name is not semantic content, and half
the UNIMARC corpus embeds from a median of 13 tokens, where a name would
dominate the input. This is an assumption, not a measurement, and is a
candidate arm for the Decision 3 experiment.
"""

from __future__ import annotations

from dataclasses import dataclass

# Subdivisions within one heading are already joined by an em dash by
# the field mapper. Distinct headings are separated by a period so the
# assembled text reads as sentences rather than a list.
from bookrs.ingestion.altscript import prefer_script

HEADING_SEPARATOR = ". "


@dataclass
class WorkText:
    """The text of a work, as it is encoded.

    Since embedder version 3 every work is one passage, as the BookRS
    thesis built it (BookRS-System, scripts/encode_books.py):

        title. By authors. description (its first DESCRIPTION_CHARS)

    encoded once. The title then counts for its share of the passage, a
    few words among a hundred, not for half the vector: the earlier
    composition encoded the title (and subject headings) and the
    description apart and averaged the two, and on a catalogue without
    subject headings (the UCSD fixture) half of every vector was the title
    alone. Measured 29 Nov on 20,583 books: similar books matched genre
    0.407 against 0.394, and a third fewer shared only a title word (0.153
    against 0.235).

    ``description`` stays for callers that encode two parts and average
    them (encoder.Encoder.encode); build_text leaves it empty.
    """

    core: str
    description: str = ""

    #: Whether any subject heading contributed. Recorded at construction
    #: rather than inferred afterwards.
    has_subjects: bool = False

    #: Whether a description (summary or contents note) contributed.
    has_description: bool = False

    @property
    def is_title_only(self) -> bool:
        """True when nothing but the title (and author) was available.

        Callers may want to treat these differently, since a title alone
        is a much weaker signal than the rest of the catalogue provides.
        """
        return not self.description and not self.has_description and not self.has_subjects


#: As the thesis: the description is cut at 500 characters, about the
#: 128 tokens the model reads once title and author are in front of it.
DESCRIPTION_CHARS = 500


def build_text(title: str, subjects: list[str], summary: str = "",
               contents: str = "", title_alternate: str = "",
               authors: list[str] | tuple = ()) -> WorkText:
    """The passage encoded for one work.

    ``title. By authors. description``, as the thesis built it, the
    description being the summary and any contents note, cut at
    DESCRIPTION_CHARS. A record without a description but with subject
    headings has the headings in its place: a library catalogue often
    has headings and no summary, which the thesis's Goodreads data never
    did. Empty parts are left out rather than written as "By .".
    """
    # Where a record carries its title in two scripts, encode the one
    # that carries language rather than a transliteration of it. Which of
    # the two is the romanisation is not fixed by the standard, so the
    # choice is made by inspecting the text, not by field number. Only the
    # embedding side is affected: the romanisation stays in `title` for
    # display and search.
    if title_alternate.strip():
        title, _ = prefer_script(title, title_alternate)

    headings = [s.strip() for s in subjects if s.strip()]
    description = HEADING_SEPARATOR.join(p.strip() for p in (summary, contents) if p.strip())
    names = ", ".join(a.strip() for a in authors if a and a.strip())

    parts = [title.strip()] if title.strip() else []
    if names:
        parts.append("By " + names)
    if description:
        parts.append(description[:DESCRIPTION_CHARS].strip())
    elif headings:
        parts.append(HEADING_SEPARATOR.join(headings))

    return WorkText(
        core=HEADING_SEPARATOR.join(parts),
        has_subjects=bool(headings),
        has_description=bool(description),
    )
