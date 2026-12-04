"""Offscreen dedicated Pb composition flow, synthetic sources only."""
import time
import pytest
from gui_support import require_gui
require_gui()
from PySide6 import QtCore, QtWidgets
from test_gui_steps import app, settle, make_window
from idtims_app.widgets.pb_reduction import PbReductionDialog
from test_pbcomp_workflow import setup


def wait(dialog):
    deadline=time.monotonic()+10
    while dialog._workers and time.monotonic()<deadline:
        settle(1);time.sleep(.005)
    settle()
    assert not dialog._workers


@pytest.mark.parametrize('size',[(1024,640),(1440,900)])
def test_pb_dialog_reduce_preview_publish_and_invalidate(app,tmp_path,size):
    server,client,workflow=setup()
    dialog=PbReductionDialog(client=client,workflow=workflow,directory=tmp_path)
    dialog._set_choices([server.choice]);dialog.resize(*size);dialog.show();settle()
    assert dialog.spikes.count()==1 and not dialog.confirm.isChecked()
    assert not dialog.reduce_button.isEnabled()
    dialog.confirm.setChecked(True)
    assert dialog.reduce_button.isEnabled()
    dialog._reduce();wait(dialog)
    assert dialog.review.rowCount()==1
    assert dialog.preview_button.isEnabled()
    assert dialog.qc.item(0,6).text()=='Synthetic QC'
    assert dialog.export_button.isEnabled()
    dialog._preview();wait(dialog)
    assert dialog.publish_current.isEnabled()
    assert 'Measured sources:' in dialog.preview_text.toPlainText()
    assert 'source_ratio_revisions' not in dialog.preview_text.toPlainText()
    dialog.legacy.setChecked(True)
    assert not dialog.publish_current.isEnabled() and not dialog.export_button.isEnabled()
    dialog._reduce();wait(dialog);dialog._preview();wait(dialog)
    dialog._publish(True);wait(dialog)
    assert 'done' in dialog.status.text() and len(server.compositions)==1
    assert dialog.minimumSizeHint().width()<=size[0]
    dialog.grab().save(str(tmp_path/f'pb-composition-{size[0]}.png'))
    dialog.close();settle()


def test_pb_workflow_is_separate_from_upb_document(make_window):
    window=make_window()
    before=window.session
    dialog=window.open_pb_composition()
    assert window.session is before
    assert dialog.windowTitle()=='Pb composition'
    dialog.close()


def test_gui_pinned_revision_load(app,tmp_path):
    server,client,workflow=setup();r=workflow.records[0]
    dialog=PbReductionDialog(client=client,directory=tmp_path)
    dialog.target_kind.setCurrentIndex(2);dialog.target.setText(r['revision_id']);dialog.source_hash.setText(r['content_hash'])
    dialog._load_online();wait(dialog)
    assert dialog.workflow.records[0]['revision_id']==r['revision_id']
    dialog.close()


def test_name_based_sample_and_fraction_browsing(app,tmp_path):
    server,client,workflow=setup()
    dialog=PbReductionDialog(client=client,directory=tmp_path)
    dialog.sample_search.setText('Synthetic');dialog._search_samples();wait(dialog)
    # The sample-loaded callback schedules the fraction read after its worker finishes.
    wait(dialog)
    assert dialog.sample_choices.currentText()=='Synthetic S1'
    assert dialog.fraction_choices.count()==2
    dialog.fraction_choices.setCurrentIndex(1);dialog._load_selected();wait(dialog)
    assert len(dialog.workflow.records)==1
    assert 'Synthetic S1' in dialog.loaded.toPlainText()
    assert workflow.records[0]['content_hash'] not in dialog.loaded.toPlainText()
    dialog.close()
