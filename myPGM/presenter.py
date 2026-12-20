import os
import json
import hashlib
import logging
import time
import numpy as np
from copy import deepcopy
from importlib.metadata import PackageNotFoundError, version
from PyQt5.QtWidgets import QListWidgetItem
from PyQt5.QtCore import Qt, QFileInfo, QObject, QTimer
from myPGM.data_model import PressureGaugeDataObject
from myPGM.session_backup import SessionBackup, write_json
from myPGM.settings import setting
import myPGM.calibrations
import myPGM.fit_models
from myPGM.helpers import pressure_valid, spectro_calibration_reader, PressureCalculationFailed
from myPGM.ui import dialogs

logger = logging.getLogger(__name__)



def _fmt_err(value):
    """Fit uncertainty for log messages (2 significant digits, n/a if none)."""
    return "n/a" if value is None else f"{value:.2g}"


# spectrometer calibration label when no file is loaded (DESIGN.md §1, Spectrometer card)
NO_SPECTRO_CALIBRATION = "No calibration file"


def get_app_version():
    try:
        return version("myPGM")
    except PackageNotFoundError:
        # Running from source tree without installed package metadata.
        return "dev"

class Presenter(QObject):

    def __init__(self, model, view, test_mode=False, demo=False, backup_dir=None):
        """test_mode: load the example spectra (used by the tests).
        demo: load them as a fitted example session (python run.py --demo).
        backup_dir: folder for the automatic session backup (None: no backup)."""
        super().__init__()
        self.model = model
        self.view = view
        self.test_mode = test_mode
        self.current_selected_file = None
        self.current_directory = None
        self.corrected_spectro_x = None
        self.corrected_spectro_name = None     # its file name, shown next to "Use"
        self.example_files = [
                "Example_diam_Raman.asc",
                "Example_Ruby_1.asc",
                "Example_Ruby_2.asc",
                "Example_Ruby_3.asc",
                "Example_H2.txt",
            ]
        # demo session: (file, calibration, fit model, Pm in bar), as one membrane
        # loading run, with the H2 vibron used as a second gauge at the last step
        self.example_fits = [
                ("Example_Ruby_1.asc", "Ruby2020", "Double Voigt", 8.0),
                ("Example_Ruby_2.asc", "Ruby2020", "Double Voigt", 15.0),
                ("Example_Ruby_3.asc", "Ruby2020", "Double Voigt", 24.0),
                ("Example_H2.txt", "H2 Vibron <30GPa", "Single Voigt", 27.0),
            ]
        self.ordered_files_to_display = []
        self.buffer = PressureGaugeDataObject()
        self.additional_buffer = PressureGaugeDataObject()
        self.app_version = get_app_version()
        self.session_path = None            # where "Save session" writes, None: asks
        self._update_window_title()

        self.initialize_calibrations_menu()
        self.initialize_fit_models_menu()
        self.initialize_buffer()
        self.view.PvPmTableWindow.set_data_manager(self.model)
        self.view.PvPmPlotWindow.set_data_manager(self.model)
        self.view.PvPmTableWindow.table_widget.recall_requested.connect(self.recall_from_table)
        self.view.PvPmTableWindow.table_changed.connect(self.update_PvPm_table)

        #? Setup Signal-Slot interactions
        self.view.fit_model_combo.currentIndexChanged.connect(self.update_fit_model)

        self.view.file_list_widget.object_selected.connect(self.file_selected_from_file_list)
        self.view.file_list_widget.set_object_lookup(self.model.get)
        self.view.file_list_widget.add_button.clicked.connect(self.add_new_file)
        self.view.file_list_widget.delete_button.clicked.connect(self.delete_current_file)
        self.view.file_list_widget.selectdir_button.clicked.connect(self.set_current_directory)
        self.view.file_list_widget.loadlatest_button.clicked.connect(self.add_latest_file)

        self.view.file_list_widget.moveup_button.clicked.connect(self.move_up)
        self.view.file_list_widget.movedown_button.clicked.connect(self.move_down)

        self.view.smoothing_factor.valueChanged.connect(self.smoothen)

        self.view.start_auto_fit_signal.connect(self.fit_current_file)
        self.view.fit_from_click_signal.connect(self.fit_current_file)
        self.view.add_current_fit_signal.connect(self.add_current_fit_to_table)

        self.view.CHullBg_button.clicked.connect(self.subtract_auto_bg)
        self.view.ResetBg_button.clicked.connect(self.reset_bg)
        self.view.subtract_ManualBg_signal.connect(self.subtract_manual_bg)

        self.view.Spectro_use_button.toggled.connect(self.toggle_spectro_calib)
        self.view.LoadSpectro_button.clicked.connect(self.load_spectro_calibration)

        self.view.open_session_signal.connect(self.load_session)
        self.view.save_session_signal.connect(self.save_session)
        self.view.save_session_as_signal.connect(lambda: self.save_session(save_as=True))
        self.view.theme_switched.connect(self.on_theme_switched)

        self.view.add_point_requested.connect(self.add_current_PToolbox_to_table)
        self.view.files_dropped.connect(self._add_files)
        self.view.demo_requested.connect(self.load_demo)

        if self.test_mode or demo:
            self.initialize_example()
        if demo:
            self.fit_examples()

        # unsaved changes: compared with the content at start / last save or load
        self._saved_fingerprint = self._content_fingerprint()
        self.view.close_guard = self.confirm_close

        # automatic backup of the session, recovered after a crash (offer_recovery)
        self.backup_dir = backup_dir
        self.backup = SessionBackup(backup_dir) if backup_dir is not None else None
        self._recovery_path = None              # backup offered in the recovery banner
        self.view.recovery_banner.recover_clicked.connect(self.recover_session)
        self.view.recovery_banner.discard_clicked.connect(self.discard_recovery)
        self.autosave_timer = None
        if self.backup is not None:
            self.autosave_timer = QTimer(self)
            self.autosave_timer.timeout.connect(self.autosave)
        self.apply_autosave_settings()
        self.view.settings_saved.connect(self.apply_autosave_settings)

    ##################################################################################""
        #? Methods 

    def initialize_calibrations_menu(self):
        # copies owned by this window: editing x0 or T0 updates the calibration's
        # default (on_x0_edited), which must not change the module objects shared
        # by every window
        calib_dict = {a.name: deepcopy(a) for a in myPGM.calibrations.calib_list}
        self.view.ptoolbox.initialize(calib_dict)
        self.view.additional_toolbox_window.initialize(calib_dict)

    def _show_error(self, text, title="Error"):
        # every error shown to the user is also kept in the log
        logger.warning("%s: %s", title, text.replace("\n", " "))
        self._error_dialog(text, title)

    def _error_dialog(self, text, title):
        # over the main window (without a parent it could open behind it)
        dialogs.show_error(self.view, title, text)

    def _get_spectro_reference_object(self):
        if self.current_selected_file is not None:
            obj = self.model.get(self.current_selected_file, None)
            if obj is not None and obj.original_data is not None:
                return obj

        for obj in self.model.values():
            if obj.original_data is not None:
                return obj

        return None

    def _validate_spectro_calibration(self, corrected_spectro_x):
        if corrected_spectro_x is None or len(corrected_spectro_x) == 0:
            raise RuntimeError("Calibration file is empty or could not be parsed.")

        reference_obj = self._get_spectro_reference_object()
        if reference_obj is None:
            return

        reference_x, _ = reference_obj.get_data_to_process()
        if len(corrected_spectro_x) != len(reference_x):
            raise RuntimeError(
                "Calibration file length does not match the loaded spectra "
                f"({len(corrected_spectro_x)} vs {len(reference_x)} points)."
            )

    def _set_spectro_use_checked(self, checked):
        was_blocked = self.view.Spectro_use_button.blockSignals(True)
        self.view.Spectro_use_button.setChecked(checked)
        self.view.Spectro_use_button.blockSignals(was_blocked)

    def initialize_fit_models_menu(self):
        model_dict = {a.name: a for a in myPGM.fit_models.model_list}
        self.fit_models = model_dict
        self.view.populate_fit_models_combo(model_dict)
        self.fit_mode = model_dict[self.view.fit_model_combo.currentText()]

    def initialize_buffer(self):
        # Default state at opening 
        self.buffer.calib = self.view.ptoolbox.calibrations["Ruby2020"]
        self.buffer.Pm = 0
        self.buffer.T = 298
        self.buffer.x0 = 694.28
        self.buffer.T0 = 298
        self.buffer.set_x(694.28)

        self.additional_buffer = deepcopy(self.buffer)

        self.view.ptoolbox.set_state_from_buffer(self.buffer)
        self.view.additional_toolbox_window.set_state_from_buffer(self.additional_buffer)
    
        # Connects (both toolboxes share the slots, see _get_toolbox_context)
        for toolbox in (self.view.ptoolbox, self.view.additional_toolbox_window):
            toolbox.calibChanged.connect(self.on_calib_changed)
            toolbox.PmChanged.connect(self.on_Pm_edited)
            toolbox.PChanged.connect(self.on_P_edited)
            toolbox.xChanged.connect(self.on_x_edited)
            toolbox.TChanged.connect(self.on_T_edited)
            toolbox.x0Changed.connect(self.on_x0_edited)
            toolbox.T0Changed.connect(self.on_T0_edited)

    def _select_fit_model(self, name):
        """Select a fit model by name in the combo box (no-op if unknown or already selected)."""
        if name not in self.fit_models:
            return
        ind = self.view.fit_model_combo.findText(name, Qt.MatchExactly)
        if ind >= 0 and ind != self.view.fit_model_combo.currentIndex():
            self.view.fit_model_combo.setCurrentIndex(ind)

    def _get_toolbox_context(self, sender=None):
        src = sender or self.sender()
        if src == self.view.additional_toolbox_window:
            return self.view.additional_toolbox_window, self.additional_buffer
        return self.view.ptoolbox, self.buffer

    @pressure_valid
    def on_Pm_edited(self, Pm):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_Pm(Pm)

    @pressure_valid
    def on_P_edited(self, p):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_P(p)
        toolbox.set_xval(buffer.x)
    
    @pressure_valid
    def on_x_edited(self, x):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_x(x)        
        toolbox.set_Pval(buffer.P)

    @pressure_valid
    def on_T_edited(self, T):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_T(T)        
        toolbox.set_Pval(buffer.P)

    @pressure_valid
    def on_x0_edited(self, x0):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_x0(x0)

        # THE NEW x0 for this gauge is now x0.
        # Update both the buffer's calib copy AND the shared instance in the toolbox
        # so that future files using this calibration start with the updated x0default.
        if buffer.calib is not None:
            buffer.calib.x0default = x0
            if buffer.calib.name in toolbox.calibrations:
                toolbox.calibrations[buffer.calib.name].x0default = x0

        toolbox.set_Pval(buffer.P)

    @pressure_valid
    def on_T0_edited(self, T0):
        toolbox, buffer = self._get_toolbox_context()
        buffer.set_T0(T0)  

        # THE NEW T0 for this gauge is now T0.
        # Update both the buffer's calib copy AND the shared instance in the toolbox.
        if buffer.calib is not None:
            buffer.calib.T0default = T0
            if buffer.calib.name in toolbox.calibrations:
                toolbox.calibrations[buffer.calib.name].T0default = T0
        
        toolbox.set_Pval(buffer.P)

    @pressure_valid
    def on_calib_changed(self, newcalib):
        toolbox, buffer = self._get_toolbox_context()
        # data model method!
        buffer.set_calibration(newcalib)

        if toolbox == self.view.ptoolbox:
            # the fit model goes with the main toolbox: the additional one is a calculator
            self._select_fit_model(getattr(newcalib, "default_fit_model", None))
            if buffer.calib is not None:
                self.view.set_x_axis(buffer.calib)

        # view method
        toolbox.set_state_from_buffer(buffer)

    def file_selected_from_file_list(self, obj_id):
        obj = self.model.get(obj_id, None)
        if obj is None:
            return

        self.current_selected_file = obj_id
        self.view.current_file_label.setText(f"{obj.filename}")
        self.view.set_current_point(obj_id)

        # show this file's own smoothing, without re-applying it
        was_blocked = self.view.smoothing_factor.blockSignals(True)
        self.view.smoothing_factor.setValue(obj.current_smoothing or 1)
        self.view.smoothing_factor.blockSignals(was_blocked)

        if self.view.Spectro_use_button.isChecked():
            if self.corrected_spectro_x is not None:
                try:
                    obj.spectro_recalib(self.corrected_spectro_x)
                except Exception as exc:
                    obj.reset_spectro_recalib()
                    self._set_spectro_use_checked(False)
                    self._show_error(
                        f"Alternative spectrometer calibration disabled for this file: {exc}",
                        title="Calibration mismatch",
                    )
            else:
                self._set_spectro_use_checked(False)
        else:
            obj.reset_spectro_recalib()

        self.update_data_plots(obj_id)
        
        # a fitted file shows its fit in the pressure toolbox
        if obj.fit_result is not None:
            self.buffer = deepcopy(obj)
            self.view.ptoolbox.set_state_from_buffer(self.buffer)

        # fit model combo box is updated.
        if obj.fit_model is not None:
            self._select_fit_model(obj.fit_model.name)

    def add_instance_from_path(self, file_path):
        file_info = QFileInfo(file_path)
        file_name = file_info.fileName()
        a = PressureGaugeDataObject()
        # load first so that an unreadable file does not leave an empty entry
        a.load_spectral_data_file(file_name, file_path)
        a.file_mtime = os.path.getmtime(file_path)     # to recognise an unchanged file
        self.model.add_instance(a)
        logger.debug("Loaded %s (%d points)", file_path, len(a.original_data))

    def _add_files(self, file_paths):
        self.discard_recovery()                 # the banner goes once something is loaded
        failed = []
        for file in file_paths:
            try:
                self.add_instance_from_path(file)
            except Exception as exc:
                failed.append(f"{os.path.basename(file)}: {exc}")
        self.populate_file_list()
        if failed:
            self._show_error("Could not load:\n" + "\n".join(failed), title="File load error")

    def add_new_file(self):
        selected_files = self.view.get_file_via_dialog()
        if selected_files is not None:
            self._add_files(selected_files)

    def set_current_directory(self):
        # a cancelled dialog returns '': the folder already selected is kept
        directory = self.view.select_directory_from_dialog()
        if directory:
            self.current_directory = directory

    @staticmethod
    def _arrival_time(path):
        """When the file arrived in its folder. A copied or moved file can keep its
        modification time (Windows, network shares, sync tools), so the latest of
        the modification time, the creation time (st_birthtime; st_ctime on Windows)
        and the inode change time (st_ctime on macOS and Linux, also set by a copy
        or a move) is used."""
        st = os.stat(path)
        return max(st.st_mtime, st.st_ctime, getattr(st, "st_birthtime", 0))

    def add_latest_file(self):
        if self.current_directory:
            file_names = [
                f
                for f in os.listdir(self.current_directory)
                if os.path.isfile(os.path.join(self.current_directory, f))
                and f.lower().endswith((".asc", ".txt"))
            ]
            if file_names:
                file_names.sort(
                    key=lambda f: self._arrival_time(os.path.join(self.current_directory, f))
                )
                latest_file_name = file_names[-1]
                file = os.path.join(self.current_directory, latest_file_name)
                if self._already_loaded(file):
                    message = f"No new file since {latest_file_name} (already loaded)"
                    self.view.current_file_label.setText(message)
                    logger.info(message)
                    return
                self._add_files([file])
            else:
                self._show_error("No files in selected directory.")
        else:
            self._show_error("No directory selected.")

    @staticmethod
    def _canonical_path(path):
        # the same file can be reached as /tmp/x or /private/tmp/x (links), or with
        # slashes or backslashes and different letter case on Windows
        return os.path.normcase(os.path.realpath(path))

    def _already_loaded(self, file_path):
        """True if this file is in the file list and unchanged since it was loaded."""
        mtime = os.path.getmtime(file_path)
        target = self._canonical_path(file_path)
        return any(o.include_in_filelist and o.full_path is not None
                   and self._canonical_path(o.full_path) == target
                   and o.file_mtime == mtime
                   for o in self.model.values())

    def delete_current_file(self):
        if self.current_selected_file is not None:
            obj_id = self.current_selected_file
            obj = self.model[obj_id]
            message = "No file selected"
            if obj.include_in_table:
                # keep the measured point: it becomes a table-only entry (like points
                # added from the toolbox), deleted once removed from the table
                obj.include_in_filelist = False
                number = [o.id for o in self.model.table_entries()].index(obj_id) + 1
                message = (f"{obj.filename} removed from the file list; "
                           f"its point #{number} is kept in the table")
                logger.info(message)
            else:
                self.model.delete_instance(obj_id)
            self.current_selected_file = None
            self.populate_file_list()
            self.update_PvPm_table()
            self.view.clear_spectrum()
            self.view.current_file_label.setText(message)
        else:
            self._show_error("No file selected to delete.")

    def update_data_plots(self, obj_id, preserve_view=False):
        obj = self.model.get(obj_id, None)
        if obj.original_data is not None:
            data_view_range = None
            deriv_view_range = None
            data_autorange = None
            deriv_autorange = None
            if preserve_view:
                data_vb = self.view.data_widget.plotItem.vb
                deriv_vb = self.view.deriv_widget.plotItem.vb
                data_view_range = self.view.data_widget.plotItem.vb.viewRange()
                deriv_view_range = self.view.deriv_widget.plotItem.vb.viewRange()
                data_autorange = tuple(data_vb.autoRangeEnabled())
                deriv_autorange = tuple(deriv_vb.autoRangeEnabled())
                data_vb.enableAutoRange(x=False, y=False)
                deriv_vb.enableAutoRange(x=False, y=False)

            x, y = obj.get_data_to_process()
            x_min = float(np.min(x))
            x_max = float(np.max(x))

            # only used for the axis units: the spectrum's own calibration if it has
            # one (the buffer may still hold the previously selected spectrum)
            units_source = obj if obj.calib is not None else self.buffer
            self.view.plot_data(x, y, units_source, preserve_view=preserve_view)
            if obj.fit_result is not None:
                self.view.plot_fit(obj.P, obj.fit_model, obj.fit_result, x, y, P_err=obj.P_err)
            self.view.show_background(obj.id, obj.bg is not None)

            self.view.fit_range_selector.setBounds((x_min, x_max))

            if obj.fitting_range is not None:
                sanitized_range = self._sanitize_fitting_range(obj.fitting_range, x_min, x_max)
                obj.fitting_range = sanitized_range
                self.view.fit_range_selector.setRegion(sanitized_range)
            else:
                current_region = self.view.fit_range_selector.getRegion()
                if (not self.view.fit_range_selector_edited) or self._range_needs_reset(current_region, x_min, x_max):
                    self.view.fit_range_selector.setRegion(
                        self._centered_nonzero_range(x_min, x_max)
                    )

            if preserve_view and data_view_range is not None and deriv_view_range is not None:
                self.view.data_widget.plotItem.vb.setRange(
                    xRange=tuple(data_view_range[0]),
                    yRange=tuple(data_view_range[1]),
                    padding=0,
                )
                self.view.deriv_widget.plotItem.vb.setRange(
                    xRange=tuple(deriv_view_range[0]),
                    yRange=tuple(deriv_view_range[1]),
                    padding=0,
                )
                if data_autorange is not None and deriv_autorange is not None:
                    self.view.data_widget.plotItem.vb.enableAutoRange(
                        x=bool(data_autorange[0]),
                        y=bool(data_autorange[1]),
                    )
                    self.view.deriv_widget.plotItem.vb.enableAutoRange(
                        x=bool(deriv_autorange[0]),
                        y=bool(deriv_autorange[1]),
                    )
            
        else:
            logger.info('No data to be plotted.')

    def on_theme_switched(self):
        self.view.PvPmTableWindow.table_widget.updatetable()
        if self.current_selected_file is not None:
            self.update_data_plots(self.current_selected_file, preserve_view=True)

    def _centered_nonzero_range(self, x_min, x_max):
        x_span = max(float(x_max) - float(x_min), 1e-9)
        x_mean = (float(x_min) + float(x_max)) / 2.0
        half_width = max(x_span * 0.15, 1e-6)
        return (x_mean - half_width, x_mean + half_width)

    def _sanitize_fitting_range(self, fit_range, x_min, x_max):
        centered = self._centered_nonzero_range(x_min, x_max)

        if fit_range is None or len(fit_range) != 2:
            return centered

        try:
            low = float(fit_range[0])
            high = float(fit_range[1])
        except (TypeError, ValueError):
            return centered

        if not (np.isfinite(low) and np.isfinite(high)):
            return centered

        if low > high:
            low, high = high, low

        low = max(low, float(x_min))
        high = min(high, float(x_max))

        x_span = max(float(x_max) - float(x_min), 1e-9)
        min_width = max(x_span * 0.02, 1e-6)

        # If the range collapses (typically clipped to one edge), recenter it.
        if (high - low) < min_width:
            return centered

        return (low, high)

    def _range_needs_reset(self, fit_range, x_min, x_max):
        sanitized = self._sanitize_fitting_range(fit_range, x_min, x_max)
        low, high = float(sanitized[0]), float(sanitized[1])
        cur_low = float(fit_range[0]) if fit_range is not None and len(fit_range) == 2 else np.nan
        cur_high = float(fit_range[1]) if fit_range is not None and len(fit_range) == 2 else np.nan

        if not (np.isfinite(cur_low) and np.isfinite(cur_high)):
            return True

        return (abs(cur_low - low) > 1e-12) or (abs(cur_high - high) > 1e-12)

    def smoothen(self, smoothing_factor):
        if self.current_selected_file is None:
            return

        obj = self.model.get(self.current_selected_file, None)
        obj.smoothen(int(smoothing_factor))
        self.update_data_plots(self.current_selected_file)
    
    def subtract_auto_bg(self):
        if self.current_selected_file is None:
            return

        obj = self.model.get(self.current_selected_file, None)
        try:
            obj.convexhull_bg()
        except Exception as exc:
            self._show_error(f"Automatic background failed: {exc}", title="Background error")
            return
        self.update_data_plots(self.current_selected_file)

    def subtract_manual_bg(self, bg):
        if self.current_selected_file is None or bg is None:
            return

        obj = self.model.get(self.current_selected_file, None)
        try:
            obj.subtract_external_bg(bg)
        except Exception as exc:
            self._show_error(f"Manual background failed: {exc}", title="Background error")
            return
        self.update_data_plots(self.current_selected_file, preserve_view=True)
    
    def reset_bg(self):
        if self.current_selected_file is None:
            return

        obj = self.model.get(self.current_selected_file, None)
        obj.reset_bg()
        self.update_data_plots(self.current_selected_file)

    def load_spectro_calibration(self):
        selected_files = self.view.get_file_via_dialog()
        if not selected_files:
            return

        selected_file = selected_files[0]
        file_info = QFileInfo(selected_file)
        file_name = file_info.fileName()

        try:
            corrected_spectro_x = spectro_calibration_reader(selected_file)
            self._validate_spectro_calibration(corrected_spectro_x)
        except Exception as exc:
            self.corrected_spectro_x = None
            self.corrected_spectro_name = None
            self.view.Spectro_filename_label.setText(NO_SPECTRO_CALIBRATION)
            self.view.Spectro_use_button.setChecked(False)
            self._show_error(
                f"Failed to load spectrometer calibration file: {exc}",
                title="Calibration load error",
            )
            return

        self.corrected_spectro_x = corrected_spectro_x
        self.corrected_spectro_name = file_name
        self.view.Spectro_filename_label.setText(file_name)
        logger.debug("Spectrometer calibration loaded from %s", selected_file)

        if self.view.Spectro_use_button.isChecked() and self.current_selected_file is not None:
            obj = self.model.get(self.current_selected_file, None)
            if obj is not None:
                obj.spectro_recalib(self.corrected_spectro_x)
                self.update_data_plots(self.current_selected_file)

        return 
    
    def toggle_spectro_calib(self, checked):
        if self.current_selected_file is None:
            return

        obj = self.model.get(self.current_selected_file, None)
        if checked:
            if self.corrected_spectro_x is None:
                self._set_spectro_use_checked(False)
                return

            try:
                obj.spectro_recalib(self.corrected_spectro_x)
            except Exception as exc:
                obj.reset_spectro_recalib()
                self._set_spectro_use_checked(False)
                self._show_error(
                    f"Alternative spectrometer calibration disabled for this file: {exc}",
                    title="Calibration mismatch",
                )

            self.update_data_plots(self.current_selected_file)
            return

        obj.reset_spectro_recalib()
        self.update_data_plots(self.current_selected_file)

    def populate_file_list(self):
        """Rebuild the file list in display order, the current file still selected."""
        list_widget = self.view.file_list_widget.list_widget
        was_blocked = list_widget.blockSignals(True)       # not a selection by the user
        list_widget.clear()

        self.ordered_files_to_display = [
            obj_id
            for obj_id in self.ordered_files_to_display
            if obj_id in self.model
            and getattr(self.model.get(obj_id), "include_in_filelist", False)
        ]

        for obj in self.model.values():
            if getattr(obj, "include_in_filelist", False) and obj.id not in self.ordered_files_to_display:
                self.ordered_files_to_display.append(obj.id)

        for obj_id in self.ordered_files_to_display:
            obj = self.model.get(obj_id)
            text = f"{obj.filename}"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, obj.id)  # Store only object ID
            list_widget.addItem(item)
        list_widget.blockSignals(was_blocked)
        if self.current_selected_file is not None:
            self.select_file_in_list(self.current_selected_file)

    def select_file_in_list(self, obj_id):
        """Highlight a file in the list, without loading it (the caller does)."""
        list_widget = self.view.file_list_widget.list_widget
        for i in range(list_widget.count()):
            item = list_widget.item(i)
            if item.data(Qt.UserRole) == obj_id:
                was_blocked = list_widget.blockSignals(True)
                list_widget.setCurrentItem(item)
                list_widget.blockSignals(was_blocked)
                return

    def recall_from_table(self, obj_id):
        try:
            obj_id = int(obj_id)
        except (TypeError, ValueError):
            return

        obj = self.model.get(obj_id, None)
        if obj is None:
            return

        # If the entry is tied to a loaded file, reuse the normal file-selection flow.
        if getattr(obj, "include_in_filelist", False):
            self.select_file_in_list(obj_id)
            self.file_selected_from_file_list(obj_id)
            return

        # For table-only entries, restore toolbox state from the recalled object.
        self.current_selected_file = None
        self.view.current_file_label.setText("No file selected")
        self.view.set_current_point(obj_id)
        self.buffer = deepcopy(obj)
        self.view.ptoolbox.set_state_from_buffer(self.buffer)

        if obj.fit_model is not None:
            self._select_fit_model(obj.fit_model.name)

    def move_up(self):
        if self.current_selected_file is not None:
            index = self.ordered_files_to_display.index(self.current_selected_file)
            if index > 0:
                # Swap with the previous item
                self.ordered_files_to_display[index], self.ordered_files_to_display[index - 1] = (
                    self.ordered_files_to_display[index - 1],
                    self.ordered_files_to_display[index],
                )
                self.populate_file_list()

    def move_down(self):
        if self.current_selected_file is not None:
            index = self.ordered_files_to_display.index(self.current_selected_file)
            if index < len(self.ordered_files_to_display) - 1:
                # Swap with the next item
                self.ordered_files_to_display[index], self.ordered_files_to_display[index + 1] = (
                    self.ordered_files_to_display[index + 1],
                    self.ordered_files_to_display[index],
                )
                self.populate_file_list()

    def update_fit_model(self, newind):
        # its tint follows the model kind (view: MainWindow._style_fit_model_combo)
        self.fit_mode = self.fit_models[self.view.fit_model_combo.currentText()]

    def fit_current_file(self, guess=None): 
        if self.current_selected_file is not None:

            obj = self.model.get(self.current_selected_file, None)

            try:
                # The fit is done on a copy, kept only if it succeeds: a failed fit
                # must not leave obj (possibly a table point) with the new calibration
                # and its old position, i.e. a wrong pressure.
                trial = deepcopy(obj)
                # Set parameters from buffer :
                # calibration first, as set_calibration resets x0/T0 to the calib defaults
                # deepcopy more safe here also:
                trial.set_calibration( deepcopy(self.buffer.calib) )
                trial.set_Pm(self.buffer.Pm)
                trial.set_T(self.buffer.T)
                trial.set_x0(self.buffer.x0)
                trial.set_T0(self.buffer.T0)

                trial.set_fit_model(self.fit_mode)

                # the range is only used while "Fit range" is on
                if self.view.fit_range_enabled:
                    trial.fitting_range = self.view.fit_range_selector.getRegion()
                else:
                    trial.fitting_range = None
                trial.fit_data(guess)

                # same object kept in the model, with the fitted state
                vars(obj).update(vars(trial))

                # Copy the fitted obj into the buffer. It must be a deepcopy:
                # otherwise self.buffer would be a reference to the last fitted
                # obj, and editing the buffer from the GUI would modify that obj.
                # self.buffer.calib is deep-copied as well.
                self.buffer = deepcopy(obj)
                logger.debug("Fitted %s with %s, %s: x = %.4f ± %s, P = %.3f ± %s GPa",
                             obj.filename, obj.fit_model.name, obj.calib.name,
                             obj.x, _fmt_err(obj.x_err), obj.P, _fmt_err(obj.P_err))
                # set ptoolbox state:
                self.view.ptoolbox.set_state_from_buffer(self.buffer)
                self.update_data_plots(self.current_selected_file, preserve_view=True)

            except (RuntimeError, PressureCalculationFailed) as exc:
                self.fit_error_popup(f"{obj.filename}: {exc}")

    def fit_error_popup(self, reason=""):
        logger.warning("Fit error: %s", reason)
        self.view.fit_error_popup_window(reason)

    def add_current_fit_to_table(self, _=None):
        if self.current_selected_file is not None:
            obj = self.model.get(self.current_selected_file, None)
            if obj.fit_result is not None:
                trial = self._with_toolbox_conditions(obj)
                if trial is None:
                    return
                pm_value = self.view.prompt_fit_pm(self.buffer.Pm)
                if pm_value is None:
                    return
                vars(obj).update(vars(trial))
                obj.set_Pm(pm_value)
                self.buffer.set_Pm(pm_value)
                self.view.ptoolbox.set_Pmval(pm_value)
                self.model.add_to_table(obj)
                self.update_PvPm_table()
            else:
                self._show_error("No fit result to add to table.")
        else:
            self._show_error("No file selected.")

    def _with_toolbox_conditions(self, obj):
        """Copy of the fitted obj with the T, x0 and T0 of the pressure toolbox, which
        shows a copy of this fit (self.buffer) and may have been edited since: the
        table point then has the pressure shown in the toolbox. None (error shown) if
        the toolbox no longer shows this fit (calibration, position or pressure changed)."""
        trial = deepcopy(obj)
        if self.buffer.id != obj.id:
            return trial                # the toolbox does not show this spectrum
        if (self.buffer.calib is None or obj.calib is None
                or self.buffer.calib.name != obj.calib.name or self.buffer.x != obj.x):
            self._show_error(
                "The pressure toolbox no longer shows this fit (calibration or position "
                "changed). Fit the spectrum again, or select it again in the file list, "
                "before adding it to the table.", title="Toolbox changed")
            return None
        try:
            trial.set_T(self.buffer.T)
            trial.set_x0(self.buffer.x0)
            trial.set_T0(self.buffer.T0)
        except PressureCalculationFailed as exc:
            self._show_error(f"Cannot add this fit to the table: {exc}", title="Pressure error")
            return None
        return trial

    def update_PvPm_table(self):
        self.view.PvPmTableWindow.table_widget.updatetable()
        self.view.PvPmPlotWindow.updateplot()

    def initialize_example(self):
        for current_file in self.example_files:
            current_file_path = os.path.join(os.path.dirname(__file__), "resources", current_file)
            self.add_instance_from_path(current_file_path)

        self.populate_file_list()

    def load_demo(self):
        """"Explore the demo session" (empty state): the example spectra, fitted and
        logged, as with --demo; nothing to save."""
        self.discard_recovery()
        self.initialize_example()
        self.fit_examples()
        self._saved_fingerprint = self._content_fingerprint()

    def fit_examples(self):
        """Fit the example spectra and add them to the PvPm table (demo session)."""
        ids = {self.model[i].filename: i for i in self.ordered_files_to_display}
        for file_name, calib_name, model_name, Pm in self.example_fits:
            obj_id = ids[file_name]
            self.select_file_in_list(obj_id)
            self.file_selected_from_file_list(obj_id)
            # same state as choosing the calibration and model in the GUI
            self.buffer.set_calibration(self.view.ptoolbox.calibrations[calib_name])
            self.view.ptoolbox.set_state_from_buffer(self.buffer)
            self._select_fit_model(model_name)
            self.fit_mode = self.fit_models[model_name]
            self.fit_current_file()

            obj = self.model[obj_id]
            if obj.fit_result is None:
                logger.warning("Demo: could not fit %s", file_name)
                continue
            obj.set_Pm(Pm)
            self.model.add_to_table(obj)
        self.update_PvPm_table()

        # finish on the last ruby spectrum, with the ruby calibration in the toolbox
        last_ruby = ids[self.example_fits[2][0]]
        self.select_file_in_list(last_ruby)
        self.file_selected_from_file_list(last_ruby)
        logger.debug("Demo session ready")

    def add_current_PToolbox_to_table(self):
        # create a new object from buffer and add it to the model, then update table and plot
        new_obj = deepcopy(self.buffer)
        new_obj.id = PressureGaugeDataObject.generate_id()
        new_obj.filename = None
        new_obj.full_path = None
        new_obj.include_in_filelist = False
        # the buffer may be a copy of a table entry: this is a new table point
        new_obj.include_in_table = False
        new_obj.table_id = None
        self.model.add_instance(new_obj)
        self.model.add_to_table(new_obj)
        self.update_PvPm_table()

    # --- sessions ------------------------------------------------------------------------

    def _session_dict(self):
        return {
            "app_version": self.app_version,
            # a copy: autosave encodes this dict in a thread, and Move up/down
            # swaps the items of the list in place
            "ordered_files": list(self.ordered_files_to_display),
            "current_selected_file": self.current_selected_file,
            "buffer": self.buffer.to_dict(),
            "corrected_spectro_x": self.corrected_spectro_x.tolist()
            if self.corrected_spectro_x is not None
            else None,
            "corrected_spectro_name": self.corrected_spectro_name,
            "spectro_use_enabled": self.view.Spectro_use_button.isChecked(),
            "files": [obj.to_dict() for obj in self.model.values()],
        }

    def _update_window_title(self):
        title = f"myPGM - Pressure Gauge Monitor v{self.app_version}"
        if self.session_path:
            title += f" - {os.path.basename(self.session_path)}"
        self.view.setWindowTitle(title)
        # top bar: version, and the session file name without its extension
        self.view.set_version(self.app_version)
        name = os.path.splitext(os.path.basename(self.session_path))[0] if self.session_path else None
        self.view.set_session_name(name)

    def save_session(self, save_as=False):
        """Save the session to its file, asked for if it has none yet or with
        save_as. Returns True if it was saved."""
        file_path = None if save_as else self.session_path
        if not file_path:
            file_path = self.view.get_save_session_filename_dialog()
        if not file_path:
            return False
        try:
            write_json(self._session_dict(), file_path)
        except Exception as exc:
            self._show_error(f"Failed to save session: {exc}", title="Save error")
            return False
        self._saved_fingerprint = self._content_fingerprint()
        self.session_path = file_path
        self._update_window_title()
        self.view.set_save_status("saved")
        self._remove_backup()
        logger.debug("Session saved to %s (%d spectra)", file_path, len(self.model))
        return True

    def load_session(self, file_path=None):
        """Load a session file (asked for if not given). Returns True if loaded.
        Opened from the menu: unsaved changes are offered for saving first."""
        if file_path is None:
            if not self._resolve_unsaved_changes("opening another session"):
                return False
            file_path = self.view.get_open_session_filename_dialog()
        if not file_path:
            return False

        try:
            with open(file_path, "r", encoding="utf-8") as file_handle:
                session = json.load(file_handle)
            if not isinstance(session, dict):
                raise ValueError("not a myPGM session file")
        except Exception as exc:
            self._show_error(f"Failed to load session: {exc}", title="Load error")
            return False

        calib_dict = self.view.ptoolbox.calibrations
        model_dict = self.fit_models

        # parse everything before touching the current session
        try:
            objects = [
                PressureGaugeDataObject.from_dict(payload, calib_dict, model_dict)
                for payload in session.get("files", [])
            ]
        except Exception as exc:
            self._show_error(f"Failed to load session: {exc}", title="Load error")
            return False

        self.model.clear()
        self.ordered_files_to_display = []
        self.current_selected_file = None
        self.corrected_spectro_x = None

        for obj in objects:
            self.model.add_instance(obj)

        self.ordered_files_to_display = session.get(
            "ordered_files",
            [obj.id for obj in self.model.values()],
        )
        self.populate_file_list()

        buffer_payload = session.get("buffer")
        if buffer_payload:
            self.buffer = PressureGaugeDataObject.from_dict(
                buffer_payload, calib_dict, model_dict
            )
            if self.buffer.calib is None and calib_dict:
                self.buffer.calib = list(calib_dict.values())[0]
            self.view.ptoolbox.set_state_from_buffer(self.buffer)

        corrected_spectro_x = session.get("corrected_spectro_x")
        if corrected_spectro_x is not None:
            self.corrected_spectro_x = np.asarray(corrected_spectro_x)
            # sessions saved before the file name was stored
            self.corrected_spectro_name = session.get("corrected_spectro_name") or "from session"
        else:
            self.corrected_spectro_name = None
        self.view.Spectro_filename_label.setText(self.corrected_spectro_name or NO_SPECTRO_CALIBRATION)

        self.view.Spectro_use_button.setChecked(
            session.get("spectro_use_enabled", False)
        )

        selected_id = session.get("current_selected_file")
        if selected_id in self.model:
            self.current_selected_file = selected_id
            self.select_file_in_list(selected_id)
            self.file_selected_from_file_list(selected_id)
        else:
            self.view.clear_spectrum()
            self.view.current_file_label.setText("No file selected")

        self.update_PvPm_table()
        self._saved_fingerprint = self._content_fingerprint()
        self.session_path = file_path
        self._update_window_title()
        self.view.set_save_status("saved", os.path.getmtime(file_path))
        logger.debug("Session loaded from %s (%d spectra)", file_path, len(self.model))
        if file_path != self._recovery_path:
            self.discard_recovery()             # another session opened: banner gone
        return True

    # --- unsaved changes, automatic backup and recovery ----------------------------------------

    def _content_fingerprint(self):
        """Hash of the session content that matters (spectra, processing, fits, table,
        file order). Values typed in the pressure toolbox alone do not count."""
        hasher = hashlib.sha1()
        hasher.update(repr((self.ordered_files_to_display,
                            self.view.Spectro_use_button.isChecked())).encode("utf-8"))
        hasher.update(b"-" if self.corrected_spectro_x is None
                      else np.ascontiguousarray(self.corrected_spectro_x, dtype=float).tobytes())
        for obj in self.model.values():
            obj.update_fingerprint(hasher)
        return hasher.hexdigest()

    def has_unsaved_changes(self):
        return self._content_fingerprint() != self._saved_fingerprint

    def _resolve_unsaved_changes(self, action):
        """Ask 'Save changes before <action>?' if needed. False to stop the action
        (Cancel, or the save dialog cancelled or failed)."""
        if not self.has_unsaved_changes():
            return True
        choice = self.view.ask_save_changes(action)
        if choice == "cancel":
            return False
        return choice != "save" or self.save_session()

    def confirm_close(self):
        """Called when the main window is closed: True to let it close."""
        if not self._resolve_unsaved_changes("closing"):
            return False                # keep the app open
        if self.backup is not None:
            self.backup.close()         # closed normally: no recovery needed next time
        return True

    @property
    def backup_path(self):
        return self.backup.path if self.backup is not None else None

    def autosave(self):
        """Write the backup if there are unsaved changes not backed up yet. The session
        is collected here; SessionBackup encodes and writes it in a thread."""
        if self.backup is None:
            return
        if not self.has_unsaved_changes():
            self.backup.remove()
            return
        fingerprint = self._content_fingerprint()
        if not self.backup.is_up_to_date(fingerprint):
            self.backup.write(self._session_dict(), fingerprint)
            self.view.set_save_status("autosaved")

    def apply_autosave_settings(self):
        """Autosave on or off and its interval (Settings › Session), applied without
        restarting. A backup already written is kept."""
        if self.autosave_timer is None:
            return
        if setting("session/autosave"):
            self.autosave_timer.start(setting("session/autosave_interval_s") * 1000)
        else:
            self.autosave_timer.stop()

    def flush_backup(self):
        """Wait for a backup being written, if any."""
        if self.backup is not None:
            self.backup.flush()

    def _remove_backup(self):
        if self.backup is not None:
            self.backup.remove()

    def offer_recovery(self):
        """At startup: offer to recover the newest backup left by a window that did
        not close normally, in the recovery banner (recover_session / discard_recovery
        answer it). Returns True if a backup is offered. Declined backups, and backups
        that cannot be loaded (offered again at every start otherwise), are kept as
        *.discarded.json."""
        orphans = self.backup.orphans() if self.backup is not None else []
        if not orphans:
            return False
        self._recovery_path = orphans[0]
        when = time.strftime("%d %b, %H:%M",
                             time.localtime(os.path.getmtime(self._recovery_path)))
        self.view.show_recovery_banner(when)
        return True

    def recover_session(self):
        """"Recover session" in the banner: load the offered backup. True if loaded."""
        path, self._recovery_path = self._recovery_path, None
        self.view.hide_recovery_banner()
        if path is None:
            return False
        if self.load_session(path):
            self._saved_fingerprint = None      # recovered work is not saved yet
            self.session_path = None            # "Save" asks: never into the backup
            self._update_window_title()
            self.view.set_save_status(None)
            os.remove(path)                     # now backed up by this window
            logger.info("Session recovered from %s", path)
            return True
        discarded = SessionBackup.set_aside(path)   # load_session showed the error
        logger.warning("Session backup could not be loaded, kept as %s", discarded)
        return False

    def discard_recovery(self):
        """"Discard" in the banner, or something else loaded while it is shown: the
        backup is not offered again (kept aside on disk). Always False."""
        path, self._recovery_path = self._recovery_path, None
        self.view.hide_recovery_banner()
        if path is not None:
            discarded = SessionBackup.set_aside(path)
            logger.info("Session backup declined, kept as %s", discarded)
        return False
