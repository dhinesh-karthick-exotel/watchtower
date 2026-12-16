"""Search quality with the REAL embedding model (downloaded once, ~70 MB), plus PDF and Word uploads.

Most questions are worded differently from the documents, which keyword search alone gets wrong.
"""
import io

import pytest

from app import knowledge as K
from app.models import KnowledgeCollection
from tests.conftest import browser, user

pytestmark = pytest.mark.real_model

DOCS = {
    "pricing.md": [
        "Outgoing voice calls are billed per minute at 0.45 INR on the Growth plan and 0.35 INR on Enterprise.",
        "Unused monthly credits do not carry over to the next billing cycle.",
        "Overage beyond the committed volume is charged at 1.2x the plan rate.",
    ],
    "refunds.md": [
        "Refunds for failed recharges are credited back to the original payment method within 7 working days.",
        "Customers can raise a billing dispute within 30 days of the invoice date through their CSM.",
    ],
    "api-limits.md": [
        "The v2 Voice API allows up to 200 concurrent calls per account; v1 keys are limited to 20.",
        "Requests above the rate limit receive HTTP 429 and should be retried with exponential backoff.",
    ],
    "compliance.md": [
        "All promotional SMS in India must use a DLT-registered sender header and template.",
        "Call recordings are kept for 90 days by default and can be extended to 1 year on request.",
        "KYC documents required: GST certificate, PAN card of the company, and an authorised signatory ID.",
    ],
    "onboarding.md": [
        "Number porting from another operator usually takes 5 to 7 business days after documents are verified.",
        "A new account gets a dedicated onboarding manager for the first 30 days.",
        "Virtual numbers can be activated the same day once KYC is approved.",
    ],
    "support.md": [
        "P1 incidents (complete outage) have a 15 minute response SLA, 24x7.",
        "P3 tickets such as feature questions are answered within 1 business day.",
    ],
}

# (question, the passage it must find: a phrase from it)
QUESTIONS = [
    ("How long until a customer gets their money back for a failed top-up?", "within 7 working days"),
    ("What is the per-minute price for enterprise customers?", "0.35 INR on Enterprise"),
    ("Do leftover credits roll over into next month?", "do not carry over"),
    ("How many simultaneous calls can I make with the new API?", "200 concurrent calls"),
    ("What happens if we send too many requests too quickly?", "HTTP 429"),
    ("Which paperwork does a company need to submit for verification?", "GST certificate"),
    ("How long do you store recorded conversations?", "kept for 90 days"),
    ("How quickly do you respond when everything is down?", "15 minute response"),
    ("Time needed to move our existing phone numbers to you?", "5 to 7 business days"),
    ("What do we pay if usage exceeds the commitment?", "1.2x the plan rate"),
    ("Rules for marketing text messages in India", "DLT-registered"),
    ("Can the customer contest an invoice, and until when?", "within 30 days of the invoice"),
    ("When can a new virtual number go live?", "activated the same day"),
    ("Who helps a new customer get started?", "dedicated onboarding manager"),
    # Held out: written after the thresholds were set.
    ("Growth plan call rate", "0.45 INR on the Growth plan"),
    ("Is there a cap on parallel calls for old API keys?", "v1 keys are limited to 20"),
    ("Retention period for call audio and can it be longer?", "extended to 1 year"),
    ("Response time for a minor product question", "within 1 business day"),
    ("Documents for company onboarding verification", "PAN card"),
    ("Customer says recharge failed, when is the amount returned?", "within 7 working days"),
    ("What should our code do after a rate limit error?", "exponential backoff"),
    ("How fast can we port numbers from Airtel?", "5 to 7 business days"),
]

UNRELATED = ["What is the capital of Australia?", "Recipe for chocolate cake", "Kubernetes pod autoscaling",
             "Who won the cricket world cup?", "How do I reset my laptop password?"]


@pytest.fixture
def collection(app):
    with app.state.Session() as db:
        c = KnowledgeCollection(owner_id=user(app, "asha@example.com").id, name="Product docs")
        db.add(c)
        db.commit()
        for name, paras in DOCS.items():
            K.store_source(db, c.id, "upload", name, name, "\n\n".join(paras))
        return c.id


def ask(app, col, q, k=3):
    with app.state.Session() as db:
        return K.search(db, user(app, "asha@example.com").id, [col], q, k=k)


def test_meaning_search_finds_reworded_questions(app, collection):
    # Docs are short, so each file is one chunk; check the right file and passage come first.
    top1 = sum(1 for q, want in QUESTIONS if (h := ask(app, collection, q)) and want in h[0]["text"])
    top3 = sum(1 for q, want in QUESTIONS if any(want in h["text"] for h in ask(app, collection, q)))
    print(f"top-1 {top1}/{len(QUESTIONS)}, top-3 {top3}/{len(QUESTIONS)}")
    assert top1 >= len(QUESTIONS) - 1 and top3 == len(QUESTIONS)


def test_unrelated_questions_find_nothing(app, collection):
    for q in UNRELATED:
        assert ask(app, collection, q) == [], q


def test_exact_terms_still_win(app, collection):
    assert "DLT-registered" in ask(app, collection, "DLT")[0]["text"]
    assert "HTTP 429" in ask(app, collection, "429")[0]["text"]


def minimal_pdf(pages: list[str]) -> bytes:
    """A tiny valid PDF with one line of text per page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for text in pages:
        stream = f"BT /F1 12 Tf 50 700 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream.decode()}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objs)} 0 R "
                    f"/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n{o}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


def test_pdf_and_word_uploads_are_searchable_with_page_citations(app):
    import docx
    c = browser(app, "asha@example.com")
    col = int(c.post("/knowledge", data={"name": "Contracts"}, follow_redirects=False)
              .headers["location"].rsplit("/", 1)[1])
    pdf = minimal_pdf(["Master services agreement for Acme Corp.",
                       "Either party may terminate with 60 days written notice."])
    assert c.post(f"/knowledge/{col}/upload", files={"file": ("msa.pdf", pdf, "application/pdf")},
                  follow_redirects=False).status_code == 303
    d = docx.Document()
    d.add_paragraph("Escalation matrix")
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "Level 2", "Head of Support, within 4 hours"
    buf = io.BytesIO()
    d.save(buf)
    assert c.post(f"/knowledge/{col}/upload", files={"file": ("escalation.docx", buf.getvalue(),
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
                  follow_redirects=False).status_code == 303

    hit = ask(app, col, "How much notice is needed to end the contract?", k=1)[0]
    assert "60 days" in hit["text"] and hit["source_title"] == "msa.pdf (page 2)"
    hit = ask(app, col, "Who handles a level two escalation?", k=1)[0]
    assert "Head of Support" in hit["text"] and hit["source_title"] == "escalation.docx"

    bad = c.post(f"/knowledge/{col}/upload", files={"file": ("broken.pdf", b"not a pdf", "application/pdf")})
    assert "Could not read broken.pdf" in bad.text


def test_files_saved_while_model_was_down_get_meaning_search_later(app):
    from app import embeddings
    from app.models import KnowledgeChunk
    from tests.conftest import NoModel
    real = embeddings.get()
    with app.state.Session() as db:
        c = KnowledgeCollection(owner_id=user(app, "asha@example.com").id, name="Late")
        db.add(c)
        db.commit()
        embeddings.use(NoModel())
        try:
            K.store_source(db, c.id, "upload", "refunds.md", "refunds.md", "\n\n".join(DOCS["refunds.md"]))
        finally:
            embeddings.use(real)
        col = c.id
    assert "within 7 working days" in ask(app, col, "When does a customer get money back for a failed top-up?")[0]["text"]
    with app.state.Session() as db:
        assert all(ch.embedding for ch in db.query(KnowledgeChunk).all())


def test_refresh_reuses_vectors_for_unchanged_text_and_queries_are_cached(app):
    from app import embeddings

    class Counting:
        def __init__(self, real):
            self.real, self.name, self.passages_done, self.queries_done = real, real.name, 0, 0

        def passages(self, texts):
            self.passages_done += len(texts)
            return self.real.passages(texts)

        def query(self, text):
            self.queries_done += 1
            return self.real.query(text)

    real = embeddings.get()
    counting = Counting(real)
    embeddings.use(counting)
    try:
        with app.state.Session() as db:
            c = KnowledgeCollection(owner_id=user(app, "asha@example.com").id, name="Cache")
            db.add(c)
            db.commit()
            paras = ["Paragraph about pricing " + "x " * 500, "Paragraph about refunds " + "y " * 500]
            src = K.store_source(db, c.id, "url", "Doc", "https://docs.example.com/a", "\n\n".join(paras))
            first = counting.passages_done
            K.store_source(db, c.id, "url", "Doc", src.uri, "\n\n".join([paras[0], "Changed refunds text"]), src)
            assert counting.passages_done - first == 1  # only the changed piece was embedded again
            col = c.id
        for _ in range(3):
            ask(app, col, "Refund timing question for cache test")
        assert counting.queries_done == 1
    finally:
        embeddings.use(real)
