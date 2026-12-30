"""The similar-books answer behind a record page.

What it says its reader evidence is: the OPAC heads the panel "Readers
also borrowed" only when this answer says the factors were learned from
loans, and "Readers who rated this also rated" when it says ratings.

And which books it lists: each book once, never the page's own book
under another edition.

Through the real application and a real database, because both come
from what is stored: the last refit, and the catalogue's records.
"""

import os

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("numpy")
pytest.importorskip("fastapi")
pytest.importorskip("psycopg_pool")
from fastapi.testclient import TestClient

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def work():
    """Three works with factors, as a refit from before migration 5
    left them: no signal recorded."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    with conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = [conn.execute(
            "INSERT INTO works (source_id, source_record_id, title, content_hash, items_hash) "
            "VALUES (%s, %s, %s, 'c', 'i') RETURNING id", (sid, str(j), f"work {j}")
        ).fetchone()[0] for j in range(3)]
        for w in ids:
            conn.execute(
                "INSERT INTO work_factors (work_id, vector, raw_vector, dimensions, "
                "factoriser_version, n_patrons) VALUES (%s, %s, %s, 2, 2, 10)",
                (w, [1.0, 0.0], [1.0, 0.0]))
        conn.commit()
    return ids[0]


def _refit_from(signal):
    """What a refit leaves: every row from one signal, a new timestamp."""
    with psycopg.connect(TEST_DATABASE_URL) as conn:
        conn.execute("UPDATE work_factors SET signal = %s, "
                     "trained_at = clock_timestamp()", (signal,))


@pytest.fixture
def editions():
    """A record page and its neighbours by meaning, closest first: the
    page's own book in a second edition, a book in two editions, then
    two other books. No factors, so the order is meaning alone."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    # Titles as Goodreads writes them: a series book carries its number.
    records = [
        ("The Hunger Games (The Hunger Games, #1)", "Suzanne Collins", [1.0, 0.0, 0.0]),  # page
        ("The Hunger Games (The Hunger Games, #1)", "Suzanne Collins", [0.99, 0.14, 0.0]),
        ("Catching Fire (The Hunger Games, #2)", "Suzanne Collins", [0.95, 0.31, 0.0]),
        ("Catching Fire (The Hunger Games, #2)", "Suzanne Collins", [0.94, 0.34, 0.0]),
        ("Mockingjay (The Hunger Games, #3)", "Suzanne Collins", [0.90, 0.44, 0.0]),
        ("Far away", "Someone Else", [0.0, 0.0, 1.0]),
    ]
    with conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = []
        for j, (title, author, vector) in enumerate(records):
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, "
                "content_hash, items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                (sid, f"K:{j}", title, [author])).fetchone()[0]
            conn.execute(
                "INSERT INTO embeddings (work_id, vector, dimensions, model, "
                "embedder_version, source_hash) VALUES (%s, %s, 3, 'test', 1, 'c')",
                (wid, vector))
            ids.append(wid)
        conn.commit()
    return ids


@pytest.fixture
def client(monkeypatch):
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    from bookrs.api import main
    with TestClient(main.app) as c:
        yield c


class TestSimilarNamesItsEvidence:
    def test_factors_learned_from_ratings_are_reported_as_ratings(self, work, client):
        _refit_from("ratings")
        body = client.get(f"/works/{work}/similar").json()
        assert body["collaborative_signal"] == "ratings"

    def test_factors_learned_from_loans_are_reported_as_loans(self, work, client):
        _refit_from("loans")
        body = client.get(f"/works/{work}/similar").json()
        assert body["collaborative_signal"] == "loans"

    def test_factors_from_before_the_record_report_null(self, work, client):
        """Sent, and null: the page then claims neither borrowing nor
        rating, rather than guessing which."""
        body = client.get(f"/works/{work}/similar").json()
        assert "collaborative_signal" in body
        assert body["collaborative_signal"] is None

    def test_a_refit_is_noticed_without_a_restart(self, work, client):
        """The factors are cached in the API process. A refit from the
        other signal must change the answer at once, or a page goes on
        claiming borrowing after the factors were relearned from
        ratings."""
        _refit_from("loans")
        assert client.get(f"/works/{work}/similar").json()["collaborative_signal"] == "loans"
        _refit_from("ratings")
        assert client.get(f"/works/{work}/similar").json()["collaborative_signal"] == "ratings"


class TestOneBookOnePlace:
    """Editions are separate records in a real catalogue: the UCSD slice
    has 17 books in two. A record page must still name each book once,
    and never offer the page's own book again as similar to itself."""

    def test_each_book_appears_once(self, editions, client):
        body = client.get(f"/works/{editions[0]}/similar", params={"limit": 2}).json()
        assert [w["title"] for w in body["results"]] == [
            "Catching Fire (The Hunger Games, #2)", "Mockingjay (The Hunger Games, #3)"]
        assert body["count"] == 2

    def test_the_best_ranked_edition_is_the_one_kept(self, editions, client):
        body = client.get(f"/works/{editions[0]}/similar", params={"limit": 2}).json()
        assert body["results"][0]["id"] == editions[2]

    def test_the_pages_own_book_is_not_offered_as_similar(self, editions, client):
        ids = [w["id"] for w in client.get(f"/works/{editions[0]}/similar").json()["results"]]
        assert editions[1] not in ids and editions[0] not in ids

    def test_a_full_panel_survives_the_editions(self, editions, client):
        """Two records dropped, and the panel still holds the three
        other books it was asked for."""
        body = client.get(f"/works/{editions[0]}/similar", params={"limit": 3}).json()
        assert [w["title"] for w in body["results"]] == [
            "Catching Fire (The Hunger Games, #2)", "Mockingjay (The Hunger Games, #3)",
            "Far away"]


@pytest.fixture
def translations():
    """A much-translated book, as the full UCSD catalogue holds one: the
    page, a subtitle edition, two translations, a sequel in translation,
    three more books by the author, and other authors' books. Closeness
    to the page as measured on 29 Nov (0.80-0.95 for its own editions)."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    import math

    def at(cos):          # a unit vector this close to [1, 0, 0]
        return [cos, math.sqrt(1 - cos * cos), 0.0]

    records = [
        ("The Devil in the White City", "Erik Larson", at(1.0)),                      # page
        ("The Devil in the White City: Murder, Magic, and Madness", "Erik Larson", at(0.905)),
        ("O Demónio na Cidade Branca", "Erik Larson", at(0.904)),
        ("Djevelen i den hvite byen", "Erik Larson", at(0.801)),
        ("Murder City: The Bloody History of Chicago", "Michael Lesy", at(0.748)),
        ("Thunderstruck", "Erik Larson", at(0.745)),
        ("Dead Wake", "Erik Larson", at(0.744)),
        ("In the Garden of Beasts", "Erik Larson", at(0.743)),
        ("The White City", "Alec Michod", at(0.742)),
        ("Shadows in the White City", "Robert W. Walker", at(0.741)),
    ]
    with conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = []
        for j, (title, author, vector) in enumerate(records):
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, "
                "content_hash, items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                (sid, f"K:{j}", title, [author])).fetchone()[0]
            conn.execute(
                "INSERT INTO embeddings (work_id, vector, dimensions, model, "
                "embedder_version, source_hash) VALUES (%s, %s, 3, 'test', 1, 'c')",
                (wid, vector))
            ids.append(wid)
        conn.commit()
    from bookrs.api import vectors
    vectors.CATALOGUE = vectors.CatalogueVectors()
    return ids


class TestEditionsUnderOtherTitles:
    def test_subtitle_editions_and_translations_are_the_page_book(self, translations, client):
        body = client.get(f"/works/{translations[0]}/similar", params={"limit": 10}).json()
        got = [w["title"] for w in body["results"]]
        for own in ("The Devil in the White City: Murder, Magic, and Madness",
                    "O Demónio na Cidade Branca", "Djevelen i den hvite byen"):
            assert own not in got
        assert got[0] == "Murder City: The Bloody History of Chicago"

    def test_at_most_two_books_by_one_author(self, translations, client):
        body = client.get(f"/works/{translations[0]}/similar", params={"limit": 10}).json()
        larson = [w["title"] for w in body["results"] if w["authors"] == ["Erik Larson"]]
        assert larson == ["Thunderstruck", "Dead Wake"]
        assert [w["title"] for w in body["results"]][-2:] == [
            "The White City", "Shadows in the White City"]


class TestSameWork:
    """The rule itself, on titles from the full UCSD catalogue."""

    def _w(self, title, author="J.K. Rowling"):
        from types import SimpleNamespace
        return SimpleNamespace(title=title, authors=[author])

    def test_a_series_number_decides_between_two_numbered_books(self):
        from bookrs.api.main import _same_work
        four = self._w("Harry Potter and the Goblet of Fire (Harry Potter, #4)")
        assert not _same_work(four, self._w("Harry Potter y la Orden del Fénix (Harry Potter, #5)"),
                              0.89)
        assert _same_work(four, self._w("Harry Potter & the Goblet of Fire (Harry Potter, #4)"))
        # The series' name translated: the number and the text decide.
        assert _same_work(four, self._w("Гаррі Поттер і келих вогню (Гаррі Поттер, #4)"), 0.946)
        assert not _same_work(four, self._w("Гаррі Поттер і келих вогню (Гаррі Поттер, #4)"), 0.5)

    def test_text_never_joins_a_numbered_record_to_an_unnumbered_one(self):
        # Measured on 29 Nov: within one series an unnumbered translation
        # is as close to the wrong volume as to its own, and books that are
        # no volume at all as close as translations.
        from bookrs.api.main import _same_work
        four = self._w("Harry Potter and the Goblet of Fire (Harry Potter, #4)")
        three = self._w("Harry Potter and the Prisoner of Azkaban (Harry Potter, #3)")
        assert not _same_work(four, self._w("Harry Potter Og Flammernes Pokal"), 0.963)
        assert not _same_work(three, self._w("Guida (poco) pratica a Hogwarts"), 0.918)
        assert not _same_work(three, self._w(
            "Kurzgeschichten aus Hogwarts: Macht, Politik und nervtötende Poltergeister"), 0.94)

    def test_unnumbered_records_by_their_text(self):
        from bookrs.api.main import _same_work
        devil = self._w("The Devil in the White City", "Erik Larson")
        assert _same_work(devil, self._w("O Demónio na Cidade Branca", "Erik Larson"), 0.9)
        assert not _same_work(devil, self._w("Thunderstruck", "Erik Larson"), 0.72)

    def test_a_title_matches_only_whole(self):
        from bookrs.api.main import _same_work
        two = self._w("Harry Potter og Hemmelighedernes Kammer (Harry Potter, #2)")
        # Cut at the colon, these begin "Harry Potter" and "Hogwarts", which
        # begin other books' titles: not enough.
        assert not _same_work(two, self._w("Harry Potter: A History of Magic"))
        assert not _same_work(self._w("The Hogwarts Collection"),
                              self._w("Hogwarts: An Incomplete and Unreliable Guide"))
        assert not _same_work(self._w("Dune", "Frank Herbert"),
                              self._w("Dune Messiah", "Frank Herbert"))
        # A subtitle edition, and the same title but for accents and case.
        assert _same_work(self._w("The Devil in the White City", "Erik Larson"), self._w(
            "The Devil in the White City: Murder, Magic, and Madness at the Fair", "Erik Larson"))
        assert _same_work(self._w("Harry Potter agus an Órchloch (Harry Potter, #1)"),
                          self._w("Harry Potter agus an Orchloch"))
        assert _same_work(self._w("Harry Potter y La Camara Secreta (Harry Potter, #2)"),
                          self._w("Harry Potter y la cámara secreta"))

    def test_an_author_named_with_or_without_accents_is_one_author(self):
        # Found 27 Dec by the entity score: Open Library writes
        # "Theophile Gautier", the UCSD catalogue "Théophile Gautier".
        from bookrs.api.main import _first_author, _same_work
        assert _same_work(self._w("Petit Prince", "Antoine de Saint-Exupery"),
                          self._w("Petit Prince", "Antoine de Saint-Exupéry"))
        assert _same_work(self._w("La hora de la estrella", "Clarice Lispector"),
                          self._w("A hora da estrela", "Clárice Lispector"), 0.85)
        assert not _same_work(self._w("Petit Prince", "Antoine de Saint-Exupery"),
                              self._w("Vol de nuit", "Antoine de Saint-Exupéry"), 0.6)
        # Only Latin accents: a script whose vowels are marks keeps them.
        assert _first_author(self._w("x", "किरण")) != _first_author(self._w("x", "करण"))
        assert _first_author(self._w("x", "프란츠 카프카")) == "프란츠카프카"
        from bookrs.api.main import _name_parts
        assert _name_parts("मुंशी प्रेमचंद") == ("प्रेमचंद", "म")
        assert _first_author(self._w("x", "J.K. Rowling")) == _first_author(self._w("x", "J. K. Rowling"))

    def test_text_alone_does_not_join_volumes_collections_or_adaptations(self):
        # Measured 28 Dec on a hand-marked sample: most pairs joined by
        # text alone were these, two books each.
        from bookrs.api.main import _same_work

        def w(t):
            return self._w(t, "Some Author")
        for a, b in [("Любимчик. Том 8", "Любимчик. Том 9"),
                     ("Dom Quixote de la Mancha", "Don Quijote de la Mancha II"),
                     ("Sus Novias de Bridgewater - Libros 1 - 3", "Sus Novias de Bridgewater Libros 4 - 6"),
                     ("Alice's Adventures in Wonderland", "Alice's Adventures in Wonderland And Other Stories"),
                     ("Metamorphosis Annotated", "La metamorfosis y otros cuentos"),
                     ("Adventures of Tom Sawyer", "The Adventures of Tom Sawyer & Adventures of Huckleberry Finn"),
                     ("Eye of the World : Book 1 of the Wheel of Time",
                      "The Eye of the World: The Graphic Novel, Volume Three"),
                     ("VIVRE CARD : BOOSTER PACK 悪夢！", "VIVRE CARD : STARTER SET Vol.2"),
                     ("Throne of Glass : Der verwundete Krieger", "Throne of Glass : Herrscherin über Asche und Zorn")]:
            assert not _same_work(w(a), w(b), 0.95), (a, b)
        # Editions and translations still join by text.
        for a, b in [("Metamorphosis Annotated", "Превращение"),
                     ("Alice's Adventures in Wonderland", "alices adventures in wonderland 1932"),
                     ("Scarlet Letter", "The Scarlet Letter and Related Readings"),
                     ("Le Petit Prince", "The Little Prince: Pangeran Kecil"),
                     ("Fahrenheit 451", "Farenhajt 451"),
                     ("Pride and Prejudice", "Orgullo y prejuicio"),
                     ("Watchmen, Complete Edition", "Watchmen"),
                     ("Moby Dick: Complete and Unabridged", "Moby Dick"),
                     ("Fleurs du Mal", "Fleurs du Mal - Edition Complète et Intégrale")]:
            assert _same_work(w(a), w(b), 0.85), (a, b)

    def test_the_title_rules_do_not_join_an_adaptation_a_set_or_a_part(self):
        # Seen 28 Dec in the fresh hand-marked samples.
        from bookrs.api.main import _how_same

        def w(t):
            return self._w(t, "Rick Riordan")
        for a, b in [("Lost Hero", "The Lost Hero: The Graphic Novel"),
                     ("De vloek van de Titaan", "De vloek van de Titaan : De graphic novel"),
                     ("Wicked", "Wicked : The Wicked Years Vintage Collection"),
                     ("Confessions", "Les Confessions - Livres I à IV"),
                     ("Ruin and Rising", "Ruin and Rising: Chapter 1")]:
            assert _how_same(w(a), w(b), 0.7) is None, (a, b)
        # Editions still join by rule.
        for a, b in [("Hamlet", "Hamlet: An Authoritative Text, Essays in Criticism (Norton Critical Edition)"),
                     ("Catching Fire (The Hunger Games, #2)", "Catching Fire : Hunger Games Book 2"),
                     ("Dune", "Dune: Deluxe Edition"),
                     ("Fahrenheit 451", "Fahrenheit 451: And Related Readings"),
                     ("Eye of the World", "Eye of the World : Book 1 of the Wheel of Time"),
                     ("Poemas", "Poemas: Edgar Allan Poe"),
                     ("Dracula", "Dracula : Edizione Integrale Illustrata")]:
            assert _how_same(w(a), w(b), 0.7) == "rule", (a, b)

    def test_titles_keep_the_vowel_signs_of_indic_khmer_and_thai(self):
        from bookrs.api.main import _norm, _same_work
        assert _norm("សៀវភៅ") == "សៀវភៅ" and _norm("หนังสือ") == "หนังสือ"
        assert _norm("किरण") != _norm("करण")
        assert _norm("Órchloch: a tale") == "orchloch a tale"          # Latin accents still go
        assert not _same_work(self._w("किरण", "प्रेमचंद"), self._w("करण", "प्रेमचंद"))
        assert _same_work(self._w("गोदान", "प्रेमचंद"), self._w("गोदान", "प्रेमचंद"))

    def test_a_series_number_written_book_tome_or_in_words(self):
        # Found 28 Dec among the entity score's misses.
        from bookrs.api.main import _same_work, _series

        def w(t):
            return self._w(t, "J.R.R. Tolkien")
        king = w("Return of the King (the Lord of the Rings, Book 3)")
        assert _series(king) == ("lord of the rings", "3")
        assert _series(w("Terre (Les Rougon-Macquart, Tome 15)")) == ("rougon macquart", "15")
        assert _series(w("The Scarlet Letter (Oxford Bookworms Library 4)")) is None
        assert _same_work(w("Return of the King"), king)
        assert _same_work(w("Return of the King : The Lord of the Rings : Part Three"), king, 0.5)
        assert not _same_work(w("The Two Towers (the Lord of the Rings, Book 2)"), king, 0.9)
        assert not _same_work(w("Return of the King : Part Two"), w("Return of the King : Part Three"), 0.9)
        # Number words count only after a part word.
        assert _same_work(self._w("One of Us Is Lying", "K. M."), self._w("En av oss lyver", "K. M."), 0.85)

    def test_a_series_the_library_recorded(self):
        # Koha's biblio.seriestitle (MARC 490), as seen 29 Dec.
        from types import SimpleNamespace as W
        from bookrs.api.main import _same_work, _series

        def w(title, series=""):
            return W(title=title, authors=["Martha Wells"], series=series)
        assert _series(w("X", "Дневниците на един бот убиец 1")) == ("дневниците на един бот убиец", "1")
        assert _series(w("X", "Les cròniques dels Kane #1")) == ("croniques dels kane", "1")
        assert _series(w("X", "جرائم المحقق بيتر هونكلر ؛, 1")) == ("جرائم المحقق بيتر هونكلر", "1")
        assert _series(w("X", "Emancipace a kritika, svazek 6")) == ("emancipace a kritika", "6")
        assert _series(w("X", "Harry Potter ; 3")) == ("harry potter", "3")
        for no_number in ("Blackwater", "Guizhou gu jin dai ming ren ri ji cong kan -- di 2 ji",
                          "1984", "Biblioteca şi bibliotecarii, 2023", ""):
            assert _series(w("X", no_number)) is None, no_number
        # The title's own "(Name, #N)" comes first.
        assert _series(w("All Systems Red (The Murderbot Diaries, #1)", "Other ; 9")) == \
            ("murderbot diaries", "1")
        # Two volumes of one recorded series are two books, whatever their text.
        assert not _same_work(w("Повреда във всички системи", "Дневниците на един бот убиец 1"),
                              w("Изкуствено състояние", "Дневниците на един бот убиец 2"), 0.95)
        # The same number in one recorded series: one book if the texts agree.
        assert _same_work(w("Повреда във всички системи", "Дневниците на един бот убиец 1"),
                          w("Повреда във всички системи : роман", "Дневниците на един бот убиец 1"))

    def test_a_sellers_listing_is_cut_before_titles_are_compared(self):
        # Seen 29 Dec on the demonstration patron's homepage.
        from types import SimpleNamespace as W
        from bookrs.api.main import _same_work, _title, _volume_numbers

        def w(t, author="James McCreet"):
            return W(title=t, authors=[author])
        listing = w("TheIncendiary's Trail by McCreet, James ( Author ) ON Jan-01-2010, Paperback")
        assert _title(listing) == "The Incendiary's Trail"
        assert _same_work(listing, w("The Incendiary's Trail"))
        # The date in the listing is no volume number.
        assert _volume_numbers(listing) == frozenset()
        for raw, cut in [("Wolf Hall [Paperback]", "Wolf Hall"),
                         ("Wolf Hall (Paperback)", "Wolf Hall"),
                         ("Wolf Hall, Hardcover", "Wolf Hall"),
                         ("Wolf Hall [Aug 12, 2010]", "Wolf Hall"),
                         ("Wolf Hall [Paperback] [2010]", "Wolf Hall"),
                         ("Wolf Hall by Mantel, Hilary (Author) Paperback", "Wolf Hall"),
                         ("TheWolf Hall [Paperback]", "The Wolf Hall"),
                         ("AStudy in Scarlet - Kindle Edition", "A Study in Scarlet"),
                         ("Elmer Board Book", "Elmer"),
                         ("The Time Machine: Audio CD", "The Time Machine"),
                         ("Conversations with God An Uncommon Dialogue by Walsch, Neale Donald "
                          "ON Feb-06-1997, Paperback", "Conversations with God An Uncommon Dialogue")]:
            assert _title(w(raw)) == cut, raw
        # Titles that only look like listings stay whole.
        for title in ("Theodore Boone: Kid Lawyer", "Anne of Green Gables", "Stand by Me",
                      "The Hardcover Book of Poems", "Death by Chocolate (Savannah Reid, #4)",
                      "TheMathBook", "Paperback", "1984", "Written by Herself (Author's Cut)",
                      # Seen 29 Dec: titles that end in a format word, or hold one.
                      "Breathless Homicidal Slime Mutants: The Art of the Paperback",
                      "Outsmart Your Cancer: Alternative Non-Toxic Treatments That Work, with Audio CD",
                      "Curious George Tool Time (CGTV Board Book)",
                      "The Midnight Charter (Agora Trilogy (Hardcover",
                      # Punctuation alone is no listing (and is ignored when compared).
                      "Santa;", "Dear Corporation,", "Every Time We Kiss -"):
            assert _title(w(title)) == title, title
        # A listing still keeps its series number.
        from bookrs.api.main import _series
        assert _series(w("Catching Fire (The Hunger Games, #2) [Paperback]")) == ("hunger games", "2")

    def test_a_boxed_set_is_a_number_of_its_own(self):
        from bookrs.api.main import _same_work
        box = self._w("Harry Potter Collection (Harry Potter, #1-6)")
        assert not _same_work(box, self._w(
            "Harry Potter and the Goblet of Fire (Harry Potter, #4)"), 0.911)
        assert not _same_work(box, self._w("Harry Potter Boxset (Harry Potter, #1-7)"), 0.9)
        assert _same_work(box, self._w("The Harry Potter Collection (Harry Potter, #1 - 6)"))

    def test_one_title_under_two_first_authors(self):
        # Measured 29 Nov: same title, other first author, texts 0.99+ alike
        # were one book every time; below that, different books too.
        from types import SimpleNamespace as W
        from bookrs.api.main import _same_work
        assert _same_work(W(title="The Patient in Room Nine Says He's God", authors=["Louis Profeta"]),
                          W(title="The Patient in Room Nine Says He's God", authors=["Louis M. Profeta"]))
        assert _same_work(W(title="The Prodigal Troll", authors=["Charles Coleman Finlay"]),
                          W(title="The Prodigal Troll", authors=["C.C. Finlay"]))
        assert _same_work(W(title="Child of Mine", authors=["David Lewis", "Beverly Lewis"]),
                          W(title="Child of Mine", authors=["Beverly Lewis", "David Lewis"]))
        assert _same_work(W(title="Nancy's Theory of Style", authors=["Grace Coopersmith"]),
                          W(title="Nancy's Theory of Style", authors=["Marta Acosta"]), 0.995)
        # A pen name with its own blurb, and two different Mussolini books.
        assert not _same_work(W(title="The Whites", authors=["Harry Brandt"]),
                              W(title="The Whites", authors=["Richard Price"]), 0.888)
        assert _same_work(W(title="The Whites", authors=["Harry Brandt", "Richard Price"]),
                          W(title="The Whites", authors=["Richard Price"]), 0.888)
        assert not _same_work(W(title="Mussolini", authors=["Nicholas Farrell"]),
                              W(title="Mussolini", authors=["Jasper Ridley"]), 0.953)
        # Never across authors without the same whole title, or across numbers.
        assert not _same_work(W(title="The White City", authors=["Alec Michod"]),
                              W(title="The Devil in the White City", authors=["Erik Larson"]), 0.995)
        assert not _same_work(W(title="Cold (Series, #1)", authors=["Ann Lee"]),
                              W(title="Cold (Series, #2)", authors=["Ann B. Lee"]))

    def test_another_author_and_another_text_is_never_the_same_work(self):
        # The same title by another author is another book unless the two
        # name a common author or are the same text (0.99, measured).
        from bookrs.api.main import _same_work
        assert not _same_work(self._w("The White City"), self._w("The White City", "Alec Michod"),
                              0.98)


@pytest.fixture
def crowded():
    """A page whose closest records are all one author's other books, as
    Harry Potter's are on the full catalogue: the per-author limit keeps
    two of them, and the other authors' books lie further down."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
    except psycopg.OperationalError:
        pytest.skip("database not reachable")
    import math

    def at(cos, k):       # a unit vector this close to [1, 0, ...], each in its own direction
        v = [0.0] * 16
        v[0], v[k] = cos, math.sqrt(1 - cos * cos)
        return v

    crowd = ["Lanterns", "Orchards", "Harbours", "Meadows", "Glaciers", "Bridges", "Deserts"]
    records = [("The Page Book", "Crowd Author", at(1.0, 1))]
    records += [(t, "Crowd Author", at(0.79 - 0.01 * j, 2 + j)) for j, t in enumerate(crowd)]
    records += [("Far Book", "Other Writer", at(0.60, 10)),
                ("Farther Book", "Third Writer", at(0.59, 11))]
    with conn:
        conn.execute("TRUNCATE sources RESTART IDENTITY CASCADE")
        sid = conn.execute("INSERT INTO sources (name, base_url) VALUES ('k', 'mysql://k') "
                           "RETURNING id").fetchone()[0]
        ids = []
        for j, (title, author, vector) in enumerate(records):
            wid = conn.execute(
                "INSERT INTO works (source_id, source_record_id, title, authors, "
                "content_hash, items_hash) VALUES (%s, %s, %s, %s, 'c', 'i') RETURNING id",
                (sid, f"K:{j}", title, [author])).fetchone()[0]
            conn.execute(
                "INSERT INTO embeddings (work_id, vector, dimensions, model, "
                "embedder_version, source_hash) VALUES (%s, %s, 16, 'test', 1, 'c')",
                (wid, vector))
            ids.append(wid)
        conn.commit()
    from bookrs.api import vectors
    vectors.CATALOGUE = vectors.CatalogueVectors()
    return ids


class TestAShortPanelLooksDeeper:
    """Windows scaled down: the first reads 4 records, the deep one 5,
    so both hold only the crowd; the deeper one reaches the others."""

    def _windows(self, monkeypatch, deeper):
        from bookrs.api import main
        monkeypatch.setattr(main, "SIMILAR_EDITION_SLACK", 1)
        monkeypatch.setattr(main, "SIMILAR_DEEP", 5)
        monkeypatch.setattr(main, "SIMILAR_DEEPER", deeper)

    def test_without_deeper_windows_the_panel_is_short(self, crowded, client, monkeypatch):
        self._windows(monkeypatch, ())
        body = client.get(f"/works/{crowded[0]}/similar", params={"limit": 3}).json()
        assert [w["title"] for w in body["results"]] == ["Lanterns", "Orchards"]

    def test_a_deeper_window_fills_it_with_other_authors(self, crowded, client, monkeypatch):
        self._windows(monkeypatch, (20,))
        body = client.get(f"/works/{crowded[0]}/similar", params={"limit": 3}).json()
        assert [w["title"] for w in body["results"]] == ["Lanterns", "Orchards", "Far Book"]

    def test_it_stops_at_the_first_window_that_fills_the_panel(self, crowded, client, monkeypatch):
        from bookrs.api import main, queries
        self._windows(monkeypatch, (20, 50))
        depths, real = [], queries.similar_works

        def counting(conn, work_id, limit=10, **kw):
            depths.append(limit)
            return real(conn, work_id, limit=limit, **kw)

        monkeypatch.setattr(main.queries, "similar_works", counting)
        client.get(f"/works/{crowded[0]}/similar", params={"limit": 3})
        assert depths == [4, 5, 20]

    def test_a_window_reaches_past_the_rankers_pool(self, crowded, client, monkeypatch):
        """The ranker reorders only its pool (50 by default, 3 here): a
        deeper window must still return its full depth, or reading deeper
        changes nothing -- what the first version of this did."""
        import dataclasses
        from bookrs.api import queries
        self._windows(monkeypatch, (20,))
        monkeypatch.setattr(queries, "RANK_WEIGHTS",
                            dataclasses.replace(queries.RANK_WEIGHTS, pool=3))
        body = client.get(f"/works/{crowded[0]}/similar", params={"limit": 3}).json()
        assert [w["title"] for w in body["results"]] == ["Lanterns", "Orchards", "Far Book"]

    def test_the_list_beyond_the_pool_is_in_content_order(self, crowded, monkeypatch):
        import dataclasses
        from bookrs.api import queries
        monkeypatch.setattr(queries, "RANK_WEIGHTS",
                            dataclasses.replace(queries.RANK_WEIGHTS, pool=3))
        with psycopg.connect(TEST_DATABASE_URL) as conn:
            got = queries.similar_works(conn, crowded[0], limit=9)
        assert [w.title for w in got] == [
            "Lanterns", "Orchards", "Harbours", "Meadows", "Glaciers", "Bridges", "Deserts",
            "Far Book", "Farther Book"]
