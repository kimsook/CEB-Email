import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ceb_emailer import ui
from ceb_emailer.service import Service
from ceb_emailer.storage import Store
from ceb_emailer.ui import MainWindow


@pytest.fixture(scope='module')
def qt():
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def window(qt,tmp_path):
    store=Store(tmp_path/'data')
    svc=Service(store)
    for cid,name,address,group in [('ASH1','Ashbourne House Hotel','Co. Example','Hotels'),('Cedar','Cedar Lounge','Co. Example','Venues'),('Slev','Slevins','Dunboyne','Venues')]:
        svc.save_customer(dict(id=cid,name=name,address1=address,group=group,to=[cid.lower()+'@example.com']))
    window=MainWindow(store)
    window.show()
    qt.processEvents()
    yield window
    window.close()


def assert_selected(window,customer_id):
    assert window.selected_customer()['id']==customer_id
    assert window.editing_customer==customer_id
    assert window.customer_fields['id'].text()==customer_id
    assert window.save_customer_button.isEnabled() and window.delete_customer_button.isEnabled()


def test_search_replaces_same_row_with_correct_editor_and_save_target(qt,window,monkeypatch):
    window.customer_table.selectRow(0)
    assert_selected(window,'ASH1')
    window.customer_search.setFocus()
    QTest.keyClicks(window.customer_search,'slev')
    qt.processEvents()
    assert window.customer_search.hasFocus()
    assert window.customer_table.currentRow()==0
    assert_selected(window,'Slev')
    QTest.mouseClick(window.customer_table.viewport(),Qt.MouseButton.LeftButton,pos=window.customer_table.visualItemRect(window.customer_table.item(0,1)).center())
    assert window.customer_fields['name'].text()=='Slevins'
    window.customer_fields['name'].setText('Slevins Updated')
    window.save_customer()
    assert window.store.get_customer('Slev')['name']=='Slevins Updated'
    assert window.store.get_customer('ASH1')['name']=='Ashbourne House Hotel'
    confirmations=[]
    monkeypatch.setattr(ui,'confirm_delete',lambda parent,kind,name,detail:confirmations.append(name) or False)
    window.delete_customer()
    assert confirmations==['Slevins Updated (Slev)']


def test_filter_changes_keep_selected_account_identity_and_unsaved_edits(qt,window):
    window.customer_table.selectRow(2)
    window.customer_fields['contact'].setText('Unsaved fictional contact')
    window.customer_search.setText('slev')
    assert window.customer_table.currentRow()==0
    assert_selected(window,'Slev')
    assert window.customer_fields['contact'].text()=='Unsaved fictional contact'
    window.customer_search.clear()
    assert window.customer_table.currentRow()==2
    assert_selected(window,'Slev')
    assert window.customer_fields['contact'].text()=='Unsaved fictional contact'
    window.customer_group.setCurrentText('Venues')
    assert window.customer_table.currentRow()==1
    assert_selected(window,'Slev')
    assert window.customer_fields['contact'].text()=='Unsaved fictional contact'
    window.refresh_customers()
    assert_selected(window,'Slev')
    assert window.customer_fields['contact'].text()=='Unsaved fictional contact'
    assert window.store.get_customer('Slev')['contact']==''


def test_no_results_clears_editor_and_keyboard_selection_loads_new_account(qt,window):
    window.customer_table.selectRow(0)
    window.customer_search.setText('No matching account')
    assert window.customer_table.currentRow()==-1 and not window.customer_table.selectedItems()
    assert window.editing_customer is None
    assert all(field.text()=='' and not field.isEnabled() for field in window.customer_fields.values())
    assert not window.save_customer_button.isEnabled() and not window.delete_customer_button.isEnabled()
    with pytest.raises(ValueError,match='Select an account'):
        window.save_customer()
    window.customer_search.clear()
    assert_selected(window,'ASH1')
    window.customer_table.setFocus()
    QTest.keyClick(window.customer_table,Qt.Key.Key_Down)
    assert_selected(window,'Cedar')
    assert window.customer_fields['name'].text()=='Cedar Lounge'
    window.customer_table.clearSelection()
    assert window.selected_customer() is None and window.editing_customer is None
    assert not window.save_customer_button.isEnabled() and not window.delete_customer_button.isEnabled()


@pytest.mark.parametrize('mismatch',['displayed_id','editing_id','row_identity'])
def test_mismatched_account_identity_blocks_save_and_delete(window,monkeypatch,mismatch):
    window.customer_table.selectRow(2)
    before=window.svc.customers()
    if mismatch=='displayed_id':
        window.customer_fields['id'].setText('ASH1')
    elif mismatch=='editing_id':
        window.editing_customer='ASH1'
    else:
        window.customer_table.item(2,0).setData(Qt.ItemDataRole.UserRole,'ASH1')
    window.customer_fields['name'].setText('Must never be saved')
    monkeypatch.setattr(ui,'confirm_delete',lambda *args:pytest.fail('A mismatched account cannot reach deletion confirmation'))
    with pytest.raises(ValueError,match='Select the account again'):
        window.save_customer()
    with pytest.raises(ValueError,match='Select a saved customer'):
        window.delete_customer()
    assert window.svc.customers()==before


def test_new_customer_draft_survives_refresh_and_keeps_editable_account(window):
    window.customer_table.selectRow(0)
    window.new_customer()
    window.customer_fields['id'].setText('NEW1')
    window.customer_fields['name'].setText('New fictional venue')
    window.customer_fields['to'].setText('new@example.com')
    window.refresh_customers()
    assert window.editing_customer is None and window.selected_customer() is None
    assert window.customer_fields['id'].text()=='NEW1' and not window.customer_fields['id'].isReadOnly()
    assert window.save_customer_button.isEnabled() and not window.delete_customer_button.isEnabled()
    window.save_customer()
    assert_selected(window,'NEW1')
    assert window.store.get_customer('NEW1')['name']=='New fictional venue'
    assert window.store.get_customer('ASH1')['name']=='Ashbourne House Hotel'


def test_save_updates_original_account_when_it_leaves_current_search(window):
    window.customer_table.selectRow(0)
    window.customer_search.setText('Co. Example')
    assert_selected(window,'ASH1')
    window.customer_fields['address1'].setText('Different county')
    window.save_customer()
    assert window.store.get_customer('ASH1')['address1']=='Different county'
    assert window.store.get_customer('Cedar')['address1']=='Co. Example'
    assert_selected(window,'Cedar')

