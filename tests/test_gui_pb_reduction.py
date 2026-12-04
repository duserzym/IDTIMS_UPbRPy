"""Offscreen dedicated Pb composition flow, synthetic sources only."""
import time
import pytest
from gui_support import require_gui
require_gui()
from PySide6 import QtCore, QtGui, QtWidgets
from test_gui_steps import app, settle, make_window
from idtims_app.widgets.pb_reduction import PbReductionDialog
from test_pbcomp_workflow import setup


def wait(dialog):
    deadline=time.monotonic()+10
    while dialog._workers and time.monotonic()<deadline:
        settle(1);time.sleep(.005)
    settle()
    assert not dialog._workers


@pytest.mark.parametrize('size',[(1024,640),(1280,800),(1440,900)])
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
    assert dialog.next_button.isEnabled()
    assert dialog.tabs.count() == 4 and dialog.review_tabs.count() == 3
    assert 'Synthetic QC' in dialog.qc.item(0,6).text()
    assert dialog.export_button.isEnabled()
    dialog.tabs.setCurrentIndex(3);wait(dialog)
    assert dialog.publish_current.isEnabled()
    assert 'Source measured ratios' in dialog.preview_text.toPlainText()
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
    assert 'Synthetic S1' in dialog.loaded.text()
    assert workflow.records[0]['content_hash'] not in dialog.loaded.text()
    dialog.close()


def reduced_dialog(tmp_path):
    server, client, workflow = setup()
    # Display metadata are not part of immutable scientific evidence.
    for r in server.ratios.values():
        r['files'] = {role: server.files[r[role]['file_id']] for role in ('ic', 'ds')}
    workflow.load_online(client, pins=workflow.records)
    dialog = PbReductionDialog(client=client, workflow=workflow, directory=tmp_path)
    dialog._set_choices([server.choice])
    dialog.show(); settle()
    dialog.confirm.setChecked(True)
    dialog._reduce(); wait(dialog)
    return server, client, workflow, dialog


def test_relative_se_display_keeps_four_figures_and_scientific_precision(app, tmp_path):
    from idtims_app.pb_export import export_tables
    from idtims_app.widgets.pb_reduction import RATIOS

    _, _, workflow, dialog = reduced_dialog(tmp_path)
    project = tmp_path / 'precision.idtims-pb.json'
    output = tmp_path / 'precision.csv'
    sidecar = tmp_path / 'precision.settings.csv'
    workflow.save(project)
    export_tables(workflow, output)
    before = [path.read_bytes() for path in (project, output, sidecar)]
    fingerprint = workflow.fingerprint()
    try:
        dialog._show_review(advance=False)
        for row, role in enumerate(('ic', 'ds')):
            for column, ratio in enumerate(RATIOS, 1):
                se = workflow.records[0][role]['se_pct'][ratio]
                assert se == (.01 if column <= 3 else .01 * 2**.5)
                expected = '0.01000%' if column <= 3 else '0.01414%'
                item = dialog.inputs.item(row, column)
                assert item.text().split(' ± ')[1] == expected
                assert item.toolTip() == f'{item.text()} (1σ relative %SE)'
                assert item.textAlignment() & QtCore.Qt.AlignmentFlag.AlignRight
        # Copy is an explicit full-precision scientific copy, rather than a display copy.
        dialog.inputs.selectAll()
        dialog._copy_table(dialog.inputs)
        copied = QtWidgets.QApplication.clipboard().text()
        assert f'{.01 * 2**.5!r}% (1σ relative %SE)' in copied
        workflow.save(project)
        export_tables(workflow, output)
        assert [path.read_bytes() for path in (project, output, sidecar)] == before
        assert workflow.fingerprint() == fingerprint
    finally:
        dialog.close()


@pytest.mark.parametrize('dispersion, expected', [(0., '0.000'), (.01, '0.01000'),
                                                 (.01 * 2**.5, '0.01414'), (1e-8, '1.000e-08')])
def test_publication_relative_dispersion_uses_same_figures(app, dispersion, expected):
    from copy import deepcopy
    from idtims_app.widgets.pb_reduction import publication_summary

    _, client, workflow = setup()
    drafts = workflow.preview(client)
    drafts[0]['body']['diagnostics'].update(MSWD=1., n=2, overdispersion_rel=dispersion)
    before = deepcopy(drafts)
    summary = publication_summary(drafts, workflow.records)
    assert f'relative overdispersion = {expected}</p>' in summary
    assert drafts == before


@pytest.mark.parametrize('size', [(1280, 800), (1440, 900)])
def test_review_input_qc_and_precision_fit(app, tmp_path, size):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    dialog.resize(*size); settle(10)
    assert (dialog.width(), dialog.height()) == size
    assert dialog.inputs.rowCount() == 2 and dialog.inputs.columnCount() == 8
    assert '1σ relative %SE' in dialog.inputs.item(0, 1).toolTip()
    assert dialog.inputs.item(0, 7).text() == '5 / 4 / 2'
    assert workflow.spike['content_hash'][:8] in dialog.context.text()
    assert 'Hamelin linear (2025)' in dialog.context.text()
    assert 'Online UPbDB' in dialog.context.text()
    assert '4 warnings' in dialog.review.item(0, 10).text()
    assert 'ready' in dialog.status.text() and 'Working' not in dialog.status.text()
    for table in (dialog.review, dialog.inputs):
        assert not table.verticalHeader().isVisible()
        assert table.horizontalHeader().length() <= table.viewport().width()
        assert table.horizontalScrollBar().maximum() == 0
    # All output numeric text fits its column without relying on hidden scrollbars.
    for column in range(3, 10):
        item = dialog.review.item(0, column)
        metrics = QtGui.QFontMetrics(item.font())
        assert max(metrics.horizontalAdvance(line) for line in item.text().splitlines()) < dialog.review.columnWidth(column) - 4
        assert item.textAlignment() & QtCore.Qt.AlignmentFlag.AlignRight
    dialog.review.selectRow(0)
    dialog._copy_table(dialog.review)
    assert repr(float(workflow.results[0].ratios[0])) in QtWidgets.QApplication.clipboard().text()
    dialog._review_clicked(0, 10); settle(10)
    assert dialog.review_tabs.currentIndex() == 1
    assert dialog.qc.item(0, 2).text() == 'ic.xlsx'
    assert dialog.qc.item(0, 3).text() == '2 / 5 (40%)'
    assert dialog.qc.item(0, 4).text() == '1 / 1 / 1'
    assert '2 runs across 1 fraction · 4 warnings' == dialog.status.text()
    assert dialog.qc.horizontalHeader().length() <= dialog.qc.viewport().width()
    dialog.close()


def test_automatic_preview_provenance_and_stale_publish_guard(app, tmp_path):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    text = dialog.preview_text.toPlainText()
    for expected in ('Source measured ratios', workflow.records[0]['content_hash'][:8], 'current', '2026-12-04',
                     'Synthetic', 'ic.xlsx (2/5 cycles kept)', 'ds.xlsx', workflow.spike['content_hash'][:8],
                     '3×3 1σ absolute covariance matrix attached', 'Alternate covariance: included',
                     '2σ abs', 'Standard (2025)', 'Hamelin linear (2025)', 'Current composition: none selected'):
        assert expected in text
    assert dialog.qc_banner.isVisible() and 'Low retention' in dialog.qc_banner.text()
    assert 'hamelin_linear_2025' not in text
    assert dialog.publish_current.isEnabled()
    assert not dialog.retry.isVisible()
    dialog.legacy.setChecked(True)
    assert not dialog.publish_current.isEnabled() and not dialog.publish_draft.isEnabled()
    dialog._publish(True)
    assert not server.compositions
    assert 'Recalculate' in dialog.status.text()
    assert dialog.preview_notice.isVisible()
    dialog.recalculate.click(); wait(dialog); wait(dialog)
    assert dialog.tabs.currentIndex() == 3 and dialog.publish_current.isEnabled()
    assert 'Legacy' in dialog.preview_text.toPlainText()
    dialog._publish(True); wait(dialog)
    assert len(server.compositions) == 1 and not dialog.publish_current.isEnabled()
    dialog.tabs.setCurrentIndex(2); dialog.tabs.setCurrentIndex(3); wait(dialog)
    assert 'Will replace current: rev' in dialog.preview_text.toPlainText()
    assert 'Before → after' in dialog.preview_text.toPlainText()
    assert next(iter(server.compositions.values()))['content_hash'][:8] in dialog.preview_text.toPlainText()
    dialog.close()


def test_retry_is_scoped_to_pending_uploads(app, tmp_path):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    server.offline = True
    dialog._publish(False); wait(dialog)
    assert dialog.retry.isVisible() and '1 upload waiting' in dialog.retry_label.text()
    server.offline = False
    dialog.retry.click(); wait(dialog)
    assert not dialog.retry.isVisible() and len(server.compositions) == 1
    # Terminal conflicts are actionable review notices, not futile retry buttons.
    import json
    path = next(dialog.outbox.directory.rglob('*.json'))
    item = json.loads(path.read_text()); item.update(state='conflict', error='Synthetic conflict')
    path.write_text(json.dumps(item)); dialog._update_actions()
    assert dialog.retry_banner.isVisible() and not dialog.retry.isVisible()
    assert 'needs review' in dialog.retry_label.text()
    dialog.close()


def test_load_defaults_history_and_footer_gates(app, tmp_path):
    server, client, workflow = setup()
    older = server.seed(client, sample_id=workflow.records[0]['sample_id'])
    older['is_current'] = False
    dialog = PbReductionDialog(client=client, directory=tmp_path)
    dialog.show(); settle()
    assert not dialog.save_button.isEnabled() and not dialog.export_button.isEnabled()
    assert not dialog.sync_button.isVisible() and not dialog.close_button.isDefault()
    dialog.sample_search.setText('Synthetic')
    dialog.sample_search.returnPressed.emit(); wait(dialog); wait(dialog)
    assert dialog.sources.rowCount() == 1 and len(dialog._checked_sources()) == 1
    assert '1 Pb fraction' not in dialog.status.text()  # Two distinct fractions exist.
    dialog.advanced_toggle.setChecked(True); wait(dialog)
    assert dialog.sources.rowCount() == 2 and len(dialog._checked_sources()) == 1
    dialog._load_selected(); wait(dialog)
    assert dialog.tabs.currentIndex() == 1 and dialog.save_button.isEnabled()
    assert not dialog.export_button.isEnabled()
    assert dialog.sources.item(0, 6).text() == 'Loaded'
    assert dialog.sources.item(0, 4).text() == '2 / 2'
    dialog.close()


def test_combine_from_review_checks_subset_and_same_sample(app, tmp_path):
    server, client, workflow = setup()
    second = server.seed(client, sample_id=workflow.records[0]['sample_id'])
    third = server.seed(client)
    workflow.load_online(client, pins=[workflow.records[0], second, third])
    dialog = PbReductionDialog(client=client, workflow=workflow, directory=tmp_path)
    dialog._set_choices([server.choice]); dialog.show(); settle()
    dialog.confirm.setChecked(True); dialog._reduce(); wait(dialog)
    assert not dialog.combine_selected.isEnabled()
    for i in (0, 2):
        dialog.review.item(i, 0).setCheckState(QtCore.Qt.CheckState.Checked)
    assert not dialog.combine_selected.isEnabled()  # Different sample UUIDs.
    dialog.review.item(2, 0).setCheckState(QtCore.Qt.CheckState.Unchecked)
    dialog.review.item(1, 0).setCheckState(QtCore.Qt.CheckState.Checked)
    assert dialog.combine_selected.isEnabled()
    dialog.combine_selected.click(); wait(dialog)
    assert workflow.combined_indices == [0, 1] and dialog.review.rowCount() == 4
    assert dialog.review.item(3, 2).text() == 'Combined (2)'
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    assert 'Combined (2)' in dialog.preview_text.toPlainText()
    assert len(workflow.drafts) == 1 and len(workflow.drafts[0]['body']['source_ratio_revisions']) == 2
    dialog.review.item(1, 0).setCheckState(QtCore.Qt.CheckState.Unchecked)
    assert not dialog.publish_current.isEnabled()
    dialog.close()


def test_failed_preview_stays_disabled_and_does_not_retry_in_a_loop(app, tmp_path):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    server.offline = True
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    calls = len(server.calls); settle(30)
    assert len(server.calls) == calls and not dialog.publish_current.isEnabled()
    assert 'Synthetic offline' in dialog.preview_notice_text.text()
    server.offline = False
    dialog.tabs.setCurrentIndex(2); dialog.tabs.setCurrentIndex(3); wait(dialog)
    assert dialog.publish_current.isEnabled()
    dialog.close()


def test_html_metadata_cannot_change_preview_markup(app, tmp_path):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    r = workflow.records[0]
    for record in (r, server.ratios[r['revision_id']]):
        record['sample_name'] = '<img src=x> & Sample'
        record['files']['ic']['original_name'] = '<b>ic.xlsx</b>'
    dialog._reduce(); wait(dialog)
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    text = dialog.preview_text.toPlainText()
    assert '<img src=x> & Sample' in text and '<b>ic.xlsx</b>' in text
    dialog.close()


def test_many_fractions_keep_scroll_vertical_and_inputs_follow_selection(app, tmp_path):
    server, client, workflow = setup()
    pins = [workflow.records[0]]
    for i in range(30):
        r = server.seed(client, sample_id=workflow.records[0]['sample_id'])
        r['sample_name'] = 'Synthetic sample with a realistic longer name'
        r['fraction_name'] = f'l{i+4}'
        pins.append(r)
    workflow.load_online(client, pins=pins)
    dialog = PbReductionDialog(client=client, workflow=workflow, directory=tmp_path)
    dialog._set_choices([server.choice]); dialog.resize(1280, 800); dialog.show(); settle()
    dialog.confirm.setChecked(True); dialog._reduce(); wait(dialog)
    assert dialog.review.rowCount() == 31 and dialog.qc.rowCount() == 62
    assert dialog.review.verticalScrollBar().maximum() > 0
    assert dialog.review.horizontalScrollBar().maximum() == 0
    dialog.review.selectRow(30); settle()
    assert 'l33' in dialog.input_title.text()
    assert 'realistic longer name' in dialog.review.item(30, 1).toolTip()
    dialog._go_qc(); settle(10)
    assert dialog.qc.horizontalScrollBar().maximum() == 0
    dialog.close()


def test_offline_load_save_and_review_without_network(app, tmp_path, monkeypatch):
    from test_pbcomp_workflow import export_file
    path, _ = export_file(tmp_path)
    _, client, workflow = setup(); workflow.load_offline(path)
    dialog = PbReductionDialog(client=client, workflow=workflow, directory=tmp_path)
    dialog.show(); settle()
    assert dialog.sync_button.isVisible() and dialog.save_button.isEnabled()
    target = tmp_path / 'unreduced.idtims-pb.json'
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getSaveFileName', lambda *a: (str(target), ''))
    dialog._save(); wait(dialog)
    assert target.exists()
    dialog.confirm.setChecked(True); dialog._reduce(); wait(dialog)
    assert dialog.export_button.isEnabled() and dialog.inputs.rowCount() == 2
    assert 'Offline filament export' in dialog.context.text()
    dialog.tabs.setCurrentIndex(3); wait(dialog)
    assert not dialog.publish_current.isEnabled()
    dialog.close()


def test_open_project_replaces_old_selection_and_restores_combination_subset(app, tmp_path, monkeypatch):
    server, client, workflow, dialog = reduced_dialog(tmp_path)
    second = server.seed(client, sample_id=workflow.records[0]['sample_id'])
    third = server.seed(client, sample_id=workflow.records[0]['sample_id'])
    from idtims_app.pb_reduction import CompositionWorkflow
    restored = CompositionWorkflow()
    restored.load_online(client, pins=[workflow.records[0], second, third])
    restored.confirm_spike(server.choice)
    restored.settings.update(combine=True, combine_indices=[1, 2])
    restored.reduce()
    path = tmp_path / 'subset.idtims-pb.json'; restored.save(path)
    dialog.review.item(0, 0).setCheckState(QtCore.Qt.CheckState.Checked)
    monkeypatch.setattr(QtWidgets.QFileDialog, 'getOpenFileName', lambda *a: (str(path), ''))
    dialog._open_project(); wait(dialog)
    assert dialog._checked_fractions() == [1, 2]
    assert dialog.workflow.combined_indices == [1, 2]
    assert dialog.review.rowCount() == 4 and '3 fractions loaded' in dialog.loaded.text()
    dialog.close()


def test_double_click_loads_that_revision_rather_than_other_checked_rows(app, tmp_path):
    server, client, workflow = setup()
    historical = server.seed(client, sample_id=workflow.records[0]['sample_id'])
    historical['is_current'] = False
    dialog = PbReductionDialog(client=client, directory=tmp_path)
    dialog.show(); settle()
    dialog.sample_search.setText('Synthetic'); dialog._search_samples(); wait(dialog)
    dialog.advanced_toggle.setChecked(True); wait(dialog)
    assert len(dialog._checked_sources()) == 1
    dialog.sources.cellDoubleClicked.emit(1, 1); wait(dialog)
    assert len(dialog.workflow.records) == 1
    assert dialog.workflow.records[0]['revision_id'] == historical['revision_id']
    assert not dialog.historical.isChecked()  # Loading a pin does not silently authorize promotion.
    dialog.close()


@pytest.mark.parametrize('size', [(1280, 800), (1440, 900)])
def test_run_qc_shows_forced_count_without_extra_columns(app, tmp_path, size):
    from test_pbcomp_workflow import forced_body
    server, client, workflow = setup()
    detail = server.seed(client, forced_body())
    workflow.load_online(client, pins=[detail]); workflow.confirm_spike(server.choice); workflow.reduce()
    dialog = PbReductionDialog(client=client, workflow=workflow, directory=tmp_path)
    dialog.resize(*size); dialog.show(); settle()
    dialog._populate_qc()
    dialog.tabs.setCurrentIndex(2)
    dialog.review_tabs.setCurrentIndex(1); settle(10)
    assert dialog.qc.item(0, 3).text() == '3 / 5 (60%)\n1 re-included'
    assert dialog.qc.item(1, 3).text() == '3 / 5 (60%)\n1 re-included'
    assert dialog.qc.item(0, 4).text() == '1 / 1 / 1'
    assert dialog.qc.columnCount() == 7
    assert dialog.qc.rowHeight(0) >= dialog.qc.fontMetrics().lineSpacing() * 2
    assert dialog.qc.fontMetrics().horizontalAdvance('1 re-included') < dialog.qc.columnWidth(3) - 4
    assert dialog.qc.horizontalHeader().length() <= dialog.qc.viewport().width()
    dialog.close()
