import sys
from datetime import date
from decimal import Decimal
from typing import Any, Callable
import lovely_logger as log

from PySide6.QtCore import QEvent, QModelIndex, Qt, QDate, QItemSelectionModel, QDateTime, QTimer
from PySide6.QtGui import QAction, QActionGroup, QColor, QIcon, QKeySequence, QPalette, QShortcut
from PySide6.QtSql import QSqlTableModel
from PySide6.QtWidgets import (QApplication, QDateEdit, QFrame, QHBoxLayout, QMainWindow, QDialog, QLabel, QMenu, QStyle, QWidget,
                               QListView, QPushButton, QToolButton)

from base.backup import clean_backup_folder, clean_service_copies, save_backup
from base.changelog import build_operations
from base.casting import str_int
from base.contract import ContractInfo, DocumentTitle
from base.date import date_displstr, date_str
from base.edition import is_viewer
from base.dbhandler import DBHandler
from base.colors import (COLOR_ACCENT_BG, COLOR_ACCENT_BORDER, COLOR_BORDER, COLOR_DANGER, COLOR_MUTED, COLOR_OK, COLOR_SELECTION,
                         COLOR_SUBTLE_BG, COLOR_WARNING, COLOR_WARNING_BG)
from base.formatting import dec_strcommaspace
from base.monthly import MonthlyEntry, build_monthly_template
from base.paymentdate import next_working_day
from base.payment import PaymentField
from base.sync import (MasterInfo, MasterInfoError, NetworkError, SyncAction, SyncCancelledError, SyncChannel, SyncError, SyncParams,
                       SyncReport, read_local_state, set_stage_listener, synchronize)
from base.syncjournal import JOURNAL_EXIT, JOURNAL_MANUAL, JOURNAL_START, add_journal_entry
from base.workcalendar import clear_calendar_cache
from gui.calendarwidget import CalendarWidget
from gui.changelogdialog import ChangeLogDialog
from gui.chartchoicedialog import ChartChoiceDialog
from gui.commonwidgets.common import is_selection_filteredout, StatusBarSeparator, run_dialog
from gui.commonwidgets.messagebox import YesNoMessagebox, ErrorInfoMessageBox
from gui.commonwidgets.persistentheader import PersistentHeader
from gui.contractdialog import ContractDocumentDialog
from gui.contractordialog import ContractorDialog
from gui.contracthistorydialog import ContractHistoryDialog, document_scope
from gui.copydocdialog import CopyDocDialog
from gui.monthlydialog import MonthlyDialog, template_model
from gui.eventdialog import EventDialog
from base.liability import Col, FilterFlags, PeriodField, RowType, PaymentType, TermCategory
from base.liabilitystore import LiabilityStore
from gui.feedialog import FeeDialog
from gui.finplandialog import FinPlanDialog
from gui.fulfillmentoptiondialog import FulfillmentOptionDialog
from gui.liabilitytablemodel import LiabilityTableModel
from gui.manualdialog import ManualDialog
from gui.matchingdialog import MatchingDialog
from gui.paymentamountdialog import PaymentAmountDialog, delete_payment_confirmed
from gui.paymenthistorymodel import PaymentHistoryTableModel
from gui.paymenthistoryproxymodel import PaymentHistoryProxyModel
from gui.recoverydialog import RecoveryDialog
from gui.responsiblemodels import ResponsibleModel, ResponsibleCategorySortModel
from gui.settings import FontSize, SettingsHandler
from gui.settingsdialog import SettingsDialog
from gui.shortcuts import add_mac_keys, add_return_activation, delete_keys, help_keys, localize_shortcut_hints, native_text
from gui.syncchangesdialog import SyncChangesDialog
from gui.syncconflictdialog import SyncConflictDialog
from gui.syncmanager import (SYNC_ACTION_MESSAGE, SYNC_PLANNED_STAGES, SYNC_RETRY_ATTEMPTS, SYNC_RETRY_DELAY_MS, SYNC_STALE_DAYS,
                             SYNC_STAGE_CHANGES_NOTICE, SYNC_STAGE_CONFLICT_RESOLUTION, SYNC_STATUS_TEXT, THEIR_CHANGES_TITLE, TOKEN_WARNING_DAYS, IdleSyncTimer, compare_with_master, conflict_tabs, connect_to_master,
                             create_master, create_sync_channel, create_sync_params, describe_master, discard_unsent_changes, failure_status_text,
                             master_age_days, merge_message, merge_tabs, merge_warning_lines, overwrite_master, pull_message,
                             pull_tabs, restore_master, take_master, token_days_left)
from gui.ui.syncicon import SyncToolButton, create_sync_icon
from gui.syncprogressdialog import SyncProgressDialog
from gui.syncsettingsdialog import SyncSettingsDialog
from gui.ui.mainwindow_ui import Ui_MainWindow
from gui.exportdialog import ExportDialog
from gui.xlswriter import LiabilityXlsWriter


class MainWindow(QMainWindow):

    CONTRACT_NOTBOUND_TEXT = f'<span style="color: {COLOR_MUTED};">не привязан</span>'
    SYNC_PROBLEM_STATUSES = (SYNC_STATUS_TEXT[SyncAction.CONFLICT], SYNC_STATUS_TEXT[SyncAction.FOREIGN_DB],
                             SYNC_STATUS_TEXT[SyncAction.CLIENT_OUTDATED], "токен недействителен", "ошибка")
    SYNC_SUCCESS_ACTIONS = (SyncAction.NOTHING, SyncAction.PULL, SyncAction.PUSH, SyncAction.MERGE)
    SYNC_PROBLEM_COLOR = QColor(COLOR_DANGER)
    SYNC_WARNING_COLOR = QColor(COLOR_WARNING)
    SYNC_OK_COLOR = QColor(COLOR_OK)

    def __init__(self):
        super(MainWindow, self).__init__()
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self)
        if is_viewer():
            self.setWindowTitle(f"{self.windowTitle()} — просмотр")
        self.settings_handler: SettingsHandler = SettingsHandler(self)
        self.db_handler: DBHandler = DBHandler(self.settings_handler)

        self.saved_before_exit: bool = False
        self.nosave_exit: bool = False
        self.bound_document_id: int = 0
        self.deleted_event: tuple[tuple, list[tuple]] | None = None
        self.sync_status_text: str = "не выполнялась"
        self.sync_progress: SyncProgressDialog | None = None
        self.is_sync_running: bool = False
        self.sync_error: str = ""
        self.sync_network_failed: bool = False
        self.sync_cancelled: bool = False
        self.sync_info_unreadable: bool = False
        self.sync_retry_text: str = ""
        self.sync_failure_text: str = "ошибка"
        self.sync_master_info: MasterInfo | None = None
        self.sync_checked_at: str = ""
        self.sync_succeeded_at: QDateTime = QDateTime()
        self.manual_dialog: ManualDialog | None = None
        self.last_sync_changes: tuple[str, list, list[str]] | None = None
        self.ui.de_paymentdate.blockSignals(True)
        self.default_payment_date: QDate = QDate.currentDate()
        self.ui.de_paymentdate.blockSignals(False)
        self.last_real_date: QDate = QDate.currentDate()

        # Загрузка данных из БД: проверка файла, восстановление при необходимости, подключение
        self._load_database()

        # Создание моделей таблиц (обязательства/платежи) и экспортера
        self._init_models()

        # Подписи кнопок и выпадающие группы в тулбаре
        self._init_toolbar_groups()

        # Строка состояния
        self._init_statusbar()

        # Рабочая дата: выбор в строке состояния и плашка над таблицей
        self._init_working_date()

        # Кнопка синхронизации в правой части тулбара
        self._init_toolbar_sync()

        # Подключение всех сигналов (фильтры, модели, тулбар)
        self._connect_signals()

        # Косметика
        self._init_widget_cosmetics()

        self.ui.act_delete.setShortcuts(delete_keys())
        self.ui.act_help.setShortcuts(help_keys())
        add_mac_keys(self.ui.act_edit, "Ctrl+Return")

        # Ограничения версии для просмотра
        if is_viewer():
            self._apply_viewer_restrictions()

        localize_shortcut_hints(self)

        # Резервное копирование
        self.make_backup()

        # Начальные действия
        self.settings_handler.apply_settings(apply_geometry=True)
        self.ui.stw_eventinfo.setCurrentIndex(1)

        # Смена даты при долго открытой программе
        self.date_timer = QTimer(self)
        self.date_timer.timeout.connect(self.refresh_on_date_change)
        self.date_timer.start(60000)

        # Первая синхронизация после запуска
        QTimer.singleShot(100, lambda: self.auto_sync(is_first=True))

    def _load_database(self) -> None:
        # Если файла БД нет или он не прошёл проверку - предлагаем восстановление,
        # в конце в любом случае пытаемся открыть подключение
        ## Проверка на наличие файла
        if not self.db_handler.check_db_files_exists():
            recover_dlg = RecoveryDialog(self.settings_handler, self.db_handler,
                                         text="К сожалению, найти файл базы данных в стандартном расположении не удалось. "
                                              "Выберите файл для восстановления или загрузите базу с сервера синхронизации",
                                         cancel_available=False, offer_sync=True, parent=self)
            if recover_dlg.exec() != QDialog.DialogCode.Accepted:
                sys.exit()
        ## База данных новее программы - ничего не трогаем
        if self.db_handler.is_db_newer_than_client():
            ErrorInfoMessageBox("База данных создана более новой версией программы. Обновите программу").exec()
            sys.exit()
        ## Обновление структуры до актуальной версии: при сбое файл остаётся прежним, восстановление не предлагаем
        if not self.db_handler.migrate_db() and self.db_handler.migration_failed:
            ErrorInfoMessageBox("Не удалось обновить структуру базы данных до версии этой программы. "
                                "Файл базы данных не изменён, программа будет закрыта. "
                                "Передайте разработчику файлы из папки логов (подробности см. в логе)").exec()
            sys.exit()
        self._exit_if_db_busy()
        ## Проверка файла
        if not self.db_handler.check_db_file_integrity():
            self._exit_if_db_busy()
            recover_dlg = RecoveryDialog(self.settings_handler, self.db_handler,
                                         text="К сожалению, при проверке файла базы данных обнаружены ошибки (подробности см. в логе). "
                                              "Выберите файл для восстановления",
                                         cancel_available=False, parent=self)
            if recover_dlg.exec() != QDialog.DialogCode.Accepted:
                sys.exit()

        if not self.db_handler.open_db_connection():
            ErrorInfoMessageBox("Не удалось открыть базу данных (подробности см. в логе)").exec()
            sys.exit()

    def _exit_if_db_busy(self) -> None:
        if self.db_handler.db_busy:
            ErrorInfoMessageBox("Файл базы данных занят другим процессом (возможно, программа уже запущена). "
                                "Закройте другие окна программы и запустите её снова. Файл не изменён").exec()
            sys.exit()

    def _init_models(self) -> None:
        # Плоская модель таблицы обязательств над хранилищем LiabilityStore
        self.liability_store = LiabilityStore(self.db_handler)
        self.table_model = LiabilityTableModel(self.liability_store, self.settings_handler.paid_load_months(), self)
        self.table_model.loadFailed.connect(
            lambda: ErrorInfoMessageBox("Не удалось загрузить данные из базы (подробности см. в логе)", parent=self).exec())

        self.ui.trw_event.setModel(self.table_model)
        self.ui.trw_event.hide_columns()
        self.ui.trw_event.span_columns()

        self.calendar_widget = CalendarWidget(self.liability_store, self.db_handler, self)
        self.ui.page_calendar.layout().addWidget(self.calendar_widget)
        self.table_minimum_height: int = self.minimumHeight()

        # Модель таблицы платежей + прокси-модель над ней
        self.payment_model: PaymentHistoryTableModel = PaymentHistoryTableModel(self.db_handler, self)
        self.payment_model.setTable("payment")
        self.payment_model.setEditStrategy(QSqlTableModel.EditStrategy.OnManualSubmit)
        self.payment_model.update_filter()

        self.payment_proxy_model = PaymentHistoryProxyModel()
        self.payment_proxy_model.setSourceModel(self.payment_model)

        # Модели ответственных - заполняются позже, в update_responsible_models()
        self.responsible_partial_model: ResponsibleModel | None = None
        self.responsible_full_model: ResponsibleModel | None = None
        self.responsible_partial_sorted_model: ResponsibleCategorySortModel | None = None

        self.ui.tv_payment.setModel(self.payment_proxy_model)

        # Инициализация экспортера
        self.xls_writer: LiabilityXlsWriter = LiabilityXlsWriter(self.table_model, self.ui.tv_payment, self.settings_handler)

    def _init_toolbar_groups(self) -> None:
        short_labels: dict[QAction, str] = {
            self.ui.act_new: "Создать",
            self.ui.act_copy: "Копия",
            self.ui.act_edit: "Просмотр" if is_viewer() else "Изменить",
            self.ui.act_delete: "Удалить",
            self.ui.act_export: "Экспорт",
            self.ui.act_contracts: "Договор",
            self.ui.act_settings: "Настройки",
            self.ui.act_fulfillment: "План-факт",
        }
        if is_viewer():
            self.ui.act_edit.setText("Просмотр")
            self.ui.act_edit.setIcon(QIcon(":/icon-toolbar/designer/icons/viewdoc.svg"))
            self.ui.act_edit.setToolTip("Просмотр платежа (F2)")
        for action, text in short_labels.items():
            action.setIconText(text)
        for action, key in ((self.ui.act_fulfillment, "Ctrl+P"), (self.ui.act_finplan, "Ctrl+Shift+P"),
                            (self.ui.act_chart, "Ctrl+G"), (self.ui.act_contracts, "Ctrl+K"),
                            (self.ui.act_settings, "Ctrl+,")):
            if is_viewer() and action is self.ui.act_chart:
                continue
            action.setShortcut(QKeySequence(key))
            action.setToolTip(f"{action.toolTip() or action.text()} ({key})")
            self.addAction(action)
        self.ui.tlbr.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)

        copy_actions: list[QAction] = [self.ui.act_copy, self.ui.act_copydoc]
        if is_viewer():
            view_actions: list[QAction] = [self.ui.act_toggleheaders, self.ui.act_togglefooters]
            bank_actions: list[QAction] = []
            planfact_actions: list[QAction] = [self.ui.act_fulfillment, self.ui.act_finplan]
            view_tooltip, bank_tooltip = "Таблица или календарь, заголовки и итоги разделов", "Сверка банковской выписки с календарем"
            planfact_tooltip = "Исполнение финансового плана и финансовый план"
        else:
            view_actions = [self.ui.act_featured, self.ui.act_toggleheaders, self.ui.act_togglefooters]
            bank_actions = [self.ui.act_matching, self.ui.act_fees]
            planfact_actions = [self.ui.act_fulfillment, self.ui.act_finplan, self.ui.act_chart]
            view_tooltip, bank_tooltip = "Таблица или календарь, на контроле, заголовки и итоги разделов", "Сверка банковской выписки и учет комиссий"
            planfact_tooltip = "Исполнение финансового плана, финансовый план и графики"
        view_group = QActionGroup(self)
        view_group.addAction(self.ui.act_view_table)
        view_group.addAction(self.ui.act_view_calendar)
        view_menu_actions: list[QAction | None] = [self.ui.act_view_table, self.ui.act_view_calendar, None] + view_actions
        self.view_tooltip = view_tooltip
        self.export_tooltip = native_text(self.ui.act_export.toolTip())
        tb_view = self.tb_view = self._make_toolbar_dropdown("Вид", ":/icon-toolbar/designer/icons/view.svg", view_menu_actions, view_tooltip)
        tb_bank = self._make_toolbar_split_button(
            self.ui.act_matching, bank_actions, "Сверка", ":/icon-toolbar/designer/icons/matching.svg", bank_tooltip)
        tb_copy = None if is_viewer() else self._make_toolbar_split_button(self.ui.act_copy, copy_actions)
        tb_contracts = None if is_viewer() else self._make_toolbar_split_button(
            self.ui.act_contracts, [self.ui.act_contracts, self.ui.act_monthly])
        self.tb_planfact = self._make_toolbar_split_button(
            self.ui.act_fulfillment, planfact_actions, "План-факт", ":/icon-toolbar/designer/icons/fulfillment.svg",
            planfact_tooltip)
        if tb_copy is not None:
            self.ui.tlbr.insertWidget(self.ui.act_copy, tb_copy)
        if tb_contracts is not None:
            self.ui.tlbr.insertWidget(self.ui.act_contracts, tb_contracts)
            self.ui.tlbr.removeAction(self.ui.act_contracts)
            self.addAction(self.ui.act_monthly)
        self.ui.tlbr.insertWidget(self.ui.act_finplan, self.tb_planfact)
        self.ui.tlbr.insertWidget(self.ui.act_featured, tb_view)
        self.ui.tlbr.insertWidget(self.ui.act_fees, tb_bank)
        for action in copy_actions + planfact_actions + view_actions + bank_actions + [self.ui.act_matching]:
            self.ui.tlbr.removeAction(action)
        if is_viewer():
            for action in (self.ui.act_new, self.ui.act_delete, self.ui.act_fees, self.ui.act_chart, self.ui.act_help,
                           self.ui.act_featured, self.ui.act_copy, self.ui.act_copydoc, self.ui.act_monthly):
                self.ui.tlbr.removeAction(action)
                action.setVisible(False)

        icon_only_buttons: list[QToolButton] = [tb_view, self.ui.tlbr.widgetForAction(self.ui.act_settings)]
        if not is_viewer():
            icon_only_buttons.append(self.ui.tlbr.widgetForAction(self.ui.act_help))
        button_groups: list[list[QToolButton]] = [[]]
        for action in self.ui.tlbr.actions():
            if action.isSeparator():
                button_groups.append([])
                continue
            button: QToolButton = self.ui.tlbr.widgetForAction(action)
            button.setStyleSheet(f"font-size: {FontSize.LARGE - 1}pt;")
            button.ensurePolished()
            if button not in icon_only_buttons:
                button_groups[-1].append(button)
        for group in button_groups:
            if not group:
                continue
            widest: QToolButton = max(group, key=lambda b: self._toolbar_button_width(b) + self._toolbar_arrow_width(b))
            group_width: int = self._toolbar_button_width(widest) + self._toolbar_arrow_width(widest)
            plain_width: int = group_width - self._toolbar_arrow_width(widest)
            for button in group:
                if self._toolbar_arrow_width(button):
                    button.setFixedWidth(group_width)
                else:
                    button.setFixedWidth(max(plain_width, self._toolbar_button_width(button)))
        button_height: int = self.ui.tlbr.widgetForAction(self.ui.act_export).sizeHint().height()
        for button in icon_only_buttons:
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        icon_only_width: int = max(button.iconSize().width() + 14 + self._toolbar_instant_arrow_width(button)
                                   for button in icon_only_buttons)
        for button in icon_only_buttons:
            button.setFixedSize(icon_only_width, button_height)

    @staticmethod
    def _toolbar_button_width(button: QToolButton) -> int:
        return max(button.fontMetrics().horizontalAdvance(button.text()), button.iconSize().width()) + 14

    @staticmethod
    def _toolbar_arrow_width(button: QToolButton) -> int:
        if button.popupMode() == QToolButton.ToolButtonPopupMode.MenuButtonPopup:
            return button.style().pixelMetric(QStyle.PixelMetric.PM_MenuButtonIndicator, None, button)
        return 0

    @staticmethod
    def _toolbar_instant_arrow_width(button: QToolButton) -> int:
        if button.popupMode() == QToolButton.ToolButtonPopupMode.InstantPopup:
            return button.style().pixelMetric(QStyle.PixelMetric.PM_MenuButtonIndicator, None, button)
        return 0

    def _make_toolbar_dropdown(self, text: str, icon_path: str, actions: list[QAction | None], tooltip: str) -> QToolButton:
        menu = QMenu(self)
        for action in actions:
            if action is None:
                menu.addSeparator()
                continue
            action.setIconVisibleInMenu(True)
            menu.addAction(action)
        button = QToolButton()
        button.setObjectName("tb_dropdown")
        button.setText(text)
        button.setIcon(QIcon(icon_path))
        button.setIconSize(self.ui.tlbr.iconSize())
        button.setToolTip(tooltip)
        button.setAutoRaise(True)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setMenu(menu)
        return button

    def _make_toolbar_split_button(self, default_action: QAction, actions: list[QAction], text: str = "",
                                   icon_path: str = "", tooltip: str = "") -> QToolButton:
        menu = QMenu(self)
        for action in actions:
            action.setIconVisibleInMenu(True)
            menu.addAction(action)
        button = QToolButton()
        button.setObjectName("tb_dropdown")
        button.setDefaultAction(default_action)
        if text:
            button.setText(text)
            button.setIcon(QIcon(icon_path))
            button.setToolTip(tooltip)
        button.setIconSize(self.ui.tlbr.iconSize())
        button.setAutoRaise(True)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        if actions:
            button.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            button.setMenu(menu)
        return button

    def _connect_signals(self) -> None:
        # Секции боковой панели: кнопка-переключатель, сам фильтр, подпись и проверка активности фильтра
        self.filter_sections: tuple = (
            (self.ui.spb_term, self.ui.lw_term, "СРОК ОПЛАТЫ",
             lambda: self.ui.lw_term.currentRow() != 0),
            (self.ui.spb_category, self.ui.lw_category, "КАТЕГОРИЯ",
             lambda: self.ui.lw_category.currentRow() != 0),
            (self.ui.spb_period, self.ui.wdg_period, "ПЕРИОД",
             lambda: self.ui.de_datefrom.value() is not None or self.ui.de_dateto.value() is not None),
            (self.ui.spb_responsible, self.ui.cmb_responsiblefilter, "ОТВЕТСТВЕННЫЙ",
             lambda: self.ui.cmb_responsiblefilter.currentData(Qt.ItemDataRole.UserRole) != 0),
        )
        # Подписи заголовков, отображение/скрытие фильтров и цвет заголовка при скрытии активного фильтра
        for switch_button, filter_widget, label, is_active in self.filter_sections:
            switch_button.set_button_label(label, label)
            switch_button.switch_status_changed.connect(filter_widget.setVisible)
            switch_button.switch_status_changed.connect(
                lambda sw_status, button=switch_button, active=is_active:
                button.change_style_on_hiding_activefilter(sw_status, active()))

        # Сигналы фильтров
        self.ui.lw_term.currentRowChanged.connect(self.update_filters_and_select)
        self.ui.lw_category.currentRowChanged.connect(self.update_filters_and_select)
        self.ui.cmb_responsiblefilter.currentIndexChanged.connect(self.update_filters_and_select)
        self.ui.chb_paytoday.checkStateChanged.connect(self.update_filters_and_select)
        self.ui.de_datefrom.dateChanged.connect(self.update_filters_and_select)
        self.ui.de_dateto.dateChanged.connect(self.update_filters_and_select)
        self.ui.cmb_perioddate.currentIndexChanged.connect(self.update_filters_and_select)

        # Быстрый поиск (с задержкой, чтобы не перефильтровывать таблицу на каждое нажатие) и сброс фильтров
        self.search_timer: QTimer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(250)
        self.search_timer.timeout.connect(self.update_filters_and_select)
        self.ui.le_search.textChanged.connect(lambda: self.search_timer.start())
        self.ui.pb_resetfilters.clicked.connect(self.reset_filters)
        self.ui.sa_eventfilter.verticalScrollBar().rangeChanged.connect(self.update_search_margin)

        # Действия при переключении избранного
        self.ui.act_featured.triggered.connect(self.update_filters_and_select)
        self.ui.act_featured.triggered.connect(lambda: self.actions_on_selection_visibility_changed(True) if not self.current_data(Col.FEATURED) and self.ui.act_featured.isChecked() else None)
        self.ui.trw_event.filter_conditions_changed.connect(self.update_filters_and_select)
        self.ui.trw_event.filter_conditions_changed.connect(lambda: self.actions_on_selection_visibility_changed(True) if self.ui.act_featured.isChecked() else None)

        ## Действия после перезагрузки модели
        # Сохранение выделения
        self.table_model.beforeReload.connect(self.ui.trw_event.save_selection)
        self.table_model.afterReload.connect(self.ui.trw_event.restore_selection)
        # Расширение заголовочных строк
        self.table_model.afterReload.connect(self.ui.trw_event.span_columns)

        # Обновление отображения при фильтрации/сортировке/изменении
        self.table_model.layoutChanged.connect(self.check_event_selection_visibility)
        # Экспортировать нечего, если в таблице не осталось платежей
        self.table_model.layoutChanged.connect(self.check_export_availability)
        # События при смене выбранного ивента
        self.ui.trw_event.selectionModel().currentChanged.connect(self.on_currentevent_change)
        for signal in (self.table_model.modelReset, self.table_model.layoutChanged, self.table_model.dataChanged,
                       self.table_model.rowsInserted, self.table_model.rowsRemoved):
            signal.connect(self.calendar_widget.schedule_reload)
        self.calendar_widget.eventSelected.connect(self.select_event)
        self.calendar_widget.eventActivated.connect(self.ui.act_edit.trigger)
        self.calendar_widget.eventCleared.connect(self.ui.trw_event.selectionModel().clear)
        self.ui.act_view_calendar.toggled.connect(self.on_view_changed)
        self.ui.trw_event.activated.connect(lambda: self.ui.act_edit.trigger())
        add_return_activation(self.ui.trw_event)
        # Сигналы таблицы платежей
        self.ui.tv_payment.selectionModel().selectionChanged.connect(self.check_payment_selection_visibility)
        self.ui.tv_payment.doubleClicked.connect(self.edit_payment)
        # Cигналы информационной панели
        self.ui.pb_addpayment.clicked.connect(self.make_new_payment)
        self.ui.pb_editpayment.clicked.connect(self.edit_payment)
        self.ui.pb_deletepayment.clicked.connect(self.delete_payment)
        self.ui.de_paymentdate.dateChanged.connect(lambda d: setattr(self, 'default_payment_date', d))
        # Сигналы тулбара
        self.ui.act_new.triggered.connect(lambda: self.open_event_dialog())
        self.ui.act_monthly.triggered.connect(self.open_monthly_dialog)
        self.ui.act_copy.triggered.connect(lambda: self.open_event_dialog(copy=True))
        self.ui.act_copydoc.triggered.connect(self.open_copydoc_dialog)
        self.ui.act_edit.triggered.connect(lambda: self.open_event_dialog(edit=True))
        self.ui.act_delete.triggered.connect(self.delete_event)
        self.ui.act_finplan.triggered.connect(self.open_finplan_dialog)
        self.ui.act_fulfillment.triggered.connect(self.open_fulfillment_dialog)
        self.ui.act_chart.triggered.connect(self.open_chart_dialog)
        self.ui.act_fees.triggered.connect(lambda: self.open_fees_dialog())
        self.ui.act_matching.triggered.connect(self.open_matching_dialog)
        self.ui.act_export.triggered.connect(self.open_export_dialog)
        self.ui.act_contracts.triggered.connect(self.open_contractor_dialog)
        self.ui.la_contractbound.linkActivated.connect(self.open_bound_document)
        self.ui.act_gotocontract.triggered.connect(self.open_bound_document)
        self.ui.act_documenthistory.triggered.connect(self.open_document_history)
        self.ui.act_changelog.triggered.connect(self.open_change_log)
        self.ui.act_settings.triggered.connect(lambda: self.open_settings_dialog())
        self.ui.act_help.triggered.connect(lambda: self.open_manual_dialog())
        self.ui.act_toggleheaders.toggled.connect(self.table_model.set_header_filter)
        self.ui.act_toggleheaders.toggled.connect(lambda checked: self.ui.trw_event.span_columns() if checked else None)
        self.ui.act_togglefooters.toggled.connect(self.table_model.set_footer_filter)


    def _init_statusbar(self) -> None:
        self.la_sbar_sync = QLabel("")
        self.la_sbar_backup = QLabel("")
        self.la_sbar_update = QLabel("")
        self.separator1 = StatusBarSeparator(self)
        self.separator_sync = StatusBarSeparator(self)
        self.separator2 = StatusBarSeparator(self)
        self.separator3 = StatusBarSeparator(self)
        self.spacer = QWidget()
        self.spacer.setFixedWidth(10)

        self.ui.statusBar.addPermanentWidget(self.separator1)
        self.ui.statusBar.addPermanentWidget(self.la_sbar_sync)
        self.ui.statusBar.addPermanentWidget(self.separator_sync)
        self.ui.statusBar.addPermanentWidget(self.la_sbar_backup)
        self.ui.statusBar.addPermanentWidget(self.separator2)
        self.ui.statusBar.addPermanentWidget(self.la_sbar_update)
        self.ui.statusBar.addPermanentWidget(self.separator3)
        self.ui.statusBar.addPermanentWidget(self.spacer)
        self.update_sync_statusbar()
        self.set_backup_status("")

    def _init_working_date(self) -> None:
        today: QDate = QDate.currentDate()
        self.de_workdate = QDateEdit(today)
        self.de_workdate.setDisplayFormat("dd.MM.yyyy")
        self.de_workdate.setCalendarPopup(True)
        self.de_workdate.setMinimumDate(today)
        self.de_workdate.setToolTip("Дата, на которую считаются сроки, остаток и «Оплата сегодня». Не раньше сегодняшнего дня")
        self.pb_nextworkday = QToolButton()
        self.pb_nextworkday.setText("Следующий рабочий день")
        self.pb_nextworkday.setToolTip("Ближайший рабочий день после сегодняшнего с учётом выходных и праздников")
        self.pb_worktoday = QToolButton()
        self.pb_worktoday.setText("Сегодня")
        self.pb_worktoday.setToolTip("Вернуть рабочую дату на сегодняшний день")
        self.wdg_workdate = QWidget()
        layout = QHBoxLayout(self.wdg_workdate)
        layout.setContentsMargins(6, 0, 0, 0)
        layout.addWidget(QLabel("Рабочая дата:"))
        layout.addWidget(self.de_workdate)
        layout.addWidget(self.pb_nextworkday)
        layout.addWidget(self.pb_worktoday)
        self.ui.statusBar.addWidget(self.wdg_workdate)

        self.wdg_workdate_banner = QFrame()
        self.wdg_workdate_banner.setObjectName("wdg_workdate_banner")
        self.wdg_workdate_banner.setStyleSheet(
            f"QFrame#wdg_workdate_banner {{ background-color: {COLOR_WARNING_BG}; border: 1px solid {COLOR_WARNING}; "
            f"border-radius: 3px; }} QLabel {{ color: {COLOR_WARNING}; font-weight: bold; }}")
        banner_layout = QHBoxLayout(self.wdg_workdate_banner)
        banner_layout.setContentsMargins(9, 2, 9, 2)
        self.la_workdate_banner = QLabel()
        pb_banner_reset = QPushButton("Вернуться к сегодняшней дате")
        pb_banner_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        banner_layout.addWidget(self.la_workdate_banner)
        banner_layout.addStretch()
        banner_layout.addWidget(pb_banner_reset)
        self.ui.gridLayout.removeWidget(self.ui.spl_main)
        self.ui.gridLayout.addWidget(self.wdg_workdate_banner, 0, 0)
        self.ui.gridLayout.addWidget(self.ui.spl_main, 1, 0)
        self.ui.gridLayout.setRowStretch(1, 1)

        self.de_workdate.dateChanged.connect(self.set_working_date)
        self.pb_nextworkday.clicked.connect(self.go_to_next_working_day)
        self.pb_worktoday.clicked.connect(self.reset_working_date)
        pb_banner_reset.clicked.connect(self.reset_working_date)
        self.update_working_date_widgets()

    def update_working_date_widgets(self) -> None:
        today: QDate = QDate.currentDate()
        working_date: QDate | None = self.table_model.working_date
        self.de_workdate.blockSignals(True)
        self.de_workdate.setMinimumDate(today)
        self.de_workdate.setDate(working_date or today)
        self.de_workdate.blockSignals(False)
        self.pb_worktoday.setEnabled(working_date is not None)
        self.wdg_workdate_banner.setVisible(working_date is not None)
        if working_date is not None:
            self.la_workdate_banner.setText(f"Работа на {date_displstr(working_date)} (не сегодня): "
                                            f"сроки, остатки и «Оплата на {working_date.toString('dd.MM')}» считаются на эту дату")

    def set_working_date(self, new_date: QDate) -> None:
        today: QDate = QDate.currentDate()
        working_date: QDate | None = new_date if new_date > today else None
        if working_date == self.table_model.working_date:
            self.update_working_date_widgets()
            return
        self.save_note()
        self.table_model.set_working_date(working_date)
        self.default_payment_date = working_date or today
        self.update_working_date_widgets()
        self.update_filters_and_select()
        self.on_currentevent_change()
        self.calendar_widget.show_date(self.liability_store.current_date)

    def go_to_next_working_day(self) -> None:
        self.set_working_date(next_working_day(self.db_handler, QDate.currentDate().addDays(1)))

    def reset_working_date(self) -> None:
        self.set_working_date(QDate.currentDate())

    def update_sync_statusbar(self) -> None:
        is_visible: bool = self.settings_handler.sync_enabled() and self.sync_succeeded_at.isValid()
        if is_visible:
            is_today: bool = self.sync_succeeded_at.date() == QDate.currentDate()
            self.la_sbar_sync.setText(f"Последняя синхронизация: {self.sync_succeeded_at.toString('HH:mm' if is_today else 'HH:mm dd.MM.yyyy')}")
        self.la_sbar_sync.setToolTip("Дата и время последней успешной синхронизации")
        self.la_sbar_sync.setVisible(is_visible)
        self.separator_sync.setVisible(is_visible)

    def set_backup_status(self, error_text: str) -> None:
        self.la_sbar_backup.setText(error_text)
        self.la_sbar_backup.setStyleSheet(f"color: {self.SYNC_PROBLEM_COLOR.name()};")
        self.la_sbar_backup.setVisible(bool(error_text))
        self.separator2.setVisible(bool(error_text))

    def _init_toolbar_sync(self) -> None:
        self.act_sync_now = QAction("Синхронизировать сейчас", self)
        self.act_sync_settings = QAction("Настройки синхронизации...", self)
        self.act_sync_discard = QAction("Отказаться от моих изменений...", self)
        self.act_sync_changes = QAction("Показать полученные изменения...", self)
        self.act_sync_changes.setEnabled(False)
        self.act_sync_now.setShortcut(QKeySequence("F5"))
        add_mac_keys(self.act_sync_now, "Ctrl+Shift+R")
        self.addAction(self.act_sync_now)
        sync_menu = QMenu(self)
        sync_menu.addAction(self.act_sync_now)
        if not is_viewer():
            sync_menu.addAction(self.act_sync_discard)
        sync_menu.addAction(self.act_sync_changes)
        sync_menu.addSeparator()
        sync_menu.addAction(self.act_sync_settings)
        self.tb_sync = SyncToolButton()
        self.tb_sync.setAutoRaise(True)
        self.tb_sync.setObjectName("tb_sync")
        self.tb_sync.setFixedHeight(self.ui.tlbr.widgetForAction(self.ui.act_edit).sizeHint().height())
        self.tb_sync.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        self.tb_sync.setMenu(sync_menu)
        self.tb_sync.clicked.connect(self.on_sync_button_clicked)
        self.act_sync_now.triggered.connect(lambda: self.run_sync())
        self.act_sync_settings.triggered.connect(self.open_sync_settings_dialog)
        self.act_sync_discard.triggered.connect(self.discard_local_changes)
        self.act_sync_changes.triggered.connect(self.reopen_sync_changes)
        self.sync_channel: SyncChannel | None = None
        self.sync_channel_settings: tuple | None = None
        self.sync_timer = QTimer(self)
        self.sync_timer.timeout.connect(self.auto_sync)
        self.idle_sync_timer = IdleSyncTimer(self)
        self.idle_sync_timer.timeout.connect(self.idle_sync)
        self.apply_sync_timer()
        self.update_sync_status()
        self.sync_status_timer = QTimer(self)
        self.sync_status_timer.timeout.connect(self.refresh_sync_status)
        self.sync_status_timer.start(3000)

        self.tb_sync.setParent(self.ui.tlbr)
        self.ui.tlbr.installEventFilter(self)
        self.ui.te_notes.installEventFilter(self)
        self.place_sync_button()

    def place_sync_button(self) -> None:
        button_width: int = self.tb_sync.sizeHint().width()
        right_margin: int = 6
        self.ui.tlbr.setContentsMargins(0, 0, button_width + right_margin, 0)
        self.tb_sync.setGeometry(self.ui.tlbr.width() - button_width - right_margin, 0,
                                 button_width, self.ui.tlbr.height())
        self.tb_sync.show()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.ui.tlbr and event.type() == QEvent.Type.Resize:
            self.place_sync_button()
        elif watched is self.ui.te_notes and event.type() == QEvent.Type.FocusOut:
            self.save_note()
        return super().eventFilter(watched, event)

    def on_sync_button_clicked(self) -> None:
        if self.settings_handler.sync_enabled():
            self.run_sync()
        else:
            self.open_sync_settings_dialog()

    def set_sync_button_state(self, text: str, color: QColor | None = None, icon_color: QColor | None = None) -> None:
        self.tb_sync.setText(text)
        palette: QPalette = QApplication.palette(self.tb_sync)
        if color is not None:
            palette.setColor(QPalette.ColorRole.ButtonText, color)
            palette.setColor(QPalette.ColorRole.WindowText, color)
        self.tb_sync.setPalette(palette)
        self.tb_sync.setIcon(create_sync_icon(palette.buttonText().color() if icon_color is None else icon_color))
        self.place_sync_button()

    def update_sync_status(self) -> None:
        self.update_sync_statusbar()
        if not self.settings_handler.sync_enabled():
            self.set_sync_button_state("Синхронизация:\nвыключена",self.palette().color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText))
            self.tb_sync.setToolTip("Синхронизация выключена. Нажмите, чтобы открыть настройки синхронизации")
            self.act_sync_now.setEnabled(False)
            self.act_sync_discard.setEnabled(False)
            return
        self.act_sync_now.setEnabled(True)
        master_age: int | None = master_age_days(self.sync_master_info) if self.sync_master_info else None
        is_master_stale: bool = master_age is not None and master_age >= SYNC_STALE_DAYS
        days_left: int | None = token_days_left(self.settings_handler)
        token_warning: str = ""
        if days_left is not None and days_left < 0:
            token_warning = "Токен Яндекса истёк, получите новый и укажите его в настройках синхронизации"
        elif days_left is not None and days_left <= TOKEN_WARNING_DAYS:
            token_warning = f"Токен Яндекса истекает через {days_left} дн., получите новый заранее"
        is_problem: bool = self.sync_status_text in self.SYNC_PROBLEM_STATUSES or (days_left is not None and days_left < 0)
        is_actual: bool = self.sync_status_text == SYNC_STATUS_TEXT[SyncAction.NOTHING]
        is_conflict: bool = self.sync_status_text == SYNC_STATUS_TEXT[SyncAction.CONFLICT]
        has_local_changes: bool = False
        if is_actual or is_conflict:
            try:
                has_local_changes = read_local_state(self.db_handler).has_changes
            except SyncError as e:
                log.e(f"Не удалось проверить наличие неотправленных изменений: {e}")
        self.act_sync_discard.setEnabled(has_local_changes)
        has_unsent_changes: bool = has_local_changes and is_actual
        is_warning: bool = is_master_stale or bool(token_warning) or has_unsent_changes
        status_text: str = f"Синхронизация:\n{'есть неотправленные' if has_unsent_changes else self.sync_status_text}"
        if not is_problem and is_warning and not has_unsent_changes:
            status_text += " ⚠"
        color: QColor | None = None
        icon_color: QColor | None = None
        if is_problem:
            color = self.SYNC_PROBLEM_COLOR
        elif is_warning or not is_actual:
            color = self.SYNC_WARNING_COLOR
        else:
            icon_color = self.SYNC_OK_COLOR
        self.set_sync_button_state(status_text, color, icon_color)
        if self.settings_handler.sync_channel_type() == "yandex":
            tooltip_lines: list[str] = [f"Яндекс.Диск, папка {self.settings_handler.sync_disk_folder()}"]
        else:
            tooltip_lines = [f"Папка обмена: {self.settings_handler.sync_folder()}"]
        if token_warning:
            tooltip_lines.append(token_warning)
        if self.sync_checked_at:
            tooltip_lines.append(f"Последняя проверка: {self.sync_checked_at}")
        if self.sync_master_info:
            tooltip_lines.append(f"Общая база обновлена: {describe_master(self.sync_master_info)}")
        if is_master_stale:
            tooltip_lines.append(f"Внимание: общая база не обновлялась {master_age} дн., возможно, второй пользователь не отправляет изменения")
        if self.sync_error:
            tooltip_lines.append(f"Последняя ошибка: {self.sync_error}")
        if self.sync_retry_text:
            tooltip_lines.append(self.sync_retry_text)
        tooltip_lines.append("Нажмите, чтобы синхронизировать; стрелка справа — меню")
        self.tb_sync.setToolTip("\n".join(tooltip_lines))

    def refresh_sync_status(self) -> None:
        if self.settings_handler.sync_enabled() and self.tb_sync.isEnabled():
            self.update_sync_status()

    def apply_sync_timer(self) -> None:
        self.sync_timer.stop()
        if self.settings_handler.sync_enabled():
            self.sync_timer.start(self.settings_handler.sync_interval_minutes() * 60 * 1000)
        self.idle_sync_timer.set_idle_seconds(self.settings_handler.sync_idle_seconds() if self.settings_handler.sync_enabled() else 0)

    def idle_sync(self) -> None:
        try:
            if not read_local_state(self.db_handler).has_changes:
                return
        except SyncError as e:
            log.e(f"Не удалось проверить наличие неотправленных изменений: {e}")
            return
        self.auto_sync()

    def get_sync_channel(self) -> SyncChannel:
        current_settings = (self.settings_handler.sync_channel_type(), self.settings_handler.sync_token(),
                            self.settings_handler.sync_disk_folder(), self.settings_handler.sync_folder())
        if self.sync_channel is None or self.sync_channel_settings != current_settings:
            self.sync_channel = create_sync_channel(self.settings_handler)
            self.sync_channel_settings = current_settings
        return self.sync_channel

    def is_sync_busy(self) -> bool:
        return self.is_sync_running or self.sync_progress is not None

    def auto_sync(self, retries_left: int = SYNC_RETRY_ATTEMPTS, is_first: bool = False, quiet: bool = True) -> None:
        if (not self.settings_handler.sync_enabled() or not self.tb_sync.isEnabled()
                or self.is_sync_busy() or QApplication.activeModalWidget() is not None):
            return
        self.run_sync(interactive=False, pause_when_done=is_first, quiet=quiet and not is_first,
                      journal_tag=JOURNAL_START if is_first else None)
        if self.sync_network_failed and retries_left > 0:
            delay_seconds: int = SYNC_RETRY_DELAY_MS // 1000
            log.i(f"Повтор синхронизации через {delay_seconds} с, осталось попыток: {retries_left}")
            self.sync_retry_text = f"Автоматический повтор через {delay_seconds} с (осталось попыток: {retries_left})"
            self.update_sync_status()
            self.ui.statusBar.showMessage(f"Не удалось связаться с сервером синхронизации. "
                                          f"Повторим попытку через {delay_seconds} с (осталось попыток: {retries_left})",
                                          SYNC_RETRY_DELAY_MS)
            QTimer.singleShot(SYNC_RETRY_DELAY_MS, lambda: self.sync_network_failed and self.auto_sync(retries_left - 1))

    def run_sync(self, interactive: bool = True, pause_when_done: bool = True, quiet: bool = False,
                 journal_tag: str | None = None) -> None:
        if not self.settings_handler.sync_enabled() or self.is_sync_busy():
            return
        self.save_note()
        channel = self.get_sync_channel()
        params = create_sync_params(self.settings_handler)
        previous_status_text: str = self.sync_status_text
        report = SyncReport()
        action: SyncAction | None = None
        event_to_show: int | None = None
        self.sync_progress = SyncProgressDialog(self, planned_stages=SYNC_PLANNED_STAGES, quiet=quiet)
        self.sync_progress.start()
        if quiet:
            self.ui.statusBar.showMessage("Идет синхронизация...")
            self.ui.statusBar.repaint()
        try:
            action = self._run_sync_step(channel, lambda: synchronize(self.db_handler, channel, params, report, merge=True,
                                                                      journal_tag=journal_tag or (JOURNAL_MANUAL if interactive else None)))
            if action is None and interactive and self.sync_info_unreadable:
                action = self._restore_master_info_and_sync(channel, params, report)
            is_changed_by_other: bool = action in (SyncAction.PULL, SyncAction.MERGE)
            is_merged: bool = action == SyncAction.MERGE
            is_new_conflict: bool = action == SyncAction.CONFLICT and previous_status_text != SYNC_STATUS_TEXT[SyncAction.CONFLICT]
            if interactive or is_new_conflict:
                resolved_action = self._resolve_sync_action(action, channel, params, report)
                if resolved_action != action:
                    self.set_last_sync_changes(None)
                action = resolved_action
            self.sync_checked_at = QDateTime.currentDateTime().toString("dd.MM.yyyy HH:mm")
            if action in self.SYNC_SUCCESS_ACTIONS:
                self.sync_succeeded_at = QDateTime.currentDateTime()
            self.sync_status_text = self.sync_failure_text if action is None else SYNC_STATUS_TEXT[action]
            if action in (SyncAction.PULL, SyncAction.MERGE):
                self.reload_after_sync_pull()
            self.update_sync_status()
            if quiet:
                self.ui.statusBar.clearMessage()
            if is_changed_by_other:
                if is_merged:
                    self.set_last_sync_changes((merge_message(report), merge_tabs(report), merge_warning_lines(report)))
                else:
                    self.set_last_sync_changes((pull_message(report.master_info or self.sync_master_info), pull_tabs(report), []))
                self.sync_progress.show_stage_now(SYNC_STAGE_CHANGES_NOTICE)
                event_to_show = self.show_sync_changes()
        finally:
            if quiet:
                self.ui.statusBar.clearMessage()
            self._close_sync_progress(pause=pause_when_done and action is not None)
        if event_to_show is not None:
            self.reveal_event(event_to_show, self)
        if interactive:
            if action is None and not self.sync_cancelled:
                ErrorInfoMessageBox(f"Не удалось выполнить синхронизацию: {self.sync_error}", parent=self).exec()
            elif action in SYNC_ACTION_MESSAGE:
                ErrorInfoMessageBox(SYNC_ACTION_MESSAGE[action], is_info=True, parent=self).exec()
        elif self.sync_status_text != previous_status_text and action in (SyncAction.CONFLICT, SyncAction.CLIENT_OUTDATED):
            self.ui.statusBar.showMessage(f"Синхронизация: {self.sync_status_text}. Нажмите на кнопку синхронизации на панели инструментов", 15000)

    def set_last_sync_changes(self, changes: tuple[str, list, list[str]] | None) -> None:
        self.last_sync_changes = changes
        self.act_sync_changes.setEnabled(changes is not None)

    def show_sync_changes(self) -> int | None:
        message, tabs, warnings = self.last_sync_changes
        changes_dlg = SyncChangesDialog(message, tabs, self, warnings=warnings, settings=self.settings_handler.settings,
                                        openable_tabs=(THEIR_CHANGES_TITLE,))
        run_dialog(changes_dlg)
        return changes_dlg.event_to_show

    def reopen_sync_changes(self) -> None:
        if self.last_sync_changes is None:
            return
        event_to_show: int | None = self.show_sync_changes()
        if event_to_show is not None:
            self.reveal_event(event_to_show, self)

    def _restore_master_info_and_sync(self, channel: SyncChannel, params: SyncParams, report: SyncReport) -> SyncAction | None:
        self.sync_progress.hide_for_question()
        if YesNoMessagebox(f"Не удалось прочитать служебный файл master.json в общем хранилище ({self.sync_error}).\n\n"
                           "Восстановить его по общей базе? Сама общая база не изменится, будет заново создан только master.json, "
                           "после чего пройдёт обычная синхронизация.",
                           self).exec() != YesNoMessagebox.YES_RETURN_VALUE:
            return None
        self.sync_progress.start()
        if self._run_sync_step(channel, lambda: restore_master(self.db_handler, channel, params)) is None:
            return None
        return self._run_sync_step(channel, lambda: synchronize(self.db_handler, channel, params, report, merge=True))

    def _resolve_sync_action(self, action: SyncAction | None, channel: SyncChannel, params: SyncParams,
                             report: SyncReport) -> SyncAction | None:
        if action in (SyncAction.NO_MASTER, SyncAction.FOREIGN_DB):
            self.sync_progress.hide_for_question()
        if action == SyncAction.NO_MASTER and is_viewer():
            ErrorInfoMessageBox("В папке обмена нет общей базы. Версия для просмотра её не создаёт: "
                                "обратитесь к пользователю, который ведет календарь", parent=self).exec()
            return action
        if action == SyncAction.NO_MASTER and YesNoMessagebox(
                "В папке обмена нет общей базы. Создать её из вашей локальной копии?",
                self).exec() == YesNoMessagebox.YES_RETURN_VALUE:
            self.sync_progress.start()
            return self._run_sync_step(channel, lambda: create_master(self.db_handler, channel, params))
        foreign_db_text: str = "В папке обмена лежит общая база с другими данными. Заменить ею вашу локальную копию?"
        if not is_viewer():
            foreign_db_text += " Текущая локальная копия будет сохранена в папке резервных копий."
        if action == SyncAction.FOREIGN_DB and YesNoMessagebox(
                foreign_db_text, self).exec() == YesNoMessagebox.YES_RETURN_VALUE:
            self.sync_progress.start()
            return self._run_sync_step(channel, lambda: connect_to_master(self.db_handler, channel))
        if action == SyncAction.CONFLICT and self.sync_master_info:
            if report.my_changes is None:
                self._run_sync_step(channel, lambda: compare_with_master(self.db_handler, channel, report))
            conflict_dlg = SyncConflictDialog(describe_master(self.sync_master_info), self, conflict_tabs(report), report.conflicts)
            self.sync_progress.show_stage_now(SYNC_STAGE_CONFLICT_RESOLUTION)
            conflict_dlg.exec()
            if conflict_dlg.take_master_chosen():
                return self._run_sync_step(channel, lambda: take_master(self.db_handler, channel))
            if conflict_dlg.overwrite_chosen() and YesNoMessagebox(
                    "Общая база будет заменена вашей версией. Правки другого пользователя, которых нет у вас, пропадут. Продолжить?",
                    self, cancel_by_default=True).exec() == YesNoMessagebox.YES_RETURN_VALUE:
                return self._run_sync_step(channel, lambda: overwrite_master(self.db_handler, channel, params))
        return action

    def discard_local_changes(self) -> None:
        if self.is_sync_busy():
            return
        if YesNoMessagebox("Все ваши изменения, не отправленные в общую базу, будут отменены, а вместо них загрузится общая база.\n\n"
                           "Текущая локальная копия сохранится в папке резервных копий. Продолжить?",
                           self).exec() != YesNoMessagebox.YES_RETURN_VALUE:
            return
        self.save_note()
        channel = self.get_sync_channel()
        action: SyncAction | None = self._run_sync_step(channel, lambda: discard_unsent_changes(self.db_handler, channel))
        self.sync_checked_at = QDateTime.currentDateTime().toString("dd.MM.yyyy HH:mm")
        if action is None:
            self.sync_status_text = self.sync_failure_text
            self.update_sync_status()
            if not self.sync_cancelled:
                ErrorInfoMessageBox(f"Не удалось загрузить общую базу: {self.sync_error}", parent=self).exec()
            return
        self.sync_succeeded_at = QDateTime.currentDateTime()
        self.sync_status_text = SYNC_STATUS_TEXT[action]
        self.set_last_sync_changes(None)
        self.reload_after_sync_pull()
        self.update_sync_status()

    def confirm_exit_with_sync(self) -> bool:
        if not self.settings_handler.sync_enabled():
            return True
        try:
            has_changes: bool = read_local_state(self.db_handler).has_changes
        except SyncError as e:
            log.e(f"Не удалось проверить наличие неотправленных изменений: {e}")
            return True
        params = create_sync_params(self.settings_handler)
        if not has_changes:
            add_journal_entry(params.author, params.machine, JOURNAL_EXIT, "no_changes")
            return True
        channel = self.get_sync_channel()
        report: SyncReport = SyncReport()
        action: SyncAction | None = self._run_sync_step(channel, lambda: synchronize(self.db_handler, channel, params, report, merge=True,
                                                                                    journal_tag=JOURNAL_EXIT),
                                                        SYNC_PLANNED_STAGES)
        if action == SyncAction.PUSH or (action == SyncAction.MERGE and report.merge_pushed):
            return True
        reason: str = self.sync_error if action is None else SYNC_STATUS_TEXT[action]
        return YesNoMessagebox(f"Изменения не отправлены в общую базу ({reason}). Закрыть программу без отправки?",
                               self).exec() == YesNoMessagebox.YES_RETURN_VALUE

    def _close_sync_progress(self, pause: bool) -> None:
        progress: SyncProgressDialog = self.sync_progress
        self.sync_progress = None
        progress.complete(pause)
        progress.finish()

    def _run_sync_step(self, channel: SyncChannel, step: Callable[[], SyncAction],
                       planned_stages: tuple[str, ...] = ()) -> SyncAction | None:
        self.tb_sync.setEnabled(False)
        if self.sync_retry_text:
            self.ui.statusBar.clearMessage()
        self.sync_retry_text = ""
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        owns_progress: bool = self.sync_progress is None
        progress: SyncProgressDialog = SyncProgressDialog(self, planned_stages=planned_stages) if owns_progress else self.sync_progress
        set_stage_listener(progress.set_stage)
        http = getattr(channel, "http", None)
        if http is not None:
            http.cancel_requested = False
            http.on_retry = progress.set_attempt
            http.on_long_wait = progress.show_waiting
            http.on_long_wait_end = progress.end_waiting
            http.on_progress = progress.set_progress
            progress.set_cancel_handler(http.request_cancel)
        if owns_progress:
            progress.start()
        was_sync_running: bool = self.is_sync_running
        self.is_sync_running = True
        try:
            action: SyncAction = step()
            progress.complete(owns_progress)
            self.sync_error = ""
            self.sync_cancelled = False
            self.sync_network_failed = False
            self.sync_info_unreadable = False
            self.sync_master_info = channel.last_master_info()
            return action
        except Exception as e:
            self.sync_cancelled = isinstance(e, SyncCancelledError)
            if isinstance(e, SyncError):
                (log.i if self.sync_cancelled else log.e)(f"Синхронизация не выполнена: {e}")
                self.sync_error = str(e)
            else:
                log.x(f"Синхронизация не выполнена из-за непредвиденной ошибки: {e!r}")
                self.sync_error = f"непредвиденная ошибка (подробности см. в логе): {e}"
            self.sync_network_failed = isinstance(e, NetworkError)
            self.sync_info_unreadable = isinstance(e, MasterInfoError)
            self.sync_failure_text = failure_status_text(e)
            progress.fail()
            return None
        finally:
            self.is_sync_running = was_sync_running
            set_stage_listener(None)
            if http is not None:
                http.on_retry = None
                http.on_long_wait = None
                http.on_long_wait_end = None
                http.on_progress = None
                progress.set_cancel_handler(None)
            if owns_progress:
                progress.finish()
            QApplication.restoreOverrideCursor()
            self.tb_sync.setEnabled(True)

    def reload_after_sync_pull(self) -> None:
        clear_calendar_cache()
        self.table_model.reload()
        self.payment_model.select()
        self.update_responsible_models(update_widgets=True)
        self.update_filters_and_select()
        self.on_currentevent_change()

    def refresh_on_date_change(self) -> None:
        today: QDate = QDate.currentDate()
        if today == self.last_real_date or QApplication.activeModalWidget() is not None:
            return
        self.last_real_date = today
        working_date: QDate | None = self.table_model.working_date
        if working_date is not None and working_date > today:
            self.update_working_date_widgets()
            return
        self.save_note()
        self.table_model.set_working_date(None)
        self.default_payment_date = today
        self.update_working_date_widgets()
        self.update_filters_and_select()
        self.on_currentevent_change()

    def open_sync_settings_dialog(self) -> None:
        if run_dialog(SyncSettingsDialog(self.settings_handler, self)) == QDialog.DialogCode.Accepted:
            self.apply_sync_timer()
            self.update_sync_status()
            QTimer.singleShot(1000, lambda: self.auto_sync(quiet=False))

    def set_update_status(self, text: str) -> None:
        self.la_sbar_update.setText(text)

    def _init_widget_cosmetics(self) -> None:
        self.ui.tv_payment.set_columns_visibility()
        self.update_search_margin(0, 0)
        self.ui.la_emptyinfo.setStyleSheet(f"color: {COLOR_MUTED};")
        self.ui.le_search.setStyleSheet(f"border: 1px solid {COLOR_BORDER};")
        # При изменении размера окна свободное место достаётся таблице, а не боковой панели и не инфопанели
        self.ui.spl_main.setStretchFactor(0, 0)
        self.ui.spl_main.setStretchFactor(1, 1)
        self.ui.spl_workarea.setStretchFactor(0, 1)
        self.ui.spl_workarea.setStretchFactor(1, 0)
        # Контекстное меню таблицы (ActionsContextMenu собирает его из действий виджета)
        menu_separator = QAction(self)
        menu_separator.setSeparator(True)
        if is_viewer():
            self.ui.trw_event.addActions([self.ui.act_edit, menu_separator, self.ui.act_gotocontract,
                                          self.ui.act_documenthistory, self.ui.act_changelog])
        else:
            self.ui.trw_event.addActions([self.ui.act_new, self.ui.act_copy, self.ui.act_copydoc, self.ui.act_edit,
                                          self.ui.act_delete, menu_separator, self.ui.act_gotocontract,
                                          self.ui.act_documenthistory, self.ui.act_changelog])
        for action in self.ui.trw_event.actions():
            action.setIconVisibleInMenu(True)
        self.ui.act_copydoc.setShortcut(QKeySequence("Ctrl+Shift+D"))
        self.ui.act_copydoc.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.ui.act_copydoc.setToolTip(f"{self.ui.act_copydoc.toolTip()} (Ctrl+Shift+D)")
        self.ui.act_changelog.setShortcut(QKeySequence("Ctrl+Shift+H"))
        self.ui.act_changelog.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.ui.act_changelog.setToolTip(f"{self.ui.act_changelog.text()} (Ctrl+Shift+H)")
        # Горячие клавиши, которым не соответствует кнопка тулбара
        for key, slot in (("Ctrl+F", self.ui.le_search.setFocus),
                          ("Ctrl+T", self.toggle_view),
                          ("Ctrl+R", self.reset_filters),
                          ("Ctrl+S", self.save_note)):
            QShortcut(QKeySequence(key), self).activated.connect(slot)
        # Поиск: Esc очищает поле, Enter и стрелка вниз переводят в таблицу
        search_shortcuts = ((Qt.Key.Key_Escape, self.ui.le_search.clear),
                            (Qt.Key.Key_Down, self.focus_view))
        for key, slot in search_shortcuts:
            search_shortcut = QShortcut(QKeySequence(key), self.ui.le_search)
            search_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            search_shortcut.activated.connect(slot)
        self.ui.le_search.returnPressed.connect(self.focus_view)
        # Оплата с клавиатуры: Enter в полях даты и суммы, Del в истории оплат
        if not is_viewer():
            QShortcut(QKeySequence("Ctrl+Z"), self).activated.connect(self.undo_delete_event)
            self.ui.dsb_paymentsum.lineEdit().returnPressed.connect(self.ui.pb_addpayment.click)
            self.ui.de_paymentdate.lineEdit().returnPressed.connect(self.ui.pb_addpayment.click)
            for key in delete_keys():
                delete_payment_shortcut = QShortcut(key, self.ui.tv_payment)
                delete_payment_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
                delete_payment_shortcut.activated.connect(self.ui.pb_deletepayment.click)
        # Начальное состояние: в таблице ничего не выбрано
        for element in (self.ui.act_copy, self.ui.act_edit, self.ui.act_delete,
                        self.ui.pb_addpayment, self.ui.pb_editpayment, self.ui.pb_deletepayment):
            element.setEnabled(False)
        self.ui.tlbr.setContextMenuPolicy(Qt.ContextMenuPolicy.PreventContextMenu)
        self.ui.cmb_responsiblefilter.setView(QListView())  # переключение на натив (белая заливка на hover - баг?)
        # Постоянный вертикальный header
        self.ui.tv_payment.setVerticalHeader(PersistentHeader(Qt.Orientation.Vertical, self.ui.tv_payment))
        # Кнопка очистки комбобокса поиска по ответственному
        self.ui.cmb_responsiblefilter.setEditable(True)
        self.ui.cmb_responsiblefilter.lineEdit().setReadOnly(True)
        self.ui.cmb_responsiblefilter.lineEdit().setClearButtonEnabled(True)
        clear_button = self.ui.cmb_responsiblefilter.lineEdit().findChild(QToolButton)
        if clear_button:
            clear_button.setEnabled(True)
        self.ui.cmb_responsiblefilter.lineEdit().textChanged.connect(lambda text: self.ui.cmb_responsiblefilter.setCurrentIndex(0) if text == "" else None)

    def _apply_viewer_restrictions(self) -> None:
        for widget in (self.ui.label_2, self.ui.de_paymentdate, self.ui.dsb_paymentsum, self.ui.pb_addpayment,
                       self.ui.pb_editpayment, self.ui.pb_deletepayment):
            widget.hide()
        self.ui.te_notes.setReadOnly(True)

    def make_backup(self) -> None:
        if is_viewer():
            return
        # Очистка папки с резервными копиями
        cleanup_ok: bool = clean_backup_folder(self.settings_handler)
        cleanup_ok = clean_service_copies(self.settings_handler) and cleanup_ok
        if not cleanup_ok:
            error_msg = ErrorInfoMessageBox("Не удалось очистить папку с резервными копиями (см. подробности в логе)", parent=self)
            error_msg.exec()
        backup_datetime: QDateTime = save_backup(self.settings_handler, self.db_handler)
        self.set_backup_status("" if backup_datetime.isValid() else "Резервная копия: ОШИБКА СОЗДАНИЯ")


    def get_current_event_index(self) -> QModelIndex:
        return self.ui.trw_event.selectionModel().currentIndex()

    def current_data(self, column: Col, role: int = LiabilityTableModel.dbValueRole) -> Any:
        curr_index: QModelIndex = self.get_current_event_index()
        if not curr_index.isValid():
            return None
        return curr_index.siblingAtColumn(column).data(role)

    def set_data_to_event(self, index: QModelIndex, column: Col, value: Any) -> bool:
        if not index.isValid():
            return False
        if self.table_model.setData(index.siblingAtColumn(column), value):
            return True
        ErrorInfoMessageBox("Не удалось сохранить изменения (подробности см. в логе)", parent=self).exec()
        return False

    def check_event_selection_visibility(self) -> None:
        filtered_out = not bool(self.ui.trw_event.currentIndex().isValid())
        self.actions_on_selection_visibility_changed(filtered_out)

    def actions_on_selection_visibility_changed(self, filtered_out: bool) -> None:
        self.ui.act_copy.setDisabled(filtered_out)
        self.ui.act_edit.setDisabled(filtered_out)
        self.ui.act_delete.setDisabled(filtered_out)
        if filtered_out:
            self.ui.act_copydoc.setEnabled(False)
            self.ui.act_changelog.setEnabled(False)
        if filtered_out or self.current_data(Col.TYPE) != RowType.LIABILITY:
            self.ui.stw_eventinfo.setCurrentIndex(1)

    def check_payment_selection_visibility(self) -> None:
        if self.current_data(Col.PAYMENTTYPE) == PaymentType.REFUND:
            self.ui.pb_editpayment.setDisabled(True)
            self.ui.pb_deletepayment.setDisabled(True)
        else:
            QTimer.singleShot(0, self.check_payment_selection_visibility_delayed)

    def check_payment_selection_visibility_delayed(self):
        filtered_out = not bool(self.ui.tv_payment.currentIndex().isValid())
        self.ui.pb_editpayment.setDisabled(filtered_out)
        self.ui.pb_deletepayment.setDisabled(filtered_out)

    def on_currentevent_change(self, current: QModelIndex = QModelIndex(), previous: QModelIndex = QModelIndex()) -> None:
        # Несохранённая заметка предыдущей строки не должна потеряться при переходе
        self.save_note(previous)
        row_type: RowType = self.current_data(Col.TYPE)
        payment_type: PaymentType = self.current_data(Col.PAYMENTTYPE)
        # Активировать/деактивировать кнопку удаления платежа и
        self.check_payment_selection_visibility()
        # Отобразить только оплаты, относящиеся к текущему платежу
        self.payment_model.update_filter(self.current_data(Col.ID, LiabilityTableModel.qtValueRole))
        self.check_event_selection_visibility()
        if row_type != RowType.LIABILITY:
            for act in (self.ui.act_copy, self.ui.act_edit, self.ui.act_delete):
                act.setEnabled(False)
        self.ui.act_changelog.setEnabled(row_type == RowType.LIABILITY)
        if self.ui.act_view_calendar.isChecked():
            self.calendar_widget.select_event(self.current_data(Col.ID))
        if payment_type == PaymentType.REFUND:
            if not is_viewer():
                self.ui.act_edit.setEnabled(False)
            self.ui.pb_addpayment.setEnabled(False)
            self.ui.pb_editpayment.setEnabled(False)
            self.ui.pb_deletepayment.setEnabled(False)
        else:
            # Без выделения row_type is None - кнопку добавления платежа включаем только если выбрано обязательство
            self.ui.pb_addpayment.setEnabled(row_type == RowType.LIABILITY)
        self.update_eventinfo()

    def toggle_view(self) -> None:
        if self.ui.act_view_calendar.isChecked():
            self.ui.act_view_table.setChecked(True)
        else:
            self.ui.act_view_calendar.setChecked(True)

    def calendar_minimum_height(self) -> int:
        frame_height: int = self.frameGeometry().height() - self.height()
        available: int = self.screen().availableGeometry().height() - frame_height
        return max(self.table_minimum_height, min(self.minimumSizeHint().height(), available))

    def on_view_changed(self, calendar_shown: bool) -> None:
        self.ui.stw_view.setCurrentWidget(self.ui.page_calendar if calendar_shown else self.ui.page_table)
        self.update_calendar_ignored_filters(calendar_shown)
        self.table_model.set_ignore_term_and_period(calendar_shown)
        self.check_export_availability()
        self.setMinimumHeight(self.calendar_minimum_height() if calendar_shown else self.table_minimum_height)
        if calendar_shown:
            event_id = self.current_data(Col.ID)
            if event_id is None:
                self.select_event(self.calendar_widget.current_event_id)
            else:
                self.calendar_widget.select_event(event_id)
        self.focus_view()

    def update_calendar_ignored_filters(self, calendar_shown: bool) -> None:
        tooltip = "В режиме календаря не действует" if calendar_shown else ""
        for switch_button, filter_widget, label, is_active in self.filter_sections:
            if filter_widget not in (self.ui.lw_term, self.ui.wdg_period):
                continue
            switch_button.inactive = calendar_shown
            switch_button.change_style_on_hiding_activefilter(switch_button.switch_state(), is_active())
            filter_widget.setEnabled(not calendar_shown)
            for widget in (switch_button, filter_widget):
                widget.setToolTip(tooltip)

    def focus_view(self) -> None:
        if self.ui.act_view_calendar.isChecked():
            self.calendar_widget.ui.tv_calendar.setFocus()
        else:
            self.ui.trw_event.setFocus()

    def update_eventinfo(self) -> bool:
        current_index: QModelIndex = self.get_current_event_index()
        self.set_bound_document(0)
        if not current_index.isValid():
            self.ui.stw_eventinfo.setCurrentIndex(1)
            return False
        row_type: int = current_index.siblingAtColumn(Col.TYPE).data(LiabilityTableModel.dbValueRole)
        is_event_selected: bool = (row_type == RowType.LIABILITY)
        # Информационная часть отображается только для платежей
        self.ui.stw_eventinfo.setCurrentIndex(int(not is_event_selected))
        # Значения для информационной части
        if row_type == RowType.LIABILITY:
            remain_amount: Decimal = current_index.siblingAtColumn(Col.REMAINAMOUNT).data(LiabilityTableModel.qtValueRole)
            self.ui.la_remainsum.setText(dec_strcommaspace(remain_amount, add_rub=True))
            self.update_contractbound_field(current_index)
            self.ui.la_createdate.setText(str(current_index.siblingAtColumn(Col.INCURRENCEDATE).data()))
            self.ui.la_paymenttype.setText(str(current_index.siblingAtColumn(Col.PAYMENTTYPE).data()).lower())
            self.ui.te_descr.setPlainText(str(current_index.siblingAtColumn(Col.DESCR).data()))
            self.ui.te_notes.setPlainText(str(current_index.siblingAtColumn(Col.NOTES).data()))
            # Сумма платежа по умолчанию равна остатку
            self.ui.dsb_paymentsum.setValue(max(current_index.siblingAtColumn(Col.REMAINAMOUNT).data(LiabilityTableModel.qtValueRole), Decimal(0)))
            # Обновить дату платежа по умолчанию
            self.ui.de_paymentdate.setDate(self.default_payment_date)
            QTimer.singleShot(100, self.settings_handler.update_min_window_width)
        return True

    def set_bound_document(self, document_id: int) -> None:
        self.bound_document_id = document_id
        self.ui.act_gotocontract.setEnabled(bool(document_id))
        self.ui.act_documenthistory.setEnabled(bool(document_id))
        self.ui.act_copydoc.setEnabled(bool(document_id) and self.current_data(Col.PAYMENTTYPE) != PaymentType.REFUND)

    def update_contractbound_field(self, index: QModelIndex) -> None:
        document_id: int = index.siblingAtColumn(Col.CONTRACTDOCUMENTID).data(LiabilityTableModel.qtValueRole)
        title = self.table_model.document_title(document_id) if document_id else None
        self.set_bound_document(document_id if title else 0)
        if title is None:
            self.ui.la_contractbound.setText(self.CONTRACT_NOTBOUND_TEXT)
            self.ui.la_contractbound.setToolTip("")
            return
        link_text: str = f"№ {title.contract_number} от {date_displstr(title.contract_date)}"
        if title.document_name:
            link_text += f" · {title.document_name}"
        self.ui.la_contractbound.setText(f'<a href="#document">{link_text}</a>')
        self.ui.la_contractbound.setToolTip("Открыть документ договора")

    def open_bound_document(self, _=None) -> None:
        title = self.table_model.document_title(self.bound_document_id) if self.bound_document_id else None
        if title is None:
            return
        if self.open_document_dialog(title, self):
            self.update_eventinfo()

    def open_document_dialog(self, title: DocumentTitle, parent: QWidget) -> bool:
        contract = ContractInfo(contractor_id=title.contractor_id,
                                contractor_name=title.contractor_name,
                                contract_id=title.contract_id,
                                contract_number=title.contract_number,
                                contract_date=title.contract_date)
        dlg = ContractDocumentDialog(self.db_handler, self.settings_handler.settings, title.document_id, contract, parent,
                                    self.open_event_view)
        if not run_dialog(dlg):
            return False
        self.table_model.document_titles.clear()
        return True

    def open_document_history(self) -> None:
        title = self.table_model.document_title(self.bound_document_id) if self.bound_document_id else None
        if title is None:
            return
        scope, note, subtitle = document_scope(title.document_name, title.contract_number, title.contract_date,
                                               title.contractor_name)
        run_dialog(ContractHistoryDialog(self.db_handler, scope, title.contractor_id, title.contract_id, self.open_event_view, self,
                                         self.bound_document_id, subtitle, note))

    def change_value_resolvers(self) -> dict[str, Callable[[str], str | None]]:
        def responsible_name(value: str) -> str | None:
            person = self.table_model.personal_dict.get(str_int(value, 0))
            return person[0] if person else None

        def document_name(value: str) -> str | None:
            title = self.table_model.document_title(str_int(value, 0))
            if title is None:
                return None
            return f"{title.contractor_name}, № {title.contract_number} от {date_displstr(title.contract_date)} ({title.document_name})"

        subcategories = {str(code): name for name, code in EventDialog.SUBCATEGORY_COMBOBOX if code}

        return {"responsible": responsible_name, "contractdocument_id": document_name, "subcategory": subcategories.get}

    def open_change_log(self) -> None:
        if self.current_data(Col.TYPE) != RowType.LIABILITY:
            return
        event_id: int = self.current_data(Col.ID, LiabilityTableModel.qtValueRole)
        loaded = self.db_handler.load_changelog(event_id)
        if loaded is None:
            ErrorInfoMessageBox("Не удалось прочитать журнал изменений (подробности см. в логе)", parent=self).exec()
            return
        records, payments = loaded
        title = f"{self.current_data(Col.RECEIVER)} — {self.current_data(Col.NAME)}"
        run_dialog(ChangeLogDialog(build_operations(records, payments, self.change_value_resolvers()), title, self))

    # Общий набор аргументов для set_filters, чтобы не дублировать список из 9 параметров
    def _current_filter_args(self) -> tuple:
        return (self.ui.lw_term.current_term(),
                self.ui.lw_category.current_category(),
                self.ui.le_search.text(),
                self.ui.cmb_responsiblefilter.currentData(),
                self.ui.chb_paytoday.isChecked(),
                str_int(self.settings_handler.settings.value("Common/paidloadperiod", 3), 3),
                self.ui.act_featured.isChecked(),
                self.ui.de_datefrom.value(),
                self.ui.de_dateto.value(),
                PeriodField(self.ui.cmb_perioddate.currentIndex()))

    def update_filters_and_select(self) -> None:
        filter_args = self._current_filter_args()
        self.table_model.set_filters(*filter_args)
        self.ui.trw_event.set_paid_mode(filter_args[0] == TermCategory.PAID)
        term_labeldata, category_labeldata = self.table_model.filter_counters()
        self.ui.lw_term.update_labels(term_labeldata)
        self.ui.lw_category.update_labels(category_labeldata)
        self.ui.trw_event.span_columns()
        self.ui.pb_resetfilters.setEnabled(self.any_filter_active())
        self.update_view_button_state()

    def update_view_button_state(self) -> None:
        featured: bool = self.ui.act_featured.isChecked()
        font_style: str = f"font-size: {FontSize.LARGE - 1}pt;"
        highlight: str = f"background-color: {COLOR_SELECTION}; border: 1px solid {COLOR_ACCENT_BORDER}; border-radius: 3px;"
        self.tb_view.setStyleSheet(f"QToolButton {{ {font_style} {highlight if featured else ''} }}")
        self.tb_view.setToolTip(f"{self.view_tooltip}\nВключён фильтр: На контроле" if featured else self.view_tooltip)

    def any_filter_active(self) -> bool:
        return (any(is_active() for *_, is_active in self.filter_sections)
                or self.ui.chb_paytoday.isChecked()
                or self.ui.act_featured.isChecked()
                or bool(self.ui.le_search.text()))

    def update_search_margin(self, _minimum: int, maximum: int) -> None:
        scrollbar_width: int = self.ui.sa_eventfilter.verticalScrollBar().sizeHint().width() if maximum > 0 else 0
        right_margin: int = 9 + scrollbar_width
        self.ui.pb_resetfilters.setStyleSheet(
            f"QPushButton {{border: 1px solid {COLOR_BORDER}; padding: 3px; background-color: {COLOR_SUBTLE_BG}; "
            f"margin: 9px {right_margin}px 0px 9px;}}\n"
            f"QPushButton:hover {{background-color: {COLOR_ACCENT_BG};}}\n"
            f"QPushButton:disabled {{color: {COLOR_MUTED};}}")
        self.ui.horizontalLayout_search.setContentsMargins(9, 3, right_margin, 3)

    FILTER_DEFAULTS: tuple = (0, 0, 0, False, "", False, None, None, 0)

    def filter_state(self) -> tuple:
        return (self.ui.lw_term.currentRow(), self.ui.lw_category.currentRow(),
                self.ui.cmb_responsiblefilter.currentIndex(), self.ui.chb_paytoday.isChecked(),
                self.ui.le_search.text(), self.ui.act_featured.isChecked(),
                self.ui.de_datefrom.value(), self.ui.de_dateto.value(), self.ui.cmb_perioddate.currentIndex())

    def apply_filter_state(self, state: tuple) -> None:
        term_row, category_row, responsible_row, paytoday, search_text, featured, date_from, date_to, period_field = state
        blocked_widgets: tuple = (self.ui.lw_term, self.ui.lw_category,
                                  self.ui.cmb_responsiblefilter, self.ui.chb_paytoday,
                                  self.ui.le_search, self.ui.act_featured, self.ui.de_datefrom, self.ui.de_dateto,
                                  self.ui.cmb_perioddate)
        for widget in blocked_widgets:
            widget.blockSignals(True)
        self.ui.lw_term.setCurrentRow(term_row)
        self.ui.lw_category.setCurrentRow(category_row)
        self.ui.cmb_responsiblefilter.setCurrentIndex(responsible_row)
        self.ui.chb_paytoday.setChecked(paytoday)
        self.ui.le_search.setText(search_text)
        self.ui.act_featured.setChecked(featured)
        for date_edit, value in ((self.ui.de_datefrom, date_from), (self.ui.de_dateto, date_to)):
            if value is None:
                date_edit.clear_date()
            else:
                date_edit.setDate(value)
                date_edit.update_clear_action()
        self.ui.cmb_perioddate.setCurrentIndex(period_field)
        for widget in blocked_widgets:
            widget.blockSignals(False)

        # Заголовки свёрнутых секций могли остаться подкрашенными как активные
        for switch_button, filter_widget, label, is_active in self.filter_sections:
            switch_button.change_style_on_hiding_activefilter(switch_button.switch_state(), is_active())
        self.update_filters_and_select()

    def reset_filters(self) -> None:
        self.apply_filter_state(self.FILTER_DEFAULTS)

    def check_export_availability(self) -> None:
        calendar_shown: bool = self.ui.act_view_calendar.isChecked()
        available: bool = self.table_model.stored_count > 0 and not calendar_shown
        self.ui.act_export.setEnabled(available)
        if calendar_shown:
            reason = "Экспорт доступен только в виде таблицы"
        elif not available:
            reason = "Нет платежей для экспорта по текущим фильтрам"
        else:
            reason = ""
        self.ui.act_export.setToolTip(f"{self.export_tooltip}\n{reason}" if reason else self.export_tooltip)

    def save_note(self, index: QModelIndex | None = None) -> bool:
        if is_viewer():
            return False
        note_index: QModelIndex = self.get_current_event_index() if index is None else index
        if not note_index.isValid():
            return False
        if note_index.siblingAtColumn(Col.TYPE).data(LiabilityTableModel.dbValueRole) != RowType.LIABILITY:
            return False
        note_text: str = self.ui.te_notes.toPlainText()
        if note_index.siblingAtColumn(Col.NOTES).data(LiabilityTableModel.dbValueRole) == note_text:
            return False
        return self.set_data_to_event(note_index, Col.NOTES, note_text)

    def make_new_payment(self) -> bool:
        if is_viewer():
            return False
        date: QDate = self.ui.de_paymentdate.date()
        amount: Decimal = Decimal(str(self.ui.dsb_paymentsum.value()))

        if amount == 0:
            ErrorInfoMessageBox("Введите сумму оплаты, отличную от нуля", parent=self).exec()
            self.ui.dsb_paymentsum.setFocus()
            self.ui.dsb_paymentsum.selectAll()
            return False
        total = self.current_data(Col.TOTALAMOUNT, LiabilityTableModel.qtValueRole)
        remain = self.current_data(Col.REMAINAMOUNT, LiabilityTableModel.qtValueRole)
        event_id = self.current_data(Col.ID, LiabilityTableModel.qtValueRole)
        paid_amount = self.db_handler.load_paid_amount(event_id)
        if paid_amount is not None:
            remain = total - paid_amount
        sign = -1 if total < 0 else 1
        paid = total - remain
        if sign * (paid + amount) < 0:
            ErrorInfoMessageBox(f"Сумма возврата ({dec_strcommaspace(abs(amount))}) превышает сумму оплат по платежу ({dec_strcommaspace(abs(paid))})", parent=self).exec()
            return False
        if sign * amount > sign * remain:
            ErrorInfoMessageBox(f"Сумма оплаты ({dec_strcommaspace(abs(amount))}) превышает остаток задолженности ({dec_strcommaspace(abs(remain))})", parent=self).exec()
            return False
        working_date: QDate = self.liability_store.current_date
        if date > working_date:
            if self.table_model.working_date is None:
                text = f"Выбранная дата ({date_displstr(date)}) больше текущей даты. Уверены, что хотите продолжить?"
            else:
                text = (f"Выбранная дата ({date_displstr(date)}) больше рабочей даты ({date_displstr(working_date)}). "
                        f"Уверены, что хотите продолжить?")
            msg_box = YesNoMessagebox(text, self)
            if msg_box.exec() == YesNoMessagebox.NO_RETURN_VALUE:
                return False
        if self.payment_model.append_row([self.current_data(Col.ID),
                                         date_str(date),
                                         str(amount),
                                         date_str(QDate.currentDate())]):
            self.table_model.load_payment_totals()
            self.update_filters_and_select()
            self.update_eventinfo()
            return True
        else:
            return False

    def delete_payment(self) -> bool:
        if is_viewer():
            return False
        if is_selection_filteredout(self.payment_proxy_model, self.ui.tv_payment):
            return False
        current_index: QModelIndex = self.payment_proxy_model.mapToSource(self.ui.tv_payment.selectionModel().currentIndex())
        payment_id: int = current_index.siblingAtColumn(PaymentField.ID).data(PaymentHistoryTableModel.qtValueRole)
        info = self.db_handler.read_payment_info(payment_id)
        if info is None:
            ErrorInfoMessageBox("Не удалось прочитать платеж для этой оплаты (подробности см. в логе)", parent=self).exec()
            return False
        if not delete_payment_confirmed(self.db_handler, info, self):
            return False
        self.table_model.refresh_event(info.event_id)
        self.payment_model.update_filter()
        self.update_filters_and_select()
        self.update_eventinfo()
        return True

    def edit_payment(self) -> bool:
        if is_viewer() or not self.ui.pb_editpayment.isEnabled():
            return False
        if is_selection_filteredout(self.payment_proxy_model, self.ui.tv_payment):
            return False
        current_index: QModelIndex = self.payment_proxy_model.mapToSource(self.ui.tv_payment.selectionModel().currentIndex())
        payment_id: int = current_index.siblingAtColumn(PaymentField.ID).data(PaymentHistoryTableModel.qtValueRole)
        if not self.open_payment_amount_dialog(payment_id, None, self):
            return False
        self.table_model.refresh_event(self.current_data(Col.ID, LiabilityTableModel.qtValueRole))
        self.payment_model.update_filter()
        self.update_filters_and_select()
        self.update_eventinfo()
        return True

    def open_event_dialog(self, edit: bool = False, copy: bool = False, initial_amount: Decimal | None = None,
                          parent: QWidget | None = None, from_statement: bool = False,
                          payment_date: date | None = None, current_index: QModelIndex | None = None,
                          bind_document_id: int = 0) -> bool:
        if is_viewer() and not edit:
            return False
        curr_index: QModelIndex = self.get_current_event_index() if current_index is None else current_index

        if edit or copy:
            if not curr_index.isValid():
                self.warn_selection_lost()
                return False
            is_current_paid = True if FilterFlags.PAID in curr_index.siblingAtColumn(Col.FILTERFLAGS).data(LiabilityTableModel.qtValueRole) else False

        responsible_model: ResponsibleCategorySortModel = self.responsible_partial_sorted_model
        if edit or copy:
            # Модели ответственных могли не загрузиться при старте (например, сбой чтения персонала)
            if not self.responsible_partial_model:
                self.warn_personal_unavailable()
                return False
            responsible_id = curr_index.siblingAtColumn(Col.RESPONSIBLE).data(LiabilityTableModel.qtValueRole)
            matches = self.responsible_partial_model.match(self.responsible_partial_model.index(0, 0), Qt.ItemDataRole.UserRole,
                                                           responsible_id, hits=1, flags=Qt.MatchFlag.MatchExactly)
            if not matches:
                responsible_model = self.responsible_full_sorted_model
        if not responsible_model:
            self.warn_personal_unavailable()
            return False

        event_dialog: EventDialog = EventDialog(final_proxy_model=self.table_model, responsible_model=responsible_model, payment_model= self.payment_model,
                                                settings_handler=self.settings_handler, db_handler=self.db_handler, edit_mode=edit, copy_mode=copy, current_index=curr_index, initial_amount=initial_amount,
                                                from_statement=from_statement, payment_date=payment_date, view_mode=is_viewer(),
                                                bind_document_id=bind_document_id, parent=parent or self)
        if run_dialog(event_dialog):
            if not edit:
                set_due_filter = False
                if copy:
                    if is_current_paid:
                        set_due_filter = True
                self.select_new_event(set_due_filter)
            else:
                self.table_model.load_payment_totals()
                self.update_filters_and_select()
                self.update_eventinfo()
            return True
        else:
            return False

    def select_new_event(self, set_due_filter: bool) -> None:
        self.table_model.load_payment_totals()
        self.ui.trw_event.selectionModel().clear()
        if set_due_filter:
            self.ui.lw_term.setCurrentRow(0)
        self.update_filters_and_select()
        # ищем и выделяем новую строку
        last_id: int = self.table_model.last_inserted_id

        index_to_select: QModelIndex = self.table_model.index_by_id(last_id)
        if index_to_select.isValid():
            self.ui.trw_event.skip_restore_selection = True
            self.ui.trw_event.selectionModel().setCurrentIndex(index_to_select, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)

    def open_copydoc_dialog(self) -> bool:
        if is_viewer():
            return False
        curr_index: QModelIndex = self.get_current_event_index()
        if not curr_index.isValid():
            self.warn_selection_lost()
            return False
        title = self.table_model.document_title(self.bound_document_id) if self.bound_document_id else None
        if title is None or curr_index.siblingAtColumn(Col.PAYMENTTYPE).data(LiabilityTableModel.qtValueRole) == PaymentType.REFUND:
            return False

        is_current_paid = FilterFlags.PAID in curr_index.siblingAtColumn(Col.FILTERFLAGS).data(LiabilityTableModel.qtValueRole)
        copydoc_dialog = CopyDocDialog(final_proxy_model=self.table_model, db_handler=self.db_handler, settings_handler=self.settings_handler,
                                       current_index=curr_index, title=title, parent=self)
        if not run_dialog(copydoc_dialog):
            return False
        self.select_new_event(is_current_paid)
        return True

    def open_monthly_dialog(self) -> None:
        if is_viewer():
            return
        run_dialog(MonthlyDialog(self.db_handler, self.create_monthly_event, self.open_event_view, self.settings_handler.settings,
                                 self.open_document_dialog, parent=self))

    def create_monthly_event(self, entry: MonthlyEntry, month: QDate, full_form: bool, parent: QWidget) -> bool:
        template = build_monthly_template(self.db_handler, entry.title.document_id, month)
        if template is None:
            return self.open_event_dialog(parent=parent, bind_document_id=entry.title.document_id)
        source_model = template_model(template)
        template_index = source_model.index(0, 0)
        if full_form:
            return self.open_event_dialog(copy=True, current_index=template_index, parent=parent)
        copydoc_dialog = CopyDocDialog(final_proxy_model=self.table_model, db_handler=self.db_handler, settings_handler=self.settings_handler,
                                       current_index=template_index, title=entry.title, parent=parent, monthly=template)
        if not run_dialog(copydoc_dialog):
            return False
        self.select_new_event(False)
        return True

    def warn_selection_lost(self) -> None:
        msg = ErrorInfoMessageBox("Выбранный платеж больше не отображается в таблице - вероятно, изменились условия "
                                  "фильтрации. Выберите платеж заново.", is_info=True, parent=self)
        msg.exec()

    def warn_personal_unavailable(self) -> None:
        msg = ErrorInfoMessageBox("Не удалось получить список ответственных (подробности см. в логе). "
                                  "Проверьте настройки и файл персонала.", parent=self)
        msg.exec()

    def delete_event(self) -> bool:
        if is_viewer():
            return False
        curr_index: QModelIndex = self.get_current_event_index()
        if not curr_index.isValid():
            self.warn_selection_lost()
            return False
        msg_box = YesNoMessagebox("Платеж будет удален вместе с историей его оплат. "
                                  f"Отменить удаление можно сочетанием {native_text('Ctrl+Z')}, пока вы не удалите другой платеж "
                                  "или не закроете программу. Продолжить?",
                                  self, cancel_by_default=True)
        if msg_box.exec() == YesNoMessagebox.YES_RETURN_VALUE:
            event_id: int = self.current_data(Col.ID, LiabilityTableModel.qtValueRole)
            deleted_row: int = curr_index.row()
            backup = self.db_handler.load_event_backup(event_id)
            deleted: bool = self.db_handler.run_in_transaction(
                lambda: self.db_handler.delete_payments_by_event(event_id) and self.table_model.delete_event(event_id))
            if not deleted:
                self.table_model.reload()
                self.update_filters_and_select()
                ErrorInfoMessageBox("Не удалось удалить платеж (подробности см. в логе)", parent=self).exec()
                return False
            self.deleted_event = backup
            # Удаление строки не вызывает currentChanged
            self.on_currentevent_change()
            self.update_filters_and_select()
            self.select_neighbor_event(deleted_row)
            if self.deleted_event:
                self.ui.statusBar.showMessage(f"Платеж удален. {native_text('Ctrl+Z')} - отменить удаление", 15000)
            return True
        return False

    def select_neighbor_event(self, row: int) -> None:
        row_count: int = self.table_model.rowCount()
        for neighbor_row in (row, row - 1, *range(row + 1, row_count), *range(row - 2, -1, -1)):
            if not 0 <= neighbor_row < row_count:
                continue
            index: QModelIndex = self.table_model.index(neighbor_row, 0)
            if index.siblingAtColumn(Col.TYPE).data(LiabilityTableModel.dbValueRole) == RowType.LIABILITY:
                self.ui.trw_event.selectionModel().setCurrentIndex(
                    index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
                self.ui.trw_event.scrollTo(index)
                return

    def undo_delete_event(self) -> bool:
        if is_viewer() or self.deleted_event is None:
            return False
        event, payments = self.deleted_event
        if not self.table_model.restore_event(event, payments):
            self.table_model.reload()
            self.update_filters_and_select()
            ErrorInfoMessageBox("Не удалось восстановить платеж (подробности см. в логе)", parent=self).exec()
            return False
        self.deleted_event = None
        self.select_new_event(False)
        self.ui.statusBar.showMessage("Удаление отменено, платеж восстановлен", 5000)
        return True

    def open_settings_dialog(self) -> None:
        settings_dialog: SettingsDialog = SettingsDialog(self.settings_handler, self.db_handler, self)
        run_dialog(settings_dialog)
        self.on_currentevent_change()
        self.table_model.reload()
        self.update_filters_and_select()
        self.update_sync_status()

    def open_manual_dialog(self, page: str = "", owner: QWidget | None = None) -> None:
        if not ManualDialog.is_available():
            ErrorInfoMessageBox("Руководство не найдено. Переустановите программу или обратитесь к ответственному за программу",
                                parent=self).exec()
            return
        if self.manual_dialog is None:
            self.manual_dialog = ManualDialog(self.settings_handler)
        self.manual_dialog.set_owner(owner or self)
        self.manual_dialog.show_manual(page)

    def open_fees_dialog(self, csv_path: str = "", statement_fee_totals: dict | None = None,
                         parent: QWidget | None = None) -> None:
        if is_viewer():
            return
        fees_dialog: FeeDialog = FeeDialog(self.settings_handler, self.db_handler, self.table_model, self.payment_model,
                                           parent or self, csv_path, statement_fee_totals)
        run_dialog(fees_dialog)
        self.table_model.reload()
        self.update_filters_and_select()

    def open_matching_dialog(self) -> None:
        if is_viewer():
            matching_dialog: MatchingDialog = MatchingDialog(
                self.settings_handler, self.db_handler,
                lambda amount, fee_date, dialog: False,
                lambda entry, new_amount, dialog: self.open_event_view(entry.event_id, dialog),
                self.open_fees_dialog, self)
        else:
            matching_dialog = MatchingDialog(
                self.settings_handler, self.db_handler,
                lambda amount, fee_date, dialog: self.open_event_dialog(initial_amount=amount, parent=dialog, from_statement=True,
                                                                        payment_date=fee_date),
                lambda entry, new_amount, dialog: self.open_payment_amount_dialog(entry.payment_id, new_amount, dialog),
                self.open_fees_dialog, self)
        run_dialog(matching_dialog)
        self.table_model.reload()
        self.payment_model.update_filter()
        self.update_filters_and_select()

    def reveal_event(self, event_id: int | None, parent: QWidget) -> QModelIndex:
        index: QModelIndex = QModelIndex() if event_id is None else self.table_model.index_by_id(event_id)
        if index.isValid():
            return index
        store: LiabilityStore = self.table_model.store
        term: TermCategory | None = None if event_id is None else store.term_to_show(event_id)
        if term is None:
            ErrorInfoMessageBox("Этот платеж не загружен в таблицу: он оплачен раньше периода показа оплаченных платежей "
                                "из настроек. Увеличьте период и повторите.", is_info=True, parent=parent).exec()
            return QModelIndex()
        if not store.hidden_only_by_term(event_id):
            self.reset_filters()
        if self.ui.lw_term.current_term() != term:
            self.ui.lw_term.setCurrentRow(int(term))
        return self.select_event(event_id)

    def select_event(self, event_id: int | None) -> QModelIndex:
        index: QModelIndex = QModelIndex() if event_id is None else self.table_model.index_by_id(event_id)
        if index.isValid():
            self.ui.trw_event.skip_restore_selection = True
            self.ui.trw_event.selectionModel().setCurrentIndex(
                index, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)
        return index

    def open_event_view(self, event_id: int | None, parent: QWidget) -> bool:
        saved_filters: tuple = self.filter_state()
        saved_event_id: int | None = self.current_data(Col.ID)
        try:
            index: QModelIndex = self.reveal_event(event_id, parent)
            if not index.isValid():
                return False
            return self.open_event_dialog(edit=True, parent=parent, current_index=index)
        finally:
            if self.filter_state() != saved_filters:
                self.apply_filter_state(saved_filters)
                self.select_event(saved_event_id)

    def open_payment_amount_dialog(self, payment_id: int, new_amount: Decimal | None, parent: QWidget) -> bool:
        info = self.db_handler.read_payment_info(payment_id)
        if info is None:
            ErrorInfoMessageBox("Не удалось прочитать платеж для этой оплаты (подробности см. в логе)", parent=parent).exec()
            return False
        return run_dialog(PaymentAmountDialog(self.db_handler, info, new_amount, parent,
                                                self.liability_store.current_date.toPython())) == QDialog.DialogCode.Accepted

    def open_export_dialog(self) -> bool:
        if self.table_model.rowCount() == 0:
            msg = ErrorInfoMessageBox("Экспортировать нечего: в таблице нет ни одного платежа. "
                                      "Измените условия фильтрации или поиска.", is_info=True, parent=self)
            msg.exec()
            return False
        dlg: ExportDialog = ExportDialog(self.xls_writer, self.ui.trw_event.get_columnvisibility_list(), self)
        return run_dialog(dlg) == QDialog.DialogCode.Accepted

    def open_finplan_dialog(self) -> None:
        year: int = QDate().currentDate().year()
        dlg: FinPlanDialog = FinPlanDialog(self.db_handler, self.settings_handler, year, self)
        run_dialog(dlg)

    def open_fulfillment_dialog(self) -> None:
        dlg: FulfillmentOptionDialog = FulfillmentOptionDialog(self.db_handler, self.settings_handler, self)
        run_dialog(dlg)

    def open_chart_dialog(self) -> None:
        if is_viewer():
            return
        run_dialog(ChartChoiceDialog(self, self.settings_handler, self.open_event_view))

    def open_contractor_dialog(self) -> None:
        run_dialog(ContractorDialog(self.db_handler, self.settings_handler.settings, self.open_event_view, self))
        self.table_model.document_titles.clear()
        self.update_eventinfo()

    def update_responsible_models(self, update_widgets: bool) -> bool:
        personal_data = self.db_handler.load_personal_data(as_dict=True)
        if not (personal_data and self.table_model):
            log.w("Не удалось обновить модели ответственных: данные персонала недоступны")
            return False

        self.table_model.personal_dict = personal_data[0]
        self.personal_frequency_bycategory_dict = personal_data[1]

        self.responsible_partial_model = ResponsibleModel(only_active_personal=True)
        self.responsible_partial_model.setup_model(self.table_model.personal_dict)
        self.responsible_full_model = ResponsibleModel(only_active_personal=False)
        self.responsible_full_model.setup_model(self.table_model.personal_dict)

        self.responsible_partial_sorted_model: ResponsibleCategorySortModel = ResponsibleCategorySortModel(
            self.personal_frequency_bycategory_dict)
        self.responsible_partial_sorted_model.setSourceModel(self.responsible_partial_model)
        self.responsible_full_sorted_model: ResponsibleCategorySortModel = ResponsibleCategorySortModel(
            self.personal_frequency_bycategory_dict)
        self.responsible_full_sorted_model.setSourceModel(self.responsible_full_model)
        self.responsible_full_sorted_model.sort(0, Qt.SortOrder.AscendingOrder)
        self.responsible_partial_sorted_model.sort(0, Qt.SortOrder.AscendingOrder)

        if update_widgets:
            responsible_id = self.ui.cmb_responsiblefilter.currentData(Qt.ItemDataRole.UserRole)
            self.responsible_full_model.sort(0)
            self.ui.cmb_responsiblefilter.setModel(self.responsible_full_model)
            responsible_row = self.ui.cmb_responsiblefilter.findData(responsible_id, Qt.ItemDataRole.UserRole)
            self.ui.cmb_responsiblefilter.setCurrentIndex(max(responsible_row, 0))

        return True

    def closeEvent(self, event, /):
        if self.is_sync_busy():
            event.ignore()
            self.ui.statusBar.showMessage("Идет синхронизация. Дождитесь её окончания и закройте программу снова", 10000)
            return
        self.save_note()
        try:
            can_close: bool = self.confirm_exit_with_sync()
        except Exception as e:
            log.e(f"Сбой синхронизации при выходе: {e!r}")
            can_close = YesNoMessagebox("Не удалось отправить изменения в общую базу из-за непредвиденной ошибки (подробности в логе). "
                                        "Закрыть программу без отправки?", self).exec() == YesNoMessagebox.YES_RETURN_VALUE
        if not can_close:
            event.ignore()
            return
        self.settings_handler.save_settings()
        event.accept()
