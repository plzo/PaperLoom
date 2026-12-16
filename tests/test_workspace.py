"""Multiple PDF sessions retain independent state when tabbed or side-by-side."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pymupdf as fitz
import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from paperloom.workspace import DocumentWindow


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def window(app):
    host = DocumentWindow()
    host.show()
    app.processEvents()
    yield host
    if host.busy():
        for session in host.sessions():
            session.cancel.set()
        wait_until(app, lambda: not host.busy())
    host.close()
    host.deleteLater()
    app.processEvents()


def wait_until(app, condition, timeout=8):
    end = time.monotonic()+timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("Document action did not finish")


@pytest.fixture
def papers(tmp_path):
    paths=[]
    for title in ("First", "Second", "Third"):
        path=tmp_path/(title+".pdf")
        with fitz.open() as doc:
            for i in range(4):
                page=doc.new_page()
                page.insert_text((50,70),f"{title} paper page {i+1}")
            doc.set_metadata({"title":title})
            doc.save(path)
        paths.append(str(path))
    return paths


def test_multiopen_deduplicates_and_retains_page_zoom_notes(window,app,papers):
    first=window.open_pdf(papers[0])
    second=window.open_pdf(papers[1])
    wait_until(app,lambda:not window.busy())
    assert len(window.sessions())==2
    assert first.path==papers[0] and second.path==papers[1]
    assert first.mode_buttons[1].isChecked() and not first.sidebar.isVisible()
    first.go_page(2)
    first.change_zoom(1)
    first.note_store.add(2,(50,50,150,80),text="first only")
    first.refresh_notes()
    second.go_page(1)
    assert len(second.note_store.list())==0
    assert window.open_pdf(papers[0]) is first
    assert window.active_session is first
    assert first.current==2 and first.zoom==1.15
    assert second.current==1 and second.zoom==1
    assert len(window.sessions())==2


def test_split_move_back_and_close_preserve_other_session(window,app,papers):
    first=window.open_pdf(papers[0])
    second=window.open_pdf(papers[1])
    wait_until(app,lambda:not window.busy())
    first.go_page(2)
    second.go_page(1)
    window.split_button.click()
    app.processEvents()
    assert window.groups[1].isVisible()
    assert window.groups[0].count()==window.groups[1].count()==1
    assert second is window.groups[1].currentWidget()
    assert first.current==2 and second.current==1
    first.go_page(3)
    assert second.current==1  # Different papers do not synchronize navigation.
    window.split_button.click()
    app.processEvents()
    assert not window.groups[1].isVisible() and window.groups[0].count()==2
    assert first.current==3 and second.current==1
    window.close_active()
    assert len(window.sessions())==1 and window.sessions()[0] is first
    assert first.current==3


def test_new_document_can_open_while_another_has_task(window,app,papers):
    first=window.open_pdf(papers[0])
    wait_until(app,lambda:not window.busy())
    first.thread=object()  # Model a running translation; don't create a real network task.
    try:
        second=window.open_pdf(papers[1])
        wait_until(app,lambda:not second.busy())
        assert first in window.sessions() and first.path==papers[0]
        assert second.path==papers[1]
        assert not window.close_tab(window.groups[0],window.groups[0].indexOf(first))
    finally:
        first.thread=None


def test_home_never_replaces_open_document(window,app,papers):
    first=window.open_pdf(papers[0])
    wait_until(app,lambda:not window.busy())
    first.go_page(2)
    window.show_home()
    assert len(window.sessions())==2
    assert first.path==papers[0] and first.current==2
    home=window.active_session
    assert not home.path and home.recent_list.count()>=1
    assert window.open_pdf(papers[0]) is first
    assert first.current==2


def test_last_tab_close_creates_clean_home(window,app,papers):
    first=window.open_pdf(papers[0])
    wait_until(app,lambda:not window.busy())
    assert window.close_tab(window.groups[0],0)
    app.processEvents()
    assert len(window.sessions())==1 and not window.active_session.path


def test_closing_left_side_does_not_strand_right_document(window,app,papers):
    first=window.open_pdf(papers[0])
    second=window.open_pdf(papers[1])
    wait_until(app,lambda:not window.busy())
    window.split_button.click()
    assert window.close_tab(window.groups[0],0)
    app.processEvents()
    assert window.groups[0].currentWidget() is second
    assert not window.groups[1].isVisible()
    assert second.path==papers[1]


def test_keyboard_navigation_targets_focused_side_only(window,app,papers):
    first=window.open_pdf(papers[0])
    second=window.open_pdf(papers[1])
    wait_until(app,lambda:not window.busy())
    window.split_button.click()
    first.go_page(0)
    second.go_page(0)
    first.left.setFocus()
    app.processEvents()
    QTest.keyClick(first.left,Qt.Key.Key_Right)
    app.processEvents()
    assert first.current==1 and second.current==0
    second.left.setFocus()
    app.processEvents()
    QTest.keyClick(second.left,Qt.Key.Key_Right)
    app.processEvents()
    assert first.current==1 and second.current==1


def test_failed_document_can_retry_without_duplicate_tab(window,app,tmp_path):
    path=tmp_path/'later.pdf'
    first=window.open_pdf(str(path))
    wait_until(app,lambda:not window.busy())
    assert not first.path
    with fitz.open() as doc:
        doc.new_page().insert_text((50,70),'Recovered document')
        doc.save(path)
    assert window.open_pdf(str(path)) is first
    wait_until(app,lambda:not window.busy())
    assert first.path==str(path)
    assert len(window.sessions())==1
