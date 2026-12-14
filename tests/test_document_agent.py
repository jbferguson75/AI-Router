from pathlib import Path
import time

from docx import Document
from openpyxl import Workbook
from pptx import Presentation
from pypdf import PdfWriter
import pytest

from agent_store import AgentStore
from agent_worker import process_next
from document_agent import (
    DOCUMENT_KIND, DocumentHistory, DocumentOrganizer, copy_temp, document_settings, held_source, plan_move,
)
from document_readers import document_sample


def setup_organizer(tmp_path, *, automatic=True, nested=False):
    source = (tmp_path / "incoming").resolve()
    source.mkdir()
    output = (source if nested else source.parent) / "organized"
    settings = document_settings(
        str(source), str(output), "Invoices\nReceipts\nUncategorized", "Projects/Active",
        "filename | invoice | Invoices\ntext | customer receipt | Receipts", "Uncategorized", automatic,
    )
    store = AgentStore(tmp_path / "agents.sqlite3")
    agent_id = store.create_agent(DOCUMENT_KIND, "Documents", settings)
    organizer = DocumentOrganizer(store)
    return store, agent_id, organizer, source, output


def scan(store, agent_id, organizer, monkeypatch):
    with monkeypatch.context() as tick:
        tick.setattr("document_agent.time.time", lambda now=time.time(): now + 10)
        store.enqueue(agent_id, organizer.scan(store.get_agent(agent_id)))


def next_job(store, agent_id, organizer):
    return process_next(store, {DOCUMENT_KIND: organizer}, [agent_id])


def test_moves_organized_documents_once_and_leaves_exempt_folders_alone(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path, nested=True)
    paths = {
        "invoice-2026.txt": "Vendor invoice",
        "memo.md": "A customer receipt for the shipment",
        "notes.csv": "",
        "Projects/Active/Team/active.txt": "Do not move",
        "organized/Invoices/existing.txt": "Already organized",
        "~$draft.docx": "Office temporary file",
    }
    for name, data in paths.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    assert store.counts(agent_id) == {"done": 3}, store.jobs(agent_id, ("queued", "failed"))
    for name, category in (
        ("invoice-2026.txt", "Invoices"), ("memo.md", "Receipts"), ("notes.csv", "Uncategorized"),
    ):
        assert (output / category / name).read_bytes() == paths[name].encode()
        assert not (source / name).exists()
    for name in ("Projects/Active/Team/active.txt", "organized/Invoices/existing.txt", "~$draft.docx"):
        assert (source / name).read_text() == paths[name]
    scan(store, agent_id, organizer, monkeypatch)
    assert not next_job(store, agent_id, organizer)


def test_preview_and_collision_preserve_both_versions(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path, automatic=False)
    incoming = source / "invoice.txt"
    incoming.write_text("New document")
    destination = output / "Invoices" / incoming.name
    destination.parent.mkdir(parents=True)
    destination.write_text("Existing document")
    scan(store, agent_id, organizer, monkeypatch)
    assert next_job(store, agent_id, organizer)
    job, = store.jobs(agent_id, ("review",))
    assert incoming.is_file()
    settings = store.get_agent(agent_id)["settings"]
    result = plan_move(settings, job, job["result"], "Invoices")
    assert Path(result["destination"]).name.startswith("invoice--")
    store.transition(job["id"], "review", "queued", result)
    while next_job(store, agent_id, organizer):
        pass
    assert not incoming.exists()
    assert Path(result["destination"]).read_text() == "New document"
    assert destination.read_text() == "Existing document"


def test_an_interrupted_move_resumes_and_conserves_the_verified_document(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path)
    incoming = source / "invoice.txt"
    incoming.write_text("Invoice")
    scan(store, agent_id, organizer, monkeypatch)
    assert next_job(store, agent_id, organizer)
    job, = store.jobs(agent_id, ("queued",))
    stage = copy_temp(output / "Invoices" / incoming.name, job)
    stage.parent.mkdir(parents=True)
    stage.write_text("incomplete")
    assert next_job(store, agent_id, organizer)
    assert not stage.exists()
    assert incoming.exists()
    job = store.claim([agent_id])
    held = held_source(incoming, job)
    incoming.rename(held)
    store.recover()
    assert next_job(store, agent_id, organizer)
    assert not held.exists() and not incoming.exists()
    assert (output / "Invoices" / incoming.name).read_text() == "Invoice"
    assert store.counts(agent_id) == {"done": 1}


def test_corrupted_destination_restores_source_after_interruption(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path)
    incoming = source / "invoice.txt"
    incoming.write_text("Invoice")
    scan(store, agent_id, organizer, monkeypatch)
    assert next_job(store, agent_id, organizer)
    assert next_job(store, agent_id, organizer)
    job = store.claim([agent_id])
    held = held_source(incoming, job)
    incoming.rename(held)
    (output / "Invoices" / incoming.name).write_text("externally modified")
    store.recover()
    assert next_job(store, agent_id, organizer)
    assert incoming.read_text() == "Invoice"
    assert not held.exists()
    queued, = store.jobs(agent_id, ("queued",))
    assert "could not be verified" in queued["error"]


def test_real_office_and_pdf_readers(tmp_path):
    word = tmp_path / "document.docx"
    doc = Document()
    doc.add_paragraph("Customer receipt")
    doc.save(word)
    assert "Customer receipt" in document_sample(word, word.stat().st_size)

    slides = tmp_path / "presentation.pptx"
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[0])
    slide.shapes.title.text = "Example presentation"
    deck.save(slides)
    assert "Example presentation" in document_sample(slides, slides.stat().st_size)

    sheet = tmp_path / "budget.xlsx"
    workbook = Workbook()
    workbook.active.append(["An invoice"])
    workbook.save(sheet)
    workbook.close()
    assert "An invoice" in document_sample(sheet, sheet.stat().st_size)

    pdf = tmp_path / "scanned.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf)
    assert document_sample(pdf, pdf.stat().st_size) == ""


def test_validate_exemptions_categories_and_roots(tmp_path):
    source = tmp_path / "incoming"
    source.mkdir()
    with pytest.raises(ValueError, match="exempt subfolders"):
        document_settings(str(source), str(tmp_path / "organized"), "Invoices", "../elsewhere", "", "", True)
    with pytest.raises(ValueError, match="organized folder"):
        document_settings(str(source), str(source), "Invoices", "", "", "", True)
    with pytest.raises(ValueError, match="configured category"):
        document_settings(str(source), str(tmp_path / "organized"), "Invoices", "",
                          "filename | file | ../other", "", True)


def test_undo_recovers_a_staged_restore_without_reorganizing_it(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path)
    incoming = source / "invoice.txt"
    incoming.write_text("Invoice")
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    original_move, = store.jobs(agent_id, ("done",))
    history = DocumentHistory(store)
    history.request_undo(agent_id, original_move)
    history.request_undo(agent_id, original_move)
    assert history.undo_statuses(agent_id) == {original_move["id"]: "queued"}

    # Leave the restored copy in place while restarting the removal phase.
    assert next_job(store, agent_id, organizer)
    assert next_job(store, agent_id, organizer)
    interrupted = store.claim([agent_id])
    assert interrupted["result"]["copied"]
    store.recover()
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    assert history.undo_statuses(agent_id) == {original_move["id"]: "done"}
    assert incoming.read_text() == "Invoice"
    assert not (output / "Invoices" / incoming.name).exists()
    scan(store, agent_id, organizer, monkeypatch)
    assert not next_job(store, agent_id, organizer)

    incoming.write_text("Revised invoice")
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    assert not incoming.exists()
    assert (output / "Invoices" / incoming.name).read_text() == "Revised invoice"


@pytest.mark.parametrize("conflict", ("original exists", "organized file changed"))
def test_undo_preserves_files_when_it_cannot_restore(tmp_path, monkeypatch, conflict):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path)
    incoming = source / "invoice.txt"
    incoming.write_text("Invoice")
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    move, = store.jobs(agent_id, ("done",))
    destination = output / "Invoices" / incoming.name
    if conflict == "original exists":
        incoming.write_text("New original")
    else:
        destination.write_text("Modified organized file")
    DocumentHistory(store).request_undo(agent_id, move)
    assert next_job(store, agent_id, organizer)
    undo, = store.jobs(agent_id, ("queued",))
    assert undo["error"]
    if conflict == "original exists":
        assert incoming.read_text() == "New original"
        assert destination.read_text() == "Invoice"
    else:
        assert not incoming.exists()
        assert destination.read_text() == "Modified organized file"


def test_scanned_pdf_uses_ocr_text_for_filing_rules(tmp_path, monkeypatch):
    store, agent_id, organizer, source, output = setup_organizer(tmp_path)
    settings = store.get_agent(agent_id)["settings"] | {"ocr": True}
    store.update_agent(agent_id, True, settings)
    incoming = source / "scan.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(incoming)
    payload = incoming.read_bytes()
    calls = []

    def recognize(path, limit):
        calls.append((path, limit))
        return "Customer receipt"

    monkeypatch.setattr("document_readers.read_scanned_pdf", recognize)
    scan(store, agent_id, organizer, monkeypatch)
    while next_job(store, agent_id, organizer):
        pass
    assert len(calls) == 1 and calls[0][0] == incoming
    assert not incoming.exists()
    assert (output / "Receipts" / incoming.name).read_bytes() == payload
